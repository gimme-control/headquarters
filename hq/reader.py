"""Presentation only. Grouping never hides an item or changes task state."""
from collections import Counter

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
ORDER = ("Needs you", "Working", "Done")
MARK = "▌"  # selected row: thin accent bar on the left


def glyph(state):
    mark, _, color = STATUS.get(state, ("·", state, "dim"))
    return Text(mark, color)


def group(state):
    return GROUPS.get(state, "Done")


def inbox_rows(items):
    """Needs you first, then Working, then Done; order within a group is kept."""
    return sorted(items, key=lambda row: ORDER.index(group(row[1])))


def lines(rows, width=40):
    """List rows: a small dim heading per group, then glyph and title."""
    counts = Counter(group(row[1]) for row in rows)
    previous = None
    for key, state, title, *_ in rows:
        heading = group(state)
        line = Text(no_wrap=True, overflow="ellipsis")
        if previous != heading:
            if previous is not None:
                line.append("\n")
            line.append(" " + heading, "dim")
            line.append(f"  {counts[heading]}\n", "dim")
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
        meta(body, status, f"#{task['id']}", model, usage.brief(task.get("tokens"), task.get("cost")))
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
