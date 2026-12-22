import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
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
emit({"type": "text", "part": {"text": 'HQ_REPORT done\\nSubject: ok\\nHQ_END'}})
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

# Behaves like Claude Code 2.1.352 (checked against the real CLI): a resumed session's
# modelUsage and total_cost_usd include its earlier runs; model_usage_since_last_result
# is this run only; SIGINT ends the run with a result, SIGTERM without one. Each call
# costs 10 input, 100 cache read, 20 cache write, 5 output and $0.01; the stream shows
# output as a placeholder, as the real CLI does. The prompt is a JSON spec.
FAKE_CLAUDE_SESSION = r"""#!/usr/bin/env python3
import json, os, signal, sys, time
args = sys.argv[1:]
spec = json.loads(sys.stdin.read())
session = args[args.index("--resume") + 1] if "--resume" in args else spec.get("session", "s1")
state = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state-" + session)
keys = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens", "costUSD")
saved = json.load(open(state)) if os.path.exists(state) else dict.fromkeys(keys, 0)
calls_before = saved["inputTokens"] // 10
if not spec.get("restores", True):
    saved = dict.fromkeys(keys, 0)
run = dict.fromkeys(keys, 0)

def emit(event):
    print(json.dumps(dict(event, session_id=session)), flush=True)

def finish(subtype="success"):
    total = {k: saved[k] + run[k] for k in keys}
    json.dump({k: total[k] if spec.get("restores", True) else run[k] for k in keys}, open(state, "w"))
    result = {"type": "result", "subtype": subtype, "is_error": subtype != "success",
              "result": "ok", "total_cost_usd": total["costUSD"],
              "modelUsage": {"claude-opus-5-5": total}}
    if spec.get("per_run", True):
        result["model_usage_since_last_result"] = {"claude-opus-5-5": run}
    emit(result)
    sys.exit(0)

def on_interrupt(*_):
    if spec.get("report_on_interrupt", True):
        finish("error_during_execution")
    sys.exit(130)

signal.signal(signal.SIGINT, on_interrupt)
emit({"type": "system", "subtype": "init", "model": "claude-opus-5-5",
      "claude_code_version": spec.get("version", "2.1.352")})
for n, text in enumerate(spec.get("texts", ["hi"])):
    message = {"id": "msg_%s_%d" % (session, calls_before + n), "model": "claude-opus-5-5",
               "usage": {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 100,
                         "cache_creation_input_tokens": 20}}
    for block in ({"type": "thinking", "thinking": ""}, {"type": "text", "text": text}):
        emit({"type": "assistant", "message": dict(message, content=[block])})
    for key, value in zip(keys, (10, 5, 100, 20, 0.01)):
        run[key] += value
if spec.get("hang"):
    time.sleep(30)
finish()
"""

CALL = {"input": 10, "output": 5, "reasoning": 0, "cache_read": 100, "cache_write": 20}
NEEDS_YOU = "HQ_REPORT needs-you\nSubject: Which option?\nTwo options; I stopped for your choice.\nHQ_END"


