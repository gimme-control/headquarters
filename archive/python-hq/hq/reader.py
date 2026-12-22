"""Presentation only. Grouping never hides an item or changes task state."""
from collections import Counter

from rich.text import Text

from . import usage

# One palette for every list, reading pane and the status bar: (glyph, label, colour).
# ANSI names only, so the terminal theme decides the real colours. Yellow is the HQ accent.
STATUS = {
    "needs-you": ("●", "Needs you", "red"),
    "Required": ("●", "Needs you", "red"),
    "blocked": ("●", "Blocked", "red"),
    "review": ("●", "Ready for review", "yellow"),
    "Proposed": ("○", "Question", "yellow"),
    "memo": ("✓", "Done", "cyan"),
    "Made": ("✓", "Decided", "dim"),
    "running": ("●", "Running", "green"),
    "stopping": ("●", "Stopping", "yellow"),
    "waiting": ("◌", "Waiting", "dim"),
    "queued": ("○", "Queued", "default"),
    "done": ("✓", "Done", "dim"),
    "work": ("▪", "Work", "dim"),
    "decision": ("✓", "Decisions", "dim"),
    "question": ("○", "Questions", "yellow"),
    "finding": ("◇", "Reports", "dim"),
}
# Lists group rows under three plain headings (the Archive keeps its own by kind).
GROUPS = {
    "needs-you": "Needs you", "Required": "Needs you", "blocked": "Needs you",
    "review": "Needs you", "Proposed": "Needs you",
    "running": "Working", "stopping": "Working", "waiting": "Working", "queued": "Working",
    "memo": "Done", "Made": "Done", "done": "Done",
    "work": "Work", "decision": "Decisions", "finding": "Reports", "question": "Questions",
}
MARK = "▌"  # selected row: thin accent bar on the left


def glyph(state):
    mark, _, color = STATUS.get(state, ("·", state, "dim"))
    return Text(mark, color)


def label(state):
    return STATUS[state][1] if state in STATUS else state.capitalize()


def group(state):
    return GROUPS.get(state, "Done")


def memo_lines(rows, width=40):
    """Show the sender above the subject, with no timestamp."""
    for key, state, headline, sender in rows:
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(" ")
        line.append(glyph(state))
        for prefix, text, style in ((" ", sender, "dim"), ("\n   ", headline, "")):
            value = " ".join(text.split())
            room = max(4, width - 4)
            line.append(prefix + (value if len(value) <= room else value[:room-1] + "…"), style)
        yield key, line, 2


def archive_rows(tasks, decisions, findings):
    """One row per record. The final field holds extra searchable text."""
    rows = []
    for tid, task in tasks.items():
        if task["deleted"]:
            key = f"t{tid}"
            rows.append((key, "work", task["title"],
                         f"#{tid} {task['status']} {task['note']} {task['criteria']}"))
    for key, row in findings.items():
        task = tasks.get(row["task_id"])
        if task and (row["seen"] or row["routine"] or task["deleted"]):
            rows.append((key, "finding", row["message"],
                         f"#{task['id']} {task['title']} {row['memo']}"))
    for key, row in decisions.items():
        task = tasks.get(row["task_id"])
        link = f"#{task['id']} {task['title']}" if task else ""
        rows.append((key, "decision" if row["answer"] else "question", row["question"],
                     f"{row['answer']} {row['source']} {row['facts']} {row['options']} {link}"))
    return rows


def lines(rows, width=40, *, grouped=True):
    """List rows: a small dim heading per group, then glyph and title."""
    counts = Counter(group(row[1]) for row in rows)
    previous = None
    for key, state, title, *_ in rows:
        heading = group(state)
        line = Text(no_wrap=True, overflow="ellipsis")
        if grouped and previous != heading:
            if previous is not None:
                line.append("\n")
            line.append(" " + heading, "dim")
            line.append(f"  {counts[heading]}\n", "dim")
        if not grouped:
            kind = {"work": "Task", "finding": "Memo", "decision": "Decision", "question": "Open question"}
            title = f"{kind[state]} · {title}"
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
        meta(body, label(state),
             f"From Agent #{task['id']} · {task['title']}" if task else "")
        if finding.get("memo"):
            body.append("\n\n" + finding["memo"].strip())
    elif decision:
        state = "Decided" if decision["answer"] else label(decision["kind"])
        body.append(decision["question"], "bold")
        meta(body, state, decision["source"])
        section(body, "Answer", decision["answer"])
        section(body, "Facts", decision["facts"])
        reason = decision.get("options")
        if reason and reason != decision["facts"]:
            section(body, "Reason" if decision.get("origin_kind") == "Made" else "Options", reason)
        if task:
            section(body, "Work", f"#{task['id']}  {task['title']}")
            if task.get("deleted"):
                body.append("\nRestore this work to change the decision.", "dim")
            elif decision["kind"] == "Required" and not decision["answer"]:
                body.append("\nPaused until you decide", "yellow")
    elif task:
        status = "waiting" if task["status"] == "queued" and task.get("waiting") else task["status"]
        display = ("Archived  ·  " if task.get("deleted") else "") + label(status)
        body.append(task["title"], "bold")
        meta(body, display, f"#{task['id']}", model, usage.brief(task.get("tokens"), task.get("cost")))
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
