"""Interactive jobs end by themselves. Uses fake agents that wait forever for input,
like the real ones, and run the hooks Orc hands them. Same disposable setup as test_orc."""

import fcntl
import os
import pty
import struct
import subprocess
import sys
import termios
import threading
import time
import unittest
from pathlib import Path

import test_orc  # takes the Orc path from argv

Orc = test_orc.Orc

# The prompt is the script. After it the agent sits at its input line.
CLAUDE = f"""#!{sys.executable}
import json,os,subprocess,sys,time,signal
from pathlib import Path
assert sys.argv[1]=="--settings" and sys.argv[3]=="--", sys.argv
hooks=json.load(open(sys.argv[2]))["hooks"]
def fire(event,**data):
    for group in hooks[event]:
        for hook in group["hooks"]:
            data.update(hook_event_name=event,session_id="abc-123")
            r=subprocess.run(hook["command"],shell=True,input=json.dumps(data),text=True,capture_output=True)
            assert (r.returncode,r.stdout,r.stderr)==(0,"",""),r
def stop(text,tasks=(),**data):
    fire("Stop",last_assistant_message=text,background_tasks=list(tasks),session_crons=[],**data)
def wait(name):
    while not Path("..",name).exists():time.sleep(.02)
print("listening",flush=True)
fire("UserPromptSubmit",prompt=sys.argv[4])
exec(sys.argv[4])
while True:
    print("got",input(),flush=True)
"""

CODEX = f"""#!{sys.executable}
import json,os,subprocess,sys,time
from pathlib import Path
i=sys.argv.index("-c");notify=json.loads(sys.argv[i+1].split("=",1)[1])
assert "--no-daemon" in sys.argv
log=Path(os.environ["HOME"],".codex/sessions/2026/01/01/rollout-x-main.jsonl")
log.parent.mkdir(parents=True,exist_ok=True)
def turn(kind):
    with log.open("a") as f:f.write('{{"type":"event_msg","payload":{{"type":"%s"}}}}\\n'%kind)
def done(thread,prompt,text):
    subprocess.run([*notify,json.dumps({{"type":"agent-turn-complete","thread-id":thread,
        "input-messages":[prompt],"last-assistant-message":text}})],check=True)
def wait(name):
    while not Path("..",name).exists():time.sleep(.02)
turn("task_started")
exec(sys.argv[-1])
while True:input()
"""


class FinishTest(unittest.TestCase):
    run_cmd = test_orc.OrcTest.run_cmd
    git = test_orc.OrcTest.git
    orc = test_orc.OrcTest.orc
    show = test_orc.OrcTest.show

    def setUp(self):
        test_orc.OrcTest.setUp(self)
        self.env["TERM"] = "xterm-256color"
        self.bin = self.home.parent / "bin"
        self.bin.mkdir()
        for name, code in (("claude", CLAUDE), ("codex", CODEX)):
            (self.bin / name).write_text(code)
            (self.bin / name).chmod(0o755)

    def start(self, prompt, *opts, agent="claude"):
        self.orc("assign", prompt)
        self.worker = subprocess.Popen(
            [Orc, "worker", "--once", "--interactive", *opts, "--", self.bin / agent, "--", "{prompt}"],
            env=self.env, cwd=self.repo)

        def cleanup(p=self.worker):
            if p.poll() is None:
                p.terminate()
                p.wait(20)

        self.addCleanup(cleanup)
        self.until(lambda: self.show()["run"])
        self.dir = self.home / "runs" / self.show()["session"]

    def until(self, check, seconds=15):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if check():
                return
            time.sleep(0.05)
        self.fail(self.orc("list"))

    def stays(self, seconds):
        """The job keeps running for this long."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.assertIn(self.show()["status"], ("running", "blocked"))
            self.assertIsNone(self.worker.poll())
            time.sleep(0.2)

    def ends(self, status, seconds=15):
        self.assertEqual(self.worker.wait(seconds), 0)
        task = self.show()
        self.assertEqual(task["status"], status, task)
        self.run_cmd("tmux", "-L", task["session"], "has-session", ok=False)
        return task

    def committed(self, task):
        return self.git("log", "-1", "--format=%s", task["branch"])

    def attach(self, action="attach"):
        if self.show()["policy"] != "chat":
            self.until(lambda: "listening" in self.run_cmd(Orc, "logs", "1"))
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 90, 0, 0))
        client = subprocess.Popen([Orc, action, "1"], env=self.env, cwd=self.repo,
                                  stdin=slave, stdout=slave, stderr=slave)
        os.close(slave)

        def drain():
            try:
                while os.read(master, 8192):
                    pass
            except OSError:
                pass

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()

        def cleanup():
            if client.poll() is None:
                client.kill()
                client.wait()
            reader.join(3)
            os.close(master)

        self.addCleanup(cleanup)
        label = self.show()["session"]
        self.until(lambda: self.run_cmd("tmux", "-L", label, "display-message", "-p",
                                        "#{session_attached}").strip() == "1")
        return master, client

    def test_chat_watch_detach_and_return(self):
        self.env.pop("TMUX", None)
        self.env["PATH"] = str(self.bin) + os.pathsep + self.env["PATH"]
        (self.bin / "claude").write_text(f"""#!{sys.executable}
