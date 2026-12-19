"""Agent CLIs HQ can drive. OpenCode is the default; `claude-code/<model>` uses Claude Code.

Claude Code's stream-json events are translated into the OpenCode event shapes the
worker, logs and UI already understand, so the rest of HQ stays backend-agnostic.
"""

import os
import re
import shutil

CLAUDE = "claude-code/"
# Full model names, so a choice pins one version. Claude Code also accepts its aliases,
# which follow its latest models; ALIASES only labels them.
CLAUDE_MODELS = ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2")
ALIASES = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5",
           "opus": "claude-opus-5-5", "fable": "claude-fable-5-2"}
# Claude Code's --effort levels. A Claude Code run with no effort chosen uses DEFAULT_EFFORT,
# never the CLI's own default, which may be higher.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_EFFORT = "medium"
VERSIONED = re.compile(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
OPENCODE_DENIAL = re.compile(r"permission requested: (.+?); auto-rejecting")


def is_claude(model):
    return bool(model) and model.startswith(CLAUDE)


def split(model):
    """`provider/model#variant` → (provider/model, variant)."""
    base, _, variant = (model or "").partition("#")
    return base, variant


def effort(model):
    """Effort a run of `model` uses: the chosen one, else medium on Claude Code.
    OpenCode variants are model-specific, so an OpenCode model without one gets none."""
    variant = split(model)[1]
    return variant or (DEFAULT_EFFORT if is_claude(model) else "")


def check_effort(model):
    variant = split(model)[1]
    if is_claude(model) and variant and variant not in EFFORTS:
        raise ValueError(f"Claude Code effort must be one of {', '.join(EFFORTS)}.")
    return model


def with_effort(model, level):
    return f"{split(model)[0]}#{level}" if level else split(model)[0]


def model_name(model):
    """claude-code/claude-opus-5-5 or claude-code/opus → 'Opus 5.5'; others unchanged."""
    base = split(model)[0]
    if not is_claude(base):
        return base
    name = base.removeprefix(CLAUDE)
    match = VERSIONED.fullmatch(ALIASES.get(name, name))
    if not match:
        return name
    family, major, minor = match.groups()
    return f"{family.capitalize()} {major}" + (f".{minor}" if minor else "")


def label(model, reported=""):
    """What the UI shows for a chosen model: 'Opus 5.5 · medium'. A structured model
    report from the run names the exact version; the chosen ID carries the effort."""
    if not model and not reported:
        return "OpenCode default"
    if not is_claude(model or reported):  # OpenCode IDs and variants are shown as given.
        return reported or model
    name = model_name(reported if is_claude(reported) else model)
    return f"{name} · {effort(model or reported)}"


def opencode():
    return os.environ.get("HQ_OPENCODE", "opencode")


def claude():
    return os.environ.get("HQ_CLAUDE", "claude")


def claude_models():
    return [CLAUDE + name for name in CLAUDE_MODELS] if shutil.which(claude()) else []


def claude_command(task, title, *, auto, plan, read_tools):
    """Headless run. Anything that would need a prompt is denied, never left waiting."""
    name = split(check_effort(task["model"]))[0].removeprefix(CLAUDE)
    if plan:
        mode = "plan"
    elif auto:
        mode = os.environ.get("HQ_CLAUDE_AUTO_MODE", "auto")
    else:
        mode = os.environ.get("HQ_CLAUDE_MODE", "acceptEdits")
    command = [
        claude(), "-p", "--output-format", "stream-json", "--verbose",
        "--permission-mode", mode, "--permission-prompts", "none",
        "--model", name, "--effort", effort(task["model"]), "--name", title,
    ]
    if task["session"]:
        command += ["--resume", task["session"]]
    if read_tools:
        command += ["--tools", "Read,Glob,Grep"]
    return command


def tool_title(tool_input):
    if not isinstance(tool_input, dict):
        return ""
    for key in ("command", "file_path", "pattern", "path", "url", "description", "prompt"):
        if isinstance(tool_input.get(key), str):
            return tool_input[key].splitlines()[0][:120] if tool_input[key] else ""
    return ""


def denial_label(tool, tool_input=None):
    title = tool_title(tool_input)
    return f"{tool} ({title})" if title else str(tool)


def translate_claude(data):
    """Map one Claude Code stream-json event to zero or more OpenCode-style events."""
    sid = data.get("session_id") or ""
    base = {"sessionID": sid} if sid else {}
    kind = data.get("type")
    if kind == "system" and data.get("subtype") == "init":
        event = {"type": "step_start", **base, "part": {"sessionID": sid}}
        if data.get("model"):
            event["model"] = CLAUDE + str(data["model"])
        return [event]
    if kind == "assistant":
        message = data.get("message") or {}
        events = []
        for block in message.get("content") or []:
            if block.get("type") == "text" and block.get("text"):
                events.append({"type": "text", **base, "part": {"text": block["text"]}})
            elif block.get("type") == "tool_use":
                events.append({"type": "tool_use", **base, "part": {
                    "tool": block.get("name", "Tool"),
                    "state": {"status": "running", "title": tool_title(block.get("input"))},
                }})
        if events and message.get("model"):
            events[0]["model"] = CLAUDE + str(message["model"])
        return events
    if kind == "result":
        events = [
            {"type": "permission_denied", **base,
             "part": {"tool": denial_label(d.get("tool_name", "Tool"), d.get("tool_input"))}}
            for d in data.get("permission_denials") or [] if isinstance(d, dict)
        ]
        if data.get("is_error") or data.get("subtype", "success") != "success":
            message = data.get("result") or data.get("subtype") or "Claude Code failed"
            events.append({"type": "error", **base, "error": {"message": str(message)}})
        else:
            events.append({"type": "step_finish", **base, "part": {"reason": "stop"}})
        return events
    return []


def opencode_denial(text):
    """OpenCode's non-interactive run rejects prompts and reports them on stderr."""
    match = OPENCODE_DENIAL.search(ANSI.sub("", text))
    return match.group(1) if match else ""


def resume_command(task, remote=False):
    """Open a task's saved session interactively. Remote paths come from the VPS PATH."""
    model = task.get("launch_model") or task.get("chosen_model") or ""
    if is_claude(model):
        return ["claude" if remote else claude(), "--resume", task["session"]]
    return ["opencode" if remote else opencode(), "--session", task["session"]]
