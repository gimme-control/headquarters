import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hq import backends, chat, learning, memory, store, worker
from hq.session import session_path
from hq.ui import HQ, Detail


def visible(app):
    return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


def relay_line(instruction, mode="wait", task=1):
    return "LEARN_RELAY " + json.dumps({"task": task, "instruction": instruction, "mode": mode})


class LearningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.exe = self.root / "fake-opencode"
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name, HQ_OPENCODE=str(self.exe)))
        self.enterContext(patch("hq.ui.ensure_worker"))
        store.seed()
        store.execute("UPDATE agents SET model='test/tutor'")
        store.execute(
            """INSERT INTO tasks(title,agent_id,directory,criteria,status,session)
               VALUES('Lookup',1,?,'Measure p95','running','execution-session')""",
            (temp.name,),
        )
        worker.log_path(1).write_text("Run 42: 8 clients\nI recommend the secret option\n")
        store.transition(
            1,
            "review",
            report=[
                (
                    'HQ_DECISION {"kind":"Required","question":"Which layout?",'
                    '"reason":"The secret option wins","facts":"Cache: 20 ms. Index: 32 ms."}'
                ),
                'HQ_UPDATE {"message":"Cold starts are unmeasured."}',
            ],
        )

    def fake(self, reply):
        self.exe.write_text(f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path('args.json').write_text(json.dumps(sys.argv))
Path('policy.json').write_text(os.environ['OPENCODE_CONFIG_CONTENT'])
print(json.dumps({{'type':'text','sessionID':'tutor-session','part':{{'text':{reply!r}}}}}))
""")
        self.exe.chmod(0o755)

    def unblock(self, status="done"):
        """Answer the Required decision and put task #1 in `status`."""
        store.execute("UPDATE decisions SET answer='Cache'")
        store.execute("UPDATE tasks SET status=?,note='Benchmarked 8 clients' WHERE id=1", (status,))

    async def ask(self, reply, question="Please do it", topic="task:1"):
        self.fake(reply)
        learning.send(topic, question)
        turn = store.claim_turn()
        await chat.run_turn(turn, 5)
        return store.rows("SELECT * FROM turns WHERE id=?", (turn["id"],))[0]

    def relays(self):
        return store.rows("SELECT * FROM relays ORDER BY id")

    def task(self):
        return store.rows("SELECT * FROM tasks WHERE id=1")[0]

    # (1)(2) Questions are answered directly; the working agent is untouched.
    async def test_question_without_relay_uses_task_context_and_leaves_work_alone(self):
        self.unblock("running")
        with store.connect() as db:
            db.execute("INSERT INTO findings(task_id,message) VALUES(1,'Memory cost doubled')")
        session_path(1).write_text(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}}]}})
            + "\n")
        store.execute("UPDATE tasks SET launch_model='claude-code/opus' WHERE id=1")
        before = self.task()
        turn = await self.ask("p95 is the 95th percentile.", "What does p95 mean?")
        self.assertEqual((turn["status"], turn["answer"]), ("sent", "p95 is the 95th percentile."))
        self.assertEqual(self.relays(), [])
        self.assertEqual(self.task(), before)
        args = json.loads((self.root / "args.json").read_text())
        self.assertEqual(args[args.index("--agent") + 1], "plan")
        self.assertNotIn("--auto", args)
        config = json.loads((self.root / "policy.json").read_text())
        self.assertEqual(config["policies"][0], {"action": "tool.use", "effect": "deny", "resource": "*"})
        prompt = args[-1]
        for evidence in ("Measure p95", "Benchmarked 8 clients", "Run 42", "pytest -q",
                         "Memory cost doubled", "Cold starts", "LEARN_RELAY", "not the\nworking agent"):
            self.assertIn(evidence, prompt)
        self.assertNotIn("secret option", prompt)
        # The thread is carried into the next turn, bounded, with the same Learn session.
        self.fake("Second answer")
        learning.send("task:1", "And p99?")
        followup = store.claim_turn()
        self.assertEqual(followup["session"], "tutor-session")
        self.assertIn("p95 is the 95th percentile.", learning.context(followup))
        await chat.run_turn(followup, 5)
        self.assertEqual(json.loads((self.root / "args.json").read_text())[
            json.loads((self.root / "args.json").read_text()).index("--session") + 1], "tutor-session")

    def test_learn_session_rolls_over_after_bounded_turns(self):
        for n in range(learning.SESSION_TURNS):
            learning.send("task:1", f"Q{n}")
            turn = store.claim_turn()
            self.assertEqual(turn["session"], "" if n == 0 else "learn-a")
            store.execute("UPDATE turns SET status='sent',session='learn-a' WHERE id=?", (turn["id"],))
        learning.send("task:1", "One more")
        fresh = store.claim_turn()
        self.assertEqual(fresh["session"], "")
        # The fresh session still gets the bounded thread history in its prompt.
        self.assertEqual(len(learning.history("task:1", fresh["id"])),
                         min(learning.SESSION_TURNS, learning.HISTORY_TURNS))
        chat.send(1, str(self.root), "Main chat")
        self.assertEqual(store.claim_turn()["session"], "")

    # (3)(4) Relay to a finished task resumes the same session, like HQ_RETRY.
    async def test_relay_to_done_task_resumes_its_session(self):
        self.unblock("done")
        turn = await self.ask("I'll pass that on.\n" + relay_line("Also cover the error path"),
                              "Also cover the error path")
        self.assertEqual(turn["answer"], "I'll pass that on.")
        self.assertNotIn("LEARN_RELAY", turn["answer"])
        [relay] = self.relays()
        self.assertEqual((relay["status"], relay["receipt"]),
                         ("sent", "Sent · #1 resumed with this instruction"))
        self.assertEqual(self.task()["status"], "queued")
        task = store.claim()
        self.assertEqual(task["session"], "execution-session")
        task["model"] = "claude-code/opus"
        command = backends.claude_command(task, "t", auto=False, plan=False, read_tools=False)
        self.assertEqual(command[command.index("--resume") + 1], "execution-session")
        self.assertIn("Also cover the error path", worker.task_prompt(task))

    # (4) Wait on a running task: held until it leaves running, then delivered together, in order.
    async def test_wait_on_running_task_delivers_after_it_finishes(self):
        self.unblock("running")
        notices = len(store.rows("SELECT 1 FROM notices"))
        first = await self.ask(relay_line("Add a cold-start benchmark"), "Also add cold starts")
        await self.ask(relay_line("Then update the README"), "And the README")
        self.assertEqual(first["answer"], "")
        self.assertEqual([r["status"] for r in self.relays()], ["pending", "pending"])
        self.assertEqual(self.relays()[0]["receipt"], "Waiting until #1 finishes")
        self.assertEqual(self.task()["status"], "running")
        self.assertIsNone(store.claim())
        store.transition(1, "review", report=['HQ_RESULT {"status":"done","summary":"p95 12 ms"}'])
        self.assertEqual(self.task()["status"], "queued")
        self.assertEqual([r["status"] for r in self.relays()], ["sent", "sent"])
        self.assertRegex(self.relays()[0]["receipt"], r"delivered after #1 finished \((review|done)\)")
        prompt = worker.task_prompt(store.claim())
        self.assertLess(prompt.index("1. Add a cold-start benchmark"), prompt.index("2. Then update the README"))
        # Resumed straight away: no "Ready for review" notice for the intermediate state.
        self.assertEqual(len(store.rows("SELECT 1 FROM notices")), notices)

    # (4) Interrupt uses the Stop path, then resumes as soon as the task has stopped.
    async def test_interrupt_stops_then_resumes(self):
        self.unblock("running")
        await self.ask("Stopping it now.\n" + relay_line("Switch to the index layout", "interrupt"),
                       "Stop and switch to the index now")
        self.assertEqual(self.task()["status"], "stopping")
        [relay] = self.relays()
        self.assertEqual(relay["status"], "pending")
        self.assertIn("Interrupting #1", relay["receipt"])
        # What run_task records once the worker has cancelled the stopping job.
        store.transition(1, "blocked", "Worker stopped. Inspect session before retrying.", report=[])
        self.assertEqual(self.task()["status"], "queued")
        [relay] = self.relays()
        self.assertEqual((relay["status"], relay["receipt"]),
                         ("sent", "Interrupted and resumed #1 with this instruction"))
        task = store.claim()
        self.assertEqual(task["session"], "execution-session")
        self.assertIn("Switch to the index layout", worker.task_prompt(task))

    # (4) A queued task gets the instruction as task-scoped Context before its first run.
    async def test_queued_task_gets_task_scoped_context(self):
        self.unblock("queued")
        store.execute("UPDATE tasks SET session='' WHERE id=1")
        await self.ask(relay_line("Use 16 clients"), "Use 16 clients")
        [relay] = self.relays()
        self.assertEqual(relay["receipt"], "Sent · added to #1's task Context for its first run")
        self.assertIn("Use 16 clients", [e["body"] for e in memory.active(1)])
        self.assertNotIn("Use 16 clients", [e["body"] for e in memory.active(None)])
        self.assertEqual(self.task()["status"], "queued")
        self.assertIn("Use 16 clients", worker.task_prompt(store.claim()))

    # (4)(5) Required-paused and deleted tasks are refused, with a receipt.
    async def test_required_paused_and_deleted_tasks_are_refused(self):
        before = self.task()
        await self.ask(relay_line("Do it anyway"), "Do it anyway")
        [relay] = self.relays()
        self.assertEqual(relay["status"], "refused")
        self.assertIn("waiting on Required decision #1", relay["receipt"])
        self.assertEqual(self.task(), before)
        self.unblock("done")
        store.trash(1)
        before = self.task()
        await self.ask(relay_line("Do it anyway"), "Do it anyway")
        self.assertEqual(self.relays()[-1]["receipt"], "Not sent · #1 is deleted")
        self.assertEqual(self.task(), before)
        self.assertIsNone(store.claim())

    async def test_pending_refused_if_task_stops_on_required_decision(self):
        self.unblock("running")
        await self.ask(relay_line("Add tests"), "Add tests")
        store.transition(1, "review", report=[
            'HQ_DECISION {"kind":"Required","question":"Which DB?","facts":"A or B"}'])
        self.assertNotIn(self.task()["status"], ("queued", "running"))
        self.assertEqual(self.relays()[0]["status"], "refused")
        self.assertIn("Required decision #2", self.relays()[0]["receipt"])

    # (3) Malformed relay lines are stripped and never delivered.
    async def test_malformed_relay_lines_are_ignored_safely(self):
        self.unblock("done")
        before = self.task()
        for bad in ("LEARN_RELAY {not json", "LEARN_RELAY []", "LEARN_RELAY null",
                    'LEARN_RELAY {"task":"1","instruction":"x","mode":"wait"}',
                    'LEARN_RELAY {"task":1,"instruction":"x","mode":"later"}',
                    'LEARN_RELAY {"task":1,"instruction":"  ","mode":"wait"}',
                    "LEARN_RELAYX {}", relay_line("Wrong task", task=99)):
            turn = await self.ask("Answer text\n" + bad)
            self.assertEqual((turn["status"], turn["answer"]), ("sent", "Answer text"))
            self.assertEqual(self.relays()[-1]["status"], "refused")
        self.assertIn("this thread is about #1", self.relays()[-1]["receipt"])
        self.assertEqual(self.task(), before)
        self.assertEqual(len(self.relays()), 8)
        # Only one relay per reply is delivered.
        turn = await self.ask(relay_line("First") + "\n" + relay_line("Second"))
        self.assertEqual([r["receipt"].split(" · ")[0] for r in self.relays()[-2:]], ["Sent", "Not sent"])
        self.assertIn("only one relay per reply", self.relays()[-1]["receipt"])

    async def test_unlinked_decision_can_only_be_answered(self):
        # Unlinked items run Learn in the current directory; keep its files in the temp dir.
        self.enterContext(contextlib.chdir(self.root))
        store.request_decision("Standalone?", "A or B", None)
        turn = await self.ask("Here is the answer.\n" + relay_line("Do X"), topic="decision:2")
        self.assertEqual(turn["answer"], "Here is the answer.")
        self.assertIn("no linked work", self.relays()[-1]["receipt"])
        self.assertIn("never emit LEARN_RELAY", learning.context(
            {"id": 99, "topic": "decision:2", "question": "q"}))

    async def test_cancel_pending_instruction(self):
        self.unblock("running")
        await self.ask(relay_line("Add tests"), "Add tests")
        self.assertEqual(learning.cancel(1), 1)
        self.assertEqual(self.relays()[0]["receipt"], "Not sent · cancelled by you")
        store.transition(1, "review", report=['HQ_RESULT {"status":"done","summary":"ok"}'])
        self.assertIn(self.task()["status"], ("review", "done"))
        with self.assertRaisesRegex(ValueError, "No pending"):
            learning.cancel(1)

    async def test_learn_replies_are_shown_as_returned_without_side_effects(self):
        for reply in (
            "I **recommend** the cache.",
            "The index is the clear winner.",
            'HQ_TASK {"title":"Run it","criteria":"Ship"}',
            'HQ_DECISION {"kind":"Made","question":"Which?","reason":"Fast","answer":"A"}',
            'HQ_CONTEXT {"category":"Instruction","body":"Always use cache","quote":"cache"}',
        ):
            latest = await self.ask(reply, "Use cache?", topic="decision:1")
            self.assertEqual((latest["status"], latest["answer"]), ("sent", reply))
        self.assertEqual(store.rows("SELECT status FROM tasks"), [{"status": "blocked"}])
        self.assertEqual(store.rows("SELECT answer FROM decisions"), [{"answer": ""}])
        self.assertFalse(memory.active(1))
        self.assertIsNone(store.claim())

    async def test_learn_reply_with_recommendation_and_token_is_sent_unchanged(self):
        reply = 'I recommend the index. HQ_TASK {"title":"Run it","criteria":"Ship"}'
        latest = await self.ask(reply, "Which index?", topic="decision:1")
        self.assertEqual((latest["status"], latest["answer"]), ("sent", reply))

    async def test_thread_ui_receipts_and_pending_in_work_details_at_sizes(self):
        self.unblock("running")
        await self.ask("Queued for later.\n" + relay_line("Add a cold-start benchmark"), "Also cold starts")
        for size in ((64, 20), (80, 24), (140, 45)):
            app = HQ()
            async with app.run_test(size=size) as pilot:
                app.learn("task:1")
                await pilot.pause()
                await pilot.press("G")
                await pilot.pause()
                text = visible(app)
                self.assertIn("> Also cold starts", text, size)
                self.assertIn("Waiting until #1 finishes", text, size)
                self.assertIn("relays instructions to #1", str(app.query_one("#thread-title").renderable))
                self.assertNotIn("LEARN_RELAY", text)
                for old in ("brief", "explain", "deep", "my take"):
                    self.assertNotIn(old, text)
                strips = app.screen._compositor.render_strips()
                self.assertTrue(all(s.cell_length <= size[0] for s in strips), size)
                await pilot.press("w")
                self.assertIsInstance(app.screen, Detail)
                await pilot.pause()
                self.assertIn("Pending from Learn", visible(app), size)
                self.assertTrue(app.screen.query_one("#cancel-relay").display)
                strips = app.screen._compositor.render_strips()
                self.assertTrue(all(s.cell_length <= size[0] for s in strips), size)
                if size == (140, 45):
                    await pilot.press("c")
                    await pilot.pause()
                    self.assertEqual(self.relays()[0]["status"], "cancelled")
                    self.assertFalse(app.screen.query_one("#cancel-relay").display)

    async def test_ask_from_thread_and_decide_explicitly(self):
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("2", "enter")
            # Learn opens as a thread in the Chat tab, not a popup.
            self.assertIs(app.screen, app.board)
            self.assertEqual(app.query_one("TabbedContent").active, "briefing")
            self.assertEqual(app.topic, "decision:1")
            self.assertIn("20 ms", visible(app))
            self.assertIn("tell #1's agent", visible(app))
            self.assertNotIn("secret option", visible(app))
            await pilot.press("K", *"I know SQL", "ctrl+s")
            await pilot.press("i", *"Compare them", "enter")
            self.assertIn("Queued", visible(app))
            self.fake("Compare both at the same load.")
            turn = store.claim_turn()
            self.assertEqual(turn["question"], "Compare them")
            self.assertIn("I know SQL", learning.context(turn))
            await chat.run_turn(turn, 5)
            app.refresh_chat()
            await pilot.pause()
            self.assertIn("same load", visible(app))
            await pilot.press("escape", "w")
            self.assertIn("Run 42", visible(app))
            self.assertNotIn("secret option", visible(app))
            await pilot.press("q", "d")
            self.assertEqual(app.screen.query_one("#answer").text, "")
            await pilot.press("escape")
            self.assertEqual(app.topic, "decision:1")
            self.assertIsNone(store.claim())
            await pilot.press("d", *"Index", "ctrl+s")
            self.assertIs(app.screen, app.board)
            await pilot.press("escape")
            self.assertEqual(app.topic, "")
            self.assertFalse(store.rows("SELECT 1 FROM turns WHERE topic=''"))
        prompt = worker.task_prompt(store.claim())
        self.assertIn("Which layout? → Index", prompt)
        self.assertNotIn("I know SQL", prompt)
        self.assertNotIn("secret option", prompt)

    async def test_completed_task_and_finding_layout_and_drafts(self):
        memory.answer_decision(store.rows("SELECT * FROM decisions")[0], "Cache")
        store.execute("UPDATE tasks SET status='done',note='Benchmarked 8 clients'")
        for size in ((64, 20), (140, 42)):
            app = HQ()
            async with app.run_test(size=size) as pilot:
                await pilot.press("2", "enter")
                self.assertIn("Cold starts", visible(app))
                self.assertEqual(app.topic, "task:1")
                for label in ("w work", "HQ", "relays", "tell #1's agent"):
                    self.assertIn(label, visible(app))
                # Drafts belong to their thread.
                await pilot.press("i", "a", "ctrl+j", "b", "escape", "escape")
                self.assertEqual(app.query_one("#prompt").text, "")
                await pilot.press("3", "enter", "e")
                self.assertEqual(app.query_one("#prompt").text, "a\nb")
                await pilot.press("escape")
                self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "done")
                self.assertFalse(store.rows("SELECT * FROM turns"))

    async def test_long_replies_open_at_the_start_of_the_new_reply(self):
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("2", "enter")
            for key in ("U", "D"):
                await pilot.press("i", *f"Explain {key}", "enter", "escape")
                await pilot.pause()
                self.assertIn("Queued", visible(app))
                self.fake(f"Start of reply {key}\n\n" + "A long explanation.\n\n" * 30)
                await chat.run_turn(store.claim_turn(), 5)
                app.refresh_chat()
                await pilot.pause()
                self.assertIn(f"Start of reply {key}", visible(app))
                await pilot.press("G")
                self.assertNotIn(f"Start of reply {key}", visible(app))

    async def test_mouse_copy_and_resume(self):
        app = HQ()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("2")
            table = app.query_one("#decision-table")
            table.on_click(SimpleNamespace(chain=1))
            await pilot.pause()
            self.assertEqual(app.topic, "")
            table.on_click(SimpleNamespace(chain=2))
            await pilot.pause()
            self.assertEqual(app.topic, "decision:1")
            await pilot.click("#leave-thread")
            self.assertEqual(app.topic, "")
            app.action_goto("tasks")
            self.assertEqual(app.query_one("TabbedContent").active, "tasks")
            with patch.object(app, "copy_to_clipboard") as copy:
                await pilot.press("enter", "y")
                copy.assert_called_once()
                self.assertIn("Run 42", copy.call_args.args[0])
            app.app_resume_signal.publish(app)
            await pilot.pause()

    async def test_focused_finding_and_chat_question_without_ranking(self):
        async def reply(*args, on_text, **kwargs):
            on_text("I would pick one replica.")
            on_text(
                'HQ_DECISION {"kind":"Proposed","question":"How many replicas?",'
                '"facts":"One costs $10, two cost $20."}'
            )

        chat.send(1, str(self.root), "Compare replication costs.")
        with patch("hq.chat.invoke", reply):
            await chat.run_turn(store.claim_turn(), 5)
        self.assertNotIn("pick one replica", store.rows("SELECT answer FROM turns")[0]["answer"])
        self.assertIn("$20", store.rows("SELECT facts FROM decisions WHERE id=2")[0]["facts"])
        with store.connect() as db:
            db.execute("INSERT INTO findings(task_id,message) VALUES(1,'Memory cost doubled')")
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("2", "G", "enter", "i", *"Why?", "enter")
            turn = store.claim_turn()
            self.assertEqual(turn["topic"], "task:1")
            self.assertIn("Cold starts", turn["question"])
            self.assertNotIn("Memory cost doubled", turn["question"])
            self.assertIsNone(store.claim())

    def test_upgrade_preserves_open_evidence_and_legacy_sessions(self):
        store.request_decision("Your question?", "Two alternatives", None)
        chat.send(1, str(self.root), "Previous conversation")
        with store.connect() as db:
            db.execute("UPDATE turns SET session='legacy', status='sent'")
            db.execute("ALTER TABLE decisions DROP COLUMN facts")
            db.execute("DROP INDEX learning_thread")
            db.execute("ALTER TABLE turns DROP COLUMN topic")
            db.execute("ALTER TABLE turns DROP COLUMN mode")
            db.execute("DROP TABLE findings")
            db.execute("DROP TABLE relays")
        store.seed()
        store.seed()
        old, user = store.rows("SELECT * FROM decisions ORDER BY id")
        self.assertEqual(learning.decision_facts(old), "")
        self.assertEqual(learning.decision_facts(user), "Two alternatives")
        self.assertEqual(self.relays(), [])
        self.assertIsNone(store.claim())
        chat.send(1, str(self.root), "Back")
        self.assertEqual(store.claim_turn()["session"], "legacy")
