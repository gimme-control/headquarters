import os
import tempfile
import unittest
from unittest.mock import patch

from textual.widgets import Tabs

from hq import chat, inbox, memory, store
from hq.ui import HQ


class InboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name))
        store.seed()
        self.task("First")

    def task(self, name):
        return store.execute(
            "INSERT INTO tasks(title,agent_id,directory,criteria) VALUES(?,1,?,'Verify')",
            (name, os.environ["HQ_HOME"]),
        )

    def active(self):
        return [row[0] for row in inbox.items(store.rows)[0]]

    async def test_tasks_never_become_memos(self):
        store.execute("UPDATE tasks SET inbox=1")
        app = HQ()
        async with app.run_test(size=(64, 20)) as pilot:
            await pilot.press("3", "p", "2")
            self.assertLess(app.query_one(Tabs).region.y, app.query_one("#empty-decisions").region.y)
            self.assertEqual(self.active(), [])
            await pilot.press("3", "s")
            self.assertEqual(self.active(), [])
            self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "blocked")
            await pilot.press("x")
            self.assertEqual(app.query_one("#task-table").row_count, 0)
            await pilot.press("4", "r", "3")
            self.assertEqual(app.query_one("#task-table").row_count, 1)
            self.assertIsNone(store.claim())

    async def test_question_in_agents_and_archive_without_inbox_task(self):
        store.request_decision("Ship?", "Unknown cost", 1)
        self.assertEqual(self.active(), [])
        app = HQ()
        async with app.run_test() as pilot:
            await pilot.press("3", "d")
            self.assertTrue(app.screen.query("#answer"))
            await pilot.press("escape", "4")
            self.assertEqual(app.selected_key("archive"), "-1")
            self.assertIn("Open question", app.query_one("#archive-table").labels["-1"].plain)
            self.assertIsNone(store.claim())
            await pilot.press("3", "delete")
        with self.assertRaises(ValueError):
            memory.answer_decision(store.rows("SELECT * FROM decisions")[0], "Yes", resume=True)
        self.assertNotIn("Ship?", chat.context(
            {"directory": os.environ["HQ_HOME"], "instructions": "", "question": "Status?"}))
        store.trash(1, restore=True)
        self.assertEqual(self.active(), [])
        self.assertIsNone(store.claim())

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

    def test_restore_only_memos(self):
        store.claim()
        store.transition(
            1,
            "review",
            report=["HQ_REPORT done\nSubject: Measured\nTiming changed."],
        )
        store.request_decision("Format?", "Portable", 1, kind="Made", answer="CSV")
        self.assertEqual(self.active(), ["u1"])
        inbox.update("u1", False)
        for key in ("-1", "1"):
            with self.assertRaises(ValueError):
                inbox.update(key, True)
        self.assertEqual(self.active(), [])
        inbox.update("u1", True)
        self.assertEqual(self.active(), ["u1"])
        store.trash(1)
        self.assertEqual(self.active(), [])

    async def test_archive_decision_history(self):
        store.request_decision("Which region?", "Latency", 1, kind="Made", answer="West")
        store.request_decision("Ready?", "Pending", None)
        app = HQ()
        async with app.run_test(size=(64, 20)) as pilot:
            await pilot.press("3", "v")
            self.assertNotIn("Decisions", str(app.query_one("#head-tasks").renderable))
            await pilot.press("4")
            table = app.query_one("#archive-table")
            self.assertEqual(table.row_count, 2)
            await pilot.press("v")
            self.assertEqual(table.row_count, 2)
            app.find("West")
            await pilot.pause()
            self.assertEqual(app.selected_key("archive"), "-1")
            preview = str(app.query_one("#copy-archive").renderable)
            for text in ("Which region?", "West", "Latency", "First"):
                self.assertIn(text, preview)
            await pilot.press("r")
            self.assertEqual(self.active(), [])
            await pilot.press("enter")
            self.assertEqual(app.screen.query_one("#answer").text, "West")
            await pilot.press("escape")
            self.assertEqual(self.active(), [])

    async def test_archived_task_can_be_investigated_without_restoring(self):
        store.request_decision("Format?", "Portable", 1, kind="Made", answer="CSV")
        store.execute("INSERT INTO findings(task_id,message,memo) VALUES (1,'Check','Needle')")
        store.trash(1)
        app = HQ()
        async with app.run_test(size=(110, 28)) as pilot:
            await pilot.press("4")
            self.assertEqual(app.query_one("#archive-table").row_count, 3)
            app.find("needle")
            await pilot.pause()
            self.assertEqual(app.selected_key("archive"), "u1")
            app.find("portable")
            await pilot.pause()
            self.assertEqual(app.selected_key("archive"), "-1")
            await pilot.press("w")
            for button in ("retry", "editor", "open", "decide", "git", "accept"):
                self.assertFalse(app.screen.query_one("#" + button).display)
            await pilot.press("q")
            self.assertEqual(store.rows("SELECT deleted FROM tasks")[0]["deleted"], 1)
