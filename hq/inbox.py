"""Inbox membership is separate from execution state and decision authority."""

from . import learning, memory, store


def items(rows, *, tasks=None, decisions=None):
    # Task and decision inbox: 0 follows state, 1 explicitly added, -1 dismissed.
    # Keep the same row keys across the briefing, Inbox and Operations.
    if tasks is None:
        tasks = rows("SELECT * FROM tasks WHERE deleted=0 ORDER BY status='done',priority,id")
    if decisions is None:
        decisions = ledger(rows)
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
        paused = d["task_id"] and d["kind"] == "Required"
        detail = (
            d["answer"]
            or learning.decision_facts(d)
            or ("Work paused" if paused else "Open for discussion")
        )
        target = dismissed if d["inbox"] < 0 else active
        target.append((-d["id"], d["kind"], memory.decision_question(d), detail))
    for t in tasks:
        if questions.get(t["id"], {}).get("kind") == "Required":
            continue
        if not t["inbox"] and t["status"] not in ("blocked", "review"):
            continue
        target = dismissed if t["inbox"] < 0 else active
        detail = t["activity"] if t["status"] == "running" else t["note"]
        target.append(
            (
                t["id"],
                t["status"],
                memory.neutral(t["title"], f"Work #{t['id']}"),
                memory.neutral(detail) or f"Work #{t['id']}",
            )
        )
    for key, f in findings.items():
        target = dismissed if f["seen"] else active
        target.append(
            (key, "Finding", memory.neutral(f["message"], "New finding"), f"Work #{f['task_id']}")
        )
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
    """Compact read-only view of Inbox and Operations for chat context (bounded)."""
    tasks = rows("SELECT * FROM tasks WHERE directory=? AND deleted=0 ORDER BY id DESC", (directory,))
    by_id = {t["id"]: t for t in tasks}
    decisions = [d for d in ledger(rows) if not d["task_id"] or d["task_id"] in by_id]
    active, dismissed, _, findings = items(rows, tasks=tasks, decisions=decisions)
    findings = {k: f for k, f in findings.items() if f["task_id"] in by_id}
    active = [i for i in active if i[1] != "Finding" or i[0] in findings]
    dismissed = [i for i in dismissed if i[1] != "Finding" or i[0] in findings]
    dec = {-d["id"]: d for d in decisions}

    def describe(item, is_dismissed):
        key, kind, title = item[0], item[1], item[2]
        task = decision = None
        if isinstance(key, str):
            task, kind = findings[key]["task_id"], "finding"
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
            "title": memory.neutral_lines(title)[:120], "dismissed": is_dismissed,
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
            "id": t["id"], "title": memory.neutral_lines(t["title"])[:100], "status": t["status"],
            "note": memory.neutral_lines(t["note"])[:200],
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
        "inbox": inbox_part,
        "operations": {
            "tasks": ops, "tasks_omitted": max(0, len(tasks) - task_cap),
            "trashed_count": len(trashed),
            "trashed": [
                {"id": t["id"], "title": memory.neutral_lines(t["title"])[:80], "status": t["status"]}
                for t in trashed[:10]
            ],
        },
    }
