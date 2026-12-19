"""The Inbox: memos from agents, newest first, read like an email inbox.

A memo is one of:
- a finding (an agent's report) that is not routine;
- an unanswered decision question;
- a task in blocked or review status that no report covers, shown with its note.

Routine findings go straight to the Archive, so every memo stays findable. Archiving (x)
moves a memo to the Archive and r restores it. Nothing here changes task state or answers
a decision. Inbox flags: 0 follows state, 1 restored, -1 archived.
"""

from datetime import datetime, timedelta

from . import store

# A blocked or review task whose report arrived with the state change speaks through that
# report. The task itself is listed only when no report covers its current state, for
# example after you stopped it or answered its decision and kept it paused.
REPORT_WINDOW = timedelta(seconds=120)
KIND_ORDER = {"task": 0, "question": 1, "finding": 2}  # newest-first tie-break


def memo_state(memo, task):
    """needs-you / blocked as written; a done memo shows review while its work awaits review."""
    if memo["status"] in ("needs-you", "blocked"):
        return memo["status"]
    if task and task["status"] == "review":
        return "review"
    return "memo"


def sender(task, fallback="HQ"):
    """Who wrote a memo: the task's agent, traceable back to it in Agents."""
    return f"Agent #{task['id']} · {task['title']}" if task else fallback


def when(text):
    try:
        return datetime.fromisoformat(text) if text else None
    except (TypeError, ValueError):
        return None


def ledger(rows):
    return rows(
        """SELECT * FROM decisions WHERE task_id IS NULL OR task_id IN
           (SELECT id FROM tasks WHERE deleted=0)
           ORDER BY answer!='',kind='Proposed',id DESC"""
    )


def memos(rows, *, tasks=None, decisions=None):
    """(active, archived, questions, findings).

    active and archived are memo dicts, newest first, with keys: key, kind ('finding',
    'question' or 'task'), state, sender, headline, body, at, task_id, decision_id.
    Keys: "u<id>" for a finding, a negative decision id, or a task id (as for update()).
    questions maps a task id to its first open question; findings maps "u<id>" to its row."""
    if tasks is None:
        tasks = rows("SELECT * FROM tasks WHERE deleted=0 ORDER BY id")
    if decisions is None:
        decisions = ledger(rows)
    by_id = {t["id"]: t for t in tasks}
    findings = {
        f"u{r['id']}": r
        for r in rows(
            """SELECT * FROM findings WHERE task_id IN
               (SELECT id FROM tasks WHERE deleted=0) ORDER BY id DESC"""
        )
    }
    active, archived, questions = [], [], {}

    def add(target, key, kind, state, task, headline, body, at, decision_id=None):
        target.append({
            "key": key, "kind": kind, "state": state, "sender": sender(task),
            "headline": " ".join(str(headline).split()) or "(no subject)", "body": body or "",
            "at": at or "", "task_id": task["id"] if task else None, "decision_id": decision_id,
        })

    latest_report = {}
    for key, f in findings.items():
        task = by_id.get(f["task_id"])
        if not f["routine"]:
            stamp = when(f["created"])
            if stamp and (f["task_id"] not in latest_report or stamp > latest_report[f["task_id"]]):
                latest_report[f["task_id"]] = stamp
        target = archived if f["seen"] or f["routine"] else active
        add(target, key, "finding", memo_state(f, task), task, f["message"], f["memo"], f["created"])

    for d in decisions:
        task = by_id.get(d["task_id"])
        if not d["answer"] and d["task_id"]:
            questions.setdefault(d["task_id"], d)
        if d["inbox"] < 0:
            target = archived
        elif d["answer"]:
            continue  # An answered question is no longer a memo; it stays in history.
        else:
            target = active
        at = d["created"] or (task["updated"] if task else "")
        add(target, -d["id"], "question", "Made" if d["answer"] else d["kind"], task,
            d["question"], d["answer"] or d["facts"], at, d["id"])

    for t in tasks:
        if t["status"] not in ("blocked", "review"):
            continue
        if questions.get(t["id"], {}).get("kind") == "Required":
            continue  # A paused task is represented by its required question.
        report, changed = latest_report.get(t["id"]), when(t["updated"])
        if report and (not changed or report >= changed - REPORT_WINDOW):
            continue
        target = archived if t["inbox"] < 0 else active
        add(target, t["id"], "task", t["status"], t, t["title"], t["note"], t["updated"])

    def newest(memo):
        key = memo["key"]
        number = int(key[1:]) if isinstance(key, str) else abs(key)
        return memo["at"], KIND_ORDER[memo["kind"]], number

    active.sort(key=newest, reverse=True)
    archived.sort(key=newest, reverse=True)
    return active, archived, questions, findings


