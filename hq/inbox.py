"""Inbox membership is separate from execution state and decision authority."""

from . import store


def memo_state(memo, task):
    """needs-you / blocked go to Needs you; a done memo is Done unless its work awaits review."""
    if memo["status"] in ("needs-you", "blocked"):
        return memo["status"]
    if task and task["status"] == "review":
        return "review"
    return "memo"


def items(rows, *, tasks=None, decisions=None):
    """Inbox rows as (key, state, title, detail), shown exactly as written.

    Keys: a task id, a negative decision id, or "u<id>" for a worker memo.
    Inbox flags: 0 follows state, 1 explicitly added, -1 dismissed."""
    if tasks is None:
        tasks = rows("SELECT * FROM tasks WHERE deleted=0 ORDER BY status='done',priority,id")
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
    active, dismissed, questions = [], [], {}
    for d in decisions:
        if not d["answer"] and d["task_id"]:
            questions.setdefault(d["task_id"], d)
        if d["answer"] and not d["inbox"]:
            continue
        target = dismissed if d["inbox"] < 0 else active
        state = "Made" if d["answer"] else d["kind"]
        target.append((-d["id"], state, d["question"], d["answer"] or d["facts"]))
    unread = {f["task_id"] for f in findings.values() if not f["seen"]}
    for t in tasks:
        if questions.get(t["id"], {}).get("kind") == "Required":
            continue
        # Finished work speaks through its memo; list the task itself only when there is none.
        needs = t["status"] in ("blocked", "review") and t["id"] not in unread
        if not t["inbox"] and not needs:
            continue
        target = dismissed if t["inbox"] < 0 else active
        detail = t["activity"] if t["status"] == "running" else t["note"]
        target.append((t["id"], t["status"], t["title"], detail))
    for key, f in findings.items():
        task = by_id.get(f["task_id"])
        target = dismissed if f["seen"] else active
        title = f"#{task['id']} {task['title']}" if task else ""
        target.append((key, memo_state(f, task), f["message"], title))
    return active, dismissed, questions, findings


def ledger(rows):
    return rows(
        """SELECT * FROM decisions WHERE task_id IS NULL OR task_id IN
           (SELECT id FROM tasks WHERE deleted=0)
           ORDER BY answer!='',kind='Proposed',id DESC"""
    )


def update(key, add):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if key.startswith("u"):
            db.execute("UPDATE findings SET seen=? WHERE id=?", (not add, int(key[1:])))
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
    """Compact read-only view of Inbox and Agents for chat context (bounded)."""
    tasks = rows("SELECT * FROM tasks WHERE directory=? AND deleted=0 AND status!='done' ORDER BY id DESC", (directory,))
    by_id = {t["id"]: t for t in tasks}
    decisions = [d for d in ledger(rows) if not d["task_id"] or d["task_id"] in by_id]
    active, dismissed, _, findings = items(rows, tasks=tasks, decisions=decisions)
    findings = {k: f for k, f in findings.items() if f["task_id"] in by_id}
    active = [i for i in active if not isinstance(i[0], str) or i[0] in findings]
    dismissed = [i for i in dismissed if not isinstance(i[0], str) or i[0] in findings]
    dec = {-d["id"]: d for d in decisions}

    def describe(item, is_dismissed):
        key, kind, title = item[0], item[1], item[2]
        task = decision = None
        if isinstance(key, str):
            task, kind = findings[key]["task_id"], f"report ({findings[key]['status'] or 'done'})"
        elif key < 0:
            task = dec[key]["task_id"]
            decision = -key
            kind = f"{kind} question"
            if dec[key]["inbox"] > 0:
                kind += " (pinned)"
        else:
            task = key
            kind = "pinned" if by_id[key]["inbox"] > 0 else kind
        return {
            "id": key, "kind": kind, "task": task, "decision": decision,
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
