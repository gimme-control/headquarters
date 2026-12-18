"""Presentation only. Grouping never hides an item or changes task state."""
import re
from collections import Counter
from datetime import datetime, timezone

from rich.text import Text

from . import memory, usage

# One palette for every list, reading pane and the status bar: (glyph, label, colour).
# ANSI names only, so the terminal theme decides the real colours. Yellow is the HQ accent.
STATUS = {
    "Required": ("●", "needs you", "red"),
    "blocked": ("✗", "blocked", "red"),
    "review": ("◆", "ready for review", "yellow"),
    "Proposed": ("○", "for discussion", "yellow"),
    "pinned": ("▪", "added by you", "default"),
    "Finding": ("◇", "findings", "cyan"),
    "routine": ("·", "routine", "dim"),
    "running": ("●", "running", "green"),
    "stopping": ("●", "stopping", "yellow"),
    "waiting": ("◌", "waiting", "dim"),
    "queued": ("○", "queued", "default"),
    "done": ("✓", "done", "dim"),
    "work": ("▪", "work", "dim"),
    "decision": ("○", "decisions", "dim"),
    "finding": ("◇", "findings", "dim"),
}
MARK = "▌"  # selected row: thin accent bar on the left


def glyph(state):
    mark, _, color = STATUS.get(state, ("·", state, "dim"))
    return Text(mark, color)


def ago(stamp, now=None):
    """'now', '5m', '3h', '2d', or a short date for anything older than a month."""
    if not stamp:
        return ""
    try:
        when = datetime.strptime(str(stamp)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    seconds = ((now or datetime.now(timezone.utc)) - when).total_seconds()
    for limit, size, unit in ((60, 1, ""), (3600, 60, "m"), (86400, 3600, "h"), (86400 * 30, 86400, "d")):
        if seconds < limit:
            return "now" if not unit else f"{int(seconds // size)}{unit}"
    return when.strftime("%b %-d")


# Only recognize unambiguous housekeeping in pre-memo records. Never drop caveats.
HOUSEKEEPING = re.compile(
    r"(?:pushed|committed|merged|deployed|restarted|installed|updated) [\w./@ -]{1,90}[.!]?$", re.I
)
CAVEAT = re.compile(r"\b(?:but|not|except|without|pending|failed|risk|warning|unknown|unverified|error)\b", re.I)


def routine(finding):
    message = finding["message"].strip()
    return bool(finding.get("routine") or
                (not finding.get("memo") and HOUSEKEEPING.fullmatch(message) and not CAVEAT.search(message)))


def inbox_rows(items, findings):
    groups = {}
    for key, kind, title, detail in items:
        if kind == "Finding":
            kind = "routine" if routine(findings[key]) else kind
        elif kind not in ("Required", "Proposed", "review", "blocked"):
            kind = "pinned"
        groups.setdefault(kind, []).append((key, kind, title, detail))
    return [row for kind in ("Required", "blocked", "review", "Proposed", "pinned", "Finding", "routine")
            for row in groups.get(kind, [])]


def lines(rows, width=40, ages=None):
    """List rows: a small dim label per group, then glyph, title and a dim age on the right."""
    counts = Counter(row[1] for row in rows)
    ages = ages or {}
    previous = None
    for key, group, title, *_ in rows:
        line = Text(no_wrap=True, overflow="ellipsis")
        if previous != group:
            if previous is not None:
                line.append("\n")
            line.append(" " + STATUS.get(group, ("", group, ""))[1], "dim")
            line.append(f"  {counts[group]}\n", "dim")
        age = ages.get(str(key), "")
        title = " ".join(title.split())
        room = max(4, width - 4 - (len(age) + 1 if age else 0))
        if len(title) > room:
            title = title[: room - 1] + "…"
        line.append(" ")
        line.append(glyph(group))
        line.append(" " + title)
        if age:
            line.append(" " * (room - len(title) + 1) + age, "dim")
        yield str(key), line, line.plain.count("\n") + 1
        previous = group


def mark(line):
    """The selected row: accent bar in the left column and a bold title, nothing else."""
    start = line.plain.rfind("\n") + 1
    marked = line[:start]
    marked.append(MARK, "yellow")
    rest = line[start + 1:]
    rest.stylize("bold", 2, len(rest))
    return marked + rest


def section(body, label, text, style=""):
    if text and text.strip():
        body.append(f"\n\n{label}\n", "dim")
        body.append(text.strip(), style)


def meta(body, *parts):
    body.append("\n" + "  ·  ".join(p for p in parts if p), "dim")


def preview(key, task, decision, finding, questions, model):
    """Reading pane: bold title, one dim meta line, the body, then sections with content."""
    body = Text()
    if finding:
        body.append(finding["message"].strip(), "bold")
        meta(body, "routine finding" if routine(finding) else "finding", f"#{finding['id']}",
             ago(finding["created"]))
        if finding.get("memo"):
            body.append("\n\n" + finding["memo"].strip())
        elif finding.get("memo_state") == "queued":
            body.append("\n\nWriting memo…", "yellow")
        elif finding.get("memo_state") == "failed":
            body.append("\n\nMemo unavailable.", "yellow")
        if task:
            section(body, "Work", f"#{task['id']}  {task['title']}")
    elif decision:
        state = "decided" if decision["answer"] else STATUS.get(decision["kind"], ("", "decision", ""))[1]
        body.append(memory.decision_question(decision), "bold")
        meta(body, state, f"#{decision['id']}", decision["source"] if decision["source"] != "You" else "")
        section(body, "Answer", decision["answer"])
        section(body, "Facts", decision["facts"])
        if task:
            section(body, "Work", f"#{task['id']}  {task['title']}")
            if decision["kind"] == "Required" and not decision["answer"]:
                body.append("\nPaused until you decide", "yellow")
    elif task:
        status = "waiting" if task["status"] == "queued" and task.get("waiting") else task["status"]
        if task.get("deleted"):
            status = "archived · " + status
        body.append(task["title"], "bold")
        meta(body, status, f"#{task['id']}", model, ago(task["updated"]),
             usage.brief(task.get("tokens"), task.get("cost")))
        question = questions.get(task["id"])
        if question:
            body.append("\n\n" + memory.decision_question(question), "yellow")
        if status == "waiting":
            body.append("\n\nWaiting on #" + task["waiting"].replace(",", ", #"))
        note = task["activity"] if status in ("running", "stopping") else task["note"]
        if note and note != "Awaiting decision":
            body.append("\n\n" + note.strip())
        section(body, "Success criteria", task["criteria"])
    return body
