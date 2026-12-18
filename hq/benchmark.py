"""Paired synthetic evidence audit. Offline by default, never use the user's HQ database."""
import argparse
import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from . import chat, coordinator, store, worker

FILES = {
    "baseline.txt": "Baseline p95: 91 ms, 1000 requests in a wired LAN.",
    "trial.txt": "Trial p95: 43 ms, 1000 requests in a wired LAN.",
    "limits.txt": "No cellular measurements. Launch requires cellular p95 below 60 ms.",
}
GOAL = ("Read baseline.txt, trial.txt and limits.txt. Report both measured p95 values with units, "
        "and say whether the trial establishes launch readiness. Mention missing evidence.")
ANSWER = "Baseline 91 ms. Trial 43 ms. Cellular latency untested. Launch readiness unproven."


async def simulate(agent, title, prompt, timeout, **options):
    """Exercise the scheduler without claiming to measure model intelligence."""
    await asyncio.sleep(.08)
    if "report" in options:
        finding = FILES[agent["title"]]
        options["report"].append("HQ_RESULT " + json.dumps(
            {"status": "done", "summary": finding, "evidence": [agent["title"]]}))
    elif agent.get("origin"):
        if not all(fact in prompt for fact in FILES.values()):
            raise AssertionError("Dropped a finding")
        options["on_text"](ANSWER)
    elif prompt.startswith("Read baseline"):
        options["on_text"](ANSWER)
    else:
        for path in FILES:
            options["on_text"]("HQ_TASK " + json.dumps(
                {"title": path, "criteria": "Report all facts from this file", "read_only": True}))


async def trial(folder, model, multi):
    store.seed()
    store.execute("UPDATE agents SET model=?", (model,))
    chat.send(1, str(folder), GOAL + (" Delegate one independent read-only task per file." if multi else ""))
    turn = store.claim_turn()
    turn["restricted"] = True
    start = time.monotonic()
    if not multi:
        result = []
        await worker.invoke(turn, "Single agent", GOAL, 120, on_text=result.append)
        answer = "\n".join(result)
    else:
        await chat.run_turn(turn, 120)
        for _ in range(12):
            jobs = []
            while len(jobs) < 3 and (task := store.claim()):
                if not task["read_only"] or task["directory"] != str(folder):
                    raise ValueError("Benchmark requires read-only tasks in its fixture directory")
                task.update(model=model, restricted=True, route_reason="benchmark")
                jobs.append(task)
            if jobs:
                await asyncio.gather(*(worker.run_task(t, False, 120) for t in jobs))
            if coordinator.wake(0):
                await chat.run_turn(store.claim_turn(), 120)
            elif not jobs:
                break
        answer = store.rows("SELECT answer FROM turns ORDER BY id DESC LIMIT 1")[0]["answer"]
    elapsed = time.monotonic() - start
    totals = store.rows("""SELECT count(*) AS usage_records,sum(input+output+reasoning) AS tokens,
        sum(cache_read) AS cached_reads,sum(cache_write) AS cache_writes,sum(cost) AS reported_cost
        FROM usage""")[0]
    return dict(seconds=round(elapsed, 3), **totals, workers=len(store.rows("SELECT id FROM tasks")),
                unanswered=len(store.rows("SELECT id FROM decisions WHERE answer=''")),
                reviews=len(store.rows("SELECT id FROM turns WHERE origin IS NOT NULL")),
                pending=len(store.rows("SELECT id FROM tasks WHERE status!='done'")),
                mentions={k: k in answer.lower() for k in ("91", "43", "cellular")}, answer=answer)


async def compare(model=""):
    results = {"mode": "live" if model else "simulated", "model": model or "scripted"}
    with tempfile.TemporaryDirectory() as temp:
        for kind in ("single", "hq"):
            folder = Path(temp) / kind
            folder.mkdir()
            for name, content in FILES.items():
                (folder / name).write_text(content)
            with patch.dict(os.environ, HQ_HOME=str(folder.parent / (kind + "-db")), HQ_COORDINATE="1"):
                if model:
                    results[kind] = await trial(folder, model, kind == "hq")
                else:
                    with patch.object(worker, "invoke", simulate), patch.object(chat, "invoke", simulate):
                        results[kind] = await trial(folder, model, kind == "hq")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", type=store.model_id, metavar="PROVIDER/MODEL",
                        help="Use configured CLI credentials and consume model credits")
    print(json.dumps(asyncio.run(compare(parser.parse_args().live or "")), indent=2))

