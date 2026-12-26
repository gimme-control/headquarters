"""One login per computer, one init per project: orc login, orc init, orc run.

Two homes in one folder stand in for the laptop and the server. orc, its scripts and
Git are real. Only ssh, sudo, systemd and the agents are fake.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

Orc = Path(sys.argv.pop(1)).resolve()
ROOT = Path(__file__).resolve().parents[1]
SERVER = "me@server.test"
BASICS = ("bash sh env cat cut grep sed awk mkdir ln touch date install chmod mv cp rm rmdir mktemp dirname basename "
          "realpath readlink nproc sleep id tr head tail tar python3 git tmux stat sort uname wc cmp test true "
          "gzip setsid ps timeout iconv find xargs tee git-receive-pack git-upload-pack").split()


class Login(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="orc-login-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.laptop, self.server, self.basics = (self.tmp/n for n in ("laptop", "server", "basics"))
        self.repo = self.laptop/"code/My App"
        for path in (self.laptop/".local/bin", self.server/".local/bin", self.basics, self.repo):
            path.mkdir(parents=True)
        for name in BASICS:  # no agent or orc of the real machine is visible
            if real := shutil.which(name):
                (self.basics/name).symlink_to(real)
        self.install(self.laptop)
        # Fakes, first on both machines' PATH.
        self.fake(self.laptop, "ssh", f'''
echo "$*" >> "{self.tmp}/ssh"
[[ ! -e "{self.tmp}/down" ]] || {{ echo "ssh: connect to host server.test port 22: No route to host" >&2; exit 255; }}
while [[ $1 == -* ]]; do [[ $1 != -[op] ]] || shift; shift; done
[[ $1 == {SERVER} ]] || {{ echo "ssh: Could not resolve hostname $1" >&2; exit 255; }}
shift
cd "{self.server}"
exec env -i HOME="{self.server}" USER=me LC_ALL=C PATH="{self.server}/fake:{self.basics}" bash -c "$*"
''')
        for name, code in (("sudo", 'while [[ $1 == -* ]]; do [[ $1 != -u ]] || shift; shift; done\n'
                                    'case $1 in useradd|chown|systemd-run|apt-get) echo "$*" >> ../calls 2>/dev/null ;;\n'
                                    '  tee) shift; f=$HOME/etc/$(basename "$1"); mkdir -p "$HOME/etc"; cat > "$f" ;;\n'
                                    '  install) ;; test) exit 0 ;; *) exec "$@" ;; esac'),
                           ("id", '[[ $1 != orc-agent ]] || exit 0; exec ' + shutil.which("id") + ' "$@"'),
                           ("loginctl", "echo yes")):
            self.fake(self.server, name, code)
        systemctl = f'''echo "$(basename "$HOME") $*" >> "{self.tmp}/systemctl"
[[ $* != *"start orc-backup"* ]] || python3 "$HOME/.local/share/orc/scripts/maintenance.py" \\
  --home "$HOME/.local/state/orc-projects/${{3#orc-backup-}}/state" daily'''.replace("${3#orc-backup-}", "$(u=${3#orc-backup-}; echo ${u%.service})")
        for home in (self.laptop, self.server):
            self.fake(home, "systemctl", systemctl)
        self.fake(self.server, "gh", "echo GitHub must not be needed >&2; exit 9")
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "T")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "alias.x", "status")
        (self.repo/"app").write_text("one\n")
        self.git("add", ".")
        self.git("commit", "-qm", "first")

    # Helpers

    def install(self, home):
        subprocess.run(["cmake", "--install", Orc.parent, "--prefix", home/".local"], check=True, capture_output=True)

    def fake(self, home, name, code):
        # laptop-service.sh sets its own PATH, which starts there.
        folder = home/(".local/bin" if home == self.laptop else "fake")
        folder.mkdir(exist_ok=True)
        (folder/name).write_text("#!/bin/bash\n"+code+"\n")
        (folder/name).chmod(0o700)

    def env(self, home=None, **extra):
        home = home or self.laptop
        return dict(HOME=str(home), USER="me", LC_ALL="C", GIT_CONFIG_NOSYSTEM="1",
                    PATH=f"{home}/fake:{home}/.local/bin:{self.basics}", **extra)

    def run_cmd(self, *cmd, ok=True, cwd=None, env=None):
        p = subprocess.run([str(c) for c in cmd], env=env or self.env(), cwd=cwd or self.repo, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(p.returncode == 0, ok, f"{cmd}\n{p.stdout}")
        return p.stdout

    def orc(self, *args, **options):
        return self.run_cmd("orc", *args, **options)

    def rows(self, *args):
        return json.loads(self.orc("--json", *args))

    def git(self, *args, cwd=None):
        return self.run_cmd("git", *args, cwd=cwd).strip()

    def project(self, name="My-App"):
        return self.server/".local/state/orc-projects"/name

    def ready(self, name=None):
        self.install(self.server)
        self.orc("login", SERVER)
        self.orc("init", *([name] if name else []))

    def server_worker(self, code, name="My-App"):
        """Run the worker unit that init wrote, as systemd would, with CODE as the job script."""
        unit = (self.server/f"etc/orc-worker-{name}@.service").read_text()
        line = next(l for l in unit.splitlines() if l.startswith("ExecStart=")).split("=", 1)[1].split(" -- ")[0]
        env = dict(HOME=str(self.server), USER="me", PATH=f"{self.server}/fake:{self.server}/.local/bin:{self.basics}")
        for l in unit.splitlines():
            if l.startswith("Environment=ORC_"):
                env.update(v.split("=", 1) for v in l.split("=", 1)[1].split() if not v.startswith("ORC_MIN"))
        cwd = next(l for l in unit.splitlines() if l.startswith("WorkingDirectory=")).split("=", 1)[1]
        return self.run_cmd(*line.split(), "--", "bash", "-c", code, cwd=cwd, env=env)

    # Login

    def test_login_once(self):
        self.install(self.server)
        self.assertIn("Not logged in", self.orc("login"))
        text = self.orc("login", SERVER)
        self.assertIn(f"Logged in to {SERVER}", text)
        self.assertIn("orc init", text)
        self.assertIn(SERVER, self.orc("login"))
        self.assertIn(f"Logged in to {SERVER}", self.orc("login", SERVER))  # safe to repeat

    def test_login_that_fails_changes_nothing(self):
        text = self.orc("login", "me@typo.test", ok=False)
        self.assertIn("Could not resolve hostname", text)
        self.assertIn("ssh me@typo.test", text)
        self.assertIn("Not logged in", self.orc("login"))
        self.install(self.server)
        self.orc("login", SERVER)
        self.orc("login", "me@typo.test", ok=False)
        self.assertIn(SERVER, self.orc("login"))
        self.assertIn("invalid", self.orc("login", "-oProxyCommand=touch x", ok=False).lower())

    def test_login_installs_and_updates_the_server(self):
        # The server builds the source it is sent. This compiler just hands over the finished program.
        self.fake(self.server, "g++", "exit 0")
        self.fake(self.server, "cmake", f'''
case $1 in
  -S) [[ -f $2/src/main.cpp ]] || exit 1; echo built >> "$HOME/builds"; mkdir -p "$4"; echo "$2" > "$4/source" ;;
  --install) mkdir -p "$4/bin" "$4/share/orc"; cp "{Orc}" "$4/bin/orc"; (cd "$(cat "$2/source")"; cp -r CMakeLists.txt src scripts mcp "$4/share/orc/") ;;
esac''')
        self.orc("login", SERVER)
        self.assertEqual((self.server/"builds").read_text(), "built\n")
        self.assertTrue((self.server/".local/share/orc/scripts/oracle-job.sh").is_file())
        self.orc("login", SERVER)  # same version, nothing to do
        self.assertEqual((self.server/"builds").read_text(), "built\n")
        old = self.server/".local/bin/orc"
        old.unlink()
        old.write_text("#!/bin/bash\necho '[{\"version\":\"0.0.1\",\"revision\":\"old\"}]'\n")
        old.chmod(0o700)
        self.orc("login", SERVER)
        self.assertEqual((self.server/"builds").read_text(), "built\nbuilt\n")
        self.orc("init")

    def test_login_says_which_agents_need_signing_in(self):
        self.install(self.server)
        self.fake(self.server, "claude", "exit 0")
        self.fake(self.server, "sudo", 'while [[ $1 == -* ]]; do [[ $1 != -u ]] || shift; shift; done\n'
                                       '[[ $1 != test ]] || exit 1\ncase $1 in useradd|install) ;; *) exec "$@" ;; esac')
        text = self.orc("login", SERVER)
        self.assertIn(f"ssh -t {SERVER} sudo -iu orc-agent claude auth login", text)
        self.assertNotIn("codex login", text)  # it is not installed there

    # Init

    def test_init_needs_nothing_but_the_folder(self):
        self.ready()
        self.assertEqual(self.git("config", "orc.project"), "My-App")
        info = self.rows("doctor")[0]
        self.assertEqual((info["project"], info["coordinator"], info["build_match"], info["backup"]),
                         ("My-App", SERVER, "yes", "ok"))
        enabled = (self.tmp/"systemctl").read_text()
        for unit in ("orc-worker-My-App.timer", "orc-backup-My-App.timer", "orc-archive-My-App.timer"):
            self.assertIn(f"enable --now {unit}", enabled)
        self.assertNotIn("laptop enable", enabled)
        # Nothing else on this computer: no keys, no SSH settings, no extra remote.
        self.assertFalse((self.laptop/".ssh").exists())
        self.assertEqual(self.git("remote"), "")

    def test_init_twice_is_safe(self):
        self.ready()
        self.orc("run", "keep me")
        self.orc("init")
        self.assertEqual([j["prompt"] for j in self.rows("log")], ["keep me"])

    def test_init_from_a_second_clone_joins_the_project(self):
        self.ready()
        self.orc("run", "keep me")
        clone = self.laptop/"other/My App"
        self.git("clone", "-q", self.repo, clone)
        self.orc("init", cwd=clone)
        self.assertIn("keep me", self.orc("log", cwd=clone))

    def test_another_repository_cannot_take_the_name(self):
        self.ready()
        other = self.laptop/"elsewhere/My App"
        other.mkdir(parents=True)
        self.git("init", "-qb", "main", cwd=other)
        self.git("-c", "user.name=T", "-c", "user.email=t@e", "commit", "--allow-empty", "-qm", "other", cwd=other)
        self.assertIn("orc init OTHER-NAME", self.orc("init", ok=False, cwd=other))
        shutil.rmtree(self.laptop/".local/state/orc/checkouts")  # as on another computer: the server knows too
        self.assertIn("orc init OTHER-NAME", self.orc("init", ok=False, cwd=other))
        self.orc("init", "other", cwd=other)
        self.assertEqual(self.rows("log"), [])
        self.assertIn("other", self.orc("context", cwd=other))

    def test_init_explains_what_is_missing(self):
        empty = self.laptop/"empty"
        empty.mkdir()
        self.assertIn("git init", self.orc("init", ok=False, cwd=empty))
        self.git("init", "-q", cwd=empty)
        self.assertIn("commit", self.orc("init", ok=False, cwd=empty))
        self.install(self.server)
        self.orc("login", SERVER)
        (self.tmp/"down").touch()
        text = self.orc("init", ok=False)
        self.assertIn("No route to host", text)
        self.assertNotIn("orc.project", self.git("config", "--local", "--list"))

    def test_without_a_login_it_runs_here(self):
        self.fake(self.laptop, "claude", "exit 0")
        self.assertIn("this computer", self.orc("init"))
        self.assertIn("laptop --user enable --now orc-My-App-laptop", (self.tmp/"systemctl").read_text())
        unit = (self.laptop/".config/systemd/user/orc-My-App-laptop.service").read_text()
        self.assertNotIn("--connect", unit)
        self.assertEqual(self.rows("context")[0]["coordinator"], "local")
        self.assertFalse((self.tmp/"ssh").exists())

    def test_without_a_login_or_agents_it_still_works(self):
        text = self.orc("init")
        if not any(shutil.which(a, path="/usr/local/bin:/usr/bin:/bin") for a in ("claude", "codex", "opencode")):
            self.assertIn("orc worker", text)
        self.orc("run", "x")
        self.orc("worker", "--once", "--", "bash", "-c", "echo hi")
        self.assertEqual(self.rows("log")[0]["status"], "completed")

    def test_local_and_server_can_be_swapped(self):
        self.ready()
        self.orc("init", "--local")
        self.assertEqual(self.rows("context")[0]["coordinator"], "local")
        self.orc("init")
        self.assertEqual(self.rows("context")[0]["coordinator"], SERVER)

    def test_init_takes_over_a_project_from_an_older_orc(self):
        """Older versions used GitHub and an SSH alias for each project."""
        github = self.tmp/"github.git"
        self.git("clone", "-q", "--bare", self.repo, github)
        clone = self.project()/"state/repos/My-App"
        self.git("clone", "-q", github, clone)
        self.git("config", "core.sshCommand", "ssh -i /nowhere", cwd=clone)
        self.git("branch", "orc/orc-1-1-old", cwd=clone)
        (self.laptop/".local/state/orc/routes").mkdir(parents=True)
        (self.laptop/".local/state/orc/routes/My-App").write_text("orc-old-alias\n")
        self.ready()
        self.assertEqual(self.rows("context")[0]["coordinator"], SERVER)
        self.assertIn("orc/orc-1-1-old", self.git("branch", "--list", cwd=self.project()/"repo.git"))
        self.orc("run", "x")
        self.server_worker("echo new > made")
        self.orc("merge", 1)
        self.assertNotIn("orc-1-", self.git("branch", "--list", cwd=github))

    def test_jobs_without_permission_cannot_change_the_login(self):
        for args in (("login", SERVER), ("init",)):
            self.assertIn("denied", self.orc(*args, ok=False, env=self.env(ORC_MAIL="m-1")))

    def test_laptop_also_works_for_a_server_project(self):
        self.fake(self.laptop, "claude", "exit 0")
        self.install(self.server)
        self.orc("login", SERVER)
        self.orc("init", "--laptop")
        unit = (self.laptop/".config/systemd/user/orc-My-App-laptop.service").read_text()
        self.assertIn(f"--connect {SERVER}", unit)
        # Its worker takes a job and the agent inside can report back.
        self.orc("worker", "--connect", SERVER, "--name", "laptop", "--agent", "claude", "--once", "--", "true")
        self.orc("run", "--machine", "laptop", "--agent", "claude", "x")
        self.orc("worker", "--connect", SERVER, "--name", "laptop", "--agent", "claude", "--once", "--",
                 "bash", "-c", '"$ORC_BIN" memo "from the laptop"; echo two > app')
        job = self.rows("show", 1)[0]
        self.assertEqual((job["memo"], job["status"], job["worker"]), ("from the laptop", "review", "laptop"))

    # The whole day

    def test_run_diff_merge_through_the_server(self):
        self.ready()
        (self.repo/"app").write_text("two\n")
        self.git("commit", "-qam", "never pushed anywhere")
        self.orc("run", "add a file")
        self.server_worker('cat app > copy; "$ORC_BIN" memo "copied it"')
        job = self.rows("show", 1)[0]
        self.assertEqual((job["status"], job["memo"]), ("review", "copied it"), job)
        self.assertIn("+two", self.orc("diff", 1))
        self.assertIn("Merged job 1", self.orc("merge", 1))
        self.assertEqual((self.repo/"copy").read_text(), "two\n")
        self.assertEqual(self.rows("show", 1)[0]["status"], "completed")

    def test_reply_goes_on_from_a_branch_only_the_server_has(self):
        self.ready()
        self.orc("run", "x")
        self.server_worker("echo one > made")
        made = self.orc("--json", "reply", 1, "--request-id", "again", "--", "more")
        self.assertEqual(self.orc("--json", "reply", 1, "--request-id", "again", "--", "more").count('"replayed":"1"'), 1)
        job, before = self.rows("show", 2)[0], self.rows("show", 1)[0]
        self.assertIn(f'"from":"{before["branch"]}"', made)
        self.assertEqual((job["base"], job["tags"]), (self.git("rev-parse", before["branch"]), "@oracle"))
        self.server_worker("cat made")
        self.assertEqual(self.rows("show", 2)[0]["status"], "completed")
        # That one changed nothing, so the server has no branch of it.
        self.orc("reply", 2, "and again")
        self.assertEqual(self.rows("show", 3)[0]["base"], self.git("rev-parse", "HEAD"))
        (self.tmp/"down").touch()
        self.assertIn("No route to host", self.orc("reply", 1, "x", ok=False))
        (self.tmp/"down").unlink()
        self.assertEqual(len(self.rows("log")), 3)

    def test_diff_and_merge_see_what_attach_saved_later(self):
        self.ready()
        self.orc("run", "x")
        self.server_worker("echo one > made")
        self.assertIn("+one", self.orc("diff", 1))
        branch = self.rows("show", 1)[0]["branch"]
        tree = self.project()/"state/runs"/branch.removeprefix("orc/")/"work"
        (tree/"made").write_text("one\nby hand\n")
        self.git("commit", "-qam", "from attach", cwd=tree)
        self.git("push", "-q", "origin", "HEAD:"+branch, cwd=tree)
        self.assertIn("+by hand", self.orc("diff", 1))
        # Your own commits on top of the job's branch stay.
        self.git("checkout", "-q", branch)
        self.git("commit", "-q", "--allow-empty", "-m", "mine")
        self.git("checkout", "-q", "main")
        self.orc("merge", 1)
        self.assertEqual((self.repo/"made").read_text(), "one\nby hand\n")
        self.assertIn("mine", self.git("log", "--format=%s"))

    def test_run_from_any_commit_and_says_what_is_left_out(self):
        self.ready()
        first = self.git("rev-parse", "HEAD")
        self.git("tag", "v1")
        self.git("commit", "-q", "--allow-empty", "-m", "second")
        self.orc("run", "--base", "v1", "x")
        self.assertEqual(self.rows("show", 1)[0]["base"], first)
        self.assertNotIn("not committed", self.orc("run", "y"))
        (self.repo/"app").write_text("changed\n")
        self.assertIn("not committed", self.orc("run", "z"))
        self.assertIn("nonsense", self.orc("run", "--base", "nonsense", "x", ok=False))
        self.assertEqual(len(self.rows("log")), 3)

    def test_no_job_is_queued_when_the_server_is_away(self):
        self.ready()
        (self.tmp/"down").touch()
        self.assertIn("No route to host", self.orc("run", "x", ok=False))
        (self.tmp/"down").unlink()
        self.assertEqual(self.rows("log"), [])

    def test_two_jobs_can_send_the_same_commit_at_once(self):
        self.ready()
        hook = self.project()/"repo.git/hooks/update"  # the other job's push gets there first
        hook.write_text('#!/bin/sh\ngit update-ref "$1" "$3"\n')
        hook.chmod(0o700)
        self.orc("run", "x")
        self.assertEqual(len(self.rows("log")), 1)

    def test_chat_uses_live_oracle_terminal(self):
        self.ready()
        self.assertIn("--chats", (self.server/"etc/orc-worker-My-App@.service").read_text())
        self.rows("chat", "--model", "opus")
        request = dict(v="1", op="claim", project="My-App", agent="claude", slots="2",
                       worker="oracle", tags="", interactive="0", chats="1")
        result = subprocess.run([self.server/".local/bin/orc", "serve", "--project", "My-App"],
                                env=self.env(self.server), input=json.dumps(request)+"\n",
                                text=True, capture_output=True, check=True)
        label = json.loads(result.stdout)[0]["session"]
        run = self.project()/"state/runs"/label
        run.mkdir(parents=True)
        (run/"ready").touch()
        self.fake(self.server, "tmux", 'echo "$*"')
        self.assertEqual(self.orc("watch", 1).strip(), f"-L {label} attach-session -t ={label} -r")
        self.assertEqual(self.orc("attach", 1).strip(), f"-L {label} attach-session -t ={label}")
        self.assertEqual(self.rows("show", 1)[0]["status"], "running")

    def test_attach_uses_the_login(self):
        self.ready()
        self.orc("run", "x")
        self.server_worker("echo done")
        (self.tmp/"ssh").write_text("")
        p = subprocess.run(["script", "-qec", "orc attach 1", "/dev/null"], env=self.env() | {
                           "PATH": self.env()["PATH"]+":/usr/bin"}, cwd=self.repo, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=30)
        last = (self.tmp/"ssh").read_text().splitlines()[-1]
        self.assertIn(f"{SERVER} .local/bin/orc _oracle open My-App 1 orc-1-1-", last, p.stdout)

    def test_a_new_server_address_moves_every_project(self):
        self.ready()
        ssh = self.laptop/".local/bin/ssh"
        ssh.write_text(ssh.read_text().replace(SERVER, "me@moved.test"))
        self.orc("login", "me@moved.test")
        self.assertEqual(self.rows("context")[0]["coordinator"], "me@moved.test")
        self.assertEqual(self.rows("log"), [])


if __name__ == "__main__":
    unittest.main()
