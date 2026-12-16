"""Renders an item discussion (Learn) inside the Chat tab. Discussion never authorizes work."""

from rich.markdown import Markdown
from rich.text import Text

from . import learning, memory

# Chat keys in an item thread. Digits stay reserved for switching views.
KEYS = {"B": "brief", "U": "understand", "D": "deep", "T": "compare", "t": "compare",
        "p": "challenge", "d": "choose", "w": "work", "K": "background"}
CHIPS = [("brief", "B brief"), ("understand", "U explain"), ("deep", "D deep"),
         ("compare", "T compare"), ("challenge", "p my take"), ("choose", "d decide"),
         ("work", "w work")]


def load(rows, topic, finding=None):
    """All data an item thread shows; equal snapshots mean nothing to redraw."""
    decision, task = learning.subject(rows, topic)
    questions, findings = learning.related(rows, task["id"]) if task else ([], [])
    if finding:
        findings = [finding, *(r for r in findings if r["id"] != finding["id"])]
    turns = rows(
        "SELECT mode,question,answer,status FROM turns WHERE topic=? ORDER BY id DESC LIMIT 50",
        (topic,),
    )
    return decision, task, questions, findings, turns


def title(decision, task, finding=None):
    if finding:
        return f"Finding #{finding['id']} · work #{task['id']}"
    return f"{decision['kind']} #{decision['id']}" if decision else f"Work #{task['id']} · {task['status']}"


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
            f"Work #{task['id']} · {memory.neutral(task['title'], 'Linked task')}", "bold #8dcaba"
        ))
        content.append(Text(memory.neutral_lines(task["criteria"])))
        if task["note"] and task["note"] != "Awaiting decision":
            content.append(Text(memory.neutral_lines(task["note"]), "#bbbbbb"))
        for finding in findings[:3]:
            content.append(Text(
                f"Finding #{finding['id']} · {memory.neutral(finding['message'])}", "#b9d5cd"
            ))
    return content


def reply(turn):
    if turn["status"] == "sent":
        return Markdown(turn["answer"])
    if turn["status"] == "failed":
        return Text(turn["answer"], "#ff8585")
    return Text("Queued…" if turn["status"] == "queued" else "Reading the evidence…", "dim")


def discussion(turns):
    """Earlier turns, oldest first, plus the newest reply rendered separately so a
    long new lesson can open at its beginning. `turns` is newest first."""
    content = []
    if not turns:
        content.append(Text("\nPick a depth below or ask your own question.", "#999999"))
        return content, None
    for index in range(len(turns) - 1, -1, -1):
        turn = turns[index]
        content.append(Text("\n" + learning.LESSONS[turn["mode"]][0], "bold #e5ae74"))
        if turn["question"]:
            content.append(Text(turn["question"] + "\n"))
        if index:
            content.append(reply(turn))
    return content, reply(turns[0])
