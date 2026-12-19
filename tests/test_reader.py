import os
from datetime import datetime, timedelta
import tempfile
import unittest
from unittest.mock import patch

from hq import chat, coordinator, memos, reader, store, worker
from hq.ui import HQ
from textual.events import MouseScrollDown, MouseScrollUp


class ReaderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, HQ_HOME=tmp.name, HQ_COORDINATE="1"))
        self.enterContext(patch("hq.ui.ensure_worker"))
        store.seed()
        self.directory = tmp.name
        store.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,status)
                         VALUES ('Network audit',1,?,'Compare samples','running')""", (tmp.name,))

    def finding(self, message, memo="", status=""):
        return store.execute("INSERT INTO findings(task_id,message,memo,status) VALUES(1,?,?,?)",
                             (message, memo, status))

    def test_worker_memo_is_stored_exactly_as_written(self):
        body = ("The trial covered wired clients only. I recommend we go with option B.\n\n"
                + "Evidence. " * 135 + "\n\nCellular remains untested. You should pick B.")
        block = "HQ_REPORT needs-you\nSubject: Pick a rollout plan: B is the best option\n" + body
        store.transition(1, "review", report=[block])
        memo = store.rows("SELECT * FROM findings")[0]
        self.assertEqual((memo["message"], memo["memo"], memo["status"]),
                         ("Pick a rollout plan: B is the best option", body, "needs-you"))
        task = store.rows("SELECT status,note FROM tasks")[0]
        self.assertEqual(task["status"], "blocked")
        self.assertTrue(task["note"].startswith("Pick a rollout plan"))
        self.assertIn("HQ_REPORT", worker.resume_prompt(dict(id=1, attempt=1, note="")))

    def test_collector_and_parse(self):
        collect = memos.Collector()
        self.assertEqual(collect.feed("Working on it.\nHQ_REPORT done\nSubject: Fixed"), [])
        self.assertEqual(collect.feed("Body line one.\n\nBody two.\nHQ_END\nafter"),
                         ["HQ_REPORT done\nSubject: Fixed\nBody line one.\n\nBody two."])
        self.assertEqual(memos.parse("HQ_REPORT done\nSubject: Fixed\nBody line one.\n\nBody two."),
                         ("done", "Fixed", "Body line one.\n\nBody two."))
        collect.feed("HQ_REPORT Needs You\nNo subject line here\nrest")
        self.assertEqual(memos.parse(collect.flush()[0]), ("needs-you", "No subject line here", "rest"))
        self.assertEqual(memos.parse("HQ_REPORT finished\nSubject: x")[0], "blocked")
        self.assertEqual(memos.strip_markers("Hi\nHQ_REPORT done\nSubject: x\nHQ_END"), "Hi\nSubject: x")

    async def test_review_receives_the_report(self):
        root = chat.send(1, self.directory, "Audit network")
        store.execute("UPDATE turns SET status='sent'")
        store.execute("UPDATE tasks SET origin=?", (root,))
        store.transition(1, "review", report=["HQ_REPORT done\nSubject: Sample is small\nOnly two devices."])
        coordinator.wake(0)

        async def fake(agent, title, prompt, timeout, on_text):
            self.assertIn("Only two devices.", prompt)
            self.assertNotIn("missing_memos", prompt)
            on_text("Looks fine.")

        with patch("hq.chat.invoke", fake):
            await chat.run_turn(store.claim_turn(), 5)
        self.assertEqual([r["memo"] for r in store.rows("SELECT memo FROM findings ORDER BY id")],
                         ["Only two devices."])

    async def test_panes_and_selection(self):
        self.finding("Deploy completed", "Copied the package.", "done")
        self.finding("Limited coverage", "Measured wired clients only.\n\n" + "Evidence\n" * 45)
        store.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,status)
                         VALUES ('Old work',1,?,'Check results','done')""", (self.directory,))
        app = HQ()
        async with app.run_test(size=(123, 28)) as pilot:
            await pilot.press("2")
            await pilot.pause()
            table = app.query_one("#decision-table")
            pane = app.query_one("#reader-decisions")
            self.assertEqual(table.row_count, 2)
            self.assertGreater(pane.region.x, table.region.x)
            self.assertIn("Measured wired", str(app.query_one("#copy-decisions").renderable))
            for event, expected in ((MouseScrollDown, 3), (MouseScrollUp, 0)):
                target = app.query_one("#copy-decisions")
                target.post_message(event(target, 1, 1, 0, 0, 0, False, False, False))
                await pilot.pause()
                self.assertEqual(pane.scroll_y, expected)
            await pilot.press("J")
            await pilot.pause()
            self.assertGreater(pane.scroll_y, 0)
            await pilot.press("j")
            await pilot.pause()
            self.assertEqual(table.row_count, 2)
            self.assertIn("Copied the package", str(app.query_one("#copy-decisions").renderable))
            self.assertEqual(pane.scroll_y, 0)
            await pilot.press("k")
            app.find("Copied the package")
            await pilot.pause()
            self.assertEqual(app.selected_key("decisions"), "u1")
            await pilot.press("3")
            self.assertEqual(app.query_one("#task-table").row_count, 2)
            await pilot.press("j")
            await pilot.pause()
            self.assertIn("Old work", str(app.query_one("#copy-tasks").renderable))
            await pilot.resize_terminal(78, 24)
            await pilot.pause()
            self.assertGreater(app.query_one("#reader-tasks").region.y, app.query_one("#task-table").region.y)
            self.assertEqual(app.selected_key("tasks"), "2")
            self.assertFalse(store.rows("SELECT * FROM turns"))


    async def test_full_lists_scroll_without_changing_selection(self):
        for i in range(30):
            self.finding(f"Update {i}", status="done")
            store.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,status)
                             VALUES (?,1,?,'Audit','done')""", (f"Result {i}", self.directory))
        app = HQ()
        async with app.run_test(size=(110, 23)) as pilot:
            for key, selector, count in (("2", "#decision-table", 30), ("3", "#task-table", 31)):
                await pilot.press(key)
                await pilot.pause()
                table = app.query_one(selector)
                self.assertEqual(table.row_count, count)
                table.post_message(MouseScrollDown(table, 1, 1, 0, 0, 0, False, False, False))
                await pilot.pause()
                self.assertEqual(table.scroll_y, 3)
                self.assertEqual(table.cursor_row, 0)

    def test_agents_list_has_no_times_and_inbox_rows_read_like_email(self):
        rows = [("3", "running", "Build", "", "claude-code/opus"),
                ("4", "done", "Ship", "", "")]
        listed = list(reader.lines(rows, 60, aside=True))
        text = "".join(line.plain for _, line, _ in listed)
        self.assertEqual([h for h in ("Working", "Done") if h in text], ["Working", "Done"])
        agent, title = listed[0][1].plain.splitlines()[-2:]
        self.assertTrue(agent.startswith(" ● Agent #3") and agent.endswith("claude-code/opus"))
        self.assertEqual(title.strip(), "Build")
        self.assertNotRegex(text, r"\d+[mhd]\b|\bnow\b")
        now = reader.utcnow()
        at = (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        [(key, line, height)] = reader.memo_lines(
            [("u1", "needs-you", "Pick a plan", "Agent #3 · Build", reader.age(at, now))], 50)
        sender, headline = line.plain.split("\n")
        self.assertEqual((key, height), ("u1", 2))
        self.assertTrue(sender.startswith(" ● Agent #3 · Build"))
        self.assertTrue(sender.endswith("3h"))
        self.assertEqual(len(sender), 50)
        self.assertEqual(headline.strip(), "Pick a plan")
        memo = {"key": "u7", "kind": "finding", "state": "needs-you", "sender": "Agent #3 · Build",
                "headline": "Pick a plan", "body": "A or B", "at": at, "task_id": 3,
                "decision_id": None}
        body = reader.memo_view(memo, now=now).plain
        self.assertNotIn("#7", body)
        self.assertIn("From Agent #3 · Build", body)
        self.assertIn("A or B", body)

    def test_ages(self):
        now = datetime(2026, 12, 19, 12, 0, 0)
        for at, expected in (("2026-12-19 11:59:30", "now"), ("2026-12-19 11:15:00", "45m"),
                             ("2026-12-18 13:00:00", "23h"), ("2026-12-16 12:00:00", "3d"),
                             ("2026-11-01 08:00:00", "01 Nov"), ("", "")):
            self.assertEqual(reader.age(at, now), expected)

    async def test_archive_moves_items_out_and_back(self):
        self.finding("Limited coverage", "Measured wired clients only.")
        store.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,status)
                         VALUES ('Old work',1,?,'Check results','done')""", (self.directory,))
        app = HQ()
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.press("3")
            await pilot.pause()
            tasks = app.query_one("#task-table")
            self.assertEqual(app.selected_key("tasks"), "1")
            hints = str(app.query_one("#hints-tasks").renderable)
            self.assertIn("s stop", hints)
            self.assertNotIn("x archive", hints)
            await pilot.press("x")  # running work cannot be archived
            await pilot.pause()
            self.assertEqual(tasks.row_count, 2)
            await pilot.press("j", "x")
            await pilot.pause()
            self.assertEqual(tasks.row_count, 1)
            await pilot.press("2", "x")
            await pilot.pause()
            self.assertFalse(app.query_one("#decision-table").display)
            await pilot.press("4")
            await pilot.pause()
            archive = app.query_one("#archive-table")
            self.assertEqual(archive.row_count, 2)
            self.assertIn("Old work", str(app.query_one("#copy-archive").renderable))
            await pilot.press("r")
            await pilot.pause()
            self.assertEqual(archive.row_count, 1)
            self.assertIn("Limited coverage", str(app.query_one("#copy-archive").renderable))
            await pilot.press("r")
            await pilot.pause()
            self.assertFalse(archive.display)
        self.assertEqual(store.rows("SELECT deleted FROM tasks WHERE id=2")[0]["deleted"], 0)
        self.assertEqual(store.rows("SELECT seen FROM findings")[0]["seen"], 0)
