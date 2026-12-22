#!/usr/bin/env python3
"""Run on the coordinator as its owner. Never overwrite a live database."""
import argparse
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import re
import subprocess
import tempfile
from contextlib import closing


def verify(db):
    if db.execute("pragma user_version").fetchone()[0] not in (2, 3):
        raise ValueError("unsupported HQ version")
    if db.execute("pragma integrity_check").fetchall() != [("ok",)]:
        raise ValueError("integrity check failed")
    if db.execute("pragma foreign_key_check").fetchone():
        raise ValueError("foreign key check failed")
    for table in ("tasks", "runs", "logs", "projects", "workers", "messages"):
        db.execute(f"SELECT * FROM {table} LIMIT 0")


def repair_version(copy, binary, directory):
    """Only accept the exact v3 layout from an independent empty coordinator."""
    if copy.execute("pragma user_version").fetchone() != (2,):
        raise ValueError("expected mixed v2/v3 database")
    reference = directory/"reference"
    request = json.dumps(dict(v="1", op="init", project="reference"))+"\n"
    result = subprocess.run([binary, "serve"], input=request, text=True, capture_output=True,
                            env=dict(os.environ, HQ_HOME=str(reference)), timeout=20, check=True)
    if json.loads(result.stdout) != [{"project":"reference"}]:
        raise ValueError("cannot generate reference schema")
    def layout(con):
        return {(kind,name): re.sub(r"\s+", "", sql or "") for kind,name,sql in
                con.execute("SELECT type,name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'")}
    with closing(sqlite3.connect(reference/"hq.sqlite3")) as ref:
        if ref.execute("pragma user_version").fetchone() != (3,):
            raise ValueError("reference binary must use schema 3")
        expected = layout(ref)
    actual = layout(copy)
    # Optional performance indexes were introduced after the original v3.
    for index in ("task_history","queued_tasks","inbox_order","recent_failures"):
        if ("index",index) not in actual:
            expected.pop(("index",index), None)
    if actual != expected:
        raise ValueError("incomplete or unexpected schema, refusing repair")
    with copy:
        copy.execute("PRAGMA user_version=3")
    verify(copy)


def snapshot(source, target, restore=False, repair=None):
    # Backup includes committed WAL entries. Publish only a verified, closed file.
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if any(Path(str(target) + s).exists() for s in ("", "-wal", "-shm", "-journal")):
        raise FileExistsError(target)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        copy = Path(tmp) / "snapshot.sqlite3"
        with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(copy)) as dst:
                src.backup(dst, pages=256)
                dst.execute("PRAGMA journal_mode=DELETE")
                verify(dst)
                if repair:
                    repair_version(dst, repair, Path(tmp))
                if restore:
                    # A restored lease must never authorize the old process.
                    with dst:
                        dst.execute("UPDATE runs SET expires=0 WHERE status='running'")
                        dst.execute("UPDATE workers SET seen=0")
                    dst.execute("PRAGMA journal_mode=WAL")
        os.link(copy, target)
    digest = hashlib.sha256()
    with target.open("rb") as f:
        for block in iter(lambda: f.read(1024*1024), b""):
            digest.update(block)
    print(digest.hexdigest(), target)


