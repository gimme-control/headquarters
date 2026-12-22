"""Read-only transcript of a task's agent session, built from the captured event stream.

Sources (never the live process): Claude Code tasks read `logs/task-N.session.jsonl`, the raw
`claude -p --output-format stream-json` lines the worker tees there. OpenCode tasks read
`logs/task-N.log`, which already holds OpenCode's raw `--format json` events. Nothing here
starts, attaches to, resumes or writes to an agent session.
"""

import json

from . import backends, store

TAIL_WINDOW = 1024 * 1024   # first read starts at most this far from the end
CHUNK = 512 * 1024          # bytes read per poll, so a large backlog never stalls the UI
PREVIEW_LINES = 3           # collapsed tool result / thinking lines, like Claude Code
INPUT_PREVIEW = 160         # collapsed characters per extra tool input

CLAUDE_GAPS = ""
CLAUDE_TRANSLATED_GAP = (
    "Captured before full session capture existed: tool inputs beyond a one-line title and "
    "tool results were not recorded for this run."
)
OPENCODE_GAPS = (
    "OpenCode emits a tool call once it has finished, so a tool still in progress is not "
    "shown; the prompt sent to the agent is not part of the event stream."
)


def session_path(task_id):
    folder = store.home() / "logs"
    folder.mkdir(exist_ok=True)
    return folder / f"task-{task_id}.session.jsonl"


def source(task):
    """(path, kind, gap note) for the task's latest launched backend."""
    from .worker import log_path

    model = task.get("launch_model") or task.get("chosen_model") or ""
    if backends.is_claude(model):
        raw = session_path(task["id"])
        if raw.exists():
            return raw, "claude", CLAUDE_GAPS
        return log_path(task["id"]), "claude-translated", CLAUDE_TRANSLATED_GAP
    return log_path(task["id"]), "opencode", OPENCODE_GAPS


def read_chunk(path, offset=None, limit=CHUNK):
    """Complete lines from `offset` (None: near the end). Opens the file read-only."""
    result = {"offset": offset or 0, "lines": [], "reset": False}
    try:
        size = path.stat().st_size
    except OSError:
        return result
    start = offset
    partial = False
    if start is None or start > size:  # first read, or the file was truncated
        result["reset"] = start is not None
        start = max(0, size - TAIL_WINDOW)
        partial = start > 0
    lines = []
    with path.open("rb") as file:
        file.seek(start)
        data = file.read(limit)
        if partial or (len(data) == limit and b"\n" not in data):
            # Mid-line start, or one event larger than a chunk: skip to the next line.
            if not partial:
                lines.append(f"[event over {limit // 1024} KB not shown]")
            while b"\n" not in data and len(data):
                start += len(data)
                data = file.read(limit)
            cut = data.find(b"\n")
            start, data = start + cut + 1, data[cut + 1:] if cut >= 0 else b""
    end = data.rfind(b"\n")
    result["offset"] = start + end + 1 if end >= 0 else start
    if end >= 0:
        lines += data[: end + 1].decode(errors="replace").splitlines()
    result["lines"] = lines
    return result


def chunk_for(task, offset=None, limit=CHUNK):
    path, kind, note = source(task)
    chunk = read_chunk(path, offset, limit)
    return dict(chunk, path=str(path), kind=kind, note=note)


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for block in value:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
                elif block.get("type") == "image":
                    parts.append("[image]")
                else:
                    parts.append(json.dumps(block, ensure_ascii=False))
            else:
                parts.append(str(block))
        return "\n".join(parts)
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, indent=1)


def primary_key(tool_input):
    if not isinstance(tool_input, dict):
        return None
    for key in ("command", "file_path", "pattern", "path", "url", "description", "prompt",
                "filePath", "query"):
        if isinstance(tool_input.get(key), str):
            return key
    return None


