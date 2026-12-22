"""Worker benchmark. Supply the absolute release binary and optionally --sshd=/path/to/sshd."""

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from test_orc import Orc, PY, OrcTest

# Count protocol bytes without writing request contents or credentials to disk.
RELAY = """#!/usr/bin/python3
import os,sys,subprocess
from pathlib import Path
d=Path(__file__).parent
cmd=[str(d/'real'),*sys.argv[1:]] if (d/'real').exists() else [os.environ['BENCH_BIN'],'serve','--worker','node','--project','demo']
p=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE)
with (d/'counts').open('a', buffering=1) as counts:
    print('open',file=counts)
    for request in sys.stdin.buffer:
        p.stdin.write(request)
        p.stdin.flush()
        reply=p.stdout.readline()
        if not reply: break
        print(len(request),len(reply),int(b'"chunk":' in request),file=counts)
        sys.stdout.buffer.write(reply)
        sys.stdout.buffer.flush()
p.stdin.close()
p.wait()
"""


def measure(real):
    t = OrcTest()
    try:
        t.setUp()
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            if real:
                t.ssh_config(d)
                (d / "ssh").rename(d / "real")
            (d / "ssh").write_text(RELAY)
            (d / "ssh").chmod(0o700)
            t.env.update(PATH=folder + ":" + t.env["PATH"], BENCH_BIN=Orc)
            opts = ["--connect", "node", "--name", "node", "--mailbox", "mail"]
            for size in (1, 16):
                n = t.orc("assign", "bytes")[0]["id"]
                (d / "counts").write_text("")
                payload = bytes(range(256)) * (4096 * size)
                start = time.perf_counter()
                t.run_cmd(
                    "/usr/bin/time",
                    "-o",
                    str(d / "rss"),
                    "-f",
                    "%M",
                    Orc,
                    "worker",
                    "--once",
                    *opts,
                    "--",
                    PY,
                    "-c",
                    f"import sys;chunk=bytes(range(256))*512;[sys.stdout.buffer.write(chunk) for _ in range({8 * size})]",
                )
                elapsed = time.perf_counter() - start
                assert t.show(n)["status"] == "completed"
                assert (
                    subprocess.check_output([Orc, "logs", n], cwd=t.repo, env=t.env)
                    == payload
                )
                lines = (d / "counts").read_text().splitlines()
                tx, rx, chunks = map(
                    sum, zip(*(map(int, l.split()) for l in lines if l != "open"))
                )
                print(
                    json.dumps(
                        {
                            "mode": "OpenSSH" if real else "simulated",
                            "MiB": size,
                            "seconds": round(elapsed, 4),
                            "peak_KiB": int((d / "rss").read_text()),
                            "connections": lines.count("open"),
                            "sent": tx,
                            "received": rx,
                            "chunks": chunks,
                        }
                    ),
                    flush=True,
                )
            for mode in ([], opts):
                n = t.orc("assign", "pause")[0]["id"]
                w = t.start_worker(
                    "import time,os;open('pid','w').write(str(os.getpid()));time.sleep(40)",
                    *mode,
                )
                t.until(
                    lambda n=n: (
                        t.show(n)["session"]
                        and (
                            t.home / "runs" / t.show(n)["session"] / "work" / "pid"
                        ).exists()
                    )
                )
                pid = (
                    t.home / "runs" / t.show(n)["session"] / "work" / "pid"
                ).read_text()
                durations = []
                for op, paused in (("block", True), ("resume", False)):
                    start = time.monotonic()
                    t.orc(op, n, "measure")
                    while (
                        Path("/proc", pid, "stat").read_text().split()[2] == "T"
                    ) != paused:
                        assert time.monotonic() - start < 10
                        time.sleep(0.005)
                    durations.append(round(time.monotonic() - start, 3))
                t.orc("stop", n)
                assert w.wait(15) == 0
                print(
                    "pause/resume seconds",
                    "remote" if mode else "local",
                    durations,
                    flush=True,
                )
    finally:
        t.doCleanups()


measure(False)
if os.getenv("ORC_TEST_SSHD"):
    measure(True)
