"""Inbox membership is separate from execution state and decision authority."""

from . import store


def memo_state(memo, task):
    if memo["status"] in ("needs-you", "blocked"):
        return memo["status"]
    if task and task["status"] == "review":
        return "review"
    return "memo"


def items(rows, *, tasks=None, decisions=None):
    """Only agent memos belong in Inbox. Questions are handled through Agents and Archive."""
    if tasks is None:
        tasks = rows("SELECT * FROM tasks WHERE deleted=0 ORDER BY status='done',priority,id")
    if decisions is None:
        decisions = ledger(rows)
    by_id = {t["id"]: t for t in tasks}
    findings = {}
    active, dismissed, questions = [], [], {}
    for d in decisions:
        if not d["answer"] and d["task_id"]:
            questions.setdefault(d["task_id"], d)
    for f in rows("SELECT * FROM findings ORDER BY id DESC"):
        task = by_id.get(f["task_id"])
        if not task:
            continue
        key = f"u{f['id']}"
        findings[key] = f
        target = dismissed if f["seen"] or f["routine"] else active
        target.append((key, memo_state(f, task), f["message"], f"Agent #{task['id']} · {task['title']}"))
    return active, dismissed, questions, findings


def ledger(rows):
    return rows(
        """SELECT * FROM decisions WHERE task_id IS NULL OR task_id IN
           (SELECT id FROM tasks WHERE deleted=0)
           ORDER BY answer!='',kind='Proposed',id DESC"""
    )


def update(key, add):
    if not key.startswith("u") or not key[1:].isdigit():
        raise ValueError("Only agent memos can be moved to Inbox.")
    with store.connect() as db:
        if not db.execute("UPDATE findings SET seen=?, routine=0 WHERE id=?", (not add, int(key[1:]))).rowcount:
            raise ValueError("Memo no longer available.")


def snapshot(rows, directory, cap=25, task_cap=40, dismissed_cap=5):
    """Compact read-only view of Inbox and Agents for chat context (bounded)."""
    tasks = rows("SELECT * FROM tasks WHERE directory=? AND deleted=0 AND status!='done' ORDER BY id DESC", (directory,))
    active, dismissed, _, findings = items(rows, tasks=tasks, decisions=[])

    def describe(item, is_dismissed):
        key, _, title, sender = item
        finding = findings[key]
        return {
            "id": key, "kind": f"report ({finding['status'] or 'done'})",
            "task": finding["task_id"], "from": sender[:120],
            "title": title[:120], "dismissed": is_dismissed,
        }

    inbox_part = {
        "active_count": len(active),
        "active": [describe(i, False) for i in active[:cap]],
        "active_omitted": max(0, len(active) - cap),
        "dismissed_count": len(dismissed),
        "dismissed_recent": [describe(i, True) for i in dismissed[:dismissed_cap]],
    }
    parents = {}
    for r in rows("SELECT task_id,parent FROM dependencies"):
        parents.setdefault(r["task_id"], []).append(r["parent"])
    ops = [
        {
            "id": t["id"], "title": t["title"][:100], "status": t["status"],
            "note": t["note"][:200],
            "model": t["chosen_model"] or t["launch_model"] or t["reported_model"] or "",
            "depends_on": sorted(parents.get(t["id"], [])),
        }
        for t in tasks[:task_cap]
    ]
    trashed = rows(
        "SELECT id,title,status FROM tasks WHERE directory=? AND deleted=1 AND status!='done' ORDER BY id DESC",
        (directory,),
    )
    return {
        "inbox": inbox_part,
        "operations": {
            "tasks": ops, "tasks_omitted": max(0, len(tasks) - task_cap),
            "trashed_count": len(trashed),
            "trashed": [
                {"id": t["id"], "title": t["title"][:80], "status": t["status"]}
                for t in trashed[:10]
            ],
        },
    }
