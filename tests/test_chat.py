"""Chats in a real terminal, with fake agents. Same disposable setup as test_orc."""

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


class ChatTest(unittest.TestCase):
    run_cmd = test_orc.OrcTest.run_cmd
    git = test_orc.OrcTest.git
    orc = test_orc.OrcTest.orc
    show = test_orc.OrcTest.show

    def setUp(self):
        test_orc.OrcTest.setUp(self)
        self.env["TERM"] = "xterm-256color"
        self.bin = self.home.parent / "bin"
        self.bin.mkdir()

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

    def attach(self, action="attach"):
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
        (self.bin / "claude").chmod(0o755)
        self.orc("chat", "--model", "opus")
        script = Path(__file__).resolve().parents[1] / "scripts/laptop-job.sh"
        self.worker = subprocess.Popen([Orc, "worker", "--once", "--name", "laptop-claude", "--chats",
                                        "--agent", "claude", "--timeout", "1",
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


if __name__ == "__main__":
    unittest.main()