def prune_worktrees(con, home, days, apply):
    # A retained branch anchors every commit. Never force removal of a dirty,
    # ignored, locked, detached or redirected checkout.
    roots = (home/"runs").resolve()
    if roots != home.resolve()/"runs":
        raise ValueError("refusing redirected runs directory")
    candidates = con.execute("""
        SELECT session,branch FROM runs r JOIN tasks t ON t.id=r.task
         WHERE r.status='completed' AND t.status='completed'
           AND r.finished<strftime('%s','now')-?*86400""", (days,))
    env = {k:v for k,v in os.environ.items() if not k.startswith("GIT_")}
    for session, branch in candidates:
        if not re.fullmatch(r"hq-[0-9]+-[0-9]+-[0-9a-f]{20}",session) or branch != "hq/"+session:
            continue
        tree = roots/session/"work"
        if tree.resolve() != tree or not (tree/".git").is_file():
            continue
        def git(*args):
            return subprocess.check_output(["git","-C",str(tree),*args],env=env,timeout=60).strip()
        try:
            if git("symbolic-ref","HEAD") != ("refs/heads/"+branch).encode():
                continue
            if git("status","--porcelain","--ignored","--untracked-files=all"):
                continue
            common = git("rev-parse","--path-format=absolute","--git-common-dir").decode()
            print("eligible worktree",tree)
            if apply:
                subprocess.run(["git","--git-dir",common,"worktree","remove",str(tree)],
                               check=True,env=env,timeout=60)
        except (subprocess.SubprocessError, OSError) as e:
            print("retained",tree,e)


def artifacts(home):
    """Count regular files without following redirected checkout paths."""
    runs = home.resolve()/"runs"
    if runs.is_symlink() or not runs.is_dir():
        return
    for path in runs.iterdir():
        if path.is_symlink() or not path.is_dir():
            continue
        size = output = 0
        for root, _, files in os.walk(path):
            for name in files:
                item = Path(root)/name
                try:
                    if item.is_symlink() or not item.is_file():
                        continue
                    n = item.stat().st_size
                except FileNotFoundError:
                    continue
                size += n
                if item == path/"output":
                    output = n
        yield path.name, dict(worker_bytes=size, output_bytes=output)


def storage(home, db):
    local = dict(artifacts(home))
    report = dict(database_bytes=0, chunks=0, stored_log_bytes=0, runs=[])
    if db.is_file():
        with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True)) as con:
            report["database_bytes"] = db.stat().st_size
            for project, run, session, state, finished, count, size in con.execute("""
                SELECT t.project,r.id,r.session,r.status,r.finished,count(l.id),
                       coalesce(sum(length(l.chunk)),0)
                FROM runs r JOIN tasks t ON r.task=t.id LEFT JOIN logs l ON l.run=r.id
                GROUP BY r.id"""):
                report["chunks"] += count
                report["stored_log_bytes"] += size
                report["runs"].append(dict(project=project, run=run, session=session,
                    status=state, finished=finished, stored_log_bytes=size, **local.pop(session, {})))
    report["unmatched_worker_dirs"] = local
    print(json.dumps(report))


