"""Route against the target project's OpenCode inventory, plus Claude Code if installed."""

import os
import re
import subprocess

from .backends import claude_models, is_claude
from .store import model_id


def available_models(directory):
    # Claude Code first: within a tier, automatic routing prefers the last listed model.
    return claude_models() + opencode_models(directory)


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
