import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import bridge, chat, integration, store, usage, workspaces


class Review(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp + "/data"))
        store.seed()
        self.root = Path(temp) / "project"
        self.root.mkdir()
        git = workspaces.git
        git(self.root, "init", "-b", "main")
        for k, v in [("user.name", "Test"), ("user.email", "test@example.org"), ("commit.gpgsign", "false")]:
            git(self.root, "config", k, v)
        (self.root / "file").write_text("base\n")
        (self.root / "tests").mkdir()
        (self.root / "tests/test_result.py").write_text(
            "import unittest\nfrom pathlib import Path\n"
            "class Result(unittest.TestCase):\n"
            "    def test_result(self):\n"
            "        self.assertEqual(Path('file').read_text().strip(), 'change')\n")
        git(self.root, "add", "file", "tests")
        git(self.root, "commit", "-m", "base")
        self.turn = dict(agent_id=1, directory=str(self.root))

    def assign(self, title="Change", **options):
        msg = json.dumps(dict(title=title, criteria="Check", **options))
        with store.connect() as db:
            return chat.delegate(db, self.turn, "HQ_TASK " + msg)

    def review(self, verify=False):
        self.assign(isolated=True, verify=verify)
        self.assign("Next", depends_on=[1])
        task = store.claim()
        workspaces.prepare(task)
        self.tree = Path(task["directory"])
        (self.tree / "file").write_text("change\n")
        store.transition(1, "review", report=["HQ_REPORT done\nSubject: change ready"])

    def apply(self, action):
        view = bridge.perform("git", {"id": 1})
        self.assertEqual(view["action"], action, view["text"])
        bridge.perform("git", dict(id=1, operation=action, preview=view["preview"]))

    def test_duplicate_policy(self):
        self.assign()
        for option in ("isolated", "verify"):
            with self.assertRaisesRegex(ValueError, "isolation or verification"):
                self.assign(**{option: True})
        self.assertIn("Already assigned", self.assign())
        self.assertEqual(len(store.rows("SELECT * FROM tasks")), 1)

    def test_accept_checks_actual_target_and_preserves_evidence(self):
        self.review()
        with self.assertRaisesRegex(ValueError, "outstanding"):
            store.transition(1, "done")
        self.assertIsNone(store.claim())
        self.apply("commit")
        with self.assertRaisesRegex(ValueError, "missing"):
            bridge.perform("transition", dict(id=1, status="done", note="accepted"))
        self.assertIsNone(store.claim())
        self.apply("merge")
        self.assertIsNone(store.claim())
        self.assertEqual((self.root / "file").read_text(), "change\n")
        self.apply("accept")
        task = store.rows("SELECT * FROM tasks WHERE id=1")[0]
        self.assertEqual(task["integrated_commit"], workspaces.git(self.root, "rev-parse", "HEAD"))
        self.assertIn("change ready", task["note"])
        self.apply("cleanup")
        self.assertFalse(self.tree.exists())
        self.apply("restore")
        self.assertEqual((self.tree / "file").read_text(), "change\n")
        self.assertEqual(store.claim()["title"], "Next")

    def test_failed_combined_suite_preserves_target_and_cleans_up(self):
        self.review()
        self.apply("commit")
        git = workspaces.git
        (self.root / "tests/test_result.py").write_text(
            "import unittest\nfrom pathlib import Path\n"
            "class Combined(unittest.TestCase):\n"
            "    def test_contract(self):\n"
            "        self.assertEqual(Path('file').read_text().strip(), 'base')\n")
        git(self.root, "commit", "-am", "new contract on target")
        before = git(self.root, "worktree", "list", "--porcelain")
        with self.assertRaisesRegex(ValueError, "test_contract"):
            self.apply("merge")
        self.assertEqual(git(self.root, "worktree", "list", "--porcelain"), before)
        self.assertIsNone(store.claim())
        self.assertEqual((self.root / "file").read_text(), "base\n")

    def test_external_merge_and_target_movement_require_tests(self):
        self.review()
        self.apply("commit")
        git = workspaces.git
        git(self.root, "merge", "--ff-only", "hq/task-1")
        with self.assertRaisesRegex(ValueError, "integration tests"):
            store.transition(1, "done")
        self.apply("test")
        git(self.root, "commit", "--allow-empty", "-m", "moved")
        with self.assertRaisesRegex(ValueError, "integration tests"):
            store.transition(1, "done")
        self.apply("test")
        self.apply("accept")

    def test_moving_target_during_checks_and_timeout(self):
        self.review()
        self.apply("commit")
        git = workspaces.git
        def concurrent_change(root, commit):
            store.event("Queue remains writable")
            git(root, "commit", "--allow-empty", "-m", "concurrent")
            return "ok"
        with patch.object(integration, "check", concurrent_change), self.assertRaisesRegex(ValueError, "changed"):
            self.apply("merge")
        git(self.root, "config", "hq.testCommand", "sleep 10")
        with patch.object(integration, "TIMEOUT", .05), self.assertRaisesRegex(ValueError, "timed out"):
            self.apply("merge")
        self.assertEqual((self.root / "file").read_text(), "base\n")
        self.assertIsNone(store.claim())

    def test_unrecognized_project_fails_closed(self):
        self.review()
        (self.tree / "tests/test_result.py").unlink()
        self.apply("commit")
        with self.assertRaisesRegex(ValueError, "No test suite"):
            self.apply("merge")
        workspaces.git(self.root, "config", "hq.testCommand", "grep change file")
        self.apply("merge")
        self.apply("accept")

    def test_config_change_invalidates_pass(self):
        self.review()
        self.apply("commit")
        self.apply("merge")
        workspaces.git(self.root, "config", "hq.testCommand", "grep missing file")
        with self.assertRaisesRegex(ValueError, "integration tests"):
            store.transition(1, "done")
        with self.assertRaisesRegex(ValueError, "Integration tests failed"):
            self.apply("test")
        self.assertIsNone(store.claim())

    def test_detect_multiple_suites(self):
        (self.root / "package.json").write_text('{"scripts":{"test":"node --test"}}')
        (self.root / "pnpm-lock.yaml").touch()
        (self.root / "go.mod").touch()
        (self.root / "Cargo.toml").touch()
        (self.root / "tests/conftest.py").touch()
        plan = integration.commands(self.root, self.root)
        self.assertEqual(plan[:-1], [["pnpm", "test"], ["cargo", "test", "--workspace"],
                                     ["go", "test", "./..."]])
        self.assertEqual(plan[-1][1:], ["-m", "pytest"])

    def test_conflict_keeps_both_checkouts_clean(self):
        self.review()
        self.apply("commit")
        (self.root / "file").write_text("different\n")
        workspaces.git(self.root, "commit", "-am", "competing change")
        with self.assertRaisesRegex(ValueError, "Merge blocked"):
            self.apply("merge")
        self.assertTrue(workspaces.clean(self.root) and workspaces.clean(self.tree))
        self.assertEqual((self.root / "file").read_text(), "different\n")
        self.assertIsNone(store.claim())

    def test_diverged_merge_verification_and_cleanup(self):
        self.review(verify=True)
        self.apply("commit")
        workspaces.git(self.root, "commit", "--allow-empty", "-m", "another task")
        self.apply("merge")
        self.assertEqual(len(workspaces.git(self.root, "show", "-s", "--format=%P").split()), 2)
        self.apply("accept")
        with self.assertRaisesRegex(ValueError, "verification"):
            self.apply("cleanup")
        check = store.claim()
        self.assertEqual(check["verify_task"], 1)
        self.assertIsNone(store.claim())
        workspaces.prepare(check)
        self.assertEqual(check["directory"], str(self.tree))

    def test_stale_diff_untracked_files_and_wrong_branch(self):
        self.review()
        view = workspaces.manage(1)
        self.assertIn("+change", view["text"])
        (self.tree / "file").write_text("revised\n")
        with self.assertRaisesRegex(ValueError, "Refresh"):
            workspaces.manage(1, "commit", view["preview"])
        (self.tree / "private").write_text("secret")
        self.assertEqual(workspaces.manage(1)["action"], "include")
        self.assertNotIn("secret", workspaces.manage(1)["text"])
        self.apply("include")
        self.assertIn("+secret", workspaces.manage(1)["text"])
        workspaces.git(self.root, "switch", "-c", "wrong")
        with self.assertRaisesRegex(ValueError, "main"):
            store.transition(1, "done")