def update(key, add):
    """Archive (add=False) or restore (add=True) one memo."""
    key = str(key)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if key.startswith("u"):
            # Restoring a routine memo means you want to see it: it is no longer hidden.
            db.execute(
                "UPDATE findings SET seen=?,routine=CASE WHEN ? THEN 0 ELSE routine END WHERE id=?",
                (not add, add, int(key[1:])),
            )
            return
        item = int(key)
        if item < 0:
            db.execute("UPDATE decisions SET inbox=? WHERE id=?", (1 if add else -1, -item))
            return
        # A paused task is represented by its required questions, not a duplicate row.
        if (
            add
            and db.execute(
                """UPDATE decisions SET inbox=1 WHERE task_id=? AND kind='Required' AND answer=''
               AND task_id IN (SELECT id FROM tasks WHERE deleted=0)""",
                (item,),
            ).rowcount
        ):
            return
        if not db.execute(
            "UPDATE tasks SET inbox=? WHERE id=? AND deleted=0", (1 if add else -1, item)
        ).rowcount:
            raise ValueError("Task deleted.")


def snapshot(rows, directory, cap=25, task_cap=40, dismissed_cap=5):
    """Compact read-only view of the Inbox and Agents for chat context (bounded)."""
    tasks = rows("SELECT * FROM tasks WHERE directory=? AND deleted=0 ORDER BY id DESC", (directory,))
    by_id = {t["id"]: t for t in tasks}
    decisions = [d for d in ledger(rows) if not d["task_id"] or d["task_id"] in by_id]
    active, archived, _, _ = memos(rows, tasks=tasks, decisions=decisions)
    active = [m for m in active if m["kind"] == "question" or m["task_id"] in by_id]
    archived = [m for m in archived if m["kind"] == "question" or m["task_id"] in by_id]

    def describe(memo):
        kind = {"finding": f"report ({memo['state']})", "question": f"{memo['state']} question",
                "task": f"{memo['state']} task"}[memo["kind"]]
        return {
            "id": memo["key"], "kind": kind, "from": memo["sender"][:120],
            "task": memo["task_id"], "decision": memo["decision_id"],
            "headline": memo["headline"][:120], "at": memo["at"],
        }

    parents = {}
    for r in rows("SELECT task_id,parent FROM dependencies"):
        parents.setdefault(r["task_id"], []).append(r["parent"])
    agents = [
        {
            "id": t["id"], "agent": f"Agent #{t['id']}", "title": t["title"][:100],
            "status": t["status"], "note": t["note"][:200],
            "model": t["chosen_model"] or t["launch_model"] or t["reported_model"] or "",
            "depends_on": sorted(parents.get(t["id"], [])),
        }
        for t in tasks[:task_cap]
    ]
    trashed = rows(
        "SELECT id,title,status FROM tasks WHERE directory=? AND deleted=1 ORDER BY id DESC",
        (directory,),
    )
    return {
        "inbox": {
            "memo_count": len(active),
            "memos": [describe(m) for m in active[:cap]],
            "memos_omitted": max(0, len(active) - cap),
            "archived_count": len(archived),
            "archived_recent": [describe(m) for m in archived[:dismissed_cap]],
        },
        "agents": {
            "agents": agents, "agents_omitted": max(0, len(tasks) - task_cap),
            "trashed_count": len(trashed),
            "trashed": [
                {"id": t["id"], "title": t["title"][:80], "status": t["status"]}
                for t in trashed[:10]
            ],
        },
    }