import sys, os
assert sys.argv[1:] == ['--model', 'opus'] and os.isatty(0)
open('ready', 'w').close()
open('answer', 'w').write(input())
""")
        self.orc("chat", "--model", "opus")
        script = Path(__file__).resolve().parents[1] / "scripts/laptop-job.sh"
        self.worker = subprocess.Popen([Orc, "worker", "--once", "--name", "laptop-claude", "--chats",
                                        "--agent", "claude", "--timeout", "1", "--detach-grace", "0",
                                        "--", "bash", script], env=self.env, cwd=self.repo)
        def stop():
            if self.worker.poll() is None:
                self.worker.terminate()
                self.worker.wait(10)
        self.addCleanup(stop)
        self.until(lambda: self.show()["run"])
        session = self.show()["session"]
        self.until(lambda: (self.home / "runs" / session / "work/ready").exists())
        for action in ("watch", "attach"):
            master, client = self.attach(action)
            if action == "watch":
                os.write(master, b"ignored\r")
            for key in (b"\x02", b"d"):  # tmux takes keys without a pause for a paste
                time.sleep(0.1)
                os.write(master, key)
            self.assertEqual(client.wait(5), 0)
        self.stays(1.5)
        master, client = self.attach()
        os.write(master, b"hello\r")
        task = self.ends("review")
        self.assertEqual(task["session"], session)
        self.assertEqual(self.git("show", task["branch"] + ":answer"), "hello")
        self.assertEqual(self.orc("logs", 1), [])

    def test_leaving_a_chat_with_ctrl_c_is_not_a_failure(self):
        self.env.pop("TMUX", None)
        for n, (op, code, status) in enumerate((("chat", "exit 130", "completed"), ("chat", "echo hi > made; exit 130", "review"),
                                                ("chat", "exit 1", "failed"), ("run", "exit 130", "failed")), 1):
            self.orc(op, *(["work"] if op == "run" else []), "--agent", "claude")
            self.run_cmd(Orc, "worker", "--name", "node", "--chats", "--drain", "--agent", "claude", "--", "bash", "-c", code)
            self.assertEqual((n, self.show(n)["status"]), (n, status))
        self.assertEqual(self.git("show", self.show(2)["branch"] + ":made"), "hi")

    def test_chat_and_job_run_side_by_side(self):
        """With one slot, for a permanent worker and for one that leaves when nothing is queued."""
        self.env.pop("TMUX", None)
        self.env["PATH"] = str(self.bin) + os.pathsep + self.env["PATH"]
        n = 0
        for kind in ((), ("--drain",)):
            hold = self.home.parent / f"hold{n}"
            code = f"if [[ $ORC_CHAT == 1 ]]; then read -r; else while [[ ! -e '{hold}' ]]; do sleep .05; done; fi"
            command = [Orc, "worker", "--name", "node", "--chats", "--agent", "claude", "--machine-slots", "1", *kind,
                       "--", "bash", "-c", code]
            start = lambda: subprocess.Popen(command, env=self.env, cwd=self.repo)
            job, chat, later = n + 1, n + 2, n + 3
            n += 3
            self.orc("run", "work", "--agent", "claude")
            workers = [start()]
            self.addCleanup(lambda all=workers: [(w.terminate(), w.wait(20)) for w in all if w.poll() is None])
            self.until(lambda: self.show(job)["status"] == "running")
            self.orc("chat")
            if kind:  # the server starts a worker for each assignment
                workers.append(start())
            self.until(lambda: self.show(chat)["status"] == "running")
            hold.touch()
            self.until(lambda: self.show(job)["status"] == "completed")
            self.orc("run", "more", "--agent", "claude")
            if kind:
                workers.append(start())
            self.until(lambda: self.show(later)["status"] == "completed")
            self.assertEqual(self.show(chat)["status"], "running")
            session = self.show(chat)["session"]
            self.until(lambda: (self.home / "runs" / session / "ready").exists())
            self.run_cmd("tmux", "-L", session, "send-keys", "-t", session, "Enter")
            self.until(lambda: self.show(chat)["status"] == "completed")
            if kind:
                self.assertEqual([w.wait(20) for w in workers], [0, 0, 0])
            else:
                workers[0].terminate()
                self.assertEqual(workers[0].wait(20), 0)

    def test_finishes_saves_memo_and_commits(self):
        text = 'Done: "quoted" ünïcode\n\n* second line'
        self.start(f"open('result','w').write('work');stop({text!r})")
        task = self.ends("review")
        self.assertEqual(task["memo"], text)
        self.assertEqual(self.git("show", task["branch"] + ":result"), "work")
        self.assertNotIn("INCOMPLETE", self.committed(task) + task["detail"])
        self.assertIn("claude --resume abc-123", task["detail"])
        self.orc("attach", 1, ok=False)

    def test_no_changes_completes(self):
        self.start("stop('Nothing to change.')")
        self.assertEqual(self.ends("completed")["memo"], "Nothing to change.")

    def test_agent_memo_is_kept(self):
        self.start("subprocess.run([os.environ['ORC_BIN'],'memo','--','mine'],check=True,"
                   "stdout=subprocess.DEVNULL);stop('final words')")
        self.assertEqual(self.ends("completed")["memo"], "mine")

    def test_long_message(self):
        self.start("stop('é'*50000)")
        memo = self.ends("completed")["memo"]
        self.assertTrue(memo.startswith("é" * 30000 + "\n[Orc:"), memo[-80:])
        self.assertEqual((self.dir / "memo").read_text(), "é" * 50000)

    def test_question_needs_review(self):
        self.start("stop('Two options.\\n\\n**Which one do you want?**')")
        task = self.ends("review")
        self.assertIn("ended with a question", task["detail"])
        self.assertIn("Which one", task["memo"])

    def test_background_work_holds_session(self):
        self.start("stop('waiting',[{'id':'1','type':'shell','status':'running'}]);wait('go');"
                   "fire('UserPromptSubmit',prompt='notification');"
                   "stop('all done',[{'id':'1','type':'shell','status':'completed'}])")
        self.stays(6)
        (self.dir / "go").touch()
        self.assertEqual(self.ends("completed")["memo"], "all done")

    def test_waiting_for_permission_holds_session(self):
        # Another Stop hook sent Claude back to work, then a tool needs approval.
        self.start("stop('first');fire('PreToolUse',tool_name='Bash');"
                   "fire('PreToolUse',tool_name='Read',agent_id='sub');wait('go');stop('second')")
        self.stays(6)
        (self.dir / "go").touch()
        self.assertEqual(self.ends("completed")["memo"], "second")

    def test_busy_screen_waits_for_idle_notice(self):
        self.start("import threading\n"
                   "def spin():\n while True:print('.',end='',flush=True);time.sleep(.2)\n"
                   "threading.Thread(target=spin,daemon=True).start()\nstop('x');wait('go')\n"
                   "fire('Notification',notification_type='idle_prompt')")
        self.stays(6)
        (self.dir / "go").touch()
        self.ends("completed")

    def test_attached_then_grace_period(self):
        self.start("stop('done')", "--detach-grace", "5")
        master, client = self.attach()
        self.stays(6)
        os.write(master, b"hello\r")
        self.until(lambda: "got hello" in self.run_cmd(Orc, "logs", "1"))
        os.write(master, b"\x02d")
        self.assertEqual(client.wait(5), 0)
        left = time.monotonic()
        self.stays(3)
        self.ends("completed")
        self.assertGreater(time.monotonic() - left, 4)

    def test_blocked_job_is_not_closed(self):
        self.start("wait('go');stop('done')")
        self.orc("block", 1, "hold on")
        (self.dir / "go").touch()
        self.stays(6)
        self.orc("resume", 1, "go on")
        self.assertEqual(self.ends("completed")["memo"], "done")

    def test_stop_preserves_work(self):
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.start("open('partial','w').write('half');open(subprocess.check_output("
                   "['git','rev-parse','--git-path','index.lock'],text=True).strip(),'w');wait('never')")
        self.until(lambda: (self.dir / "work/partial").exists())
        time.sleep(0.5)
        self.orc("stop", 1)
        task = self.ends("stopped")
        self.assertIn("INCOMPLETE work committed to " + task["branch"], task["detail"])
        self.assertIn("stopped, INCOMPLETE", self.committed(task))
        self.assertEqual(self.git("show", task["branch"] + ":partial"), "half")

    def test_stop_after_finish_saves_memo(self):
        self.start("open('f','w').write('x');stop('report',[{'status':'running'}]);wait('never')")
        self.until(lambda: (self.dir / "turns").exists() and (self.dir / "work/f").exists())
        time.sleep(2.5)
        self.orc("stop", 1)
        task = self.ends("stopped")
        self.assertEqual(task["memo"], "report")
        self.assertIn("INCOMPLETE", self.committed(task))

    def test_worker_shutdown_preserves_work(self):
        self.start("open('partial','w').write('half');wait('never')")
        self.until(lambda: (self.dir / "work/partial").exists())
        self.worker.terminate()
        task = self.ends("stopped")
        self.assertEqual(self.git("show", task["branch"] + ":partial"), "half")

    def test_stop_on_another_branch_says_so(self):
        self.start("subprocess.run(['git','checkout','-qb','other']);open('f','w').write('x');wait('never')")
        self.until(lambda: (self.dir / "work/f").exists())
        self.orc("stop", 1)
        self.assertIn("NOT committed", self.ends("stopped")["detail"])
        self.assertTrue((self.dir / "work/f").exists())

    def test_crash_fails_and_preserves_work(self):
        self.start("open('partial','w').write('half');os.kill(os.getpid(),signal.SIGKILL)")
        task = self.ends("failed")
        self.assertIn("exit 137", task["detail"])
        self.assertIn("failed, INCOMPLETE", self.committed(task))

    def test_api_error_fails(self):
        self.start("open('f','w').write('x');fire('StopFailure',error='rate_limit',"
                   "last_assistant_message='API Error: Rate limit reached')")
        task = self.ends("failed")
        self.assertIn("provider rate limit", task["detail"])
        self.assertEqual(task["memo"], "API Error: Rate limit reached")
        self.assertIn("INCOMPLETE", self.committed(task))
        self.assertEqual(self.orc("workers")[0]["state"], "provider backoff")

    def test_exit_by_hand_still_works(self):
        self.start("open('f','w').write('x');stop('bye');sys.exit(0)")
        self.assertEqual(self.ends("review")["memo"], "bye")

    def test_off(self):
        self.start("pass", "--finish", "off")
        self.until(lambda: self.worker.poll() is not None)
        self.assertIn("exit 1", self.show()["detail"])  # no --settings was added

    def test_codex_ignores_hidden_threads_and_later_turns(self):
        self.env["HOME"] = str(self.home.parent)
        self.start("prompt=sys.argv[-1];done('title','Name this: '+prompt,'Title');wait('a');"
                   "child=subprocess.Popen(['sleep','60'],start_new_session=True);"
                   "turn('task_complete');done('main',prompt,'part');wait('b');child.kill();child.wait();"
                   "turn('task_started');wait('c');turn('task_complete');done('main','more','All done')",
                   agent="codex")
        self.stays(5)
        for step in "ab":
            (self.dir / step).touch()
            self.stays(6)
        (self.dir / "c").touch()
        task = self.ends("completed")
        self.assertEqual(task["memo"], "All done")
        self.assertIn("codex resume main", task["detail"])

    def test_codex_failure(self):
        self.env["HOME"] = str(self.home.parent)
        self.start("open('f','w').write('x');"
                   "log.write_text(json.dumps({'type':'session_meta','payload':{'cwd':os.getcwd()}},"
                   "separators=(',',':'))+'\\n');turn('task_started');wait('go');"
                   "f=log.open('a');f.write(json.dumps({'type':'event_msg','payload':{'type':'task_complete',"
                   "'error':{'message':'status 401 Unauthorized'}}},separators=(',',':'))+'\\n');f.close()",
                   agent="codex")
        self.stays(6)
        (self.dir / "go").touch()
        task = self.ends("failed", 25)
        self.assertIn("provider authentication failed", task["detail"])
        self.assertIn("INCOMPLETE", self.committed(task))


if __name__ == "__main__":
    unittest.main()
