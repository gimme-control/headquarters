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
    print(json.dumps({'type':'text','part':{'text':'HQ_REPORT done\\nSubject: found 42\\nHQ_END'}}))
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
            args = json.loads(worker.evidence(tid).splitlines()[0])
            self.assertEqual(args[args.index("--model")+1], model)
            self.assertEqual(args[args.index("--agent")+1], "plan")
        c = store.claim()
        self.assertIn("found 42", worker.task_prompt(c))
        await worker.run_task(c, False, 5)
        self.assertIn("test/fast#low", json.loads(worker.evidence(3).splitlines()[0]))
        self.assertTrue(all(t["route_reason"] for t in store.rows("SELECT * FROM tasks")))

    async def test_invalid_batch_and_blocked_parent(self):
        await self.plan(dict(title="First"), dict(title="Bad", depends_on=["missing"]))
        self.assertEqual([t["title"] for t in store.rows("SELECT title FROM tasks")], ["First"])
        self.assertIn("Rejected", store.rows("SELECT answer FROM turns")[0]["answer"])
        store.execute("DELETE FROM tasks")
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

    async def test_model_not_in_message_is_accepted(self):
        await self.plan(dict(title="Other", model="test/deep"), question="Do the work")
        self.assertEqual(store.rows("SELECT chosen_model FROM tasks"), [{"chosen_model": "test/deep"}])
        await self.plan(dict(title="Bad", model="not a model"), question="Do the work")
        self.assertIn("Use provider/model", store.rows("SELECT answer FROM turns ORDER BY id DESC")[0]["answer"])
        self.assertEqual(len(store.rows("SELECT * FROM tasks")), 1)

    async def test_invalid_lines_are_rejected_individually(self):
        async def reply(*args, on_text, **kwargs):
            on_text("HQ_TASK " + json.dumps(dict(key="good", title="Good", criteria="Proof")))
            on_text("HQ_TASK " + json.dumps(dict(key="bad", title="Bad", criteria="Proof", priority=9)))
            on_text("HQ_TASK " + json.dumps(dict(title="Child", criteria="Proof", depends_on=["bad"])))
            on_text("HQ_TASK " + json.dumps(dict(title="Kid", criteria="Proof", depends_on=["good"])))
            on_text("HQ_DECISION " + json.dumps(dict(kind="Required", question="Q?", task="bad")))
            on_text("HQ_TASK {not json")

        chat.send(1, str(self.root), "go")
        with patch("hq.chat.invoke", reply):
            await chat.run_turn(store.claim_turn(), 5)
        turn = store.rows("SELECT status,answer FROM turns")[0]
        self.assertEqual(turn["status"], "sent")
        self.assertEqual([t["title"] for t in store.rows("SELECT title FROM tasks ORDER BY id")], ["Good", "Kid"])
        self.assertEqual(turn["answer"].count("Rejected"), 4, turn["answer"])
        self.assertIn("Invalid priority", turn["answer"])
        self.assertIn("rejected assignment", turn["answer"])
        self.assertFalse(store.rows("SELECT * FROM decisions WHERE question='Q?'"))

    async def say(self, *lines):
        async def reply(*args, on_text, **kwargs):
            for line in lines:
                on_text(line)

        chat.send(1, str(self.root), "go")
        with patch("hq.chat.invoke", reply):
            await chat.run_turn(store.claim_turn(), 5)
        return store.rows("SELECT status,answer FROM turns ORDER BY id DESC")[0]["answer"]

    def make(self, status, **extra):
        tid = store.rows("SELECT coalesce(max(id),0)+1 AS n FROM tasks")[0]["n"]
        store.execute(
            "INSERT INTO tasks(id,directory,agent_id,title,criteria,status,session,chosen_model) "
            "VALUES (?,?,1,?,?,?,?,?)",
            (tid, extra.get("directory", str(self.root)), f"T{tid}", "Proof", status,
             "ses_old", "claude-code/claude-opus-4-5"),
        )
        if extra.get("deleted"):
            store.execute("UPDATE tasks SET deleted=1 WHERE id=?", (tid,))
        return tid

    async def test_retry_done_task_resumes_session(self):
        tid = self.make("done")
        answer = await self.say("HQ_RETRY " + json.dumps(dict(task=tid, guidance="Cover errors")))
        self.assertIn(f"↻ #{tid} retried", answer)
        job = store.claim()
        self.assertEqual((job["id"], job["session"]), (tid, "ses_old"))
        self.assertIn("Cover errors", worker.task_prompt(job))
        from hq import backends
        cmd = backends.claude_command(job, "T", auto=False, plan=False, read_tools=False)
        self.assertEqual(cmd[cmd.index("--resume") + 1], "ses_old")

    async def test_retry_rejections_and_isolation(self):
        ids = {s: self.make(s) for s in ("running", "queued", "stopping", "blocked")}
        gone = self.make("done", deleted=True)
        other = self.make("done", directory="/elsewhere")
        lines = ["HQ_RETRY " + json.dumps(dict(task=t, guidance="x")) for t in
                 (*ids.values(), gone, other, 999)]
        lines += ["HQ_RETRY {bad", "HQ_RETRY " + json.dumps(dict(task="1"))]
        answer = await self.say(*lines)
        self.assertEqual(answer.count("✗ Rejected retry"), 8, answer)
        self.assertEqual(answer.count("↻"), 1, answer)
        self.assertIn(f"↻ #{ids['blocked']} retried", answer)
        status = {r["id"]: r["status"] for r in store.rows("SELECT id,status FROM tasks")}
        for name in ("running", "queued", "stopping"):
            self.assertEqual(status[ids[name]], name)
        self.assertEqual(status[gone], "done")
        self.assertEqual(status[other], "done")
        self.assertEqual(status[ids["blocked"]], "queued")

    async def test_retry_keeps_required_decision_paused(self):
        tid = self.make("review")
        store.request_decision("Which?", "A or B", tid)
        answer = await self.say("HQ_RETRY " + json.dumps(dict(task=tid)))
        self.assertIn("✗ Rejected retry", answer)
        self.assertIn("Answer the linked decisions first", answer)
        self.assertEqual(store.rows("SELECT status FROM tasks WHERE id=?", (tid,))[0]["status"], "blocked")

    async def test_forward_reference_is_rejected_alone(self):
        await self.plan(dict(title="First", depends_on=["next"]), dict(key="next", title="Other"))
        self.assertEqual([t["title"] for t in store.rows("SELECT title FROM tasks")], ["Other"])

    async def test_unavailable_models_are_skipped_by_routing(self):
        from hq import routing
        models = ["test/standard", "test/deep"]
        self.assertEqual(routing.route("standard", "", routing.avoid(models))[0], "test/standard")
        routing.record_unavailable("test/standard#high")
        self.assertEqual(routing.avoid(models), ["test/deep"])
        with patch.dict(os.environ, HQ_EXCLUDE_MODELS="test/deep, other/x"):
            with self.assertRaises(ValueError):
                routing.avoid(models)
        with patch.dict(os.environ, HQ_MODEL_COOLDOWN="0"):
            self.assertEqual(routing.avoid(models), models)
        with patch.dict(os.environ, HQ_EXCLUDE_MODELS="test/deep", HQ_MODEL_COOLDOWN="0"):
            self.assertEqual(routing.avoid(["test/standard", "test/deep", "claude-code/opus"]),
                             ["test/standard", "claude-code/opus"])
        self.assertEqual(routing.route("standard", "", ["claude-code/opus", "test/deep"])[0], "test/deep")

    async def test_unavailable_failure_is_recorded_and_retry_reroutes(self):
        from hq import routing
        exe = self.root / "fake"
        exe.write_text("""#!/usr/bin/env python3
import sys, json
if sys.argv[1] == 'models':
    print('test/standard\\ntest/deep')
else:
    print(json.dumps({'type':'error','error':{'message':'Upstream request failed: Model is unavailable.'}}))
    sys.exit(1)
""")
        await self.plan(dict(title="Auto", complexity="standard"))
        await worker.run_task(store.claim(), False, 5)
        task = store.rows("SELECT status,chosen_model,route_reason FROM tasks")[0]
        self.assertEqual(task["status"], "blocked")
        self.assertEqual((task["chosen_model"], task["route_reason"]), ("", ""))
        self.assertEqual(routing.avoid(["test/standard", "test/deep"]), ["test/deep"])
        self.assertTrue(store.rows("SELECT 1 FROM events WHERE message LIKE '%unavailable%test/standard%' OR message LIKE '%test/standard%unavailable%'"))

    async def test_fallback_and_unavailable_override(self):
        from hq.routing import route
        self.assertEqual(route("complex", "", [])[0], "")
        self.assertEqual(route("simple", "", ["p/only"])[0], "p/only")
        self.assertEqual(route("standard", "", ["p/deep", "p/standard"])[0], "p/standard")
        await self.plan(dict(title="Override", model="test/fast#low"))
        with patch("hq.routing.available_models", return_value=["test/deep"]):
            await worker.run_task(store.claim(), False, 5)
        self.assertEqual(store.rows("SELECT status FROM tasks")[0]["status"], "blocked")

    async def test_override_is_stored_exactly_even_if_not_in_message(self):
        question = "Use test/fast-5.4."
        await self.plan(dict(title="Other version", model="test/fast-5"), question=question)
        await self.plan(dict(title="Exact version", model="test/fast-5.4"), question=question)
        self.assertEqual([r["chosen_model"] for r in store.rows("SELECT chosen_model FROM tasks ORDER BY id")],
                         ["test/fast-5", "test/fast-5.4"])
