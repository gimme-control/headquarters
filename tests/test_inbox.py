import os
import tempfile
import unittest
from unittest.mock import patch

from textual.widgets import TabbedContent, Tabs

from hq import chat, inbox, memory, reader, store
from hq.ui import HQ, MemoView


def visible(app):
    return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


class InboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name))
        self.enterContext(patch("hq.ui.ensure_worker"))
        store.seed()
        self.task("First")

    def task(self, name, **values):
        tid = store.execute(
            "INSERT INTO tasks(title,agent_id,directory,criteria) VALUES(?,1,?,'Verify')",
            (name, os.environ["HQ_HOME"]),
        )
        for column, value in values.items():
            store.execute(f"UPDATE tasks SET {column}=? WHERE id=?", (value, tid))
        return tid

    def finding(self, tid, subject, body="", status="done", at="2026-12-19 10:00:00", routine=0):
        return store.execute(
            """INSERT INTO findings(task_id,message,memo,status,created,routine)
               VALUES(?,?,?,?,?,?)""", (tid, subject, body, status, at, routine))

    def active(self):
        return [m["key"] for m in inbox.memos(store.rows)[0]]

    def archived(self):
        return [m["key"] for m in inbox.memos(store.rows)[1]]

    def test_memos_are_findings_questions_and_uncovered_blocked_or_review_work(self):
        tid = self.task("Second", status="blocked", note="Stopped by operator.",
                        updated="2026-12-19 12:00:00")
        self.finding(1, "Routine housekeeping", at="2026-12-19 11:00:00", routine=1)
        self.finding(1, "Benchmark done", "p95 is 10 ms.", at="2026-12-19 09:00:00")
        store.request_decision("Answered?", "x", None, kind="Made", answer="Yes")
        store.request_decision("Which region?", "EU is faster", 1, kind="Proposed")
        store.execute("UPDATE decisions SET created='2026-12-19 10:30:00' WHERE id=2")
        active, archived, _, _ = inbox.memos(store.rows)
        # Newest first; routine findings and answered questions are not memos.
        self.assertEqual([m["key"] for m in active], [tid, -2, "u2"])
        self.assertEqual([m["key"] for m in archived], ["u1"])
        memo = {m["key"]: m for m in active}
        self.assertEqual(memo[tid]["sender"], f"Agent #{tid} · Second")
        self.assertEqual(memo[tid]["body"], "Stopped by operator.")
        self.assertEqual(memo["u2"]["sender"], "Agent #1 · First")
        self.assertEqual((memo["u2"]["headline"], memo["u2"]["body"]),
                         ("Benchmark done", "p95 is 10 ms."))
        self.assertEqual(memo[-2]["kind"], "question")

    def test_running_and_done_work_is_not_a_memo_and_reports_are_not_duplicated(self):
        store.execute("UPDATE tasks SET status='running' WHERE id=1")
        self.task("Done", status="done", note="Finished")
        self.assertEqual(self.active(), [])
        store.execute("UPDATE tasks SET status='queued' WHERE id=1")
        store.claim()
        store.transition(1, "review", report=["HQ_REPORT done\nSubject: Measured\nTiming changed."])
        # The report speaks for the work it moved to review: one memo, not two.
        self.assertEqual(self.active(), ["u1"])

    def test_required_question_stands_for_paused_work(self):
        store.execute("UPDATE tasks SET status='blocked',note='Awaiting decision' WHERE id=1")
        store.request_decision("Ship?", "Unknown cost", 1)
        self.assertEqual(self.active(), [-1])

    def test_archive_and_restore_every_kind(self):
        self.finding(1, "Routine", routine=1)
        self.assertEqual(self.active(), [])
        inbox.update("u1", True)  # Restoring a routine memo shows it from then on.
        self.assertEqual(self.active(), ["u1"])
        inbox.update("u1", False)
        self.assertEqual((self.active(), self.archived()), ([], ["u1"]))
        store.execute("UPDATE tasks SET status='review',note='Look' WHERE id=1")
        store.execute("UPDATE findings SET created='2000-01-01 00:00:00'")
        inbox.update("1", False)
        self.assertEqual(self.archived(), [1, "u1"])
        inbox.update("1", True)
        self.assertEqual(self.active(), [1])
        store.trash(1)
        self.assertEqual((self.active(), self.archived()), ([], []))

    async def test_agents_tab_stop_archive_restore(self):
        app = HQ()
        async with app.run_test(size=(64, 20)) as pilot:
            await pilot.press("3")
            self.assertIn("Agents", visible(app))
            self.assertIn("Agent #1", visible(app))
            await pilot.press("p")  # No pinning: the Inbox holds only memos.
            self.assertEqual(self.active(), [])
            await pilot.press("s")
            self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "blocked")
            self.assertEqual(self.active(), [1])  # Stopped work, no report: its note is the memo.
            await pilot.press("2")
            self.assertLess(app.query_one(Tabs).region.y, app.query_one("#decision-table").region.y)
            await pilot.press("x")
            self.assertEqual((self.active(), self.archived()), ([], [1]))
            await pilot.press("4", "r")
            self.assertEqual(self.active(), [1])
            await pilot.press("3", "x")
            self.assertEqual(app.query_one("#task-table").row_count, 0)
            self.assertEqual(self.active(), [])
            await pilot.press("4", "r", "3")
            self.assertEqual(app.query_one("#task-table").row_count, 1)
            self.assertIsNone(store.claim())

    async def test_memo_list_reads_like_email_and_opens_in_full(self):
        second = self.task("Index tuning", status="done", chosen_model="claude-code/opus")
        body = "The index cut p95 from 32 ms to 20 ms.\n\nEvidence: bench.log line 40.\n\nNothing needed."
        now = reader.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        self.finding(second, "Index cut p95 by a third", body, at=now)
        app = HQ()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.press("2")
            await pilot.pause()
            text = visible(app)
            self.assertIn(f"Agent #{second} · Index tuning", text)
            self.assertIn("Index cut p95 by a third", text)
            self.assertRegex(text, r"\bnow\b")
            hints = app.query_one("#hints-decisions").renderable.plain
            self.assertEqual(hints, "↵ read  ·  w go to agent  ·  x archive")
            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, MemoView)
            text = visible(app)
            self.assertIn("Nothing needed.", text)
            self.assertIn(f"From Agent #{second} · Index tuning", text)
            self.assertIn("w go to agent", text)
            await pilot.press("w")
            await pilot.pause()
            self.assertIs(app.screen, app.board)
            self.assertEqual(app.query_one(TabbedContent).active, "tasks")
            self.assertEqual(app.selected_key("tasks"), str(second))
            self.assertIn("claude-code/opus", visible(app))  # Agents shows each agent's model.
            await pilot.press("2", "enter")
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            self.assertEqual(self.active(), [])
            self.assertEqual(self.archived(), ["u1"])

    async def test_dismiss_does_not_resolve_or_lose_required_question(self):
        store.request_decision("Ship?", "Unknown cost", 1)
        app = HQ()
        async with app.run_test() as pilot:
            await pilot.press("2", "x")
            self.assertEqual(self.active(), [])
            self.assertIsNone(store.claim())
            self.assertEqual(store.rows("SELECT answer FROM decisions"), [{"answer": ""}])
            await pilot.press("4", "r", "m")
            self.assertEqual(self.active(), [-1])
            await pilot.press("3", "delete")  # Archiving the agent's task hides its question.
            self.assertEqual(self.active(), [])
        store.seed()
        self.assertEqual(self.active(), [])
        with self.assertRaises(ValueError):
            memory.answer_decision(store.rows("SELECT * FROM decisions")[0], "Yes", resume=True)
        self.assertNotIn(
            "Ship?",
            chat.context(
                {"directory": os.environ["HQ_HOME"], "instructions": "", "question": "Status?"}
            ),
        )
        store.trash(1, restore=True)
        self.assertEqual(self.active(), [-1])

    def test_deleted_queue_and_dependencies(self):
        self.task("Second")
        store.execute("INSERT INTO dependencies VALUES(2,1)")
        with self.assertRaisesRegex(ValueError, "dependent"):
            store.trash(1)
        store.trash(2)
        store.trash(1)
        self.assertIsNone(store.claim())
        with self.assertRaisesRegex(ValueError, "prerequisite"):
            store.trash(2, restore=True)
        with self.assertRaisesRegex(ValueError, "deleted"):
            store.transition(1, "queued")
        store.trash(1, restore=True)
        self.assertIsNone(store.claim())
        store.transition(1, "queued")
        self.assertEqual(store.claim()["id"], 1)
        with self.assertRaisesRegex(ValueError, "Stop"):
            store.trash(1)
        store.transition(1, "stop")
        with self.assertRaisesRegex(ValueError, "Stop"):
            store.trash(1)
        store.transition(1, "blocked")
        store.trash(1)
        self.assertEqual(self.active(), [])
