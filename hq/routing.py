"""Route against the target project's OpenCode inventory, plus Claude Code if installed."""

import os
import re
import subprocess
import time

from .backends import claude_models, is_claude
from . import store
from .store import model_id


def available_models(directory):
    # Claude Code first: within a tier, automatic routing prefers the last listed model.
    return claude_models() + opencode_models(directory)


_CACHE = {}
CACHE_SECONDS = 300


def cached_models(directory):
    """available_models, reused for a few minutes: dispatch otherwise spawns `opencode
    models` (up to 12 s) before every task. Empty results are never cached."""
    key = (str(directory), os.environ.get("HQ_OPENCODE", ""), os.environ.get("HQ_CLAUDE", ""))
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
    models = []
    for line in result.stdout.splitlines():
        try:
            if line.strip():
                models.append(model_id(line.strip()))
        except ValueError:
            continue
    return models


def _base(model):
    return model.partition("#")[0]


def record_unavailable(model):
    """Remember a model whose upstream reported it unavailable (not Claude Code)."""
    if model and not is_claude(model):
        store.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
                      (f"unavailable:{_base(model)}", str(time.time())))


def avoid(models):
    """Drop HQ_EXCLUDE_MODELS entries and models recently reported unavailable.

    Raises ValueError if that leaves no OpenCode model from a non-empty inventory.
    """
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
    usable = [m for m in models if is_claude(m) or _base(m) not in skip]
    if any(not is_claude(m) for m in models) and not any(not is_claude(m) for m in usable):
        raise ValueError("All listed OpenCode models are excluded or recently unavailable")
    return usable


def complexity(text):
    if re.search(r"\b(architecture|migration|concurrency|security|redesign|distributed)\b", text, re.I):
        return "complex"
    if re.search(r"\b(list|summarize|typo|format|rename)\b", text, re.I):
        return "simple"
    return "standard"


def tier(model):
    tokens = set(re.split(r"[-./_]", model.split("/", 1)[1].lower()))
    if tokens & {"fast", "mini", "flash", "haiku", "nano", "lite", "small"}:
        return "simple"
    if tokens & {"deep", "opus", "fable", "pro", "reasoning", "astra", "o3"}:
        return "complex"
    return "standard"


def route(level, override, models):
    if override:
        base = model_id(override).partition("#")[0]
        if is_claude(base):
            # Claude Code accepts aliases and full model names; it validates the name itself.
            return override, "Explicit task model · Claude Code"
        models = [m for m in models if not is_claude(m)]
        if models and not any(m.partition("#")[0] == base for m in models):
            raise ValueError(f"Requested model {override} not listed by OpenCode")
        return override, "Explicit task model" + ("" if models else " · inventory unavailable")
    # Automatic routing stays on OpenCode; Claude Code runs only when chosen explicitly.
    models = [m for m in models if not is_claude(m)]
    if not models:
        return "", f"{level} · inventory unavailable; OpenCode default"
    order = {
        "simple": ("simple", "standard", "complex"),
        "standard": ("standard", "complex", "simple"),
        "complex": ("complex", "standard", "simple"),
    }[level]
    # Prefer the last listed member within a tier (CLI lists versions ascending).
    chosen = min(reversed(models), key=lambda m: order.index(tier(m)))
    reason = "tier match" if tier(chosen) == level else f"fallback to {tier(chosen)}"
    return chosen, f"{level} · {reason} from {len(models)} listed models"
