"""The models a task can use: OpenCode's live list. Claude Code takes any name it accepts.

Nothing here guesses a model. HQ chat picks one per task from this list or
uses the requested model. A blank model leaves the choice to the CLI."""

import asyncio
import os
import re
import signal
import subprocess
import time

from .backends import claude_available, is_claude
from . import store
from .store import model_id


def available_models(directory):
    return opencode_models(directory)


_CACHE = {}
CACHE_SECONDS = 300


def cache_key(directory):
    return (str(directory), os.environ.get("HQ_OPENCODE", ""), os.environ.get("HQ_CLAUDE", ""))


def cached_models(directory):
    """available_models, reused for a few minutes: dispatch otherwise spawns `opencode
    models` (up to 12 s) before every task. Empty results are never cached."""
    key = cache_key(directory)
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return list(hit[1])
    models = available_models(directory)
    if models:
        _CACHE[key] = (time.monotonic(), models)
    return models


def opencode_models(directory):
    try:
        result = subprocess.run(
            [os.environ.get("HQ_OPENCODE", "opencode"), "models", "--standalone"],
            cwd=directory, capture_output=True, text=True, timeout=12, check=True,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return []
    return parse_models(result.stdout)


def parse_models(output):
    models = []
    for line in output.splitlines():
        try:
            if line.strip():
                models.append(model_id(line.strip()))
        except ValueError:
            continue
    return models


async def inventory(directory):
    """Discover models without stalling worker dispatch or cancellation."""
    key = cache_key(directory)
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return list(hit[1])
    try:
        process = await asyncio.create_subprocess_exec(
            os.environ.get("HQ_OPENCODE", "opencode"), "models", "--standalone",
            cwd=directory, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            async with asyncio.timeout(12):
                output, _ = await process.communicate()
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()
        models = parse_models(output.decode()) if not process.returncode else []
    except (OSError, UnicodeDecodeError):
        return []
    if models:
        _CACHE[key] = (time.monotonic(), models)
    return models


def _base(model):
    return model.partition("#")[0]


def record_unavailable(model):
    """Remember a provider rejection across turns and effort variants."""
    if model:
        store.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
                      (f"unavailable:{_base(model)}", str(time.time())))


def unavailable():
    try:
        cooldown = float(os.environ.get("HQ_MODEL_COOLDOWN", "1800"))
    except ValueError:
        cooldown = 1800.0
    skip = {_base(m) for m in re.split(r"[\s,]+", os.environ.get("HQ_EXCLUDE_MODELS", "")) if m}
    now = time.time()
    for row in store.rows("SELECT key,value FROM meta WHERE key LIKE 'unavailable:%'"):
        try:
            if now - float(row["value"]) < cooldown:
                skip.add(row["key"].removeprefix("unavailable:"))
        except ValueError:
            continue
    return skip


def avoid(models):
    """Filter inventory for the model picker and assignment planner."""
    skip = unavailable()
    usable = [m for m in models if _base(m) not in skip]
    if any(not is_claude(m) for m in models) and not any(not is_claude(m) for m in usable):
        raise ValueError("All listed OpenCode models are excluded or recently unavailable")
    return usable


def route(override, models):
    """Check a chosen model before launch. ('', reason) means the CLI default."""
    if not override:
        return "", "CLI default"
    base = model_id(override).partition("#")[0]
    if is_claude(base):
        # Claude Code accepts aliases and full model names; it validates the name itself.
        return override, "Claude Code"
    if models and not any(m.partition("#")[0] == base for m in models):
        raise ValueError(f"{override} is not in OpenCode's model list")
    return override, "OpenCode" + ("" if models else " · model list unavailable")


async def preflight(model, directory, listed=None):
    """Check the selected model without making a generation request."""
    if not model:
        return route("", [])
    if _base(model) in unavailable():
        raise ValueError(f"{model} is excluded or cooling down. Choose another model with /model.")
    if is_claude(model):
        if not claude_available():
            raise ValueError("Claude Code is not installed on the worker PATH.")
        return route(model, [])
    if listed is None:
        listed = await inventory(directory)
    return route(model, listed)


def provider_failure(model, error):
    if model and re.search(r"model (?:(?:is )?unavailable|not found|does not exist)|unknown model|"
                           r"model_not_found|unavailable model", error, re.I):
        record_unavailable(model)
        store.event(f"{model} unavailable. HQ will skip it during cooldown.")
