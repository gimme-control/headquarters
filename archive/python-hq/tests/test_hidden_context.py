import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from textual.widgets import TabbedContent

from hq import chat, store, worker
from hq.ui import HQ, shortcut_sheet


def visible(app):
    return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


class HiddenContext(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name, HQ_OPENCODE="/bin/false"))
        self.enterContext(patch("hq.ui.ensure_worker"))
        self.enterContext(patch("os.getcwd", return_value=temp.name))
        store.seed()

    async def test_tab_bar_and_hints_omit_context(self):
        for size in ((64, 20), (80, 24), (140, 45)):
            app = HQ()
            async with app.run_test(size=size) as pilot:
                await pilot.pause()
                screen = visible(app)
                self.assertNotIn("Context", screen, size)
                self.assertIn("Chat", screen)
                for key, page in (("2", "decisions"), ("3", "tasks"), ("1", "briefing")):
                    await pilot.press(key)
                    self.assertEqual(app.query_one(TabbedContent).active, page)
                await pilot.press("4")
                self.assertNotEqual(app.query_one(TabbedContent).active, "context")
                app.query_one("#prompt").load_text("/")
                await pilot.pause()
                self.assertNotIn("/context", visible(app))

    def test_help_sheet_omits_context(self):
        self.assertNotIn("/context", str(shortcut_sheet()))
        self.assertNotIn("Context", str(shortcut_sheet()))

    async def test_context_command_opens_editor(self):
        app = HQ()
        async with app.run_test(size=(100, 34)) as pilot:
            await pilot.press("i")
            app.query_one("#prompt").load_text("/context")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.query_one(TabbedContent).active, "context")
            self.assertIn("Add context", visible(app))
            await pilot.press("o")
            await pilot.pause()
            self.assertIn("Context", visible(app))

    def test_shared_context_reaches_chat_and_only_selected_workers(self):
        store.execute(
            "INSERT INTO context(category,body,involvement,source) VALUES('Instruction','Zebra-marker rule','Handle it','test')"
        )
        turn = {"directory": str(self.root), "instructions": "x", "question": "hi", "id": 1}
        self.assertIn("Zebra-marker rule", chat.context(turn))
        task = {"id": 1, "name": "A", "instructions": "x", "title": "t", "objective": "o",
                "decisions": "", "criteria": "c", "note": ""}
        self.assertNotIn("Zebra-marker rule", worker.task_prompt(task))
        with store.connect() as db:
            chat.delegate(db, dict(turn, agent_id=1),
                          'HQ_TASK {"title":"t","criteria":"c","context_ids":[1]}')
        self.assertIn("Zebra-marker rule", worker.task_prompt(store.claim()))
