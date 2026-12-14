import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import chat, store, worker


class Orchestration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        exe = self.root / "fake"
        exe.write_text("""#!/usr/bin/env python3
import sys, json
if sys.argv[1] == 'models':
    print('invalid line\\ntest/deep\\ntest/fast\\ntest/standard')
else:
    print(json.dumps({'type':'text','part':{'text':json.dumps(sys.argv)}}))
    print(json.dumps({'type':'text','part':{'text':'HQ_RESULT {"status":"done","summary":"found 42"}'}}))
""")
        exe.chmod(0o755)
        env = patch.dict(os.environ, HQ_HOME=temp.name, HQ_OPENCODE=str(exe))
        env.start()
        self.addCleanup(env.stop)
        store.seed()

    async def plan(self, *jobs, question="Compare and implement using test/fast#low"):
        async def reply(*args, on_text, **kwargs):
            for job in jobs:
                on_text("HQ_TASK " + json.dumps({"criteria": "Show proof", **job}))

        chat.send(1, str(self.root), question)
        with patch("hq.chat.invoke", reply):
            await chat.run_turn(store.claim_turn(), 5)

    async def test_parallel_readers_and_dependent_writer(self):
        await self.plan(
            dict(key="a", title="List files", read_only=True, complexity="simple"),
            dict(key="b", title="Analyze architecture", read_only=True, complexity="complex"),
            dict(title="Combine", depends_on=["a", "b"], priority=1, model="test/fast#low"),
        )
        a, b = store.claim(), store.claim()
        self.assertTrue(a and b, store.rows("SELECT answer FROM turns"))
        self.assertIsNone(store.claim())
        await asyncio.gather(*(worker.run_task(t, False, 5) for t in (a, b)))
        for tid, model in [(1, "test/fast"), (2, "test/deep")]:
            args = json.loads(worker.evidence(tid))
            self.assertEqual(args[args.index("--model")+1], model)
            self.assertEqual(args[args.index("--agent")+1], "plan")
        c = store.claim()
        self.assertIn("found 42", worker.task_prompt(c))
        await worker.run_task(c, False, 5)
        self.assertIn("test/fast#low", json.loads(worker.evidence(3)))
        self.assertTrue(all(t["route_reason"] for t in store.rows("SELECT * FROM tasks")))

    async def test_invalid_batch_and_blocked_parent(self):
        await self.plan(dict(title="First"), dict(title="Bad", depends_on=["missing"]))
        self.assertFalse(store.rows("SELECT * FROM tasks"))
        await self.plan(dict(title="First", key="x"), dict(title="Second", depends_on=["x"]))
        store.transition(store.claim()["id"], "blocked")
        self.assertIsNone(store.claim())

    async def test_checkout_lock(self):
        (self.root / ".git").mkdir()
        for name in ("src", "tests"):
            (self.root / name).mkdir()
            store.execute("INSERT INTO tasks(title,agent_id,directory,criteria) VALUES (?,1,?,'ok')",
                          (name, str(self.root / name)))
        self.assertTrue(store.claim())
        self.assertIsNone(store.claim())

    def test_upgrade_preserves_saved_session_model_and_instructions(self):
        with store.connect() as db:
            db.execute("DROP TABLE dependencies")
            for col in ("complexity", "read_only", "route_reason"):
                db.execute(f"ALTER TABLE tasks DROP COLUMN {col}")
            db.execute("INSERT INTO agents(name,instructions,model) VALUES ('Old','Keep','p/old')")
            db.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,session,chosen_model)
                          VALUES ('Saved',2,?,'Proof','ses_saved','p/pinned')""", (str(self.root),))
        store.seed()
        store.seed()
        job = store.claim()
        self.assertEqual((job["session"], job["model"], job["instructions"]),
                         ("ses_saved", "p/pinned", "Keep"))
        self.assertFalse(job["complexity"])

    async def test_unrequested_model_and_forward_reference_are_atomic(self):
        await self.plan(dict(title="First"), dict(title="Other", model="test/deep"))
        self.assertFalse(store.rows("SELECT * FROM tasks"))
        await self.plan(dict(title="First", depends_on=["next"]), dict(key="next", title="Other"))
        self.assertFalse(store.rows("SELECT * FROM tasks"))

    async def test_fallback_and_unavailable_override(self):
        from hq.routing import route
        self.assertEqual(route("complex", "", [])[0], "")
        self.assertEqual(route("simple", "", ["p/only"])[0], "p/only")
        self.assertEqual(route("standard", "", ["p/deep", "p/standard"])[0], "p/standard")
        await self.plan(dict(title="Override", model="test/fast#low"))
        with patch("hq.routing.available_models", return_value=["test/deep"]):
            await worker.run_task(store.claim(), False, 5)
        self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "blocked")

    async def test_override_must_match_full_model_version(self):
        question = "Use test/fast-5.4."
        await self.plan(dict(title="Wrong version", model="test/fast-5"), question=question)
        self.assertFalse(store.rows("SELECT chosen_model FROM tasks"))
        await self.plan(dict(title="Exact version", model="test/fast-5.4"), question=question)
        self.assertEqual(store.rows("SELECT chosen_model FROM tasks"), [{"chosen_model": "test/fast-5.4"}])
