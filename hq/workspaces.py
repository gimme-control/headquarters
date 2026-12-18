"""Keep task identity tied to the project while isolating the checkout used for edits."""
import subprocess
from pathlib import Path

from . import store


def git(directory, *args):
    run = subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True,
                         timeout=60, stdin=subprocess.DEVNULL)
    if run.returncode:
        raise ValueError(run.stderr.strip()[:500] or "Git checkout unavailable")
    return run.stdout.strip()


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
        if git(root, "status", "--porcelain"):
            raise ValueError("Isolation needs a clean project. Commit or stash changes before retrying.")
        target.parent.mkdir(exist_ok=True)
        git(root, "worktree", "add", "-b", branch, str(target), "HEAD")
    if (not (target / ".git").is_file() or
            git(target, "branch", "--show-current") != branch or
            git(target, "rev-parse", "--path-format=absolute", "--git-common-dir") !=
            git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")):
        raise ValueError("Isolated checkout has changed. Inspect before resuming.")
    path = Path(task["worktree"]).resolve()
    if not path.is_dir() or not path.is_relative_to(target):
        raise ValueError("Project subdirectory missing in isolated checkout")
    task["directory"] = str(path)

