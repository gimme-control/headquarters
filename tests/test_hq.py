import asyncio
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import chat, memory, store
from hq.ui import HQ, Form
from hq.worker import run_task


class HQTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"HQ_HOME": self.temp.name})
        self.env.start()
        store.seed()

    async def asyncSetUp(self):
        asyncio.get_running_loop().slow_callback_duration = 3

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def task(self, directory=None, priority=2):
        return store.execute(
            "INSERT INTO tasks(title,agent_id,directory,criteria,priority) VALUES (?,1,?,?,?)",
            ("Check result", directory or self.temp.name, "Show evidence", priority),
        )

    async def test_claim_serializes_directory_and_prioritizes(self):
        first = self.task(priority=3)
        second = self.task(priority=1)
        third = self.task(directory="/other", priority=2)
        self.assertEqual(store.claim()["id"], second)
        self.assertEqual(store.claim()["id"], third)
        self.assertIsNone(store.claim())
        store.transition(second, "review")
        self.assertEqual(store.claim()["id"], first)

    async def test_worker_success_error_and_timeout(self):
        executable = Path(self.temp.name) / "fake-opencode"
        executable.write_text(
            '#!/usr/bin/env python3\nimport json\nprint(json.dumps({"type":"text","sessionID":"ses_test","part":{"text":"Evidence: verified"}}))\n'
        )
        executable.chmod(0o755)
        with patch.dict(os.environ, {"HQ_OPENCODE": str(executable)}):
            tid = self.task()
            await run_task(store.claim(), False, 5)
            task = store.rows("SELECT * FROM tasks WHERE id=?", (tid,))[0]
            self.assertEqual(task["status"], "review")
            self.assertEqual(task["session"], "ses_test")
            executable.write_text("#!/usr/bin/env python3\nraise SystemExit(1)\n")
            tid = self.task()
            await run_task(store.claim(), False, 5)
            self.assertEqual(
                store.rows("SELECT status FROM tasks WHERE id=?", (tid,))[0]["status"], "blocked"
            )
            executable.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n")
            tid = self.task()
            await run_task(store.claim(), False, 0.1)
            self.assertEqual(
                store.rows("SELECT status FROM tasks WHERE id=?", (tid,))[0]["status"], "blocked"
            )

    async def test_ui_forms_and_task_creation(self):
        from textual.widgets import Input, TabbedContent, TextArea

        app = HQ()
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.press("n")
            await pilot.pause()
            self.assertIsInstance(app.screen, Form)
            app.screen.query_one("#title", Input).value = "Validate UX"
            app.screen.query_one("#directory", Input).value = self.temp.name
            app.screen.query_one("#criteria", TextArea).load_text("All five tabs render")
            app.screen.query_one("#save").press()
            await pilot.pause()
            self.assertEqual(len(store.rows("SELECT * FROM tasks")), 1)
            tabs = app.query_one(TabbedContent)
            for name in ("tasks", "decisions", "context", "briefing"):
                tabs.active = name
                await pilot.pause()

    async def test_small_terminal_assignment_and_validation(self):
        from textual.widgets import Input, TextArea

        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("n")
            visible = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
            self.assertNotIn("Chief of Staff", visible)
            self.assertIn("High", visible)
            self.assertIn("Save", visible)
            app.screen.query_one("#title", Input).value = "Measure latency"
            await pilot.press("ctrl+s")
            self.assertIsInstance(app.screen, Form)
            self.assertFalse(app.screen.query("#agent"))
            app.screen.query_one("#criteria", TextArea).load_text("Report p95")
            await pilot.press("ctrl+s")
            self.assertEqual(
                store.rows("SELECT title,agent_id FROM tasks"),
                [{"title": "Measure latency", "agent_id": 1}],
            )

    async def test_prompt_queues_chat_without_creating_task(self):
        from textual.widgets import TabbedContent, TextArea

        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            with patch("hq.ui.ensure_worker"):
                await pilot.press("slash", "a", "2", "q", "enter")
            self.assertEqual(
                store.rows("SELECT agent_id,question FROM turns"), [{"agent_id": 1, "question": "a2q"}]
            )
            self.assertEqual(app.query_one("#prompt", TextArea).text, "")
            self.assertIn("a2q", "\n".join(s.text for s in app.screen._compositor.render_strips()))
            with patch.object(app, "action_suspend_process") as suspend:
                await pilot.press("ctrl+z")
                suspend.assert_called_once()
            await pilot.press("escape", "4")
            self.assertNotEqual(app.query_one(TabbedContent).active, "context")
            self.assertFalse(store.rows("SELECT * FROM tasks"))

    async def test_long_prompt_wraps_and_grows_composer(self):
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("slash")
            prompt = app.query_one("#prompt")
            composer = app.query_one("#composer")
            before = composer.region.height
            prompt.insert("x" * 180)
            await pilot.pause()
            self.assertEqual(prompt.max_scroll_x, 0)
            self.assertGreater(prompt.content_size.height, 1)
            self.assertGreater(composer.region.height, before)
            prompt.insert("y" * 600)
            await pilot.pause()
            self.assertEqual(prompt.size.height, 6)
            self.assertGreater(prompt.max_scroll_y, 0)
            prompt.load_text("")
            await pilot.pause()
            self.assertEqual(composer.region.height, before)

    async def test_multiline_send(self):
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("i", "a", "ctrl+j", "b", "shift+enter", "c")
            self.assertFalse(store.rows("SELECT * FROM turns"))
            with patch("hq.ui.ensure_worker"):
                await pilot.press("enter")
            self.assertEqual(store.rows("SELECT question FROM turns"), [{"question": "a\nb\nc"}])
            self.assertEqual(app.query_one("#prompt").text, "")

    async def test_chat_column_centered_at_80x24_and_140x45(self):
        chat.send(1, os.getcwd(), "Center the column")
        store.execute("UPDATE turns SET status='sent', answer='Centered'")
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            for width, height in ((80, 24), (140, 45)):
                await pilot.resize_terminal(width, height)
                await pilot.pause()
                conversation = app.query_one("#conversation")
                composer = app.query_one("#composer")
                self.assertTrue(conversation.display)
                for widget in (conversation, composer):
                    region = widget.region
                    self.assertAlmostEqual(region.x + region.width / 2, width / 2, delta=0.5)
                self.assertEqual(conversation.region.width, composer.region.width)

    async def test_thinking_spinner_starts_and_stops(self):
        chat.send(1, os.getcwd(), "Spin please")
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            self.assertIsNotNone(app._spin_timer)
            text = lambda: "\n".join(x.text for x in app.screen._compositor.render_strips())
            before = app._frame
            await pilot.pause(0.5)
            self.assertGreater(app._frame, before)
            self.assertIn("Queued", text())
            store.execute("UPDATE turns SET status='running'")
            app.refresh_chat()
            await pilot.pause()
            self.assertIn("Thinking", text())
            store.execute("UPDATE turns SET status='sent', answer='Done'")
            app.refresh_chat()
            await pilot.pause()
            self.assertIsNone(app._spin_timer)
            self.assertFalse(app._waiting)
            frame = app._frame
            await pilot.pause(0.4)
            self.assertEqual(app._frame, frame)

    async def test_no_hq_label_by_composer_and_layouts(self):
        chat.send(1, os.getcwd(), "Layout")
        store.execute("UPDATE turns SET status='sent', answer='ok'")
        app = HQ()
        async with app.run_test(size=(64, 20)) as pilot:
            for size in ((64, 20), (80, 24), (140, 45)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                role = str(app.query_one("#role").renderable)
                self.assertNotIn("HQ", role)
                self.assertIn("Ctrl+T", role)
                composer = app.query_one("#composer")
                self.assertLessEqual(composer.region.right, size[0])
                self.assertLessEqual(composer.region.bottom, size[1])

    async def test_model_picker_and_queued_chat(self):
        from hq.chat import send

        app = HQ()
        with patch("hq.ui.available_models", return_value=["test/fast", "test/deep"]):
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("i", "ctrl+t", "d", "e", "enter")
                self.assertEqual(app.roles[1]["model"], "test/deep")
                send(1, self.temp.name, "First")
                await pilot.press("ctrl+t", "enter")
                self.assertEqual(app.roles[1]["model"], "")
                self.assertEqual(store.claim_turn()["model"], "test/deep")
                await pilot.press("escape", "n", "ctrl+t", "f", "enter")
                self.assertEqual(app.screen.query_one("#model").value, "test/fast")

    async def test_chat_delegation_and_notification(self):
        from hq.chat import run_turn, send

        store.execute("INSERT INTO agents(name,instructions) VALUES ('CTO','Legacy')")
        exe = Path(self.temp.name) / "fake"
        exe.write_text("""#!/usr/bin/env python3
import sys, json
text = "Let's discuss." if "--session" not in sys.argv else 'HQ_TASK {"agent":"CTO","title":"Profile latency","criteria":"Report p95","model":"test/fast#low"}'
print(json.dumps({"sessionID":"ses_chat","type":"text","part":{"text":text}}))
""")
        exe.chmod(0o755)
        with patch.dict(os.environ, {"HQ_OPENCODE": str(exe)}):
            send(1, self.temp.name, "Let's think")
            await run_turn(store.claim_turn(), 5)
            self.assertFalse(store.rows("SELECT * FROM tasks"))
            send(1, self.temp.name, "Have the CTO do that with test/fast#low")
            await run_turn(store.claim_turn(), 5)
        task = store.claim()
        self.assertEqual(task["agent_id"], 2)
        self.assertEqual(task["model"], "test/fast#low")
        self.assertEqual(store.rows("SELECT model FROM agents WHERE id=2")[0]["model"], "")
        self.assertEqual(task["directory"], self.temp.name)
        self.assertEqual(task["criteria"], "Report p95")
        self.assertFalse(task["session"])
        store.transition(task["id"], "review")
        self.assertIn(
            "Profile latency", store.rows("SELECT * FROM notices ORDER BY id DESC")[0]["message"]
        )

    def test_chat_session_isolation(self):
        from hq.chat import send

        send(1, self.temp.name, "A")
        send(1, self.temp.name, "B")
        store.execute("INSERT INTO agents(name,instructions) VALUES ('Legacy','Saved')")
        send(2, self.temp.name, "C")
        self.assertEqual(store.claim_turn()["question"], "A")
        self.assertEqual(store.claim_turn()["question"], "C")
        self.assertIsNone(store.claim_turn())

    async def test_invalid_assignment_is_rejected_without_dropping_valid_ones(self):
        from hq.chat import run_turn, send

        async def malformed(*args, on_text, **kwargs):
            on_text('HQ_TASK {"title":"Check","criteria":"Verify"}')
            on_text('HQ_TASK {"agent":"missing","title":"Check","criteria":"Verify"}')

        send(1, self.temp.name, "Delegate two tasks")
        with patch("hq.chat.invoke", malformed):
            await run_turn(store.claim_turn(), 5)
        self.assertEqual(len(store.rows("SELECT * FROM tasks")), 1)
        turn = store.rows("SELECT status,answer FROM turns")[0]
        self.assertEqual(turn["status"], "sent")
        self.assertIn("Rejected task · Unknown legacy agent", turn["answer"])

    async def test_inbox_opens_completed_work_from_chat(self):
        from hq.chat import send

        send(1, os.getcwd(), "Check that result")
        tid = self.task()
        store.transition(tid, "review")
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("m", "enter")
            self.assertEqual(app.screen.tid, tid)
            await pilot.press("q", "b")
            self.assertTrue(app.query_one("#attention").display)
            await pilot.press("b")
            self.assertTrue(app.query_one("#conversation").display)

    async def test_vim_navigation_and_search(self):
        from textual.widgets import DataTable, TabbedContent

        for i in range(25):
            store.execute(
                "INSERT INTO tasks(title,agent_id,directory,criteria) VALUES (?,1,'.','ok')",
                (f"GPU {i}" if i in (3, 17) else f"CPU {i}",),
            )
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("l", "l", "j", "j", "k")
            table = app.query_one("#task-table", DataTable)
            self.assertEqual(table.cursor_row, 1)
            await pilot.press("G")
            self.assertEqual(table.cursor_row, 24)
            await pilot.press("g", "g", "ctrl+d")
            self.assertTrue(0 < table.cursor_row < 24)
            await pilot.press("ctrl+u", "slash", "g", "p", "u", "enter")
            self.assertEqual(table.cursor_row, 3)
            await pilot.press("n")
            self.assertEqual(table.cursor_row, 17)
            await pilot.press("N", "enter")
            self.assertEqual(app.screen.tid, 4)
            await pilot.press("q", "h")
            self.assertEqual(app.query_one(TabbedContent).active, "decisions")

    async def test_agent_markdown_in_chat_and_evidence(self):
        from hq.chat import send
        from hq.worker import log_path

        send(1, os.getcwd(), "Keep **my input** literal")
        reply = "**Verified** result\n\n- Latency `18ms`\n\n```\n**literal code**\n```"
        store.execute("UPDATE turns SET status='sent', answer=?", (reply,))
        tid = self.task()
        store.transition(tid, "review")
        log_path(tid).write_text(reply)
        app = HQ()
        async with app.run_test(size=(100, 36)) as pilot:
            for view in ("chat", "evidence"):
                if view == "evidence":
                    await pilot.press("b", "enter")
                await pilot.pause()
                strips = app.screen._compositor.render_strips()
                visible = "\n".join(line.text for line in strips)
                if view == "chat":
                    self.assertIn("**my input**", visible)
                self.assertNotIn("**Verified**", visible)
                self.assertIn("**literal code**", visible)
                self.assertIn("18ms", visible)
                self.assertTrue(
                    any("Verified" in s.text and s.style.bold for line in strips for s in line)
                )

    async def test_chat_scroll_follows_only_at_bottom(self):
        from hq.chat import send

        send(1, os.getcwd(), "List the results")
        store.execute("UPDATE turns SET status='running', answer=?", ("result\n" * 70,))
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            area = app.query_one("#conversation")
            await pilot.pause()
            self.assertGreater(area.max_scroll_y, 10)
            self.assertEqual(area.scroll_y, area.max_scroll_y)
            await pilot.press("k")
            await pilot.pause()
            position = area.max_scroll_y - 1
            self.assertEqual(area.scroll_y, position)
            store.execute("UPDATE turns SET answer=answer || ?", ("more\n" * 20,))
            app.refresh_chat()
            await pilot.pause()
            self.assertEqual(area.scroll_y, position)
            await pilot.press("G")
            await pilot.pause()
            store.execute("UPDATE turns SET answer=answer || ?", ("last\n" * 10,))
            app.refresh_chat()
            await pilot.pause()
            self.assertEqual(area.scroll_y, area.max_scroll_y)

    async def test_live_log_does_not_reset_reader(self):
        from hq.worker import log_path

        tid = self.task()
        store.transition(tid, "review")
        path = log_path(tid)
        path.write_text("line\n" * 100)
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("enter", "g", "g", "ctrl+d")
            log = app.screen.query_one("#log")
            position = log.scroll_y
            self.assertGreater(position, 0)
            with path.open("a") as stream:
                stream.write("new output\n" * 10)
            app.screen.reload_task()
            await pilot.pause()
            self.assertEqual(log.scroll_y, position)

    async def test_vim_insert_and_logs(self):
        from textual.widgets import TextArea

        from hq.worker import log_path

        tid = self.task()
        store.transition(tid, "review")
        log_path(tid).write_text("line\n" * 80)
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("4", "i", *"hjklqi", "escape")
            self.assertEqual(app.query_one("#prompt", TextArea).text, "hjklqi")
            await pilot.press("enter", "g", "g", "j")
            log = app.screen.query_one("#log")
            self.assertEqual(log.scroll_y, 1)
            await pilot.press("G")
            self.assertEqual(log.scroll_y, log.max_scroll_y)
            await pilot.press("q", "question_mark")
            self.assertIn("gg", "\n".join(s.text for s in app.screen._compositor.render_strips()))

    async def test_briefing_keeps_selection_and_opens_evidence(self):
        from textual.widgets import DataTable

        from hq.worker import log_path

        tid = self.task()
        store.transition(tid, "review")
        log_path(tid).write_text('{"type":"text","part":{"text":"p95 is 18ms"}}\n')
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            table = app.query_one("#attention", DataTable)
            store.transition(self.task(priority=1), "blocked")
            app.action_refresh_data()
            await pilot.pause()
            self.assertEqual(table.cursor_row, 1)
            await pilot.press("enter")
            self.assertIn(
                "p95 is 18ms", "\n".join(s.text for s in app.screen._compositor.render_strips())
            )
            app.screen.query_one("#accept").press()
            await pilot.pause()
            self.assertEqual(
                store.rows("SELECT status FROM tasks WHERE id=?", (tid,))[0]["status"], "done"
            )

    def test_renamed_role_stays_renamed(self):
        store.execute("INSERT INTO agents(name,instructions) VALUES ('Engineering','Saved')")
        store.seed()
        self.assertEqual(store.rows("SELECT name FROM agents WHERE id=2"), [{"name": "Engineering"}])

    def test_worker_process_restart_and_duplicate_protection(self):
        interrupted = self.task()
        store.claim()
        queued = self.task()
        exe = Path(self.temp.name) / "opencode"
        exe.write_text(
            '#!/bin/sh\necho \'{"type":"text","sessionID":"ses_one","part":{"text":"OK"}}\'\n'
        )
        exe.chmod(0o755)
        cmd = [sys.executable, "-m", "hq", "worker"]
        env = dict(os.environ, HQ_OPENCODE=str(exe))
        with subprocess.Popen(cmd, env=env, start_new_session=True) as worker:
            try:
                deadline = time.monotonic() + 10
                while (
                    store.rows("SELECT status FROM tasks WHERE id=?", (queued,))[0]["status"] != "review"
                ):
                    self.assertLess(time.monotonic(), deadline, "Worker failed to process queued task")
                    time.sleep(0.05)
                duplicate = subprocess.run(
                    cmd, env=env, capture_output=True, text=True, timeout=5, check=False
                )
                self.assertIn("already running", duplicate.stderr)
                stop = [sys.executable, "-m", "hq", "stop"]
                subprocess.run(stop, env=env, check=True, timeout=12, capture_output=True)
                self.assertEqual(worker.wait(timeout=3), 0)
                again = subprocess.run(
                    stop, env=env, check=True, timeout=5, capture_output=True, text=True
                )
                self.assertIn("already stopped", again.stdout)
                self.assertEqual(
                    store.rows("SELECT status FROM tasks WHERE id=?", (interrupted,))[0]["status"],
                    "blocked",
                )
            finally:
                worker.terminate()
                worker.wait(timeout=10)
        self.assertFalse(store.rows("SELECT value FROM meta WHERE key='heartbeat'"))

    def test_unanswered_decision_prevents_dispatch(self):
        tid = self.task()
        store.execute(
            "INSERT INTO decisions(question,options,task_id) VALUES ('Which?', 'A or B', ?)", (tid,)
        )
        self.assertIsNone(store.claim())

    async def test_context_from_chat_can_be_edited_and_archived(self):
        from textual.widgets import Select, TextArea

        async def reply(*args, on_text, **kwargs):
            on_text(
                'HQ_CONTEXT {"category":"Instruction","body":"Surface feedback",'
                '"involvement":"Keep me informed","quote":"Show me feedback"}'
            )

        chat.send(1, os.getcwd(), "Show me feedback")
        with patch("hq.chat.invoke", reply):
            await chat.run_turn(store.claim_turn(), 5)
        self.assertIn("Surface feedback", memory.prompt())
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            app.action_goto("context")
            await pilot.press("enter")
            app.screen.query_one("#body", TextArea).load_text("Surface enterprise feedback")
            await pilot.press("ctrl+s", "enter")
            self.assertIn("Surface enterprise feedback", memory.prompt())
            app.screen.query_one("#archived", Select).value = 1
            await pilot.press("ctrl+s")
            self.assertNotIn("enterprise feedback", memory.prompt())
            history = store.rows("SELECT * FROM revisions ORDER BY id")
            self.assertEqual(len(history), 3)
            self.assertIn("Show me feedback", history[0]["source"])

    async def test_invalid_context_line_is_rejected_alone(self):
        async def reply(*args, on_text, **kwargs):
            on_text('HQ_TASK {"title":"Check","criteria":"Verify"}')
            on_text('HQ_CONTEXT {"category":"Instruction","body":"Ship now","quote":"invented"}')

        chat.send(1, self.temp.name, "Check this")
        with patch("hq.chat.invoke", reply):
            await chat.run_turn(store.claim_turn(), 5)
        self.assertFalse(memory.active())
        self.assertEqual(len(store.rows("SELECT * FROM tasks")), 1)
        turn = store.rows("SELECT status,answer FROM turns")[0]
        self.assertEqual(turn["status"], "sent")
        self.assertIn("Rejected context", turn["answer"])

    async def test_worker_escalation_resume_and_autonomous_completion(self):
        tid = self.task()
        exe = Path(self.temp.name) / "fake"
        exe.write_text("""#!/usr/bin/env python3
import sys, json
def emit(prefix, **data):
    print(json.dumps({"type":"text","part":{"text":prefix+" "+json.dumps(data)}}))
if "EU only" not in sys.argv[-1]:
    emit("HQ_DECISION",kind="Required",question="Region?",reason="EU or US")
    emit("HQ_DECISION",kind="Proposed",question="Cache?",reason="Faster but costs more")
else:
    emit("HQ_DECISION",kind="Made",question="Database?",answer="Postgres",reason="Already available")
    emit("HQ_UPDATE",message="Latency improved")
emit("HQ_RESULT",status="done",summary="p95 measured at 10ms")
""")
        exe.chmod(0o755)
        with patch.dict(os.environ, {"HQ_OPENCODE": str(exe)}):
            await run_task(store.claim(), False, 5)
            self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "blocked")
            app = HQ()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("enter", "d")
                app.screen.query_one("#answer").load_text("EU only")
                await pilot.press("ctrl+s")
            self.assertIn("EU only", memory.prompt(tid))
            self.assertNotIn("EU only", memory.prompt())
            await run_task(store.claim(), False, 5)
        self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "done")
        self.assertEqual(
            [d["kind"] for d in store.rows("SELECT * FROM decisions ORDER BY id")],
            ["Made", "Proposed", "Made"],
        )
        self.assertTrue(store.rows("SELECT * FROM notices WHERE message='Latency improved'"))
        row = store.rows("SELECT * FROM decisions WHERE question='Database?'")[0]
        memory.answer_decision(row, "SQLite", share=True)
        self.assertIn("SQLite", memory.prompt())
        self.assertIn(
            "Postgres", store.rows("SELECT source FROM revisions ORDER BY id DESC")[0]["source"]
        )

    async def test_hq_settings_and_task_guidance_scope(self):
        tid = self.task()
        store.transition(tid, "blocked")
        store.transition(tid, "queued", "Use the test dataset")
        self.assertIn("test dataset", memory.prompt(tid))
        self.assertNotIn("test dataset", memory.prompt())
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("a")
            app.screen.query_one("#model").value = "test/other"
            await pilot.press("ctrl+s")
            self.assertEqual(app.roles[1]["model"], "test/other")

    def test_decision_gate_and_stale_retry(self):
        tid = self.task()
        store.request_decision("Region?", "A or B", tid)
        with self.assertRaises(ValueError):
            store.transition(tid, "queued")
        store.execute("UPDATE decisions SET answer='A'")
        store.transition(tid, "queued", "Proceed")
        self.assertEqual(store.claim()["id"], tid)
        with self.assertRaises(ValueError):
            store.transition(tid, "queued")
        self.assertIsNone(store.claim())

    async def test_work_view_opens_running_work(self):
        self.task()
        store.claim()
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("3", "enter")
            await pilot.pause()
            self.assertEqual(app.screen.tid, 1)
            await pilot.click("#stop")
            await pilot.pause()
            self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "stopping")

    async def test_worker_receives_objective_and_decision_and_reports_error(self):
        tid = self.task()
        store.execute("INSERT INTO objectives(title,metric) VALUES ('Latency', 'Under 20ms')")
        store.execute("UPDATE tasks SET objective_id=1")
        store.execute(
            "INSERT INTO decisions(question,options,answer,task_id) VALUES ('Region?', 'A/B', 'Mumbai', ?)",
            (tid,),
        )
        exe = Path(self.temp.name) / "fake"
        exe.write_text("""#!/usr/bin/env python3
import sys
open("prompt", "w").write(sys.argv[-1])
print('{"type":"error","error":{"message":"Expired key"}}')
""")
        exe.chmod(0o755)
        with patch.dict(os.environ, {"HQ_OPENCODE": str(exe)}):
            await run_task(store.claim(), False, 5)
        prompt = (exe.parent / "prompt").read_text()
        self.assertIn("Under 20ms", prompt)
        self.assertIn("Mumbai", prompt)
        task = store.rows("SELECT * FROM tasks")[0]
        self.assertEqual(task["status"], "blocked")
        self.assertIn("Expired key", task["note"])

    async def test_cancellation_holds_task_until_process_stops(self):
        executable = Path(self.temp.name) / "fake-opencode"
        executable.write_text(
            "#!/usr/bin/env python3\nimport time\nprint('Started', flush=True)\ntime.sleep(60)\n"
        )
        executable.chmod(0o755)
        with patch.dict(os.environ, {"HQ_OPENCODE": str(executable)}):
            tid = self.task()
            job = asyncio.create_task(run_task(store.claim(), False, 60))
            await asyncio.sleep(0.2)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
            self.assertEqual(
                store.rows("SELECT status FROM tasks WHERE id=?", (tid,))[0]["status"], "blocked"
            )


if __name__ == "__main__":
    unittest.main()
