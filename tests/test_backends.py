import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import backends, routing, store, worker

# Emits Claude Code stream-json. The prompt arrives on stdin; argv is echoed for checks.
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, sys
prompt = sys.stdin.read()
sid = "c0ffee"
def emit(event):
    print(json.dumps(dict(event, session_id=sid)), flush=True)
emit({"type": "system", "subtype": "init", "model": "claude-opus-5-5"})
emit({"type": "assistant", "message": {"model": "claude-opus-5-5", "content": [
    {"type": "text", "text": "ARGS " + json.dumps(sys.argv[1:])},
    {"type": "tool_use", "name": "Bash", "input": {"command": "git push"}},
]}})
emit({"type": "assistant", "message": {"content": [{"type": "text", "text":
    "PROMPT_OK" if "Acceptance criteria" in prompt else "NO_PROMPT"}]}})
emit({"type": "assistant", "message": {"content": [{"type": "text", "text":
    'HQ_REPORT done\\nSubject: tests pass\\nHQ_END'}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": "done",
      "permission_denials": DENIALS})
"""

FAKE_OPENCODE = """#!/usr/bin/env python3
import json, sys
if sys.argv[1] == "models":
    print("test/standard")
    raise SystemExit
print("\\x1b[93m\\x1b[1m! \\x1b[0mpermission requested: bash (rm -rf build); auto-rejecting",
      file=sys.stderr, flush=True)
print(json.dumps({"type": "text", "part": {"text": 'HQ_REPORT done\\nSubject: ok\\nHQ_END'}}))
"""


class Backends(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.claude = self.root / "claude"
        self.opencode = self.root / "opencode"
        self.opencode.write_text(FAKE_OPENCODE)
        self.opencode.chmod(0o755)
        self.fake_claude([])
        env = patch.dict(os.environ, HQ_HOME=temp.name, HQ_CLAUDE=str(self.claude),
                         HQ_OPENCODE=str(self.opencode))
        env.start()
        self.addCleanup(env.stop)
        store.seed()

    def fake_claude(self, denials):
        self.claude.write_text(FAKE_CLAUDE.replace("DENIALS", repr(denials)))
        self.claude.chmod(0o755)

    def task(self, model, read_only=False):
        store.execute(
            """INSERT INTO tasks(title,agent_id,directory,criteria,chosen_model,read_only)
               VALUES('Ship',1,?,'Tests pass',?,?)""",
            (str(self.root), model, read_only),
        )
        return store.claim()

    async def test_claude_code_task_runs_and_completes(self):
        task = self.task("claude-code/opus#high")
        await worker.run_task(task, True, 10)
        row = store.rows("SELECT * FROM tasks")[0]
        self.assertEqual((row["status"], row["note"]), ("done", "tests pass"))
        self.assertEqual(row["session"], "c0ffee")
        self.assertEqual(row["reported_model"], "claude-code/claude-opus-5-5")
        log = worker.evidence(task["id"])
        self.assertIn("PROMPT_OK", log)
        self.assertIn("› Bash", log)
        args = json.loads(log.split("ARGS ", 1)[1].splitlines()[0])
        for flag, value in [("--model", "opus"), ("--effort", "high"), ("--permission-mode", "auto"),
                            ("--permission-prompts", "none"), ("--output-format", "stream-json")]:
            self.assertEqual(args[args.index(flag) + 1], value)
        self.assertNotIn("--resume", args)

    async def test_claude_modes_and_resume(self):
        task = self.task("claude-code/sonnet")
        task["session"] = "abc"
        args = backends.claude_command(task, "t", auto=False, plan=False, read_tools=False)
        self.assertEqual(args[args.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(args[args.index("--resume") + 1], "abc")
        args = backends.claude_command(task, "t", auto=True, plan=True, read_tools=True)
        self.assertEqual(args[args.index("--permission-mode") + 1], "plan")
        self.assertEqual(args[args.index("--tools") + 1], "Read,Glob,Grep")
        self.assertEqual(backends.resume_command(dict(task, launch_model="claude-code/sonnet")),
                         [str(self.claude), "--resume", "abc"])
        self.assertEqual(backends.resume_command(dict(task, chosen_model="x/y"), remote=True),
                         ["opencode", "--session", "abc"])

    async def test_claude_denial_holds_done_for_review(self):
        self.fake_claude([{"tool_name": "Bash", "tool_input": {"command": "git push origin"}}])
        await worker.run_task(self.task("claude-code/opus"), False, 10)
        row = store.rows("SELECT status,note FROM tasks")[0]
        self.assertEqual(row["status"], "review")
        self.assertEqual(row["note"], "tests pass")
        memos = [r["message"] for r in store.rows("SELECT message FROM findings ORDER BY id")]
        self.assertEqual(memos, ["tests pass", "Needs permission: Bash (git push origin)"])

    async def test_opencode_stderr_denial_is_surfaced(self):
        task = self.task("")
        await worker.run_task(task, False, 10)
        row = store.rows("SELECT status,note FROM tasks")[0]
        self.assertEqual(row["status"], "review")
        memo = store.rows("SELECT message FROM findings WHERE status='needs-you'")[0]
        self.assertIn("bash (rm -rf build)", memo["message"])
        self.assertNotIn("\x1b", worker.evidence(task["id"]))

    async def test_claude_error_blocks(self):
        self.claude.write_text("""#!/usr/bin/env python3
import json, sys
sys.stdin.read()
print(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                  "result": "Not logged in", "session_id": "x"}))
raise SystemExit(1)
""")
        await worker.run_task(self.task("claude-code/opus"), False, 10)
        row = store.rows("SELECT status,note FROM tasks")[0]
        self.assertEqual((row["status"], row["note"]), ("blocked", "Not logged in"))
        memo = store.rows("SELECT * FROM findings")[0]
        self.assertEqual(memo["message"], "Session ended without a report")
        self.assertIn("Not logged in", memo["memo"])

    def test_routing_lists_claude_but_routes_automatically_to_opencode(self):
        models = routing.available_models(self.root)
        self.assertEqual(models[:4], [f"claude-code/{m}" for m in backends.CLAUDE_MODELS])
        self.assertIn("test/standard", models)
        self.assertEqual(routing.route("complex", "", models)[0], "test/standard")
        self.assertEqual(routing.route("simple", "claude-code/opus-x", models)[0],
                         "claude-code/opus-x")
        self.assertEqual(routing.route("simple", "test/standard", models)[0], "test/standard")
        with self.assertRaises(ValueError):
            routing.route("simple", "test/missing", models)
