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

    async def test_top_tabs_dismiss_pin_stop_trash_restore(self):
        app = HQ()
        async with app.run_test(size=(64, 20)) as pilot:
            await pilot.press("3", "p", "p", "2")
            self.assertLess(app.query_one(Tabs).region.y, app.query_one("#decision-table").region.y)
            self.assertEqual(self.active(), [1])
            await pilot.press("x", "v")
            self.assertEqual(self.active(), [])
            self.assertEqual(app.query_one("#decision-table").row_count, 1)
            self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "queued")
            await pilot.press("3", "s")
            self.assertEqual(self.active(), [1])
            self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "blocked")
            await pilot.press("delete")
            self.assertEqual(app.query_one("#task-table").row_count, 0)
            self.assertEqual(self.active(), [])
            await pilot.press("z", "r", "z")
            self.assertEqual(app.query_one("#task-table").row_count, 1)
            self.assertIsNone(store.claim())

    async def test_dismiss_does_not_resolve_or_lose_required_question(self):
        store.request_decision("Ship?", "Unknown cost", 1)
        app = HQ()
        async with app.run_test() as pilot:
            await pilot.press("2", "x")
            self.assertEqual(self.active(), [])
            self.assertIsNone(store.claim())
            self.assertEqual(store.rows("SELECT answer FROM decisions"), [{"answer": ""}])
            await pilot.press("3", "p", "m")
            self.assertEqual(self.active(), [-1])
            await pilot.press("3", "delete")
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

    def test_pin_completed_work_and_decision_and_restore_finding(self):
        store.claim()
        store.transition(
            1,
            "review",
            report=[
                'HQ_UPDATE {"message":"Timing changed"}',
                'HQ_DECISION {"kind":"Made","question":"Format?","reason":"Portable","answer":"CSV"}',
                'HQ_RESULT {"status":"done","summary":"Measured"}',
            ],
        )
        self.assertEqual(self.active(), ["u1"])
        inbox.update("u1", False)
        inbox.update("-1", True)
        inbox.update("1", True)
        self.assertEqual(self.active(), [-1, 1])
        inbox.update("u1", True)
        self.assertEqual(self.active(), [-1, 1, "u1"])
        store.trash(1)
        self.assertEqual(self.active(), [])
