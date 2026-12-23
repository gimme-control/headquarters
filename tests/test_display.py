"""Human output: formats, widths, piping, escapes, terminal logs, --json and the alias.

Black-box like test_orc.py: a disposable repository and Orc home per test.
Terminal cases run orc on a pseudo-terminal of a known size.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path

Orc = str(Path(sys.argv.pop(1)).resolve())
PY = sys.executable
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
HASH = re.compile(r"\b[0-9a-f]{40,64}\b")


def width(text):
    """Terminal columns of one line, ignoring SGR colour codes."""
    total = 0
    for ch in ANSI.sub("", text):
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in "WF" else 1
    return total


# A terminal recording like tmux pipe-pane produces: spinner frames, a window
# title, colours, a cursor-up rewrite, carriage-return progress and a line
# longer than the 120-column pane.
NOISY = (
    "Starting\n"
    + "".join(f"\r{c} Thinking..." for c in "|/-\\" * 20)
    + "\r\x1b[2KThought for 3s\n"
    + "\x1b]0;window title\x07"
    + "\x1b[31mred text\x1b[0m\n"
    + "line A\nline B\n\x1b[2A\x1b[2Kline A fixed\n\x1b[1B"
    + "progress 10%\rprogress 50%\rprogress 100%\n"
    + "x" * 130 + "\n"
    + "same\n" * 5
    + "done\n"
)
NOISY_TEXT = [
    "Starting",
    "Thought for 3s",
    "red text",
    "line A fixed",
    "line B",
    "progress 100%",
    "x" * 130,
    "same",
    "  (same line 4 more times)",
    "done",
]
# Ink, which Claude Code uses, clears the screen and reprints everything.
FRAME = "".join(f"msg {i}\n" for i in range(60))
REDRAWN = FRAME + "\x1b[2J\x1b[3J\x1b[H" + FRAME + "msg 60\n"
ALTERNATE = "before\n\x1b[?1049h\x1b[2J\x1b[Hfull screen view\n\x1b[?1049lafter\n"
HOSTILE = "Title \x1b]0;pwned\x07\x1b[2J\u202eevil\x1b[31m red\nsecond line SECRET"


class DisplayTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="orc display ")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "state"
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("ORC_", "GIT_")) and k not in ("NO_COLOR", "COLUMNS")}
        self.env.update(ORC_HOME=str(self.home), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
                        LANG="C.UTF-8", LC_ALL="C.UTF-8", TERM="xterm-256color")
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("commit", "--allow-empty", "-m", "base")
        self.run_orc("init", "--project", "demo")

    # Helpers -----------------------------------------------------------------

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True,
                       capture_output=True)

    def run_orc(self, *args, ok=True, binary=Orc, cwd=None, **env):
        r = subprocess.run([binary, *map(str, args)], cwd=cwd or self.repo,
                           env=dict(self.env, **env), capture_output=True, timeout=60)
        self.assertEqual(r.returncode == 0, ok, (args, r.stdout, r.stderr))
        return r.stdout.decode("utf-8") if ok else r.stderr.decode("utf-8")

    def rows(self, *args):
        return json.loads(self.run_orc("--json", *args))

    def tty(self, *args, cols=80, lines=24, **env):
        """Run orc on a pseudo-terminal and return (exit code, text)."""
        import fcntl
        import pty
        import select
        import struct
        import termios
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", lines, cols, 0, 0))
        p = subprocess.Popen([Orc, *map(str, args)], cwd=self.repo, env=dict(self.env, **env),
                             stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)
        out = b""
        try:
            while True:
                ready, _, _ = select.select([master], [], [], 30)
                if not ready:
                    break
                try:
                    data = os.read(master, 65536)
                except OSError:  # EIO once the child has closed the terminal
                    break
                if not data:
                    break
                out += data
        finally:
            os.close(master)
        p.wait(30)
        return p.returncode, out.decode("utf-8", "replace").replace("\r\n", "\n")

    def worker(self, code, *opts):
        return self.run_orc("worker", "--once", *opts, "--", PY, "-c", code, "{prompt}")

    def write_job(self, data):
        """A finished job whose log is exactly data."""
        n = self.rows("assign", "log")[0]["id"]
        self.worker("import sys;sys.stdout.write(%r);sys.stdout.flush()" % data)
        return n

    def text_lines(self, out):
        return [l for l in out.split("\n") if l and not l.startswith("(")]

    def rpc(self, op, **fields):
        req = {"v": "1", "project": "demo", "op": op, **fields}
        r = subprocess.run([Orc, "serve"], cwd=self.repo, env=self.env, input=json.dumps(req) + "\n",
                           text=True, capture_output=True, check=True)
        return json.loads(r.stdout)

    # Name and help -------------------------------------------------------------

    def test_short_and_long_names_do_the_same(self):
        self.run_orc("run", "first job")
        for short, long in (("log", "list"), ("output", "logs"), ("close", "resolve"), ("run", "assign")):
            self.assertEqual(self.run_orc("help", short), self.run_orc("help", long))
        self.assertEqual(self.rows("log"), self.rows("list"))
        self.assertEqual(self.run_orc("log"), self.run_orc("list"))

    def test_reply_picks_answer_or_note(self):
        self.run_orc("run", "job")
        self.assertIn("Note saved in job 1", self.run_orc("reply", 1, "a note"))
        self.assertIn("a note", self.run_orc("thread", 1))

    def test_help_is_grouped_with_examples(self):
        text = self.run_orc("help")
        for group in ("Start", "Look", "Decide"):
            self.assertIn(f"\n{group}\n", text)
        for hidden in ("worker", "serve", "memo", "assign", "resolve"):
            self.assertNotIn(f"\n  {hidden} ", text)
        everything = self.run_orc("help", "--all")
        for group in ("Start", "Look", "Decide", "More", "Services", "Inside a job"):
            self.assertIn(f"\n{group}\n", everything)
        self.assertIn("--limit", text)  # bench_history.py looks for it
        logs = self.run_orc("help", "logs")
        self.assertIn("orc output ID", logs)
        self.assertIn("--follow", logs)
        self.assertIn("Example", logs)
        self.assertEqual(self.run_orc("logs", "--help"), logs)
        self.assertIn("orc reply", self.run_orc("help", "reply"))
        self.assertEqual(self.run_orc("--json"), text)  # unchanged: usage

    def test_typo_and_errors_say_what_to_run(self):
        err = self.run_orc("stauts", ok=False)
        self.assertIn("not an orc command", err)
        self.assertIn("did you mean: orc status", err)
        self.assertIn("orc output", self.run_orc("outptu", ok=False))
        err = self.run_orc("show", 99, ok=False)
        self.assertIn("Job 99 not found in project demo.", err)
        self.assertIn("try: orc log", err)
        # Scripts, such as maintenance.py, recognise the original message.
        self.assertEqual(self.run_orc("--json", "show", 99, ok=False), "orc: assignment not found\n")
        err = self.run_orc("show", ok=False)
        self.assertIn("orc show needs a job ID", err)
        self.assertIn("usage: orc show ID", err)
        self.run_orc("assign", "job")
        self.assertIn("has not started yet", self.run_orc("logs", 1, ok=False))
        self.assertIn("nothing to merge or close", self.run_orc("close", 1, ok=False))
        self.assertEqual(self.run_orc("show", 99, ok=False).count("\n"), 2)

    def test_orc_alone(self):
        self.run_orc("assign", "something")
        text = self.run_orc()
        self.assertIn("demo", text)
        self.assertIn("Waiting (1)", text)
        self.assertIn("Common commands", text)
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        text = self.run_orc(cwd=outside)
        self.assertIn("not an Orc project", text)
        self.assertIn("orc init", text)

    # Piped output ----------------------------------------------------------------

    def test_list_is_plain_aligned_and_never_prints_a_whole_prompt(self):
        self.run_orc("assign", "Fix the parser crash\n\nLong details SECRET")
        self.run_orc("assign", "--agent", "codex", "Second job")
        text = self.run_orc("list")
        self.assertNotIn("\x1b", text)
        self.assertNotIn("SECRET", text)
        lines = text.splitlines()
        self.assertEqual(lines[0].split(), ["ID", "STATUS", "AGENT", "MACHINE", "AGE", "TITLE"])
        self.assertIn("Second job", lines[1])
        self.assertIn("Fix the parser crash …", lines[2])
        title = lines[0].index("TITLE")
        self.assertEqual(lines[1].index("Second job"), title)
        self.assertEqual(lines[2].index("Fix the parser"), title)
        self.assertTrue(all(width(l) <= 100 for l in lines))
        # Piped output does not depend on the terminal, only on COLUMNS.
        self.assertEqual(text, self.run_orc("list"))

    def test_narrow_and_wide_characters(self):
        self.run_orc("assign", "雪" * 60)
        self.run_orc("assign", "e\u0301" * 80)
        for cols in (40, 60, 100):
            text = self.run_orc("list", COLUMNS=str(cols))
            for line in text.splitlines():
                self.assertLessEqual(width(line), cols, (cols, line))
            self.assertIn("…", text)
        narrow = self.run_orc("list", COLUMNS="40").splitlines()[0].split()
        self.assertEqual(narrow, ["ID", "STATUS", "TITLE"])

    def test_untrusted_text_cannot_control_the_terminal(self):
        self.run_orc("assign", HOSTILE)
        self.run_orc("memo", 1, "Memo \x1b]0;pwned\x07\x1b[2J\u202e text\x1b[H")
        self.run_orc("send", 1, HOSTILE)
        outputs = [self.run_orc(*cmd) for cmd in
                   (["list"], ["inbox"], ["show", 1], ["show", 1, "--prompt"], ["thread", 1])]
        outputs += [self.tty(*cmd)[1] for cmd in (["list"], ["show", 1, "--prompt"], ["thread", 1])]
        for out in outputs:
            for bad in ("\x1b]", "\x07", "\x1b[2J", "\u202e", "pwned"):
                self.assertNotIn(bad, out)
        self.assertIn("SECRET", self.run_orc("show", 1, "--prompt"))
        self.assertNotIn("SECRET", self.run_orc("show", 1))
        self.assertIn("Title", outputs[0])

    def test_show_header_memo_and_next_steps(self):
        self.run_orc("assign", "--agent", "claude", "# Fix the parser\nmore detail")
        text = self.run_orc("show", 1)
        self.assertTrue(text.startswith("#1  Fix the parser\n"), text)
        for want in ("Status", "queued", "Agent", "claude", "Machine", "first free worker",
                     "Time", "queued just now", "Next", "orc workers", "orc show 1 --prompt"):
            self.assertIn(want, text)
        self.assertNotIn("more detail", text)
        self.assertIsNone(HASH.search(text), text)
        verbose = self.run_orc("show", 1, "--verbose")
        self.assertIsNotNone(HASH.search(verbose))
        self.assertIn("policy", verbose)
        self.worker("print('hello')", "--agent", "claude")
        self.run_orc("memo", 1, "## Result\n- first point that is long enough to wrap when the "
                    "terminal is narrow enough to need it\n- second\n\n```\ncode stays\n```")
        text = self.run_orc("show", 1, COLUMNS="50")
        self.assertIn("Memo\n  Result\n  • first point", text)
        self.assertIn("    code stays", text)
        self.assertIn("ran ", text)
        self.assertIn("orc thread 1", text)
        for line in text.splitlines():
            self.assertLessEqual(width(line), 50, line)

    def test_inbox_puts_what_needs_you_first(self):
        self.run_orc("assign", "needs a decision")
        job = self.rpc("claim", worker="x", tags="", agent="default", slots="1", interactive="0")[0]
        self.rpc("block", token=job["mail"], body="May I change the API?")
        self.run_orc("assign", "edits files")
        self.worker("open('result','w').write('ok')")
        self.run_orc("assign", "just reports")
        self.worker("print('done')")
        text = self.run_orc("inbox")
        order = [text.index(s) for s in ("Waiting for your answer", "Ready for review", "Recent")]
        self.assertEqual(order, sorted(order))
        question = next(l for l in text.splitlines() if "May I change the API?" in l)
        self.assertIn("orc show 1", question)
        self.assertIn("blocked", question)
        self.assertEqual(sum("orc show" in l for l in text.splitlines()), 3)
        status = self.run_orc("status")
        self.assertIn("Needs you (2)", status)
        self.assertIn("May I change the API?", status)

    def test_status_workers_runs_events_thread(self):
        self.run_orc("assign", "work")
        self.worker("print('hi')")
        status = self.run_orc("status")
        self.assertIn("demo · this computer · healthy", status)
        self.assertIn("Machines", status)
        self.assertIn("Finished: 1 completed", status)
        self.assertIsNone(HASH.search(status))
        self.assertIsNotNone(HASH.search(self.run_orc("status", "--verbose")))
        workers = self.run_orc("workers")
        self.assertEqual(workers.splitlines()[0].split()[:3], ["NAME", "STATE", "FREE"])
        self.assertRegex(workers, r"local\s+available\s+1/1")
        self.assertRegex(workers, r"just now|\d+s ago")
        runs = self.run_orc("runs", 1)
        self.assertRegex(runs, r"1\s+completed\s+local")
        self.assertIsNone(HASH.search(runs))
        events = self.run_orc("events", 1)
        for kind in ("queued", "running", "completed"):
            self.assertIn(kind, events)
        self.run_orc("send", 1, "hello there")
        thread = self.run_orc("thread", 1)
        self.assertIn("you", thread)
        self.assertIn("  hello there", thread)
        doctor = self.run_orc("doctor")
        self.assertIn("Database  ok", doctor)
        self.assertIn("same as this orc", doctor)

    def test_acknowledgements(self):
        self.assertIn("Queued job 1: Fix it", self.run_orc("assign", "Fix it"))
        self.assertIn("Stopped job 1 before it started", self.run_orc("stop", 1))
        self.assertIn("Job 1 is queued again", self.run_orc("retry", 1))
        self.assertIn("Note saved in job 1", self.run_orc("send", 1, "note"))
        self.assertIn("Server       this computer", self.run_orc("context"))

    # Terminal output -----------------------------------------------------------------

    def test_terminal_colour_width_and_no_color(self):
        self.run_orc("assign", "A rather long title " * 10)
        code, text = self.tty("list", cols=50)
        self.assertEqual(code, 0)
        self.assertIn("\x1b[", text)
        for line in text.splitlines():
            self.assertLessEqual(width(line), 50, line)
        self.assertIn("orc show ID", text)
        code, plain = self.tty("list", cols=50, NO_COLOR="1")
        self.assertNotIn("\x1b", plain)
        self.assertEqual(ANSI.sub("", text), plain)
        code, dumb = self.tty("list", cols=50, TERM="dumb")
        self.assertNotIn("\x1b", dumb)

    def test_terminal_list_shows_a_screenful(self):
        for i in range(25):
            self.run_orc("assign", f"job {i}")
        code, text = self.tty("list", NO_COLOR="1")
        self.assertIn("job 24", text)
        self.assertNotIn("job 4\n", text)
        self.assertIn("Showing the newest 20", text)
        self.assertEqual(len(self.rows("list")), 25)
        self.assertEqual(len(self.run_orc("list").splitlines()), 26)

    # Logs -------------------------------------------------------------------------

    def test_noisy_terminal_log_reads_like_a_transcript(self):
        n = self.write_job(NOISY)
        raw = subprocess.check_output([Orc, "logs", n], cwd=self.repo, env=self.env)
        self.assertEqual(raw, NOISY.encode())
        code, text = self.tty("logs", n, NO_COLOR="1")
        self.assertEqual(code, 0)
        self.assertEqual(self.text_lines(text), NOISY_TEXT)
        self.assertNotIn("Thinking", text)
        self.assertNotIn("window title", text)
        self.assertNotIn("\x1b", text)
        self.assertIn("--raw", text.splitlines()[-1])
        code, raw_text = self.tty("logs", n, "--raw")
        self.assertIn("\x1b]0;window title", raw_text)

    def test_redrawn_screen_is_not_repeated(self):
        n = self.write_job(REDRAWN)
        code, text = self.tty("logs", n, NO_COLOR="1")
        self.assertEqual(self.text_lines(text), [f"msg {i}" for i in range(61)])

    def test_characters_split_between_reads(self):
        # Follow reads the log in chunks that can end inside a character.
        n = self.rows("assign", "log")[0]["id"]
        self.worker("print('é雪🙂 ' * 20000 + '\\nend')")
        code, text = self.tty("logs", n, "--follow", NO_COLOR="1")
        self.assertNotIn("\ufffd", text)
        self.assertEqual(text.count("雪"), 20000)

    def test_full_screen_view_is_kept_in_order(self):
        n = self.write_job(ALTERNATE)
        code, text = self.tty("logs", n, NO_COLOR="1")
        self.assertEqual(self.text_lines(text), ["before", "full screen view", "after"])

    def test_plain_log_and_tail(self):
        n = self.write_job("one\ttab\ntwo\n")
        code, text = self.tty("logs", n, NO_COLOR="1")
        self.assertEqual(self.text_lines(text), ["one     tab", "two"])
        self.assertNotIn("--raw", text)  # nothing was redrawn
        self.assertEqual(self.run_orc("logs", n, "--tail", 4), "two\n")
        chunks = self.rows("logs", n)
        self.assertEqual(b"".join(bytes.fromhex(c["chunk"]) for c in chunks), b"one\ttab\ntwo\n")

    def test_follow_until_the_run_ends(self):
        self.run_orc("assign", "ticks")
        worker = subprocess.Popen(
            [Orc, "worker", "--once", "--", PY, "-uc",
             "import time\nfor i in range(5):\n print(f'tick {i}');time.sleep(.3)"],
            cwd=self.repo, env=self.env)
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        piped = self.run_orc("logs", 1, "--follow")
        self.assertEqual(piped, "".join(f"tick {i}\n" for i in range(5)))
        worker.wait(30)
        code, text = self.tty("logs", 1, "-f", NO_COLOR="1")
        self.assertIn("tick 4", text)
        self.assertIn("Run ended, job 1 is completed", text)
        self.assertIn("--follow cannot be combined with --json",
                      self.run_orc("--json", "logs", 1, "--follow", ok=False))

    # --json stays as it was ---------------------------------------------------------------

    def test_json_is_unchanged(self):
        view = {"id", "project", "prompt", "status", "memo", "agent", "tags", "base", "created",
                "policy", "submitted", "model", "run", "worker", "branch", "host", "session",
                "interactive", "detail", "run_status"}
        self.run_orc("assign", HOSTILE)
        row = self.rows("list")[0]
        self.assertEqual(set(row), view)
        self.assertEqual(row["prompt"], HOSTILE)  # exact text, nothing cleaned
        self.assertEqual(set(self.rows("show", 1)[0]), view | {"last_event"})
        info = self.rows("status")[0]
        for key in ("version", "revision", "protocol", "features", "project", "schema",
                    "sqlite", "routing", "coordinator", "client_revision", "build_match",
                    "tasks_queued"):
            self.assertIn(key, info)
        self.assertEqual(self.rows("version")[0]["protocol"], "1")
        self.assertEqual(self.rows("context"), [{"coordinator": "local", "project": "demo"}])
        out = self.run_orc("--json", "list")
        self.assertTrue(out.startswith("[{") and out.endswith("}]\n"))
        self.assertNotIn("\n", out[:-1])
        self.assertEqual(json.loads(self.run_orc("list", "--json")), self.rows("list"))
        code, text = self.tty("--json", "list")
        self.assertEqual(json.loads(text), self.rows("list"))


if __name__ == "__main__":
    unittest.main()
