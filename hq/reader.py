"""Presentation only. Filtering never dismisses an item or changes task state."""
import re
from collections import Counter

from rich.text import Text

from . import memory, usage

SECTIONS = {
    "Required": ("Needs your decision", "bright_red"),
    "blocked": ("Blocked", "red"),
    "review": ("Ready for review", "bright_yellow"),
    "Proposed": ("For discussion", "yellow"),
    "Finding": ("Findings", "cyan"),
    "routine": ("Routine updates", "dim"),
    "running": ("Running", "green"),
    "stopping": ("Stopping", "yellow"),
    "waiting": ("Waiting on other work", "yellow"),
    "queued": ("Queued", "cyan"),
    "done": ("Completed", "dim"),
    "pinned": ("Pinned", "cyan"),
}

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


def focus(items, pinned=()):
    """Keep all holds, pins and reviews. Bound only the nonblocking backlog."""
    counts = Counter()
    for item in items:
        _, kind, title, _ = item
        if kind == "routine":
            continue
        if item[0] not in pinned and kind in ("Finding", "Proposed") and not title.startswith("Permission denied"):
            counts[kind] += 1
            if counts[kind] > (6 if kind == "Finding" else 4):
                continue
        yield item


def lines(rows):
    counts = Counter(row[1] for row in rows)
    previous = None
    for key, group, title, *_ in rows:
        label, color = SECTIONS[group]
        line = Text(no_wrap=True, overflow="ellipsis")
        if previous != group:
            if previous is not None:
                line.append("\n")
            line.append(label, "bold " + color)
            line.append(f"  {counts[group]}\n", "dim")
        line.append("  " + " ".join(title.split()))
        yield str(key), line, line.plain.count("\n") + 1
        previous = group


def preview(key, task, decision, finding, questions, model):
    body = Text()
    if finding:
        body.append(f"FINDING  {finding['id']}     ·     {finding['created'] or ''} UTC\n\n", "dim cyan")
        body.append(finding["message"].strip(), "bold")
        if finding.get("memo"):
            body.append("\n\n" + finding["memo"].strip())
        elif finding.get("memo_state") == "queued":
            body.append("\n\nWriting memo…", "yellow")
        elif finding.get("memo_state") == "failed":
            body.append("\n\nMemo unavailable. Press w to retry.", "yellow")
        else:
            body.append("\n\nw  Write a memo from this finding and its evidence", "dim")
        if task:
            body.append(f"\n\nWork #{task['id']}   {task['title']}", "dim")
            body.append("\nEnter  Discuss    ·    w in Learn  Inspect work", "dim")
    elif decision:
        label = "Recorded decision" if decision["answer"] else SECTIONS[decision["kind"]][0]
        body.append(f"{label.upper()}   ·   #{decision['id']}\n\n", "bold yellow")
        body.append(memory.decision_question(decision), "bold")
        if decision["answer"]:
            body.append("\n\n" + decision["answer"])
        if decision["facts"]:
            body.append("\n\n" + decision["facts"])
        if task:
            body.append(f"\n\nWork #{task['id']}   {task['title']}", "dim")
            if decision["kind"] == "Required" and not decision["answer"]:
                body.append("\nPaused until you decide", "yellow")
        body.append("\n\nEnter  Open    ·    d  Decide", "dim")
    elif task:
        status = "waiting" if task["status"] == "queued" and task["waiting"] else task["status"]
        body.append(f"{status.upper()}   ·   #{key}", SECTIONS[status][1])
        body.append("   ·   " + model, "dim")
        body.append("\n\n" + task["title"], "bold")
        question = questions.get(task["id"])
        if question:
            body.append("\n\n" + memory.decision_question(question), "yellow")
        if status == "waiting":
            body.append("\n\nWaiting for #" + task["waiting"].replace(",", ", #"))
        note = task["activity"] if status in ("running", "stopping") else task["note"]
        if note and note != "Awaiting decision":
            body.append("\n\n" + note)
        body.append("\n\nSuccess criteria\n", "dim")
        body.append(task["criteria"])
        if task["worktree"]:
            body.append("\n\n" + task["worktree"], "dim")
        spent = usage.brief(task["tokens"], task["cost"])
        body.append("\n\n" + "   ·   ".join(filter(None, (f"Priority {task['priority']}", spent,
                    task["updated"] + " UTC"))), "dim")
        body.append("\nEnter  Inspect    ·    e  Discuss", "dim")
    return body