def spent(**values):
    return usage.empty() | values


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
        run = usage.ClaudeRun()
        run.observe({"type": "assistant"})
        self.assertEqual(run.entries(lambda model: usage.empty()), [])

    def test_claude_falls_back_to_run_totals(self):
        run = usage.ClaudeRun()
        run.observe({"type": "result", "total_cost_usd": 0.3,
                     "usage": {"input_tokens": 4, "output_tokens": 5}})
        self.assertEqual(run.entries(lambda model: usage.empty()),
                         [("", {"input": 4, "output": 5, "reasoning": 0, "cache_read": 0,
                                "cache_write": 0, "cost": 0.3, "calls": 1}, "run")])

    def test_resumed_claude_run_counts_only_its_own_usage(self):
        # A resumed run from Claude Code 2.1.352: modelUsage carries the earlier run too.
        run = usage.ClaudeRun()
        run.observe({"type": "result", "session_id": "e8a5", "total_cost_usd": 0.0135194,
                     "modelUsage": {"claude-sonnet-5-5": {
                         "inputTokens": 6, "outputTokens": 9, "cacheReadInputTokens": 6574,
                         "cacheCreationInputTokens": 3190, "costUSD": 0.0135194}},
                     "model_usage_since_last_result": {"claude-sonnet-5-5": {
                         "inputTokens": 4, "outputTokens": 4, "cacheReadInputTokens": 4873,
                         "cacheCreationInputTokens": 17, "costUSD": 0.000603}}})
        self.assertEqual(run.session, "e8a5")
        [(model, found, basis)] = run.entries(lambda model: self.fail("nothing to subtract"))
        self.assertEqual((model, basis), ("claude-sonnet-5-5", "run"))
        self.assertEqual(found, spent(input=4, output=4, cache_read=4873, cache_write=17,
                                      cost=0.000603, calls=1))

    def test_session_totals_are_reduced_by_recorded_usage(self):
        result = {"type": "result", "modelUsage": {"m": {
            "inputTokens": 30, "outputTokens": 15, "cacheReadInputTokens": 300,
            "cacheCreationInputTokens": 60, "costUSD": 0.03}}}
        earlier = spent(input=20, output=10, cache_read=200, cache_write=40, cost=0.02)
        for version, expected in (("2.1.300", spent(input=10, output=5, cache_read=100,
                                                    cache_write=20, cost=0.01)),
                                  (None, spent(input=10, output=5, cache_read=100,
                                               cache_write=20, cost=0.01)),
                                  ("2.1.200", usage._per_model(result["modelUsage"])["m"])):
            run = usage.ClaudeRun()
            run.observe({"type": "system", "subtype": "init", "claude_code_version": version})
            run.observe(result)
            [(_, found, _)] = run.entries(lambda model: earlier)
            found.pop("calls")
            for key in usage.FIELDS:
                self.assertEqual(found[key], expected[key], (version, key))
            self.assertAlmostEqual(found["cost"], expected["cost"])
        # A total below what was recorded means the CLI restarted its count.
        run = usage.ClaudeRun()
        run.observe(result)
        [(_, found, _)] = run.entries(lambda model: spent(input=99))
        self.assertEqual(found["input"], 30)

    def test_unreported_calls_are_partial_and_counted_once(self):
        run = usage.ClaudeRun()
        message = {"model": "m", "usage": {"input_tokens": 3, "output_tokens": 1,
                                           "cache_read_input_tokens": 50,
                                           "cache_creation_input_tokens": 7}}
        for mid in ("a", "a", "b"):  # Repeated per content block, one usage per message.
            run.observe({"type": "assistant", "message": dict(message, id=mid)})
        run.observe({"type": "result", "model_usage_since_last_result": {}})  # Zeroed report.
        self.assertEqual(run.entries(lambda model: usage.empty()), [
            ("m", spent(input=6, output=2, cache_read=100, cache_write=14, calls=2), "partial")])
        run.observe({"type": "result", "model_usage_since_last_result": {"m": {
            "inputTokens": 6, "outputTokens": 40, "cacheReadInputTokens": 100,
            "cacheCreationInputTokens": 14, "costUSD": 0.2}}})
        run.observe({"type": "assistant", "message": dict(message, id="c")})
        self.assertEqual(run.entries(lambda model: usage.empty()), [
            ("m", spent(input=6, output=40, cache_read=100, cache_write=14, cost=0.2, calls=2), "run"),
            ("m", spent(input=3, output=1, cache_read=50, cache_write=7, calls=1), "partial")])

    def test_labels(self):
        self.assertEqual(usage.brief(0, 0), "")
        self.assertEqual(usage.brief(18200, 0.04), "18.2k tok · $0.04")
        self.assertEqual(usage.brief(2_500_000, 0.001), "2.5M tok · <$0.01")


