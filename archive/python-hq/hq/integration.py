"""Run project checks against a disposable checkout of the exact proposed commit."""

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TIMEOUT = 600


def configured(root):
    from .workspaces import git

    return git(root, "config", "--local", "--default", "", "--get", "hq.testCommand")


def uses_pytest(checkout):
    markers = ("pytest.ini", "conftest.py", "tests/conftest.py", "pytest.toml", ".pytest.ini")
    if any((checkout / f).is_file() for f in markers):
        return True
    config = checkout / "pyproject.toml"
    if config.is_file() and "[tool.pytest" in config.read_text():
        return True
    # Plain module-level test functions would otherwise be skipped by unittest.
    pattern = re.compile(r"^(?:(?:async )?def test_|(?:from|import) pytest\b)", re.MULTILINE)
    return any(pattern.search(file.read_text(errors="replace"))
               for file in (checkout / "tests").rglob("*.py") if file.is_file())


def commands(root, checkout):
    override = configured(root)
    if override.strip():
        return [shlex.split(override)]

    plan = []
    if (checkout / "package.json").is_file():
        package = json.loads((checkout / "package.json").read_text())
        if not isinstance(package, dict) or not isinstance(package.get("scripts", {}), dict):
            raise ValueError("Invalid package.json scripts. Check the project test setup.")
        if package.get("scripts", {}).get("test"):
            manager = next((tool for lock, tool in (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"),
                                                   ("bun.lock", "bun")) if (checkout / lock).exists()), "npm")
            plan.append([manager, "test"])
    if (checkout / "Cargo.toml").is_file():
        plan.append(["cargo", "test", "--workspace"])
    if (checkout / "go.mod").is_file():
        plan.append(["go", "test", "./..."])
    tests = checkout / "tests"
    if tests.is_dir() and any(tests.rglob("*.py")):
        python = root / ".venv/bin/python"
        interpreter = str(python) if python.is_file() else sys.executable
        if uses_pytest(checkout):
            plan.append([interpreter, "-m", "pytest"])
        else:
            plan.append([interpreter, "-m", "unittest", "discover", "-s", "tests"])
    if not plan:
        raise ValueError("No test suite detected. Set git config --local hq.testCommand 'your test command'.")
    return plan


def run(command, checkout, env, deadline):
    label = shlex.join(command)
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(command, cwd=checkout, env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise ValueError(f"Integration tests timed out after {TIMEOUT}s · {label}") from exc
        log.seek(max(0, log.tell() - 4000))
        tail = log.read().decode(errors="replace")
        if code or ("unittest" in command and "Ran 0 tests in " in tail):
            raise ValueError(f"Integration tests failed · {label}\n{tail}")


def check(root, commit):
    from .workspaces import git

    with tempfile.TemporaryDirectory(prefix="hq-check-") as folder:
        checkout = Path(folder) / "candidate"
        git(root, "worktree", "add", "--detach", str(checkout), commit)
        try:
            plan = commands(root, checkout)
            env = dict(os.environ, HQ_HOME=str(Path(folder) / "data"), CI="true")
            for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "PYTHONPATH"):
                env.pop(key, None)
            deadline = time.monotonic() + TIMEOUT
            for command in plan:
                run(command, checkout, env, deadline)
            if git(checkout, "rev-parse", "HEAD") != commit or git(
                    checkout, "status", "--porcelain", "--untracked-files=no"):
                raise ValueError("Tests changed tracked files or HEAD. Review the test command.")
            return " + ".join(map(shlex.join, plan))
        finally:
            git(root, "worktree", "remove", "--force", str(checkout))
