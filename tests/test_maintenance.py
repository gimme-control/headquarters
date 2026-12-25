"""Cleanup, backups and versions, with disposable homes and fake system commands."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

Orc = str(Path(sys.argv.pop(1)).resolve())
ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT/"scripts/maintenance.py"


class CleanupPolicy(unittest.TestCase):
    def test_invalid_cache_marker_does_not_authorize_removal(self):
        import runpy

        maintenance = runpy.run_path(str(TOOL))
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            folder = tree/"results"
            folder.mkdir()
            (folder/"model.pt").write_bytes(b"important")
            tag = folder/"CACHEDIR.TAG"
            tag.write_text("not a cache")
            with self.assertRaises(maintenance["Keep"]):
                maintenance["check_status"]("!! results/\0", tree)
            tag.write_text("Signature: 8a477f597d28d172789f06886806bc55\n# cache")
            maintenance["check_status"]("!! results/\0", tree)

    def test_current_lost_attempt_is_not_finished(self):
        import runpy

        maintenance = runpy.run_path(str(TOOL))
        state = ("lost", {"status": "lost", "finished": "1"})
        for copy in (False, True):
            with self.assertRaises(maintenance["Keep"]):
                maintenance["check_final"](state, 1, copy)
        # After a retry, the original attempt can be archived.
        self.assertEqual(maintenance["check_final"](("completed", state[1]), 1), "completed")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="orc test ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.user, self.bin, self.repo = (self.root/n for n in ("user", "bin", "repo"))
        self.home = self.user/".local/state/orc"
        for path in (self.user, self.bin, self.repo):
            path.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("ORC_", "GIT_", "ORACLE_"))}
        self.env.update(HOME=str(self.user), PATH=f"{self.bin}:/usr/bin:/bin", ORC_HOME=str(self.home), ORC_BIN=Orc,
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        ORACLE_AGENT_HOME=str(self.root/"agent"))
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.repo/".gitignore").write_text("cache.d/\nnode_modules/\n__pycache__/\n*.pt\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")

    def run_cmd(self, *cmd, ok=True, cwd=None):
        p = subprocess.run([str(c) for c in cmd], cwd=cwd or self.repo, env=self.env, text=True,
                           capture_output=True, timeout=60)
        self.assertEqual(p.returncode == 0, ok, (cmd, p.stdout, p.stderr))
        return p.stdout if ok else p.stdout+p.stderr

    def git(self, *args, cwd=None, ok=True):
        return self.run_cmd("git", *args, cwd=cwd, ok=ok).strip()

    def orc(self, *args):
        return json.loads(self.run_cmd(Orc, "--json", *args))

    def fake(self, name, body):
        path = self.bin/name
        path.write_text("#!/bin/bash\n"+body)
        path.chmod(0o700)

    def clean(self, *args, ok=True):
        return self.run_cmd(sys.executable, TOOL, "clean", *args, ok=ok)

    def job(self, code="touch new", status=None):
        """Run one job, make it old, and return its checkout."""
        i = self.orc("assign", "job")[0]["id"]
        self.run_cmd(Orc, "worker", "--once", *self.worker, "--", "bash", "-c", code)
        with sqlite3.connect(self.db) as con:
            con.execute("UPDATE runs SET finished=1")
            if status:
                con.execute("UPDATE tasks SET status=? WHERE id=?", (status, i))
        return self.home/"runs"/self.orc("show", i)[0]["session"]/"work"

    def branches(self):
        return self.git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/orc").split()


class Laptop(Base):
    """The job list is on another machine. The local one has different jobs."""
    worker = ("--mailbox", "far", "--name", "laptop")

    def setUp(self):
        super().setUp()
        self.db = self.root/"far/orc.sqlite3"
        self.fake("ssh", f'echo x >> "{self.root}/calls"\n[[ ! -e "{self.root}/down" ]] || exit 255\n'
                         f'ORC_HOME="{self.root}/far" exec "{Orc}" serve\n')
        self.run_cmd(Orc, "init", "--project", "demo", "--local")
        for _ in range(3):
            self.run_cmd(Orc, "--local", "assign", "a different job with the same number")
        self.run_cmd(Orc, "init", "--project", "demo", "--connect", "far")

    def test_reviewed_merged_and_unmerged(self):
        merged, unmerged, waiting = (self.job(f"echo {n} > file{n}") for n in range(3))
        self.orc("resolve", 1, "merged")
        self.orc("resolve", 2, "not needed")
        self.git("merge", "-q", "--no-edit", "orc/"+merged.parent.name)
        cache = merged/"node_modules"
        cache.mkdir()
        (cache/"big").write_bytes(os.urandom(2**20))
        preview = self.clean()
        self.assertIn("Nothing was removed", preview)
        self.assertIn("merged into refs/heads/main", preview)
        self.assertIn("Would free 1.", preview)
        self.assertTrue(merged.exists() and unmerged.exists() and len(self.branches()) == 3)
        result = self.clean("--apply")
        self.assertIn("waiting for your review", result)
        self.assertFalse(merged.exists() or unmerged.exists())
        self.assertTrue(waiting.exists())
        # The only copy of unmerged commits is the branch, so it stays.
        self.assertEqual(self.branches(), ["orc/"+t.parent.name for t in (unmerged, waiting)])
        self.git("merge", "-q", "--no-edit", "orc/"+unmerged.parent.name)
        self.clean("--apply")
        self.assertEqual(self.branches(), ["orc/"+waiting.parent.name])

    def test_unsaved_work_stays(self):
        for state in ("completed", "failed", "stopped", "lost"):
            tree = self.job("true", state)
            (tree/"precious").write_text("x")
            self.assertIn("uncommitted work", self.clean("--apply"))
            self.assertTrue((tree/"precious").exists())
            (tree/"precious").rename(tree/"model.pt")
            self.assertIn("model.pt", self.clean("--apply"))
            (tree/"model.pt").unlink()
            (tree/".gitignore").write_text("changed")
            self.git("add", ".", cwd=tree)
            self.assertIn("uncommitted work", self.clean("--apply"))
            self.git("reset", "-q", "--hard", cwd=tree)
            self.git("checkout", "-q", "--detach", cwd=tree)
            self.git("commit", "-q", "--allow-empty", "-m", "loose "+state, cwd=tree)
            self.assertIn("on no branch", self.clean("--apply"))
            self.git("branch", "saved-"+state, cwd=tree)
            self.clean("--apply")
            self.assertFalse(tree.exists())

    def test_cache_markers(self):
        tree = self.job("true")
        (tree/"cache.d").mkdir()
        (tree/"cache.d/result").write_text("x")
        self.assertIn("ignored files that are not caches", self.clean("--apply"))
        (tree/"cache.d/CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55")
        self.clean("--apply")
        self.assertFalse(tree.exists())

    def test_attached_checkout_stays_until_the_session_closes(self):
        import fcntl

        tree = self.job("true")
        # Attach locks the run directory even when its child is between processes.
        fd = os.open(tree.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("open in orc attach", self.clean("--apply"))
            self.assertTrue(tree.exists())
            self.assertEqual(self.branches(), ["orc/"+tree.parent.name])
        finally:
            os.close(fd)
        self.clean("--apply")
        self.assertFalse(tree.exists())
        self.assertEqual(self.branches(), [])

    def test_active_and_recent_jobs_stay(self):
        tree = self.job("true")
        for state in ("running", "blocked", "stopping", "queued"):
            with sqlite3.connect(self.db) as con:
                con.execute("UPDATE tasks SET status=?", (state,))
            self.assertIn("job is "+state, self.clean("--apply"))
        with sqlite3.connect(self.db) as con:
            con.execute("UPDATE tasks SET status='completed'")
            con.execute("UPDATE runs SET finished=?", (int(time.time())-3*86400,))
        self.assertIn("finished 3 days ago", self.clean("--apply"))
        with subprocess.Popen(["sleep", "50"], cwd=tree) as p:
            self.assertIn(f"process {p.pid} is still using it", self.clean("--apply", "--days", "1"))
            p.kill()
        self.git("worktree", "lock", tree)
        self.assertIn("locked", self.clean("--apply", "--days", "1"))
        self.assertTrue(tree.exists())
        self.git("worktree", "unlock", tree)
        self.clean("--apply", "--days", "1")
        self.assertFalse(tree.exists())
        self.assertEqual(self.branches(), [])

    def test_coordinator_down_or_unaware(self):
        trees = [self.job("true") for _ in range(3)]
        calls = self.root/"calls"
        (self.root/"down").touch()
        calls.unlink()
        self.assertIn("Orc maintenance failed", self.clean("--apply", ok=False))
        self.assertEqual(calls.read_text(), "x\n")  # one attempt, not one per job
        (self.root/"down").unlink()
        with sqlite3.connect(self.db) as con:
            con.execute("UPDATE runs SET session='other'")
        # The local database has completed jobs with these numbers. They must not count.
        with sqlite3.connect(self.home/"orc.sqlite3") as con:
            con.execute("UPDATE tasks SET status='completed'")
        self.assertIn("not a job this coordinator knows", self.clean("--apply"))
        self.assertTrue(all(t.exists() for t in trees))

    def test_merge_on_github_is_noticed(self):
        remote, other = self.root/"remote", self.root/"other"
        self.git("clone", "-q", "--bare", self.repo, remote)
        self.git("remote", "add", "origin", remote)
        tree = self.job()
        self.orc("resolve", 1, "merged")
        branch = "orc/"+tree.parent.name
        self.git("push", "-q", "origin", branch)
        self.git("clone", "-q", remote, other)
        self.git("push", "-q", "origin", f"origin/{branch}:main", cwd=other)
        self.git("checkout", "-q", "--ignore-other-worktrees", branch)
        self.assertIn("checked out in", self.clean("--apply"))
        self.git("checkout", "-q", "main")
        self.assertIn("refs/remotes/origin/main", self.clean("--apply"))
        self.assertEqual(self.branches(), [])

    def test_redirected_paths_are_refused(self):
        tree = self.job("true")
        outside = self.root/"outside"
        tree.parent.rename(outside)
        tree.parent.symlink_to(outside)
        self.clean("--apply")
        self.assertTrue((outside/"work").exists())
        (self.home/"runs").rename(self.root/"runs")
        (self.home/"runs").symlink_to(self.root/"runs")
        self.assertIn("redirected", self.clean("--apply", ok=False))


class Coordinator(Base):
    worker = ()

    def setUp(self):
        super().setUp()
        self.db = self.home/"orc.sqlite3"
        self.run_cmd(Orc, "init", "--project", "demo")
        # Fakes run the real command as this user and record how they were called.
        self.fake("sudo", f'''echo "$*" >> "{self.root}/sudo"
[[ ! -e "{self.root}/no-sudo" ]] || {{ echo "sudo: a password is required" >&2; exit 1; }}
[[ $1 != -n ]] || shift
[[ $1 != -u ]] || shift 2
if [[ $1 == systemd-run ]]; then while [[ $1 != -- ]]; do shift; done; shift; fi
exec "$@"
''')

    def copy(self, tree):
        copy = self.root/"agent/jobs"/tree.parent.name
        copy.mkdir(parents=True)
        self.git("clone", "-q", self.repo, copy/"work")
        self.git("remote", "remove", "origin", cwd=copy/"work")
        return copy

    def test_stopped_oracle_copies(self):
        self.fake("systemctl", f'cat "{self.root}/units" 2>/dev/null || true\n')
        empty, dirty, commits, stash = (self.copy(self.job("true", "stopped")) for _ in range(4))
        stranger = self.root/"agent/jobs/orc-9-9-0123456789abcdef0123"
        stranger.mkdir()
        (dirty/"work/result").write_text("x")
        person = ("-c", "user.name=a", "-c", "user.email=a@b")
        self.git(*person, "commit", "-q", "--allow-empty", "-m", "only here", cwd=commits/"work")
        self.git("checkout", "-q", "--detach", "HEAD~", cwd=commits/"work")
        (stash/"work/.gitignore").write_text("x")
        self.git(*person, "stash", "-q", cwd=stash/"work")
        # A hostile checkout must not run code through Git's file monitor.
        self.git("config", "core.fsmonitor", f"touch '{self.root}/pwned'; false", cwd=empty/"work")
        (self.root/"units").write_text("orc-job-x-run.service loaded active\n")
        self.assertIn("still running", self.clean("--apply"))
        (self.root/"units").unlink()
        self.assertIn(str(empty), self.clean())
        self.assertTrue(empty.exists())
        self.clean("--apply")
        self.assertFalse(empty.exists())
        self.assertTrue(all(p.exists() for p in (dirty, commits, stash, stranger)))
        # The same files on another branch do not count, on the job's own branch they do.
        self.git("checkout", "-q", "-b", "elsewhere")
        (self.repo/"result").write_text("x")
        self.git("add", "result")
        self.git("commit", "-q", "-m", "same files")
        self.git("checkout", "-q", "main")
        self.assertIn("uncommitted work", self.clean("--copies", "0", "--apply"))
        self.assertTrue(dirty.exists())
        own = self.home/"runs"/dirty.name/"work"
        self.git("merge", "-q", "--ff-only", "elsewhere", cwd=own)
        self.clean("--copies", "0", "--apply")
        self.assertFalse(dirty.exists())
        self.assertTrue(own.exists())  # only copies were looked at
        self.assertTrue(all(p.exists() for p in (commits, stash, stranger)))
        self.assertFalse((self.root/"pwned").exists())
        calls = (self.root/"sudo").read_text()
        self.assertIn("PrivateNetwork=yes", calls)
        self.assertIn("--uid=orc-agent", calls)
        (self.root/"no-sudo").touch()
        self.assertIn("password is required", self.clean(ok=False))

    def test_resolved_logs_are_archived(self):
        self.job("echo noise; touch new")
        gc = (sys.executable, TOOL, "gc")
        self.assertIn("eligible log chunks 0", self.run_cmd(*gc))
        self.orc("resolve", 1, "merged")
        self.assertIn("eligible log chunks 1", self.run_cmd(*gc))

    def timers(self, script="backup-timer.sh", *args, ok=True):
        return self.run_cmd("bash", ROOT/"scripts"/script, *args, ok=ok)

    def fake_systemd(self):
        # Lingering needs root here, as on a stock server.
        self.fake("loginctl", f'''case $1 in
show-user) if [[ -e "{self.root}/linger" ]]; then echo yes; else echo no; fi ;;
enable-linger) [[ -n ${{AS_ROOT:-}} ]] || exit 1; touch "{self.root}/linger" ;; esac
''')
        self.fake("sudo", f'[[ ! -e "{self.root}/no-sudo" ]] || exit 1\n[[ $1 != -n ]] || shift\nAS_ROOT=1 exec "$@"\n')
        self.fake("systemctl", f'''echo "$*" >> "{self.root}/systemctl"
[[ $2 == start ]] || exit 0
line=$(sed -n 's/^ExecStart=//p' "$HOME/.config/systemd/user/$3")
eval "${{line//%h/\\"$HOME\\"}}"
''')

    def test_timers_survive_logout_or_fail(self):
        self.fake_systemd()
        (self.root/"no-sudo").touch()
        for args in ((), ("--archive",)):
            self.assertIn("sudo loginctl enable-linger", self.timers("backup-timer.sh", *args, ok=False))
        self.assertFalse((self.root/"systemctl").exists())
        (self.root/"no-sudo").unlink()
        self.assertIn("Last backup:", self.timers())
        self.assertTrue((self.root/"linger").exists())
        self.timers("backup-timer.sh", "--archive")
        self.timers()  # safe to repeat
        self.assertIn("enable --now orc-archive.timer", (self.root/"systemctl").read_text())
        unit = (self.user/".config/systemd/user/orc-archive.service").read_text()
        self.assertIn('gc --days 30 --worktrees --outputs --archive-dir', unit)
        self.assertIn("no database", self.timers("backup-timer.sh", "unknown", ok=False))
        self.assertIn("one project name", self.timers("backup-timer.sh", "../x", ok=False))

    def test_failed_backup_is_loud_and_not_recorded(self):
        self.fake_systemd()
        self.timers()
        stamp = self.home/"last-backup"
        self.assertLess(abs(time.time()-int(stamp.read_text())), 60)
        stamp.write_text("1\n")
        shutil.rmtree(self.home.parent/"orc-backups")
        for suffix in ("-wal", "-shm"):
            Path(str(self.db)+suffix).unlink(missing_ok=True)
        self.db.write_bytes(b"damaged"*1000)
        self.assertIn("first backup failed", self.timers(ok=False))
        self.assertEqual(stamp.read_text(), "1\n")

    def test_daily_backup_restores_to_a_working_queue(self):
        self.job("echo result")
        self.orc("assign", "still queued")
        with sqlite3.connect(self.db) as con:  # recent writes are still only in the WAL
            con.execute("INSERT INTO messages(task,sender,body) VALUES(1,'human','late')")
            self.assertTrue(con.execute("PRAGMA journal_mode").fetchone() == ("wal",))
            con.commit()
            self.run_cmd(sys.executable, TOOL, "daily")
        [saved] = (self.home.parent/"orc-backups").glob("daily-*.sqlite3")
        self.assertEqual(saved.stat().st_mode & 0o77, 0)
        shutil.rmtree(self.home)
        self.run_cmd(sys.executable, TOOL, "restore", saved)
        self.assertEqual(self.orc("doctor")[0]["integrity"], "ok")
        self.assertEqual(self.orc("thread", 1)[0]["body"], "late")
        self.assertEqual(self.run_cmd(Orc, "logs", "1"), "result\n")
        self.run_cmd(Orc, "worker", "--once", "--", "true")
        self.assertEqual(self.orc("show", 2)[0]["status"], "completed")
        self.assertIn("Orc maintenance failed", self.run_cmd(sys.executable, TOOL, "restore", saved, ok=False))

    def test_one_version(self):
        import zipfile
        for name in ("scripts/package-mcp.py", "mcp/server.py", "CMakeLists.txt"):
            (self.root/"src"/name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT/name, self.root/"src"/name)
        self.run_cmd(sys.executable, self.root/"src/scripts/package-mcp.py")
        version = json.loads(self.run_cmd(Orc, "--json", "version"))[0]["version"]
        for package in (self.root/"src/orc.zip",):
            with zipfile.ZipFile(package) as z:
                self.assertEqual(json.loads(z.read("plugin.json"))["version"], version)


if __name__ == "__main__":
    unittest.main()
