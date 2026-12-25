#!/usr/bin/env python3
"""Orc backups and cleanup. Run on the coordinator, except clean, which works on any machine."""
import argparse
import fcntl
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import closing, ExitStack


def verify(db):
    if db.execute("pragma user_version").fetchone()[0] not in (2, 3):
        raise ValueError("unsupported Orc version")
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
                            env=dict(os.environ, ORC_HOME=str(reference)), timeout=20, check=True)
    if json.loads(result.stdout) != [{"project":"reference"}]:
        raise ValueError("cannot generate reference schema")
    def layout(con):
        return {(kind,name): re.sub(r"\s+", "", sql or "") for kind,name,sql in
                con.execute("SELECT type,name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'")}
    with closing(sqlite3.connect(reference/"orc.sqlite3")) as ref:
        if ref.execute("pragma user_version").fetchone() != (3,):
            raise ValueError("reference binary must use schema 3")
        expected = layout(ref)
    # Copies from before --model lack this column. It is always added on its own.
    if not copy.execute("SELECT 1 FROM pragma_table_info('tasks') WHERE name='model'").fetchone():
        copy.execute("ALTER TABLE tasks ADD COLUMN model TEXT NOT NULL DEFAULT ''")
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
                    # Normal expiry permits a disconnected worker to reconnect.
                    # A restored queue must not accept the original credentials.
                    with dst:
                        dst.execute("UPDATE runs SET token=NULL, mail=NULL WHERE status IN ('running','lost')")
                        dst.execute("UPDATE runs SET expires=0 WHERE status='running'")
                        dst.execute("UPDATE workers SET seen=0")
                    dst.execute("PRAGMA journal_mode=WAL")
        os.link(copy, target)
    digest = hashlib.sha256()
    with target.open("rb") as f:
        for block in iter(lambda: f.read(1024*1024), b""):
            digest.update(block)
    print(digest.hexdigest(), target)


LABEL = re.compile(r"orc-([0-9]+)-[0-9]+-[0-9a-f]{20}")
# Directories any tool can recreate. Other ignored files may be results.
CACHES = {"node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".mypy_cache",
          ".ruff_cache", ".tox", ".cache", ".next", ".gradle"}
ANCHORS = ("refs/heads", "refs/remotes", "refs/tags")
ENV = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "ORC_"))}
ENV["GIT_TERMINAL_PROMPT"] = "0"


class Keep(Exception):
    """Why something stays. A problem also makes the whole command fail."""
    def __init__(self, reason, problem=False):
        super().__init__(reason)
        self.problem = problem


def show(text):
    return "".join(c if c.isprintable() else "?" for c in str(text))


def call(*cmd, ok=(0,), **options):
    try:
        # A new session has no terminal, so nothing can stop to ask for a password.
        p = subprocess.run([str(c) for c in cmd], capture_output=True, stdin=subprocess.DEVNULL,
                           env=options.pop("env", ENV), timeout=120, start_new_session=True, **options)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Keep(f"{cmd[0]} did not finish: {e}", True)
    if p.returncode not in ok:
        raise Keep(f"{cmd[0]} failed: {os.fsdecode(p.stderr).strip()[-300:] or p.returncode}", True)
    return os.fsdecode(p.stdout).rstrip("\n")


