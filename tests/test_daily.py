"""Daily-use suite: does Orc survive an ordinary bad day? Numbers are the audit findings.

    python3 -B tests/test_daily.py /path/to/orc [-v] [-k NAME]

@unfixed marks a known bug. It must fail inside `with self.finding:`, so a broken test
cannot hide as a known bug. When a fix lands the test becomes an "unexpected success"
and the suite fails: delete the decorator. ORC_STRICT=1 shows why each one still fails.
ORC_SLOWER=5 widens the speed budgets for a sanitizer build.

What fixers must match. Anything not listed is free, including exact wording.

  Finding | Assumed name or behaviour
  --------|--------------------------------------------------------------------------------
  2       | show's detail or memo says the work was saved (see SAVED). Orc may commit
          | past a failing hook. The job's own branch holds everything, wherever HEAD went
  3       | the worker delivers a kept result by itself, also after being restarted
  4       | show names ignored files that were left behind
  5       | `upgrade` waits for running jobs, then uses `systemctl --user restart|stop|start`
          | laptop-service.sh, run again, restarts the units or prints that they still run
  6       | guidance goes into {prompt} and ORC_PROMPT on retry, after the original prompt
  7       | `assign --model NAME` becomes the agent's own --model, on every machine and on
          | retry. show --json has it as model
  9       | laptop prompts gain instructions naming the `memo` and `thread` commands
  10, 12  | assign prints machine, starting commit (7+ hex digits), and warnings
  11      | `git config orc.setup COMMAND` in the worker's checkout, run by sh in the new tree
  16      | errors in an unregistered folder mention orc init
  17      | `--project X` uses X's saved checkout. stop prints the project name
  18      | from Claude's hooks (PermissionRequest or Notification) passed with --settings
  20      | `wait ID` returns 0 for completed or review, not 0 for failed
  22      | `workers` or `show ID` names memory, disk or load
  25      | show or workers prints `claude auth login` or `claude /login`
  26      | when Oracle is down, list prints the last known jobs and stop acts locally
  27      | `diff ID`, `fetch ID` (creates the job's branch here), `merge ID`
  28      | resolve prints that the work is not merged, or refuses
  29      | `push ID`
  30      | `maintenance.py gc --worktrees [--archive FILE]` keeps its meaning, and on a
          | laptop asks the routed coordinator through ORC_BIN, or `orc` on PATH
  32      | doctor --json has a field with "backup" in its name. backup-timer.sh runs
          | `loginctl enable-linger`
  all     | tests move the clock through runs.expires, runs.finished and workers.seen in SQLite,
          | and lose results by the protocol's `finish` operation
"""

import concurrent.futures
import contextlib
import fcntl
import functools
import json
import os
import pty
import re
import select
import shlex
import signal
import sqlite3
import struct
import subprocess
import tempfile
import termios
import time
import unittest
from pathlib import Path

import test_orc
from test_orc import Orc, PY

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SAVED = r"(?i)\bsaved?\b|work in progress|\bwip\b|incomplete|unfinished|\bkept\b|retained"
MODEL, OTHER_MODEL = "claude-opus-5-6", "claude-sonnet-5-6"

# Only the helpers. Its tests run in their own suite.
Base = type("Base", (unittest.TestCase,), {
    k: v for k, v in vars(test_orc.OrcTest).items() if not k.startswith(("__", "test_"))})

PRELUDE = """import json, os, subprocess, sys, threading, time
from pathlib import Path
d = Path({tmp!r})
def log(name, value):
    with open(d/name, 'a') as f: f.write(json.dumps(value) + '\\n')
def hold():
    while not (d/'go').exists(): time.sleep(.03)
def git(*a, ok=True): return subprocess.run(['git', *a], check=ok, capture_output=True)
"""
# An agent that saved a file and is still busy.
BUSY = "log('starts', os.getpid()); open('result', 'w').write('work'); print('ready', flush=True); hold()\n"

# `down` cuts every connection like a dead network, `down-ROLE` just one key's.
SSH = """
role = sys.argv[sys.argv.index('.local/bin/orc') - 1].rsplit('-', 1)[1]
def down(): return (d/'down').exists() or (d/('down-' + role)).exists()
if down():
    log('refused', role)
    print('ssh: connect to host oracle port 22: Network is unreachable', file=sys.stderr)
    sys.exit(255)
args = {'human': [], 'mail': ['--mailbox']}.get(role, ['--worker', role if role == 'laptop' else 'laptop-' + role])
env = {k: v for k, v in os.environ.items() if not k.startswith('ORC_')}
child = subprocess.Popen([Orc, 'serve', '--project', 'demo', *args], env=dict(env, ORC_HOME=HOME),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)
def cut():
    while not down(): time.sleep(.02)
    child.kill()
    os._exit(255)
threading.Thread(target=cut, daemon=True).start()
log('connections', role)
for line in sys.stdin.buffer:
    lose = json.loads(line)['op'] == 'finish' and (d/'lose-finish')
    if lose and lose.exists():
        when = lose.read_text()
        lose.unlink()
        if when == 'request':
            (d/'down').touch()
            time.sleep(60)
        child.stdin.write(line); child.stdin.flush(); child.stdout.readline()
        os._exit(255)
    child.stdin.write(line); child.stdin.flush()
    if json.loads(line).get('chunk') and (d/'lose-chunk').exists():
        child.stdout.readline()
        (d/'lose-chunk').unlink()
        os._exit(255)
    sys.stdout.buffer.write(child.stdout.readline()); sys.stdout.buffer.flush()
child.stdin.close()
child.wait()
"""

# Real Claude Code's outside: flags, text/json/stream-json output, permission_denials,
# hooks from --settings. An interactive session stays open after its turn if Orc hooked Stop.
# `act` is the test's script. Also stands in for codex exec, which has none of that.
CLAUDE = """
import shlex, uuid
argv = sys.argv[1:]
def value(flag, default=None):
    for i, a in enumerate(argv):
        if a == flag: return argv[i+1]
        if a.startswith(flag + '='): return a.split('=', 1)[1]
    return default
if '--version' in argv: print('2.1.354 (Claude Code)'); sys.exit()
headless = '-p' in argv or '--print' in argv or argv[:1] == ['exec']
prompt = argv[argv.index('--')+1] if '--' in argv else sys.stdin.read() if headless else argv[-1]
mode = value('--output-format', 'text') if headless else 'terminal'
model = value('--model', 'default-model')
session = value('--session-id', str(uuid.uuid4()))
transcript = d/(session + '.jsonl')
log('calls', dict(argv=argv, prompt=prompt, env=dict(os.environ)))
def event(**v):
    if mode == 'stream-json': print(json.dumps(dict(v, session_id=session)), flush=True)
def say(text):
    message = dict(role='assistant', model=model, content=[dict(type='text', text=text)])
    with open(transcript, 'a') as f: f.write(json.dumps(dict(type='assistant', message=message)) + '\\n')
    event(type='assistant', message=message)
    if mode == 'terminal': print(text, flush=True)
def hook(name, **v):
    text = value('--settings', '{}')
    config = json.loads(text if text.lstrip().startswith('{') else Path(text).read_text())
    found = [h for g in config.get('hooks', {}).get(name, []) for h in g['hooks']]
    for h in found:
        command = [h['command'], *h['args']] if 'args' in h else ['sh', '-c', h['command']]
        subprocess.run(command, text=True, stdout=subprocess.DEVNULL, input=json.dumps(dict(v,
            hook_event_name=name, session_id=session, cwd=os.getcwd(), transcript_path=str(transcript),
            permission_mode='default')))
    return bool(found)
final, denied, code = 'All done.', [], 0
event(type='system', subtype='init', model=model, cwd=os.getcwd())
exec((d/'act').read_text())
say(final)
result = dict(type='result', subtype='success', is_error=bool(code), result=final, num_turns=1,
              session_id=session, permission_denials=denied, modelUsage={model: dict(outputTokens=1)})
if mode in ('json', 'stream-json'): print(json.dumps(result), flush=True)
elif headless: print(final, flush=True)
elif hook('Stop', stop_hook_active=False, last_assistant_message=final, background_tasks=[],
          session_crons=[]): time.sleep(30)
sys.exit(code)
"""

# The parts of sudo and systemd-run that oracle-job.sh relies on.
SUDO = """
a = sys.argv[1:]
log('sudo', a)
while a[0].startswith('-'): a = a[2:] if a[0] == '-u' else a[1:]
if a[0] in ('systemctl', 'loginctl'): sys.exit()
env = {k: v for k, v in os.environ.items() if not k.startswith('ORC_')}
if a[0] == 'systemd-run':
    i = a.index('--')
    for o in a[:i]:
        if o.startswith('--working-directory='): os.chdir(o.split('=', 1)[1])
        if o.startswith('--setenv='): env.update([o.split('=', 1)[1].split('=', 1)])
    a = a[i+1:]
os.execvpe(a[0], a, env)
"""

