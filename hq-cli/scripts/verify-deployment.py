#!/usr/bin/env python3
"""Read-only checks against a registered project and its installed HQ services."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from contextlib import closing
import subprocess
import sys
import time
import zipfile


def run(*cmd, payload=None):
    result = subprocess.run(cmd, capture_output=True, input=payload, timeout=60)
    if result.returncode:
        raise RuntimeError(f"{cmd[0]} failed with status {result.returncode}")
    return result.stdout


def check(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def verify_timer(name, user=True):
    ctl = ["systemctl", "--user"] if user else ["systemctl"]
    run(*ctl, "is-enabled", f"{name}.timer")
    run(*ctl, "is-active", f"{name}.timer")
    service = name+"@timer" if name.startswith("hq-worker") else name
    result = run(*ctl, "show", f"{service}.service", "-p", "Result", "--value").strip()
    check(result == b"success", f"last {name} service failed")


def verify_backup(suffix=""):
    verify_timer("hq-backup"+suffix)
    root = Path.home()/".local/state"
    backups = (root/"hq-projects"/suffix[1:] if suffix else root)/"hq-backups"
    copies = sorted(backups.glob("daily-????-??-??.sqlite3"))
    check(copies, "no daily backup found")
    newest = copies[-1]
    check(not newest.is_symlink() and newest.is_file(), "unexpected backup path")
    stat = newest.stat()
    check(stat.st_uid == os.getuid() and not stat.st_mode & 0o077, "backup permissions")
    check(0 <= time.time() - stat.st_mtime < 36*3600, "backup stale or clock incorrect")
    with closing(sqlite3.connect(newest.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        check(db.execute("pragma integrity_check").fetchall() == [("ok",)], "backup integrity")
        check(not db.execute("pragma foreign_key_check").fetchone(), "backup references")
        db.execute("select id from tasks limit 0")
    return newest.name


def verify():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--bin", type=Path, default=Path.home()/".local/bin/hq-cli")
    parser.add_argument("--expect", required=True, help="expected coordinator alias")
    parser.add_argument("--laptop", action="store_true", help="verify WSL systemd workers")
    parser.add_argument("--package", type=Path, help="compare the generic HQ plugin archive")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]

    def cli(command):
        return json.loads(run(args.bin, "--json", command, "--project", args.project))

    check(cli("context")[0]["coordinator"] == args.expect, "unexpected coordinator")
    start = time.monotonic()
    info, *workers = cli("doctor")
    elapsed = round((time.monotonic()-start)*1000)
    check(info["project"] == args.project and info["coordinator"] == args.expect, "route changed")
    check(info["build_match"] == "yes", "coordinator revision mismatch")
    check(info["integrity"] == "ok" and info["journal"] == "wal", "database health failure")
    check(info["schema"] == "3", "unexpected database schema")
    check("on demand" in info["routing"], "missing Oracle launcher")
    inputs = sorted(p for p in (root/"src").iterdir() if p.suffix in {".cpp",".hpp",".inc"})
    hashes = "".join(hashlib.sha256(p.read_bytes()).hexdigest() for p in inputs)
    check(hashes and hashlib.sha256(hashes.encode()).hexdigest() == info["revision"],
          "working source differs from installed build")
    if args.package:
        with zipfile.ZipFile(args.package) as package:
            check(package.testzip() is None, "damaged plugin")
            check(package.read("server.py") == (root/"mcp/server.py").read_bytes(),
                  "stale adapter")
            check(json.loads(package.read("plugin.json"))["version"] == info["version"] and
                  "history_limit" in info["features"].split(","),
                  "plugin version mismatch")
            config = json.loads(package.read("mcp.json"))["mcpServers"]["hq"]["args"]
            check("--registered" in config and not {"--repo","--connect","--user"}.intersection(config),
                  "plugin must use the project registry")
            check(json.loads(package.read("plugin.json"))["name"]=="hq", "wrong plugin")
    if args.laptop:
        # Registration installs a service only for the agents this machine has.
        units = Path.home()/".config/systemd/user"
        agents = [a for a in ("claude", "codex", "opencode") if (units/f"hq-{args.project}-{a}.service").exists()]
        check(agents, "no laptop worker services installed")
        for agent in agents:
            name = f"hq-{args.project}-{agent}.service"
            run("systemctl", "--user", "is-active", name)
            run("systemctl", "--user", "is-enabled", name)
            pid = int(run("systemctl","--user","show",name,"--property=MainPID","--value"))
            check(pid>1 and os.path.samefile(f"/proc/{pid}/exe",Path.home()/".local/lib/hq-cli/hq-cli"),
                  f"{agent} process revision changed")
            check(any(w["name"]=="laptop-"+agent and w["liveness"]=="online"
                      and int(w["slots"])==3 for w in workers), f"missing {agent} heartbeat")
    backup = None
    if args.expect == "local":  # the coordinator holds the data, so only it has backups
        suffix = "-"+args.project if (Path.home()/".local/state/hq-projects"/args.project).is_dir() else ""
        verify_timer("hq-worker"+suffix, user=False)
        verify_timer("hq-archive"+suffix)
        backup = verify_backup(suffix)
    print(json.dumps(dict(version=info["version"], coordinator=args.expect,
                          project=args.project, backup=backup, revision=info["revision"], doctor_ms=elapsed,
                          workers={w["name"]:w["state"] for w in workers})))


if __name__ == "__main__":
    try:
        verify()
    except (RuntimeError, sqlite3.Error, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"HQ verification failed: {exc}")
