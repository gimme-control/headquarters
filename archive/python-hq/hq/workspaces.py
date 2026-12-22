"""Keep task identity tied to the project while isolating the checkout used for edits."""
import hashlib
import subprocess
from pathlib import Path

from . import integration, store


def git(directory, *args):
    try:
        run = subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, check=False,
                             errors="replace", timeout=30, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Git timed out. Refresh the checkout before retrying.") from exc
    if run.returncode:
        raise ValueError((run.stderr or run.stdout).strip()[:800] or "Git checkout unavailable")
    return run.stdout.rstrip("\n")


def allocate(db, tid, directory):
    root = store.workspace(directory)
    if not (root / ".git").exists():
        raise ValueError("Isolation needs a Git checkout")
    target = store.home() / "worktrees" / str(tid)
    if target.is_relative_to(root):
        raise ValueError("Keep HQ_HOME outside the project for isolated tasks")
    path = target / Path(directory).resolve().relative_to(root)
    db.execute("UPDATE tasks SET worktree=? WHERE id=?", (str(path), tid))


def prepare(task):
    if not task.get("worktree"):
        return
    directory = Path(task["directory"]).resolve()
    root = store.workspace(directory)
    target = store.home() / "worktrees" / str(task["verify_task"] or task["id"])
    branch = "hq/task-" + target.name
    if target.exists() and not (task["verify_task"] or task["session"] or task["attempt"]):
        raise ValueError("An isolated checkout already exists for this ID. Inspect before retrying.")
    if not target.exists():
        if task["verify_task"] or task["session"]:
            raise ValueError("Missing isolated checkout. Inspect work before retrying.")
        if not clean(root):
            raise ValueError("Isolation needs a clean project. Commit or stash changes before retrying.")
        base = git(root, "rev-parse", "HEAD")
        dest = git(root, "branch", "--show-current")
        if not dest:
            raise ValueError("Check out a named target branch before starting isolated work.")
        target.parent.mkdir(exist_ok=True)
        store.execute("UPDATE tasks SET target_branch=?,base_commit=? WHERE id=?",
                      (dest, base, task["id"]))
        git(root, "worktree", "add", "-b", branch, str(target), base)
    validate(root, target, branch)
    path = Path(task["worktree"]).resolve()
    if not path.is_dir() or not path.is_relative_to(target):
        raise ValueError("Project subdirectory missing in isolated checkout")
    task["directory"] = str(path)


