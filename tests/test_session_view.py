import asyncio
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from rich.console import Console

from hq import bridge, session, store, worker
from hq.ui import HQ, SHORTCUTS, Detail, SessionView, session_item

TOOL_OUTPUT = "\n".join(f"line {n}" for n in range(1, 11))

CLAUDE_EVENTS = [
    {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "cwd": "/repo"},
    {"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "Plan the change"},
        {"type": "text", "text": "Checking the **repo** first."},
        {"type": "tool_use", "id": "t1", "name": "Bash",
         "input": {"command": "git status", "description": "Show status"}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": TOOL_OUTPUT},
    ]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t2", "name": "Edit", "input": {
            "file_path": "/repo/a.py", "old_string": "x = 1", "new_string": "x = 2"}},
        {"type": "tool_use", "id": "t3", "name": "Read", "input": {"file_path": "/repo/b.py"}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t2", "is_error": True,
         "content": [{"type": "text", "text": "File has not been read yet"}]},
        {"type": "tool_result", "tool_use_id": "t3", "content": "print('b')"},
    ]}},
    {"type": "result", "subtype": "error_during_execution", "is_error": True,
     "result": "Ran out of turns",
     "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "git push"}}]},
]

OPENCODE_LINES = [
    json.dumps({"type": "step_start", "part": {}}),
    json.dumps({"type": "text", "part": {"text": "Reading the config"}}),
    json.dumps({"type": "tool_use", "part": {"tool": "read", "callID": "c1", "state": {
        "status": "completed", "input": {"filePath": "/repo/hq.toml"}, "output": TOOL_OUTPUT}}}),
    json.dumps({"type": "tool_use", "part": {"tool": "bash", "callID": "c2", "state": {
        "status": "error", "input": {"command": "make test"}, "error": "exit 2"}}}),
    "\x1b[93m! \x1b[0mpermission requested: bash (rm -rf build); auto-rejecting",
    json.dumps({"type": "error", "error": {"message": "Model is unavailable."}}),
]


def plain(items, expanded=False, width=100):
    console = Console(width=width, record=True, color_system=None, file=io.StringIO())
    for item in items:
        console.print(session_item(item, expanded))
    return console.export_text()


def visible(app):
    return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


