import argparse
import asyncio
import os
import select
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from . import store


def worker_pid():
    # Linux tracks the live owner, including workers started before `hq stop`.
    path = store.home() / "worker.lock"
    if not path.exists():
        return None
    stat = path.stat()
    key = f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}"
    for line in Path("/proc/locks").read_text().splitlines():
        fields = line.split()
        if fields[1] == "FLOCK" and fields[3] == "WRITE" and fields[5] == key:
            return int(fields[4])
    return None


def stop_worker():
    pid = worker_pid()
    if not pid:
        print("HQ worker already stopped.")
        return
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        print("HQ worker already stopped.")
        return
    try:
        if worker_pid() != pid:
            raise SystemExit("Worker changed. Run hq stop again.")
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        if not select.select([fd], [], [], 10)[0]:
            raise SystemExit("Stop requested, but the worker hasn't exited yet.")
        print("HQ worker stopped.")
    finally:
        os.close(fd)


def ensure_worker(concurrency=3, timeout=3600, auto=False):
    if worker_pid():
        return None
    command = [
        sys.executable,
        "-m",
        "hq",
        "worker",
        "--concurrency",
        str(concurrency),
        "--timeout",
        str(timeout),
    ]
    if auto:
        command.append("--auto")
    with (store.home() / "worker.log").open("ab") as log:
        return subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
        )


def main():
    parser = argparse.ArgumentParser(description="Headquarters — thin OpenCode orchestration")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("ui")
    cloud = sub.add_parser("cloud", help="Render HQ locally with a remote SSH backend")
    cloud.add_argument("host", help="SSH destination, e.g. user@server")
    sub.add_parser("init")
    sub.add_parser("doctor")
    sub.add_parser("inbox", help="Show Inbox memos, newest first")
    sub.add_parser("stop", help="Stop this HQ worker and its active runs")
    for name in ("start", "worker"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--concurrency", type=int, default=3)
        cmd.add_argument("--timeout", type=int, default=3600, help="Seconds per task")
        cmd.add_argument(
            "--auto",
            action="store_true",
            help="Pass OpenCode --auto to approve non-denied tool permissions",
        )
    args = parser.parse_args()
    if args.command == "cloud":
        from .cloud import Cloud
        from .ui import HQ

        async def run_cloud():
            backend = Cloud(args.host)
            try:
                await backend.request()
                await HQ(cloud=backend).run_async()
            finally:
                await backend.disconnect()
                backend.db.close()

        try:
            asyncio.run(run_cloud())
        except (OSError, ValueError) as exc:
            raise SystemExit(f"HQ cloud: {exc}") from exc
        except KeyboardInterrupt:
            return
        return
    if args.command == "stop":
        stop_worker()
        return
    store.seed()
    if args.command == "init":
        print(f"Initialized {store.home()}. Run hq start, then hq.")
    elif args.command == "inbox":
        from .inbox import memos

        active, *_ = memos(store.rows)
        if not active:
            print("Inbox clear.")
        for memo in active:
            print(f"{memo['at'] or '-'} · {memo['sender']} · {memo['state']} · {memo['headline']}")
    elif args.command == "doctor":
        print(
            f"Data: {store.home()}\nOpenCode: {shutil.which(os.environ.get('HQ_OPENCODE', 'opencode')) or 'NOT FOUND'}"
        )
        print("Authenticate in opencode with /connect and choose a model with /models.")
        pid = worker_pid()
        print(f"Worker: running (PID {pid}) · hq stop" if pid else "Worker: stopped")
    elif args.command in ("worker", "start"):
        if args.concurrency < 1 or args.timeout < 1:
            parser.error("concurrency and timeout must be positive")
        if args.command == "worker":
            from .worker import serve

            asyncio.run(serve(args.concurrency, args.auto, args.timeout))
        else:
            process = ensure_worker(args.concurrency, args.timeout, args.auto)
            if not process:
                raise SystemExit("HQ worker already running. Use hq stop to stop it.")
            print(f"Launched worker PID {process.pid}. Log: {store.home() / 'worker.log'}")
            print("Run hq to open the control room. Stop this worker with hq stop.")
    else:
        from .ui import HQ

        HQ().run()