SYSTEMCTL = """
log('systemctl', sys.argv[1:])
if 'is-active' in sys.argv or 'is-enabled' in sys.argv: sys.exit(not (d/'active').exists())
if 'list-units' in sys.argv: print('orc-demo-laptop.service loaded active running Orc')
"""

# backup-timer.sh checks that lingering really came on.
LOGINCTL = """
if 'enable-linger' in sys.argv: log('sudo', sys.argv)
if 'show-user' in sys.argv: print('yes' if (d/'sudo').exists() else 'no')
"""


def unfixed(test):
    if os.getenv("ORC_STRICT"):
        return test

    @functools.wraps(test)
    def run(self):
        try:
            test(self)
        except BaseException as e:
            if not (self.judging and isinstance(e, AssertionError)):
                self._outcome.expecting_failure = False  # the test broke, not Orc
            raise
    return unittest.expectedFailure(run)


class Daily(Base):
    maxDiff = 2000
    judging = False

    def setUp(self):
        super().setUp()
        self.tmp = self.home.parent
        self.laptop = self.tmp / "laptop"
        self.homes = [self.home, self.laptop]
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.env.pop("TMUX", None)
        self.env.update(PATH=f"{self.bin}:{self.env['PATH']}", TERM="xterm-256color",
                        PAGER="cat", HOME=str(self.tmp))
        self.prelude = PRELUDE.format(tmp=str(self.tmp))
        self.addCleanup(self.sweep)

    def sweep(self):
        """Nothing outlives a test. Only touches processes and tmux servers of this test."""
        for home in self.homes:
            for run in (home / "runs").glob("orc-*"):
                subprocess.run(["tmux", "-L", run.name, "kill-server"], capture_output=True, check=False)
                Path(f"/tmp/tmux-{os.getuid()}", run.name).unlink(missing_ok=True)
        roots = {str(h.parent).encode() for h in self.homes} | {str(self.tmp).encode()}
        for proc in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(OSError):
                if int(proc.name) != os.getpid() and any(
                        r in (proc / f).read_bytes() for r in roots for f in ("environ", "cmdline")):
                    os.kill(int(proc.name), signal.SIGKILL)

    @property
    @contextlib.contextmanager
    def finding(self):
        """Only assertions in here say something about Orc."""
        self.judging = True
        yield
        self.judging = False

    # Waiting

    def wait(self, what, ready, seconds=15):
        end = time.monotonic() + seconds
        while not (value := ready()):
            self.assertLess(time.monotonic(), end, f"still waiting for {what}")
            time.sleep(0.03)
        return value

    def stays(self, what, holds, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.assertTrue(holds(), f"did not stay: {what}")
            time.sleep(0.05)

    def ended(self, n=1, seconds=15):
        self.wait(f"job {n} to end", lambda: self.show(n)["status"] not in
                  ("queued", "running", "stopping", "blocked"), seconds)
        return self.show(n)

    def flag(self, name, text=""):
        (self.tmp / name).write_text(text)

    def logged(self, name):
        file = self.tmp / name
        return [json.loads(x) for x in file.read_text().splitlines()] if file.exists() else []

    def alive(self, pid):
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    def busy(self):
        """Wait for one BUSY agent and return its pid."""
        return self.wait("the agent", lambda: self.logged("starts"))[-1]

    # Running things

    def say(self, *args, env=None, cwd=None):
        """What a person reads: exit code, then stdout and stderr together."""
        try:
            r = subprocess.run([Orc, *map(str, args)], cwd=cwd or self.repo, env=env or self.env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=40)
        except subprocess.TimeoutExpired:
            self.fail(f"{args} hung")
        return r.returncode, r.stdout.decode(errors="replace")

    def start(self, *cmd, env=None, cwd=None):
        with open(self.tmp / "processes", "ab") as out:
            p = subprocess.Popen(list(map(str, cmd)), cwd=cwd or self.repo, env=env or self.env,
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        self.addCleanup(self.finish, p)
        return p

    def finish(self, p):
        p.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(10)
        p.kill()
        p.wait()

    def local(self, code, *opts, **where):
        return self.start(Orc, "worker", *opts, "--", PY, "-uc", self.prelude + code, "{prompt}", **where)

    def remote(self, code, role="claude"):
        """A laptop worker whose coordinator is across a network."""
        self.tool("ssh", f"Orc, HOME = {Orc!r}, {str(self.home)!r}\n" + SSH)
        return self.local(code, "--connect", "orc-demo-" + role, "--mailbox", "orc-demo-mail", "--project",
                          "demo", "--name", "laptop-" + role, "--agent", role, env=self.person(ORC_CONNECT=""))

    def person(self, **env):
        """The user's own shell on the laptop."""
        return dict(self.env, ORC_HOME=str(self.laptop), ORC_CONNECT="orc-demo-human") | env

    def tool(self, name, code, folder=None):
        file = (folder or self.bin) / name
        file.write_text(f"#!{PY}\n" + self.prelude + code)
        file.chmod(0o700)

    def oracle_job(self, act="", job=True):
        """Oracle with fake sudo, systemd and agents. Returns a function that runs the queue."""
        self.oracle("")
        self.git("fetch", "-q", "origin")
        self.git("branch", "-q", "--set-upstream-to=origin/main")
        (self.home / "launch/demo").write_text("#!/bin/sh\n")
        agents = self.tmp / "agents"
        (agents / "jobs").mkdir(parents=True)
        self.env.update(ORACLE_AGENT_HOME=str(agents), ORACLE_UNIT="test.service")
        self.flag("act", act)
        for name, code in (("claude", CLAUDE), ("codex", CLAUDE), ("sudo", SUDO)):
            self.tool(name, code)
        if job:
            self.orc("assign", "do it")
        cmd = [*self.oracle_worker[:-3], "bash", str(SCRIPTS / "oracle-job.sh")]
        return lambda wait=True: self.run_cmd(*cmd) if wait else self.start(*cmd)

    def install_laptop(self, act="", agents=("claude", "codex", "opencode")):
        """Install the systemd units as a user would, in a home of their own without spaces."""
        user = tempfile.TemporaryDirectory(prefix="orc-daily-")
        self.addCleanup(user.cleanup)
        self.addCleanup(self.sweep)
        self.user = Path(user.name)
        self.homes.append(self.user / ".local/state/orc")
        self.git("clone", "-q", self.repo, self.user / "repo")
        self.repo = self.user / "repo"
        for key, value in (("orc.project", "demo"), ("user.name", "T"), ("user.email", "t@example.invalid")):
            self.git("config", key, value)
        tools = self.user / ".local/bin"
        tools.mkdir(parents=True)
        (tools / "orc").symlink_to(Orc)
        self.flag("act", act)
        for name in agents:
            self.tool(name, CLAUDE, tools)
        for name, code in (("systemctl", SYSTEMCTL), ("loginctl", ""), ("nvidia-smi", "sys.exit(9)"),
                           ("ssh", f"Orc, HOME = {Orc!r}, {str(self.home)!r}\n" + SSH)):
            self.tool(name, code, tools)
        return self.laptop_service()

    def laptop_service(self):
        env = dict(self.env, HOME=str(self.user), PATH=f"{self.user}/.local/bin:/usr/bin:/bin")
        r = subprocess.run(["bash", SCRIPTS / "laptop-service.sh", self.repo, "demo", "orc-demo-laptop"], env=env,
                           text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        self.units = self.user / ".config/systemd/user"
        return r.returncode, r.stdout

    def start_laptop(self):
        """Run the installed Claude unit exactly as systemd would, minus the resource floors."""
        unit = (self.units / "orc-demo-laptop.service").read_text()
        env = {k: v for k, v in self.env.items() if k != "ORC_HOME"} | {"HOME": str(self.user)}
        for line in re.findall("^Environment=(.*)$", unit, re.M):
            env.update(v.split("=", 1) for v in shlex.split(line) if not v.startswith(("ORC_MIN", "ORC_MAX")))
        return self.start(*shlex.split(re.search("^ExecStart=(.*)$", unit, re.M)[1]), env=env)

    # Looking at results

    def outcome(self, n=1):
        """Everything show says about how a job went, except what the user typed."""
        return "\n".join(f"{k}: {v}" for k, v in self.show(n).items()
                         if v and k not in ("prompt", "base", "submitted", "status", "run_status"))

    def sql(self, text, *args):
        with contextlib.closing(sqlite3.connect(self.home / "orc.sqlite3", timeout=10)) as db, db:
            return db.execute(text, args).fetchall()

    def assert_saved(self, n=1, **files):
        """The job's own branch holds the work."""
        branch = self.show(n)["branch"]
        for name, text in (files or {"result": "work"}).items():
            r = subprocess.run(["git", "show", f"{branch}:{name}"], cwd=self.repo, env=self.env,
                               capture_output=True, text=True, check=False)
            self.assertEqual(r.stdout, text, f"{name} is not on the job's branch\n{self.outcome(n)}")

    def assert_delivered_once(self, n=1, agents=1):
        self.wait("the result", lambda: self.show(n)["status"] == "review", 40)
        self.assertEqual(len(self.orc("runs", n)), 1)
        self.assertEqual(len(self.logged("starts")), agents, "an agent ran twice")
        self.assert_saved(n)
        job = self.show(n)
        self.assertEqual(self.git("rev-list", "--count", f"{job['base']}..{job['branch']}"), "1")

    # 1 and 3: the network

    def test_oracle_chat_runs_inside_agent_copy(self):
        self.oracle_job(job=False)
        self.tool("codex", """assert sys.argv[1:] == ['--model', 'example']
assert os.isatty(0) and 'ORC_MAIL' not in os.environ
assert Path.cwd().parent.parent == d/'agents/jobs'
Path('answer').write_text('saved')
""")
        self.orc("chat", "--agent", "codex", "--model", "example")
        self.run_cmd(*self.oracle_worker[:-4], "--chats", "--", "bash", SCRIPTS / "oracle-job.sh")
        task = self.show()
        self.assertEqual(task["interactive"], "1")
        self.assertEqual(task["status"], "review", task)
        self.assertEqual(self.git("show", task["branch"] + ":answer"), "saved")

    def test_01_network_drop_keeps_job(self):
        self.orc("assign", "x", "--agent", "claude")
        self.remote(BUSY)
        pid = self.busy()
        self.flag("down")
        time.sleep(1)
        before = len(self.logged("connections"))
        (self.tmp / "down").unlink()
        self.wait("a reaction", lambda: len(self.logged("connections")) > before)
        with self.finding:
            self.assertTrue(self.alive(pid), "the agent was killed")
            self.flag("go")
            self.assert_delivered_once()

    def test_01_minute_long_outage_and_sleep(self):
        # One job loses its network, the other's PC sleeps. Longer than the 60 second lease.
        workers = {}
        for role in ("claude", "codex"):
            self.orc("assign", "x", "--agent", role)
            workers[role] = self.remote(BUSY, role)
        pids = self.wait("both agents", lambda: len(p := self.logged("starts")) == 2 and p)
        frozen = [workers["codex"].pid, next(p for p in pids if str(workers["codex"].pid)
                                             in Path(f"/proc/{p}/stat").read_text().split())]
        self.flag("down-claude")
        for pid in frozen:
            os.kill(pid, signal.SIGSTOP)
        time.sleep(63)
        self.orc("list")  # the user looks, so Orc notices the expired leases
        (self.tmp / "down-claude").unlink()
        for pid in frozen:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGCONT)
        with self.finding:
            self.stays("both agents alive", lambda: all(map(self.alive, pids)), 6)
            self.flag("go")
            for n in (1, 2):
                self.assert_delivered_once(n, agents=2)

    def outage(self, expire=True):
        """Cut the network. By default for so long that Orc gives up on the job."""
        self.flag("down")
        self.wait("the failure", lambda: self.logged("refused"))
        if expire:
            self.sql("UPDATE runs SET expires=0 WHERE status='running'")
            self.assertEqual(self.show()["status"], "lost")

    def test_01_finished_during_outage(self):
        self.orc("assign", "x", "--agent", "claude")
        self.remote("print('early', flush=True)\n" + BUSY + "print('late', flush=True)")
        pid = self.busy()
        self.outage()
        self.flag("go")
        self.wait("the agent to end", lambda: not self.alive(pid))
        self.wait("the kept result", lambda: list(self.laptop.glob("runs/*/result")))
        self.assertIn("result", self.git("ls-tree", "--name-only", next(
            b for b in self.git("branch", "--format=%(refname:short)").split() if b.startswith("orc/"))))
        (self.tmp / "down").unlink()
        self.assert_delivered_once()
        self.assertEqual(self.run_cmd(Orc, "logs", "1"), "early\nready\nlate\n")
        self.wait("the cleanup", lambda: not list(self.laptop.glob("runs/*/result")))

    def test_01_log_chunk_without_reply(self):
        # The chunk was saved but its reply was lost, and the log grew meanwhile.
        self.orc("assign", "x", "--agent", "claude")
        self.flag("lose-chunk")
        self.remote("""import itertools
for i in itertools.count():
    print(i, flush=True)
    if (d/'go').exists() and i > 50: break
    time.sleep(.02)
open('result', 'w').write('work'); log('starts', 0)
""")
        self.wait("the lost reply", lambda: not (self.tmp / "lose-chunk").exists())
        time.sleep(1)
        self.flag("go")
        self.assert_delivered_once()
        lines = self.run_cmd(Orc, "logs", "1").split()
        self.assertEqual(lines, [str(i) for i in range(len(lines))])

    def test_01_stop_during_outage(self):
        # Asked before Orc gave up on the job, and after.
        for n, given_up in enumerate((False, True), 1):
            self.orc("assign", "x", "--agent", "claude")
            if n == 1:
                self.remote(BUSY)
            pid = self.wait("the agent", lambda n=n: len(p := self.logged("starts")) == n and p[-1])
            self.flag("refused")
            self.flag("down")
            self.wait("the failure", lambda: self.logged("refused"))
            if not given_up:
                self.orc("stop", n)
            self.sql("UPDATE runs SET expires=0 WHERE status='running'")
            self.assertEqual(self.show(n)["status"], "lost")
            if given_up:
                self.orc("stop", n)
            self.assertTrue(self.alive(pid))
            (self.tmp / "down").unlink()
            self.wait("the stop", lambda pid=pid: not self.alive(pid))
            self.wait("the result", lambda n=n: self.show(n)["run_status"] == "stopped")
            self.assertEqual(self.show(n)["status"], "stopped")
            self.assert_saved(n)

    def test_01_retry_replaces_a_lost_job(self):
        self.orc("assign", "x", "--agent", "claude")
        self.remote(BUSY)
        old = self.busy()
        branch = self.show()["branch"]
        self.outage()
        self.orc("retry", 1)
        (self.tmp / "down").unlink()
        self.wait("the old agent to stop", lambda: not self.alive(old))
        self.wait("the new agent", lambda: len(self.logged("starts")) == 2)
        self.wait("the old work", lambda: "work" == subprocess.run(
            ["git", "show", f"{branch}:result"], cwd=self.repo, capture_output=True, text=True,
            check=False).stdout)
        self.flag("go")
        self.assertEqual(self.ended()["status"], "review")
        self.assertNotEqual(self.show()["branch"], branch)
        self.assert_saved()

    def test_01_question_survives_outage(self):
        self.orc("assign", "x", "--agent", "claude")
        self.remote("subprocess.run([os.environ['ORC_BIN'], 'block', 'May I?'], check=True)\n" + BUSY)
        self.flag("go")
        self.wait("the question", lambda: self.show()["status"] == "blocked")
        self.outage()
        (self.tmp / "down").unlink()
        self.wait("the question again", lambda: self.show()["status"] == "blocked")
        self.assertEqual(self.show()["memo"], "May I?")
        self.orc("resume", 1, "yes")
        self.assert_delivered_once()

    def lose_finish(self):
        """Oracle becomes unreachable just as the result is sent, and gives up on the job."""
        self.orc("assign", "x", "--agent", "claude")
        self.flag("lose-finish", "request")
        self.flag("go")
        worker = self.remote(BUSY)
        self.wait("the failed delivery", lambda: self.logged("refused"))
        self.sql("UPDATE runs SET expires=0 WHERE status='running'")
        self.assertEqual(self.show()["status"], "lost")
        return worker

    def test_03_unreachable_at_finish_delivers_later(self):
        self.lose_finish()
        (self.tmp / "down").unlink()
        with self.finding:
            self.assert_delivered_once()

    def test_03_kept_result_survives_worker_restart(self):
        worker = self.lose_finish()
        worker.kill()
        worker.wait()
        (self.tmp / "down").unlink()
        self.remote(BUSY)
        with self.finding:
            self.assert_delivered_once()

    def test_03_lost_acknowledgment_does_not_repeat(self):
        self.orc("assign", "x", "--agent", "claude")
        self.flag("lose-finish", "reply")
        self.flag("go")
        self.remote(BUSY)
        self.assert_delivered_once()
        self.orc("assign", "next", "--agent", "claude")
        self.assertEqual(self.ended(2)["status"], "review")  # the worker moved on
        self.assertEqual([e["kind"] for e in self.orc("events", 1)], ["queued", "running", "review"])

    # 2 and 5: every ending. The table of endings is below the class.

    def check_ending(self, code, opts=(), hook=None, **files):
        if hook:
            file = self.repo / ".git/hooks/pre-commit"
            file.write_text(hook)
            file.chmod(0o700)
        self.orc("assign", "x")
        self.local("open('result', 'w').write('work')\n" + code, "--once", *opts)
        job = self.ended()
        with self.finding:
            self.assertNotEqual(job["status"], "completed")
            self.assert_saved(result="work", **files)
            self.assertRegex(self.outcome(), SAVED)

    def test_02_stop_saves_work(self):
        self.orc("assign", "x")
        self.local(BUSY, "--once")
        self.busy()
        self.orc("stop", 1)
        self.assertEqual(self.ended()["status"], "stopped")
        with self.finding:
            self.assert_saved()
            self.assertRegex(self.outcome(), SAVED)

    def test_02_worker_sigterm_saves_work(self):
        self.orc("assign", "x")
        worker = self.local(BUSY)
        self.busy()
        worker.terminate()
        worker.wait(20)
        with self.finding:
            self.assertNotIn(self.show()["status"], ("running", "completed"))
            self.assert_saved()

    @unfixed
    def test_02_pc_crash_saves_work(self):
        self.orc("assign", "x")
        worker = self.local(BUSY)
        for pid in (worker.pid, self.busy()):
            os.kill(pid, signal.SIGKILL)
        worker.wait()
        self.sql("UPDATE runs SET expires=0")
        self.local("raise SystemExit('ran again')")
        self.wait("the new worker", lambda: self.orc("workers"))
        with self.finding:
            self.wait("the rescued work", lambda: self.git("diff", "main", self.show()["branch"]))
            self.assert_saved()

    @unfixed
    def test_04_ignored_files_are_named(self):
        (self.repo / ".gitignore").write_text("ignored/\n")
        self.git("add", ".")
        self.git("commit", "-qm", "ignore")
        act = "os.makedirs('ignored'); open('ignored/model.pt', 'w').write('weights')\n"
        self.orc("assign", "x")
        self.worker(self.prelude + act)
        run = self.oracle_job(act)
        run()
        self.assertEqual(self.show(2)["worker"], "oracle")
        with self.finding:
            for n in (1, 2):
                self.assertRegex(self.outcome(n), r"ignored/|model\.pt")

    @unfixed
    def test_05_upgrade_waits_for_running_jobs(self):
        self.assertEqual(self.install_laptop(BUSY)[0], 0)
        self.flag("active")
        self.orc("assign", "x", "--agent", "claude")
        self.start_laptop()
        self.busy()
        (self.tmp / "systemctl").unlink()
        env = {k: v for k, v in self.env.items() if k != "ORC_HOME"}
        env.update(HOME=str(self.user), PATH=f"{self.user}/.local/bin:/usr/bin:/bin", ORC_CONNECT="orc-demo-human")
        upgrade = self.start(Orc, "upgrade", env=env)

        def restarts():
            return [c for c in self.logged("systemctl") if {"restart", "try-restart", "stop"} & set(c)]
        with self.finding:
            self.stays("upgrade waiting", lambda: upgrade.poll() is None and not restarts(), 2)
            self.flag("go")
            self.assertEqual(self.wait("the upgrade", lambda: upgrade.poll() is not None and [upgrade.returncode],
                                       40), [0])
            self.assertTrue(restarts())
            self.assertEqual(self.show()["status"], "review")

    @unfixed
    def test_05_reinstall_does_not_leave_old_version_silently(self):
        self.assertEqual(self.install_laptop()[0], 0)
        self.flag("active")
        (self.tmp / "systemctl").unlink()
        code, text = self.laptop_service()
        self.assertEqual(code, 0, text)
        with self.finding:
            self.assertTrue(any("restart" in c for c in self.logged("systemctl")) or
                            re.search("(?i)restart|still running|old version", text), text)

    # 6 to 11: what the agent gets

    @unfixed
    def test_06_retry_has_guidance_and_earlier_work(self):
        guidance = "--use the 'new' API; $(touch pwned)\nplease"
        code = ("log('got', [sys.argv[1], os.environ['ORC_PROMPT']])\n"
                "if os.path.exists('result'): open('second', 'w').write('more'); sys.exit()\n"
                "open('result', 'w').write('work'); sys.exit(len((d/'got').read_text().splitlines()) == 1)\n")
        self.orc("assign", "original words")
        self.worker(self.prelude + code)
        self.assertEqual(self.show()["status"], "failed")
        self.orc("send", 1, "--", guidance)
        self.orc("retry", 1)
        self.worker(self.prelude + code)
        with self.finding:
            for text in self.logged("got")[1]:
                self.assertIn("original words", text)
                self.assertIn(guidance, text)
            self.assert_saved(result="work", second="more")

    def model_flags(self):
        argv = self.logged("calls")[-1]["argv"]
        return " ".join(argv[:argv.index("--")] if "--" in argv else argv).replace("=", " ")

    def test_07_model(self):
        run = self.oracle_job(job=False)
        for bad in ("--dangerously-skip-permissions", "x;id", "$(id)", "a b", "x" * 200):
            code, text = self.say("assign", "x", "--model", bad)
            self.assertNotEqual(code, 0)
            self.assertIn("nvalid model", text)
        self.assertEqual(self.orc("list"), [])
        self.orc("assign", "x", "--model", MODEL)
        run()
        self.assertIn(f"--model {MODEL}", self.model_flags())
        self.assertEqual(self.show(1)["model"], MODEL)
        self.assertRegex(self.say("show", 1)[1], rf"Model +{MODEL}")
        self.orc("retry", 1)
        run()
        self.assertEqual(len(self.logged("calls")), 2)
        self.assertIn(f"--model {MODEL}", self.model_flags())
        self.orc("assign", "x", "--agent", "codex", "--model", "gpt-x")
        run()
        self.assertEqual(self.logged("calls")[-1]["argv"][-3:], ["--model", "gpt-x", "-"])
        # Without the option the agent chooses, as before.
        self.orc("assign", "x")
        run()
        self.assertNotIn("--model", self.model_flags())
        self.assertNotIn("Model", self.say("show", 3)[1])

    def test_07_model_on_the_laptop(self):
        self.assertEqual(self.install_laptop()[0], 0)
        self.start_laptop()
        self.wait("the laptop", lambda: "laptop" in self.say("workers")[1])
        self.orc("assign", "do x", "--machine", "laptop", "--model", OTHER_MODEL)
        self.wait("the agent", lambda: self.logged("calls"))
        argv = self.logged("calls")[0]["argv"]
        self.assertEqual(argv[-2:], ["--model", OTHER_MODEL])
        self.assertIn("do x", self.logged("calls")[0]["prompt"])
        self.assertIn("-p", argv)  # so it never asks whether to trust the folder
        job = self.ended()
        self.assertEqual(job["interactive"], "0")
        # This login may only act as a worker, so the memo stays in its file.
        self.assertTrue((self.user / ".local/state/orc/runs" / job["session"] / "memo").read_text().strip())

    def test_07_model_for_other_agents(self):
        self.flag("act", "")
        for agent, args, end in (("codex", ["--", "{prompt}"], ["--", "do x"]),
                                 ("opencode", ["mini", "--prompt={prompt}"], ["--prompt=do x"])):
            self.tool(agent, CLAUDE)
            self.orc("assign", "do x", "--agent", agent, "--model", "some/model")
            before = len(self.logged("calls"))
            self.start(Orc, "worker", "--once", "--name", agent, "--agent", agent, "--",
                       self.bin / agent, *args)
            self.wait(agent, lambda n=before: len(self.logged("calls")) > n)
            argv = self.logged("calls")[-1]["argv"]
            self.assertEqual(argv[-len(end) - 2:], ["--model", "some/model", *end])

    def test_07_model_in_an_older_database(self):
        self.orc("assign", "old", "--request-id", "same")
        with contextlib.closing(sqlite3.connect(self.home / "orc.sqlite3")) as db:
            db.execute("ALTER TABLE tasks DROP COLUMN model")
            db.commit()
        self.assertEqual(self.show(1)["model"], "")
        self.orc("assign", "old", "--request-id", "same")
        self.assertNotEqual(self.say("assign", "old", "--request-id", "same", "--model", MODEL)[0], 0)
        self.assertEqual(len(self.orc("list")), 1)

    @unfixed
    def test_08_refused_commands_are_visible(self):
        run = self.oracle_job("""
if 'tests' in prompt:
    denied = [dict(tool_name='Bash', tool_use_id=str(i), tool_input=dict(command='pytest -q')) for i in range(3)]
    for x in denied: event(type='system', subtype='permission_denied', **x)
""", job=False)
        self.orc("assign", "run the tests")
        self.orc("assign", "just look")
        run()
        refused = r"(?i)refus|denied|denial|not allowed|not run"
        self.assertNotRegex(self.outcome(2), refused)
        with self.finding:
            self.assertRegex(self.outcome(1), refused)
            self.assertRegex(self.outcome(1), r"\b3\b|pytest")

    @unfixed
    def test_09_laptop_instructions_and_memo(self):
        self.assertEqual(self.install_laptop("final = 'Checked the parser.'")[0], 0)
        self.start_laptop()
        self.orc("assign", "inspect the parser", "--agent", "claude")
        self.ended()
        prompt = self.logged("calls")[0]["prompt"]
        self.assertIn("inspect the parser", prompt)
        with self.finding:
            self.assertRegex(prompt, r"\bOrc\b")
            self.assertRegex(prompt, r"\bmemo\b")
            self.assertRegex(prompt, r"\bthread\b")
            self.assertIn("Checked the parser.", self.show()["memo"])

    @unfixed
    def test_10_assign_says_where_and_from_what(self):
        self.oracle_job(job=False)
        self.join("laptop", "claude")
        with self.finding:
            text = self.say("assign", "x")[1].lower()
            self.assertIn("oracle", text)
            text = self.say("assign", "x", "--machine", "laptop")[1].lower()
            self.assertIn("laptop", text)
            self.assertIn(self.git("rev-parse", "HEAD")[:7], text)

    @unfixed
    def test_11_setup_command(self):
        self.git("config", "orc.setup", "printf ready > .env")
        self.orc("assign", "x")
        self.worker("assert open('.env').read() == 'ready'")
        self.git("config", "orc.setup", "echo no such package >&2; exit 4")
        self.orc("assign", "x")
        self.worker(self.prelude + "log('starts', 1)")
        with self.finding:
            self.assertEqual(self.show(1)["status"], "review")
            self.assertEqual(self.show(2)["status"], "failed")
            self.assertRegex(self.outcome(2), "(?i)setup")
            self.assertEqual(self.logged("starts"), [], "the agent ran without its setup")

    # 12 to 17: assigning

    def join(self, name, agent, tags=""):
        self.assertEqual(self.rpc("claim", worker=name, agent=agent, tags=tags, slots="1", interactive="0"), [])

    @unfixed
    def test_12_old_code_warnings(self):
        uncommitted = r"(?i)uncommitted|not committed|changed file|modified"
        unpushed = r"(?i)unpushed|not pushed|ahead of"
        self.oracle_job(job=False)
        self.join("laptop", "claude")
        clean = self.say("assign", "x")[1]
        self.assertNotRegex(clean, uncommitted + "|" + unpushed[4:])
        self.assertEqual(self.orc("assign", "x")[0]["status"], "queued")  # JSON stays JSON
        with self.finding:
            (self.repo / "edit").write_text("not committed")
            self.assertRegex(self.say("assign", "x")[1], uncommitted)
            self.assertRegex(self.say("assign", "x", "--machine", "laptop")[1], uncommitted)
            self.git("add", ".")
            self.git("commit", "-qm", "local only")
            self.assertRegex(self.say("assign", "x")[1], unpushed)
            self.assertNotRegex(self.say("assign", "x", "--machine", "laptop")[1], unpushed)
            self.git("checkout", "-qb", "feature/login")
            self.git("push", "-q", "origin", "feature/login")
            self.assertIn("feature/login", self.say("assign", "x")[1])
            self.assertEqual(len(json.loads(self.run_cmd(Orc, "--json", "assign", "x"))), 1)

    def test_14_options_before_the_prompt(self):
        with self.finding:
            code, text = self.say("assign", "--agent", "claude", "--base", "HEAD", "Add tests")
            self.assertEqual(code, 0, text)
        self.assertEqual(self.show()["prompt"], "Add tests")

    @unfixed
    def test_15_jobs_nobody_can_run(self):
        self.join("laptop", "claude")
        nobody = r"(?i)no .*worker|nobody|cannot run|can't run"
        self.assertNotRegex(self.say("assign", "x", "--agent", "claude")[1], nobody + "|offline|last seen")
        with self.finding:
            code, text = self.say("assign", "x", "--agent", "cluade")
            self.assertRegex(text, nobody)
            self.assertIn("cluade", text)
            code, text = self.say("assign", "x", "--agent", "claude", "--requires", "gqu")
            self.assertRegex(text, nobody)
            self.assertIn("gqu", text)
            self.sql("UPDATE workers SET seen=seen-10800")
            code, text = self.say("assign", "x", "--agent", "claude")
            self.assertRegex(text, r"(?i)last seen|offline|asleep|stale")

    def other_repo(self, project=None):
        repo = self.tmp / "other"
        self.git("init", "-qb", "main", repo)
        self.git("-C", repo, "-c", "user.name=T", "-c", "user.email=t@example.invalid",
                 "commit", "--allow-empty", "-qm", "other")
        if project:
            self.assertEqual(self.say("init", "--project", project, cwd=repo)[0], 0)
        return repo

    @unfixed
    def test_16_unregistered_folder(self):
        repo = self.other_repo()
        with self.finding:
            code, text = self.say("list", cwd=repo)
            self.assertNotEqual(code, 0)
            self.assertIn("orc init", text)
            self.assertRegex(self.say("init", "--project", "dead", cwd=repo)[1], "(?i)no .*worker")

    @unfixed
    def test_17_wrong_folder(self):
        repo = self.other_repo("second")
        wrong = self.git("-C", repo, "rev-parse", "HEAD")
        with self.finding:
            code, text = self.say("assign", "x", "--project", "demo", cwd=repo)
            jobs = self.orc("list")
            self.assertTrue(code or jobs[0]["base"] != wrong, "demo got another project's commit")
            self.say("assign", "x")
            self.assertIn("demo", self.say("stop", self.orc("list")[0]["id"])[1])

    # 18 to 21: watching

    @unfixed
    def test_18_waiting_question_is_visible(self):
        self.assertEqual(self.install_laptop("""
print('Do you want to proceed?', flush=True)
hook('PermissionRequest', tool_name='Bash', tool_input=dict(command='make'))
hook('Notification', notification_type='permission_prompt', message='Claude needs your permission to use Bash')
log('starts', os.getpid())
final = 'answered ' + input()
""")[0], 0)
        self.start_laptop()
        self.orc("assign", "x", "--agent", "claude")
        self.busy()
        with self.finding:
            self.wait("the inbox to show it", lambda: self.orc("inbox"))
            job = self.show()
            self.assertEqual(job["run_status"], "running")
            self.run_cmd("tmux", "-L", job["session"], "send-keys", "-t", "=" + job["session"] + ":", "yes", "Enter")
            self.assertEqual(self.ended()["status"], "completed")
            self.assertIn("answered yes", self.show()["memo"])

    @unfixed
    def test_19_clock_pauses_for_a_question(self):
        self.orc("assign", "x")
        self.local("log('starts', os.getpid()); subprocess.check_call([os.environ['ORC_BIN'], 'block', 'May I?'])",
                   "--once", "--timeout", "3")
        pid = self.busy()
        self.wait("the question", lambda: self.show()["status"] == "blocked")
        with self.finding:
            self.stays("a live question", lambda: self.alive(pid) and self.show()["status"] == "blocked", 5)
            self.orc("resume", 1, "yes")
            self.assertEqual(self.ended()["status"], "completed")

    def test_19_ended_job_is_never_blocked(self):
        self.orc("assign", "x")
        job = self.rpc("claim", worker="w", agent="default", slots="1", interactive="0", tags="")[0]
        self.rpc("block", token=job["mail"], body="May I?")
        self.rpc("finish", token=job["token"], worker="w", status="failed", detail="job timeout")
        self.assertNotEqual(self.show()["run_status"], "running")
        with self.finding:
            self.assertEqual(self.show()["status"], "failed")
            self.assertEqual(self.orc("thread", 1)[0]["body"], "May I?")

    @unfixed
    def test_20_wait(self):
        self.orc("assign", "x")
        self.local(BUSY, "--once")
        self.busy()
        waiting = self.start(Orc, "wait", "1")
        with self.finding:
            self.stays("waiting", lambda: waiting.poll() is None, 1)
            self.flag("go")
            self.wait("wait to return", lambda: waiting.poll() is not None)
            self.assertEqual(waiting.returncode, 0)
            self.orc("assign", "x")
            self.worker("exit(1)")
            self.assertNotEqual(self.say("wait", 2)[0], 0)

    def test_21_oracle_progress_before_the_end(self):
        run = self.oracle_job("say('Reading the parser'); log('starts', 1); hold()")
        worker = run(wait=False)
        self.busy()
        with self.finding:
            self.wait("progress in the log", lambda: "Reading the parser" in self.say("logs", 1)[1], 8)
            self.assertEqual(self.show()["status"], "running")
            self.flag("go")
            worker.wait(20)
            self.assertEqual(self.show()["memo"], "All done.")

    # 22 to 26: workers

    @unfixed
    def test_22_low_resources_are_reported(self):
        subprocess.run(["cc", "-shared", "-fPIC", "-xc", "-", "-o", self.tmp / "load"], check=True, text=True,
                       input="int getloadavg(double *a, int n) { while (n--) a[n] = 99; return 3; }")
        self.orc("assign", "x")
        high_load = dict(ORC_MAX_LOAD="2", LD_PRELOAD="../load", ASAN_OPTIONS="verify_asan_link_order=0")
        for word, env in (("memory", dict(ORC_MIN_FREE_MIB="2147483647")), ("disk", dict(ORC_MIN_DISK_MIB="2147483647")),
                          (r"\bload\b|\bcpu\b", high_load)):
            worker = self.local("exit()", env=self.env | env)
            with self.finding:
                self.wait(word, lambda word=word: re.search(word, self.say("workers")[1] + self.outcome(), re.I), 6)
                self.sql("UPDATE workers SET seen=seen-100")
                self.wait("a check-in", lambda: self.orc("workers")[0]["liveness"] == "online")
            self.assertEqual(self.show()["status"], "queued")
            self.finish(worker)

    @unfixed
    def test_23_projects_take_turns(self):
        repo = self.other_repo()
        other = dict(self.env, ORC_HOME=str(self.tmp / "second"))
        (self.home / "capacity").mkdir()
        (self.tmp / "second").mkdir()
        (self.tmp / "second/capacity").symlink_to(self.home / "capacity")  # as project.sh does
        self.say("init", "--project", "second", env=other, cwd=repo)
        for _ in range(5):
            self.orc("assign", "x")
        self.assertEqual(self.say("assign", "x", env=other, cwd=repo)[0], 0)
        code, opts = "log('order', os.environ['ORC_PROJECT']); time.sleep(.4)", ("--drain", "--machine-slots", "1")
        first = self.local(code, *opts)
        self.wait("the first job", lambda: self.logged("order"))
        self.local(code, *opts, env=other, cwd=repo)
        first.wait(30)
        with self.finding:
            order = self.wait("both projects", lambda: "second" in (o := self.logged("order")) and o, 5)
            self.assertLess(order.index("second"), 5, "second had to wait for the whole other queue")

    def test_24_two_unnamed_workers(self):
        repo = self.other_repo("second")
        self.orc("assign", "x")
        self.assertEqual(self.say("assign", "x", cwd=repo)[0], 0)
        self.local(BUSY)
        self.busy()
        self.local("exit()", cwd=repo)
        self.wait("the second project", lambda: "completed" in self.say("list", cwd=repo)[1], 5)

    @unfixed
    def test_25_login_and_limits_hold_the_queue(self):
        login, burned = r"claude (auth )?login|claude /login", []
        for i, (text, hint) in enumerate((
                ("Not logged in · Please run /login", login),
                ("Login expired · Please run /login", login),
                ("You've hit your session limit · resets 3:45pm", "(?i)limit"),
                ("You've hit your weekly limit · resets Mon 12:00am", "(?i)limit"),
                ("You've hit your Opus limit · resets 3:45pm", "(?i)limit"),
                ("You've hit your usage limit. Upgrade to Pro or try again in 3 days.", "(?i)limit"))):
            agent = f"claude-{i}"
            jobs = [self.orc("assign", "x", "--agent", agent)[0]["id"] for _ in range(3)]
            worker = self.local(f"log({agent!r}, 1); print({text!r}); sys.exit(1)", "--drain", "--agent", agent,
                                "--name", agent)
            worker.wait(20)
            queued = sum(self.show(n)["status"] == "queued" for n in jobs)
            if len(self.logged(agent)) != 1 or queued < 2 or not re.search(
                    hint, self.outcome(jobs[0]) + self.say("workers")[1]):
                burned.append(text)
        with self.finding:
            self.assertEqual(burned, [])

    def test_25_talking_about_limits_is_not_a_limit(self):
        for _ in range(2):
            self.orc("assign", "x")
        self.local("print('Added the text: Not logged in · Please run /login')", "--drain").wait(20)
        self.assertEqual([j["status"] for j in self.orc("list")], ["completed"] * 2)

    @unfixed
    def test_26_list_and_stop_while_oracle_is_down(self):
        self.orc("assign", "tidy the parser", "--agent", "claude")
        self.remote(BUSY)
        pid = self.busy()
        code, text = self.say("list", env=self.person())
        self.assertIn("tidy the parser", text)
        self.flag("down")
        with self.finding:
            code, text = self.say("list", env=self.person())
            self.assertIn("tidy the parser", text)
            self.assertRegex(text, r"(?i)unreachable|offline|cannot reach|can't reach|not reachable")
            code, text = self.say("stop", 1, env=self.person())
            self.assertEqual(code, 0, text)
            self.wait("the agent to stop", lambda: not self.alive(pid))
            (self.tmp / "down").unlink()
            self.wait("Oracle to hear", lambda: self.show()["status"] == "stopped", 40)
            self.assert_saved()

    # 27 to 32: getting code back and housekeeping

    def test_27_diff_and_merge(self):
        for name in ("result", "clash"):
            self.orc("assign", "x")
            self.worker(f"open('{name}', 'w').write('work\\n')")
        (self.repo / "clash").write_text("mine\n")
        self.git("add", ".")
        self.git("commit", "-qm", "mine")
        with self.finding:
            code, text = self.say("diff", 1)
            self.assertEqual(code, 0, text)
            self.assertIn("+work", text)
            self.assertEqual(self.say("merge", 1)[0], 0)
            self.assertEqual((self.repo / "result").read_text(), "work\n")
            self.assertEqual(self.show(1)["status"], "completed")
            head = self.git("rev-parse", "HEAD")
            self.assertNotEqual(self.say("merge", 2)[0], 0)
            self.assertEqual(self.show(2)["status"], "review")
            self.assertEqual((self.git("rev-parse", "HEAD"), self.git("status", "--short")), (head, ""))

    def test_27_fetch_from_oracle(self):
        self.oracle_job("open('result', 'w').write('work')")()
        branch = self.show()["branch"]
        for tree in (self.home / "runs").glob("*/work"):  # the user's PC never had these
            self.git("worktree", "remove", "--force", tree)
        self.git("branch", "-D", branch)
        with self.finding:
            code, text = self.say("diff", 1)
            self.assertEqual(code, 0, text)
            self.assert_saved()
            self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), "main")

    def test_28_resolve_checks_the_merge(self):
        unmerged = r"(?i)not (yet )?(been )?(merged|in main|in )|unmerged|isn't"
        for n in (1, 2):
            self.orc("assign", "x")
            self.worker(f"open('result{n}', 'w').write('work')")
        self.git("merge", "-q", self.show(1)["branch"])
        self.assertNotRegex(self.say("resolve", 1, "done")[1], unmerged)
        self.assertEqual(self.show(1)["status"], "completed")
        with self.finding:
            self.assertRegex(self.say("resolve", 2, "done")[1], unmerged)

    @unfixed
    def test_29_failed_push(self):
        run = self.oracle_job("open('result', 'w').write('work')")
        hook = self.tmp / "origin.git/hooks/pre-receive"
        hook.write_text("#!/bin/sh\necho branch policy 17 says no >&2\nexit 1\n")
        hook.chmod(0o700)
        run()
        hook.unlink()
        with self.finding:
            self.assertIn("branch policy 17", self.outcome())
            code, text = self.say("push", 1)
            self.assertEqual(code, 0, text)
            self.assertIn(self.show()["branch"], self.git("ls-remote", "origin"))

    def gc(self, *args, env=None):
        r = subprocess.run([PY, SCRIPTS / "maintenance.py", "gc", "--worktrees", *args], env=env or dict(self.env, ORC_BIN=Orc),
                           cwd=self.repo, text=True, capture_output=True, timeout=60, check=False)
        return r.returncode, r.stdout + r.stderr

    def tree(self, n):
        return self.home / "runs" / self.show(n)["session"] / "work"

    def test_30_cleanup_removes_finished_jobs(self):
        # Only known caches are thrown away. Any other ignored file may be a result.
        (self.repo / ".gitignore").write_text("node_modules/\n")
        self.git("add", ".")
        self.git("commit", "-qm", "ignore")
        self.orc("assign", "x")
        self.worker("import os; os.mkdir('node_modules'); open('node_modules/x', 'w'); open('result', 'w').write('work')")
        branch = self.show()["branch"]
        self.git("merge", "-q", branch)
        self.orc("resolve", 1, "merged")
        self.sql("UPDATE runs SET finished=1")
        with self.finding:
            code, text = self.gc()
            self.assertEqual(code, 0, text)
            self.assertIn(self.tree(1).parent.name, text)
            self.assertTrue(self.tree(1).exists(), "a preview deleted files")
            code, text = self.gc("--archive", self.tmp / "archive")
            self.assertEqual(code, 0, text)
            self.assertFalse(self.tree(1).exists())
            self.assertEqual(self.git("branch", "--list", branch), "")

    def test_30_cleanup_never_deletes_unsaved_work(self):
        # 1 changed after review, 2 reviewed but never merged, 3 failed, 4 still running.
        for _ in range(2):
            self.orc("assign", "x")
            self.worker("open('result', 'w').write('work')")
        self.git("merge", "-q", self.show(1)["branch"])
        (self.tree(1) / "notes").write_text("mine")
        for n in (1, 2):
            self.say("resolve", n, "done")
        self.orc("assign", "x")
        self.worker("open('result', 'w').write('unfinished work'); exit(1)")  # main has 'work'
        self.orc("assign", "x")
        self.local(BUSY, "--once")
        pid = self.busy()
        self.sql("UPDATE runs SET finished=1 WHERE status!='running'")
        self.sql("UPDATE runs SET started=1")
        code, text = self.gc("--archive", self.tmp / "archive")
        self.assertEqual(code, 0, text)
        self.assertEqual((self.tree(1) / "notes").read_text(), "mine")
        self.assert_saved(2)
        saved = subprocess.run(["git", "show", self.show(3)["branch"] + ":result"], cwd=self.repo, env=self.env,
                               capture_output=True, text=True, check=False).stdout
        self.assertIn("unfinished work", (saved, (self.tree(3) / "result").exists() and (self.tree(3) / "result").read_text()))
        self.assertTrue(self.alive(pid) and (self.tree(4) / "result").exists())

    def test_30_cleanup_on_the_laptop(self):
        self.orc("assign", "x", "--agent", "claude")
        self.flag("go")
        self.remote("exit()")
        session = self.ended()["session"]
        self.sql("UPDATE runs SET finished=1")
        (self.bin / "orc").symlink_to(Orc)
        (self.laptop / "routes").mkdir()
        (self.laptop / "routes/demo").write_text("orc-demo-human\n")
        with self.finding:
            code, text = self.gc(env=self.person(ORC_CONNECT=""))
            self.assertEqual(code, 0, text)
            self.assertIn(session, text)

    def test_31_installs_only_present_agents(self):
        code, text = self.install_laptop(agents=("claude",))
        with self.finding:
            self.assertEqual(code, 0, text)
            self.assertEqual([u.name for u in self.units.glob("*.service")], ["orc-demo-laptop.service"])
            self.assertIn("codex", text)
            self.assertIn("opencode", text)

    def test_31_one_service_replaces_the_three(self):
        self.install_laptop(agents=("claude", "codex"))
        units = self.units
        for name in ("demo-claude", "demo-codex", "other-claude"):
            (units / f"orc-{name}.service").write_text("old")
        code, text = self.laptop_service()
        self.assertEqual(code, 0, text)
        self.assertEqual({u.name for u in units.iterdir()}, {"orc-demo-laptop.service", "orc-other-claude.service"})
        self.assertIn(" --name laptop --chats --agent claude,codex ", (units / "orc-demo-laptop.service").read_text())
        calls = [" ".join(c) for c in self.logged("systemctl")]
        self.assertIn("--user disable orc-demo-claude.service orc-demo-codex.service", calls)
        self.assertFalse([c for c in calls if " stop " in c or ("--now" in c and "disable" in c)])  # jobs may run there
        self.assertIn("systemctl --user stop orc-demo-claude.service orc-demo-codex.service", text)

    def test_31_missing_program_is_named(self):
        code, text = self.install_laptop(agents=())
        self.assertNotEqual(code, 0)
        with self.finding:
            self.assertIn("claude", text)

    def test_32_backups_are_visible_and_keep_running(self):
        def shown():
            return {k: v for k, v in self.orc("doctor")[0].items() if "backup" in k}
        before = shown()
        self.run_cmd(PY, SCRIPTS / "maintenance.py", "daily")
        after = shown()
        for name, code in (("systemctl", SYSTEMCTL), ("loginctl", LOGINCTL), ("sudo", SUDO)):
            self.tool(name, code)
        # The timer backs up the standard folder, and refuses when no database is there.
        (self.tmp / ".local/state").mkdir(parents=True)
        (self.tmp / ".local/state/orc").symlink_to(self.home)
        self.run_cmd("bash", SCRIPTS / "backup-timer.sh")
        self.assertTrue(self.logged("systemctl"))
        with self.finding:
            self.assertTrue(before, "doctor does not mention backups")
            self.assertTrue(all(after.values()))
            self.assertNotEqual(before, after)
            self.assertTrue(any("enable-linger" in c for c in self.logged("sudo")))

    # Races

    def test_race_many_workers_claim_each_job_once(self):
        for _ in range(24):
            self.orc("assign", "x")
        workers = [self.local("log('ran', os.environ['ORC_ID'])", "--drain", "--concurrency", "2", "--name", f"w{i}")
                   for i in range(6)]
        self.assertEqual([w.wait(60) for w in workers], [0] * 6)
        self.assertEqual(sorted(map(int, self.logged("ran"))), list(range(1, 25)))
        self.assertEqual({j["status"] for j in self.orc("list")}, {"completed"})

    def test_race_stop_during_finish(self):
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text(f"#!/bin/sh\ncd '{self.tmp}'; touch committing\n"
                        "while test ! -e go; do sleep .05; done\n")
        hook.chmod(0o700)
        self.orc("assign", "x")
        self.local("open('result', 'w').write('work')", "--once")
        self.wait("the commit", (self.tmp / "committing").exists)
        self.orc("stop", 1)
        with contextlib.suppress(AssertionError):  # Orc may cut the hook short or wait for it
            self.wait("the stop", lambda: self.show()["status"] == "stopped", 4)
        self.flag("go")
        self.assertIn(self.ended()["status"], ("stopped", "review"))
        with self.finding:
            self.assert_saved()

    def test_race_two_attaches(self):
        self.orc("chat")
        self.local(BUSY + "print('bye')", "--once", "--chats", "--agent", "claude")
        self.busy()
        seats = [self.terminal("attach", 1) for _ in range(2)]
        for _, screen in seats:
            self.read(screen, b"ready")
        for person, screen in seats:
            for _ in range(20):  # tmux drops keys typed while it is still drawing
                os.write(screen, b"\x02d")
                with contextlib.suppress(subprocess.TimeoutExpired):
                    person.wait(0.5)
                    break
            self.assertIsNotNone(person.poll(), "could not detach")
            self.assertEqual(self.show()["status"], "running")
        self.flag("go")
        self.assertEqual(self.ended(seconds=30)["status"], "review")

    def test_race_finish_delivered_twice(self):
        self.orc("assign", "x")
        job = self.rpc("claim", worker="w", agent="default", slots="1", interactive="0", tags="")[0]
        done = dict(token=job["token"], worker="w", status="review", detail="good")
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            replies = list(pool.map(lambda _: self.rpc("finish", **done), range(4)))
        self.assertIn([{"status": "review"}], replies)
        self.rpc("finish", **dict(done, status="failed", detail="late"))
        self.assertEqual((self.show()["status"], self.show()["detail"]), ("review", "good"))
        self.assertEqual([e["kind"] for e in self.orc("events", 1)], ["queued", "running", "review"])

    # Security

    def terminal(self, *args):
        """Start orc on a real terminal."""
        screen, inner = pty.openpty()
        fcntl.ioctl(inner, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        p = subprocess.Popen([Orc, *map(str, args)], cwd=self.repo, env=dict(self.env, NO_COLOR="1"),
                             stdin=inner, stdout=inner, stderr=inner, start_new_session=True)
        os.close(inner)
        self.addCleanup(os.close, screen)
        self.addCleanup(self.finish, p)
        return p, screen

    def read(self, screen, until=None, seconds=15):
        data, end = b"", time.monotonic() + seconds
        while until is None or until not in data:
            self.assertLess(time.monotonic(), end, data)
            if select.select([screen], [], [], 0.1)[0]:
                try:
                    data += os.read(screen, 65536)
                except OSError:  # the program closed the terminal
                    break
        return data

    def test_security_text_cannot_control_the_terminal(self):
        evil = "ok\x1b]52;c;cHduZWQ=\x07\x1b]0;title\x07\x1b[2J\u009b2J\rhidden\n#99  completed  forged"
        self.orc("assign", "--", evil)
        self.orc("send", 1, "--", evil)
        self.worker(f"import os, subprocess; print({evil!r}); "
                    f"subprocess.check_call([os.environ['ORC_BIN'], 'memo', '--', {evil!r}])")
        self.assertEqual((self.show()["prompt"], self.show()["memo"]), (evil, evil))
        with self.finding:
            for command in (("list",), ("inbox",), ("show", 1), ("thread", 1), ("logs", 1)):
                p, screen = self.terminal(*command)
                seen = self.read(screen)
                self.assertEqual(p.wait(10), 0)
                for bad in (rb"\x1b\]", rb"\x1b\[2J", b"\x07", b"\xc2\x9b", rb"\r+(?![\r\n])"):
                    self.assertNotRegex(seen, bad, command)
                if command in (("list",), ("inbox",)):
                    self.assertNotRegex(seen, rb"(?m)^\s*#99", "a prompt forged a row")

    def test_security_hostile_prompt_and_branch_stay_data(self):
        prompt = "--dangerously-skip-permissions\n$(touch pwned) `touch pwned`; touch pwned '\" {prompt} %n"
        self.oracle_job(job=False)
        self.git("checkout", "-qb", "x$(touch${IFS}pwned);`touch${IFS}pwned`")
        self.orc("assign", "--", prompt)
        self.run_cmd(*self.oracle_worker[:-3], "bash", SCRIPTS / "oracle-job.sh")
        self.assertEqual(self.install_laptop()[0], 0)
        self.start_laptop()
        self.wait("the laptop", lambda: "laptop" in self.say("workers")[1])
        self.orc("assign", "--machine", "laptop", "--", prompt)
        self.ended(2)
        for call in self.logged("calls"):
            self.assertIn(prompt, call["prompt"])
            before = call["argv"][:call["argv"].index("--")] if "--" in call["argv"] else call["argv"]
            self.assertFalse([a for a in before if "dangerously" in a])
        self.assertEqual(len(self.logged("calls")), 2)
        for root in (self.tmp, self.user):
            self.assertEqual(list(root.rglob("pwned")), [])

    def test_security_names(self):
        for bad in ("../x", "-x", "a b", "a\nb", "a;id", "$(id)", "a/b", "\x1b[2J", "x" * 200):
            self.assertNotEqual(self.say("init", f"--project={bad}")[0], 0, bad)
            self.assertNotEqual(self.say("init", "--project", bad)[0], 0, bad)
            self.assertNotEqual(self.say("worker", "--once", "--name", bad, "--", "true")[0], 0, bad)
        with self.finding:
            for bad in (".", ".."):  # these become paths such as routes/..
                self.assertNotEqual(self.say("init", "--project", bad)[0], 0, bad)

    def test_security_job_cannot_act_as_the_user(self):
        self.orc("assign", "x")
        self.orc("assign", "other", "--agent", "nobody")
        self.other_repo("second")
        self.worker(self.prelude + """
log('env', dict(os.environ))
for op in ('assign x', 'stop 2', 'retry 2', 'send 2 x', 'resume 2 x', 'resolve 2 x', 'init', 'serve', 'logs 2',
           'worker --once -- true', 'merge 2', 'push 2', 'fetch 2', 'upgrade', 'memo 2 x', 'show 1 --project second'):
    for extra in ([], ['--local']):
        r = subprocess.run([os.environ['ORC_BIN'], *op.split(), *extra], capture_output=True, stdin=subprocess.DEVNULL)
        if not r.returncode: log('allowed', op)
""", "--name", "w")
        self.assertEqual(self.logged("allowed"), [])
        self.assertEqual((self.show(2)["status"], self.show(2)["memo"], len(self.orc("list"))), ("queued", "", 2))
        lease = self.sql("SELECT token FROM runs")[0][0]
        self.assertNotIn(lease, json.dumps(self.logged("env")))

    def test_security_oracle_agent_gets_no_credentials(self):
        self.env.update(GITHUB_TOKEN="ghp_private", SSH_AUTH_SOCK="/private/sock")
        self.oracle_job("say(str(dict(os.environ)))")()
        self.assertEqual(self.show()["status"], "completed")
        mail, lease = self.sql("SELECT mail, token FROM runs")[0]
        # Any local user can read another process's arguments.
        seen = json.dumps(self.logged("calls") + self.logged("sudo")) + self.say("logs", 1)[1]
        for secret in (mail, lease, "ghp_private", "/private/sock", str(self.home / "orc.sqlite3")):
            self.assertNotIn(secret, seen)

    def test_security_restricted_keys(self):
        """What a connection limited with --worker or --mailbox can do."""
        for _ in range(2):
            self.orc("assign", "x")
        claim = dict(agent="default", slots="1", interactive="0", tags="")
        jobs = [self.rpc("claim", worker=w, **claim)[0] for w in ("laptop-a", "laptop-b")]
        ops = ("init", "assign", "list", "show", "logs", "inbox", "send", "memo", "block", "resume", "resolve", "stop",
               "retry", "status", "doctor", "workers", "merge", "push", "fetch", "upgrade", "wait", "nonsense")
        request = dict(id="2", body="x", prompt="x", base="0" * 40, agent="default", tags="", after="0")
        worker, mailbox = ("--worker", "laptop-a"), ("--mailbox",)
        cases = [(worker, op, dict(request, worker="laptop-a")) for op in ops]
        cases += [(mailbox, op, request) for op in ops]
        # One job's mailbox used on another job, and as a lease.
        cases += [(mailbox, op, dict(request, token=jobs[0]["mail"]))
                  for op in ops if op not in ("list", "show", "inbox")]
        cases += [(mailbox, op, dict(token=jobs[n]["token"], worker=w, status="failed", detail="x"))
                  for op in ("beat", "finish") for n, w in enumerate(("laptop-a", "laptop-b"))]
        cases += [(worker, "claim", dict(claim, worker="laptop-b")), (worker, "claim", dict(claim, worker="oracle")),
                  (worker, "finish", dict(token=jobs[1]["token"], worker="laptop-b", status="failed", detail="x")),
                  (worker, "finish", dict(token=jobs[1]["token"], worker="laptop-a", status="failed", detail="x")),
                  (worker, "finish", dict(token=jobs[0]["mail"], worker="laptop-a", status="failed", detail="x")),
                  (worker, "claim", dict(claim, worker="laptop-a", project="second")),
                  (mailbox, "list", dict(token=jobs[0]["mail"], project="second")),
                  (mailbox, "inbox", dict(token=jobs[0]["mail"], all="1"))]
        for key, op, fields in cases:
            reply = self.rpc(op, "--project", "demo", *key, **fields)
            self.assertIn("error", reply, (key, op, fields))
        self.assertEqual({j["status"] for j in self.orc("list")}, {"running"})
        self.assertEqual({j["memo"] for j in self.orc("list")}, {""})
        for op in ("memo", "thread", "reply", "show"):  # and it dies with its job
            self.assertNotIn("error", self.rpc(op, "--project", "demo", *mailbox, token=jobs[0]["mail"], body="x"))
        self.rpc("finish", token=jobs[0]["token"], worker="laptop-a", status="completed", detail="x")
        self.assertIn("error", self.rpc("memo", "--project", "demo", *mailbox, token=jobs[0]["mail"], body="x"))

    # Performance

    def test_speed_with_5000_jobs_and_large_logs(self):
        with contextlib.closing(sqlite3.connect(self.home / "orc.sqlite3")) as db, db:
            text, states = "word " * 800, ("completed", "review", "failed", "stopped")
            db.executemany("INSERT INTO tasks(id,project,prompt,agent,tags,base,submitted,status,memo,current,private)"
                           " VALUES(?,'demo',?,'default','',?,?,?,?,?,0)",
                           [(i, text, "0" * 40, "0" * 40, states[i % 4], text[:2000], i) for i in range(1, 5001)])
            db.executemany("INSERT INTO runs(id,task,worker,interactive,branch,session,mail,token,status,started,"
                           "finished) VALUES(?,?,'local',0,'orc/x','orc-x',?,?,?,1,2)",
                           [(i, i, f"m{i}", f"t{i}", states[i % 4]) for i in range(1, 5001)])
            chunk = b"output line\n" * 10922
            db.executemany("INSERT INTO logs(run,chunk,offset) VALUES(?,?,?)",
                           [(5000 - i // 256, chunk, i % 256 * len(chunk)) for i in range(512)])  # 2 x 32 MiB
        for budget, command in SPEED:
            times = []
            for _ in range(3):
                start = time.monotonic()
                code, out = self.say(*command)
                times.append(time.monotonic() - start)
                self.assertEqual(code, 0, out[:500])
            if os.getenv("ORC_TIMES"):
                print(f"{min(times):.3f}s of {budget}s", *command)
            self.assertLess(min(times), budget * float(os.getenv("ORC_SLOWER", "1")), command)


# Seconds, best of three. First measured: 3 to 8 ms each, and 54 ms for the full list.
SPEED = ((.3, ("list", "--limit", "20")), (.3, ("inbox", "--limit", "20")), (.3, ("status",)), (.3, ("assign", "x")),
         (.3, ("show", "5000")), (.3, ("logs", "5000", "--tail", "3000")), (1, ("list",)))

SWITCH = ("git('checkout', '-q', {}); git('add', '.'); git('commit', '-qm', 'agent'); "
          "open('later', 'w').write('more')")
UNFIXED = ("switched_branch", "detached_head")  # Orc keeps this work but leaves it off the job's branch
ENDINGS = {
    "nonzero_exit": dict(code="sys.exit(3)"),
    "agent_crash": dict(code="os.kill(os.getpid(), 9)"),
    "timeout": dict(code="time.sleep(60)", opts=("--timeout", "3")),
    "failing_commit_hook": dict(code="", hook="#!/bin/sh\necho lint failed >&2\nexit 1\n"),
    "switched_branch": dict(code=SWITCH.format("'-b', 'mine'"), later="more"),
    "detached_head": dict(code=SWITCH.format("'--detach'"), later="more"),
    "merge_conflict": dict(code="""
def edit(text): open('both', 'w').write(text); git('add', '.'); git('commit', '-qm', text)
start = git('symbolic-ref', '--short', 'HEAD').stdout.decode().strip()
git('checkout', '-qb', 'mine'); edit('a'); git('checkout', '-q', start); open('result', 'w').write('work'); edit('b')
assert git('merge', 'mine', ok=False).returncode
open('later', 'w').write('more')
sys.exit(1)
""", later="more"),
}
for _name, _case in ENDINGS.items():
    def _test(self, case=_case):
        self.check_ending(**case)
    setattr(Daily, f"test_02_{_name}_saves_work", unfixed(_test) if _name in UNFIXED else _test)

if __name__ == "__main__":
    unittest.main()
