import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hq import bridge, store, usage, worker

# Two OpenCode steps with usage, one model event, then a result line.
FAKE_OPENCODE = """#!/usr/bin/env python3
import json
def emit(event):
    print(json.dumps(dict(event, sessionID="ses_1")), flush=True)
emit({"type": "step_start", "part": {}, "model": {"providerID": "zen", "modelID": "big"}})
emit({"type": "step_finish", "part": {"reason": "tool-calls", "cost": 0.01,
      "tokens": {"input": 1000, "output": 50, "reasoning": 10, "cache": {"read": 4000, "write": 0}}}})
emit({"type": "text", "part": {"text": 'HQ_RESULT {"status":"done","summary":"ok"}'}})
emit({"type": "step_finish", "part": {"reason": "stop", "cost": 0.02,
      "tokens": {"input": 200, "output": 100, "reasoning": 0, "cache": {"read": 5000, "write": 300}}}})
"""

FAKE_CLAUDE = """#!/usr/bin/env python3
import json, sys
sys.stdin.read()
def emit(event):
    print(json.dumps(dict(event, session_id="c1")), flush=True)
emit({"type": "system", "subtype": "init", "model": "claude-opus-5-5"})
emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}})
emit({"type": "result", "subtype": "success", "is_error": False, "result": "hi",
      "total_cost_usd": 0.5, "modelUsage": {
        "claude-opus-5-5": {"inputTokens": 10, "outputTokens": 20,
            "cacheReadInputTokens": 30, "cacheCreationInputTokens": 40, "costUSD": 0.45},
        "claude-haiku-5-5": {"inputTokens": 1, "outputTokens": 2, "costUSD": 0.05}}})
"""


class Parsing(unittest.TestCase):
    def test_opencode_step(self):
        spent = usage.from_opencode({"type": "step_finish", "part": {"cost": 0.1, "tokens": {
            "input": 5, "output": 6, "reasoning": 7, "cache": {"read": 8, "write": 9}}}})
        self.assertEqual(spent, {"input": 5, "output": 6, "reasoning": 7, "cache_read": 8,
                                 "cache_write": 9, "cost": 0.1})
        self.assertEqual(usage.total(spent), 35)

    def test_ignores_other_and_empty_events(self):
        self.assertIsNone(usage.from_opencode({"type": "text", "part": {"text": "x"}}))
        self.assertIsNone(usage.from_opencode({"type": "step_finish", "part": {"reason": "stop"}}))
        self.assertIsNone(usage.from_opencode({"type": "step_finish", "part": {
            "cost": 0, "tokens": {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}}}))
        self.assertEqual(usage.from_claude({"type": "assistant"}), [])

    def test_claude_falls_back_to_run_totals(self):
        found = usage.from_claude({"type": "result", "total_cost_usd": 0.3,
                                   "usage": {"input_tokens": 4, "output_tokens": 5}})
        self.assertEqual(found, [("", {"input": 4, "output": 5, "reasoning": 0, "cache_read": 0,
                                       "cache_write": 0, "cost": 0.3})])

    def test_labels(self):
        self.assertEqual(usage.brief(0, 0), "")
        self.assertEqual(usage.brief(18200, 0.04), "18.2k tok · $0.04")
        self.assertEqual(usage.brief(2_500_000, 0.001), "2.5M tok · <$0.01")


class Recording(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name, script in (("opencode", FAKE_OPENCODE), ("claude", FAKE_CLAUDE)):
            (self.root / name).write_text(script)
            (self.root / name).chmod(0o755)
        env = patch.dict(os.environ, HQ_HOME=temp.name, HQ_OPENCODE=str(self.root / "opencode"),
                         HQ_CLAUDE=str(self.root / "claude"))
        env.start()
        self.addCleanup(env.stop)
        store.seed()

    def add_task(self, model):
        return store.execute(
            "INSERT INTO tasks(title,agent_id,directory,criteria,chosen_model) VALUES (?,1,?,?,?)",
            ("Measure", str(self.root), "numbers", model),
        )

    def add_turn(self, topic=""):
        return store.execute(
            "INSERT INTO turns(agent_id,directory,question,topic) VALUES (1,?,?,?)",
            (str(self.root), "hello", topic),
        )

    async def test_task_records_each_opencode_step_and_totals(self):
        tid = self.add_task("zen/big")
        task = dict(store.rows("SELECT * FROM tasks WHERE id=?", (tid,))[0], model="zen/big")
        with open(self.root / "log", "wb") as log:
            await worker.invoke(task, "t", "p", 10, log=log)
        rows = store.rows("SELECT * FROM usage ORDER BY id")
        self.assertEqual([(r["source"], r["ref"], r["model"]) for r in rows],
                         [("task", tid, "zen/big")] * 2)
        task = store.rows("SELECT tokens,cost FROM tasks WHERE id=?", (tid,))[0]
        self.assertEqual(task["tokens"], 1000 + 50 + 10 + 4000 + 200 + 100 + 5000 + 300)
        self.assertAlmostEqual(task["cost"], 0.03)

    async def test_chat_and_learn_turns_are_attributed(self):
        for topic, source in (("", "chat"), ("task:1", "learn")):
            turn_id = self.add_turn(topic)
            turn = dict(store.rows("SELECT * FROM turns WHERE id=?", (turn_id,))[0], model="")
            await worker.invoke(turn, "t", "p", 10, on_text=lambda _: None)
            self.assertEqual({r["source"] for r in store.rows(
                "SELECT source FROM usage WHERE ref=? AND source!='task'", (turn_id,))}, {source})
            self.assertGreater(store.rows("SELECT tokens FROM turns WHERE id=?",
                                          (turn_id,))[0]["tokens"], 0)
        self.assertEqual(store.rows("SELECT DISTINCT model FROM usage")[0]["model"], "zen/big")

    async def test_claude_records_per_model(self):
        tid = self.add_task("claude-code/opus")
        task = dict(store.rows("SELECT * FROM tasks WHERE id=?", (tid,))[0],
                    model="claude-code/opus")
        with open(self.root / "log", "wb") as log:
            await worker.invoke(task, "t", "p", 10, log=log)
        rows = store.rows("SELECT model,cost FROM usage ORDER BY model")
        self.assertEqual([r["model"] for r in rows],
                         ["claude-code/claude-haiku-5-5", "claude-code/claude-opus-5-5"])
        self.assertAlmostEqual(store.rows("SELECT cost FROM tasks")[0]["cost"], 0.5)

    def test_summary_through_bridge(self):
        tid = self.add_task("")
        spent = {"input": 10, "output": 5, "reasoning": 0, "cache_read": 0,
                 "cache_write": 0, "cost": 0.2}
        usage.record("task", tid, str(self.root), "zen/big", spent)
        usage.record("chat", self.add_turn(), "/elsewhere", "", spent)
        data = bridge.perform("usage", {"period": "all time"})
        self.assertEqual(data["periods"]["today"]["tokens"], 30)
        self.assertEqual({r["source"] for r in data["sources"]}, {"task", "chat"})
        self.assertEqual({r["model"] for r in data["models"]}, {"zen/big", "default"})
        self.assertEqual([(r["id"], r["title"]) for r in data["tasks"]], [(tid, "Measure")])
        json.dumps(data)  # Must travel over the cloud bridge.
        with patch("os.getcwd", return_value=str(self.root)):
            scoped = bridge.perform("usage", {"period": "all time", "project": True})
        self.assertEqual(scoped["periods"]["all time"]["tokens"], 15)
        with self.assertRaises(ValueError):
            bridge.perform("usage", {"period": "forever"})


if __name__ == "__main__":
    unittest.main()
