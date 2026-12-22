import os
import tempfile
import unittest
from unittest.mock import patch

from hq import store
from hq.ui import HQ, Shortcuts


def visible(app):
    return "\n".join(line.text for line in app.screen._compositor.render_strips())


class StatusKeysTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name, HQ_OPENCODE="/bin/false"))
        self.enterContext(patch("hq.ui.ensure_worker"))
        self.enterContext(patch("os.getcwd", return_value=temp.name))
        store.seed()

    async def test_chat_has_no_hint_row_and_status_bar_has_keys(self):
        for size in ((64, 20), (80, 24), (140, 45)):
            app = HQ()
            async with app.run_test(size=size) as pilot:
                await pilot.pause()
                await pilot.pause()
                screen = visible(app)
                lines = screen.splitlines()
                self.assertEqual(len(lines), size[1], size)
                self.assertTrue(all(len(l) <= size[0] for l in lines), size)
                self.assertEqual(len(app.screen.query("#hints")), 0)
                self.assertNotIn("Ctrl-J new line", screen)
                self.assertNotIn("ctrl+j newline", screen)
                self.assertIn("? Keys", lines[-1], size)
                await pilot.press("question_mark")
                await pilot.pause()
                self.assertIsInstance(app.screen, Shortcuts, size)
                await pilot.press("escape")
                await pilot.pause()

    async def test_busy_inbox_and_agents_fit_narrow_terminal(self):
        for state in ("blocked", "review", "running", "queued", "done"):
            store.execute("""INSERT INTO tasks(title,agent_id,directory,status,criteria)
                             VALUES ('Check API',1,'.',?,'Run tests')""", (state,))
        app = HQ()
        async with app.run_test(size=(64, 20)) as pilot:
            for key in ("2", "3"):
                await pilot.press(key)
                await pilot.pause()
                screen = visible(app)
                self.assertIn("Blocked  ·  #1" if key == "3" else "No memos from agents", screen)
                self.assertNotIn("✗", screen)
                self.assertNotRegex(screen, r"\b\d+[mhd]\b")
                footer = screen.splitlines()[-1]
                for text in ("Normal", "Blocked 1", "Offline", "? Keys"):
                    self.assertIn(text, footer)