def archived_outputs(archive, home, cutoff, apply):
    # Only remove a byte-identical secondary copy. A redacted, incomplete or
    # missing coordinator log cannot stand in for the worker's original.
    roots = home.resolve()/"runs"
    if roots.is_symlink():
        return
    with closing(sqlite3.connect(archive.resolve().as_uri()+"?mode=ro", uri=True)) as con:
        for run, session in con.execute("""
            SELECT r.id,r.session FROM runs r JOIN tasks t ON r.task=t.id
            WHERE r.status='completed' AND t.status='completed' AND r.finished<?""",(cutoff,)):
            if not session or not re.fullmatch(r"hq-[0-9]+-[0-9]+-[0-9a-f]{20}",session):
                continue
            path = roots/session/"output"
            if path.resolve() != path or not path.is_file():
                continue
            with path.open("rb") as stream:
                for (data,) in con.execute("SELECT chunk FROM logs WHERE run=? ORDER BY offset",(run,)):
                    chunk = bytes.fromhex(data) if isinstance(data,str) else data
                    if stream.read(len(chunk)) != chunk:
                        break
                else:
                    if stream.tell() and not stream.read(1):
                        print("duplicate worker log", path)
                        if apply:
                            path.unlink()


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--home", type=Path, default=Path(os.environ.get("HQ_HOME", Path.home()/".local/state/hq-cli")))
    sub = p.add_subparsers(dest="op", required=True)
    sub.add_parser("backup").add_argument("destination", type=Path)
    sub.add_parser("restore").add_argument("snapshot", type=Path)
    repair = sub.add_parser("repair-copy", help="restore a verified mixed-schema backup to a fresh home")
    repair.add_argument("snapshot", type=Path)
    repair.add_argument("--binary", default="hq-cli")
    sub.add_parser("storage")
    sub.add_parser("daily")
    gc = sub.add_parser("gc")
    gc.add_argument("--days", type=int, default=30)
    gc.add_argument("--archive", type=Path, help="apply after writing this fresh backup")
    gc.add_argument("--archive-dir", type=Path, help="generate a unique timestamped archive here")
    gc.add_argument("--outputs", action="store_true", help="include verified duplicate worker output")
    gc.add_argument("--unresolved-logs", action="store_true", help="also archive logs for old inactive unresolved attempts")
    gc.add_argument("--worktrees", action="store_true", help="include old clean completed worktrees")
    args = p.parse_args()
    db = args.home/"hq.sqlite3"
    if args.op == "daily":
        root = args.home.parent / "hq-backups"
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        target = root / ("daily-" + today + ".sqlite3")
        if target.exists():
            with closing(sqlite3.connect(target.resolve().as_uri()+"?mode=ro", uri=True)) as con:
                verify(con)
        else:
            snapshot(db, target)
        # Only rotate the daily series after checking the newest recovery point.
        for old in sorted(root.glob("daily-????-??-??.sqlite3"))[:-14]:
            if old.is_file() and not old.is_symlink() and old.stat().st_uid == os.getuid():
                old.unlink()
        return
    if args.op == "backup":
        return snapshot(db, args.destination)
    if args.op in ("restore", "repair-copy"):
        args.home.mkdir(mode=0o700, parents=True, exist_ok=False)
        return snapshot(args.snapshot, db, restore=True, repair=getattr(args,"binary",None))
    if args.op == "storage":
        return storage(args.home, db)
    if args.days < 1:
        p.error("retention must be at least one day")
    if args.archive_dir:
        if args.archive:
            p.error("choose one archive destination")
        args.archive = args.archive_dir/datetime.now(timezone.utc).strftime("weekly-%Y%m%dT%H%M%SZ.sqlite3")
    # A completed run cannot append logs. Bound deletion to IDs visible before
    # the verified backup, then recheck eligibility in short write transactions.
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=rw", uri=True, timeout=10)) as con:
        cutoff = int(datetime.now(timezone.utc).timestamp()) - args.days*86400
        eligible = """SELECT r.id FROM runs r JOIN tasks t ON t.id=r.task
            WHERE t.status='completed' AND r.status='completed' AND r.finished<?"""
        if args.unresolved_logs:
            eligible = """SELECT r.id FROM runs r JOIN tasks t ON t.id=r.task
                WHERE r.status IN ('completed','failed','lost','stopped','review')
                  AND t.status IN ('completed','failed','lost','stopped','review') AND r.finished<?"""
        clause = " FROM logs WHERE run IN (" + eligible + ")"
        count, upper = con.execute("SELECT count(*),max(id)"+clause, (cutoff,)).fetchone()
        print("eligible log chunks", count)
        if args.archive and count:
            snapshot(db, args.archive)
            if args.outputs:
                archived_outputs(args.archive, args.home, cutoff, True)
            cursor = 0
            while cursor < upper:
                batch = con.execute("SELECT id"+clause+" AND id>? AND id<=? ORDER BY id LIMIT 32",
                                    (cutoff,cursor,upper)).fetchall()
                if not batch:
                    break
                with con:
                    con.executemany("DELETE"+clause+" AND id=?",
                                    ((cutoff, row[0]) for row in batch))
                cursor = batch[-1][0]
            con.execute("PRAGMA wal_checkpoint(PASSIVE)")
        if args.outputs and not args.archive:
            archived_outputs(db, args.home, cutoff, False)
        if args.worktrees:
            prune_worktrees(con, args.home, args.days, bool(args.archive))


if __name__ == "__main__":
    main()
