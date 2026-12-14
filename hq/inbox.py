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
