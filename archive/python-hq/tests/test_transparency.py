import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import chat, memory, store, worker
from hq.ui import HQ


def visible(app):
    return "\n".join(line.text for line in app.screen._compositor.render_strips())


class Transparency(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.exe = Path(temp.name) / "fake"
        env = patch.dict(os.environ, HQ_HOME=temp.name, HQ_OPENCODE=str(self.exe))
        env.start()
        self.addCleanup(env.stop)
        store.seed()

    def task(self):
        return store.execute(
            "INSERT INTO tasks(title,agent_id,directory,criteria) VALUES('Profile',1,?,'Measure')",
            (str(self.exe.parent),),
        )

    def fake(self, events, wait=False):
        self.exe.write_text("""#!/usr/bin/env python3
import sys, time
if sys.argv[1] == 'models':
    print('test/requested')
    raise SystemExit
""" + "".join(
            f"print({json.dumps(event)!r}, flush=True)\n" for event in events
        ) + ("time.sleep(30)\n" if wait else ""))
        self.exe.chmod(0o755)

    async def test_live_work_and_execution_identity(self):
        self.task()
        store.execute("UPDATE agents SET name='Analyst',model='test/requested'")
        self.fake([
            {"type": "step_start", "sessionID": "ses_test",
             "part": {"providerID": "test", "modelID": "actual"}},
            {"type": "tool_use", "part": {"tool": "grep", "state": {"status": "running"}}},
        ], wait=True)
        job = asyncio.create_task(worker.run_task(store.claim(), False, 120))
        try:
            app = HQ()
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("3")
                app.action_refresh_data()
                await pilot.pause()
                self.assertIn("grep", visible(app))
                await pilot.press("enter")
                for label in ("Agent #1", "test/actual", "Running", "grep", "Stop"):
                    self.assertIn(label, visible(app))
                await pilot.press("s")
                self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "stopping")
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        store.execute("UPDATE agents SET name='Other',model='test/other'")
        store.seed()
        app = HQ()
        async with app.run_test(size=(100, 32)) as pilot:
            await pilot.press("3", "enter")
            self.assertIn("Agent #1", visible(app))
            self.assertIn("test/actual", visible(app))
            self.assertNotIn("test/other", visible(app))

    async def test_long_result_layout_and_keyboard_retry(self):
        self.task()
        store.execute("UPDATE tasks SET status='done',criteria=?,note=?,session='ses_test'",
                      ("criteria\n" * 30, "Verified 42",))
        worker.log_path(1).write_text("log line\n" * 60)
        for size in ((140, 45), (80, 24), (64, 20)):
            app = HQ()
            async with app.run_test(size=size) as pilot:
                await pilot.press("3", "enter")
                self.assertIn("Verified 42", visible(app))
                self.assertIn("Back", visible(app))
                self.assertIn("log line", visible(app))
                await pilot.press("g", "g", "j")
                self.assertEqual(app.screen.query_one("#log").scroll_y, 1)
                await pilot.press("r")
                self.assertIn("Retry task", visible(app))
                await pilot.press("escape")

    async def test_decision_context_is_authoritative(self):
        tid = self.task()
        store.request_decision("Region?", "Availability", tid)
        memory.answer_decision(store.rows("SELECT * FROM decisions")[0], "old-region", resume=True)
        with store.connect() as db:
            memory.remember(db, dict(memory.active(tid)[0], body="new-region"), "You")
        task = store.claim()
        self.assertNotIn("old-region", worker.task_prompt(task))
        self.assertIn("new-region", worker.task_prompt(task))
        with store.connect() as db:
            memory.remember(db, dict(memory.active(tid)[0], archived=True), "You")
        self.assertNotIn("new-region", worker.task_prompt(task))
        self.assertNotIn("old-region", chat.context(dict(task, question="Continue")))

    async def test_needs_you_stops_before_process_exit_and_shows_verbatim(self):
        self.task()
        report = ("HQ_REPORT needs-you\nSubject: Region?\n"
                  "EU for latency, US for cost. I recommend EU.\nHQ_END")
        self.fake([{"type": "text", "part": {"text": report}}], wait=True)
        await worker.run_task(store.claim(), False, 1)
        task = store.rows("SELECT status,note FROM tasks")[0]
        self.assertEqual(task["status"], "blocked")
        self.assertTrue(task["note"].startswith("Region?"))
        app = HQ()
        async with app.run_test(size=(100, 24)) as pilot:
            await pilot.press("2")
            await pilot.pause()
            self.assertIn("Needs you", visible(app))
            self.assertIn("Region?", visible(app))
            self.assertIn("I recommend EU.", visible(app))

    async def test_link_chat_gate_to_assignment_only(self):
        async def reply(*args, on_text, **kwargs):
            on_text('HQ_TASK {"key":"ship","title":"Release","criteria":"Check"}')
            on_text('HQ_DECISION {"kind":"Required","task":"ship","question":"When?",'
                    '"reason":"Avoid peak hours"}')
            on_text('HQ_TASK {"title":"Investigate","criteria":"Report"}')

        chat.send(1, str(self.exe.parent), "Prepare release and investigate")
        with patch("hq.chat.invoke", reply):
            await chat.run_turn(store.claim_turn(), 5)
        self.assertEqual(store.claim()["title"], "Investigate")
        self.assertEqual(store.rows("SELECT task_id FROM decisions")[0]["task_id"], 1)

    async def test_context_archive_restore_keys_and_scope(self):
        with store.connect() as db:
            memory.remember(db, dict(category="Preference", body="Pricing", involvement="Involve me"), "You")
        store.execute("INSERT INTO task_context(task_id,entry) VALUES (?,1)", (self.task(),))
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            app.action_goto("context")
            await pilot.press("x")
            self.assertNotIn("Pricing", memory.prompt())
            await pilot.press("v", "x", "v", "enter")
            self.assertIn("Pricing", visible(app))
            await pilot.press("ctrl+j", "ctrl+j", "enter", "up", "enter", "ctrl+s")
        prompt = worker.task_prompt(store.claim())
        self.assertIn("Keep me informed", prompt.split("Current Context:")[1])
        self.assertNotIn("Involve me", prompt.split("Current Context:")[1])

    async def test_last_report_wins_and_unknown_status_blocks(self):
        self.task()
        self.fake([{"type": "text", "part": {"text": "\n".join([
            "HQ_REPORT done", "Subject: First try", "HQ_END",
            "HQ_REPORT finished", "Subject: Second try", "HQ_END",
        ])}}])
        await worker.run_task(store.claim(), False, 3)
        task = store.rows("SELECT status,note FROM tasks")[0]
        self.assertEqual((task["status"], task["note"]), ("blocked", "Second try"))
        self.assertEqual([r["message"] for r in store.rows("SELECT message FROM findings")],
                         ["Second try"])

    async def test_next_attempt_receives_only_current_subjects(self):
        tid = self.task()
        with store.connect() as db:
            for category, level in zip(("Company", "Objective", "Instruction", "Preference"), memory.LEVELS):
                memory.remember(db, dict(category=category, body=category+" topic", involvement=level), "You")
            # HQ explicitly selected these entries for this assignment.
            db.execute("INSERT INTO task_context SELECT ?,id FROM context", (tid,))
        self.exe.write_text("""#!/usr/bin/env python3
import json, sys
entries = json.loads(sys.argv[-1].split('Current Context:\\n')[1].splitlines()[0])
print(json.dumps({'type':'text','part':{'text':json.dumps({e['body']:e.get('involvement','Default') for e in entries})}}))
""")
        self.exe.chmod(0o755)
        await worker.run_task(store.claim(), False, 3)
        self.assertEqual(json.loads(worker.evidence(tid))["Preference topic"], "Involve me")
        store.transition(tid, "queued")
        with store.connect() as db:
            for entry in memory.active():
                memory.remember(db, dict(entry, body=entry["body"]+" updated",
                                         involvement="Handle it", archived=entry["category"]=="Objective"), "You")
        store.seed()
        await worker.run_task(store.claim(), False, 3)
        self.assertEqual(json.loads(worker.evidence(tid)), {
            "Company topic updated": "Handle it", "Instruction topic updated": "Handle it",
            "Preference topic updated": "Handle it",
        })

    async def test_keyboard_reads_long_summary_without_moving_log(self):
        self.task()
        store.execute("UPDATE tasks SET criteria=?", ("test\n" * 80 + "end criteria",))
        worker.log_path(1).write_text("line\n" * 80)
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("3", "enter", "g", "g", "f", "G")
            self.assertIn("end criteria", visible(app))
            self.assertEqual(app.screen.query_one("#log").scroll_y, 0)
            await pilot.press("f", "j")
            self.assertEqual(app.screen.query_one("#log").scroll_y, 1)

    async def test_routing_failure_is_not_a_model_run(self):
        self.task()
        store.execute("UPDATE tasks SET chosen_model='test/missing'")
        with patch("hq.routing.inventory", return_value=["test/other"]):
            await worker.run_task(store.claim(), False, 3)
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("3", "enter")
            self.assertIn("Not launched", visible(app))
            self.assertIn("test/missing", visible(app))

    async def test_process_error_keeps_the_report_but_cannot_complete_work(self):
        self.task()
        self.fake([{"type": "text", "part": {"text": "HQ_REPORT done\nSubject: finished\nHQ_END"}},
                   {"type": "error", "error": {"message": "provider disconnected"}}])
        await worker.run_task(store.claim(), False, 3)
        task = store.rows("SELECT status,note FROM tasks")[0]
        self.assertEqual(task["status"], "blocked")
        self.assertIn("provider disconnected", task["note"])
        self.assertEqual(store.rows("SELECT message,status FROM findings"),
                         [{"message": "finished", "status": "done"}])

    async def test_older_terminal_replay_does_not_replace_completed_result(self):
        def stream(timestamp, status, summary):
            return [
                dict(type="step_start", timestamp=timestamp, sessionID="ses_a", part={}),
                dict(type="text", timestamp=timestamp+1, sessionID="ses_a",
                     part={"text": f"HQ_REPORT {status}\nSubject: {summary}\nHQ_END"}),
                dict(type="step_finish", timestamp=timestamp+2, sessionID="ses_a",
                     part={"reason": "stop"}),
            ]

        # An older replayed success is ignored; a failure never is; a newer report wins.
        for when, status, expected in [(10, "done", ("done", "Latest proof")),
                                       (10, "blocked", ("blocked", "Other proof")),
                                       (30, "done", ("done", "Other proof"))]:
            tid = self.task()
            self.fake(stream(20, "done", "Latest proof") + stream(when, status, "Other proof"))
            await worker.run_task(store.claim(), False, 3)
            row = store.rows("SELECT status,note FROM tasks WHERE id=?", (tid,))[0]
            self.assertEqual((row["status"], row["note"]), expected)
