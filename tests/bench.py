"""Local release smoke benchmark. Run with an absolute path to the built Orc."""

import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

orc = str(Path(sys.argv[1]).resolve())
with tempfile.TemporaryDirectory() as folder:
    repo = Path(folder) / "repo"
    repo.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ORC_", "GIT_"))}
    env.update(
        ORC_HOME=folder + "/state", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1"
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
    call(orc, "init", "--project", "bench")
    for command in (["--help"], ["list", "--json"], ["assign", "test"]):
        times = []
        for _ in range(24):
            start = time.perf_counter()
            call(orc, *command)
            times.append(1000 * (time.perf_counter() - start))
        print(command, round(statistics.median(times), 2), "ms median")
    for slots in (1, 4):
        start = time.perf_counter()
        for _ in range(12 // slots):
            call(orc, "worker", "--once", "--concurrency", str(slots), "--", "true")
        duration = time.perf_counter() - start
        print(slots, "slots", round(12 / duration, 2), "jobs/s")
    tasks = json.loads(call(orc, "list", "--json"))
    assert len(tasks) == 24 and all(t["status"] == "completed" for t in tasks)
