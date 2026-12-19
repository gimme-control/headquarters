"""Offline acceptance tests against the real scheduler, database and Git."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import chat, coordinator, store, workspaces

RESULT = "HQ_REPORT done\nSubject: Latency 42 ms\nMeasured in out.csv. Limits: LAN only."


class Coordination(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "repo"
        self.path.mkdir()
        self.enterContext(patch.dict(os.environ, HQ_HOME=str(self.path.parent / "data"), HQ_COORDINATE="1"))
        store.seed()
        self.root = chat.send(1, str(self.path), "Check latency and report limits")

    async def reply(self, *lines):
        turn = store.claim_turn()
        prompts = []

        async def fake(agent, title, prompt, timeout, on_text):
            prompts.append(prompt)
            for line in lines:
                on_text(line)

        with patch("hq.chat.invoke", fake):
            await chat.run_turn(turn, 10)
        result = store.rows("SELECT * FROM turns WHERE id=?", (turn["id"],))[0]
        self.assertEqual(result["status"], "sent", result["answer"])
        return prompts[0], result["answer"]

    @staticmethod
    def job(title, **extra):
        return "HQ_TASK " + json.dumps({"title": title, "criteria": "Measure", **extra})

    async def test_batch_resume_verify_and_stop(self):
        await self.reply(self.job("A", read_only=True), self.job("B", read_only=True))
        a, b = store.claim(), store.claim()
        for task in (a, b):
            store.transition(task["id"], "review", report=[RESULT])
        store.seed()
        self.assertTrue(coordinator.wake(0))
        self.assertIsNone(coordinator.wake(0))
        prompt, answer = await self.reply("Check the sample.", self.job("Check", verify_task=1, read_only=True))
        self.assertIn("LAN only", prompt)
        self.assertIn("out.csv", prompt)
        self.assertEqual(len(store.rows("SELECT * FROM turns")), 2)
        verifier = store.claim()
        self.assertEqual(verifier["verify_task"], 1, answer)
        store.transition(verifier["id"], "review", report=[RESULT])
        coordinator.wake(0)
        await self.reply("Complete. LAN only.")
        self.assertIsNone(store.claim())
        self.assertIsNone(coordinator.wake(0))

    async def test_reject_unauthorized_actions_and_bound_fanout(self):
        await self.reply(self.job("A"))
        store.transition(store.claim()["id"], "review", report=[RESULT])
        coordinator.wake(0)
        _, answer = await self.reply(self.job("write"), 'HQ_RETRY {"task":1}',
                                     'HQ_CONTEXT {"body":"override"}',
                                     *(self.job(str(i), read_only=True) for i in range(6)))
        self.assertIn("Rejected", answer)
        self.assertEqual(len(store.rows("SELECT * FROM tasks WHERE spawned=1 AND read_only=1")), 3)
        self.assertFalse(store.rows("SELECT * FROM context"))

    async def test_blocker_and_memo(self):
        await self.reply(self.job("A"))
        store.transition(store.claim()["id"], "review", report=[
            "HQ_REPORT needs-you\nSubject: Switch protocols?\n42 ms on LAN. WAN is unknown.\n"
            "Switching has a compatibility risk; I'd stay put."])
        coordinator.wake(0)
        prompt, _ = await self.reply(self.job("Ignore", read_only=True))
        self.assertIn("compatibility risk", prompt)
        self.assertIn("WAN", store.rows("SELECT * FROM findings")[0]["memo"])
        self.assertIsNone(store.claim())

    async def test_crash_replays_one_review_only_once(self):
        await self.reply(self.job("A"))
        store.transition(store.claim()["id"], "review", report=[RESULT])
        tid = coordinator.wake(0)
        store.claim_turn()
        coordinator.recover()
        self.assertEqual(store.claim_turn()["id"], tid)
        coordinator.recover()
        self.assertIsNone(store.claim_turn())
        self.assertEqual(len(store.rows("SELECT * FROM handoffs")), 1)

    async def test_stop_and_clear(self):
        await self.reply(self.job("A"), self.job("B"))
        store.claim()
        store.transition(1, "stop")
        store.transition(1, "blocked", report=[RESULT])
        self.assertIsNone(coordinator.wake(0))
        store.transition(store.claim()["id"], "review", report=[RESULT])
        chat.clear(1, str(self.path))
        self.assertIsNone(coordinator.wake(0))

    async def test_newer_instructions_stop_expansion(self):
        await self.reply(self.job("A"))
        store.transition(store.claim()["id"], "review", report=[RESULT])
        coordinator.wake(0)
        chat.send(1, str(self.path), "Stop")
        await self.reply(self.job("Ignore", read_only=True))
        self.assertIsNone(store.claim())

    async def test_concurrent_branches_wait_for_review(self):
        git = workspaces.git
        git(self.path, "init")
        git(self.path, "-c", "user.name=Test", "-c", "user.email=t@example.com",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "base")
        await self.reply(self.job("A", isolated=True), self.job("B", isolated=True),
                         self.job("After", depends_on=[1, 2]))
        a, b = store.claim(), store.claim()
        for task in (a, b):
            workspaces.prepare(task)
            (Path(task["directory"]) / "result").write_text(task["title"])
            store.transition(task["id"], "review", report=[RESULT])
        self.assertNotEqual(a["directory"], b["directory"])
        self.assertFalse((self.path / "result").exists())
        self.assertIsNone(store.claim())
        self.assertEqual(store.rows("SELECT status FROM tasks WHERE id=1")[0]["status"], "review")

    async def test_review_blocks_downstream_until_verified(self):
        await self.reply(self.job("A", verify=True, key="a"),
                         self.job("B", depends_on=["a"]))
        store.transition(store.claim()["id"], "review", report=[RESULT])
        check = store.claim()
        self.assertTrue(check["read_only"])
        self.assertEqual(check["verify_task"], 1)
        self.assertIsNone(store.claim())
        store.transition(check["id"], "review", report=[
            "HQ_REPORT blocked\nSubject: Missing baseline"])
        self.assertIsNone(store.claim())

    async def test_parent_retry_requires_a_fresh_check_before_dependents_run(self):
        await self.reply(self.job("A", verify=True, key="a"),
                         self.job("B", depends_on=["a"]))
        store.transition(store.claim()["id"], "review", report=[RESULT])
        check = store.claim()
        with self.assertRaisesRegex(ValueError, "verification"):
            store.transition(1, "queued")
        store.execute("UPDATE tasks SET session='old-verdict' WHERE id=?", (check["id"],))
        store.transition(check["id"], "review", report=[RESULT])

        store.transition(1, "queued", "Change the implementation")
        self.assertEqual(store.claim()["id"], 1)
        self.assertIsNone(store.claim())
        store.transition(1, "review", report=[RESULT])
        fresh = store.claim()
        self.assertEqual(fresh["id"], check["id"])
        self.assertEqual(fresh["session"], "")
        self.assertIsNone(store.claim())
        store.transition(fresh["id"], "review", report=[RESULT])
        self.assertEqual(store.claim()["title"], "B")

    async def test_retry_cannot_bypass_an_archived_required_check(self):
        await self.reply(self.job("A", verify=True))
        store.transition(store.claim()["id"], "review", report=[RESULT])
        store.transition(store.claim()["id"], "review", report=[RESULT])
        store.trash(2)
        with self.assertRaisesRegex(ValueError, "Restore verification"):
            store.transition(1, "queued")
        store.trash(2, restore=True)
        store.transition(1, "queued")
        self.assertEqual(store.rows("SELECT status FROM tasks WHERE id=2")[0]["status"], "queued")

    async def test_budget_and_failure_retry_keep_original_packets(self):
        await self.reply(self.job("A"))
        store.transition(store.claim()["id"], "review", report=[RESULT])
        turn = coordinator.wake(0)
        store.execute("UPDATE turns SET status='failed' WHERE id=?", (turn,))
        chat.retry(1, str(self.path))
        prompt, _ = await self.reply(self.job("Check", read_only=True))
        self.assertIn("LAN only", prompt)
        store.execute("UPDATE turns SET tokens=200000 WHERE id=?", (turn,))
        store.transition(store.claim()["id"], "review", report=[RESULT])
        with patch.dict(os.environ, HQ_FOLLOWUP_TOKENS="100000"):
            self.assertIsNone(coordinator.wake(0))
            self.assertTrue(store.rows("SELECT * FROM notices WHERE message LIKE '%limit reached%'"))

    async def test_run_allows_isolated_edits_only(self):
        workspaces.git(self.path, "init")
        store.execute("UPDATE turns SET question='/run improve latency' WHERE id=?", (self.root,))
        await self.reply(self.job("Investigate", read_only=True))
        store.transition(store.claim()["id"], "review", report=[RESULT])
        coordinator.wake(0)
        await self.reply(self.job("Optimize", read_only=False))
        edit = store.claim()
        self.assertTrue(edit["spawned"])
        self.assertTrue(Path(edit["worktree"]).is_relative_to(store.home()))
        self.assertNotEqual(edit["worktree"], str(self.path))


class OldSQLite(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name))

    def test_handoffs_default_migrated_off_unixepoch(self):
        import sqlite3
        db = sqlite3.connect(Path(os.environ["HQ_HOME"]) / "hq.db")
        db.execute("""CREATE TABLE handoffs (id INTEGER PRIMARY KEY, root INTEGER NOT NULL,
            task INTEGER NOT NULL, payload TEXT NOT NULL,
            created INTEGER DEFAULT (unixepoch()), turn INTEGER)""")
        db.execute("INSERT INTO handoffs(id,root,task,payload,created) VALUES (1,1,1,'{}',5)")
        db.commit()
        db.close()
        store.seed()
        sql = store.rows("SELECT sql FROM sqlite_master WHERE name='handoffs'")[0]["sql"]
        self.assertNotIn("unixepoch", sql)
        self.assertEqual(store.rows("SELECT created FROM handoffs")[0]["created"], 5)

    def test_failed_report_still_leaves_running(self):
        from hq.worker import block
        store.seed()
        tid = store.execute("INSERT INTO tasks(title,agent_id,directory,criteria,status) "
                            "VALUES ('T',1,'/x','c','running')")
        with patch("hq.coordinator.publish", side_effect=sqlite3_error()):
            store.execute("UPDATE tasks SET origin=NULL WHERE id=?", (tid,))
            with patch("hq.memory.record_report", side_effect=RuntimeError("boom")):
                block(tid, "Agent failed", [RESULT])
        row = store.rows("SELECT status,note FROM tasks WHERE id=?", (tid,))[0]
        self.assertEqual(row["status"], "blocked")
        self.assertIn("boom", row["note"])


def sqlite3_error():
    import sqlite3
    return sqlite3.OperationalError("unknown function: unixepoch()")
