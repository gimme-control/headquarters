"""Token efficiency: chat sends state changes only, resumed tasks get a short prompt, and
Learn messages on linked work go to the task's own agent session."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import chat, learning, memory, store, worker

# Echoes the prompt it received (last argv) so tests can inspect it.
FAKE_OPENCODE = """#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
session = args[args.index("--session") + 1] if "--session" in args else "ses_new"
print(json.dumps({"type": "text", "sessionID": session,
                  "part": {"text": "ARGS " + json.dumps(args[:-1])}}), flush=True)
print(json.dumps({"type": "text", "sessionID": session, "part": {"text": "PROMPT " + args[-1].replace("\\n", "\\nPROMPT ")}}))
print(json.dumps({"type": "text", "sessionID": session,
                  "part": {"text": 'HQ_RESULT {"status":"done","summary":"answered"}'}}))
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
        second = await self.ask("again")
        self.assertNotIn("HQ_TASK {", second["answer"])
        self.assertIn("No HQ state changes since your last turn.", second["answer"])
        self.assertIn('"--session", "ses_new"', second["answer"])
        tid = self.task("New work")
        third = await self.ask("and now")
        self.assertIn("HQ state changes since your last turn", third["answer"])
        self.assertIn("New work", third["answer"])
        self.assertNotIn("HQ_CONTEXT {", third["answer"])
        self.assertTrue(tid)

    async def test_full_resend_after_clear(self):
        await self.ask("hello")
        chat.clear("", 1, self.dir)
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
        self.assertIn("HQ_RESULT", prompt)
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


class DirectLearn(Base):
    async def answer(self, topic, question):
        tid = learning.send(topic, question)
        turn = store.claim_turn()
        self.assertEqual(turn["id"], tid)
        await learning.run(turn, 10)
        return store.rows("SELECT * FROM turns WHERE id=?", (tid,))[0]

    async def test_message_resumes_task_session(self):
        tid = self.task()
        turn = await self.answer(f"task:{tid}", "why did you pick SQLite?")
        self.assertEqual(turn["status"], "sent")
        self.assertIn('"--session", "ses_task"', turn["answer"])
        self.assertNotIn('"plan"', turn["answer"])  # the working agent, not plan mode
        self.assertIn("why did you pick SQLite?", turn["answer"])
        self.assertIn(f"#{tid} is now done", turn["answer"])
        self.assertEqual(store.rows("SELECT note FROM tasks WHERE id=?", (tid,))[0]["note"],
                         "answered")
        self.assertIn("Message from you", worker.log_path(tid).read_text())

    def test_waits_while_task_runs_and_blocks_dispatch(self):
        tid = self.task(status="running")
        learning.send(f"task:{tid}", "status?")
        self.assertIsNone(store.claim_turn())
        store.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
        self.assertIsNotNone(store.claim_turn())
        store.execute("UPDATE tasks SET status='queued' WHERE id=?", (tid,))
        self.assertIsNone(store.claim())  # its agent is answering the message

    async def test_never_ran_becomes_instruction(self):
        tid = self.task(status="queued", session="")
        turn = await self.answer(f"task:{tid}", "use the staging bucket")
        self.assertIn("instructions for its first run", turn["answer"])
        self.assertIn("use the staging bucket", json.dumps(memory.entries(tid)))

    async def test_standalone_decision_uses_small_read_only_answerer(self):
        did = store.execute("INSERT INTO decisions(question,options,kind,source) "
                            "VALUES ('Which DB?','',?,'You')", ("Proposed",))
        turn = await self.answer(f"decision:{did}", "what are the options?")
        self.assertIn('"plan"', turn["answer"])
        self.assertIn("Which DB?", turn["answer"])


if __name__ == "__main__":
    unittest.main()
