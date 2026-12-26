"""Black-box acceptance suite. Only disposable repositories and Orc homes."""

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

Orc = str(Path(sys.argv.pop(1)).resolve())
PY = sys.executable
if len(sys.argv) > 1 and sys.argv[1].startswith("--sshd="):
    os.environ["ORC_TEST_SSHD"] = sys.argv.pop(1).split("=", 1)[1]


class OrcTest(unittest.TestCase):
    def test_chat_routing_and_replay(self):
        options = ("chat", "--agent", "codex", "--model", "gpt-test", "--request-id", "chat1")
        self.orc(*options)
        self.assertEqual(self.orc(*options)[0]["replayed"], "1")
        self.orc("chat", "--model", "--bad", ok=False)
        self.orc("chat", "unwanted prompt", ok=False)
        self.orc("run", "ordinary", "--agent", "codex")
        self.assertEqual(self.claim_job("codex")["id"], "2")
        self.assertEqual(self.show(2)["interactive"], "0")
        self.assertEqual(self.show()["status"], "queued")
        chat = self.rpc("claim", worker="laptop", agent="codex", tags="", slots="1",
                        interactive="0", chats="1")[0]
        self.assertEqual((chat["policy"], chat["model"]), ("chat", "gpt-test"))
        self.assertEqual(self.show()["interactive"], "1")
        self.orc("close", 1)
        self.assertEqual(self.show()["status"], "stopping")

    def test_chat_machine_and_queue(self):
        self.rpc("claim", worker="laptop", agent="claude", tags="", slots="1",
                 interactive="0", chats="1")
        self.orc("chat", "--machine", "laptop")
        self.assertEqual(self.rpc("claim", worker="oracle", agent="claude", tags="", slots="1",
                                  interactive="0", chats="1"), [])
        self.assertEqual(self.show()["tags"], "@laptop")
        self.orc("close", 1)
        self.assertEqual(self.show()["status"], "stopped")
        self.orc("run", "test")
        self.orc("close", 2, ok=False)
        self.assertEqual(self.show(2)["status"], "queued")

    def test_chats_and_jobs_do_not_take_each_others_slots(self):
        node = dict(worker="node", agent="claude", tags="", slots="1", interactive="0", chats="1")
        for op in ("chat", "run", "run", "chat"):
            self.orc(op, "--agent", "claude", *(["work"] if op == "run" else []))
        self.assertEqual([self.rpc("claim", **node)[0]["id"] for _ in range(3)], ["1", "2", "4"])
        self.assertEqual(self.rpc("claim", **node), [])
        self.assertEqual(self.show(3)["status"], "queued")
        self.assertEqual((self.orc("workers")[0]["busy"], self.orc("workers")[0]["state"]), ("1", "full"))

    def test_a_worker_without_a_machine_slot_offers_only_chats(self):
        node = dict(worker="node", agent="claude", tags="", slots="2", interactive="0")
        self.orc("run", "work", "--agent", "claude")
        self.orc("chat")
        self.assertEqual(self.rpc("claim", **node, jobs="0"), [])
        self.assertEqual(self.rpc("claim", **node, jobs="0", chats="1")[0]["id"], "2")

    def test_default_agent_is_one_that_is_here(self):
        for i, (offered, chosen) in enumerate((("codex", "codex"), ("claude", "claude"), ("default", "default")), 1):
            self.rpc("claim", worker="laptop-" + offered, agent=offered, tags="", slots="1", interactive="0")
            self.orc("run", "work")
            self.assertEqual(self.show(i)["agent"], chosen)

    def test_one_worker_replaces_one_for_each_agent(self):
        claim = lambda worker, agent: self.rpc("claim", worker=worker, agent=agent, tags="", slots="1", interactive="0")
        for agent in ("claude", "codex", "opencode"):
            claim("laptop-" + agent, agent)
        claim("other-claude", "claude")
        claim("laptop", "claude,codex")
        self.assertEqual([w["name"] for w in self.orc("workers")], ["laptop", "laptop-opencode", "other-claude"])

    def test_a_worker_asks_over_one_connection(self):
        """Whatever its number of slots. A job started later runs at once."""
        fake = self.home.parent / "tools"
        fake.mkdir()
        (fake / "ssh").write_text(f'#!/bin/bash\necho x >> "{fake}/calls"\nwhile [[ $1 != serve ]]; do shift; done\nexec {Orc} "$@"\n')
        (fake / "ssh").chmod(0o755)
        env = dict(self.env, PATH=f"{fake}:{self.env['PATH']}")
        worker = subprocess.Popen([Orc, "worker", "--connect", "host", "--project", "demo", "--name", "node", "--concurrency", "4",
                                   "--", "sleep", "30"], env=env, cwd=self.repo)
        self.addCleanup(lambda: (worker.terminate(), worker.wait(20)))
        self.until(lambda: self.orc("workers"))
        time.sleep(4.5)
        self.assertEqual((fake / "calls").read_text(), "x\n")
        for _ in range(3):
            self.orc("assign", "x")
        start = time.monotonic()
        self.until(lambda: all(j["status"] == "running" for j in self.orc("list")))
        self.assertLess(time.monotonic() - start, 3)

    def test_short_commands_share_a_connection(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:  # a short path, as in a real home
            d = Path(folder)
            (d / "ssh").write_text(f'#!/bin/bash\necho "$*" >> {d}/calls\nwhile [[ $1 != serve ]]; do shift; done\n'
                                   f'ORC_HOME="{self.home}" exec {Orc} "$@"\n')
            (d / "ssh").chmod(0o755)
            env = dict(self.env, PATH=f"{d}:{self.env['PATH']}", ORC_HOME=str(d / "h"))
            def shared(*args, **more):
                (d / "calls").unlink(missing_ok=True)
                r = subprocess.run([Orc, *args], env=env | more, cwd=self.repo, capture_output=True)
                self.assertEqual((r.returncode, r.stderr), (0, b""))
                return [f"-oControlPath={d}/h/ssh-%C" in call for call in (d / "calls").read_text().splitlines()]
            there = ("--connect", "host", "--project", "demo")
            self.assertEqual(shared("list", *there), [True])
            self.assertEqual(shared("list", *there, ORC_HOME=str(d / ("long" * 20))), [False])  # too long for a socket
            self.assertEqual(shared("worker", *there, "--once", "--", "true"), [False])

    def test_projects_can_have_workers_with_the_same_name(self):
        import sqlite3
        node = dict(worker="laptop", agent="claude", tags="", slots="1", interactive="0")
        with sqlite3.connect(self.home / "orc.sqlite3") as db:  # as an older orc made it
            db.executescript("""DROP TABLE workers; CREATE TABLE workers(name TEXT PRIMARY KEY, project TEXT, agent TEXT,
                tags TEXT, slots INTEGER, host TEXT, interactive INTEGER, seen INTEGER);
                INSERT INTO workers VALUES('away','demo','codex','',1,'',0,1);""")
        db.close()
        self.rpc("init", project="other")
        self.orc("run", "work", "--agent", "claude")
        self.assertEqual(self.rpc("claim", **node)[0]["id"], "1")
        self.assertEqual(self.rpc("claim", **node, project="other"), [])
        self.assertEqual([(w["name"], w["busy"]) for w in self.orc("workers")], [("away", "0"), ("laptop", "1")])
        self.assertEqual([(w["name"], w["busy"]) for w in self.orc("workers", "--project", "other")], [("laptop", "0")])

    def test_chat_capability_does_not_change_headless_jobs(self):
        self.orc("run", "ordinary", "--agent", "claude")
        self.worker("import os; assert os.environ['ORC_CHAT']=='0'", "--agent", "claude", "--chats")
        self.assertEqual(self.show()["status"], "completed")
        self.assertEqual(self.show()["interactive"], "0")

    def test_concurrent_bootstrap(self):
        import sqlite3, threading
        for i in range(8):
            self.home = self.repo.parent / f"fresh-{i}"
            self.env["ORC_HOME"] = str(self.home)
            workers = [subprocess.Popen([Orc, "serve"], env=self.env, cwd=self.repo,
                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for _ in range(8)]
            barrier = threading.Barrier(8)
            def init(p):
                barrier.wait(timeout=10)
                return json.loads(p.communicate('{"v":"1","op":"init","project":"demo"}\n',timeout=20)[0])
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                results = list(pool.map(init, workers))
            self.assertEqual(results, [[{"project":"demo"}]]*8)
            self.orc("assign","test")
            self.assertEqual(self.orc("events",1)[0]["kind"], "queued")
            with sqlite3.connect(self.home/"orc.sqlite3") as db:
                self.assertEqual(db.execute("pragma user_version").fetchone(),(3,))
                self.assertEqual(db.execute("pragma integrity_check").fetchone(),("ok",))

    def test_machine_with_several_agents(self):
        opts = ("--name","desk","--agent","claude,codex")
        self.worker("pass", *opts)
        for i, agent in enumerate(("claude", "codex"),1):
            self.orc("assign","job","--agent",agent,"--machine","desk")
            self.worker("pass", *opts)
            self.assertEqual(self.show(i)["status"], "completed")
        self.orc("assign","job","--agent","opencode","--machine","desk",ok=False)

    def test_context_health_and_idempotent_assignment(self):
        self.assertEqual(self.orc("context")[0]["coordinator"], "local")
        self.assertEqual(self.orc("doctor")[0]["integrity"], "ok")
        self.assertEqual(self.orc("status")[0]["build_match"], "yes")
        args = ("assign", "--request-id", "one", "job")
        self.orc(*args)
        self.assertEqual(self.orc(*args)[0]["replayed"], "1")
        self.orc("assign", "--request-id", "one", "different", ok=False)
        self.assertEqual(len(self.orc("list")), 1)
        self.worker("print(123)")
        self.assertEqual([e["kind"] for e in self.orc("events",1)],
                         ["queued","running","completed"])
        self.assertEqual(self.orc("workers")[0]["free"], "1")

    def test_provider_error_and_pinned_route(self):
        self.orc("assign", "run")
        self.worker("print('429 Too Many Requests');raise SystemExit(1)")
        self.assertIn("rate limit",self.show()["detail"])
        self.orc("assign","next")
        self.worker("print('not yet')")
        self.assertEqual(self.show(2)["status"], "queued")
        self.assertEqual(self.orc("workers")[0]["state"], "provider backoff")
        self.orc("assign","other","--agent","other")
        self.worker("print('healthy')", "--agent","default,other")
        self.assertEqual(self.show(3)["status"], "completed")
        import sqlite3
        with sqlite3.connect(self.home/"orc.sqlite3") as con:
            con.execute("UPDATE runs SET finished=finished-61")
        self.worker("print('available')")
        self.assertEqual(self.show(2)["status"], "completed")
        routes = self.home/"routes"
        routes.mkdir()
        (routes/"demo").write_text("oracle-demo")
        self.assertEqual(self.orc("context")[0]["coordinator"], "oracle-demo")
        self.assertEqual(self.orc("--local","context")[0]["coordinator"], "local")

    def test_a_usage_limit_holds_the_queue_until_it_ends(self):
        end = int(time.time()) + 7200
        script = Path(__file__).resolve().parents[1] / "scripts/agent-log.py"
        opts = ("--agent", "claude,codex", "--chats")
        def job(agent, *events):
            self.orc("run", "work", "--agent", agent)
            lines = "\n".join(map(json.dumps, events))
            self.worker(f"import subprocess;subprocess.run(['python3',{str(script)!r},'../memo','../resume'],"
                        f"input={lines!r},text=True);raise SystemExit({bool(events)})", *opts)
        limit = dict(type="rate_limit_event", rate_limit_info=dict(status="allowed", resetsAt=1))
        job("claude", limit, dict(limit, rate_limit_info=dict(status="rejected", resetsAt=end)),
            dict(type="result", is_error=True, result="You've hit your session limit · resets 3:45pm"))
        until = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(end))
        self.assertIn(f"provider usage limit, held until {until}: You've hit your session limit · resets 3:45pm", self.show()["detail"])
        job("codex", dict(type="turn.failed", error=dict(message="You've hit your usage limit. Try again in 3 days 2 hours.")))
        until = time.strftime("held until %Y-%m-%d %H", time.gmtime(time.time() + 74 * 3600))
        self.assertIn(until, self.show(2)["detail"])
        job("claude")
        self.assertEqual((self.show(3)["status"], self.orc("workers")[0]["deferred_agents"]), ("queued", "claude,codex"))
        self.orc("chat")  # to log in or look
        self.worker("pass", *opts)
        self.assertEqual((self.show(3)["status"], self.show(4)["status"]), ("queued", "completed"))
        self.orc("retry", 1)  # a person says that it works again
        self.worker("pass", *opts)
        self.assertEqual((self.show(1)["status"], self.show(3)["status"]), ("completed", "queued"))
        self.worker("pass", *opts)
        self.assertEqual(self.show(3)["status"], "completed")
        self.orc("run", "later", "--agent", "codex")
        self.worker("pass", *opts)
        self.assertEqual(self.show(5)["status"], "queued")
        import sqlite3
        with sqlite3.connect(self.home/"orc.sqlite3") as con:
            con.execute("UPDATE runs SET detail=replace(detail,'held until 2','held until 1')")
        self.worker("pass", *opts)
        self.assertEqual(self.show(5)["status"], "completed")

    def test_reply_to_a_job_that_ended_starts_another(self):
        self.orc("run", "The task", "--agent", "claude", "--model", "opus", "--requires", "gpu")
        self.assertEqual(self.orc("reply", 1, "note")[0]["reply"], "noted")
        code = "import os,subprocess;open('made','w').write('one');subprocess.check_call([os.environ['ORC_BIN'],'memo','é'*9000])"
        self.worker(code, "--agent", "claude", "--tags", "gpu")
        self.orc("reply", 1, " ", ok=False)
        made = self.orc("reply", 1, "Now add a test")[0]
        first, job = self.show(1), self.show(2)
        self.assertEqual((made["id"], made["reply"], made["from"]), ("2", "started", first["branch"]))
        self.assertEqual([job[k] for k in ("agent", "model", "tags", "base", "status")],
                         ["claude", "opus", "gpu", self.git("rev-parse", first["branch"]), "queued"])
        self.assertTrue(job["prompt"].startswith("Now add a test\n\n---\nThis continues earlier job 1. Its changes are already"))
        self.assertTrue(job["prompt"].endswith("The earlier task:\nThe task\n\nThe earlier report:\n" + "é" * 8000))
        # Nothing new to start from: merged, never started, or no branch here.
        self.orc("stop", 2)
        self.git("merge", "-q", first["branch"])
        for n in (1, 2):
            self.assertEqual(self.orc("reply", n, "again")[0]["from"], "")
            self.assertEqual(self.orc("list")[0]["base"], self.git("rev-parse", "HEAD"))
        self.assertEqual(self.show(1)["status"], "review")

    def test_failed_commit_reports_stderr(self):
        self.git("config", "user.name", "")
        self.orc("assign", "bad identity")
        self.worker("open('result','w').write('work')")
        task = self.show()
        self.assertEqual(task["status"], "failed")
        self.assertIn("prepare commit", task["detail"])
        self.assertIn("fatal:", task["detail"])

    def test_job_environment(self):
        self.env.update(AWS_SECRET_ACCESS_KEY="private", GITHUB_TOKEN="private", SSH_AUTH_SOCK="/sock")
        self.orc("assign", "check env")
        self.worker("import os;assert not {'GITHUB_TOKEN','AWS_SECRET_ACCESS_KEY','SSH_AUTH_SOCK'} & os.environ.keys()")
        self.assertEqual(self.show()["status"], "completed")

    def test_log_credential_boundary(self):
        self.orc("assign", "redact")
        self.worker("import os;print('x'*131070+os.environ['ORC_MAIL'])")
        self.assertEqual(self.run_cmd(Orc,"logs","1"), "x"*131070+"*"*50+"\n")

    def test_machine_limit_and_gpu_reservation(self):
        self.orc("assign", "first", "--requires", "gpu")
        self.orc("assign", "second", "--requires", "cuda")
        self.orc("assign", "cpu")
        held = "import time,pathlib,os;f=pathlib.Path(os.environ['ORC_HOME'])/'go'\nwhile not f.exists():time.sleep(.02)"
        flags = ("--tags", "gpu,cuda", "--gpu-slots", "1", "--machine-slots", "2")
        one = self.start_worker(held, "--name", "one", *flags)
        self.until(lambda: self.show(1)["status"]=="running")
        two = self.start_worker(held, "--name", "two", *flags)
        self.until(lambda: self.show(3)["status"]=="running")
        self.assertEqual(self.show(2)["status"], "queued")
        self.orc("assign", "extra")
        self.worker("print(1)", "--name", "three", *flags)
        self.assertEqual(self.show(4)["status"], "queued")
        (self.home/"go").touch()
        self.assertEqual(one.wait(8),0)
        self.assertEqual(two.wait(8),0)
        self.worker("print(2)", "--name", "three", *flags)
        self.assertEqual(self.show(2)["status"], "completed")

    def test_resource_floor(self):
        self.env["ORC_MIN_FREE_MIB"] = "2147483647"
        self.orc("assign", "wait")
        self.worker("raise AssertionError()")
        self.assertEqual(self.show()["status"], "queued")

    def test_idle_claim_during_write(self):
        import sqlite3
        registration = dict(worker="idle",agent="default",interactive="0",slots="3")
        self.assertEqual(self.rpc("claim",**registration),[])
        with sqlite3.connect(self.home/"orc.sqlite3") as con:
            con.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.rpc("claim",**registration),[])

    def test_log_budget(self):
        self.orc("assign","write")
        self.worker("import sys;sys.stdout.write('A'*300000)", "--log-bytes", "4096")
        self.assertEqual(self.show()["status"],"completed")
        content = self.run_cmd(Orc,"logs","1")
        self.assertEqual(content.count("A"),4096)
        self.assertIn("truncated", content)
        self.assertEqual((self.home/"runs"/self.show()["session"]/"output").read_text(),content)

    def test_prompt_boundaries(self):
        prompt = "--help\n雪  ' --flag"
        for i, (agent, args) in enumerate([("codex",["--","{prompt}"]),("claude",["--","{prompt}"]),
                                            ("opencode",["mini","--prompt={prompt}"])],1):
            self.orc("assign","--agent",agent,"--",prompt)
            self.run_cmd(Orc,"worker","--once","--agent",agent,"--",PY,"-c",
                         "import json,sys;print(json.dumps(sys.argv[1:]))",*args)
            self.assertEqual(json.loads(self.run_cmd(Orc,"logs",str(i))),
                             [s.replace("{prompt}",prompt) for s in args])

    def test_archive_and_prune(self):
        import sqlite3
        script = str(Path(__file__).resolve().parents[1]/"scripts"/"maintenance.py")
        self.env["ORC_BIN"] = Orc
        for i in range(2):
            self.orc("assign","job")
            self.worker("print('done')")
        trees = [self.home/"runs"/self.show(i)["session"]/"work" for i in (1,2)]
        (trees[1]/"unsaved").write_text("keep")
        with sqlite3.connect(self.home/"orc.sqlite3") as con:
            con.execute("UPDATE runs SET finished=1")
        report = json.loads(self.run_cmd(PY,script,"storage"))
        self.assertEqual(report["runs"][0]["output_bytes"],5)
        extra = trees[1].parent/"output"
        extra.write_text("retain local differences")
        self.run_cmd(PY, script, "gc", "--worktrees","--outputs")
        self.assertTrue((trees[0].parent/"output").exists())
        self.assertTrue(trees[0].exists())
        backup = self.home.parent/"old"
        self.run_cmd(PY, script, "gc", "--worktrees", "--outputs", "--archive", backup)
        self.assertFalse((trees[0].parent/"output").exists())
        self.assertTrue(extra.exists())
        self.assertTrue(backup.exists())
        self.assertFalse(trees[0].exists())
        self.assertEqual((trees[1]/"unsaved").read_text(), "keep")
        self.assertEqual(self.run_cmd(Orc,"logs","1"), "")
        with sqlite3.connect(backup) as con:
            self.assertEqual(con.execute("select count(*) from logs").fetchone()[0],2)

    def test_cursor_history(self):
        import sqlite3
        with sqlite3.connect(self.home/"orc.sqlite3") as db:
            db.executemany("INSERT INTO tasks(project,prompt,agent,tags,base,status,memo) VALUES('demo','job','default','','',?,'memo')",
                           [(s,) for s in ("completed","review","blocked")]*17)
            db.executemany("INSERT INTO messages(task,sender,body) VALUES(1,'human',?)", [(str(i),) for i in range(51)])
        self.assertEqual([int(t["id"]) for t in self.orc("list","--limit",25)],list(range(51,26,-1)))
        expected = [i for start in (51,50,49) for i in range(start,0,-3)]
        self.assertEqual([int(t["id"]) for t in self.orc("inbox")],expected)
        self.assertEqual([int(t["id"]) for t in self.orc("inbox","--limit",35)],expected[:35])
        self.assertEqual([int(t["body"]) for t in self.orc("thread",1,"--limit",26)],list(range(25,51)))
        self.assertEqual(len(self.orc("thread",1)),51)
        self.orc("list","--limit",0,ok=False)

    def test_migrate_old_hex_logs(self):
        import sqlite3
        self.orc("assign", "saved")
        self.worker("print('result')")
        with sqlite3.connect(self.home/"orc.sqlite3") as db:
            db.executescript("""
                DROP TRIGGER created_task;
                DROP TRIGGER changed_task;
                DROP TRIGGER changed_base;
                DROP TABLE requests;
                DROP TABLE events;
                ALTER TABLE tasks DROP COLUMN policy;
                ALTER TABLE tasks DROP COLUMN submitted;
                ALTER TABLE runs DROP COLUMN actual_base;
                UPDATE logs SET chunk=lower(hex(chunk));
                PRAGMA user_version=2;
            """)
        self.assertEqual(self.run_cmd(Orc,"logs","1").strip(), "result")
        self.assertEqual(self.run_cmd(Orc,"logs","1","--tail","3").strip(), "lt")
        self.assertEqual(self.orc("doctor")[0]["schema"], "3")

    def test_backup_restore(self):
        script = str(Path(__file__).resolve().parents[1]/"scripts"/"maintenance.py")
        self.orc("assign", "saved")
        self.worker("print('result')")
        archive = self.home.parent / "backup"
        recovered = self.home.parent / "recovered"
        self.run_cmd(PY, script, "backup", archive)
        self.run_cmd(PY, script, "backup", archive, ok=False)
        self.run_cmd(PY, script, "--home", recovered, "restore", archive)
        self.env["ORC_HOME"] = str(recovered)
        self.assertEqual(self.show()["prompt"], "saved")
        self.assertEqual(self.run_cmd(Orc,"logs","1").strip(), "result")

    def test_job_deadline(self):
        self.orc("assign", "timeout")
        self.worker("import time; time.sleep(20)", "--timeout", "1")
        self.assertEqual(self.show()["status"], "failed")
        self.assertIn("timeout", self.show()["detail"])

    def test_deadline_during_checkout(self):
        hook = self.repo / ".git/hooks/post-checkout"
        hook.write_text("#!/bin/sh\nsleep 30\n")
        hook.chmod(0o700)
        self.orc("assign", "hang")
        start = time.monotonic()
        self.worker("print('unreachable')", "--timeout", "1")
        self.assertLess(time.monotonic()-start, 6)
        self.assertIn("timeout", self.show()["detail"])
        self.assertEqual(self.show()["status"], "failed")

    def test_checkout_hold(self):
        hook = self.repo / ".git/hooks/post-checkout"
        hook.write_text(
            '#!/bin/sh\ntouch "$ORC_HOME/checkout"\nwhile test ! -e "$ORC_HOME/go"; do sleep .05; done\n'
        )
        hook.chmod(0o700)
        self.orc("assign", "hold")
        p = self.start_worker("print('started')")
        self.until(lambda: (self.home / "checkout").exists())
        self.orc("block", 1, "hold checkout")
        (self.home / "go").touch()
        time.sleep(1.4)
        self.assertFalse(
            (self.home / "runs" / self.show()["session"] / "output").exists()
        )
        self.orc("resume", 1, "go")
        self.assertEqual(p.wait(6), 0)
        self.assertEqual(self.show()["status"], "completed")

    def test_wal_snapshot(self):
        import sqlite3

        self.orc("assign", "one")
        with sqlite3.connect(self.home / "orc.sqlite3") as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE tasks SET prompt='uncommitted'")
            self.assertEqual(self.show()["prompt"], "one")
        self.assertEqual(self.show()["prompt"], "uncommitted")

    def test_inbox_roles(self):
        for _ in range(3):
            self.orc("assign", "x")
        j = self.rpc(
            "claim", worker="node", agent="default", slots="1", interactive="0"
        )
        self.orc("block", 1, "human hold")
        for token in (j[0]["mail"], j[0]["token"]):
            for op in (
                "memo",
                "resume",
                "block",
                "assign",
                "send",
                "retry",
                "stop",
                "resolve",
            ):
                self.assertIn(
                    "error",
                    self.rpc(op, worker="node", token=token, id="1", body="bypass"),
                )
        self.worker("open('result','w').write('yes')", "--auto-merge")
        self.assertIn("no check", self.show(2)["detail"])
        self.worker("print(1)")
        self.assertEqual([r["id"] for r in self.orc("inbox")], ["1", "2", "3"])
        self.assertEqual(self.show()["memo"], "human hold")
        self.orc("resolve", 2, "reviewed")
        self.assertEqual(self.show(2)["memo"], "reviewed")
        self.orc(
            "worker",
            "--auto-merge",
            "--connect",
            "node",
            "--mailbox",
            "mail",
            "--once",
            "--",
            "true",
            ok=False,
        )

    def test_merge_fence(self):
        import sqlite3

        for n in (1, 2):
            self.orc("assign", "edit")
            p = self.start_worker(
                "open('result','w').write('test')",
                "--auto-merge",
                "--check",
                PY,
                "--check-arg",
                "-c",
                "--check-arg",
                "import time;print('checking',flush=True);time.sleep(.7)",
            )
            self.until(
                lambda n=n: (
                    self.show(n)["session"]
                    and (
                        self.home / "runs" / self.show(n)["session"] / "check"
                    ).exists()
                )
            )
            if n == 1:
                self.orc("stop", n)
            else:
                # Orc gave up on the job and a retry replaced it. The old one must not merge.
                with sqlite3.connect(self.home / "orc.sqlite3") as db:
                    db.execute("UPDATE runs SET expires=0 WHERE status='running'")
                    db.commit()
                    db.execute("UPDATE runs SET status='lost' WHERE status='running'")
                    db.execute("UPDATE tasks SET status='queued',current=NULL WHERE id=2")
            p.wait(8)
            self.assertEqual(self.show(n)["status"], "stopped" if n == 1 else "queued")
            self.assertFalse((self.repo / "result").exists())

    def test_lost_paused(self):
        import sqlite3

        self.orc("assign", "wait")
        p = self.start_worker("import os,time;print(os.getpid());time.sleep(40)")
        self.until(lambda: self.show()["run"] and self.run_cmd(Orc, "logs", "1").strip())
        pid = int(self.run_cmd(Orc, "logs", "1"))
        self.orc("block", 1, "question")
        self.until(lambda: Path(f"/proc/{pid}/stat").read_text().split()[2] == "T")
        with sqlite3.connect(self.home / "orc.sqlite3") as db:
            db.execute("UPDATE runs SET expires=0")
        # The worker reports back and the question is open again. Nothing ran meanwhile.
        self.until(lambda: [e["kind"] for e in self.orc("events", 1)][-2:] == ["lost", "blocked"])
        self.assertEqual(self.show()["memo"], "question")
        self.assertEqual(Path(f"/proc/{pid}/stat").read_text().split()[2], "T")
        self.orc("resume", 1, "go on")
        self.until(lambda: Path(f"/proc/{pid}/stat").read_text().split()[2] != "T")
        self.orc("stop", 1)
        p.wait(6)
        self.assertEqual(self.show()["status"], "stopped")
        self.assertFalse(Path(f"/proc/{pid}").exists())

    def transport(self, code):
        fake = self.home / "ssh"
        fake.write_text(
            "#!/usr/bin/python3\nimport sys,os,json,time,subprocess\nfrom pathlib import Path\nd=Path(os.environ['ORC_HOME'])\nwith (d/'connections').open('a') as f:print(os.getpid(),file=f)\n"
            + code
        )
        fake.chmod(0o700)
        self.env.update(PATH=str(self.home) + ":" + self.env["PATH"], TEST_BIN=Orc)
        stub = self.home / "ssh"
        stub.write_text(stub.read_text().replace("os.environ['TEST_BIN']", repr(Orc)))
        return ["--name", "node", "--connect", "fake", "--mailbox", "mail"]

    def test_bad_stream_reconnect(self):
        opts = self.transport("""if not (d/'bad').exists():
    (d/'bad').touch()
    sys.stdin.readline()
    print("not JSON",flush=True)
    for line in sys.stdin:print("[]",flush=True)
else:os.execl(os.environ["TEST_BIN"],"orc","serve","--worker","node","--project","demo")
""")
        self.orc("assign", "one")
        p = subprocess.Popen(
            [Orc, "worker", *opts, "--", "true"], cwd=self.repo, env=self.env
        )
        try:
            self.until(lambda: self.show()["status"] == "completed")
        finally:
            p.terminate()
            p.wait(6)
        self.assertEqual(len(self.orc("runs", 1)), 1)
        self.assertEqual(len((self.home / "connections").read_text().splitlines()), 3)  # two to ask, one for the job

    def test_upload_disconnect(self):
        opts = self.transport("""for line in sys.stdin:
    req=json.loads(line)
    result=subprocess.check_output([os.environ['TEST_BIN'],'serve','--worker','node','--project','demo'],input=line,text=True)
    if req.get('chunk'):
        first=not (d/'sent').exists()
        with (d/'sent').open('a') as f: print(req['offset'],file=f)
        if first: break
    print(result,end='',flush=True)
""")
        self.orc("assign", "one")
        self.run_cmd(Orc, "worker", "--once", *opts, "--", "echo", "once")
        self.assertEqual((self.home / "sent").read_text().splitlines(), ["0", "0"])
        self.assertEqual(self.run_cmd(Orc, "logs", "1"), "once\n")

    def test_timeout(self):
        opts = self.transport("sys.stdin.readline()\ntime.sleep(60)")
        start = time.monotonic()
        self.orc("worker", "--once", *opts, "--", "true", ok=False)
        self.assertTrue(24 <= time.monotonic() - start < 32)
        pid = (self.home / "connections").read_text().strip()
        self.assertFalse(Path("/proc", pid).exists())

    def test_slow_transport_slots(self):
        opts = self.transport("""alias=sys.argv[sys.argv.index('.local/bin/orc')-1]
os.environ.pop("ORC_MAIL",None)
role=['--worker','node'] if alias=='fake' else ['--mailbox']
p=subprocess.Popen([os.environ['TEST_BIN'],'serve',*role,'--project','demo'],stdin=subprocess.PIPE,stdout=subprocess.PIPE)
for line in sys.stdin.buffer:
    p.stdin.write(line)
    p.stdin.flush()
    result=p.stdout.readline()
    time.sleep(.025)
    sys.stdout.buffer.write(result[:1]);sys.stdout.buffer.flush()
    time.sleep(.01)
    sys.stdout.buffer.write(result[1:]);sys.stdout.buffer.flush()
p.stdin.close()
p.wait()
""")
        for _ in range(2):
            self.orc("assign", "one")
        self.worker(
            """import os,subprocess,sys
h=os.environ['ORC_BIN']
subprocess.check_call([h,'memo',os.environ['ORC_ID']],stdout=subprocess.DEVNULL)
sys.stdout.write(os.environ['ORC_ID']*524288)
""",
            *opts,
            "--concurrency",
            "2",
        )
        for n in ("1", "2"):
            self.assertEqual(self.show(n)["memo"], n)
            self.assertEqual(self.run_cmd(Orc, "logs", n), n * 524288)
        pids = (self.home / "connections").read_text().splitlines()
        self.assertEqual(len(pids), 5)  # one asks for work, and each job has one and its monitor another
        for pid in pids:
            self.assertFalse(Path("/proc", pid).exists())

    def test_disconnect(self):
        import shlex

        self.orc("assign", "wait")
        fake = self.home / "ssh"
        # Simulate losing a response after the server committed the claim.
        fake.write_text(
            "#!/bin/sh\nIFS= read -r line\n"
            + shlex.quote(Orc)
            + " serve --worker node --project demo >/dev/null <<EOF\n$line\nEOF\nexit 255\n"
        )
        fake.chmod(0o700)
        self.env["PATH"] = str(self.home) + ":" + self.env["PATH"]
        self.orc(
            "worker",
            "--once",
            "--name",
            "node",
            "--connect",
            "fake",
            "--mailbox",
            "mail",
            "--",
            "true",
            ok=False,
        )
        self.assertEqual(self.show()["status"], "running")
        self.worker("exit(0)")
        self.assertEqual(len(self.orc("runs", 1)), 1)
        self.orc("retry", 1, ok=False)

    def test_missing_base(self):
        self.rpc("assign", prompt="missing", base="f" * 40, agent="default", tags="")
        self.worker("exit(0)")
        self.assertEqual(self.show()["status"], "failed")
        self.assertIn("missing base", self.show()["detail"])

    def test_malformed(self):
        lines = [
            "{}",
            "not json",
            '{"v":"1","v":"1"}',
            "[]",
            '{"v":"1","project":"demo","op":"list\\u0000"}',
        ]
        result = self.run_cmd(Orc, "serve", stdin="\n".join(lines) + "\n")
        self.assertEqual(len(result.splitlines()), len(lines))
        for line in result.splitlines():
            self.assertIn("error", json.loads(line))

    def test_private(self):
        self.orc("assign", "shared")
        self.orc("assign", "hidden", "--private")
        self.orc("init", "--project", "second")
        self.orc("assign", "other")
        self.orc("memo", 3, "other memo")
        self.orc("init", "--project", "demo")
        job = self.rpc(
            "claim", worker="x", tags="", agent="default", slots="1", interactive="0"
        )[0]
        token = job["mail"]
        self.assertEqual(len(self.rpc("list", token=token)), 1)
        for id in ("2", "3"):
            for op in ("show", "reply", "memo", "thread"):
                self.assertIn("error", self.rpc(op, id=id, body="x", token=token))
        self.assertIn("error", self.rpc("list", token=token, project="second"))
        self.assertIn("error", self.rpc("inbox", token=token, all="1"))
        self.assertEqual(len(self.orc("inbox", "--all")), 1)
        self.assertEqual(self.orc("inbox"), [])

    def test_integration_guards(self):
        (self.repo / "mine").write_text("unrelated")
        self.orc("assign", "change")
        self.worker("open('x','w').write('new')", "--auto-merge", "--check", "true")
        self.assertIn("target dirty", self.show()["detail"])
        self.assertEqual(self.git("status", "--short"), "?? mine")
        (self.repo / "mine").unlink()
        self.orc("assign", "change")
        self.worker(
            "open('x','w').write('new')",
            "--auto-merge",
            "--check",
            PY,
            "--check-arg",
            "-c",
            "--check-arg",
            "open('x','w').write('different')",
        )
        self.assertIn("candidate changed", self.show(2)["detail"])
        self.assertFalse((self.repo / "x").exists())

    def test_paging(self):
        self.orc("assign", "one")
        for i in range(40):
            self.orc("send", 1, str(i))
        self.assertEqual(
            [int(r["body"]) for r in self.orc("thread", 1)], list(range(40))
        )

    @unittest.skipUnless(
        os.getenv("ORC_TEST_SSHD"), "set ORC_TEST_SSHD to an absolute sshd path"
    )
    def test_ssh(self):

        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            self.git("clone", str(self.repo), str(d / "clone"))
            self.git("-C", str(d / "clone"), "config", "orc.project", "demo")
            self.ssh_config(d)
            self.orc("assign", "gpu", "--requires", "gpu")
            self.orc("assign", "cpu")
            self.worker("print(42)")
            self.assertEqual(self.show(2)["status"], "completed")
            self.assertEqual(self.show()["status"], "queued")
            self.repo = d / "clone"
            self.env.update(
                PATH=str(d) + ":" + self.env["PATH"], ORC_HOME=str(d / "worker")
            )
            self.worker(
                """import os,subprocess
print('remote')
subprocess.check_call([os.environ['ORC_BIN'],'memo','results'])
""",
                "--connect",
                "node",
                "--mailbox",
                "mail",
                "--name",
                "node",
                "--tags",
                "gpu",
            )
            self.env["ORC_HOME"] = str(self.home)
            self.assertEqual(self.show()["memo"], "results")
            self.assertEqual(self.show()["status"], "completed")
            self.assertIn("remote", self.run_cmd(Orc, "logs", "1"))

    def start_worker(self, code, *opts):
        p = subprocess.Popen(
            [Orc, "worker", "--once", *opts, "--", PY, "-uc", code],
            env=self.env,
            cwd=self.repo,
        )

        def cleanup():
            if p.poll() is None:
                p.terminate()
                p.wait(8)

        self.addCleanup(cleanup)
        return p

    def until(self, pre):
        for _ in range(120):
            if pre():
                return
            time.sleep(0.05)
        self.fail(self.orc("list"))

    def test_block_and_shutdown(self):
        self.orc("assign", "wait", "--private")
        p = self.start_worker("""import subprocess as s,os,time
orc=os.environ['ORC_BIN']
assert s.run([orc,'list']).returncode
s.check_call([orc,'block','proceed?'])
while b'yes' not in s.check_output([orc,'thread']):time.sleep(.05)
s.check_call([orc,'memo','resumed'])
time.sleep(60)""")
        self.until(lambda: self.show()["status"] == "blocked")
        self.orc("retry", 1, ok=False)
        self.orc("send", 1, "yes")
        self.assertEqual(self.show()["status"], "blocked")
        self.orc("resume", 1, "approved")
        self.until(lambda: self.show()["memo"] == "resumed")
        p.terminate()
        self.assertEqual(p.wait(6), 0)
        self.assertEqual(self.show()["status"], "stopped")
        self.assertEqual(self.show()["memo"], "resumed")

    def test_human_pause_stops_uncooperative_program(self):
        import sqlite3

        for op, opts in (("run", ()), ("chat", ("--chats",))):
            with self.subTest(op=op):
                n = self.orc(op, *(["timer"] if op == "run" else []), "--agent", "claude")[0]["id"]
                worker = self.start_worker(
                    """import os,time,signal
signal.signal(signal.SIGHUP,signal.SIG_IGN)
open("../pid","w").write(str(os.getpid()))
with open("progress","ab",buffering=0) as f:
 while True:
    f.write(b".")
    time.sleep(.03)
""",
                    "--agent",
                    "claude",
                    *opts,
                )
                self.until(lambda n=n: self.show(n)["run"])
                label = self.show(n)["session"]
                progress = self.home / "runs" / label / "work" / "progress"
                self.until(progress.exists)
                pid = int((progress.parent.parent / "pid").read_text())
                stat = Path(f"/proc/{pid}/stat")

                def stopped(stat=stat):
                    return stat.read_text().split()[2] == "T"

                def expiry(n=n):
                    with sqlite3.connect(self.home / "orc.sqlite3") as db:
                        return db.execute(
                            "SELECT expires FROM runs WHERE task=?", (n,)
                        ).fetchone()[0]

                for step in range(3):
                    self.orc("block", n, "wait for me")
                    self.until(stopped)
                    if step == 2:
                        break
                    before = progress.stat().st_size
                    end = expiry()
                    self.orc("send", n, "unrelated comment")
                    self.until(lambda expiry=expiry, end=end: expiry() > end)
                    self.assertEqual(self.show(n)["status"], "blocked")
                    self.assertEqual(progress.stat().st_size, before)
                    self.orc("resume", n, "continue")
                    self.until(
                        lambda progress=progress, before=before: (
                            progress.stat().st_size > before
                        )
                    )
                    self.assertFalse(stopped())
                self.orc("stop", n)
                self.assertEqual(worker.wait(8), 0)
                self.assertEqual(self.show(n)["status"], "stopped")
                self.assertFalse(stat.exists())
                if opts:
                    self.run_cmd("tmux", "-L", label, "has-session", ok=False)

    def test_escalation_waits_for_explicit_decision(self):
        self.orc("assign", "wait")
        w = self.start_worker("""import os,subprocess
h=os.environ['ORC_BIN']
subprocess.check_call([h,'block','ready?'])
subprocess.check_call([h,'memo','after decision'])
""")
        self.until(lambda: self.show()["status"] == "blocked")
        self.orc("send", 1, "one question")
        time.sleep(1.4)
        self.assertIsNone(w.poll())
        self.assertEqual(self.orc("inbox")[0]["memo"], "ready?")
        self.orc("resume", 1, "continue")
        self.assertEqual(w.wait(8), 0)
        self.assertEqual(self.show()["memo"], "after decision")
        self.orc("resume", 1, "duplicate", ok=False)

    def test_retry_replaces_stale_memo(self):
        self.orc("assign", "retry")
        self.worker(
            "import os,subprocess;subprocess.check_call([os.environ['ORC_BIN'],'memo','old']);exit(1)"
        )
        self.orc("retry", 1)
        self.assertEqual(self.orc("inbox"), [])
        self.worker("print('new')")
        self.assertIn("exit 0", self.orc("inbox")[0]["memo"])
        self.assertEqual(self.orc("thread", 1)[0]["body"], "old")

    def test_blocked_retry_preserves_only_history(self):
        self.orc("assign", "needs a decision")
        self.orc("assign", "other")
        self.orc("memo", 2, "newer assignment")
        j = self.rpc(
            "claim", worker="x", tags="", agent="default", slots="1", interactive="0"
        )[0]
        self.rpc("block", token=j["mail"], body="continue?")
        self.assertEqual(self.orc("inbox")[0]["memo"], "continue?")
        self.assertIn("error", self.rpc("resume", token=j["mail"], body="yes"))
        self.rpc(
            "finish", token=j["token"], worker="x", status="completed", detail="exited"
        )
        self.assertEqual(self.show()["status"], "blocked")
        self.orc("resume", 1, "late", ok=False)
        self.orc("send", 1, "try again")
        self.orc("retry", 1)
        self.worker("print('done')")
        self.assertEqual(self.show()["status"], "completed")
        self.assertIn("exit 0", self.show()["memo"])
        self.assertEqual(
            [r["body"] for r in self.orc("thread", 1)], ["continue?", "try again"]
        )

    def test_reuse_worker_transport(self):
        import shlex

        self.orc("assign", "log")
        fake = self.home / "ssh"
        fake.write_text(
            '#!/bin/sh\necho start >> "$ORC_HOME/connections"\n'
            "exec " + shlex.quote(Orc) + " serve --worker node --project demo\n"
        )
        fake.chmod(0o700)
        self.env["PATH"] = str(self.home) + ":" + self.env["PATH"]
        self.worker(
            "print('x'*1048576)",
            "--connect",
            "fake",
            "--mailbox",
            "mail",
            "--name",
            "node",
        )
        self.assertEqual(self.show()["status"], "completed")
        self.assertEqual(self.run_cmd(Orc, "logs", "1"), "x" * 1048576 + "\n")
        self.assertLessEqual(
            len((self.home / "connections").read_text().splitlines()), 2
        )

    def test_overlap(self):
        for _ in range(2):
            self.orc("assign", "wait")
        p = self.start_worker(
            """import os,time,pathlib
d=pathlib.Path(os.environ["ORC_HOME"])
(d/("here"+os.environ["ORC_ID"])).touch()
for i in range(60):
 if len(list(d.glob("here*")))==2:break
 time.sleep(.05)
else:raise Exception("no overlap")
""",
            "--concurrency",
            "2",
        )
        self.assertEqual(p.wait(7), 0)
        self.assertEqual([r["status"] for r in self.orc("list")], ["completed"] * 2)

    def ssh_config(self, d):
        import shlex

        config = d / "server"
        config.write_text(
            f"HostKey {d}/host\nAuthorizedKeysFile {d}/keys\nStrictModes no\nPasswordAuthentication no\n"
        )
        client = d / "client"
        client.write_text(
            f"Host *\n ProxyCommand {os.environ['ORC_TEST_SSHD']} -i -e -f {config}\n UserKnownHostsFile {d}/known\n StrictHostKeyChecking accept-new\n IdentitiesOnly yes\n IdentityFile {d}/%h\n"
        )
        for k in ("host", "node", "mail", "terminal"):
            self.run_cmd(
                "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(d / k)
            )
            if k in ("host", "terminal"):
                continue
            role = "--worker node" if k == "node" else "--mailbox"
            cmd = f"ASAN_OPTIONS=detect_leaks=0 ORC_HOME={shlex.quote(str(self.home))} {shlex.quote(Orc)} serve --project demo {role}"
            with (d / "keys").open("a") as f:
                f.write(f'restrict,command="{cmd}" ' + (d / (k + ".pub")).read_text())
        (d / "ssh").write_text(f'#!/bin/sh\nexec /usr/bin/ssh -F {client} "$@"\n')
        (d / "ssh").chmod(0o700)

    @unittest.skipUnless(os.getenv("ORC_TEST_SSHD"), "requires sshd")
    def test_remote_attach(self):
        with tempfile.TemporaryDirectory() as folder:
            self.ssh_config(Path(folder))
            self.attach_session(Path(folder))

    def test_attach(self):
        self.attach_session(None)

    def attach_session(self, d):
        import fcntl
        import pty
        import select
        import struct
        import termios

        self.env["TERM"] = "xterm-256color"
        self.orc("chat")
        p = self.start_worker(
            """import os
assert os.isatty(0)
import time,pathlib
def say(*words):
    print(*words)
    with open("../said","a") as f:print(*words,file=f)
say("listening",os.getpid())
for _ in range(2):
    word=input()
    time.sleep(.5) # tmux delays a second resize
    say("received",word,os.get_terminal_size().columns,os.getpid())
while not pathlib.Path("../exit").exists():time.sleep(.05)
raise SystemExit(13)
""",
            "--chats",
            "--agent",
            "claude",
            "--host",
            "terminal" if d else "",
        )
        self.until(lambda: self.show()["run"])
        said = self.home / "runs" / self.show()["session"] / "said"
        self.until(lambda: said.exists() and "listening" in said.read_text())
        if d:
            self.orc("attach", 1, ok=False)
            label = self.show()["session"]
            with (d / "keys").open("a") as f:
                f.write(
                    f'restrict,pty,command="tmux -L {label} attach-session -t ={label}" '
                    + (d / "terminal.pub").read_text()
                )
            self.env.update(
                ORC_ATTACH="local=terminal", PATH=str(d) + ":" + self.env["PATH"]
            )
        pid = said.read_text().split()[1]
        for word, cols in (("first", 90), ("again", 105)):
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, cols, 0, 0))
            with subprocess.Popen(
                [Orc, "attach", "1"],
                env=self.env,
                cwd=self.repo,
                stdin=slave,
                stdout=slave,
                stderr=slave,
            ) as a:
                try:
                    buf = b""
                    for _ in range(40):
                        if select.select([master], [], [], 0.1)[0]:
                            buf += os.read(master, 8192)
                        if b"listening" in buf:
                            break
                    self.assertIn(b"listening", buf)
                    os.write(master, word.encode() + b"\r")
                    self.until(
                        lambda word=word, cols=cols: (
                            f"received {word} {cols} {pid}" in said.read_text()
                        )
                    )
                    os.write(master, b"\x02d")
                    self.assertEqual(a.wait(4), 0)
                finally:
                    if a.poll() is None:
                        a.kill()
                    os.close(master)
                    os.close(slave)
            self.assertIsNone(p.poll())
        (self.home / "runs" / self.show()["session"] / "exit").touch()
        self.assertEqual(p.wait(6), 0)
        self.assertIn("exit 13", self.show()["detail"])

    def test_target_moved(self):
        self.orc("assign", "edit")
        (self.repo / "source").write_text("human")
        self.git("add", "source")
        self.git("commit", "-m", "human")
        self.worker(
            "open('source','w').write('agent')", "--auto-merge", "--check", "true"
        )
        self.assertEqual(self.show()["status"], "review")
        self.assertIn("target moved", self.show()["detail"])
        self.assertEqual((self.repo / "source").read_text(), "human")
        self.orc("resolve", 1, "kept human version")
        self.assertEqual(self.show()["status"], "completed")

    def test_stop_tree(self):
        self.orc("assign", "wait")
        p = self.start_worker("""import subprocess as s,time
print(s.Popen(['sleep','60']).pid)
time.sleep(60)""")
        self.until(lambda: self.show()["run"] and self.run_cmd(Orc, "logs", "1").strip())
        pid = int(self.run_cmd(Orc, "logs", "1"))
        self.orc("attach", 1, ok=False)
        self.orc("stop", 1)
        self.assertEqual(p.wait(6), 0)
        path = Path(f"/proc/{pid}/stat")
        self.assertTrue(not path.exists() or path.read_text().split()[2] == "Z")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="orc test ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "state"
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.env = {
            k: v for k, v in os.environ.items() if not k.startswith(("ORC_", "GIT_"))
        }
        self.env.update(
            ORC_HOME=str(self.home),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0",
        )
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("commit", "--allow-empty", "-m", "base")
        self.orc("init", "--project", "demo")

    def run_cmd(self, *cmd, ok=True, stdin=None):
        r = subprocess.run(
            cmd,
            check=False,
            cwd=self.repo,
            env=self.env,
            input=stdin,
            encoding="utf8",
            capture_output=True,
            timeout=35,
        )
        self.assertEqual(r.returncode == 0, ok, (cmd, r.stdout, r.stderr))
        return r.stdout

    def git(self, *args):
        return self.run_cmd("git", *args).strip()

    def orc(self, *args, ok=True):
        out = self.run_cmd(Orc, "--json", *map(str, args), ok=ok)
        return json.loads(out) if ok else out

    def worker(self, code, *opts):
        return self.run_cmd(
            Orc, "worker", "--once", *opts, "--", PY, "-c", code, "{prompt}"
        )

    def show(self, n=1):
        return self.orc("show", n)[0]

    def test_project_messages_and_stop(self):
        self.orc("assign", "work")
        self.orc("send", 1, "first")
        self.orc("send", 1, "final")
        self.assertEqual([m["body"] for m in self.orc("thread", 1)], ["first", "final"])
        self.orc("init", "--project", "other")
        self.assertEqual(self.orc("list"), [])
        self.orc("show", 1, ok=False)
        self.orc("stop", 1, ok=False)
        self.orc("init", "--project", "demo")
        self.orc("stop", 1)
        self.assertEqual(self.show()["status"], "stopped")
        self.orc("retry", 1)
        self.assertEqual(self.show()["status"], "queued")
        self.orc("retry", 1, ok=False)

    def test_process(self):
        prompt = 'a "quoted" path & $HOME ; $(exit 1)\nnext'
        self.orc("assign", prompt, "--requires", "gpu,cuda")
        self.worker("exit(1)", "--tags", "gpu")
        self.assertEqual(self.show()["status"], "queued")
        self.worker(
            """import sys,subprocess,os
print(sys.argv[1])
orc=os.environ['ORC_BIN']
r=subprocess.run([orc,'assign','illegal'],capture_output=True)
assert r.returncode and b'access denied' in r.stderr
subprocess.check_call([orc,'memo','draft'])
subprocess.check_call([orc,'memo','conclusion'])
open('result','w').write('ok')
""",
            "--tags",
            "cuda,gpu",
        )
        self.assertEqual(self.show()["status"], "review")
        self.assertFalse((self.repo / "result").exists())
        self.assertIn(prompt, self.run_cmd(Orc, "logs", "1"))
        self.assertEqual([m["memo"] for m in self.orc("inbox")], ["conclusion"])
        self.assertEqual(len(self.orc("list")), 1)
        self.assertEqual(len(self.orc("thread", 1)), 2)
        self.assertIn("orc/", self.git("branch", "--list"))

    def test_failed_retry(self):
        self.orc("assign", "fail")
        self.worker("print(123); exit(17)")
        self.assertEqual(self.show()["status"], "failed")
        self.orc("retry", 1)
        self.worker("print('second')")
        self.assertEqual(self.show()["status"], "completed")
        self.assertEqual(len(self.orc("runs", 1)), 2)
        self.assertEqual(self.run_cmd(Orc, "logs", "1", "--run", "1"), "123\n")
        self.orc("stop", 1, ok=False)

    def test_parallel(self):
        for i in range(4):
            self.orc("assign", str(i))
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(
                pool.map(
                    lambda i: self.worker(
                        "import time; time.sleep(.2)", "--name", str(i)
                    ),
                    range(4),
                )
            )
        self.assertEqual([r["status"] for r in self.orc("list")], ["completed"] * 4)
        self.assertEqual(
            len({self.orc("runs", i + 1)[0]["branch"] for i in range(4)}), 4
        )

    def test_merge(self):
        for ok in (False, True):
            self.orc("assign", "edit")
            self.worker(
                "open('merged','w').write('yes')",
                "--auto-merge",
                "--check",
                PY,
                "--check-arg",
                "-c",
                "--check-arg",
                f"exit({int(not ok)})",
            )
            self.assertEqual((self.repo / "merged").exists(), ok)
            self.assertEqual(
                self.show(1 + int(ok))["status"], "completed" if ok else "review"
            )

    def rpc(self, op, *opts, **fields):
        req = {"v": "1", "project": "demo", "op": op}
        req.update(fields)
        return json.loads(
            self.run_cmd(Orc, "serve", *opts, stdin=json.dumps(req) + "\n")
        )

    def claim_job(self, agent="default", worker="node"):
        return self.rpc("claim", worker=worker, agent=agent, tags="", slots="1", interactive="0")[0]

    def test_restore_revokes_live_and_lost_leases(self):
        import sqlite3
        from contextlib import closing

        self.orc("assign", "active")
        self.orc("assign", "disconnected")
        self.orc("assign", "queued")
        first, second = self.claim_job(), self.claim_job(worker="second")
        with closing(sqlite3.connect(self.home / "orc.sqlite3")) as db, db:
            db.execute("UPDATE runs SET expires=0 WHERE id=?", (second["run"],))
        self.assertEqual(self.show(2)["status"], "lost")
        tool = Path(__file__).resolve().parents[1] / "scripts/maintenance.py"
        copy, restored = self.home.parent / "copy", self.home.parent / "restored"
        self.run_cmd(PY, tool, "backup", copy)
        self.run_cmd(PY, tool, "--home", restored, "restore", copy)
        self.env["ORC_HOME"] = str(restored)
        for job, worker in ((first, "node"), (second, "second")):
            auth = dict(worker=worker, token=job["token"])
            self.assertIn("error", self.rpc("beat", **auth))
            self.assertIn("error", self.rpc("finish", **auth, status="completed", detail="late"))
            self.assertIn("error", self.rpc("memo", token=job["mail"], body="late"))
            self.assertEqual(self.show(job["id"])["status"], "lost")
        self.assertEqual(self.claim_job()["id"], "3")
        self.env["ORC_HOME"] = str(self.home)
        self.assertEqual(self.rpc("beat", token=first["token"], worker="node")[0]["status"], "running")

    def test_mailbox_secret_is_masked_in_shared_messages(self):
        self.orc("assign", "one")
        self.orc("assign", "two")
        job = self.claim_job()
        token = job["mail"]
        for operation, task in (("memo", "1"), ("reply", "2")):
            self.rpc(operation, id=task, token=token, body=f"{token} printed twice {token}")
            body = self.orc("thread", task)[0]["body"]
            self.assertNotIn(token, body)
            self.assertIn("printed twice", body)
        self.assertNotIn(token, self.orc("inbox")[0]["memo"])

    def test_invalid_kept_chunk_size_is_rejected_before_delivery(self):
        self.check_invalid_result(unanswered="131073")

    def test_incomplete_saved_result_does_not_kill_worker(self):
        self.check_invalid_result(token=None)

    def check_invalid_result(self, **override):
        opts = self.transport("for line in sys.stdin: print('[]', flush=True)")
        # No claims, only recovery. Invalid state must not reach the coordinator.
        self.env["ORC_MIN_DISK_MIB"] = "2147483647"
        session = "orc-1-1-" + "a"*20
        folder = self.home / "runs" / session
        folder.mkdir(parents=True)
        saved = folder / "result"
        row = dict(session=session, worker="node", project="demo", id="1", run="1",
                   mail="m-test", token="lease", memo="", detail="ok", state="review",
                   offset="0", unanswered="0")
        row.update(override)
        saved.write_text(json.dumps({key: val for key, val in row.items() if val is not None}))
        result = subprocess.run([Orc, "worker", "--once", *opts, "--", "true"], env=self.env,
                                cwd=self.repo, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("invalid", result.stderr.lower())
        self.assertFalse((self.home / "connections").exists())
        self.assertTrue(saved.exists())

    def test_reconnect_keeps_exact_question(self):
        import sqlite3
        from contextlib import closing

        self.orc("assign", "wait")
        job = self.claim_job()
        self.orc("send", 1, "earlier note")
        self.rpc("block", token=job["mail"], body="Can I proceed?")
        self.orc("send", 1, "later note")
        # Three messages within one second. Neither surrounding note is the question.
        with closing(sqlite3.connect(self.home / "orc.sqlite3")) as db, db:
            db.execute("UPDATE messages SET created=(SELECT created FROM events WHERE kind='blocked')")
            db.execute("UPDATE runs SET expires=0")
        for _ in range(2):
            self.assertEqual(self.show()["status"], "lost")
            self.assertEqual(self.rpc("beat", token=job["token"], worker="node")[0]["status"], "blocked")
            self.assertEqual(self.show()["memo"], "Can I proceed?")
            with closing(sqlite3.connect(self.home / "orc.sqlite3")) as db, db:
                db.execute("UPDATE runs SET expires=0")

    def test_failed_block_keeps_history_and_reports_failure(self):
        self.orc("assign", "wait")
        job = self.claim_job()
        self.rpc("block", token=job["mail"], body="May I?")
        done = dict(token=job["token"], worker="node", status="failed", detail="job timeout")
        for _ in range(2):
            self.assertEqual(self.rpc("finish", **done)[0]["status"], "failed")
        self.assertEqual(self.show()["status"], "failed")
        self.assertEqual(self.show()["memo"], "job timeout")
        self.assertEqual(self.orc("thread", 1)[0]["body"], "May I?")

    def test_backoff_for_all_agents_in_any_order(self):
        for agent in ("codex", "claude"):
            self.orc("assign", "run", "--agent", agent)
            job = self.claim_job("codex,claude")
            self.rpc("finish", token=job["token"], worker="node", status="failed",
                     detail="exit 1: provider rate limit, wait before retry")
            row = self.orc("workers")[0]
            self.assertEqual(row["free"], "1" if agent == "codex" else "0")
        self.assertEqual(row["state"], "provider backoff")

    def test_project_path_components_rejected(self):
        for project in (".", ".."):
            self.assertIn("error", self.rpc("init", project=project))
            self.orc("context", "--project", project, ok=False)
        self.orc("init", "", ok=False)

    def test_explicit_project_cannot_mix_unrelated_repos(self):
        other = self.repo.parent / "other"
        self.git("init", "-qb", "main", other)
        self.git("-C", other, "-c", "user.name=T", "-c", "user.email=t@example.invalid",
                 "commit", "-q", "--allow-empty", "-m", "different root")
        self.repo = other
        self.orc("init", "second")
        self.orc("assign", "wrong repo", "--project", "demo", ok=False)
        self.orc("init", "--project", "demo", ok=False)
        self.assertEqual(self.orc("context")[0]["project"], "second")
        self.assertEqual(self.orc("list", "--project", "demo"), [])

    def review_job(self):
        self.orc("assign", "review this")
        job = self.claim_job()
        self.git("checkout", "-qb", job["branch"])
        (self.repo / "result").write_text("from job")
        self.git("add", "result")
        self.git("commit", "-qm", "result")
        self.git("checkout", "-q", "main")
        self.rpc("finish", token=job["token"], worker="node", status="review", detail="ready")
        return job

    def test_merge_preserves_ignored_files(self):
        self.review_job()
        (self.repo / ".git/info/exclude").write_text("result\n")
        result = self.repo / "result"
        result.write_text("local data")
        head = self.git("rev-parse", "HEAD")
        self.run_cmd(Orc, "merge", "1", ok=False)
        self.assertEqual(result.read_text(), "local data")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.show()["status"], "review")

    def test_merge_preserves_ignored_directory(self):
        self.review_job()
        (self.repo / ".git/info/exclude").write_text("result/\n")
        directory = self.repo / "result"
        directory.mkdir()
        (directory / "keep").write_text("local data")
        self.run_cmd(Orc, "merge", "1", ok=False)
        self.assertEqual((directory / "keep").read_text(), "local data")
        self.assertEqual(self.show()["status"], "review")

    def test_merge_allows_unrelated_ignored_files_from_subdirectory(self):
        self.review_job()
        (self.repo / ".git/info/exclude").write_text("scratch/\n")
        self.repo = self.repo / "scratch"
        self.repo.mkdir()
        (self.repo / "keep").write_text("local data")
        self.run_cmd(Orc, "merge", "1")
        self.assertEqual((self.repo / "keep").read_text(), "local data")
        self.assertEqual((self.repo.parent / "result").read_text(), "from job")

    def test_close_failed_and_lost_jobs(self):
        import sqlite3
        self.orc("run", "breaks")
        self.worker("open('part','w').write('work'); raise SystemExit(1)")
        before = self.show()
        self.assertEqual(before["status"], "failed")
        self.orc("resolve", 1, "merged", "--project", "demo")
        after = self.show()
        self.assertEqual((after["status"], after["memo"]), ("stopped", before["memo"]))
        self.assertEqual(self.git("show", after["branch"] + ":part"), "work")
        self.orc("close", 1, ok=False)
        # A worker that comes back to a closed job is told to stop.
        self.orc("run", "goes quiet")
        job = self.claim_job()
        with sqlite3.connect(self.home / "orc.sqlite3") as db:
            db.execute("UPDATE runs SET expires=0 WHERE id=?", (job["run"],))
        db.close()
        self.assertEqual(self.show(2)["status"], "lost")
        self.orc("close", 2)
        self.assertEqual(self.show(2)["status"], "stopped")
        self.assertEqual(self.rpc("beat", token=job["token"], worker="node")[0]["status"], "stopping")
        self.orc("retry", 1)
        self.assertEqual(self.show()["status"], "queued")

    def test_resolve_cannot_close_a_new_attempt_after_merge(self):
        first = self.review_job()
        self.orc("retry", 1)
        second = self.claim_job()
        self.rpc("finish", token=second["token"], worker="node", status="review", detail="ready")
        self.assertIn("error", self.rpc("resolve", id="1", run=first["run"], body="stale"))
        self.assertEqual(self.show()["status"], "review")
        self.assertEqual(self.orc("thread", 1), [])
        self.orc("resolve", 1, "accepted")
        self.assertEqual(self.show()["status"], "completed")

    def test_gc_preserves_log_offsets_of_reconnectable_run(self):
        import sqlite3
        from contextlib import closing

        self.orc("assign", "still working")
        job = self.claim_job()
        auth = dict(worker="node", token=job["token"])
        self.rpc("beat", **auth, chunk="6162", offset="0")
        with closing(sqlite3.connect(self.home / "orc.sqlite3")) as db, db:
            db.execute("UPDATE runs SET expires=0")
        self.assertEqual(self.show()["status"], "lost")
        with closing(sqlite3.connect(self.home / "orc.sqlite3")) as db, db:
            db.execute("UPDATE runs SET finished=1")
        tool = Path(__file__).resolve().parents[1] / "scripts/maintenance.py"
        self.run_cmd(PY, tool, "gc", "--unresolved-logs", "--archive", self.home.parent / "old")
        self.assertEqual(self.rpc("beat", **auth, chunk="63", offset="2"), [{"status": "running"}])
        self.assertEqual(self.run_cmd(Orc, "logs", "1"), "abc")

    def test_show_finds_current_run_after_many_retries(self):
        import sqlite3
        from contextlib import closing

        self.orc("assign", "retry")
        with closing(sqlite3.connect(self.home / "orc.sqlite3")) as db, db:
            db.executemany("INSERT INTO runs(task,worker,status) VALUES(1,'local','failed')",
                           [()] * 1200)
        job = self.claim_job()
        self.assertEqual(job["run"], "1201")
        self.assertIn("running for", self.run_cmd(Orc, "show", "1"))
        self.assertEqual(len(self.orc("runs", 1)), 1201)

    def test_log_cursor_after_large_rowid(self):
        import sqlite3
        from contextlib import closing

        self.orc("assign", "stream")
        job = self.claim_job()
        with closing(sqlite3.connect(self.home / "orc.sqlite3")) as db, db:
            db.executemany("INSERT INTO logs(id,run,chunk,offset) VALUES(?,?,?,?)",
                           [(2**31+i, job["run"], b"x", i) for i in range(33)])
        self.assertEqual(self.run_cmd(Orc, "logs", "1"), "x"*33)

    def test_agent_log_preserves_valid_memo_after_malformed_events(self):
        script = Path(__file__).resolve().parents[1] / "scripts/agent-log.py"
        memo, session = self.home / "memo", self.home / "resume.env"
        events = [
            {"type": "thread.started", "thread_id": "a"*32},
            {"type": "text", "part": {"text": "good\0answer"}},
            {"type": "text", "part": {"text": {"unexpected": "object"}}},
        ]
        self.run_cmd(PY, script, memo, session, stdin="".join(json.dumps(e)+"\n" for e in events))
        self.assertEqual(memo.read_bytes(), b"goodanswer")
        self.assertEqual(session.read_text(), "session=" + "a"*32 + "\n")

    def test_agent_log_raw_tail_is_bounded_utf8(self):
        script = Path(__file__).resolve().parents[1] / "scripts/agent-log.py"
        memo = self.home / "memo"
        text = "first\n" + ("\u2603\n" * 18000) + "end"
        subprocess.run([PY, script, memo, self.home / "resume.env"], input=text.encode(), env=self.env,
                       cwd=self.repo, stdout=subprocess.DEVNULL, check=True, timeout=15)
        self.assertEqual(memo.read_text(encoding="utf8"), text.encode()[-60000:].decode("utf8", "ignore"))

    def test_merge_never_aborts_an_existing_merge(self):
        self.review_job()
        self.git("checkout", "-qb", "other")
        self.git("commit", "-q", "--allow-empty", "-m", "empty")
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "--no-commit", "other")
        before = self.git("rev-parse", "--verify", "MERGE_HEAD")
        self.run_cmd(Orc, "merge", "1", ok=False)
        self.assertEqual(self.git("rev-parse", "--verify", "MERGE_HEAD"), before)
        self.assertEqual(self.show()["status"], "review")

    def test_review_uses_job_branch_even_if_tag_has_same_name(self):
        job = self.review_job()
        self.git("tag", job["branch"], "HEAD")
        self.assertIn("+from job", self.run_cmd(Orc, "diff", "1"))
        self.run_cmd(Orc, "merge", "1")
        self.assertEqual((self.repo / "result").read_text(), "from job")
        self.assertEqual(self.show()["status"], "completed")

    def test_merge_conflict_rolls_back_only_orc_merge(self):
        self.review_job()
        (self.repo / "result").write_text("my work")
        self.git("add", "result")
        self.git("commit", "-qm", "mine")
        head = self.git("rev-parse", "HEAD")
        self.run_cmd(Orc, "merge", "1", ok=False)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertFalse((self.repo / ".git/MERGE_HEAD").exists())
        self.assertEqual((self.repo / "result").read_text(), "my work")
        self.assertEqual(self.show()["status"], "review")

    def test_protocol(self):
        import sqlite3

        self.orc("assign", "one")
        self.orc("assign", "two")
        auth = ("--worker", "node", "--project", "demo")
        claim = {
            "worker": "node",
            "agent": "default",
            "slots": "1",
            "tags": "",
            "interactive": "0",
            "host": "",
        }
        self.assertIn("error", self.rpc("claim", *auth, **claim, project="other"))
        self.assertIn("error", self.rpc("assign", *auth, **claim))
        self.assertIn("error", self.rpc("claim", *auth, **dict(claim, tags="@oracle")))
        self.assertIn("error", self.rpc("inbox", "--project", "demo", all="1"))
        job = self.rpc("claim", *auth, **claim)[0]
        self.assertEqual(self.rpc("claim", *auth, **claim), [])
        for op in ("assign", "list", "claim", "inbox", "init", "stop", "retry"):
            self.assertIn(
                "access denied", self.rpc(op, token=job["token"], **claim)["error"]
            )
        self.assertIn("error", self.rpc("beat", token=job["mail"], worker="node"))
        self.assertIn("error", self.rpc("memo", token=job["mail"], id="2", body="bad"))
        beat = {"token": job["token"], "worker": "node", "chunk": "00ff", "offset": "0"}
        for _ in range(2):
            self.assertEqual(self.rpc("beat", *auth, **beat)[0]["status"], "running")
        self.assertIn("error", self.rpc("beat", **dict(beat, chunk="aa")))
        with sqlite3.connect(self.home / "orc.sqlite3") as db:
            db.execute("UPDATE runs SET expires=0")
        self.assertEqual(self.show()["status"], "lost")
        self.orc("retry", 1)
        self.rpc("claim", *auth, **claim)
        self.assertIn("error", self.rpc("beat", **beat))
        self.assertIn(
            "error", self.rpc("finish", **beat, status="completed", detail="late")
        )
        self.assertIn("error", self.rpc("memo", token=job["mail"], body="late"))

    def test_log_limits(self):
        import sqlite3

        self.orc("assign", "output")
        job = self.rpc(
            "claim", worker="one", agent="default", slots="1", interactive="0"
        )[0]

        def send(chunk, offset="0"):
            return self.rpc(
                "beat", token=job["token"], worker="one", offset=offset, chunk=chunk
            )

        for bad in ("a", "gg", "00" * 131073):
            self.assertIn("error", send(bad))
        self.assertIn("error", send("ff", "1"))
        self.assertEqual(send("ff" * 131072)[0]["status"], "running")
        # Model a long log without allocating two GiB of test data.
        with sqlite3.connect(self.home / "orc.sqlite3") as db:
            db.execute("UPDATE logs SET offset=2147352576")
        self.assertEqual(send("01", "2147483648")[0]["status"], "running")
        self.assertEqual(send("02", "2147483649")[0]["status"], "running")

    def test_bytes(self):
        self.orc("assign", "--", "--json")
        self.worker(
            "import os,sys; assert sys.argv[1]=='--json'; sys.stdout.buffer.write(b'x'*32767+'雪'.encode()+bytes(range(256))*5000)"
        )
        expected = b"x" * 32767 + "雪".encode() + bytes(range(256)) * 5000
        self.assertEqual(
            subprocess.check_output([Orc, "logs", "1"], cwd=self.repo, env=self.env),
            expected,
        )
        self.assertEqual(
            subprocess.check_output([Orc, "logs", "1", "--tail", "131088"],
                                    cwd=self.repo, env=self.env), expected[-131088:])
        self.assertEqual(
            b"".join(bytes.fromhex(r["chunk"]) for r in self.orc("logs", 1)), expected
        )

    def oracle(self, code, slots="2"):
        """Start a worker for every assignment, like scripts/project.sh does."""
        origin = self.home.parent / "origin.git"
        self.git("clone", "-q", "--bare", str(self.repo), str(origin))
        self.git("remote", "add", "origin", str(origin))
        self.started = self.home / "started"
        launch = self.home / "launch" / "demo"
        launch.parent.mkdir()
        self.oracle_worker = [Orc, "worker", "--name", "oracle"]
        self.oracle_worker += ["--agent", "claude,codex", "--concurrency", slots]
        self.oracle_worker += ["--drain", "--push", "--", PY, "-uc", code]
        launch.write_text(
            f"#!{PY}\nimport subprocess\n"
            f"p=subprocess.Popen({self.oracle_worker!r},cwd={str(self.repo)!r},"
            "start_new_session=True,stdin=-3,stdout=-3,stderr=-3)\n"
            f"print(p.pid,file=open({str(self.started)!r},'a'))\n"
        )
        launch.chmod(0o700)
        self.addCleanup(self.oracle_idle)

    def oracle_idle(self):
        def gone(pid):
            try:
                return Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z"
            except FileNotFoundError:
                return True

        pids = self.started.read_text().split() if self.started.exists() else []
        for _ in range(300):
            if all(map(gone, pids)):
                return
            time.sleep(0.05)
        self.fail("a worker did not exit")

    def test_oracle_starts_two_and_queues_the_rest(self):
        go = self.home / "go"
        self.oracle(
            "import os,pathlib,time\n"
            f"while not pathlib.Path({str(go)!r}).exists(): time.sleep(.02)\n"
            "print(os.environ['ORC_AGENT'])"
        )
        self.assertEqual(self.orc("assign", "one")[0]["status"], "queued")
        for n in range(4):
            self.orc("assign", str(n), "--agent", "codex")

        def count(status):
            return [r["status"] for r in self.orc("list")].count(status)

        self.until(lambda: count("running") == 2)
        time.sleep(0.5)
        self.assertEqual((count("running"), count("queued")), (2, 3))
        go.touch()
        self.until(lambda: count("completed") == 5)
        self.oracle_idle()
        logs = [self.run_cmd(Orc, "logs", str(n)) for n in (1, 2)]
        self.assertEqual(logs, ["claude\n", "codex\n"])
        # Nothing is running now, so another job has to start its own worker.
        self.orc("assign", "later")
        self.until(lambda: count("completed") == 6)

    def test_oracle_queue_survives_a_failed_start(self):
        self.oracle("print(1)")
        launch = self.home / "launch/demo"
        launch.write_text("#!/bin/sh\nexit 1\n")
        self.orc("assign", "one")
        self.assertEqual(self.show()["status"], "queued")
        self.assertEqual(self.show()["last_event"], "launcher failed")
        # The timer does this after a reboot.
        self.run_cmd(*self.oracle_worker)
        self.assertEqual(self.show()["status"], "completed")

    def test_oracle_routing(self):
        self.oracle("print(1)")
        (self.home / "launch/demo").write_text("#!/bin/sh\n")
        laptop = ("--name", "laptop", "--agent", "claude", "--tags", "gpu")
        self.orc("assign", "x", "--machine", "laptop", ok=False)
        self.worker("print(1)", *laptop)
        self.orc("assign", "for oracle")
        self.orc("assign", "for laptop", "--machine", "laptop")
        self.orc("assign", "with a tag", "--machine", "laptop", "--requires", "gpu")
        self.orc("assign", "x", "--machine", "laptop", "--agent", "codex", ok=False)
        self.orc("assign", "x", "--agent", "opencode", ok=False)
        self.orc("assign", "x", "--requires", "gpu", ok=False)
        self.run_cmd(*self.oracle_worker)
        self.assertEqual([r["worker"] for r in self.orc("list")], ["", "", "oracle"])
        self.worker("print(1)", *laptop)
        self.worker("print(1)", *laptop)
        self.assertEqual(
            [r["worker"] for r in self.orc("list")],
            ["laptop", "laptop", "oracle"],
        )

    def test_oracle_pinned(self):
        self.oracle("print('pinned')")
        (self.home / "launch/demo").write_text("#!/bin/sh\n")
        old = self.git("rev-parse", "HEAD")
        self.orc("assign", "old", "--base", "HEAD")
        self.git("commit","--allow-empty","-qm","newer")
        self.git("push","-q","origin","main")
        self.run_cmd(*self.oracle_worker)
        self.assertEqual(self.show()["base"], old)
        self.assertEqual(self.orc("runs",1)[0]["actual_base"], old)

    def test_oracle_uses_your_commit_and_pushes_only_its_branch(self):
        self.oracle("open('result','w').write('done')")
        (self.home / "launch/demo").write_text("#!/bin/sh\n")
        other = self.home.parent / "other"
        origin = self.home.parent / "origin.git"
        self.git("clone", "-q", str(origin), str(other))
        author = ("-c", "user.name=T", "-c", "user.email=t@example.invalid")
        self.git("-C", str(other), *author, "commit", "--allow-empty", "-qm", "newer")
        self.git("-C", str(other), "push", "-q", "origin", "main")
        newest = self.git("-C", str(other), "rev-parse", "HEAD")
        mine = self.git("rev-parse", "HEAD")
        self.orc("assign", "edit")
        self.run_cmd(*self.oracle_worker)
        job = self.show()
        self.assertEqual((job["status"], job["base"]), ("review", mine))
        self.assertIn("pushed", job["detail"])
        refs = self.git("-C", str(origin), "for-each-ref", "--format=%(refname)")
        self.assertEqual(
            refs.split(), ["refs/heads/main", "refs/heads/" + job["branch"]]
        )
        self.assertEqual(self.git("-C", str(origin), "rev-parse", "main"), newest)
        parent = self.git("-C", str(origin), "rev-parse", job["branch"] + "^")
        self.assertEqual(parent, mine)
        # A failed push keeps the work and says so.
        hook = origin / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o700)
        self.orc("assign", "edit")
        self.run_cmd(*self.oracle_worker)
        self.assertEqual(self.show(2)["status"], "review")
        self.assertIn("push failed", self.show(2)["detail"])

    def test_oracle_pushes_unfinished_work(self):
        self.oracle("open('result','w').write('part');raise SystemExit(1)")
        (self.home / "launch/demo").write_text("#!/bin/sh\n")
        self.orc("assign", "edit")
        self.run_cmd(*self.oracle_worker)
        job = self.show()
        self.assertEqual(job["status"], "failed")
        self.assertEqual(self.origin("show", job["branch"] + ":result"), "part")

    def test_oracle_job_script(self):
        # Stand-ins for sudo, systemd-run and the agents. The real ones need root.
        tools = self.home.parent / "tools"
        jobs = self.home.parent / "agent home/jobs"
        jobs.mkdir(parents=True)
        tools.mkdir()
        agent = (
            f"#!{PY}\nimport os,sys\n"
            "assert not [k for k in os.environ if k.startswith('ORC_')]\n"
            "print('working',file=sys.stderr)\n"
            "prompt=sys.stdin.read()\n"
            "assert prompt.startswith('say \"hi\" $(id)\\n')\n"
            "if 'edit' in prompt: open('new','wb').write(bytes(range(256)))\n"
            "print('memo: it\\'s $HOME')\n"
            "sys.exit(3 if 'fail' in prompt else 0)\n"
        )
        sudo = (
            f"#!{PY}\nimport os,sys\na=sys.argv[2:]\n"
            "if a[:2]==['-u','orc-agent']: os.execvp(a[2],a[2:])\n"
            "if a[0]!='systemd-run': sys.exit()\n"
            "assert any(v.startswith('TemporaryFileSystem=') and '/jobs:ro' in v for v in a)\n"
            "assert any(v.startswith('BindPaths=') and '/jobs/orc-' in v for v in a)\n"
            "i=a.index('--')\n"
            "for o in a[:i]:\n"
            " if o.startswith('--working-directory='): os.chdir(o.split('=',1)[1])\n"
            "env={k:v for k,v in os.environ.items() if not k.startswith('ORC_')}\n"
            "os.execvpe(a[i+1],a[i+1:],env)\n"
        )
        for name, text in (("claude", agent), ("codex", agent), ("sudo", sudo)):
            (tools / name).write_text(text)
            (tools / name).chmod(0o700)
        self.env.update(
            PATH=f"{tools}:{self.env['PATH']}",
            ORACLE_AGENT_HOME=str(jobs.parent),
            ORACLE_UNIT="test.service",
        )
        self.oracle("")
        (self.home / "launch/demo").write_text("#!/bin/sh\n")
        script = Path(__file__).resolve().parent.parent / "scripts/oracle-job.sh"
        worker = [*self.oracle_worker[:-3], "bash", str(script)]
        start = 'say "hi" $(id)\n'
        self.orc("assign", start + "read")
        self.orc("assign", start + "edit", "--agent", "codex")
        self.orc("assign", start + "edit then fail")
        self.run_cmd(*worker)
        rows = [self.show(n) for n in (1, 2, 3)]
        self.assertEqual(
            [r["status"] for r in rows], ["completed", "review", "failed"]
        )
        self.assertEqual({r["memo"] for r in rows}, {"memo: it's $HOME"})
        self.assertIn("working", self.run_cmd(Orc, "logs", "1"))
        self.git("fetch", "-q", "origin", rows[1]["branch"])
        new = subprocess.check_output(
            ["git", "show", "FETCH_HEAD:new"], cwd=self.repo, env=self.env
        )
        self.assertEqual(new, bytes(range(256)))
        kept = self.home / "runs" / rows[2]["session"] / "work/new"
        self.assertEqual(kept.stat().st_size, 256)
        # The copies stay for orc attach. test_oracle_cleanup covers their removal.
        self.assertEqual({p.name for p in jobs.iterdir()}, {r["session"] for r in rows})

    def fake_oracle(self):
        """Stand-ins for ssh, sudo, systemd and the agents. ssh runs the command in
        a login home whose Orc state is this test's. Units are files with their PID."""
        root = self.home.parent
        tools, login, self.units, self.go = (root / n for n in ("tools", "login", "units", "go"))
        self.agent = root / "agent home"
        for path in (tools, login / ".local/bin", login / ".local/state/orc-projects/demo", self.units, self.agent / "jobs"):
            path.mkdir(parents=True)
        (login / ".local/bin/orc").symlink_to(Orc)
        (login / ".local/state/orc-projects/demo/state").symlink_to(self.home)
        scripts = {
            "ssh": f"""
i=a.index('--')
open({str(root/'ssh-calls')!r},'a').write(' '.join(a)+'\\n')
os.chdir({str(login)!r})
os.environ['HOME']={str(login)!r}
os.execvp('sh',['sh','-c',' '.join(a[i+2:])])
""",
            "sudo": f"""
assert a.pop(0)=='-n'
if a[0]=='systemctl': os.execvp(a[0],a)
if a[0]=='-u': os.execvp(a[2],a[2:])
i=a.index('--')
o,cmd=a[1:i],a[i+1:]
assert a[0]=='systemd-run' and '--uid=orc-agent' in o
for need in ('NoNewPrivileges=yes','ProtectSystem=strict','ProtectHome=yes','PrivateDevices=yes'): assert need in o,need
assert any(v.startswith('TemporaryFileSystem=') and v.endswith(':ro') for v in o)
assert any('BindPaths=' in v or 'BindReadOnlyPaths=' in v for v in o)
for v in o:
    if v.startswith('--working-directory='): os.chdir(v.split('=',1)[1])
env={{k:v for k,v in os.environ.items() if not k.startswith('ORC_')}}
unit=[v[7:] for v in o if v.startswith('--unit=')]
if not unit: os.execvpe(cmd[0],cmd,env)
p=subprocess.Popen(cmd,env=env,start_new_session='--pty' not in o)
f=pathlib.Path({str(self.units)!r},unit[0]+'.service')
f.write_text(str(p.pid))
signal.signal(signal.SIGHUP,signal.SIG_IGN)
rc=p.wait()
f.unlink(missing_ok=True)
sys.exit(abs(rc))
""",
            "systemctl": f"""
import fnmatch
for f in pathlib.Path({str(self.units)!r}).iterdir():
    if not any(fnmatch.fnmatch(f.name,x if x.endswith('.service') else x+'.service') for x in a[1:]): continue
    if a[0]=='list-units': print(f.name,'loaded active')
    if a[0]=='stop':
        try: os.kill(int(f.read_text()),signal.SIGKILL)
        except (OSError,ValueError): pass
        f.unlink(missing_ok=True)
""",
            "claude": f"""
assert not [k for k in os.environ if k.startswith('ORC_')]
if '--resume' in a:
    assert os.isatty(0) and pathlib.Path('../session').read_text()==a[a.index('--resume')+1]
    print('RESUMED',flush=True)
    for line in sys.stdin:
        word=line.strip()
        if word=='exit': sys.exit()
        open(word,'w').write('by hand\\n')
        print('WROTE '+word,flush=True)
    sys.exit()
sid=a[a.index('--session-id')+1]
assert a[a.index('--output-format')+1]=='stream-json' and '--verbose' in a
pathlib.Path('../session').write_text(sid)
prompt=sys.stdin.read()
def emit(**e): print(json.dumps(e),flush=True)
emit(type='system',subtype='init',session_id=sid)
emit(type='assistant',message=dict(content=[dict(type='text',text='Reading files'),
    dict(type='tool_use',name='Bash',input=dict(command='ls -la'))]))
emit(type='user',message=dict(content=[dict(type='tool_result',content=[dict(type='text',text='1\\n2\\n3\\n4\\n5')])]))
open('edited','w').write('by job\\n')
while 'wait' in prompt and not pathlib.Path({str(self.go)!r}).exists(): time.sleep(.05)
emit(type='result',subtype='success',result='All done')
""",
            "codex": """
assert a[:2]==['exec','--json']
sys.stdin.read()
def emit(**e): print(json.dumps(e),flush=True)
emit(type='thread.started',thread_id='0199a213-81c0-7800-8aa1-bbab2a035a53')
emit(type='item.started',item=dict(type='command_execution',command='make'))
emit(type='item.completed',item=dict(type='command_execution',command='make',aggregated_output='ok',exit_code=0))
emit(type='something.new',item=None)
emit(type='item.completed',item=dict(type='agent_message',text='codex memo'))
""",
        }
        for name, text in scripts.items():
            (tools / name).write_text(f"#!{PY}\nimport json,os,pathlib,signal,subprocess,sys,time\na=sys.argv[1:]\n{text}")
            (tools / name).chmod(0o700)
        self.env.update(PATH=f"{tools}:{self.env['PATH']}", ORACLE_AGENT_HOME=str(self.agent))
        (self.home / "server").write_text("my-login\n")
        self.oracle("")
        (self.home / "launch/demo").write_text("#!/bin/sh\n")
        script = Path(__file__).resolve().parent.parent / "scripts/oracle-job.sh"
        self.job_worker = [*self.oracle_worker[:-3], "bash", str(script)]

    def job_copy(self, n=1):
        return self.agent / "jobs" / self.show(n)["session"]

    def start_job(self, prompt="wait for go"):
        self.orc("assign", prompt)
        worker = subprocess.Popen(self.job_worker, env=self.env, cwd=self.repo)
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        self.until(lambda: self.show()["session"] and (self.job_copy() / "work/edited").exists())
        return worker

    def on_terminal(self, *args, say=(), hangup=False):
        """Run orc on a new terminal. SAY has pairs of what to wait for and what to type."""
        import pty
        import select

        pid, fd = pty.fork()
        if not pid:
            os.chdir(self.repo)
            os.execve(Orc, [Orc, *map(str, args)], dict(self.env, TERM="xterm"))
        out, say, deadline = "", list(say), time.time() + 40
        while time.time() < deadline:
            if say and say[0][0] in out:
                os.write(fd, say.pop(0)[1].encode() + b"\n")
            if hangup and not say and "WROTE" in out:
                break
            if select.select([fd], [], [], 0.05)[0]:
                try:
                    out += os.read(fd, 65536).decode(errors="replace")
                except OSError:
                    break
        else:
            os.kill(pid, 9)
            self.fail(out)
        os.close(fd)  # for a running command this is a dropped connection
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), out

    def origin(self, *args):
        return self.git("--git-dir", str(self.home.parent / "origin.git"), *args)

    def cleanup(self, hours=0):
        script = Path(__file__).resolve().parent.parent / "scripts/maintenance.py"
        return self.run_cmd("env", "ORC_BIN=" + Orc, PY, str(script), "--home", str(self.home), "clean",
                            "--copies", str(hours), "--apply")

    def test_oracle_log_and_reopen(self):
        self.fake_oracle()
        self.orc("assign", "edit")
        self.orc("assign", "edit", "--agent", "codex")
        self.run_cmd(*self.job_worker)
        job, other = self.show(1), self.show(2)
        self.assertEqual((job["status"], job["memo"]), ("review", "All done"))
        self.assertEqual((other["status"], other["memo"]), ("completed", "codex memo"))
        log = self.run_cmd(Orc, "logs", "1")
        self.assertIn("Reading files\n> Bash ls -la\n  1\n  2\n  3\n  (2 more lines)\nAll done\n", log)
        self.assertIn("> make\n  ok\ncodex memo\n", self.run_cmd(Orc, "logs", "2"))
        record = (self.home / "runs" / other["session"] / "resume.env").read_text()
        self.assertTrue(record.endswith("session=0199a213-81c0-7800-8aa1-bbab2a035a53\n"), record)
        code, out = self.on_terminal("attach", 1, say=[("RESUMED", "extra"), ("WROTE extra", "exit")])
        self.assertEqual(code, 0, out)
        self.assertIn("saved to " + job["branch"] + " and pushed", out)
        self.assertEqual(self.origin("show", job["branch"] + ":extra"), "by hand")
        self.assertEqual(self.origin("show", job["branch"] + ":edited"), "by job")
        subjects = self.origin("log", "--format=%s", job["branch"]).splitlines()
        self.assertEqual(subjects[:2], ["Orc session for assignment 1", "Orc assignment 1"])
        self.assertIn("were saved to", self.orc("thread", 1)[-1]["body"])
        code, out = self.on_terminal("attach", 1, say=[("RESUMED", "exit")])
        self.assertIn("No new changes", out)
        self.assertIn(" -- my-login .local/bin/orc _oracle open demo 1 ", (self.home.parent / "ssh-calls").read_text())
        # A push that failed is made up for the next time, even without new changes.
        hook = self.home.parent / "origin.git/hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o700)
        code, out = self.on_terminal("attach", 1, say=[("RESUMED", "late"), ("WROTE late", "exit")])
        self.assertEqual(code, 3, out)
        self.assertIn("push failed", out)
        hook.unlink()
        code, out = self.on_terminal("attach", 1, say=[("RESUMED", "exit")])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.origin("show", job["branch"] + ":late"), "by hand")

    def test_oracle_attach_takes_over_a_running_job(self):
        self.fake_oracle()
        worker = self.start_job()
        code, out = self.on_terminal("attach", 1, say=[("[y/N]", "n")])
        self.assertEqual((code, self.show()["status"]), (1, "running"), out)
        self.assertIn("Nothing changed", out)
        code, out = self.on_terminal("attach", 1, "--yes", say=[("RESUMED", "extra"), ("WROTE extra", "exit")])
        self.assertEqual(code, 0, out)
        worker.wait(30)
        job = self.show()
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(self.origin("show", job["branch"] + ":edited"), "by job")
        self.assertEqual(self.origin("show", job["branch"] + ":extra"), "by hand")

    def fake_laptop(self):
        """The agents of fake_oracle, run by laptop-job.sh as you."""
        self.fake_oracle()
        (self.home / "launch/demo").unlink()
        tools = self.home.parent / "tools"
        claude = tools / "claude"
        claude.write_text(claude.read_text().replace("assert not [k for k in os.environ if k.startswith('ORC_')]", ""))
        (tools / "opencode").write_text(f"""#!{PY}
import json,sys
a=sys.argv[1:]
assert a[:4]==['run','--format','json','--standalone'] and a[-2]=='--' and a[-1].startswith('edit')
def emit(type,**part): print(json.dumps(dict(type=type,sessionID='ses_d5d91bfa2ffewWPp3gYeTNFNNf',part=part)),flush=True)
emit('step_start')
emit('tool_use',tool='bash',state=dict(input=dict(command='make'),output='ok'))
emit('text',text='opencode memo')
""")
        (tools / "opencode").chmod(0o700)
        script = Path(__file__).resolve().parent.parent / "scripts/laptop-job.sh"
        self.job_worker = [Orc, "worker", "--name", "laptop", "--agent", "claude,codex,opencode", "--drain",
                           "--", "bash", str(script)]

    def laptop_file(self, name):
        return self.git("show", self.show()["branch"] + ":" + name)

    def test_laptop_reports_and_reopens(self):
        self.fake_laptop()
        for agent in ("claude", "codex", "opencode"):
            self.orc("assign", "edit", "--agent", agent)
        self.run_cmd(*self.job_worker)
        jobs = [self.show(n) for n in (1, 2, 3)]
        self.assertEqual([j["memo"] for j in jobs], ["All done", "codex memo", "opencode memo"])
        self.assertEqual([j["status"] for j in jobs], ["review", "completed", "completed"])
        self.assertIn("Reading files\n> Bash ls -la\n  1\n", self.run_cmd(Orc, "logs", "1"))
        self.assertIn("> bash make\n  ok\nopencode memo\n", self.run_cmd(Orc, "logs", "3"))
        record = (self.home / "runs" / jobs[2]["session"] / "resume.env").read_text()
        self.assertTrue(record.endswith("session=ses_d5d91bfa2ffewWPp3gYeTNFNNf\n"), record)
        self.assertIn("orc attach 1", self.run_cmd(Orc, "show", "1"))
        code, out = self.on_terminal("attach", 1, say=[("RESUMED", "extra"), ("WROTE extra", "exit")])
        self.assertEqual(code, 0, out)
        self.assertIn("saved to " + jobs[0]["branch"], out)
        self.assertEqual((self.laptop_file("edited"), self.laptop_file("extra")), ("by job", "by hand"))
        self.assertIn("were saved to", self.orc("thread", 1)[-1]["body"])
        code, out = self.on_terminal("attach", 1, say=[("RESUMED", "exit")])
        self.assertEqual(code, 0, out)
        self.assertIn("No new changes", out)

    def start_laptop_job(self):
        self.orc("assign", "wait for go", "--agent", "claude")
        worker = subprocess.Popen(self.job_worker, env=self.env, cwd=self.repo)
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        self.until(lambda: self.show()["session"] and
                   (self.home / "runs" / self.show()["session"] / "work/edited").exists())
        return worker

    def test_laptop_attach_takes_over_a_running_job(self):
        self.fake_laptop()
        worker = self.start_laptop_job()
        code, out = self.on_terminal("attach", 1, say=[("[y/N]", "n")])
        self.assertEqual((code, self.show()["status"]), (1, "running"), out)
        self.assertIn("on this computer", out)
        code, out = self.on_terminal("attach", 1, say=[("[y/N]", "y"), ("RESUMED", "extra"), ("WROTE extra", "exit")])
        self.assertEqual(code, 0, out)
        self.assertEqual(worker.wait(30), 0)
        self.assertEqual(self.show()["status"], "stopped")
        self.assertEqual((self.laptop_file("edited"), self.laptop_file("extra")), ("by job", "by hand"))

    def test_laptop_ends_what_the_agent_started(self):
        note = self.home.parent / "child"
        code = (f"import subprocess,time,pathlib; p=subprocess.Popen(['sleep','300'],start_new_session=True); "
                f"pathlib.Path({str(note)!r}).write_text(str(p.pid)); time.sleep(300 if %r else 0)")

        def gone():
            try:
                return Path(f"/proc/{note.read_text()}/stat").read_text().split()[2] == "Z"
            except FileNotFoundError:
                return True
        bystander = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        for n, waits in ((1, True), (2, False)):
            note.unlink(missing_ok=True)
            self.orc("assign", "x")
            worker = subprocess.Popen([Orc, "worker", "--name", "laptop-x", "--once", "--", PY, "-c", code % waits], env=self.env, cwd=self.repo)
            self.addCleanup(lambda w=worker: w.poll() is None and w.kill())
            if waits:
                self.until(lambda: note.exists() and note.read_text())
                self.assertFalse(gone())
                self.orc("stop", n)
            worker.wait(30)
            self.assertEqual(self.show(n)["status"], "stopped" if waits else "completed")
            self.assertTrue(gone())
        self.assertIsNone(bystander.poll())

    def test_laptop_closed_terminal_still_saves(self):
        self.fake_laptop()
        self.orc("assign", "edit", "--agent", "claude")
        self.run_cmd(*self.job_worker)
        self.on_terminal("attach", 1, say=[("RESUMED", "extra")], hangup=True)
        self.until(lambda: any("saved to" in m["body"] for m in self.orc("thread", 1)))
        self.assertEqual(self.laptop_file("extra"), "by hand")

    def test_laptop_attach_failures(self):
        self.fake_laptop()
        self.orc("assign", "edit", "--agent", "claude")
        self.run_cmd(*self.job_worker)
        run = self.home / "runs" / self.show()["session"]
        self.assertIn("needs a terminal", self.run_cmd("sh", "-c", f"'{Orc}' attach 1 2>&1 || true"))
        import fcntl
        fd = os.open(run, os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertIn("already open", self.on_terminal("attach", 1)[1])
        os.close(fd)
        record = (run / "resume.env").read_text()
        (run / "resume.env").unlink()
        self.assertIn("no conversation", self.on_terminal("attach", 1)[1])
        (run / "resume.env").write_text(record)
        run.rename(run.parent / "moved")
        self.assertIn("another computer, laptop", self.on_terminal("attach", 1)[1])

    def test_oracle_dropped_connection_still_saves(self):
        self.fake_oracle()
        self.orc("assign", "edit")
        self.run_cmd(*self.job_worker)
        self.on_terminal("attach", 1, say=[("RESUMED", "extra")], hangup=True)
        self.until(lambda: any("saved to" in m["body"] for m in self.orc("thread", 1)))
        self.assertEqual(self.origin("show", self.show()["branch"] + ":extra"), "by hand")
        self.until(lambda: not list(self.units.iterdir()))

    def test_oracle_watch_does_not_disturb(self):
        self.fake_oracle()
        worker = self.start_job()
        watch = subprocess.Popen([Orc, "watch", "1"], env=self.env, cwd=self.repo, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: watch.poll() is None and watch.kill())
        text = ""
        while "Reading files" not in text:
            line = watch.stdout.readline()
            self.assertTrue(line, "watch ended early")
            text += line
        self.assertEqual(self.show()["status"], "running")
        self.go.touch()
        self.assertIn("All done", watch.communicate(timeout=30)[0])
        self.assertEqual((worker.wait(30), self.show()["memo"]), (0, "All done"))

    def test_oracle_attach_failures(self):
        self.fake_oracle()
        self.orc("assign", "edit")
        self.run_cmd(*self.job_worker)
        job = self.show()
        run = self.home / "runs" / job["session"]

        def error(*args):
            r = subprocess.run([Orc, *map(str, args)], env=self.env, cwd=self.repo, capture_output=True,
                               text=True, stdin=subprocess.DEVNULL, timeout=30)
            self.assertNotEqual(r.returncode, 0, r.stdout)
            return r.stderr
        self.assertIn("needs a terminal", error("attach", 1))
        for bad in ("-oProxyCommand=evil", "host;id", "a b"):
            (self.home / "server").write_text(bad)
            self.assertIn("nvalid name", error("attach", 1))
        (self.home / "server").unlink()
        self.assertIn("orc login", error("attach", 1))
        self.assertFalse((self.home.parent / "ssh-calls").exists())
        (self.home / "server").write_text("my-login\n")
        import fcntl
        fd = os.open(run, os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertIn("open in orc attach", error("retry", 1))
        self.assertIn("open in orc attach", self.cleanup())
        code, out = self.on_terminal("attach", 1)
        self.assertIn("already open", out)
        os.close(fd)
        # Orc's own checkout is in the way. The work stays in the copy, and is not cleaned up.
        (run / "work/blocker").write_text("x")
        code, out = self.on_terminal("attach", 1, say=[("RESUMED", "extra"), ("WROTE extra", "exit")])
        self.assertEqual(code, 3, out)
        self.assertIn("NOT saved", out)
        self.assertIn("NOT saved", self.orc("thread", 1)[-1]["body"])
        self.assertIn("uncommitted work", self.cleanup())
        (run / "work/blocker").unlink()
        code, out = self.on_terminal("attach", 1, say=[("RESUMED", "exit")])
        self.assertEqual(self.origin("show", job["branch"] + ":extra"), "by hand")
        self.assertIn("removed", self.cleanup())
        code, out = self.on_terminal("attach", 1)
        self.assertIn("was cleaned up", out)
        self.assertNotEqual(code, 0)

    def test_oracle_cleanup(self):
        self.fake_oracle()
        self.orc("assign", "edit")
        self.run_cmd(*self.job_worker)
        saved = self.job_copy()
        self.assertIn("0 hours ago, kept for 1", self.cleanup(1))
        (saved / "work/late").write_text("x")
        self.assertIn("uncommitted work", self.cleanup())
        (saved / "work/late").unlink()
        (saved / "work/nested").mkdir()
        self.git("init", "-q", str(saved / "work/nested"))
        self.git("-C", str(saved / "work/nested"), "-c", "user.name=T", "-c", "user.email=t@example.invalid",
                 "commit", "-q", "--allow-empty", "-m", "x")
        self.assertIn("another Git repository", self.cleanup())
        (saved / "work/nested").rename(self.home.parent / "nested")
        # The next job cleans up by itself. A stopped job's unsaved files stay.
        self.env["ORACLE_RESUME_HOURS"] = "0"
        self.orc("assign", "edit")
        self.run_cmd(*self.job_worker)
        self.assertFalse(saved.exists())
        self.assertIn(f"removed {saved}", self.run_cmd(Orc, "logs", "2"))
        self.orc("assign", "wait")
        worker = subprocess.Popen(self.job_worker, env=self.env, cwd=self.repo)
        self.until(lambda: self.show(3)["session"] and (self.job_copy(3) / "work/edited").exists())
        self.assertIn("job is running", self.cleanup())
        self.orc("stop", 3)
        worker.wait(30)
        self.until(lambda: not list(self.units.iterdir()))
        self.assertIn("uncommitted work", self.cleanup())
        self.assertTrue((self.job_copy(3) / "work/edited").exists())
        code, out = self.on_terminal("attach", 3, say=[("RESUMED", "exit")])
        self.assertEqual(self.origin("show", self.show(3)["branch"] + ":edited"), "by job")
        self.cleanup()
        self.assertEqual(list((self.agent / "jobs").iterdir()), [])

    def test_race(self):
        self.orc("assign", "one")
        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            list(
                pool.map(lambda i: self.worker("print(42)", "--name", str(i)), range(6))
            )
        self.assertEqual(len(self.orc("runs", 1)), 1)
        self.assertEqual(self.show()["status"], "completed")

    def test_invalid(self):
        for args in (
            ("assign", ""),
            ("assign", "x", "--bad"),
            ("show", "-1"),
            ("worker", "--once", "--concurrency", "0", "--", PY),
        ):
            self.orc(*args, ok=False)
        self.assertEqual(self.orc("list"), [])


if __name__ == "__main__":
    unittest.main()