class Rendering(unittest.TestCase):
    def test_claude_stream_json(self):
        transcript = session.Transcript()
        for event in CLAUDE_EVENTS:
            transcript.feed(json.dumps(dict(event, session_id="s1")), "claude")
        text = plain(transcript.items)
        for expected in ("Session s1 · claude-opus-5-5 · /repo", "✻ Plan the change",
                         "● Checking the repo first.", "● Bash(git status)",
                         "description: Show status", "⎿  line 1", "… +7 lines (x to expand)",
                         "Edit(/repo/a.py)", "old_string: x = 1", "new_string: x = 2",
                         "File has not been read yet", "Read(/repo/b.py)", "print('b')",
                         "Permission denied: Bash (git push)", "Ran out of turns"):
            self.assertIn(expected, text)
        self.assertNotIn("line 10", text)
        self.assertIn("line 10", plain(transcript.items, expanded=True))
        results = [i for i in transcript.items if i["kind"] == "result"]
        self.assertTrue(results[0]["adjacent"])
        self.assertTrue(results[1]["error"])
        # Parallel calls: the Edit result is not next to its call, so it is labelled.
        self.assertFalse(results[1]["adjacent"])
        self.assertEqual(results[1]["call"]["name"], "Edit")

    def test_opencode_events_and_gaps(self):
        transcript = session.Transcript()
        for line in OPENCODE_LINES:
            transcript.feed(line, "opencode")
        text = plain(transcript.items)
        for expected in ("● Reading the config", "● read(/repo/hq.toml)", "⎿  line 1",
                         "… +7 lines", "● bash(make test)", "exit 2",
                         "permission requested: bash (rm -rf build)", "Model is unavailable."):
            self.assertIn(expected, text)
        self.assertNotIn("\x1b", text)
        task = {"id": 3, "launch_model": "test/standard", "chosen_model": ""}
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HQ_HOME=home):
            path, kind, note = session.source(task)
            self.assertEqual((path.name, kind), ("task-3.log", "opencode"))
            self.assertIn("tool still in progress is not shown", note)
            claude = dict(task, launch_model="claude-code/opus")
            self.assertEqual(session.source(claude)[1], "claude-translated")
            self.assertIn("tool results were not recorded", session.source(claude)[2])
            session.session_path(3).write_text("")
            self.assertEqual(session.source(claude)[:2], (session.session_path(3), "claude"))

    def test_read_chunk_keeps_partial_lines_for_later(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "s.jsonl"
            path.write_bytes(b'{"a":1}\n{"b":')
            first = session.read_chunk(path)
            self.assertEqual(first["lines"], ['{"a":1}'])
            with path.open("ab") as file:
                file.write(b"2}\n")
            second = session.read_chunk(path, first["offset"])
            self.assertEqual(second["lines"], ['{"b":2}'])
            with patch.object(session, "TAIL_WINDOW", 5):
                self.assertEqual(session.read_chunk(path)["lines"], [])
                self.assertEqual(session.read_chunk(path, 999)["reset"], True)

    def test_help_sheet_lists_watch(self):
        sheet = json.dumps(SHORTCUTS)
        self.assertIn("l watch session", sheet)
        self.assertIn("x expand results", sheet)


FAKE_CLAUDE = """#!/usr/bin/env python3
import json, sys
sys.stdin.read()
for event in EVENTS:
    print(json.dumps(dict(event, session_id="c0ffee")), flush=True)
print(json.dumps({"type": "assistant", "session_id": "c0ffee", "message": {"content": [
    {"type": "text", "text": 'HQ_RESULT {"status":"done","summary":"ok"}'}]}}), flush=True)
print(json.dumps({"type": "result", "subtype": "success", "session_id": "c0ffee"}), flush=True)
"""


class Capture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        claude = self.root / "claude"
        events = [e for e in CLAUDE_EVENTS if e["type"] != "result"]
        claude.write_text(FAKE_CLAUDE.replace("EVENTS", repr(events)))
        claude.chmod(0o755)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name, HQ_CLAUDE=str(claude)))
        store.seed()

    async def test_worker_tees_raw_claude_stream_without_changing_the_task(self):
        store.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,chosen_model)
                         VALUES('Ship',1,?,'ok','claude-code/opus')""", (str(self.root),))
        task = store.claim()
        await worker.run_task(task, False, 10)
        row = store.rows("SELECT * FROM tasks")[0]
        self.assertEqual((row["status"], row["note"], row["session"]), ("done", "ok", "c0ffee"))
        raw = session.session_path(task["id"]).read_text().splitlines()
        self.assertTrue(raw[1].startswith("--- Attempt "))
        events = [json.loads(line) for line in raw[2:]]
        self.assertEqual(events[0]["type"], "system")
        self.assertEqual(events[2]["message"]["content"][0]["content"], TOOL_OUTPUT)
        # The summary log keeps its translated format.
        log = worker.log_path(task["id"]).read_text()
        self.assertNotIn("tool_result", log)
        self.assertIn('"type": "tool_use"', log)

    async def test_opencode_task_writes_no_extra_file(self):
        self.assertEqual(session.source({"id": 9, "launch_model": None, "chosen_model": ""})[1],
                         "opencode")
        self.assertFalse(session.session_path(9).exists())


class LiveView(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name, HQ_OPENCODE="/bin/false"))
        self.enterContext(patch("hq.ui.ensure_worker"))
        self.enterContext(patch("os.getcwd", return_value=temp.name))
        store.seed()

    async def asyncSetUp(self):
        asyncio.get_running_loop().slow_callback_duration = 3

    def running_task(self, model="claude-code/opus"):
        tid = store.execute(
            """INSERT INTO tasks(title,agent_id,directory,criteria,chosen_model)
               VALUES('Ship',1,?,'ok',?)""", (str(self.root), model))
        store.claim()
        store.execute("UPDATE tasks SET launch_model=?,session='c0ffee' WHERE id=?", (model, tid))
        return tid

    def append(self, path, *events):
        with path.open("a") as file:
            for event in events:
                file.write((event if isinstance(event, str) else json.dumps(event)) + "\n")

    async def wait_for(self, pilot, app, text, tries=20):
        for _ in range(tries):
            await pilot.pause(0.1)
            if text in visible(app):
                return
        self.fail(f"{text!r} not shown:\n{visible(app)}")

    async def open_view(self, pilot, app, tid):
        app.push_screen(Detail(tid))
        await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        self.assertIsInstance(app.screen, SessionView)

    async def test_follows_claude_session_live_and_read_only(self):
        tid = self.running_task()
        path = session.session_path(tid)
        self.append(path, "--- Attempt now ---", CLAUDE_EVENTS[0], CLAUDE_EVENTS[1])
        before = path.read_bytes()
        app = HQ()
        spawn = AsyncMock()
        with (patch("asyncio.create_subprocess_exec", spawn),
              patch("hq.backends.resume_command") as resume,
              patch.object(HQ, "write", AsyncMock()) as write,
              patch.object(store, "transition") as transition):
            async with app.run_test(size=(80, 24)) as pilot:
                await self.open_view(pilot, app, tid)
                await self.wait_for(pilot, app, "Bash(git status)")
                self.assertIn("read only", visible(app))
                self.assertIn("following", visible(app))
                # New events appear while the task runs, without reopening the view.
                self.append(path, CLAUDE_EVENTS[2])
                await self.wait_for(pilot, app, "… +7 lines")
                await pilot.press("x")
                await self.wait_for(pilot, app, "line 10")
                for n in range(30):
                    self.append(path, {"type": "assistant", "message": {"content": [
                        {"type": "text", "text": f"progress {n}"}]}})
                await self.wait_for(pilot, app, "progress 29")
                log = app.screen.pane
                self.assertGreater(log.max_scroll_y, 0)
                # Scrolled up: new events don't drag the view; G resumes following.
                await pilot.press("g", "g")
                self.append(path, {"type": "assistant", "message": {"content": [
                    {"type": "text", "text": "late news"}]}})
                await pilot.pause(0.8)
                self.assertEqual(log.scroll_y, 0)
                self.assertIn("paused, G to follow", visible(app))
                await pilot.press("G")
                await self.wait_for(pilot, app, "late news")
                await pilot.pause(0.6)
                self.assertEqual(log.scroll_y, log.max_scroll_y)
                self.assertIn("following", visible(app))
                await pilot.press("q")
                await pilot.pause()
                self.assertIsInstance(app.screen, Detail)
        spawn.assert_not_called()
        resume.assert_not_called()
        write.assert_not_called()
        transition.assert_not_called()
        self.assertTrue(path.read_bytes().startswith(before))
        self.assertEqual(store.rows("SELECT status FROM tasks WHERE id=?", (tid,))[0]["status"],
                         "running")

    async def test_opencode_session_shows_gap(self):
        tid = self.running_task("test/standard")
        self.append(worker.log_path(tid), *OPENCODE_LINES)
        app = HQ()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.open_view(pilot, app, tid)
            await self.wait_for(pilot, app, "read(/repo/hq.toml)")
            screen = visible(app)
            self.assertIn("OpenCode JSON events", screen)
            self.assertIn("Gap: OpenCode emits a tool call once it has finished", screen)
            self.assertIn("Model is unavailable.", screen)

    async def test_layout_at_standard_sizes(self):
        tid = self.running_task()
        self.append(session.session_path(tid), *CLAUDE_EVENTS[:3])
        for size in ((64, 20), (80, 24), (140, 45)):
            app = HQ()
            async with app.run_test(size=size) as pilot:
                app.push_screen(Detail(tid))
                await pilot.pause()
                self.assertIn("Watch l", visible(app), size)
                await pilot.press("l")
                await self.wait_for(pilot, app, "Bash(git status)")
                screen = visible(app)
                lines = screen.splitlines()
                self.assertEqual(len(lines), size[1], size)
                self.assertTrue(all(len(line) <= size[0] for line in lines), size)
                self.assertIn(f"Session · #{tid}", screen, size)
                self.assertIn("Read only", screen, size)
                self.assertIn("G follow", screen, size)
                await pilot.press("escape")
                await pilot.pause()
                self.assertIsInstance(app.screen, Detail)

    async def test_cloud_view_only_requests_session_reads(self):
        tid = self.running_task()
        self.append(session.session_path(tid), CLAUDE_EVENTS[1])
        calls = []

        class FakeCloud:
            logs = {}
            home = "/remote"

            async def request(self, action="sync", *, tid=None, **data):
                calls.append(action)
                if action == "session":
                    return bridge.session_chunk(data)
                return None

            def rows(self, sql, args=()):
                return store.rows(sql, args)

        app = HQ()
        cloud = FakeCloud()
        async with app.run_test(size=(80, 24)) as pilot:
            app.cloud = cloud
            screen = SessionView(tid)
            app.push_screen(screen)
            await self.wait_for(pilot, app, "Bash(git status)")
            app.cloud = None
        self.assertEqual(set(calls), {"session"})


if __name__ == "__main__":
    unittest.main()
