import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

from hq import chat, store
from hq.ui import DIM, HQ, USER_BAR, USER_BG, conversation, split_receipts

ANSWER = (
    "# Plan\n\n- one\n- two\n\n```py\nprint(1)\n```\n\n"
    "| a | b |\n|---|---|\n| 1 | 2 |\n\n"
    "↳ #3 → Agent #3 · Auto · Profile\n✗ Rejected context · bad · HQ_CONTEXT {}"
)


def turn(**kw):
    base = dict(question="What next?", answer=ANSWER, status="sent",
                chosen_model="m", reported_model="m", replied="2026-01-01 10:00:00")
    return {**base, **kw}


def render(turns, width=80):
    console = Console(width=width, record=True, force_terminal=True, color_system="truecolor", file=io.StringIO())
    for item in conversation(turns, "HQ"):
        console.print(item)
    return console.export_text(clear=False), console.export_text(styles=True)


def visible(app):
    return "\n".join(line.text for line in app.screen._compositor.render_strips())


class ChatStyle(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, HQ_HOME=temp.name)
        env.start()
        self.addCleanup(env.stop)
        store.seed()

    def test_user_and_hq_blocks_are_distinct(self):
        plain, styled = render([turn()])
        lines = plain.splitlines()
        user = next(line for line in lines if "What next?" in line)
        self.assertTrue(user.startswith("▌> "))
        self.assertTrue(any(line.startswith("⏺ ") for line in lines))
        self.assertNotIn("⏺", user)
        # The user line carries the background and bar colour; HQ lines do not.
        bg = USER_BG.removeprefix("on ")
        r, g, b = (int(bg[i:i + 2], 16) for i in (1, 3, 5))
        self.assertIn(f"48;2;{r};{g};{b}", styled)
        hq_line = next(l for l in styled.splitlines() if "⏺" in l)
        self.assertNotIn(f"48;2;{r};{g};{b}", hq_line)
        self.assertTrue(USER_BAR.startswith("#"))

    def test_receipts_and_meta_dimmed_and_split(self):
        body, receipts = split_receipts(ANSWER)
        self.assertEqual(len(receipts), 2)
        self.assertNotIn("↳", body)
        _, styled = render([turn()])
        dim = DIM.removeprefix("#")
        r, g, b = (int(dim[i:i + 2], 16) for i in (0, 2, 4))
        for marker in ("↳ #3", "Rejected context", "m · 10:00"):
            line = next(l for l in styled.splitlines() if marker in l)
            self.assertIn(f"38;2;{r};{g};{b}", line, marker)

    def test_turn_spacing_and_waiting(self):
        waiting = []
        items = conversation([turn(question="B", status="running", answer=""), turn(question="A")], "HQ", waiting)
        self.assertEqual(len(items), 8)  # user, gap, hq, gap per turn
        self.assertEqual(waiting[0][1], "running")

    def test_markdown_renders_at_sizes(self):
        for width in (60, 76, 136):
            plain, _ = render([turn()], width)
            for text in ("Plan", "• one", "print(1)", "a  b"):
                self.assertIn(text, plain)
            self.assertLessEqual(max(len(l) for l in plain.splitlines()), width)

    async def test_transcript_in_app(self):
        for size in ((64, 20), (80, 24), (140, 45)):
            app = HQ()
            async with app.run_test(size=size) as pilot:
                await pilot.pause()
                tid = chat.send(app.role_id, app.directory, "hello there")
                store.execute("UPDATE turns SET answer=?,status='sent' WHERE id=?",
                              ("**hi** back\n↳ #1 → Agent #1 · Auto · T", tid))
                app.thread = None
                app.refresh_chat()
                await pilot.pause()
                text = visible(app)
                self.assertIn("▌> hello there", text, size)
                self.assertIn("⏺ hi back", text, size)
                self.assertIn("↳ #1", text, size)