class Transcript:
    """Turns event lines into display items. Items are plain dicts so they can be re-rendered."""

    def __init__(self):
        self.items = []
        self.tools = {}

    def feed(self, line, kind):
        new = self.parse(line, kind)
        for item in new:
            if item["kind"] == "tool" and item.get("id"):
                self.tools[item["id"]] = item
            if item["kind"] == "result":
                call = self.tools.get(item.get("id"))
                item["call"] = call
                item["adjacent"] = bool(self.items) and self.items[-1] is call
            self.items.append(item)
        return new

    def parse(self, line, kind):
        if line.startswith("--- Attempt ") and line.rstrip().endswith("---"):
            return [{"kind": "attempt", "text": line.strip("- \n")}]
        if not line.strip():
            return []
        try:
            data = json.loads(line)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return [{"kind": "raw", "text": backends.ANSI.sub("", line)}]
        if kind == "claude":
            return self.claude(data)
        return self.opencode(data)

    def claude(self, data):
        kind = data.get("type")
        if kind == "system":
            if data.get("subtype") == "init":
                bits = [f"Session {data.get('session_id', '?')}", str(data.get("model") or ""),
                        str(data.get("cwd") or "")]
                return [{"kind": "meta", "text": " · ".join(filter(None, bits))}]
            return [{"kind": "meta", "text": f"system · {data.get('subtype', '')}"}]
        if kind == "assistant":
            message = data.get("message") or {}
            items = []
            if data.get("error"):
                items.append({"kind": "error", "text": str(data["error"])})
            for block in message.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    items.append({"kind": "text", "text": block["text"]})
                elif block.get("type") == "thinking" and block.get("thinking"):
                    items.append({"kind": "thinking", "text": block["thinking"]})
                elif block.get("type") == "tool_use":
                    items.append({"kind": "tool", "name": block.get("name", "Tool"),
                                  "input": block.get("input"), "id": block.get("id")})
            return items
        if kind == "user":
            content = (data.get("message") or {}).get("content")
            if isinstance(content, str):
                return [{"kind": "user", "text": content}]
            items = []
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result":
                    items.append({"kind": "result", "id": block.get("tool_use_id"),
                                  "text": _text(block.get("content")),
                                  "error": bool(block.get("is_error"))})
                elif block.get("type") == "text" and block.get("text"):
                    items.append({"kind": "user", "text": block["text"]})
            return items
        if kind == "result":
            items = [{"kind": "error", "text": "Permission denied: " + backends.denial_label(
                d.get("tool_name", "Tool"), d.get("tool_input"))}
                for d in data.get("permission_denials") or [] if isinstance(d, dict)]
            if data.get("is_error") or data.get("subtype", "success") != "success":
                items.append({"kind": "error", "text": str(
                    data.get("result") or data.get("subtype") or "Claude Code failed")})
            else:
                bits = ["Done"]
                if data.get("num_turns") is not None:
                    bits.append(f"{data['num_turns']} turns")
                if isinstance(data.get("duration_ms"), (int, float)):
                    bits.append(f"{data['duration_ms'] / 1000:.0f}s")
                if isinstance(data.get("total_cost_usd"), (int, float)):
                    bits.append(f"${data['total_cost_usd']:.2f}")
                items.append({"kind": "meta", "text": " · ".join(bits)})
            return items
        return []

    def opencode(self, data):
        kind = data.get("type")
        part = data.get("part") or {}
        if kind == "text" and part.get("text"):
            return [{"kind": "text", "text": str(part["text"])}]
        if kind == "reasoning" and part.get("text"):
            return [{"kind": "thinking", "text": str(part["text"])}]
        if kind == "error":
            error = data.get("error")
            message = error.get("message") or error if isinstance(error, dict) else error
            return [{"kind": "error", "text": str(message or "OpenCode failed")}]
        if kind == "permission_denied":
            return [{"kind": "error", "text": f"Permission denied: {part.get('tool', 'Tool')}"}]
        if kind == "tool_use":
            state = part.get("state") or {}
            tool_input = state.get("input")
            if tool_input is None and state.get("title"):
                tool_input = {"title": state["title"]}  # translated Claude event: title only
            call_id = part.get("callID") or part.get("id")
            items = [{"kind": "tool", "name": part.get("tool", "Tool"), "input": tool_input,
                      "id": call_id}]
            if state.get("status") == "completed":
                items.append({"kind": "result", "id": call_id, "text": _text(state.get("output")),
                              "error": False})
            elif state.get("status") == "error":
                items.append({"kind": "result", "id": call_id, "error": True,
                              "text": _text(state.get("error") or "Tool failed")})
            return items
        return []
