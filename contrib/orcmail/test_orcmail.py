"""Drives the real orcmail in a real terminal (tmux), with a real orc in a throwaway home.

    python3 test_orcmail.py [-k NAME]
"""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
loader = importlib.machinery.SourceFileLoader("orcmail", str(HERE/"orcmail"))
spec = importlib.util.spec_from_loader("orcmail", loader)
orcmail = importlib.util.module_from_spec(spec)
loader.exec_module(orcmail)
ORC = shutil.which("orc") or str(Path.home()/".local/bin/orc")


class Text(unittest.TestCase):
    def test_agent_text_cannot_control_the_terminal(self):
        bad = "a\x1b]0;title\x07b\x1b[2J\x9b31mc\r\u202ed\u200bе\tf\x00"
        for line in orcmail.clean(bad).split("\n"):
            self.assertTrue(all(c.isprintable() for c in line), repr(line))
        self.assertEqual(orcmail.clean("x\ny"), "x\ny")

    def test_wrap_fits_and_loses_nothing(self):
        text = "# Head\n\n- one two three four five six seven\n    indented code stays\n" + "x"*50 + "\n雪雪雪雪雪雪雪雪雪雪雪"
        lines = [t for t, _ in orcmail.wrap(text, 20)]
        self.assertTrue(all(orcmail.width(t) <= 20 for t in lines), lines)
        squash = lambda s: "".join(s.split()).replace("#", "")
        self.assertEqual(squash("".join(lines)), squash(text))

    def test_only_what_is_above_the_line_is_sent(self):
        self.assertEqual(orcmail.above("do it\n\n" + orcmail.LINE + "\nold report"), "do it")
        self.assertEqual(orcmail.above("  \n" + orcmail.LINE + "\nold report"), "")

    def test_missing_report_is_said_plainly(self):
        job = dict(memo="kept in /x", detail="kept in /x")
        self.assertEqual(orcmail.report(job), "")
        self.assertEqual(orcmail.report(dict(memo="Done", detail="kept")), "Done")


class Title(unittest.TestCase):
    def test_title_is_the_first_sentence(self):
        for prompt, title in (("\n Fix it. Then test.\nMore", "Fix it"), ("Use v1.2 here", "Use v1.2 here"),
                              ("Just this.", "Just this."), ("", "(empty)")):
            self.assertEqual(orcmail.title(dict(prompt=prompt)), title)


