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
        store.transition(1, "review",
                         report=["HQ_REPORT blocked\nSubject: Cold starts are unmeasured."])
        # HQ chat raised a Required question on this work; it holds the task until decided.
        with store.connect() as db:
            memory.record_decision(db, {"kind": "Required", "question": "Which layout?",
                                        "reason": "The secret option wins",
                                        "facts": "Cache: 20 ms. Index: 32 ms."}, "Chat #1", 1)

    def fake(self, reply):
        self.exe.write_text(f"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path('args.json').write_text(json.dumps(sys.argv))
Path('policy.json').write_text(os.environ.get('OPENCODE_CONFIG_CONTENT', '{{}}'))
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
    def args(self):
        return json.loads((self.root / "args.json").read_text())

    # A message resumes the task's own session: no second model, no evidence packet.
    async def test_message_goes_to_the_task_agent_session(self):
        self.unblock("done")
        before = self.task()
        turn = await self.ask("p95 is the 95th percentile.", "What does p95 mean?")
        self.assertEqual((turn["status"], turn["answer"]), ("sent", "p95 is the 95th percentile."))
        self.assertEqual(self.task(), before)  # no report lines: the task is untouched
        args = self.args()
        self.assertEqual(args[args.index("--session") + 1], "execution-session")
        self.assertNotIn("--agent", args)
        self.assertNotIn("--archived", args)
        self.assertEqual(json.loads((self.root / "policy.json").read_text()), {})
        prompt = args[-1]
        self.assertIn("What does p95 mean?", prompt)
        for packet in ("Run 42", "Measure p95", "Cold starts"):
            self.assertNotIn(packet, prompt)  # the agent already has its own context
        self.assertIn("Message from you", worker.log_path(1).read_text())

    async def test_report_lines_update_the_task(self):
        self.unblock("done")
        turn = await self.ask("Covered it.\nHQ_REPORT done\nSubject: error path tested\nHQ_END",
                              "Also cover the error path")
        self.assertEqual(turn["answer"], "Covered it.\nSubject: error path tested\n\n↳ #1 is now done")
        self.assertEqual((self.task()["status"], self.task()["note"]), ("done", "error path tested"))
        self.assertIsNone(store.claim())  # answered in place, not re-queued

    async def test_required_decision_keeps_the_task_paused(self):
        turn = await self.ask("Done anyway.\nHQ_REPORT done\nSubject: x", "Why paused?")
        self.assertEqual(turn["status"], "sent")
        self.assertEqual((self.task()["status"], self.task()["note"]), ("blocked", "Awaiting decision"))

    def test_waits_while_the_task_runs(self):
        self.unblock("running")
        learning.send("task:1", "Also add cold starts")
        self.assertIsNone(store.claim_turn())
        store.transition(1, "review", report=["HQ_REPORT done\nSubject: p95 12 ms"])
        turn = store.claim_turn()
        self.assertEqual(turn["question"], "Also add cold starts")
        store.execute("UPDATE tasks SET status='queued' WHERE id=1")
        self.assertIsNone(store.claim())  # the agent is answering the message

    async def test_task_that_never_ran_gets_an_instruction(self):
        self.unblock("queued")
        store.execute("UPDATE tasks SET session='' WHERE id=1")
        turn = await self.ask("unused", "Use 16 clients")
        self.assertEqual(turn["answer"], "Added to #1's instructions for its first run.")
        self.assertFalse((self.root / "args.json").exists())
        self.assertIn("Use 16 clients", [e["body"] for e in memory.active(1)])
        self.assertNotIn("Use 16 clients", [e["body"] for e in memory.active(None)])
        self.assertIn("Use 16 clients", worker.task_prompt(store.claim()))

    async def test_deleted_task_is_not_messaged(self):
        self.unblock("done")
        store.trash(1)
        turn = await self.ask("unused", "Do it anyway")
        self.assertEqual(turn["answer"], "#1 is deleted. Nothing was sent.")
        self.assertFalse((self.root / "args.json").exists())

    async def test_unlinked_decision_uses_a_small_read_only_answerer(self):
        # Unlinked items run Learn in the current directory; keep its files in the temp dir.
        self.enterContext(contextlib.chdir(self.root))
        store.request_decision("Standalone?", "A or B", None)
        turn = await self.ask("Here is the answer.", topic="decision:2")
        self.assertEqual(turn["answer"], "Here is the answer.")
        args = self.args()
        self.assertEqual(args[args.index("--agent") + 1], "plan")
        self.assertNotIn("--session", args)
        config = json.loads((self.root / "policy.json").read_text())
        self.assertEqual(config["policies"][0], {"action": "tool.use", "effect": "deny", "resource": "*"})
        self.assertIn("Standalone?", args[-1])
        self.fake("Second answer")
        learning.send("decision:2", "And then?")
        followup = store.claim_turn()
        self.assertEqual(followup["session"], "")
        decision, _ = learning.subject(store.rows, followup["topic"])
        self.assertIn("Here is the answer.", learning.item_prompt(followup, decision))

    async def test_learn_replies_are_shown_as_returned_without_side_effects(self):
        for reply in (
            "I **recommend** the cache.",
            "The index is the clear winner.",
            'HQ_TASK {"title":"Run it","criteria":"Ship"}',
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

    async def test_thread_ui_waiting_message_and_work_details_at_sizes(self):
        self.unblock("running")
        learning.send("task:1", "Also cold starts")
        for size in ((64, 20), (80, 24), (140, 45)):
            app = HQ()
            async with app.run_test(size=size) as pilot:
                app.learn("task:1")
                await pilot.pause()
                await pilot.press("G")
                await pilot.pause()
                text = visible(app)
                self.assertIn("> Also cold starts", text, size)
                self.assertIn("sent when the task is not running", text, size)
                self.assertIn("talks to #1's agent", str(app.query_one("#thread-title").renderable))
                for old in ("brief", "explain", "deep", "my take"):
                    self.assertNotIn(old, text)
                strips = app.screen._compositor.render_strips()
                self.assertTrue(all(s.cell_length <= size[0] for s in strips), size)
                await pilot.press("w")
                self.assertIsInstance(app.screen, Detail)
                await pilot.pause()
                strips = app.screen._compositor.render_strips()
                self.assertTrue(all(s.cell_length <= size[0] for s in strips), size)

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
            self.assertIn("I know SQL", learning.agent_prompt(turn, self.task()))
            await chat.run_turn(turn, 5)
            app.refresh_chat()
            await pilot.pause()
            self.assertIn("same load", visible(app))
            await pilot.press("escape", "w")
            self.assertIn("Run 42", visible(app))
            self.assertIn("I recommend the secret option", visible(app))  # the log is not filtered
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
                for label in ("w work", "HQ", "talks to", "tell #1's agent"):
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
        # Chat replies are shown as returned; open-question facts stay evidence only.
        self.assertIn("pick one replica", store.rows("SELECT answer FROM turns")[0]["answer"])
        self.assertIn("$20", store.rows("SELECT facts FROM decisions WHERE id=2")[0]["facts"])
        with store.connect() as db:
            db.execute("INSERT INTO findings(task_id,message) VALUES(1,'Memory cost doubled')")
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("2", "G", "enter", "i", *"Why?", "enter")
            turn = store.claim_turn()
            self.assertEqual(turn["topic"], "task:1")
            # G focuses the last report (Done sorts after Needs you); the message cites it.
            self.assertIn("Memory cost doubled", turn["question"])
            self.assertNotIn("Cold starts", turn["question"])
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
        self.assertEqual(old["facts"], "")
        self.assertEqual(user["facts"], "Two alternatives")
        self.assertEqual(self.relays(), [])
        self.assertIsNone(store.claim())
        chat.send(1, str(self.root), "Back")
        self.assertEqual(store.claim_turn()["session"], "legacy")
