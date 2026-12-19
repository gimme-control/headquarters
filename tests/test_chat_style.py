import io
import os
import tempfile
from datetime import datetime, timezone
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

from rich.cells import cell_len
from rich.console import Console
from textual import events

from hq import chat, learning, store, study
from hq.ui import ACCENT, DIM, GUTTER, HQ, HQ_MARK, TEXT, USER_BG, conversation, split_receipts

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
    console = Console(width=width, height=25, legacy_windows=False, record=True, force_terminal=True, color_system="truecolor", file=io.StringIO())
    for item in conversation(turns, "HQ"):
        console.print(item)
    return console.export_text(clear=False), console.export_text(styles=True)


def rgb(colour):
    return tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5))


def contrast(fg, bg):
    def luminance(colour):
        c = [v / 255 for v in rgb(colour)]
        c = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    hi, lo = sorted((luminance(fg), luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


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
        self.assertTrue(user.startswith("> "))
        self.assertTrue(any(line.startswith(HQ_MARK + " ") for line in lines))
        self.assertNotIn(HQ_MARK, user)
        # Terminal-native: markers use ANSI colours (no fixed RGB), and the user
        # marker is the accent while the HQ bullet stays in the default colour.
        self.assertEqual(USER_BG, "on grey19")
        # Only the user's message carries the background tint, not HQ's reply.
        self.assertIn("48;5;236", next(l for l in styled.splitlines() if "What next?" in l))
        self.assertFalse(any("48;" in l for l in styled.splitlines() if HQ_MARK in l))
        user_styled = next(l for l in styled.splitlines() if "What next?" in l)
        hq_line = next(l for l in styled.splitlines() if HQ_MARK in l)
        self.assertNotEqual(user_styled.split("What next?")[0], hq_line.split(HQ_MARK)[0])
        self.assertNotIn("38;2;", styled.split("Plan")[0])

    def test_reply_marker_is_single_width(self):
        # U+23FA (the old marker) is an emoji that some terminals draw two cells
        # wide while Textual reserves one, so the glyph overlapped the reply.
        self.assertNotEqual(HQ_MARK, "\u23fa")
        self.assertEqual(len(HQ_MARK), 1)
        self.assertEqual(cell_len(HQ_MARK), 1)
        self.assertNotIn(unicodedata.east_asian_width(HQ_MARK), ("W", "F"))
        self.assertNotIn("EMOJI", unicodedata.name(HQ_MARK))
        self.assertFalse(0x2300 <= ord(HQ_MARK) <= 0x23FF or ord(HQ_MARK) >= 0x1F000)

    def test_gutter_aligns_user_and_hq_text(self):
        for width in (60, 76, 136):
            plain, _ = render([turn(answer="Short reply\nsecond line")], width)
            lines = [l for l in plain.splitlines() if l.strip()]
            user = next(l for l in lines if "What next?" in l)
            hq = next(l for l in lines if l.startswith(HQ_MARK))
            self.assertEqual(user.index("What next?"), GUTTER)
            self.assertEqual(hq.index("Short reply"), GUTTER)
            self.assertEqual(hq[1:GUTTER], " " * (GUTTER - 1))
            # Continuation lines never reach into the marker gutter.
            for line in lines:
                if line not in (user, hq):
                    self.assertEqual(line[:GUTTER], " " * GUTTER, line)

    def test_palette_is_terminal_native(self):
        for colour in (ACCENT, TEXT, DIM):
            self.assertNotIn("#", colour)
        import re
        from pathlib import Path as P
        root = P(__file__).resolve().parents[1] / "hq"
        for name in ("ui.py", "ui.tcss"):
            body = (root / name).read_text()
            body = body.split('LOGO = """')[0] + body.split('""".strip()')[-1] if name == "ui.py" else body
            self.assertEqual(re.findall(r"#[0-9a-fA-F]{6}\b", body), [], name)

    def test_receipts_and_meta_dimmed_and_split(self):
        body, receipts = split_receipts(ANSWER)
        self.assertEqual(len(receipts), 2)
        self.assertNotIn("↳", body)
        plain, styled = render([turn(reported_model="model-x")])
        local_time = datetime(2026, 1, 1, 10, tzinfo=timezone.utc).astimezone().strftime("%H:%M")
        self.assertNotIn(local_time, plain)  # replies carry no timestamps
        for marker in ("↳ #3", "Rejected context", "model-x"):
            line = next(l for l in styled.splitlines() if marker in l)
            self.assertIn("\x1b[2m", line, marker)  # SGR 2 = dim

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
                self.assertIn("> hello there", text, size)
                self.assertIn(HQ_MARK + " hi back", text, size)
                self.assertIn("↳ #1", text, size)

    async def test_chat_has_no_scrollbar_but_scrolls(self):
        for size in ((64, 20), (80, 24), (140, 45)):
            app = HQ()
            async with app.run_test(size=size) as pilot:
                await pilot.pause()
                for i in range(12):
                    tid = chat.send(app.role_id, app.directory, f"question {i}")
                    store.execute("UPDATE turns SET answer=?,status='sent' WHERE id=?",
                                  ("line\n" * 4 + f"end {i}", tid))
                app.thread = None
                app.refresh_chat()
                await pilot.pause()
                area = app.query_one("#conversation")
                self.assertGreater(area.max_scroll_y, 0, size)
                self.assertEqual(area.scrollbar_size_vertical, 0, size)
                self.assertEqual(area.scrollbar_gutter.right, 0, size)
                self.assertEqual(area.content_region.width, area.region.width, size)
                # No scrollbar thumb glyphs in the column right of the transcript.
                strips = app.screen._compositor.render_strips()
                edge = area.region.right - 1
                column = "".join(strips[y].text[edge] for y in range(area.region.y, area.region.bottom))
                self.assertEqual(column.strip(), "", size)
                # Keyboard scrolling (g/G, k) still works.
                app.screen.focus_next()
                app.set_focus(None)
                await pilot.press("g", "g")
                self.assertEqual(area.scroll_y, 0, size)
                await pilot.press("G")
                self.assertEqual(area.scroll_y, area.max_scroll_y, size)
                await pilot.press("k")
                self.assertEqual(area.scroll_y, area.max_scroll_y - 1, size)
                # Mouse wheel still scrolls.
                before = area.scroll_y
                area._on_mouse_scroll_up(events.MouseScrollUp(area, 1, 1, 0, -1, 0, False, False, False))
                await pilot.pause()
                self.assertLess(area.scroll_y, before, size)

    async def test_uses_terminal_default_background(self):
        tcss = (Path(__file__).parents[1] / "hq" / "ui.tcss").read_text()
        self.assertNotIn("#101010", tcss)
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            self.assertTrue(app.ansi_color)
            self.assertEqual(app.screen.styles.background.ansi, -1)
            for name in ("#conversation", "#composer", "Tabs"):
                widget = app.query_one(name)
                self.assertEqual(widget.background_colors[1].ansi, -1, name)
            # Every blank cell is drawn with the terminal's default background.
            bad = set()
            for strip in app.screen._compositor.render_strips():
                for segment in strip:
                    bg = segment.style.bgcolor if segment.style else None
                    if segment.text.strip() == "" and bg is not None and not bg.is_default:
                        bad.add(str(bg))
            self.assertFalse(bad & {"#101010", "color(233)"}, bad)
            plain_rows = [s for s in app.screen._compositor.render_strips() if s.text.strip() == ""]
            self.assertTrue(plain_rows)
            for strip in plain_rows:
                for segment in strip:
                    bg = segment.style.bgcolor if segment.style else None
                    self.assertTrue(bg is None or bg.is_default, (bg, segment))


def learn_turn(**kw):
    return turn(**{"question": "Use cache?", "mode": "ask", **kw})


def sgr_before(styled, text):
    """The escape codes that open the run of `text` on its line."""
    import re
    line = next(l for l in styled.splitlines() if text in l)
    return re.search(r"((?:\x1b\[[\d;]*m)+)" + re.escape(text), line).group(1)


class LearnStyle(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, HQ_HOME=temp.name)
        env.start()
        self.addCleanup(env.stop)
        store.seed()

    def test_learn_user_text_matches_chat_highlight(self):
        content, _ = study.discussion([learn_turn()])
        console = Console(width=80, record=True, force_terminal=True, color_system="truecolor", file=io.StringIO())
        for item in content:
            console.print(item)
        plain, styled = console.export_text(clear=False), console.export_text(styles=True)
        user = next(l for l in plain.splitlines() if "Use cache?" in l)
        self.assertTrue(user.startswith("> "), user)
        self.assertEqual(user.index("Use cache?"), GUTTER)
        # Same highlight run as a Chat user message.
        _, chat_styled = render([turn(question="Use cache?")])
        self.assertIn("48;5;236", sgr_before(styled, "Use cache?"))
        self.assertEqual(sgr_before(styled, "Use cache?"), sgr_before(chat_styled, "Use cache?"))
        # HQ's lesson label is not highlighted.
        label = next(l for l in styled.splitlines() if "Learn" in l and "Use cache?" not in l)
        self.assertNotIn("48;", label)

    def test_learn_question_and_reply_stay_distinct(self):
        older = learn_turn(question="Second?", answer="Plain reply here")
        content, _ = study.discussion([learn_turn(), older])
        console = Console(width=80, record=True, force_terminal=True, color_system="truecolor", file=io.StringIO())
        for item in content:
            console.print(item)
        plain, styled = console.export_text(clear=False), console.export_text(styles=True)
        reply = next(l for l in plain.splitlines() if "Plain reply here" in l)
        self.assertFalse(reply.startswith("> "))
        self.assertNotIn("48;", next(l for l in styled.splitlines() if "Plain reply here" in l))
        self.assertTrue(next(l for l in plain.splitlines() if "Second?" in l).startswith("> "))

    def test_learn_highlight_contrast(self):
        # Default text (terminal foreground) on the highlight; #2d2d2d is the spec value,
        # #303030 is what the Chat highlight `on grey19` resolves to.
        for bg in ("#2d2d2d", "#303030"):
            self.assertGreaterEqual(contrast("#ffffff", bg), 4.5, bg)

    async def test_learn_user_text_in_app_at_sizes(self):
        for size in ((64, 20), (80, 24), (140, 45)):
            app = HQ()
            with patch("hq.ui.ensure_worker"):
                async with app.run_test(size=size) as pilot:
                    await pilot.pause()
                    if size == (64, 20):
                        store.execute(
                            """INSERT INTO tasks(title,agent_id,directory,criteria,status,session)
                               VALUES('Lookup',1,?,'Measure p95','running','s')""",
                            (os.environ["HQ_HOME"],),
                        )
                    store.execute("UPDATE turns SET status='sent' WHERE status IN ('queued','running','stopping')")
                    learning.send("task:1", "Use cache?")
                    app.learn("task:1")
                    await pilot.pause()
                    text = visible(app)
                    self.assertIn("> Use cache?", text, size)
                    strips = app.screen._compositor.render_strips()
                    self.assertTrue(all(strip.cell_length <= size[0] for strip in strips), size)
                    row = next(s for s in strips if "Use cache?" in s.text)
                    bg = [seg.style.bgcolor.name for seg in row if seg.style and "Use cache?" in seg.text]
                    self.assertEqual(bg, ["grey19"], size)
                    self.assertTrue(row.cell_length <= size[0])

