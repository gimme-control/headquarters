"""Local release smoke benchmark. Run with an absolute path to the built HQ."""

import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

hq = str(Path(sys.argv[1]).resolve())
with tempfile.TemporaryDirectory() as folder:
    repo = Path(folder) / "repo"
    repo.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HQ_", "GIT_"))}
    env.update(
        HQ_HOME=folder + "/state", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"
    )

    def call(*args):
        return subprocess.check_output(args, cwd=repo, env=env, timeout=30)

    call("git", "init", "-q")
    call(
        "git",
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-qm",
        "base",
        "--allow-empty",
    )
    call(hq, "init", "--project", "bench")
    for command in (["--help"], ["list", "--json"], ["assign", "test"]):
        times = []
        for _ in range(24):
            start = time.perf_counter()
            call(hq, *command)
            times.append(1000 * (time.perf_counter() - start))
        print(command, round(statistics.median(times), 2), "ms median")
    for slots in (1, 4):
        start = time.perf_counter()
        for _ in range(12 // slots):
            call(hq, "worker", "--once", "--concurrency", str(slots), "--", "true")
        duration = time.perf_counter() - start
        print(slots, "slots", round(12 / duration, 2), "jobs/s")
    tasks = json.loads(call(hq, "list", "--json"))
    assert len(tasks) == 24 and all(t["status"] == "completed" for t in tasks)
