import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import bridge, chat, store, worker
from hq.ui import HQ


def visible(app):
    return "\n".join(strip.text for strip in app.screen._compositor.render_strips())


class Commands(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name, HQ_OPENCODE="/bin/false"))
        self.enterContext(patch("hq.ui.ensure_worker"))
        self.enterContext(patch("os.getcwd", return_value=temp.name))
        store.seed()
        store.execute("UPDATE agents SET model='test/chat'")

    def thread(self):
        return store.rows(*chat.visible(1, str(self.root), "question,status"))

    def test_clear_hides_history_and_starts_a_fresh_session(self):
        chat.send(1, str(self.root), "Old question")
        store.execute("UPDATE turns SET status='sent',session='old-session'")
        chat.clear(1, str(self.root))
        self.assertEqual(self.thread(), [])
        chat.send(1, str(self.root), "New question")
        self.assertEqual(store.claim_turn()["session"], "")
        self.assertEqual(len(store.rows("SELECT * FROM turns")), 3)  # nothing deleted

    def test_clear_refuses_while_replying_and_stop_retry(self):
        chat.send(1, str(self.root), "Slow")
        with self.assertRaises(ValueError):
            chat.clear(1, str(self.root))
        chat.stop(1, str(self.root))
        self.assertEqual(self.thread()[0]["status"], "failed")
        chat.retry(1, str(self.root))
        self.assertEqual([t["status"] for t in self.thread()], ["queued", "failed"])
        store.claim_turn()
        chat.stop(1, str(self.root))
        self.assertEqual(self.thread()[0]["status"], "stopping")
        with self.assertRaises(ValueError):
            chat.retry(1, str(self.root))

    async def test_worker_cancels_a_stopped_reply(self):
        exe = self.root / "slow"
        exe.write_text("#!/bin/sh\nsleep 30\n")
        exe.chmod(0o755)
        os.environ["HQ_OPENCODE"] = str(exe)
        chat.send(1, str(self.root), "Think for a long time")
        server = asyncio.create_task(worker.serve(concurrency=1, timeout=60))
        try:
            for _ in range(50):
                await asyncio.sleep(0.1)
                if self.thread()[0]["status"] == "running":
                    break
            chat.stop(1, str(self.root))
            for _ in range(50):
                await asyncio.sleep(0.1)
                if self.thread()[0]["status"] == "failed":
                    break
            row = store.rows("SELECT status,answer FROM turns")[0]
            self.assertEqual(row["status"], "failed")
            self.assertIn("Stopped by you", row["answer"])
        finally:
            server.cancel()
            await asyncio.gather(server, return_exceptions=True)

    async def test_slash_commands_history_and_metadata(self):
        chat.send(1, str(self.root), "Earlier message")
        store.execute("""UPDATE turns SET status='sent',answer='Hello',
                         reported_model='test/actual',replied='2026-12-16 10:00:00'""")
        app = HQ()
        async with app.run_test(size=(100, 34)) as pilot:
            await pilot.press("i", "/", "c")
            self.assertIn("Start fresh", visible(app))
            await pilot.press("tab")
            self.assertEqual(app.query_one("#prompt").text, "/clear")
            await pilot.press("ctrl+u")
            app.query_one("#prompt").load_text("")
            await pilot.press("up")
            self.assertEqual(app.query_one("#prompt").text, "Earlier message")
            await pilot.press("down")
            self.assertEqual(app.query_one("#prompt").text, "")
            app.query_one("#prompt").load_text("/clear")
            await pilot.press("escape", "i")
            self.assertIn("test/actual", visible(app))
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(self.thread(), [])
            app.query_one("#prompt").load_text("/nope")
            await pilot.press("enter")
            self.assertIn("Unknown command", visible(app))
            app.query_one("#prompt").load_text("/help")
            await pilot.press("enter")
            self.assertIn("/recall", visible(app))

    def test_upgrade_keeps_old_item_turns_out_of_chat_and_dispatch(self):
        store.execute("""INSERT INTO turns(agent_id,directory,question,topic,session)
                         VALUES(1,?,'Old instruction','task:1','old-session')""", (str(self.root),))
        self.assertIsNone(store.claim_turn())
        store.seed()
        self.assertEqual(self.thread(), [])
        self.assertEqual(store.rows("SELECT status FROM turns"), [{"status": "failed"}])
        chat.send(1, str(self.root), "New question")
        turn = store.claim_turn()
        self.assertEqual((turn["question"], turn["session"]), ("New question", ""))
        with self.assertRaises(ValueError):
            bridge.perform("stop_turn", {"agent": 1, "topic": "task:1"})
        self.assertEqual(self.thread()[0]["status"], "running")

    async def test_archive_opens_decision_without_starting_chat(self):
        from hq.ui import Form
        store.request_decision("Ship?", "Yes or no", None)
        app = HQ()
        async with app.run_test() as pilot:
            await pilot.press("4", "e")
            self.assertIs(app.screen, app.board)
            await pilot.press("enter")
            self.assertIsInstance(app.screen, Form)
            self.assertEqual(self.thread(), [])

    async def test_report_opens_task_with_session_button(self):
        from hq.ui import Detail, MemoView
        store.execute("""INSERT INTO tasks(agent_id,directory,title,criteria,session,status)
                         VALUES(1,?,'Check','Verify','existing','done')""", (str(self.root),))
        store.execute("INSERT INTO findings(task_id,message) VALUES(1,'Result')")
        app = HQ()
        async with app.run_test() as pilot:
            await pilot.press("2", "enter")
            self.assertIsInstance(app.screen, MemoView)
            await pilot.press("w", "enter")
            self.assertIsInstance(app.screen, Detail)
            self.assertTrue(app.screen.query_one("#open").display)
            self.assertEqual(self.thread(), [])