class Controls(unittest.TestCase):
    def setUp(self):
        from unittest.mock import Mock, patch
        self.mock = Mock
        with patch.object(orcmail, "projects", return_value={"a": "/a", "b": "/b"}), patch.object(orcmail, "load", return_value={}):
            self.app = orcmail.App()
        for fd in (self.app.wake_r, self.app.wake_w):
            self.addCleanup(os.close, fd)
        self.app.jobs = {p: [dict(id="1", status="running")] for p in self.app.projects}
        self.app.arrange()
        self.app.scr = Mock()
        self.app.scr.getmaxyx.return_value = (24, 80)

    def test_cycle_filter(self):
        for expected in [[("a", "1")], [("b", "1")], [("a", "1"), ("b", "1")]]:
            self.app.filter_project()
            self.assertEqual(self.app.order, expected)
            self.assertIn(self.app.sel, expected)

    def test_new_job_passes_every_field(self):
        from unittest.mock import patch
        app = self.app
        app.send = lambda draft, text, doing, work, *args: work("key")
        app.write = self.mock(return_value="Project: b\nAgent: codex\nModel: gpt-test\nMachine: laptop\n\ndo it")
        with patch.object(orcmail, "rows", return_value=[{"id": "2"}]) as rows:
            app.new()
        self.assertEqual(rows.call_args.args, ("/b", "run", "--project", "b", "--request-id", "key", "--agent", "codex",
                                               "--machine", "laptop", "--model", "gpt-test", "--", "do it"))

    def menu(self):
        self.app.workers = {"a": [
            dict(name="desk-claude", agent="claude", state="stale", liveness="stale"),
            dict(name="laptop-codex", agent="codex", state="full", liveness="online"),
            dict(name="oracle", agent="claude,codex", state="on-demand", liveness="stale")]}
        self.app.load_workers = self.mock()
        self.app.press(ord("c"))

    def test_menu_lists_what_is_connected_first(self):
        self.menu()
        self.assertEqual(self.app.places(), [("codex", "laptop", True), ("claude", "oracle", True), ("codex", "oracle", True),
                                             ("claude", "desk", False)])
        self.app.load_workers.assert_called_once_with("a")  # what is shown is brought up to date
        self.app.press(ord("q"))
        self.assertIsNone(self.app.menu)

    def test_menu_opens_the_chosen_chat(self):
        from unittest.mock import patch
        app = self.app
        app.background, app.attach = lambda work, done: done(work(), None), self.mock()
        self.menu()
        app.press(ord("j"))
        app.workers["a"].reverse()  # a refresh never moves the cursor to another line
        with patch.object(orcmail, "save"), patch.object(orcmail, "rows", return_value=[{"id": "3"}]) as rows, \
                patch.object(orcmail, "git"):
            app.press(10)
        args = rows.call_args.args
        self.assertEqual(args[:4] + args[6:], ("/a", "chat", "--project", "a", "--agent", "claude", "--machine", "oracle"))
        app.attach.assert_called_once_with(dict(id="3", project="a", policy="chat"))
        self.assertEqual((app.menu, app.fresh), (None, ("a", "3")))
        app.fresh = None
        app.press(ord("c"))  # the next chat starts from the last choice
        self.assertEqual(app.pick, ("claude", "oracle"))

    def test_menu_does_not_open_a_chat_on_a_machine_that_is_off(self):
        self.app.send = self.mock()
        self.menu()
        self.app.press(ord("G"))
        self.app.press(10)
        self.app.send.assert_not_called()
        self.assertIn("desk is offline", self.app.message)
        self.assertTrue(self.app.menu)

    def test_a_chat_that_fails_to_start_keeps_its_request(self):
        from unittest.mock import patch
        app = self.app
        app.background = lambda work, done: done(None, "offline")
        requests = []
        for commit in ("one", "one", "two"):
            with patch.object(orcmail, "save"), patch.object(orcmail, "git", return_value=self.mock(stdout=commit)):
                self.menu()
                app.press(10)
                requests.append(app.drafts["chat"]["request"])
        self.assertEqual(requests[0], requests[1])
        self.assertNotEqual(requests[1], requests[2])  # orc refuses the same request from another commit
        self.assertIn("offline", app.message)

    def test_menu_needs_its_project(self):
        from unittest.mock import patch
        self.menu()
        self.app.background = self.mock()
        with patch.object(orcmail, "projects", return_value={}):
            self.app.refresh()
        self.assertIsNone(self.app.menu)
        self.app.jobs = {}
        self.app.arrange()
        self.app.press(ord("c"))
        self.assertIsNone(self.app.menu)
        self.assertIn("orc init", self.app.message)

    def test_retry_preserves_routing_and_request_id(self):
        from unittest.mock import patch
        app = self.app
        form = "Project: b\nAgent: codex\nModel: gpt-test\nMachine: laptop\n\nTest"
        app.write = self.mock(return_value=form)
        app.background = lambda work, done: done(None, "offline")
        with patch.object(orcmail, "save"):
            app.new()
            request = app.drafts["new"]["request"]
            self.assertEqual(app.drafts["new"]["text"], form)
            app.new()
            self.assertEqual(app.drafts["new"]["request"], request)
            self.assertEqual(app.write.call_args.args[1], "")

    def test_keys_wait_until_the_new_job_is_in_the_list(self):
        app = self.app
        app.fresh, app.attach, app.close = ("a", "2"), self.mock(), self.mock()
        app.press(ord("a"))
        app.press(ord("e"))
        app.attach.assert_not_called()
        app.close.assert_not_called()
        self.assertIn("Job 2", app.message)
        app.jobs["a"].append(dict(id="2", status="running"))
        app.arrange()
        app.press(ord("a"))
        self.assertEqual(app.attach.call_args.args[0]["id"], "2")
        app.fresh = ("a", "3")
        app.press(ord("k"))  # picking another job by hand is fine
        app.press(ord("e"))
        app.close.assert_called_once()

    def test_watch_interrupt_returns_to_mail(self):
        from unittest.mock import patch
        self.app.outside = lambda run: run()
        with patch.object(subprocess, "run", side_effect=KeyboardInterrupt) as run:
            self.app.watch(self.app.job())
        self.assertEqual(run.call_args.args[0][1:], ["watch", "1", "--project", "a"])