class Recording(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name, script in (("opencode", FAKE_OPENCODE), ("claude", FAKE_CLAUDE),
                             ("claude-session", FAKE_CLAUDE_SESSION)):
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

    async def run_claude(self, tid, spec, report=None, **extra):
        """One task run through the session-keeping fake Claude Code."""
        task = dict(store.rows("SELECT * FROM tasks WHERE id=?", (tid,))[0],
                    model="claude-code/opus", **extra)
        with (patch.dict(os.environ, HQ_CLAUDE=str(self.root / "claude-session")),
              open(self.root / "log", "ab") as log):
            await worker.invoke(task, "t", json.dumps(spec), 20, log=log, report=report)

    def rows(self):
        return store.rows("SELECT * FROM usage ORDER BY id")

    def assertCall(self, row, calls=1, cost=0.01, **values):
        self.assertEqual({k: row[k] for k in CALL}, CALL | values)
        self.assertAlmostEqual(row["cost"], cost)
        self.assertEqual(row["calls"], calls)

    async def test_task_records_each_opencode_step_and_totals(self):
        tid = self.add_task("zen/big")
        task = dict(store.rows("SELECT * FROM tasks WHERE id=?", (tid,))[0], model="zen/big")
        with open(self.root / "log", "wb") as log:
            await worker.invoke(task, "t", "p", 10, log=log)
        rows = store.rows("SELECT * FROM usage ORDER BY id")
        self.assertEqual([(r["source"], r["ref"], r["model"]) for r in rows],
                         [("task", tid, "zen/big")] * 2)
        self.assertEqual({(r["session"], r["basis"], r["calls"]) for r in rows}, {("ses_1", "step", 1)})
        task = store.rows("SELECT tokens,cost FROM tasks WHERE id=?", (tid,))[0]
        self.assertEqual(task["tokens"], 1000 + 50 + 10 + 4000 + 200 + 100 + 5000 + 300)
        self.assertAlmostEqual(task["cost"], 0.03)

    async def test_replayed_steps_do_not_increment_task_twice(self):
        tid = self.add_task("zen/big")
        task = dict(store.rows("SELECT * FROM tasks WHERE id=?", (tid,))[0], model="zen/big")
        (self.root / "opencode").write_text(FAKE_OPENCODE.replace(
            '"reason": "tool-calls"', '"id": "p1", "reason": "tool-calls"').replace(
            '"reason": "stop"', '"id": "p2", "reason": "stop"'))
        with open(self.root / "log", "wb") as log:
            for _ in range(2):
                await worker.invoke(task, "t", "p", 10, log=log)
        self.assertEqual(len(self.rows()), 2)
        self.assertAlmostEqual(store.rows("SELECT cost FROM tasks")[0]["cost"], .03)

    async def test_chat_turns_are_attributed(self):
        turn_id = self.add_turn()
        turn = dict(store.rows("SELECT * FROM turns WHERE id=?", (turn_id,))[0], model="")
        await worker.invoke(turn, "t", "p", 10, on_text=lambda _: None)
        self.assertEqual({r["source"] for r in store.rows(
            "SELECT source FROM usage WHERE ref=? AND source!='task'", (turn_id,))}, {"chat"})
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

    async def test_resumed_claude_session_records_each_run_once(self):
        tid = self.add_task("claude-code/opus")
        await self.run_claude(tid, {"texts": ["one", "two"]})
        await self.run_claude(tid, {"texts": ["three"]})  # Resumes session s1.
        first, second = self.rows()
        self.assertEqual((first["session"], second["session"]), ("s1", "s1"))
        self.assertEqual((first["basis"], second["basis"]), ("run", "run"))
        self.assertCall(first, calls=2, cost=0.02, input=20, output=10, cache_read=200, cache_write=40)
        self.assertCall(second)  # Not the session's running total of three calls.
        task = store.rows("SELECT tokens,cost FROM tasks WHERE id=?", (tid,))[0]
        self.assertEqual(task["tokens"], 3 * sum(CALL.values()))
        self.assertAlmostEqual(task["cost"], 0.03)

    async def test_cli_reporting_only_session_totals(self):
        tid = self.add_task("claude-code/opus")
        for _ in range(2):  # Newer CLI without per-run figures: subtract what was recorded.
            await self.run_claude(tid, {"per_run": False, "version": "2.1.300"})
        self.assertEqual(len(self.rows()), 2)
        for row in self.rows():
            self.assertCall(row)
        older = self.add_task("claude-code/opus")  # Before 2.1.277 totals started at zero.
        for _ in range(2):
            await self.run_claude(older, {"per_run": False, "restores": False,
                                          "version": "2.1.200", "session": "old"})
        for row in store.rows("SELECT * FROM usage WHERE ref=?", (older,)):
            self.assertCall(row)

    async def test_decision_gate_keeps_the_interrupted_runs_usage(self):
        tid = self.add_task("claude-code/opus")
        report = []
        started = asyncio.get_running_loop().time()
        await self.run_claude(tid, {"texts": [NEEDS_YOU], "hang": True}, report=report)
        self.assertLess(asyncio.get_running_loop().time() - started, 10)
        self.assertEqual(report, [NEEDS_YOU.removesuffix("\nHQ_END")])
        [row] = self.rows()
        self.assertEqual(row["basis"], "run")
        self.assertCall(row)

    async def test_stopped_run_records_usage_reported_on_interrupt(self):
        for spec, basis, values in (({}, "run", {}),
                                    ({"report_on_interrupt": False}, "partial",
                                     {"output": 1, "cost": 0})):
            tid = self.add_task("claude-code/opus")
            marker = f"working on {tid}"
            job = asyncio.create_task(self.run_claude(
                tid, {"texts": [marker], "hang": True, "session": f"s{tid}"} | spec))
            for _ in range(100):
                await asyncio.sleep(0.05)
                log = self.root / "log"
                if log.exists() and marker.encode() in log.read_bytes():
                    break
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
            [row] = store.rows("SELECT * FROM usage WHERE ref=?", (tid,))
            self.assertEqual(row["basis"], basis)
            self.assertCall(row, **values)
            self.assertEqual(store.rows("SELECT tokens FROM tasks WHERE id=?", (tid,))[0]["tokens"],
                             usage.total(dict(CALL, **{k: v for k, v in values.items() if k != "cost"})))

    async def test_worktree_usage_belongs_to_its_project(self):
        tid = self.add_task("claude-code/opus")
        await self.run_claude(tid, {}, project="/projects/app")
        self.assertEqual(self.rows()[0]["directory"], "/projects/app")

    def test_review_and_historical_sources_are_counted_once(self):
        from io import StringIO

        from rich.console import Console

        from hq.ui import usage_tables

        review = self.add_turn()
        store.execute("UPDATE turns SET mode='coordinate' WHERE id=?", (review,))
        entries = [("chat", review, "/app"), ("chat", self.add_turn(), "/app"),
                   ("learn", self.add_turn("task:1"), "/other"), ("task", self.add_task(""), "/app/sub")]
        for source, ref, directory in entries:
            usage.record(source, ref, directory, "model", usage.empty() | {"output": 12, "reasoning": 5})
        data = usage.summary(store.rows, "all time")
        self.assertEqual({r["source"]: r["tokens"] for r in data["sources"]},
                         {"review": 17, "chat": 17, "task": 17, "learn": 17})
        self.assertEqual({r["directory"]: r["tokens"] for r in data["projects"]},
                         {"/app": 34, "/app/sub": 17, "/other": 17})
        self.assertEqual(data["periods"]["all time"]["tokens"], 68)
        scoped = usage.summary(store.rows, "all time", "/app")
        self.assertEqual({r["source"] for r in scoped["sources"]}, {"review", "chat", "task"})
        self.assertEqual(len(scoped["projects"]), 2)
        for width in (50, 140):
            out = StringIO()
            Console(file=out, width=width).print(usage_tables(data | {"pending": 2}, "all projects", width))
            for value in ("Output 48", "Reasoning 20", "Learn (removed)", "Automatic reviews",
                          "By project", "HQ-wide pending writes 2"):
                self.assertIn(value, out.getvalue())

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
        with self.assertRaises(ValueError):
            bridge.perform("usage", {"period": "today", "today": "1' OR '1'='1"})


# Snapshots HQ stored for one resumed chat session before this fix (live HQ, session
# 714eb366): Claude Code's running totals as (input, output, cache read, cache write, cost).
SNAPSHOTS = [(2, 495, 11687, 34179, 0.2856774), (4, 667, 21247, 89304, 0.7320374),
             (10, 1775, 220232, 92478, 0.8194104), (16, 2145, 357799, 94753, 0.8725478),
             (20, 2774, 500392, 97676, 0.9370464), (36, 8493, 1140696, 112643, 1.2992872),
             (40, 8809, 1320455, 116804, 1.374863), (44, 9153, 1507108, 119589, 1.4413696)]


class Migration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name))

    def legacy(self, ref, model, values, source="chat"):
        """Insert a row exactly as the previous worker did."""
        table = "tasks" if source == "task" else "turns"
        with store.connect() as db:
            db.execute("""INSERT INTO usage(source,ref,directory,model,input,output,reasoning,
                cache_read,cache_write,cost) VALUES (?,?,'/p',?,?,?,0,?,?,?)""",
                       (source, ref, model, *values))
            db.execute(f"UPDATE {table} SET tokens=tokens+?,cost=cost+? WHERE id=?",
                       (sum(values[:4]), values[4], ref))

    def turn(self, session, task_id=None, topic=""):
        return store.execute("""INSERT INTO turns(agent_id,directory,question,session,task_id,topic)
                                VALUES (1,'/p','q',?,?,?)""", (session, task_id, topic))

    def test_session_totals_become_per_run_rows(self):
        store.seed()
        opus = "claude-code/claude-opus-5-5"
        turns = [self.turn("714eb366") for _ in SNAPSHOTS]
        for ref, snapshot in zip(turns[:-1], SNAPSHOTS):
            self.legacy(ref, opus, snapshot)
        self.legacy(turns[0], "zen/big", (1, 2, 3, 4, 0.5))  # An OpenCode step stays as is.
        orphan = self.turn("")
        self.legacy(orphan, opus, (1, 1, 1, 1, 0.1))  # No session to compare with.
        store.seed()
        store.seed()  # Idempotent.
        # A worker started before the update records one more running total.
        self.legacy(turns[-1], opus, SNAPSHOTS[-1])
        store.seed()
        rows = store.rows("SELECT * FROM usage WHERE model=? AND session='714eb366' ORDER BY id",
                          (opus,))
        previous = (0, 0, 0, 0, 0.0)
        for row, snapshot, ref in zip(rows, SNAPSHOTS, turns):
            expected = [now - before for now, before in zip(snapshot, previous)]
            self.assertEqual([row[k] for k in ("input", "output", "cache_read", "cache_write")],
                             expected[:4])
            self.assertAlmostEqual(row["cost"], expected[4])
            self.assertEqual((row["basis"], row["ref"]), ("migrated", ref))
            turn = store.rows("SELECT tokens,cost FROM turns WHERE id=?", (ref,))[0]
            self.assertEqual(turn["tokens"], sum(expected[:4]) + (10 if ref == turns[0] else 0))
            previous = snapshot
        # The second run's call, read independently from Claude Code's transcript.
        self.assertEqual([rows[1][k] for k in ("input", "output", "cache_read", "cache_write")],
                         [2, 172, 9560, 55125])
        self.assertEqual(len(rows), len(SNAPSHOTS))
        self.assertAlmostEqual(sum(r["cost"] for r in rows), SNAPSHOTS[-1][4])
        self.assertEqual(store.rows("SELECT basis,input FROM usage WHERE model='zen/big'"),
                         [{"basis": "step", "input": 1}])
        self.assertEqual(store.rows("SELECT basis,input FROM usage WHERE ref=?", (orphan,)),
                         [{"basis": "legacy", "input": 1}])

    def test_linked_on_linked_work_shares_the_tasks_session(self):
        store.seed()
        sonnet = "claude-code/claude-sonnet-5-5"
        tid = store.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,session)
                               VALUES ('T',1,'/p','c','sess-t')""")
        self.legacy(tid, sonnet, (10, 10, 100, 10, 0.1), source="task")
        linked = self.turn("", task_id=tid, topic=f"task:{tid}")
        self.legacy(linked, sonnet, (12, 15, 250, 11, 0.13))
        restarted = self.turn("", task_id=tid, topic=f"task:{tid}")
        self.legacy(restarted, sonnet, (3, 3, 30, 3, 0.03))  # Lower total: counted afresh.
        store.seed()
        values = [(r["ref"], r["input"], r["output"], r["cache_read"], r["cache_write"], r["basis"])
                  for r in store.rows("SELECT * FROM usage ORDER BY id")]
        self.assertEqual(values, [(tid, 10, 10, 100, 10, "migrated"),
                                  (linked, 2, 5, 150, 1, "migrated"),
                                  (restarted, 3, 3, 30, 3, "migrated")])
        self.assertAlmostEqual(store.rows("SELECT cost FROM turns WHERE id=?", (linked,))[0]["cost"], 0.03)

    def test_handoffs_from_older_schema_accept_inserts(self):
        # unixepoch() needs SQLite 3.38; this host's Python may ship an older SQLite.
        with sqlite3.connect(self.home / "hq.db") as db:
            db.execute("""CREATE TABLE handoffs (
                id INTEGER PRIMARY KEY, root INTEGER NOT NULL REFERENCES turns(id),
                task INTEGER NOT NULL REFERENCES tasks(id), payload TEXT NOT NULL,
                created INTEGER DEFAULT (unixepoch()), turn INTEGER REFERENCES turns(id))""")
        store.seed()
        sql = store.rows("SELECT sql FROM sqlite_master WHERE name='handoffs'")[0]["sql"]
        self.assertNotIn("unixepoch", sql)
        self.assertTrue(store.rows("SELECT 1 FROM sqlite_master WHERE name='pending_handoffs'"))
        root = self.turn("")
        tid = store.execute("INSERT INTO tasks(title,agent_id,directory,criteria) VALUES ('T',1,'/p','c')")
        store.execute("INSERT INTO handoffs(root,task,payload) VALUES (?,?,'{}')", (root, tid))
        created = store.rows("SELECT created FROM handoffs")[0]["created"]
        self.assertLess(abs(created - datetime.now(timezone.utc).timestamp()), 60)


class Periods(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, HQ_HOME=temp.name, HQ_OPENCODE="/bin/false"))
        self.enterContext(patch("hq.ui.ensure_worker"))
        store.seed()
        now = datetime.now(timezone.utc)
        self.day_start = usage.local_day_start()
        # (age, directory, input, cost, basis); each row also has 2x input in cache reads.
        self.data = [(timedelta(0), "/p", 1_200, 0.5, "run"),
                     (timedelta(days=3), "/p/sub", 34_000, 1.25, "partial"),
                     (timedelta(days=20), "/pq", 560_000, 0.004, "step"),
                     (timedelta(days=60), "/p", 7_800_000, 3.0, "run")]
        for age, directory, tokens, cost, basis in self.data:
            store.execute("""INSERT INTO usage(at,source,ref,directory,model,input,cache_read,
                cost,calls,basis) VALUES (?,?,?,?,?,?,?,?,3,?)""",
                          ((now - age).strftime("%Y-%m-%d %H:%M:%S"), "task", 1, directory,
                           "m", tokens, 2 * tokens, cost, basis))
        stamp = lambda age: (now - age).strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
        self.windows = {"today": lambda age: stamp(age) >= self.day_start,
                        "7 days": lambda age: age <= timedelta(days=7),
                        "30 days": lambda age: age <= timedelta(days=30),
                        "all time": lambda age: True}

    def expected(self, period, project=False):
        rows = [r for r in self.data if self.windows[period](r[0]) and
                (not project or r[1] == "/p" or r[1].startswith("/p/"))]
        return {"calls": 3 * len(rows), "input": sum(r[2] for r in rows),
                "cache_read": sum(2 * r[2] for r in rows), "tokens": sum(3 * r[2] for r in rows),
                "cost": sum(r[3] for r in rows), "partial": sum(r[4] == "partial" for r in rows)}

    def test_periods_and_project_scope_match_independent_sums(self):
        for project in (False, True):
            data = usage.summary(store.rows, "30 days", "/p" if project else None,
                                 day_start=self.day_start)
            for period in usage.PERIODS:
                found = data["periods"][period]
                expected = self.expected(period, project)
                self.assertEqual({k: found[k] for k in expected if k != "cost"},
                                 {k: v for k, v in expected.items() if k != "cost"}, period)
                self.assertAlmostEqual(found["cost"], expected["cost"])
        self.assertEqual(usage.summary(store.rows, "today", "/p/")["periods"]["all time"]["input"],
                         1_200 + 34_000 + 7_800_000)

    async def test_usage_screen_shows_the_sql_totals_for_each_period(self):
        from hq.ui import HQ, Usage

        def screen_rows(app):
            text = "\n".join(strip.text for strip in app.screen._compositor.render_strips())
            found = {}
            for line in text.splitlines():
                line = line.strip(" │")
                for period in usage.PERIODS:
                    if line.startswith(period + " ") and period not in found:
                        found[period] = line[len(period):].split()[:8]
            return text, found

        with patch("os.getcwd", return_value=str(self.root)):
            app = HQ()
            async with app.run_test(size=(150, 60)) as pilot:
                app.push_screen(Usage())
                for key, period in (("t", "today"), ("w", "7 days"), ("m", "30 days"),
                                    ("a", "all time")):
                    await pilot.press(key)
                    await pilot.pause(0.2)
                    text, shown = screen_rows(app)
                    self.assertIn(f"breakdowns for {period}", text)
                    sql = store.rows(f"""SELECT coalesce(sum(calls),0) c,coalesce(sum(input),0) i,
                        coalesce(sum(cache_read),0) r,coalesce(sum(cache_write),0) w,
                        coalesce(sum(output),0) o,coalesce(sum(reasoning),0) g,
                        coalesce(sum(input+output+reasoning+cache_read+cache_write),0) t,
                        coalesce(sum(cost),0) cost FROM usage
                        WHERE {"at>=?" if period == "today" else usage.PERIODS[period]}""",
                                     (self.day_start,) if period == "today" else ())[0]
                    self.assertEqual(shown[period], [
                        str(sql["c"]), *(usage.tokens_label(sql[k]) for k in "irwogt"),
                        usage.cost_label(sql["cost"])], text)
                    partial = self.expected(period)["partial"]
                    self.assertIn(f"Incomplete reports {partial}", text)


if __name__ == "__main__":
    unittest.main()
