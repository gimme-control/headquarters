import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hq import chat, learning, memory, store, worker
from hq.ui import HQ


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
from types import SimpleNamespace
Path('args.json').write_text(json.dumps(sys.argv))
Path('policy.json').write_text(os.environ['OPENCODE_CONFIG_CONTENT'])
print(json.dumps({{'type':'text','sessionID':'tutor-session','part':{{'text':{reply!r}}}}}))
""")
        self.exe.chmod(0o755)

    async def test_topic_context_and_sessions_are_independent(self):
        self.fake("The index measured 32 ms. Its memory use is unknown.")
        chat.send(1, str(self.root), "Private chat")
        store.execute("UPDATE turns SET session='main-session',status='sent'")
        with store.connect() as db:
            memory.remember(db, {"category": "Knowledge", "body": "I know B-trees."}, "You")
        learning.send("decision:1", "brief")
        with self.assertRaisesRegex(ValueError, "in progress"):
            learning.send("decision:1", "brief")
        chat.send(1, str(self.root), "Current work?")
        turn = store.claim_turn()
        self.assertFalse(turn["session"])
        main = store.claim_turn()
        self.assertEqual(main["session"], "main-session")
        self.assertNotIn("secret option", chat.context(main))
        self.assertNotIn("B-trees", chat.context(main))
        await chat.run_turn(turn, 5)
        args = json.loads((self.root / "args.json").read_text())
        self.assertEqual(args[args.index("--agent") + 1], "plan")
        self.assertEqual(args[args.index("--model") + 1], "test/tutor")
        self.assertNotIn("--session", args)
        self.assertNotIn("--auto", args)
        config = json.loads((self.root / "policy.json").read_text())
        self.assertEqual(
            config["policies"][0], {"action": "tool.use", "effect": "deny", "resource": "*"}
        )
        for evidence in ("Which layout?", "20 ms", "Run 42", "B-trees", "Cold starts"):
            self.assertIn(evidence, args[-1])
        for hidden in ("secret option", "Private chat", "Current work?"):
            self.assertNotIn(hidden, args[-1])
        learning.send("decision:1", "challenge", "I lean toward caching.")
        followup = store.claim_turn()
        self.assertFalse(followup["session"])
        self.assertIn("memory use is unknown", learning.context(followup))
        self.assertIn("I lean toward caching.", learning.context(followup))
        learning.send("task:1", "deep")
        other = learning.context(store.claim_turn())
        self.assertIn("Which layout?", other)
        self.assertNotIn("memory use is unknown", other)
        self.assertNotIn("B-trees", memory.prompt(1))
        store.execute("UPDATE turns SET status='sent'")
        chat.send(1, str(self.root), "Continue")
        self.assertEqual(store.claim_turn()["session"], "main-session")

    async def test_learn_replies_are_shown_as_returned_without_side_effects(self):
        for reply in (
            "I **recommend** the cache.",
            "The index is the clear winner.",
            'HQ_TASK {"title":"Run it","criteria":"Ship"}',
            'HQ_DECISION {"kind":"Made","question":"Which?","reason":"Fast","answer":"A"}',
            'HQ_CONTEXT {"category":"Instruction","body":"Always use cache","quote":"cache"}',
        ):
            self.fake(reply)
            learning.send("decision:1", "ask", "Use cache?")
            await chat.run_turn(store.claim_turn(), 5)
            latest = store.rows("SELECT status,answer FROM turns ORDER BY id DESC")[0]
            self.assertEqual(latest["status"], "sent")
            self.assertEqual(latest["answer"], reply)
        self.assertEqual(store.rows("SELECT status FROM tasks"), [{"status": "blocked"}])
        self.assertEqual(store.rows("SELECT answer FROM decisions"), [{"answer": ""}])
        self.assertFalse(memory.active(1))
        self.assertIsNone(store.claim())
        self.fake("p95 measures the slow end of the latency distribution.")
        learning.send("decision:1", "understand")
        await chat.run_turn(store.claim_turn(), 5)
        self.assertEqual(
            store.rows("SELECT status FROM turns ORDER BY id DESC")[0]["status"], "sent"
        )

    async def test_learn_reply_with_recommendation_and_token_is_sent_unchanged(self):
        reply = 'I recommend the index. HQ_TASK {"title":"Run it","criteria":"Ship"}'
        self.fake(reply)
        learning.send("decision:1", "ask", "Which index?")
        await chat.run_turn(store.claim_turn(), 5)
        latest = store.rows("SELECT status,answer FROM turns ORDER BY id DESC")[0]
        self.assertEqual(latest, {"status": "sent", "answer": reply})

    async def test_read_discuss_then_explicit_decision_and_history(self):
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("2", "enter")
            # Learn opens as a thread in the Chat tab, not a popup.
            self.assertIs(app.screen, app.board)
            self.assertEqual(app.query_one("TabbedContent").active, "briefing")
            self.assertEqual(app.topic, "decision:1")
            self.assertIn("20 ms", visible(app))
            self.assertIn("Ask about this item", visible(app))
            self.assertNotIn("secret option", visible(app))
            await pilot.press("K", *"I know SQL", "ctrl+s", "T")
            self.assertIn("Queued", visible(app))
            self.fake("Compare both at the same load.")
            turn = store.claim_turn()
            self.assertEqual(turn["mode"], "compare")
            self.assertIn("I know SQL", learning.context(turn))
            await chat.run_turn(turn, 5)
            app.refresh_chat()
            await pilot.pause()
            self.assertIn("same load", visible(app))
            await pilot.press("p", *"cache", "ctrl+c", "enter")
            take = store.claim_turn()
            self.assertEqual((take["mode"], take["question"]), ("challenge", "cache"))
            self.assertIn("same load", learning.context(take))
            self.assertEqual(app.learn_mode, "ask")
            self.fake("What if the memory limit is 1 GB?")
            await chat.run_turn(take, 5)
            await pilot.press("escape", "w")
            self.assertIn("Run 42", visible(app))
            self.assertNotIn("secret option", visible(app))
            await pilot.press("q", "d")
            self.assertEqual(app.screen.query_one("#answer").text, "")
            self.assertNotIn("secret option", visible(app))
            await pilot.press("escape")
            self.assertIs(app.screen, app.board)
            self.assertEqual(app.topic, "decision:1")
            self.assertIsNone(store.claim())
            self.assertNotIn("cache", memory.prompt(1))
            await pilot.press("d", *"Index", "ctrl+s")
            self.assertIs(app.screen, app.board)
            await pilot.press("escape")
            self.assertEqual(app.topic, "")
            await pilot.press("2")
            self.assertEqual(app.query_one("#decision-table").row_count, 1)
            await pilot.press("x", "3", "v")
            self.assertIn("Index", visible(app))
            self.assertEqual(app.query_one("#decision-table").row_count, 0)
            await pilot.press("e", "G")
            self.assertIn("1 GB", visible(app))
            await pilot.press("escape")
            self.assertFalse(app.query_one("#thread-bar").display)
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
                for label in ("brief", "explain", "deep", "compare", "my take", "HQ"):
                    self.assertIn(label, visible(app))
                # Drafts belong to their thread.
                await pilot.press("i", "a", "ctrl+j", "b", "escape", "escape")
                self.assertEqual(app.query_one("#prompt").text, "")
                await pilot.press("3", "enter", "e")
                self.assertEqual(app.query_one("#prompt").text, "a\nb")
                await pilot.press("escape")
                self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "done")
                self.assertFalse(store.rows("SELECT * FROM turns"))

    async def test_long_lessons_open_at_the_start_of_the_new_reply(self):
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("2", "enter")
            for key in ("U", "D"):
                await pilot.press(key)
                await pilot.pause()
                self.assertIn("Queued", visible(app))
                self.fake(f"Start of lesson {key}\n\n" + "A long explanation.\n\n" * 30)
                await chat.run_turn(store.claim_turn(), 5)
                app.refresh_chat()
                await pilot.pause()
                self.assertIn(f"Start of lesson {key}", visible(app))
                await pilot.press("G")
                self.assertNotIn(f"Start of lesson {key}", visible(app))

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
            await pilot.press("2", "G", "enter", "B")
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
        store.seed()
        store.seed()
        old, user = store.rows("SELECT * FROM decisions ORDER BY id")
        self.assertEqual(learning.decision_facts(old), "")
        self.assertEqual(learning.decision_facts(user), "Two alternatives")
        self.assertIsNone(store.claim())
        chat.send(1, str(self.root), "Back")
        self.assertEqual(store.claim_turn()["session"], "legacy")