class Screen(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="orcmail-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bin = self.tmp/"bin"
        self.bin.mkdir()
        self.tool("orc", f'[[ ! -e "{self.tmp}/down" ]] || {{ echo "orc: No route to host" >&2; exit 1; }}\n'
                         f'echo "$*" >> "{self.tmp}/calls"\nexec "{ORC}" "$@"')
        # An editor that writes what the test wants above the rest.
        self.tool("ed-test", f'cp "${{@: -1}}" "{self.tmp}/template"\n[[ -e "{self.tmp}/say" ]] || exit 0\n'
                             f'python3 - "${{@: -1}}" "{self.tmp}/say" <<"P"\n'
                             'import sys\np, say = sys.argv[1:]\ns = open(p).read()\n'
                             f'i = s.index({orcmail.LINE!r})\nopen(p, "w").write(s[:i].rstrip("\\n") + "\\n\\n" + open(say).read() + "\\n" + s[i:])\nP')
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("ORC_", "TMUX", "GIT_"))}
        self.env.update(PATH=f"{self.bin}:{self.env['PATH']}", ORC_HOME=str(self.tmp/"state"), ORCMAIL_HOME=str(self.tmp/"mail"),
                        VISUAL="ed-test", TERM="xterm-256color", GIT_CONFIG_GLOBAL="/dev/null", GIT_PAGER="less")
        self.repo = self.project("demo")
        self.addCleanup(lambda: self.tmux("kill-server", ok=None))

    def tool(self, name, code):
        (self.bin/name).write_text("#!/bin/bash\n" + code + "\n")
        (self.bin/name).chmod(0o700)

    def sh(self, *cmd, ok=True, cwd=None):
        p = subprocess.run([str(c) for c in cmd], env=self.env, cwd=cwd or self.repo, text=True, capture_output=True, timeout=30)
        if ok is not None:
            self.assertEqual(p.returncode == 0, ok, f"{cmd}\n{p.stdout}{p.stderr}")
        return p.stdout

    def project(self, name):
        repo = self.tmp/"code"/name
        repo.mkdir(parents=True)
        for cmd in (("git", "init", "-qb", "main"), ("git", "config", "user.name", "T"), ("git", "config", "user.email", "t@example.invalid"),
                    ("git", "commit", "-q", "--allow-empty", "-m", name), (ORC, "init", name, "--local")):
            self.sh(*cmd, cwd=repo)
        return repo

    def job(self, prompt, code="true", repo=None):
        self.sh(ORC, "run", "--", prompt, cwd=repo)
        self.sh(ORC, "worker", "--once", "--agent", "claude,default", "--", "bash", "-c", code, cwd=repo)

    def rows(self, *args):
        return json.loads(self.sh(ORC, "--json", *args))

    def tmux(self, *args, ok=True):
        return self.sh("tmux", "-L", f"{self.tmp.name}-{self.opened}", "-f", "/dev/null", *args, ok=ok)

    opened = 0

    def open(self, size=(100, 30)):
        self.opened += 1  # a new tmux each time, the old one may still be closing
        self.tmux("new-session", "-d", "-s", "m", "-x", size[0], "-y", size[1],
                  f"{HERE}/orcmail 2>{self.tmp}/err; echo LEFT $?; sleep 60")

    def screen(self):
        return self.tmux("capture-pane", "-p", "-t", "m")

    def see(self, *texts, gone=(), seconds=10):
        end = time.time() + seconds
        while time.time() < end:
            s = self.screen()
            if all(t in s for t in texts) and not any(t in s for t in gone):
                return s
            time.sleep(.05)
        self.fail(f"wanted {texts}, not {gone}\n{s}\n{(self.tmp/'err').read_text()}")

    def keys(self, *keys):
        for k in keys:
            self.tmux("send-keys", "-t", "m", k)
            time.sleep(.05)

    def say(self, text):
        (self.tmp/"say").write_text(text)

    # Reading

    def test_list_groups_and_reads(self):
        other = self.project("other")
        self.job("Fix the parser\nwith care", 'echo x > made; "$ORC_BIN" memo "All **fixed**"')
        self.job("Look around", '"$ORC_BIN" memo "Nothing odd"', other)
        self.sh(ORC, "run", "Still waiting")
        self.open()
        s = self.see("Inbox", "Working", "Done", "Fix the parser", "Look around", "Still waiting", "● online", gone=("need you", "needs you", "1 working"))
        self.assertLess(s.index("Fix the parser"), s.index("Still waiting"))
        self.assertLess(s.index("Still waiting"), s.index("Look around"))
        self.keys("Enter")
        s = self.see("All fixed", "Fix the parser", "with care", "1 file changed")
        self.assertEqual(s.count("All fixed"), 1)
        self.keys("q")
        self.see("Inbox")
        self.keys("q")
        self.see("LEFT 0")
        self.assertEqual((self.tmp/"err").read_text(), "")

    def test_hostile_report_is_only_text(self):
        self.job("x", 'printf "echo" >/dev/null; "$ORC_BIN" memo "$(printf \'\\033]0;evil\\007\\033[2Jstill here\')"')
        self.open()
        self.see("Done")
        self.keys("Enter")
        self.see("still here", "Report")

    def test_opens_at_once_from_the_last_list_when_the_server_is_away(self):
        self.job("Remember me", "echo x > made")
        self.open()
        self.see("Remember me", "● online")
        self.keys("q")
        self.see("LEFT 0")
        self.tmux("kill-server")
        (self.tmp/"down").touch()
        self.open()
        self.see("Remember me", "No route to host", "● offline", gone=("● online",))
        (self.tmp/"down").unlink()
        self.keys("u")
        self.see("● online", gone=("No route to host", "● offline"))

    def test_small_and_odd_windows(self):
        self.job("雪"*80, "echo x > made")
        self.open((40, 8))
        self.see("雪")
        for w, h in ((20, 5), (9, 3), (100, 30)):
            self.tmux("resize-window", "-t", "m", "-x", w, "-y", h)
            time.sleep(.4)
            self.keys("Enter", "q", "j", "k")
        self.see("Inbox", "雪")

    def test_long_list_scrolls(self):
        for n in range(1, 31):
            self.sh(ORC, "run", f"Task number {n}.")
        self.open((80, 12))
        self.see("Working", "Task number 30.")
        self.keys("G")
        self.see("Task number 1.", gone=("Task number 30.",))
        self.keys("k", "k")
        self.see("Task number 3.")
        self.keys("g")
        self.see("Working", "Task number 30.")

    def test_empty_and_new(self):
        self.open()
        self.see("No jobs yet")

    # Acting

    def test_merge_asks_first(self):
        self.job("Add it", "echo x > made")
        self.open()
        self.see("Add it")
        self.keys("m")
        self.see("Merge", "into main?")
        self.keys("n")
        self.see("Add it", gone=("into main?",))
        self.assertFalse((self.repo/"made").exists())
        self.keys("m")
        self.see("into main?")
        self.keys("y")
        self.see("Merged job 1", gone=("Inbox",))
        self.assertTrue((self.repo/"made").exists())

    def test_failed_merge_is_explained(self):
        (self.repo/"made").write_text("mine\n")
        self.sh("git", "add", ".")
        self.job("Add it", "echo x > made")
        self.open()
        self.see("Add it")
        self.keys("m")
        self.see("into main?")
        self.keys("y")
        self.see("Nothing was merged")
        self.assertEqual(self.rows("show", 1)[0]["status"], "review")

    def test_close(self):
        self.job("Add it", "echo x > made")
        self.open()
        self.see("Add it")
        self.keys("e")
        self.see("Close")
        self.keys("y")
        self.see("Closed job 1", gone=("Inbox",))
        self.assertEqual(self.rows("show", 1)[0]["status"], "completed")

    def test_answer_an_agent_that_waits(self):
        self.sh(ORC, "run", "Ask me")
        p = subprocess.Popen([ORC, "worker", "--once", "--", "bash", "-c", '"$ORC_BIN" block "Which color?"; "$ORC_BIN" thread > got'],
                             env=self.env, cwd=self.repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.open()
        self.see("question", "Ask me", seconds=25)
        self.keys("Enter")
        self.see("Which color?")
        self.say("-- blue; $(touch pwned) please")
        self.keys("r")
        self.see("Sent")
        p.wait(20)
        self.assertIn("-- blue; $(touch pwned) please", json.dumps(self.rows("thread", 1)))
        self.assertIn("Which color?", (self.tmp/"template").read_text())

    def test_reply_to_a_finished_job_continues_from_its_branch(self):
        self.job("Add it", 'echo x > made; "$ORC_BIN" memo "Added made"')
        self.open()
        self.see("Add it")
        self.say("Now add a test")
        self.keys("r")
        self.see("Started job 2", "Now add a test")
        job = self.rows("show", 2)[0]
        self.assertEqual(job["base"], self.sh("git", "rev-parse", self.rows("show", 1)[0]["branch"]).strip())
        for part in ("Now add a test", "Add it", "Added made"):
            self.assertIn(part, job["prompt"])
        self.assertTrue(job["prompt"].startswith("Now add a test"))

    def test_an_empty_reply_sends_nothing(self):
        self.job("Add it", "echo x > made")
        self.open()
        self.see("Add it")
        self.keys("r")
        self.see("Nothing sent")
        self.assertEqual(len(self.rows("log")), 1)

    def test_a_reply_that_fails_is_kept(self):
        self.job("Add it", "echo x > made")
        self.open()
        self.see("Add it")
        self.say("Precious words")
        (self.tmp/"down").touch()
        self.keys("r")
        self.see("No route to host", "kept")
        (self.tmp/"down").unlink()
        (self.tmp/"say").unlink()
        self.keys("r")  # the editor opens with the text still there
        self.see("Started job 2")
        self.assertIn("Precious words", self.rows("show", 2)[0]["prompt"])

    def test_new_job(self):
        self.project("other")
        self.job("First", "true")
        self.open()
        self.see("First")
        self.say("Write docs\n\nfor everything")
        self.keys("n")
        self.see("Started job 2", "Write docs")
        job = self.rows("show", 2)[0]
        self.assertEqual((job["project"], job["agent"], job["prompt"]), ("demo", "claude", "Write docs\n\nfor everything"))
        self.see("Working")  # the cursor is on the new job, so Enter opens that one
        time.sleep(.5)
        self.keys("Enter")
        self.see("demo  2", "for everything")

    def test_diff_and_output_open_and_return(self):
        self.job("Add it", "echo hello-made > made; echo said-this")
        self.open()
        self.see("Add it")
        self.keys("d")
        self.see("+hello-made")
        self.keys("q")
        self.see("Inbox")
        self.keys("o")
        self.see("said-this")
        self.keys("q")
        self.see("Inbox")

    def test_watching_a_finished_job_stays_until_enter(self):
        self.job("Add it", "echo said-this")
        self.open()
        self.see("Add it")
        self.keys("w")
        self.see("said-this")
        time.sleep(.5)
        self.see("said-this", gone=("Done",))
        self.keys("Enter")
        self.see("Done", "Add it")

    def test_every_key_is_shown_on_a_normal_terminal(self):
        self.job("Add it")
        self.open((80, 24))
        self.see("enter read", "w watch", "c chat", "p project", "q quit", "● online")
        self.keys("Enter")
        self.see("Report", "c chat", "q back", gone=("p project", "enter read"))

    def test_chat_from_the_menu(self):
        p = subprocess.Popen([ORC, "worker", "--name", "laptop-claude", "--chats", "--agent", "claude", "--",
                              "bash", "-c", "echo CHATTING; read -r"], env=self.env, cwd=self.repo, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (p.terminate(), p.wait(20)))
        self.open()
        self.see("No jobs yet", "● online")
        self.keys("c")
        self.see("New chat in demo", "claude", "laptop", "online", "enter open", "q cancel")
        self.keys("Enter")
        self.see("CHATTING", seconds=20)
        self.keys("C-b", "d")
        self.see("Working", "Chat", "running")

    def test_a_chat_without_a_free_worker_says_it_waits(self):
        self.job("Add it")  # its worker is known, and takes no chats
        self.open()
        self.see("Add it", "● online")
        self.keys("c")
        self.see("New chat in demo", "claude")
        self.keys("Enter")
        self.see("Waiting for a worker")

    def test_menu_without_a_machine(self):
        self.open()
        self.see("No jobs yet", "● online")
        self.keys("c")
        self.see("No machine is connected")
        self.keys("q")
        self.see("No jobs yet")

    def test_close_failed_jobs(self):
        for n in (1, 2, 3):
            self.job(f"Break {n}", "echo x > made; exit 1")
        self.open()
        self.see("Inbox", "Break 3", "failed", "● online")
        for n in (3, 2, 1):  # the cursor goes to the next one by itself
            self.keys("e")
            self.see(f"Close job {n} without merging?")
            self.keys("y")
            self.see(f"Closed job {n}")
        self.see("Done", "stopped", gone=("Inbox",))

    def test_what_changed_while_open_shows_up(self):
        self.open()
        self.see("No jobs yet")
        self.job("Fresh", "echo x > made")
        self.keys("u")
        self.see("Fresh", "Inbox")

    # Speed and privacy

    def test_fast_and_private(self):
        self.job("Add it", "echo x > made")
        self.open()
        self.see("Add it", "Inbox")
        self.keys("q")
        self.see("LEFT 0")
        self.tmux("kill-server")
        self.tool("orc", "sleep 5")
        start = time.time()
        self.open()
        self.see("Add it")
        self.assertLess(time.time() - start, .8)
        start = time.time()
        self.keys("c")
        self.see("New chat in demo", "claude")
        self.assertLess(time.time() - start, .5)
        mail = self.tmp/"mail"
        for path in (mail, *mail.rglob("*")):
            self.assertEqual(path.stat().st_mode & 0o77, 0, path)


if __name__ == "__main__":
    unittest.main()
