"""Model version and effort: parsing, the medium default, and a user's choice reaching the CLI."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import backends, chat, store, worker
from hq.ui import HQ, work_model

# Records argv as an HQ result so the test can read the exact CLI command.
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, sys
sys.stdin.read()
def emit(event):
    print(json.dumps(dict(event, session_id="s1")), flush=True)
emit({"type": "system", "subtype": "init", "model": "claude-opus-5-5"})
text = REPLY if "--permission-mode" in sys.argv and "plan" in sys.argv else (
    'HQ_RESULT {"status":"done","summary":"ARGS ' + " ".join(sys.argv[1:]) + '"}')
emit({"type": "assistant", "message": {"model": "claude-opus-5-5",
      "content": [{"type": "text", "text": text}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": "ok"})
"""


def flag(args, name):
    return args[args.index(name) + 1]


class ModelEffort(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.claude = self.root / "claude"
        self.reply("Noted.")
        # OpenCode must never run here: a missing binary fails loudly instead.
        env = patch.dict(os.environ, HQ_HOME=temp.name, HQ_CLAUDE=str(self.claude),
                         HQ_OPENCODE=str(self.root / "no-opencode"))
        env.start()
        self.addCleanup(env.stop)
        store.seed()
        store.execute("UPDATE agents SET model='claude-code/opus' WHERE id=1")

    def reply(self, text):
        self.claude.write_text(FAKE_CLAUDE.replace("REPLY", repr(text)))
        self.claude.chmod(0o755)

    def command(self, model):
        task = {"model": model, "session": ""}
        return backends.claude_command(task, "t", auto=False, plan=False, read_tools=False)

    def test_effort_is_parsed_from_the_model_string(self):
        self.assertEqual(backends.split("claude-code/claude-opus-5-5#low"),
                         ("claude-code/claude-opus-5-5", "low"))
        for level in backends.EFFORTS:
            model = store.model_id(f"claude-code/claude-sonnet-5-5#{level}")
            self.assertEqual(backends.effort(model), level)
            args = self.command(model)
            self.assertEqual((flag(args, "--model"), flag(args, "--effort")),
                             ("claude-sonnet-5-5", level))
        with self.assertRaises(ValueError):
            store.model_id("claude-code/opus#turbo")
        # OpenCode variants are model-specific and pass through unchanged.
        self.assertEqual(store.model_id("test/fast#low"), "test/fast#low")
        self.assertEqual(backends.effort("test/fast"), "")

    def test_labels_name_the_full_version_and_effort(self):
        self.assertEqual(backends.label("claude-code/claude-opus-5-5#low"), "Opus 5.5 · low")
        self.assertEqual(backends.label("claude-code/opus"), "Opus 5.5 · medium")
        self.assertEqual(backends.label("claude-code/opus#max", "claude-code/claude-opus-5-5"),
                         "Opus 5.5 · max")
        self.assertEqual(backends.label("claude-code/claude-fable-5-2"), "Fable 5.2 · medium")
        self.assertEqual(backends.label("test/fast#low"), "test/fast#low")
        self.assertEqual(backends.label(""), "OpenCode default")

    def test_no_effort_chosen_runs_at_medium_never_max(self):
        self.assertEqual(backends.DEFAULT_EFFORT, "medium")
        for name in (*backends.CLAUDE_MODELS, *backends.ALIASES):
            args = self.command(backends.CLAUDE + name)
            self.assertEqual(flag(args, "--effort"), "medium", name)

    async def test_task_and_chat_turn_without_effort_run_at_medium(self):
        store.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,chosen_model)
                         VALUES('Ship',1,?,'ok','claude-code/opus')""", (str(self.root),))
        await worker.run_task(store.claim(), False, 10)
        note = store.rows("SELECT note FROM tasks")[0]["note"]
        self.assertIn("--model opus --effort medium", note)

        seen = []
        real = backends.claude_command

        def spy(task, *a, **k):
            seen.append(real(task, *a, **k))
            return seen[-1]

        store.execute("UPDATE agents SET model='claude-code/claude-opus-5-5' WHERE id=1")
        self.reply("Hi.")
        chat.send(1, str(self.root), "Hello")
        with patch.object(backends, "claude_command", spy):
            await chat.run_turn(store.claim_turn(), 10)
        self.assertEqual(flag(seen[0], "--effort"), "medium")
        self.assertEqual(flag(seen[0], "--model"), "claude-opus-5-5")

    async def test_user_chosen_model_and_effort_reach_the_cli(self):
        line = ('HQ_TASK {"title":"Do X","criteria":"X done",'
                '"model":"claude-code/claude-opus-5-5#low"}')
        self.reply(line)
        chat.send(1, str(self.root), "Do X with an Opus 5.5 low-effort agent")
        await chat.run_turn(store.claim_turn(), 10)
        answer = store.rows("SELECT answer FROM turns")[0]["answer"]
        self.assertIn("Opus 5.5 · low · Do X", answer)
        task = store.claim()
        self.assertEqual(task["model"], "claude-code/claude-opus-5-5#low")
        self.assertEqual(work_model(task), "Opus 5.5 · low")
        await worker.run_task(task, False, 10)
        row = store.rows("SELECT * FROM tasks")[0]
        self.assertIn("--model claude-opus-5-5 --effort low", row["note"])
        self.assertEqual(work_model(row), "Opus 5.5 · low")

    async def test_bad_effort_in_assignment_is_rejected(self):
        self.reply('HQ_TASK {"title":"Do X","criteria":"ok","model":"claude-code/opus#turbo"}')
        chat.send(1, str(self.root), "Do X with turbo effort")
        await chat.run_turn(store.claim_turn(), 10)
        self.assertFalse(store.rows("SELECT * FROM tasks"))
        self.assertIn("effort must be one of", store.rows("SELECT answer FROM turns")[0]["answer"])

    async def test_chat_picker_sets_model_and_effort(self):
        models = [backends.CLAUDE + m for m in backends.CLAUDE_MODELS]
        app = HQ()
        with patch("hq.ui.available_models", return_value=models):
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.press("i", "ctrl+t", *"opus-5", "enter")
                self.assertEqual(str(app.screen.query_one(".heading").renderable),
                                 "Opus 5.5 · Effort")
                await pilot.press("down", "down", "enter")  # medium → xhigh
                await pilot.pause()
                self.assertEqual(app.roles[1]["model"], "claude-code/claude-opus-5-5#xhigh")
                self.assertIn("Opus 5.5 · xhigh", str(app.query_one("#role").renderable))
                # Re-opening starts at the current effort; Enter keeps it.
                await pilot.press("ctrl+t", *"sonnet", "enter", "enter")
                await pilot.pause()
                self.assertEqual(app.roles[1]["model"], "claude-code/claude-sonnet-5-5#xhigh")


if __name__ == "__main__":
    unittest.main()
