import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import worker

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "hq-update"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, text=True,
                          capture_output=True).stdout.strip()


class RunningCommitTests(unittest.TestCase):
    def test_writes_head_of_source_checkout(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, HQ_HOME=temp):
            commit = worker.record_running_commit()
            self.assertEqual(commit, git(Path(worker.__file__).parent, "rev-parse", "HEAD"))
            self.assertEqual((Path(temp) / "running-commit").read_text().strip(), commit)


class UpdateScriptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.origin, self.repo, self.data = root / "origin.git", root / "repo", root / "data"
        self.data.mkdir()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.repo)], check=True,
                       capture_output=True)
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "t")
        self.commit("one")
        git(self.repo, "push", "-q", "origin", "HEAD:main")
        # Fake interpreter: staged import checks pass; the idle query prints $BUSY.
        python = self.repo / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/bash\nif [[ ${1:-} == - ]]; then cat >/dev/null; echo "${BUSY:-0}"; fi\n'
                          'if [[ ${1:-} == -m && ${2:-} == pip ]]; then echo pip >> "$CALLS"; fi\n')
        python.chmod(0o755)
        git(self.repo, "config", "core.excludesFile", "/dev/null")
        (self.repo / ".git" / "info" / "exclude").write_text(".venv\n")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        systemctl = bin_dir / "systemctl"
        systemctl.write_text('#!/bin/bash\necho "$*" >> "$CALLS"\n')
        systemctl.chmod(0o755)
        self.calls = root / "calls"
        self.env = {**os.environ, "HQ_HOME": str(self.data), "CALLS": str(self.calls),
                    "PATH": f"{bin_dir}:{os.environ['PATH']}"}

    def commit(self, name, text="x"):
        (self.repo / name).write_text(text)
        git(self.repo, "add", name)
        git(self.repo, "commit", "-qm", name)

    def run_update(self, **extra):
        return subprocess.run(["bash", str(SCRIPT)], cwd=self.repo, env={**self.env, **extra},
                              text=True, capture_output=True, check=True)

    def restarts(self):
        return self.calls.read_text().count("try-restart hq.service") if self.calls.exists() else 0

    def test_restarts_for_unpushed_local_commit_once(self):
        head = git(self.repo, "rev-parse", "HEAD")
        (self.data / "running-commit").write_text(head)
        self.run_update()
        self.assertEqual(self.restarts(), 0)  # in sync: nothing to do
        self.commit("two")  # local ahead of origin, not pushed
        out = self.run_update().stdout
        self.assertEqual(self.restarts(), 1)
        self.assertIn("updated", out)
        self.assertNotIn("cannot fast-forward", out)
        (self.data / "running-commit").write_text(git(self.repo, "rev-parse", "HEAD"))
        self.run_update()
        self.assertEqual(self.restarts(), 1)

    def test_busy_defers_restart(self):
        (self.data / "running-commit").write_text("0" * 40)
        out = self.run_update(BUSY="1").stdout
        self.assertIn("Deferring", out)
        self.assertEqual(self.restarts(), 0)

    def test_fast_forwards_fetched_commit(self):
        (self.data / "running-commit").write_text(git(self.repo, "rev-parse", "HEAD"))
        other = self.repo.parent / "other"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(other)], check=True,
                       capture_output=True)
        git(other, "config", "user.email", "t@example.com")
        git(other, "config", "user.name", "t")
        (other / "f").write_text("y")
        git(other, "add", "f")
        git(other, "commit", "-qm", "remote")
        git(other, "push", "-q", "origin", "HEAD:main")
        self.run_update()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), git(other, "rev-parse", "HEAD"))
        self.assertEqual(self.restarts(), 1)

    def test_dirty_checkout_skips(self):
        (self.repo / "dirty").write_text("d")
        out = self.run_update().stdout
        self.assertIn("not clean main", out)
        self.assertEqual(self.restarts(), 0)

    def test_pip_install_when_pyproject_changed_since_running(self):
        self.commit("pyproject.toml", "a")
        (self.data / "running-commit").write_text(git(self.repo, "rev-parse", "HEAD"))
        self.commit("pyproject.toml", "b")
        self.run_update()
        self.assertEqual(self.calls.read_text().count("pip"), 1)
        self.assertEqual(self.restarts(), 1)


if __name__ == "__main__":
    unittest.main()
