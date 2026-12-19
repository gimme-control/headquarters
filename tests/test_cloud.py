import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq.cloud import Cloud
from hq.ui import HQ


class CloudTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cloud = Cloud("test")
        # Use the real stdio server with a separate data directory, without SSH.
        self.cloud.command = [
            "env",
            f"HQ_HOME={self.root}/server",
            sys.executable,
            "-m",
            "hq.bridge",
        ]
        self.addCleanup(self.cloud.db.close)
        self.addAsyncCleanup(self.cloud.disconnect)
        await self.cloud.request()

    async def queued_task(self, title):
        with sqlite3.connect(self.root / "server/hq.db") as db:
            db.execute("INSERT INTO tasks(title,agent_id,directory,criteria) VALUES (?,1,?,?)",
                       (title, str(self.root), "Measure"))
        await self.cloud.request()

    async def test_sync_ignores_legacy_relay_table(self):
        self.cloud.apply({
            "directory": self.cloud.directory,
            "home": self.cloud.home,
            "tables": {
                "relays": [{"id": 1}],
                "meta": [{"key": "heartbeat", "value": "updated"}],
            },
        })
        self.assertEqual(self.cloud.rows("SELECT value FROM meta"), [{"value": "updated"}])

    async def test_remote_actions_and_reconnection(self):
        cloud = self.cloud
        pid = cloud.process.pid
        await cloud.request("settings", id=1, model="test/model")
        await cloud.request("chat", agent=1, question="first\nsecond")
        self.assertEqual(
            cloud.rows("SELECT chosen_model FROM turns"), [{"chosen_model": "test/model"}]
        )
        with self.assertRaises(ValueError):
            await cloud.request("task")
        await self.queued_task("Investigate")
        await cloud.request(
            "decision", kind="Required", task=1, question="Where?", options="A or B", answer=""
        )
        self.assertEqual(cloud.rows("SELECT status FROM tasks")[0]["status"], "blocked")
        await cloud.request("answer", id=1, previous="", answer="B", resume=True)
        self.assertEqual(cloud.rows("SELECT status FROM tasks")[0]["status"], "queued")
        await cloud.request("context", category="Preference", body="Write tests")
        with self.assertRaisesRegex(ValueError, "changed"):
            await cloud.request("context", id=2, version=0, category="Preference", body="Stale")
        self.assertEqual(cloud.process.pid, pid)
        log = self.root / "server/logs/task-1.log"
        log.parent.mkdir(exist_ok=True)
        log.write_text("evidence from server")
        await cloud.request(tid=1)
        self.assertEqual(cloud.logs[1], "evidence from server")
        cloud.process.kill()
        await cloud.process.wait()
        with self.assertRaises(OSError):
            await cloud.request("chat", agent=1, question="not automatically replayed")
        self.assertFalse(cloud.connected)
        await cloud.request()
        self.assertNotEqual(cloud.process.pid, pid)
        self.assertEqual(cloud.rows("SELECT question FROM turns"), [{"question": "first\nsecond"}])

    async def test_remote_inbox_and_trash_survive_reconnection(self):
        cloud = self.cloud
        await self.queued_task("Benchmark")
        with sqlite3.connect(self.root / "server/hq.db") as db:
            db.execute("INSERT INTO findings(task_id,message) VALUES(1,'Result')")
        await cloud.request("transition", id=1, status="stop", note="Paused")
        await cloud.request("inbox", key="u1", add=False)
        await cloud.disconnect()
        await cloud.request()
        self.assertEqual(cloud.rows("SELECT seen FROM findings"), [{"seen": 1}])
        await cloud.request("trash", id=1)
        self.assertEqual(cloud.rows("SELECT deleted FROM tasks"), [{"deleted": 1}])
        await cloud.request("restore", id=1)
        self.assertEqual(
            cloud.rows("SELECT status FROM tasks WHERE deleted=0"), [{"status": "blocked"}]
        )

    async def test_typing_navigation_and_ctrl_c_during_slow_sync(self):
        app = HQ(cloud=self.cloud)
        with (
            patch("hq.store.connect", side_effect=AssertionError("local database accessed")),
            patch.object(app, "notify") as notify,
            patch.object(app, "bell") as bell,
        ):
            async with app.run_test(size=(150, 40)) as pilot:
                async with self.cloud.lock:
                    await pilot.press("i", *"draft", "ctrl+c", "escape", "ctrl+c", "2", "1")
                    self.assertEqual(app.query_one("#prompt").text, "draft")
                    self.assertGreater(app.query_one("#composer").size.width, 130)
                    self.assertIs(app.screen, app.board)
                await pilot.press("i", "enter")
                await pilot.pause()
                self.assertEqual(
                    self.cloud.rows("SELECT question FROM turns"), [{"question": "draft"}]
                )
                notify.assert_not_called()
                bell.assert_not_called()

    async def test_memo_reader_archives_only_the_selected_memo(self):
        await self.queued_task("Benchmark")
        with sqlite3.connect(self.root / "server/hq.db") as db:
            db.execute("""INSERT INTO findings(task_id,message,memo,created)
                          VALUES(1,'Result','Full evidence','2001-02-03 12:34:56')""")
        await self.cloud.request()
        app = HQ(cloud=self.cloud)
        async with app.run_test(size=(90, 26)) as pilot:
            await pilot.press("2", "enter")
            body = str(app.screen.content)
            self.assertIn("Agent #1 · Benchmark", body)
            self.assertIn("Full evidence", body)
            self.assertNotIn("2001", body)
            await pilot.press("x")
            await pilot.pause()
            self.assertEqual(self.cloud.rows("SELECT seen FROM findings"), [{"seen": 1}])
            self.assertEqual(self.cloud.rows("SELECT status FROM tasks"), [{"status": "queued"}])
            await pilot.press("4", "r", "2")
            self.assertEqual(app.selected_key("decisions"), "u1")
