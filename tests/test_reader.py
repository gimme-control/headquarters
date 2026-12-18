import json
import os
import tempfile
import unittest
from unittest.mock import patch

from hq import bridge, chat, coordinator, reader, store, worker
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

    def finding(self, message, memo="", routine=False):
        return store.execute("INSERT INTO findings(task_id,message,memo,routine) VALUES(1,?,?,?)",
                             (message, memo, routine))

    def test_worker_memo_persists_all_paragraphs(self):
        memo = "The trial covered wired clients only.\n\n" + "Evidence. " * 135 + "Cellular remains untested."
        line = "HQ_UPDATE " + json.dumps(dict(message="Limited coverage", memo=memo))
        store.transition(1, "review", report=[line])
        self.assertEqual(store.rows("SELECT memo FROM findings")[0]["memo"], memo)
        self.assertIn("tradeoffs", worker.resume_prompt(dict(id=1, attempt=1, note="")))
        self.assertFalse(reader.routine(dict(message="Pushed the fix but tests failed")))
        self.assertTrue(reader.routine(dict(message="Pushed abc123 to main")))

    async def test_write_legacy_memo_once_read_only(self):
        fid = self.finding("No cellular measurements")
        bridge.perform("memo", dict(finding=fid))
        with self.assertRaises(ValueError):
            bridge.perform("memo", dict(finding=fid))

        async def fake(agent, title, prompt, timeout, on_text, **kwargs):
            self.assertTrue(agent["restricted"])
            self.assertIn("No cellular measurements", prompt)
            on_text("Launch readiness is unknown.\n\nA cellular test would resolve it.")

        with patch("hq.worker.invoke", fake):
            await chat.run_turn(store.claim_turn(), 5)
        result = store.rows("SELECT * FROM findings")[0]
        self.assertIn("cellular test", result["memo"])
        self.assertEqual(result["message"], "No cellular measurements")
        self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "running")
        with self.assertRaises(ValueError):
            bridge.perform("memo", dict(finding=fid))

    async def test_review_can_only_fill_its_missing_memos(self):
        root = chat.send(1, self.directory, "Audit network")
        store.execute("UPDATE turns SET status='sent'")
        store.execute("UPDATE tasks SET origin=?", (root,))
        store.transition(1, "review", report=['HQ_UPDATE {"message":"Sample is small"}'])
        coordinator.wake(0)
        self.finding("Different finding")

        async def fake(agent, title, prompt, timeout, on_text):
            self.assertIn("missing_memos", prompt)
            on_text('HQ_MEMO {"id":1,"memo":"Only two devices were tested."}')
            on_text('HQ_MEMO {"id":2,"memo":"Unrelated."}')

        with patch("hq.chat.invoke", fake):
            await chat.run_turn(store.claim_turn(), 5)
        self.assertEqual([r["memo"] for r in store.rows("SELECT memo FROM findings ORDER BY id")],
                         ["Only two devices were tested.", ""])

    async def test_panes_and_selection(self):
        self.finding("Deploy completed", "Copied the package.", True)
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
            self.finding(f"Update {i}", routine=True)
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

    def test_ago_is_short_and_relative(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(reader.ago("2026-12-18 11:59:30", now), "now")
        self.assertEqual(reader.ago("2026-12-18 11:55:00", now), "5m")
        self.assertEqual(reader.ago("2026-12-18 09:00:00", now), "3h")
        self.assertEqual(reader.ago("2026-12-16 12:00:00", now), "2d")
        self.assertEqual(reader.ago("2026-10-01 12:00:00", now), "Oct 1")
        self.assertEqual(reader.ago("", now), "")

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