class UsageRecovery(unittest.TestCase):
    def setUp(self):
        path = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HQ_HOME=path))
        store.seed()
        self.ref = chat.send(1, path, "Hi")

    def test_replay_and_failed_write(self):
        def write(key):
            usage.record("chat", self.ref, "/", "m", usage.empty() | {"input": 100, "cost": .1},
                         session="session", event_id=key)
        with patch("hq.usage._save", side_effect=sqlite3.OperationalError("busy")), self.assertLogs():
            write("step1")
        self.assertEqual(len(usage.pending()), 1)
        packet = json.loads(usage.pending()[0].read_text())
        usage._save(packet)  # Crash between commit and deleting the packet.
        self.assertTrue(usage.recover())
        write("step1")
        write("step2")
        self.assertFalse(usage.pending())
        self.assertEqual(store.rows("SELECT tokens,cost FROM turns"), [{"tokens": 200, "cost": .2}])
        self.assertEqual(len(store.rows("SELECT * FROM usage")), 2)

    def test_claude_repeated_result(self):
        event = dict(type="result", session_id="abc", uuid="event1",
                     model_usage_since_last_result={"m": {"inputTokens": 17}})
        for _ in range(2):
            run = usage.ClaudeRun()
            run.observe(event)
            run.observe(event)
            usage.record_run("chat", self.ref, "/", run)
        self.assertEqual(store.rows("SELECT tokens FROM turns"), [{"tokens": 17}])


class ReviewUI(unittest.IsolatedAsyncioTestCase):
    async def test_git_review_from_details(self):
        from hq.ui import Detail, GitReview, HQ

        case = Review()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.review()
        app = HQ()
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(Detail(1))
            self.assertFalse(app.screen.query_one("#accept").display)
            await pilot.press("b")
            await pilot.pause()
            self.assertIsInstance(app.screen, GitReview)
            self.assertIn("+change", str(app.screen.query_one("#git-diff").renderable))
            self.assertEqual(app.screen.view["action"], "commit")
            await pilot.press("q")
            self.assertIsInstance(app.screen, Detail)
