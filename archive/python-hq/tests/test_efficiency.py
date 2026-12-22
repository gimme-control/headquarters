"""Chat sends state changes only and resumed tasks get a short prompt."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import chat, memory, store, worker

# Echoes the prompt it received (last argv) so tests can inspect it.
FAKE_OPENCODE = """#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
session = args[args.index("--session") + 1] if "--session" in args else "ses_new"
print(json.dumps({"type": "text", "sessionID": session,
                  "part": {"text": "ARGS " + json.dumps(args[:-1])}}), flush=True)
print(json.dumps({"type": "text", "sessionID": session, "part": {"text": "PROMPT " + args[-1].replace("\\n", "\\nPROMPT ")}}))
print(json.dumps({"type": "text", "sessionID": session,
                  "part": {"text": 'HQ_REPORT done\\nSubject: answered\\nHQ_END'}}))
"""


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        fake = self.root / "opencode"
        fake.write_text(FAKE_OPENCODE)
        fake.chmod(0o755)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name, HQ_OPENCODE=str(fake)))
        store.seed()
        self.dir = str(self.root)

    def task(self, title="Measure", status="review", session="ses_task"):
        return store.execute(
            """INSERT INTO tasks(title,agent_id,directory,criteria,status,session,launch_model,note)
               VALUES (?,1,?,'numbers',?,?,'','finished')""",
            (title, self.dir, status, session),
        )


class ChatDelta(Base):
    async def ask(self, question):
        chat.send(1, self.dir, question)
        turn = store.claim_turn()
        await chat.run_turn(turn, 10)
        return store.rows("SELECT * FROM turns WHERE id=?", (turn["id"],))[0]

    async def test_first_turn_full_then_changes_only(self):
        first = await self.ask("hello")
        self.assertIn("HQ_TASK", first["answer"])  # full rules in the first prompt
        self.assertIn("HQ state:", first["answer"])
        self.assertNotIn('"--agent", "plan"', first["answer"])
        second = await self.ask("again")
        self.assertNotIn("HQ_TASK {", second["answer"])
        self.assertIn("When delegating, append HQ_TASK", second["answer"])
        self.assertNotIn('"--agent", "plan"', second["answer"])
        self.assertIn("No HQ state changes since your last turn.", second["answer"])
        self.assertIn('"--session", "ses_new"', second["answer"])
        tid = self.task("New work")
        third = await self.ask("and now")
        self.assertIn("HQ state changes since your last turn", third["answer"])
        self.assertIn("New work", third["answer"])
        self.assertNotIn("HQ_CONTEXT {", third["answer"])
        self.assertTrue(tid)

    async def test_restricted_turn_still_uses_plan(self):
        chat.send(1, self.dir, "Inspect files")
        turn = store.claim_turn()
        turn["restricted"] = True
        output = []
        await worker.invoke(turn, "Review", "Inspect files", 10, on_text=output.append, auto=True)
        args = json.loads(output[0].removeprefix("ARGS "))
        self.assertEqual(args[args.index("--agent") + 1], "plan")
        self.assertNotIn("--auto", args)

    async def test_full_resend_after_clear(self):
        await self.ask("hello")
        chat.clear(1, self.dir)
        after = await self.ask("fresh")
        self.assertIn("HQ state:", after["answer"])

    def test_delta(self):
        old = {"a": 1, "items": [{"id": 1, "v": "x"}, {"id": 2, "v": "y"}], "gone": 3}
        new = {"a": 1, "items": [{"id": 1, "v": "z"}, {"id": 3, "v": "w"}]}
        self.assertEqual(chat.delta(old, new), {
            "items": {"changed": [{"id": 1, "v": "z"}, {"id": 3, "v": "w"}], "removed": [2]},
            "gone": None,
        })
        self.assertIsNone(chat.delta(new, json.loads(json.dumps(new))))


class TaskResume(Base):
    def claim(self, tid):
        store.execute("UPDATE tasks SET status='queued' WHERE id=?", (tid,))
        return store.claim()

    def test_first_run_full_brief(self):
        tid = self.task(status="review", session="")
        task = self.claim(tid)
        self.assertIn("Acceptance criteria", worker.task_prompt(task))

    async def test_resume_sends_only_new_context(self):
        with store.connect() as db:
            memory.remember(db, {"category": "Instruction", "body": "Old rule"}, "You")
        tid = self.task(status="review")
        # Its previous run saw every revision so far.
        store.execute("UPDATE tasks SET context_rev=(SELECT max(id) FROM revisions) WHERE id=?",
                      (tid,))
        with store.connect() as db:
            store.apply_transition(db, tid, "queued", "Also cover the error path")
        task = store.claim()
        self.assertEqual(task["id"], tid)
        prompt = worker.resume_prompt(task)
        self.assertIn("Also cover the error path", prompt)
        self.assertIn("HQ_REPORT", prompt)
        self.assertNotIn("Old rule", prompt)
        self.assertNotIn("Acceptance criteria", prompt)
        await worker.run_task(task, False, 10)
        log = worker.log_path(tid).read_text()
        self.assertIn("HQ resumed this task", log)
        self.assertIn("--session", log)

    async def test_resume_across_backends_starts_fresh(self):
        tid = self.task(status="review")
        store.execute("UPDATE tasks SET launch_model='claude-code/opus' WHERE id=?", (tid,))
        task = self.claim(tid)
        await worker.run_task(task, False, 10)
        log = worker.log_path(tid).read_text()
        self.assertIn("Acceptance criteria", log)
        self.assertNotIn("ses_task", log.split("PROMPT")[0])

    async def test_failed_preflight_does_not_consume_guidance(self):
        tid = self.task()
        store.transition(tid, "queued", "Use staging")
        with patch("hq.routing.preflight", side_effect=ValueError("Model unavailable")):
            await worker.run_task(store.claim(), False, 10)
        store.transition(tid, "queued")
        task = store.claim()
        self.assertIn("Use staging", worker.resume_prompt(task))
        await worker.run_task(task, False, 10)
        self.assertIn("Use staging", worker.log_path(tid).read_text())
        store.transition(tid, "queued")
        self.assertNotIn("Use staging", worker.resume_prompt(store.claim()))

    async def test_guidance_changed_during_run_stays_pending(self):
        tid = self.task()
        store.transition(tid, "queued", "First rule")
        task = store.claim()

        async def invoke(*args, **kwargs):
            with store.connect() as db:
                memory.remember(db, {"category": "Instruction", "body": "Late rule"}, "You", task_id=tid)
            kwargs["report"].append("HQ_REPORT done\nSubject: Checked")

        with patch("hq.worker.invoke", invoke):
            await worker.run_task(task, False, 10)
        store.transition(tid, "queued")
        prompt = worker.resume_prompt(store.claim())
        self.assertIn("Late rule", prompt)
        self.assertNotIn("First rule", prompt)
