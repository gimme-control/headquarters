"""Renders a Learn thread inside the Chat tab: the item card and the conversation."""

from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text

from . import chat, learning, memory

# Chat keys in an item thread. Digits stay reserved for switching views.
KEYS = {"d": "choose", "w": "work", "K": "background"}
CHIPS = [("choose", "d decide"), ("work", "w work")]
RECEIPT_STYLE = {"sent": "#8dcaba", "pending": "#d9b45b", "refused": "#ff8585",
                 "cancelled": "#999999"}


def load(rows, topic, finding=None):
    """All data an item thread shows; equal snapshots mean nothing to redraw."""
    decision, task = learning.subject(rows, topic)
    questions, findings = learning.related(rows, task["id"]) if task else ([], [])
    if finding:
        findings = [finding, *(r for r in findings if r["id"] != finding["id"])]
    turns = rows(*chat.visible(
        topic, None, None, "id,question,answer,status,chosen_model,reported_model,replied", 50
    ))
    receipts = learning.receipts(rows, (t["id"] for t in turns))
    turns = [dict(t, receipts=receipts.get(t["id"], [])) for t in turns]
    return decision, task, questions, findings, turns


def title(decision, task, finding=None):
    if finding:
        return f"Finding #{finding['id']} · work #{task['id']}"
    return f"{decision['kind']} #{decision['id']}" if decision else f"Work #{task['id']} · {task['status']}"


def scope(task):
    """What Learn can do with a message in this thread."""
    if not task:
        return "answers only · no linked work"
    if task.get("note") == "Awaiting decision":
        return "read-only · use Decide to resume"
    return f"talks to #{task['id']}'s agent"


def card(decision, task, findings):
    """The item under discussion: question, evidence, linked work and findings."""
    content = []
    if decision:
        content.append(Text(memory.decision_question(decision), "bold #ffffff"))
        facts = learning.decision_facts(decision)
        if facts:
            content.append(Text(f"Evidence · {decision['source']}\n", "#8dcaba") + Text(facts))
        if decision["answer"]:
            content.append(Text(f"Recorded choice · {decision['answer']}", "#b6b6b6"))
        else:
            paused = task and decision["kind"] == "Required"
            state = "Work paused" if paused else "Nonblocking"
            content.append(Text(f"{state} · Only Decide saves an answer.", "#bbbbbb"))
    if task:
        content.append(Text(
            f"Work #{task['id']} · {task['status']} · {memory.neutral(task['title'], 'Linked task')}",
            "bold #8dcaba",
        ))
        content.append(Text(memory.neutral_lines(task["criteria"])))
        if task["note"] and task["note"] != "Awaiting decision":
            content.append(Text(memory.neutral_lines(task["note"]), "#bbbbbb"))
        for finding in findings[:3]:
            content.append(Text(
                f"Finding #{finding['id']} · {memory.neutral(finding['message'])}", "#b9d5cd"
            ))
            if "memo" in finding.keys() and finding["memo"]:
                content.extend([Text(finding["memo"]), Text("")])
    return content


def receipt(row):
    line = Text("↳ " + row["receipt"], RECEIPT_STYLE.get(row["status"], "#bbbbbb"))
    if row["mode"]:  # malformed lines carry no mode and are not echoed
        excerpt = " ".join(row["instruction"].split())
        line.append(f"  “{excerpt[:120]}{'…' if len(excerpt) > 120 else ''}”", "#8a8a8a")
    return line


def reply(turn):
    if turn["status"] == "sent":
        parts = [Markdown(turn["answer"])] if turn["answer"] else []
        parts += [receipt(r) for r in turn.get("receipts", [])]
        return Group(*parts)
    if turn["status"] == "failed":
        return Text(turn["answer"], "#ff8585")
    return Text({"queued": "Queued · sent when the task is not running…", "stopping": "Stopping…"}.get(
        turn["status"], "Working…   Ctrl+X or /stop to stop"), "dim")


def meta(turn):
    from .ui import reply_meta

    return reply_meta(turn)


def discussion(turns):
    """Earlier turns, oldest first, plus the newest reply rendered separately so a
    long new reply can open at its beginning. `turns` is newest first."""
    from .ui import user_block

    content = []
    if not turns:
        content.append(Text("\nAsk about this item, or tell the agent what to do.", "#999999"))
        return content, None
    for index in range(len(turns) - 1, -1, -1):
        turn = turns[index]
        label = Text("\nLearn", "bold #d9825b")
        if turn["status"] in ("sent", "failed"):
            label.append("  " + meta(turn), "#6f6f6f")
        content.append(label)
        if turn["question"]:
            # Same block as Chat user messages: "> " marker on the user highlight.
            content.append(user_block(turn["question"]))
            content.append(Text(""))
        if index:
            content.append(reply(turn))
    return content, reply(turns[0])
