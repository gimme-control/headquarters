"""Agent CLIs HQ can drive. OpenCode is the default; `claude-code/<model>` uses Claude Code.

Claude Code's stream-json events are translated into the OpenCode event shapes the
worker, logs and UI already understand, so the rest of HQ stays backend-agnostic.
"""

import os
import re
import shutil

CLAUDE = "claude-code/"
ANSI = re.compile(r"\x1b\[[0-9;]*m")
OPENCODE_DENIAL = re.compile(r"permission requested: (.+?); auto-rejecting")


def is_claude(model):
    return bool(model) and model.startswith(CLAUDE)


def split(model):
    """`provider/model#effort` → (provider/model, effort)."""
    base, _, variant = (model or "").partition("#")
    return base, variant


def label(model, reported=""):
    """The model a session reported, exactly as reported; before that, what was chosen.
    An effort is shown only when one was chosen. Nothing chosen runs the CLI default."""
    base, variant = split(model)
    shown = reported or base or "OpenCode default"
    return f"{shown}#{variant}" if variant else shown


def opencode():
    return os.environ.get("HQ_OPENCODE", "opencode")


def claude():
    return os.environ.get("HQ_CLAUDE", "claude")


def claude_available():
    """Claude Code has no model list to ask for: it accepts any model name or alias."""
    return bool(shutil.which(claude()))


def claude_command(task, title, *, auto, plan, read_tools):
    """Headless run. Anything that would need a prompt is denied, never left waiting."""
    base, effort = split(task["model"])
    if plan:
        mode = "plan"
    elif auto:
        mode = os.environ.get("HQ_CLAUDE_AUTO_MODE", "auto")
    else:
        mode = os.environ.get("HQ_CLAUDE_MODE", "acceptEdits")
    command = [
        claude(), "-p", "--output-format", "stream-json", "--verbose",
        "--permission-mode", mode, "--permission-prompts", "none",
        "--model", base.removeprefix(CLAUDE), "--name", title,
    ]
    if effort:  # Only when you chose one; otherwise Claude Code uses its own default.
        command += ["--effort", effort]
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
