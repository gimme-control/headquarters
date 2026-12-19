"""Presentation only. Grouping never hides an item or changes task state."""
from collections import Counter
from datetime import datetime, timezone

from rich.text import Text

from . import usage

# One palette for every list, reading pane and the status bar: (glyph, label, colour).
# ANSI names only, so the terminal theme decides the real colours. Yellow is the HQ accent.
STATUS = {
    "needs-you": ("●", "needs you", "red"),
    "Required": ("●", "needs you", "red"),
    "blocked": ("✗", "blocked", "red"),
    "review": ("◆", "ready for review", "yellow"),
    "Proposed": ("○", "question", "yellow"),
    "memo": ("◇", "done", "cyan"),
    "Made": ("✓", "decided", "dim"),
    "running": ("●", "running", "green"),
    "stopping": ("●", "stopping", "yellow"),
    "waiting": ("◌", "waiting", "dim"),
    "queued": ("○", "queued", "default"),
    "done": ("✓", "done", "dim"),
    "work": ("▪", "work", "dim"),
    "decision": ("○", "decisions", "dim"),
    "finding": ("◇", "reports", "dim"),
}
# Lists group rows under three plain headings (the Archive keeps its own by kind).
GROUPS = {
    "needs-you": "Needs you", "Required": "Needs you", "blocked": "Needs you",
    "review": "Needs you", "Proposed": "Needs you",
    "running": "Working", "stopping": "Working", "waiting": "Working", "queued": "Working",
    "memo": "Done", "Made": "Done", "done": "Done",
    "work": "Work", "decision": "Decisions", "finding": "Reports",
}
MARK = "▌"  # selected row: thin accent bar on the left


def glyph(state):
    mark, _, color = STATUS.get(state, ("·", state, "dim"))
    return Text(mark, color)


def group(state):
    return GROUPS.get(state, "Done")


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def age(at, now=None):
    """How long ago a UTC SQLite timestamp was: now, 5m, 3h, 2d, or the date."""
    try:
        then = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return ""
    seconds = ((now or utcnow()) - then).total_seconds()
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    if seconds < 14 * 86400:
        return f"{int(seconds // 86400)}d"
    return then.strftime("%d %b")


def clip(text, room):
    text = " ".join(str(text).split())
    return text if len(text) <= room else text[: max(1, room - 1)] + "…"


def memo_lines(rows, width=40):
    """Inbox rows like an email list, newest first: glyph, sender and age, then the headline."""
    for key, state, headline, sender, when in rows:
        line = Text(no_wrap=True, overflow="ellipsis")
        room = max(4, width - 4 - len(when) - 2)
        who = clip(sender, room)
        line.append(" ")
        line.append(glyph(state))
        line.append(" " + who, "dim")
        line.append(" " * max(2, width - 3 - len(who) - len(when)) + when, "dim")
        line.append("\n   " + clip(headline, max(4, width - 4)))
        yield str(key), line, 2


def lines(rows, width=40, aside=False):
    """List rows: a small dim heading per group, then glyph and title.
    With aside (Agents), each row has two lines like the Inbox: glyph, `Agent #N` and the
    row's fifth field (its model) dim, then the title."""
    counts = Counter(group(row[1]) for row in rows)
    previous = None
    for key, state, title, *rest in rows:
        extra = " ".join(str(rest[1]).split()) if aside and len(rest) > 1 and rest[1] else ""
        heading = group(state)
        line = Text(no_wrap=True, overflow="ellipsis")
        if previous != heading:
            if previous is not None:
                line.append("\n")
            line.append(" " + heading, "dim")
            line.append(f"  {counts[heading]}\n", "dim")
        if aside:
            agent = f"Agent #{key}"
            model = clip(extra, max(4, width - 6 - len(agent)))
            line.append(" ")
            line.append(glyph(state))
            line.append(" " + agent, "dim")
            line.append(" " * max(2, width - 3 - len(agent) - len(model)) + model, "dim")
            line.append("\n   " + clip(title, max(4, width - 4)))
            yield str(key), line, line.plain.count("\n") + 1
            previous = heading
            continue
        title = " ".join(str(title).split())
        room = max(4, width - 4)
        if len(title) > room:
            title = title[: room - 1] + "…"
        line.append(" ")
        line.append(glyph(state))
        line.append(" " + title)
        yield str(key), line, line.plain.count("\n") + 1
        previous = heading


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
    """Reading pane: bold title, one dim meta line, the body, then sections with content.
    Memos and decisions carry no number; only work does."""
    body = Text()
    if finding:
        body.append(finding["message"].strip(), "bold")
        state = finding.get("status") or "done"
        meta(body, STATUS.get(state, ("", state, ""))[1],
             f"from #{task['id']} {task['title']}" if task else "")
        if finding.get("memo"):
            body.append("\n\n" + finding["memo"].strip())
    elif decision:
        state = "decided" if decision["answer"] else STATUS.get(decision["kind"], ("", "question", ""))[1]
        body.append(decision["question"], "bold")
        meta(body, state, decision["source"] if decision["source"] != "You" else "")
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
        meta(body, status, f"Agent #{task['id']}", model, usage.brief(task.get("tokens"), task.get("cost")))
        question = questions.get(task["id"])
        if question:
            body.append("\n\n" + question["question"], "yellow")
        if status == "waiting":
            body.append("\n\nWaiting on #" + task["waiting"].replace(",", ", #"))
        note = task["activity"] if status in ("running", "stopping") else task["note"]
        if note and note != "Awaiting decision":
            body.append("\n\n" + note.strip())
        section(body, "Success criteria", task["criteria"])
    return body


MEMO_KIND = {"finding": "report", "question": "question", "task": "status"}


def memo_view(memo, decision=None, now=None):
    """A memo in full: bold headline, one dim line (from, state, age), then the body."""
    body = Text()
    body.append(memo["headline"], "bold")
    state = STATUS.get(memo["state"], ("", memo["state"], ""))[1]
    meta(body, f"From {memo['sender']}", f"{MEMO_KIND[memo['kind']]} · {state}",
         age(memo["at"], now))
    if memo["body"].strip():
        body.append("\n\n" + memo["body"].strip())
    elif memo["kind"] == "task":
        body.append("\n\nNo note yet. Press w to open this agent in Agents.", "dim")
    if decision and decision["answer"]:
        section(body, "Answer", decision["answer"])
    if decision and decision["kind"] == "Required" and not decision["answer"] and decision["task_id"]:
        body.append("\n\nAgent #%d is paused until you decide." % decision["task_id"], "yellow")
    return body
