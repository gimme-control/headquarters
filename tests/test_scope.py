import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import chat, coordinator, memory, routing, store, worker
from hq.ui import HQ, Recall


class Scope(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HQ_HOME=self.folder, HQ_OPENCODE="/bin/false"))
        self.enterContext(patch("os.getcwd", return_value=self.folder))
        store.seed()
        self.turn = dict(id=chat.send(1, self.folder, "hello"), directory=self.folder, agent_id=1,
                         instructions="test", question="hello")

    def done(self, directory=None):
        return store.execute("""INSERT INTO tasks(title,criteria,directory,agent_id,status,note)
            VALUES ('Parser history','Parse',?,1,'done','Historical proof')""", (directory or self.folder,))

    def test_no_completed_work_leaks_through_inbox_decisions_or_review(self):
        tid = self.done()
        store.execute("INSERT INTO findings(message,task_id) VALUES('Old finding',?)", (tid,))
        store.execute("INSERT INTO decisions(question,options,task_id) VALUES('Old question','x',?)", (tid,))
        store.execute("""INSERT INTO turns(agent_id,directory,question,answer,mode,status)
                         VALUES(1,?,'','Old assessment','coordinate','sent')""", (self.folder,))
        prompt = chat.context(self.turn)
        for value in ("Parser history", "Historical proof", "Old finding", "Old question", "Old assessment"):
            self.assertNotIn(value, prompt)
        self.done("/elsewhere")
        self.assertEqual([r["id"] for r in chat.recall(store.rows, self.folder, "parser")], [tid])
        prompt, state, _ = chat.build(dict(self.turn, question=f"Revisit task #{tid}"))
        self.assertIn("Historical proof", prompt)
        self.assertNotIn("Historical proof", json.dumps(state))
        store.trash(tid)
        self.assertFalse(chat.recall(store.rows, self.folder, f"#{tid}"))

    async def test_recall_does_not_start_chat(self):
        self.done()
        app = HQ()
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.press("i")
            app.query_one("#prompt").load_text("/recall parser")
            await pilot.press("enter")
            self.assertIsInstance(app.screen, Recall)
            self.assertEqual(app.screen.matches[0]["result"], "Historical proof")
            self.assertEqual(len(store.rows("SELECT * FROM turns")), 1)

    def test_context_selection_applies_to_reviews_and_retries(self):
        with store.connect() as db:
            for name in ("Relevant", "Unrelated"):
                memory.remember(db, {"category": "Company", "body": name}, "You")
            chat.delegate(db, self.turn, 'HQ_TASK {"title":"Build","criteria":"test","context_ids":[1]}')
        store.execute("UPDATE turns SET status='sent'")
        task = store.claim()
        self.assertIn("Relevant", worker.task_prompt(task))
        self.assertNotIn("Unrelated", worker.task_prompt(task))
        store.transition(1, "review", report=["HQ_REPORT done\nSubject: ok"])
        coordinator.wake(0)
        review = store.claim_turn()
        self.assertIn("Relevant", coordinator.prompt(review))
        self.assertNotIn("Unrelated", coordinator.prompt(review))
        with store.connect() as db, self.assertRaises(ValueError):
            chat.delegate(db, review, 'HQ_TASK {"title":"Check","criteria":"x","read_only":true,"context_ids":[2]}')
        store.transition(1, "queued", "Shared retry", share=True)
        with store.connect() as db:
            for row in memory.active():
                if row["category"] == "Company":
                    memory.remember(db, dict(row, archived=True), "You")
        prompt = worker.resume_prompt(store.claim())
        self.assertIn("Shared retry", prompt)
        self.assertIn("Relevant", prompt)
        self.assertNotIn("Unrelated", prompt)

    async def test_chat_cooldown_prevents_another_launch(self):
        exe = Path(self.folder) / "fake"
        exe.write_text("""#!/bin/sh
if [ "$1" = models ]; then echo test/bad; exit; fi
echo launch >> calls
echo '{"type":"error","error":{"message":"Model unavailable: test/bad"}}'
exit 1
""")
        exe.chmod(0o755)
        os.environ["HQ_OPENCODE"] = str(exe)
        store.execute("UPDATE turns SET chosen_model='test/bad'")
        await chat.run_turn(store.claim_turn(), 5)
        store.execute("UPDATE agents SET model='test/bad#high'")
        chat.send(1, self.folder, "retry")
        await chat.run_turn(store.claim_turn(), 5)
        self.assertEqual((exe.parent / "calls").read_text(), "launch\n")
        self.assertIn("cooling down", store.rows("SELECT answer FROM turns WHERE id=2")[0]["answer"])
        with patch.dict(os.environ, HQ_MODEL_COOLDOWN="0"):
            self.assertEqual((await routing.preflight("test/bad", self.folder))[0], "test/bad")

    async def test_retry_rechecks_inventory(self):
        store.execute("""INSERT INTO tasks(title,criteria,directory,agent_id,chosen_model,route_reason)
                         VALUES ('Test','Check',?,1,'test/old','OpenCode')""", (self.folder,))
        with patch("hq.routing.inventory", return_value=["test/new"]), patch("hq.worker.invoke") as call:
            await worker.run_task(store.claim(), False, 3)
            call.assert_not_called()
        self.assertIn("not in OpenCode", store.rows("SELECT note FROM tasks")[0]["note"])