def validate(root, target, branch):
    if (target.is_symlink() or not (target / ".git").is_file() or
            git(target, "branch", "--show-current") != branch or
            git(target, "rev-parse", "--path-format=absolute", "--git-common-dir") !=
            git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")):
        raise ValueError("Isolated checkout has changed. Inspect before resuming.")


def branches(task):
    root, tree = store.workspace(task["directory"]), store.checkout(task)
    branch = f"hq/task-{tree.name}"
    validate(root, tree, branch)
    dest = git(root, "branch", "--show-current")
    if not dest or dest == branch or (task["target_branch"] and dest != task["target_branch"]):
        raise ValueError(f"Switch the project back to {task['target_branch'] or 'a target branch'}.")
    return root, tree, dest, git(root, "rev-parse", "HEAD"), git(tree, "rev-parse", "HEAD")


def idle(db, task, root, tree):
    active = db.execute("SELECT * FROM tasks WHERE status IN ('running','stopping')")
    for other in active:
        path = store.checkout(other)
        if any(path.is_relative_to(p) or p.is_relative_to(path) for p in (root, tree)):
            raise ValueError("Wait for active work in these checkouts to finish.")
    if db.execute("""SELECT 1 FROM decisions WHERE task_id=? AND kind='Required'
                      AND answer=''""", (task["id"],)).fetchone():
        raise ValueError("Answer the required decision first.")


def clean(path):
    return not git(path, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")


def revision(root, target, tip):
    command = integration.configured(root)
    return hashlib.sha256(repr((target, tip, command)).encode()).hexdigest()


def confirmed(db, task):
    """The last gate for every acceptance path, including older SSH clients."""
    root, tree, _, target, tip = branches(task)
    idle(db, task, root, tree)
    if not task["target_branch"]:
        raise ValueError("Confirm the target in Git review first.")
    if not clean(tree) or not clean(root):
        raise ValueError("Commit or set aside outstanding changes in both checkouts first.")
    if git(root, "merge-base", target, tip) != tip:
        raise ValueError("The task commit is missing from the target branch. Merge it first.")
    if task["status"] == "review" and task["tested_revision"] != revision(root, target, tip):
        raise ValueError("Run integration tests on this revision in Git review before accepting.")
    return target


def preview(task):
    tree = store.checkout(task)
    if task["integrated_commit"] and not tree.exists() and not task["read_only"]:
        branch = f"hq/task-{tree.name}"
        root = store.workspace(task["directory"])
        tip = git(root, "rev-parse", "--verify", f"refs/heads/{branch}")
        if git(root, "merge-base", task["integrated_commit"], tip) != tip:
            raise ValueError("The retained branch changed. Inspect it in Git before restoring.")
        return {"action": "restore", "preview": tip,
                "text": f"Checkout removed. Restore {branch} at {tip[:10]} in {tree}."}
    root, tree, dest, target, tip = branches(task)
    base = git(root, "merge-base", target, tip)
    # Compare with the fork point so unrelated target changes don't appear as deletions.
    start = task["base_commit"] if base == tip and task["base_commit"] else base
    status = git(tree, "status", "--short", "--untracked-files=all", "--ignore-submodules=none")
    diff = git(tree, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--full-index", start, "--")
    header = (f"hq/task-{tree.name}  {tip[:10]} → {dest}  {target[:10]}\n"
              f"Base  {start[:10]} · {tree}\n")
    if not task["target_branch"]:
        action, note = "bind", "Legacy checkout. Confirm the displayed destination before merging."
    elif status:
        action, note = "commit", "Commit all tracked changes and staged files. Stage new files explicitly."
        if any(line.startswith("??") for line in status.splitlines()):
            action = "include"
            note = ("Include all listed new files (??) in the next diff. No commit yet. "
                    "Move or ignore unwanted files first.")
    elif base == tip:
        if task["tested_revision"] == revision(root, target, tip):
            action, note = "accept", f"Passed on {target[:10]} · {task['test_summary']}"
        else:
            action, note = "test", "Already integrated. Test this target commit before acceptance."
    else:
        action, note = "merge", "Test the combined code in a temporary checkout. Merge locally only on success."
    if task["status"] != "review" or task["read_only"]:
        action, note = "", "Read-only preview."
    if task["status"] == "done" and task["integrated_commit"] and not status and base == tip:
        action, note = "cleanup", "Remove this clean worktree. The branch and history remain."
    if action in ("merge", "test"):
        command = integration.configured(root)
        note += "\nTests · " + (command or "Auto-detect project suites")
    body = header + note + "\n\n" + status + "\n\n" + (diff or "No tracked differences.")
    key = hashlib.sha256(repr((target, tip, action, body)).encode()).hexdigest()
    if len(body) > 300000:
        if action not in ("accept", "cleanup", "test"):
            action = ""
        body = body[:300000] + "\nDiff truncated. Inspect and integrate manually in Git."
    return {"text": body, "preview": key, "action": action}


def manage(tid, operation="inspect", token=None):
    """Serialize explicit Git operations with claims in this HQ queue."""
    with store.connect() as db:
        if operation != "inspect":
            db.execute("BEGIN IMMEDIATE")
        task = db.execute("SELECT * FROM tasks WHERE id=? AND deleted=0", (tid,)).fetchone()
        if not task or not task["worktree"]:
            raise ValueError("No isolated checkout for this task.")
        view = preview(task)
        if operation == "inspect":
            return view
        if not operation or operation != view["action"] or token != view["preview"]:
            raise ValueError("Checkout or task changed. Refresh and review again.")
        if operation == "restore":
            root, tree = store.workspace(task["directory"]), store.checkout(task)
            idle(db, task, root, tree)
            git(root, "worktree", "add", str(tree), f"hq/task-{tree.name}")
            return
        root, tree, dest, target, tip = branches(task)
        idle(db, task, root, tree)
        if operation == "bind":
            db.execute("UPDATE tasks SET target_branch=?,base_commit=? WHERE id=?",
                       (dest, git(root, "merge-base", target, tip), tid))
        elif operation == "include":
            git(tree, "add", "--intent-to-add", "--", ".")
        elif operation == "commit":
            git(tree, "commit", "-a", "-m", f"HQ #{tid}: {task['title']}")
        elif operation in ("merge", "test"):
            if not clean(root) or not clean(tree):
                raise ValueError("Both checkouts must be clean to merge.")
            result = target if operation == "test" else tip
            if operation == "merge" and git(root, "merge-base", target, tip) != target:
                # Git 2.38+ computes the merge without touching either checkout.
                try:
                    merged = git(root, "merge-tree", "--write-tree", target, tip).splitlines()[0]
                except ValueError as exc:
                    raise ValueError(f"Merge blocked. Resolve in the task checkout and refresh. {exc}") from exc
                result = git(root, "commit-tree", merged, "-p", target, "-p", tip,
                             "-m", f"Merge hq/task-{tid} into {dest}")
            # Release SQLite while the suite runs. Revalidate all inputs before publishing.
            db.commit()
            summary = integration.check(root, result)
            db.execute("BEGIN IMMEDIATE")
            task = db.execute("SELECT * FROM tasks WHERE id=? AND deleted=0", (tid,)).fetchone()
            if (not task or task["status"] != "review" or branches(task) != (root, tree, dest, target, tip)
                    or preview(task)["preview"] != token or not clean(root) or not clean(tree)):
                raise ValueError("Checkout changed during testing. Refresh and retest.")
            idle(db, task, root, tree)
            if operation == "merge":
                git(root, "merge", "--ff-only", "--no-overwrite-ignore", result)
            if git(root, "rev-parse", "HEAD") != result:
                raise ValueError("Target moved. Refresh and retest.")
            db.execute("UPDATE tasks SET tested_revision=?,test_summary=? WHERE id=?",
                       (revision(root, result, tip), summary, tid))
        elif operation == "accept":
            store.apply_transition(db, tid, "done")
        elif operation == "cleanup":
            confirmed(db, task)
            if db.execute("""SELECT 1 FROM tasks WHERE verify_task=? AND status!='done'
                              AND deleted=0""", (tid,)).fetchone():
                raise ValueError("Finish verification before removing this checkout.")
            if git(tree, "status", "--porcelain", "--ignored"):
                raise ValueError("Checkout contains ignored files. Inspect and remove it manually.")
            git(root, "worktree", "remove", str(tree))
        db.execute("INSERT INTO events(message) VALUES (?)", (f"Git · #{tid} · {operation} · {dest}",))
