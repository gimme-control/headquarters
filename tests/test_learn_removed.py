"""Learn is gone: no key, screen, form, bridge action or worker path. Shared helpers moved,
old Learn messages fail cleanly, and nothing in the database is destroyed."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import bridge, chat, memos, store, ui, worker
from hq.ui import HQ, Detail


def visible(app):
    return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


class LearnRemoved(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name))
        self.enterContext(patch("hq.ui.ensure_worker"))
        store.seed()
        store.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,status,session,note)
                         VALUES('Lookup',1,?,'Measure p95','blocked','ses','Stopped by operator.')""",
                      (temp.name,))

    def learn_turn(self, status, topic="task:1", answer=""):
        return store.execute(
            """INSERT INTO turns(agent_id,directory,question,topic,mode,status,answer,task_id)
               VALUES(1,?,'why?',?,'ask',?,?,1)""", (str(self.root), topic, status, answer))

    def test_modules_and_actions_are_gone(self):
        package = Path(ui.__file__).parent
        for name in ("learning.py", "study.py"):
            self.assertFalse((package / name).exists(), name)
        for path in package.glob("*.py"):
            self.assertNotRegex(path.read_text(), r"from \.?(learning|study) import|import (learning|study)\b|\b(learning|study)\.", path.name)
        with self.assertRaisesRegex(ValueError, "Learn removed"):
            bridge.perform("learn", {"subject": "task:1", "question": "why?"})
        source = Path(ui.__file__).read_text() + Path(chat.__file__).read_text()
        for word in ("learning.", "study.", "learn-chips", "LEARN", "learning_background"):
            self.assertNotIn(word, source)

    def test_shared_read_only_env_moved_to_worker(self):
        with patch.dict(os.environ, OPENCODE_CONFIG_CONTENT=json.dumps({"policies": [{"x": 1}]})):
            policies = json.loads(worker.restricted_env()["OPENCODE_CONFIG_CONTENT"])["policies"]
        self.assertEqual(policies[0], {"x": 1})
        self.assertEqual(policies[1], {"action": "tool.use", "resource": "*", "effect": "deny"})
        self.assertEqual({p["resource"] for p in policies[2:]}, {"read:*", "glob:*", "grep:*"})

    def test_upgrade_fails_waiting_learn_turns_and_keeps_the_rest(self):
        queued, running, stopping = (self.learn_turn(s) for s in ("queued", "running", "stopping"))
        sent = self.learn_turn("sent", topic="decision:4", answer="Earlier reply")
        chat_turn = chat.send(1, str(self.root), "Main chat")
        store.seed()
        rows = {r["id"]: r for r in store.rows("SELECT id,status,answer FROM turns")}
        for tid in (queued, running, stopping):
            self.assertEqual((rows[tid]["status"], rows[tid]["answer"]), ("failed", "Learn removed"))
        self.assertEqual((rows[sent]["status"], rows[sent]["answer"]), ("sent", "Earlier reply"))
        self.assertEqual(rows[chat_turn]["status"], "queued")
        self.assertEqual(store.claim_turn()["id"], chat_turn)

    async def test_a_learn_turn_from_an_old_client_is_refused(self):
        turn = self.learn_turn("queued")
        self.assertIsNone(store.claim_turn())
        with self.assertRaisesRegex(ValueError, "Learn removed"):
            bridge.perform("chat", {"topic": "task:1", "agent": 1, "question": "why?"})
        store.seed()
        row = store.rows("SELECT status,answer FROM turns WHERE id=?", (turn,))[0]
        self.assertEqual((row["status"], row["answer"]), ("failed", "Learn removed"))

    def test_upgrade_preserves_open_evidence_and_legacy_sessions(self):
        store.request_decision("Your question?", "Two alternatives", None)
        chat.send(1, str(self.root), "Previous conversation")
        with store.connect() as db:
            db.execute("UPDATE turns SET session='legacy', status='sent'")
            db.execute("ALTER TABLE decisions DROP COLUMN facts")
            db.execute("ALTER TABLE turns DROP COLUMN topic")
            db.execute("ALTER TABLE turns DROP COLUMN mode")
            db.execute("DROP TABLE findings")
            db.execute("CREATE TABLE relays(status TEXT, updated TEXT, receipt TEXT)")
            db.execute("INSERT INTO relays(status) VALUES ('pending')")
        store.seed()
        store.seed()
        decision = store.rows("SELECT * FROM decisions")[0]
        self.assertEqual(decision["facts"], "Two alternatives")
        self.assertNotIn("created", decision)
        self.assertEqual(store.rows("SELECT status FROM relays"), [{"status": "cancelled"}])
        chat.send(1, str(self.root), "Back")
        self.assertEqual(store.claim_turn()["session"], "legacy")

    def test_report_instructions_ask_for_a_short_headline_and_body(self):
        for text in (memos.STYLE, memos.INSTRUCTIONS):
            self.assertIn("80 characters or less", text)
            self.assertIn("3-6 sentences", text)
        self.assertIn("what you need from the user", memos.STYLE)
        self.assertIn("key evidence", memos.STYLE)
        self.assertIn(memos.STYLE, memos.INSTRUCTIONS)
        task = dict(store.rows("SELECT * FROM tasks")[0], name="HQ", instructions="",
                    objective="", decisions="")
        self.assertIn(memos.INSTRUCTIONS, worker.task_prompt(task))
        self.assertIn(memos.INSTRUCTIONS, worker.resume_prompt(task))

    async def test_no_learn_in_the_interface(self):
        app = HQ()
        async with app.run_test(size=(120, 34)) as pilot:
            for page in ("1", "2", "3", "4"):
                await pilot.press(page)
                await pilot.pause()
                self.assertNotIn("learn", visible(app).lower())
            self.assertNotIn("Operations", visible(app))
            await pilot.press("2", "e")  # e does nothing now
            await pilot.pause()
            self.assertIs(app.screen, app.board)
            self.assertEqual(store.rows("SELECT * FROM turns WHERE topic!=''"), [])
            sheet = "\n".join(f"{key} {action}" for _, rows in ui.SHORTCUTS for key, action in rows)
            self.assertNotIn("Learn", sheet)
            self.assertNotIn("Operations", sheet)
            self.assertIn("w go to agent", sheet)
            await pilot.press("3", "enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, Detail)
            self.assertFalse(app.screen.query("#learn"))
            self.assertNotIn("Learn", visible(app))
