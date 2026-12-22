"""Models: passed through as chosen, labelled exactly as the session reports, effort only if chosen."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import backends, chat, routing, store, worker
from hq.ui import HQ, work_model

# Reports the exact CLI arguments in its report subject so tests can read the command.
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, sys
sys.stdin.read()
def emit(event):
    print(json.dumps(dict(event, session_id="s1")), flush=True)
emit({"type": "system", "subtype": "init", "model": "claude-opus-5-5"})
if "Headquarters · HQ" in sys.argv:
    assert sys.argv[sys.argv.index("--permission-mode") + 1] == "acceptEdits"
text = REPLY if "Headquarters · HQ" in sys.argv else (
    "HQ_REPORT done\\nSubject: ARGS " + " ".join(sys.argv[1:]) + "\\nHQ_END")
emit({"type": "assistant", "message": {"model": "claude-opus-5-5",
      "content": [{"type": "text", "text": text}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": "ok"})
"""


class Models(unittest.IsolatedAsyncioTestCase):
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

    def test_effort_flag_only_when_chosen(self):
        args = self.command("claude-code/opus")
        self.assertEqual(args[args.index("--model") + 1], "opus")
        self.assertNotIn("--effort", args)
        for level in ("low", "high", "some-new-level"):  # Claude Code validates it, not HQ.
            args = self.command(store.model_id(f"claude-code/claude-sonnet-5-5#{level}"))
            self.assertEqual(args[args.index("--model") + 1], "claude-sonnet-5-5")
            self.assertEqual(args[args.index("--effort") + 1], level)
        self.assertEqual(store.model_id("test/fast#low"), "test/fast#low")  # OpenCode variant

    def test_labels_are_exactly_what_was_chosen_or_reported(self):
        self.assertEqual(backends.label("claude-code/opus"), "claude-code/opus")
        self.assertEqual(backends.label("claude-code/opus", "claude-code/claude-opus-5-5"),
                         "claude-code/claude-opus-5-5")
        self.assertEqual(backends.label("claude-code/opus#max", "claude-code/claude-opus-5-5"),
                         "claude-code/claude-opus-5-5#max")
        self.assertEqual(backends.label("test/fast#low"), "test/fast#low")
        self.assertEqual(backends.label(""), "OpenCode default")

    async def test_task_without_effort_uses_the_cli_default(self):
        store.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,chosen_model)
                         VALUES('Ship',1,?,'ok','claude-code/opus')""", (str(self.root),))
        await worker.run_task(store.claim(), False, 10)
        row = store.rows("SELECT * FROM tasks")[0]
        self.assertIn("--model opus --name", row["note"])
        self.assertNotIn("--effort", row["note"])
        self.assertEqual(work_model(row), "claude-code/claude-opus-5-5")  # as the session reported

    async def test_chat_gets_the_live_list_and_its_pick_reaches_the_cli(self):
        with patch("hq.routing.opencode_models", return_value=["oc/fast", "oc/deep"]):
            routing._CACHE.clear()
            view = chat.state(dict(directory=str(self.root), agent_id=1, id=0))
        self.assertEqual(view["models"], {"opencode": ["oc/fast", "oc/deep"],
                                          "claude_code": "available"})
        self.reply('HQ_TASK {"title":"Do X","criteria":"X done","model":"claude-code/claude-opus-5-5#low"}')
        chat.send(1, str(self.root), "Do X")
        await chat.run_turn(store.claim_turn(), 10)
        self.assertIn("claude-code/claude-opus-5-5#low · Do X",
                      store.rows("SELECT answer FROM turns")[0]["answer"])
        task = store.claim()
        self.assertEqual(store.rows("SELECT picked_by FROM tasks")[0]["picked_by"], "HQ chat")
        await worker.run_task(task, False, 10)
        row = store.rows("SELECT * FROM tasks")[0]
        self.assertIn("--model claude-opus-5-5 --name", row["note"])
        self.assertIn("--effort low", row["note"])

    async def test_picker_takes_a_typed_claude_code_name_in_one_step(self):
        app = HQ()
        with patch("hq.ui.available_models", return_value=["oc/fast"]):
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.press("i", "ctrl+t", *"claude-code/opus", "enter")
                await pilot.pause()
                self.assertEqual(app.roles[1]["model"], "claude-code/opus")
                self.assertIn("claude-code/opus", str(app.query_one("#role").renderable))


if __name__ == "__main__":
    unittest.main()