def git(where, *args, **options):
    return call("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "-C", where, *args, **options)


def anchored(repo, commit):
    try:
        return bool(git(repo, "for-each-ref", "--count=1", "--contains", commit, *ANCHORS))
    except Keep:
        return False  # not even present in this repository


def job_state(binary, home, repo, label):
    """Ask the project's coordinator, wherever it is. Task numbers repeat across
    coordinators, so only an attempt with this exact random label counts."""
    task = LABEL.fullmatch(label)[1]
    def ask(op, where):
        out = call(binary, "--json", op, task, *where, cwd=repo, env=dict(ENV, ORC_HOME=str(home)))
        try:
            return json.loads(out)
        except ValueError:
            raise Keep("coordinator sent an unreadable reply", True)
    for where in ([], ["--local"]):
        if where and not (home/"orc.sqlite3").is_file():
            break
        try:
            run = next((r for r in ask("runs", where) if r["session"] == label), None)
        except Keep as e:
            if "assignment not found" in str(e) or "unknown project" in str(e):
                continue
            raise
        if run:
            return ask("show", where)[0]["status"], run
    return None


def check_final(state, days, copy=False, used=0):
    if not state:
        raise Keep("not a job this coordinator knows")
    status, run = state
    # A review needs the branch. The Oracle copy is only for reopening the job.
    if status == "review" and not copy:
        raise Keep("waiting for your review, merge or close it first")
    if status == "lost" and run["status"] == "lost":
        raise Keep("worker may reconnect, retry or stop the job first")
    if status not in ("completed", "failed", "stopped", "lost", "review") or run["status"] == "running":
        raise Keep(f"job is {status}")
    age = max(0, time.time() - max(used, int(run["finished"] or time.time())))/86400
    if age < days:
        raise Keep(f"last used {age*24:.0f} hours ago, kept for {days*24:g}" if copy else
                   f"finished {age:.0f} days ago, kept for {days}")
    return status


CACHE_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"


def cache_directory(path):
    if path.is_symlink():
        return False
    if (path/"CMakeCache.txt").is_file():
        return True
    tag = path/"CACHEDIR.TAG"
    if tag.is_symlink() or not tag.is_file():
        return False
    with tag.open("rb") as f:
        return f.read(len(CACHE_SIGNATURE)) == CACHE_SIGNATURE


def check_status(output, tree=None):
    """Refuse on anything that is not committed, apart from caches."""
    def cache(name):
        path = Path(name)
        return path.suffix == ".pyc" or any(
            p.name in CACHES or tree and cache_directory(tree/p)
            for p in (path, *list(path.parents)[:-1]))
    entries = [e for e in output.split("\0") if e]
    if any(not e.startswith("!! ") for e in entries):
        raise Keep("has uncommitted work")
    results = [e[3:] for e in entries if not cache(e[3:])]
    if results:
        raise Keep(f"has {len(results)} ignored files that are not caches, such as {results[0]}. "
                   "Move or delete them first")


def check_tree(tree):
    for link in Path("/proc").glob("[0-9]*/cwd"):
        try:
            if tree.parent in (Path(os.readlink(link))/"x").parents:
                raise Keep(f"process {link.parent.name} is still using it")
        except OSError:
            continue  # it ended, or belongs to another account
    if (Path(git(tree, "rev-parse", "--absolute-git-dir"))/"locked").exists():
        raise Keep("locked by git worktree lock")
    check_status(git(tree, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                     "--ignored=matching"), tree)
    if not anchored(tree, "HEAD"):
        raise Keep("has commits that are on no branch")


def disk(path):
    total = 0
    for root, dirs, files in os.walk(path):
        for name in (*dirs, *files):
            info = os.lstat(os.path.join(root, name))
            total += info.st_blocks*512 // (1 if name in dirs else info.st_nlink)
    return total


def common(path):
    return Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir"))


def main_refs(repo):
    """Refresh the default branch, then return the refs that count as merged."""
    if git(repo, "config", "--get", "remote.origin.url", ok=(0, 1)):
        try:
            git(repo, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "origin")
        except Keep as e:
            print("note: using the last known main branch,", show(e))
    head = git(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", ok=(0, 1))
    names = [head.removeprefix("refs/remotes/origin/")] if head else ["main", "master"]
    refs = [r+n for n in names for r in ("refs/remotes/origin/", "refs/heads/")]
    return [r for r in refs if git(repo, "rev-parse", "-q", "--verify", r+"^{commit}", ok=(0, 1))]


def check_branch(repo, ref, refs, removed):
    path = None
    for line in git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            path = line[9:]
        elif line == "branch "+ref and path not in removed:
            raise Keep("checked out in "+path)
    for target in refs:
        base = git(repo, "merge-base", ref, target, ok=(0, 1))
        if base and base == git(repo, "rev-parse", ref):
            return target
    raise Keep("not merged yet")


def check_copy(copy, repo):
    """Look inside another account's untrusted checkout. Its Git configuration can
    run programs, so read it in a sandbox without network or sibling jobs. Its
    files are safe when a commit in Orc's own repository has exactly the same tree."""
    if call("systemctl", "list-units", "--plain", "--no-legend",
            *(f"orc-{kind}-{copy.name}-*.service" for kind in ("job", "open"))):
        raise Keep("still running")
    limits = ("NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateNetwork=yes",
              "PrivateDevices=yes", "PrivateTmp=yes", "MemoryMax=1G", "TasksMax=64", "RuntimeMaxSec=100",
              f"TemporaryFileSystem={copy.parent.parent}:ro", f"BindReadOnlyPaths={copy}")
    out = call("sudo", "-n", "systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--uid=orc-agent",
               "--gid=orc-agent", *(x for p in limits for x in ("-p", p)), "--", "bash", "-c", """
        set -eu
        cd "$1"; du -s -B1 . | cut -f1
        [[ -e work ]] || exit 0
        cd work; export GIT_OPTIONAL_LOCKS=0
        git() { command git -c core.fsmonitor=false -c core.hooksPath=/dev/null "$@"; }
        tmp=$(mktemp -d); index=$(git rev-parse --path-format=absolute --git-path index)
        objects=$(git rev-parse --path-format=absolute --git-path objects); mkdir "$tmp/objects"
        # Hash the files as they are now, without writing to the copy.
        tree=$(export GIT_INDEX_FILE=$tmp/index GIT_OBJECT_DIRECTORY=$tmp/objects
          export GIT_ALTERNATE_OBJECT_DIRECTORIES=$objects
          [[ ! -f $index ]] || cp "$index" "$tmp/index"
          git add -A && if git ls-files -s | grep -q ^160000; then echo nested; else git write-tree; fi)
        rm -rf "$tmp"
        echo "$tree"
        git rev-parse --all HEAD; echo
        git status --porcelain=v1 -z --untracked-files=all --ignored=matching""", "_", copy)
    head, _, status = out.partition("\n\n")
    size, tree, *commits = [*head.split(), ""]
    commits = commits[:-1]
    if tree == "nested":
        raise Keep("has another Git repository inside")
    # Saved means on the job's own branch, or anywhere once that was merged and removed.
    branch = "refs/heads/orc/"+copy.name
    where = [branch] if git(repo, "for-each-ref", branch) else ["--branches", "--remotes", "--tags"]
    if tree and tree in git(repo, "log", "--format=%T", *where, "--").split():
        status = "\0".join(e for e in status.split("\0") if e.startswith("!! "))
    check_status(status)
    if not all(re.fullmatch("[0-9a-f]{40,64}", c) and anchored(repo, c) for c in commits):
        raise Keep("has commits that exist nowhere else")
    return int(size)


def lock_run(run, stack):
    """Share orc attach's directory lock through both inspection and removal."""
    fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Keep("open in orc attach")


def clean(home, days, apply, binary, copies=False):
    """Remove finished checkouts, merged branches and old Oracle copies, or only
    the copies. Every commit stays reachable from a branch."""
    home = home.resolve()
    if (home/"runs").is_symlink():
        raise ValueError("refusing redirected runs directory")
    freed, problems, repos, trees, removed = 0, 0, {}, {}, set()

    def attempt(what, check, remove):
        nonlocal freed, problems
        try:
            why, size = check()
            if apply:
                remove()
            freed += size
            print("removed" if apply else "would remove", show(what), f"({why}, {size/2**20:.1f} MiB)")
            return True
        except (Keep, OSError, ValueError, KeyError, TypeError) as e:
            problems += not isinstance(e, Keep) or e.problem
            print("kept", show(what)+":", show(e))

    for tree in sorted((home/"runs").glob("orc-*/work")):
        if LABEL.fullmatch(tree.parent.name) and tree.resolve() == tree and tree.is_dir():
            try:
                if not (tree/".git").is_file():
                    raise Keep("no Git link")
                repo = common(tree)
                repos.setdefault(repo, set()).add(tree.parent.name)
                trees[tree.parent.name] = tree
            except Keep as e:
                print("kept", show(tree)+": cannot find its repository,", show(e))
    known = list((home/"repos").glob("*"))
    for record in (home/"checkouts").glob("*.json"):
        try:
            known.append(Path(json.loads(record.read_text())["repo"]))
        except (OSError, ValueError, KeyError, TypeError) as e:
            print("note: skipped", show(record), show(e))
    for path in known:
        try:
            repos.setdefault(common(path), set())
        except Keep as e:
            print("note: skipped", show(path)+",", show(e))

    states, down = {}, {}
    def state(repo, label):
        # Do not wait for an unreachable coordinator once per job.
        if repo in down:
            raise down[repo]
        if (repo, label) not in states:
            try:
                states[repo, label] = job_state(binary, home, repo, label)
            except Keep as e:
                down[repo] = e
                raise
        return states[repo, label]

    jobs = Path(os.environ.get("ORACLE_AGENT_HOME", "/var/lib/orc-agent"))/"jobs"
    names, left = [], set()  # copies that stay
    if jobs.parent.is_dir():
        try:
            names = call("sudo", "-n", "-u", "orc-agent", "ls", "-1", jobs).splitlines()
        except Keep as e:
            problems += 1
            print("kept everything, cannot list Oracle job copies:", show(e))
            copies = True
    for label in filter(LABEL.fullmatch, names):
        run = home/"runs"/label
        def copy_check():
            if run.is_dir():
                lock_run(run, locks)
            repo = next((r for r in repos if state(r, label)), None)
            record = run/"resume.env"  # attach renews its time
            why = check_final(repo and state(repo, label), days, True, record.exists() and record.stat().st_mtime)
            return why+", everything saved", check_copy(jobs/label, repo)
        with ExitStack() as locks:
            if not attempt(jobs/label, copy_check, lambda: call(
                    "sudo", "-n", "-u", "orc-agent", "rm", "-rf", "--one-file-system", "--", jobs/label)):
                left.add(label)

    for repo, labels in {} if copies else repos.items():
        try:
            branches = git(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/orc/")
            tips = {ref.removeprefix("refs/heads/orc/"): tip for tip, ref in map(str.split, branches.splitlines()) if LABEL.fullmatch(ref.removeprefix("refs/heads/orc/"))}
            refs = main_refs(repo) if tips else []
        except Keep as e:
            problems += 1
            print("kept everything in", show(repo)+":", show(e))
            continue
        for label in sorted(labels | tips.keys()):
            tree, ref = trees.get(label), "refs/heads/orc/"+label
            if label in left:  # orc attach saves that copy to this branch
                print("kept", show(tree or "branch orc/"+label)+": its Oracle copy is still there")
                continue
            def tree_check():
                why = check_final(state(repo, label), days)
                lock_run(tree.parent, locks)
                check_tree(tree)
                return why+", commits stay on their branch", disk(tree)
            def branch_check():
                check_final(state(repo, label), days)
                return "merged into "+check_branch(repo, ref, refs, removed), 0
            with ExitStack() as locks:
                if tree:
                    if not attempt(tree, tree_check, lambda: git(repo, "worktree", "remove", tree)):
                        continue
                    removed.add(str(tree))
                # The old value makes deletion fail if the branch moved meanwhile.
                if label in tips:
                    attempt("branch orc/"+label, branch_check, lambda: git(repo, "update-ref", "-d", ref, tips[label]))
    print(f"{'Freed' if apply else 'Would free'} {freed/2**20:.1f} MiB."
          + ("" if apply else " Nothing was removed."))
    if problems:
        raise RuntimeError(f"{problems} items could not be checked or removed, see above")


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
            WHERE r.status!='running' AND t.status='completed' AND r.finished<?""",(cutoff,)):
            if not session or not re.fullmatch(r"orc-[0-9]+-[0-9]+-[0-9a-f]{20}",session):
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
    p.add_argument("--home", type=Path, default=Path(os.environ.get("ORC_HOME", Path.home()/".local/state/orc")))
    sub = p.add_subparsers(dest="op", required=True)
    sub.add_parser("backup").add_argument("destination", type=Path)
    sub.add_parser("restore").add_argument("snapshot", type=Path)
    repair = sub.add_parser("repair-copy", help="restore a verified mixed-schema backup to a fresh home")
    repair.add_argument("snapshot", type=Path)
    repair.add_argument("--binary", default="orc")
    sub.add_parser("storage")
    sub.add_parser("daily")
    tidy = sub.add_parser("clean", help="list finished checkouts and merged branches that can go, on any machine")
    tidy.add_argument("--days", type=int, default=7, help="keep jobs that finished more recently")
    tidy.add_argument("--apply", action="store_true", help="remove them (default only lists)")
    tidy.add_argument("--copies", type=int, metavar="HOURS",
                      help="only look at Oracle copies, last used this long ago (oracle-job.sh runs this)")
    gc = sub.add_parser("gc")
    gc.add_argument("--days", type=int, default=30)
    gc.add_argument("--archive", type=Path, help="apply after writing this fresh backup")
    gc.add_argument("--archive-dir", type=Path, help="generate a unique timestamped archive here")
    gc.add_argument("--outputs", action="store_true", help="include verified duplicate worker output")
    gc.add_argument("--unresolved-logs", action="store_true", help="also archive logs for old inactive unresolved attempts")
    gc.add_argument("--worktrees", action="store_true", help="also run clean, applied only with an archive")
    args = p.parse_args()
    db = args.home/"orc.sqlite3"
    orc = os.environ.get("ORC_BIN") or shutil.which("orc") or Path.home()/".local/bin/orc"
    if args.op in ("clean", "gc") and args.days < 1:
        p.error("retention must be at least one day")
    if args.op == "clean":
        only = args.copies is not None
        return clean(args.home, args.copies/24 if only else args.days, args.apply, orc, only)
    if args.op == "daily":
        root = args.home.parent / "orc-backups"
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
        # Doctor reads this. It only moves after a verified snapshot.
        stamp = args.home/"last-backup.tmp"
        stamp.write_text(f"{int(target.stat().st_mtime)}\n")
        stamp.replace(args.home/"last-backup")
        return
    if args.op == "backup":
        return snapshot(db, args.destination)
    if args.op in ("restore", "repair-copy"):
        args.home.mkdir(mode=0o700, parents=True, exist_ok=False)
        return snapshot(args.snapshot, db, restore=True, repair=getattr(args,"binary",None))
    if args.op == "storage":
        return storage(args.home, db)
    if args.archive_dir:
        if args.archive:
            p.error("choose one archive destination")
        args.archive = args.archive_dir/datetime.now(timezone.utc).strftime("weekly-%Y%m%dT%H%M%SZ.sqlite3")
    if args.worktrees and not db.exists():  # a laptop has checkouts, and its jobs' logs are elsewhere
        return clean(args.home, args.days, bool(args.archive), orc)
    # A completed run cannot append logs. Bound deletion to IDs visible before
    # the verified backup, then recheck eligibility in short write transactions.
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=rw", uri=True, timeout=10)) as con:
        cutoff = int(datetime.now(timezone.utc).timestamp()) - args.days*86400
        eligible = """SELECT r.id FROM runs r JOIN tasks t ON t.id=r.task
            WHERE t.status='completed' AND r.status!='running' AND r.finished<?"""
        if args.unresolved_logs:
            # A disconnected worker resumes at its last acknowledged byte.
            # Removing that prefix makes every future upload fail.
            eligible = """SELECT r.id FROM runs r JOIN tasks t ON t.id=r.task
                WHERE r.status IN ('completed','failed','lost','stopped','review')
                  AND NOT (r.status='lost' AND t.current IS r.id AND r.token IS NOT NULL)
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
            clean(args.home, args.days, bool(args.archive), orc)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f"Orc maintenance failed: {show(error)}")
