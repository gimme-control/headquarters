"""Turn an agent's event stream on stdin into a readable log on stdout.

    agent-log.py MEMO RESUME

MEMO gets the agent's final message. RESUME gets the session ID, for agents that pick
their own. When a usage limit refuses the job, the file limit next to MEMO gets the
time it ends. Output that is not an event is passed on, and is the memo of an agent that
sends no events. oracle-job.sh and laptop-job.sh use it.
"""
import json, re, sys, time
from pathlib import Path
memo, resume = sys.argv[1:]
result = last = known = None
LIMIT = 60000
raw = bytearray()


def message(text):
    if not isinstance(text, str):
        raise TypeError("expected message text")
    # A NUL cannot travel through argv or the coordinator protocol.
    return text.replace("\0", "")


def say(text, lead="", lines=None):
    rows = str(text).strip().splitlines()
    for row in rows[:lines]:
        print(lead + (row[:200] if lines else row))
    if lines and len(rows) > lines:
        print(f"{lead}({len(rows) - lines} more lines)")


def used(tool, given):
    detail = next((given[k] for k in ("command", "file_path", "filePath", "pattern", "url", "query", "description")
                   if given.get(k)), "")
    say(tool + " " + str(detail), "> ", 1)


def remember(session):
    global known
    if session != known:
        known = session
        with open(resume, "a") as f:
            f.write("session=" + session + "\n")


def limited(until):
    Path(memo).with_name("limit").write_text(str(int(until)))


def event(e):
    global result, last
    kind, item, part = e.get("type"), e.get("item") or {}, e.get("part") or {}
    if re.fullmatch("ses_[0-9A-Za-z]{8,64}", str(e.get("sessionID"))):  # OpenCode, in every event
        remember(e["sessionID"])
    if kind == "thread.started" and re.fullmatch("[0-9A-Fa-f-]{32,64}", e["thread_id"]):
        remember(e["thread_id"])
    elif kind == "text":
        last = message(part["text"])
        say(last)
    elif kind == "tool_use":
        used(part["tool"], part["state"]["input"])
        say(part["state"].get("output") or "", "  ", 3)
    elif kind in ("assistant", "user"):
        content = e["message"]["content"]
        for part in content if isinstance(content, list) else []:
            if part["type"] == "text" and kind == "assistant":
                last = message(part["text"])
                say(last)
            elif part["type"] == "tool_use":
                used(part["name"], part["input"])
            elif part["type"] == "tool_result":
                got = part.get("content") or ""
                say(got if isinstance(got, str) else "\n".join(p.get("text", "") for p in got), "  ", 3)
    elif kind == "rate_limit_event" and e["rate_limit_info"]["status"] == "rejected":  # Claude
        limited(e["rate_limit_info"]["resetsAt"])
    elif kind == "result":
        result = message(e.get("result") or "")
        if result != last:
            say(result or e.get("subtype"))
    elif kind == "item.started" and item["type"] == "command_execution":
        say(item["command"], "> ", 1)
    elif kind == "item.completed" and item["type"] == "command_execution":
        say(item.get("aggregated_output") or "", "  ", 3)
    elif kind == "item.completed" and item["type"] == "agent_message":
        last = message(item["text"])
        say(last)
    elif kind == "item.completed" and item["type"] == "file_change":
        say("changed " + " ".join(c["path"] for c in item["changes"]), "> ", 1)
    elif kind in ("turn.failed", "error"):
        text = (e.get("error") or e)["message"]
        say(text)
        left = re.findall(r"(\d+) (day|hour|minute)", text.partition("again in ")[2])  # Codex
        if left:
            limited(time.time() + sum(int(n) * dict(day=86400, hour=3600, minute=60)[unit] for n, unit in left))


sys.stdout.reconfigure(errors="replace", line_buffering=True)
for line in sys.stdin.buffer:
    text = line.decode("utf-8", "replace")
    try:
        e = json.loads(text)
        if not isinstance(e, dict) or "type" not in e:
            raise ValueError
    except (ValueError, RecursionError):
        raw.extend(message(text).encode())
        del raw[:-LIMIT]
        print(text, end="")
        continue
    try:
        event(e)
    except (KeyError, TypeError, AttributeError):
        pass  # an event this version does not know
with open(memo, "wb") as f:
    data = (result or last).encode("utf-8", "replace") if result or last else raw
    f.write(data[-LIMIT:].decode("utf-8", "ignore").encode())
