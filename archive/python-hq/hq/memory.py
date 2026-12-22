"""Shared context, its revision log and the decision ledger."""

import json

from . import store

CATEGORIES = ("Company", "Objective", "Instruction", "Preference", "Decision")
LEVELS = ("Default", "Handle it", "Keep me informed", "Involve me")
KINDS = ("Required", "Proposed", "Made")

POLICY = """Handle routine, reversible work within the user's scope on your own. Current Context
overrides older session memories; archived or absent rules are not standing instructions.
Involvement applies only to its stated subject: Handle it = proceed; Keep me informed = proceed
and mention it in your report; Involve me = ask before meaningful choices. Otherwise ask only
about consequential, hard-to-reverse or genuinely ambiguous choices, such as architectural
changes or unresolved product or taste tradeoffs. When you ask, explain the evidence, the
options and what each costs, and say which you would pick and why. A one-off decision is not
blanket authorization. Never invent measurements or decisions."""


def text(data, key):
    if not isinstance(data, dict):
        raise TypeError("Expected a JSON object.")
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing {key}.")
    return value.strip()


def active(task_id=None, *, scoped=False):
    return store.rows(
        """SELECT c.*,o.metric,o.progress FROM context c LEFT JOIN objectives o ON o.id=c.objective_id
           WHERE archived=0 AND c.category!='Knowledge' AND (c.task_id=? OR (c.task_id IS NULL AND
           (?=0 OR c.id IN (SELECT entry FROM task_context WHERE task_id=?))))
           ORDER BY c.id""", (task_id, scoped, task_id),
    )


def entries(task_id=None, *, editable=False):
    """Active Context in compact form. `editable` keeps the id/version chat needs to edit."""
    found = []
    for e in active(task_id, scoped=task_id is not None):
        item = {"category": e["category"], "body": e["body"]}
        if e["involvement"] != "Default":
            item["involvement"] = e["involvement"]
        if e["objective_id"]:
            item.update(objective_id=e["objective_id"], metric=e["metric"], progress=e["progress"])
        if e["task_id"]:
            item["scope"] = "this task"
        if editable:
            item = {"id": e["id"], "version": e["version"], **item}
        found.append(item)
    return found


def changed(task_id, since):
    """Context added, edited or archived after revision `since`, for a resumed task."""
    rows = store.rows("""SELECT c.id,c.archived,c.body FROM context c
        WHERE c.category!='Knowledge' AND (c.task_id=? OR c.id IN
        (SELECT entry FROM task_context WHERE task_id=?))
        AND EXISTS (SELECT 1 FROM revisions r WHERE r.entry=c.id AND r.id>?)""",
        (task_id, task_id, since))
    revised = {r["id"] for r in rows}
    current = [e for e in entries(task_id, editable=True) if e["id"] in revised]
    gone = [r for r in rows if r["archived"]]
    for e in current:
        e.pop("id"), e.pop("version")
    return current, [r["body"] for r in gone]


def prompt(task_id=None, items=None):
    items = entries(task_id) if items is None else items
    return POLICY + "\nCurrent Context:\n" + json.dumps(items, ensure_ascii=False)


def remember(db, data, source, *, task_id=None, objective_id=None, decision_id=None, link_task=None):
    entry = data.get("id")
    old = None
    if entry is not None:
        if type(entry) is not int:
            raise ValueError("Invalid context ID.")
        old = db.execute("SELECT * FROM context WHERE id=?", (entry,)).fetchone()
        if not old or old["version"] != data.get("version"):
            raise ValueError("Context changed. Reopen the entry.")
        task_id, objective_id = old["task_id"], old["objective_id"]
    category = text(data, "category")
    body = text(data, "body")
    level = data.get("involvement", "Default")
    archived = data.get("archived", False)
    if category not in CATEGORIES or level not in LEVELS or archived not in (0, 1):
        raise ValueError("Invalid context category, involvement or visibility.")
    if old and (category == "Objective") != bool(objective_id):
        raise ValueError("Create a separate objective instead.")
    snapshot = f"{category} · {level}\n{body}"
    if category == "Objective":
        metric = data.get("metric") or "Not specified"
        progress = data.get("progress") or "Not measured"
        cursor = db.execute(
            """INSERT INTO objectives(id,title,metric,progress) VALUES(?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET title=excluded.title,metric=excluded.metric,
               progress=excluded.progress""",
            (objective_id, body, metric, progress),
        )
        objective_id = objective_id or cursor.lastrowid
        snapshot += f"\nTarget: {metric}\nProgress: {progress}"
    if archived:
        snapshot = "Archived · " + snapshot
    cursor = db.execute(
        """INSERT INTO context(id,category,body,involvement,source,task_id,objective_id,archived,decision_id)
           VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET category=excluded.category,
           body=excluded.body,involvement=excluded.involvement,source=excluded.source,
           archived=excluded.archived,version=context.version+1""",
        (entry, category, body, level, source, task_id, objective_id, archived, decision_id),
    )
    entry = entry or cursor.lastrowid
    if link_task:
        db.execute("INSERT INTO task_context(task_id,entry) VALUES (?,?)", (link_task, entry))
    db.execute(
        "INSERT INTO revisions(entry,snapshot,source) VALUES(?,?,?)", (entry, snapshot, source)
    )
    return f"Context #{entry} · {snapshot}"


def from_chat(db, turn, data):
    quote = text(data, "quote")
    if quote not in turn["question"]:
        raise ValueError("Context must cite the current user message.")
    if "id" in data:
        if type(data["id"]) is not int:
            raise ValueError("Invalid context reference.")
        row = db.execute(
            """SELECT c.*,o.metric,o.progress FROM context c LEFT JOIN objectives o
               ON o.id=c.objective_id WHERE c.id=? AND task_id IS NULL AND archived=0""",
            (data["id"],),
        ).fetchone()
        if not row or row["category"] == "Knowledge" or data.get("version") != row["version"]:
            raise ValueError("Stale context reference.")
        data = {**dict(row), **data}
    return remember(db, data, f"Chat #{turn['id']} · {quote}")


def record_decision(db, data, source, task_id=None, *, worker_report=False):
    kind = text(data, "kind")
    question = text(data, "question")
    facts = text(data, "facts") if data.get("facts") else ""
    reason = text(data, "reason") if kind == "Made" or data.get("reason") or not facts else facts
    if kind != "Made" and source == "You":
        facts = reason
    answer = text(data, "answer") if kind == "Made" else ""
    if kind not in KINDS:
        raise ValueError("Invalid decision kind.")
    if task_id and not db.execute("SELECT 1 FROM tasks WHERE id=? AND deleted=0", (task_id,)).fetchone():
        raise ValueError("Task deleted.")
    if task_id and kind == "Required" and not worker_report and not db.execute(
            """UPDATE tasks SET status='blocked',note='Awaiting decision',updated=CURRENT_TIMESTAMP
               WHERE id=? AND status IN ('queued','blocked','review')""", (task_id,)
    ).rowcount:
        raise ValueError("Task already started. Stop it before linking.")
    did = db.execute(
        """INSERT INTO decisions(kind,origin_kind,question,options,answer,source,task_id,facts)
           VALUES(?,?,?,?,?,?,?,?)""",
        (kind, kind, question, reason, answer, source, task_id, facts),
    ).lastrowid
    message = f"{kind} · decision #{did} · {question}"
    if answer:
        message += f" → {answer}"
    db.execute("INSERT INTO events(message) VALUES(?)", (message,))
    if source != "You" or kind != "Made":
        db.execute("INSERT INTO notices(message,task_id) VALUES(?,?)", (message, task_id))
    else:
        remember(
            db,
            {"category": "Decision", "body": f"{question} → {answer}"},
            f"Decision #{did}",
            task_id=task_id,
            decision_id=did,
        )
    return message


def answer_decision(row, answer, share=False, resume=False):
    if not answer.strip():
        raise ValueError("Enter your decision.")
    tid = row["task_id"]
    with store.connect() as db:
        if not db.execute(
            """UPDATE decisions SET answer=?,kind='Made',source='You',inbox=0
               WHERE id=? AND answer=? AND NOT EXISTS
               (SELECT 1 FROM tasks WHERE id=decisions.task_id AND deleted=1)""",
            (answer, row["id"], row["answer"]),
        ).rowcount:
            raise ValueError("Decision changed. Reopen it.")
        source = f"Decision #{row['id']}"
        if row["answer"]:
            source += f" · replaces {row['source']}: {row['answer']}"
        previous = db.execute(
            "SELECT id FROM context WHERE decision_id=? AND archived=0",
            (row["id"],),
        ).fetchone()
        if previous:
            db.execute(
                "UPDATE context SET archived=1,version=version+1 WHERE id=?", (previous["id"],)
            )
            db.execute(
                "INSERT INTO revisions(entry,snapshot,source) VALUES(?,?,?)",
                (previous["id"], "Superseded", source),
            )
        remember(
            db,
            {"category": "Decision", "body": f"{row['question']} → {answer}"},
            source,
            task_id=None if share else tid, link_task=tid if share else None,
            decision_id=row["id"],
        )
        db.execute("INSERT INTO events(message) VALUES(?)", (f"Answered: {row['question']}",))
        if tid and row["kind"] == "Required":
            db.execute(
                """UPDATE tasks SET status=?,note=?,updated=CURRENT_TIMESTAMP,inbox=max(inbox,0)
                          WHERE id=? AND status='blocked' AND note='Awaiting decision'
                          AND NOT EXISTS (SELECT 1 FROM decisions WHERE task_id=?
                          AND kind='Required' AND answer='')""",
                ("queued" if resume else "blocked", "" if resume else "Decision answered · paused",
                 tid, tid),
            )


def save_memo(db, tid, status, subject, body):
    db.execute("INSERT INTO findings(message,task_id,memo,status) VALUES(?,?,?,?)",
               (subject, tid, body, status))
    db.execute("INSERT INTO notices(message,task_id) VALUES(?,?)", (subject, tid))


def record_report(db, tid, entries, *, failure=None, permissions_only=False, stopped=False):
    """Store the run's memo exactly as written and derive the task state from its status.

    The last report wins. A run without one gets a plain note from HQ instead."""
    from . import memos

    report = None
    denied = []
    for entry in entries:
        if entry.startswith(memos.START):
            report = memos.parse(entry)
        elif entry.startswith("HQ_DENIED "):
            try:
                denied = [str(a) for a in json.loads(entry.removeprefix("HQ_DENIED "))["actions"]]
            except (ValueError, TypeError, KeyError):
                pass
    if permissions_only or (stopped and not report):
        # A plain chat reply (caller keeps the task as is) or a run you stopped yourself:
        # nothing to tell you beyond any refused actions.
        report, failure = None, None
        state, note = "blocked", "Stopped by operator."
    elif report:
        status, subject, body = report
        save_memo(db, tid, status, subject, body)
        state = "done" if status == "done" else "blocked"
        note = f"{subject}\n\n{body}".strip()
    else:
        body = ("This session ended without writing a report. Open the task (Enter) and "
                "press l to see what happened.")
        if failure:
            body += f"\n\nWhat went wrong: {failure}"
        # A clean exit can still be accepted after a look; a crash cannot.
        save_memo(db, tid, "blocked" if failure else "needs-you",
                  "Session ended without a report", body)
        state = "blocked" if failure else "review"
        note = failure or "Session ended without a report"
    if failure is not None and report:
        state, note = "blocked", f"{note}\n\nThe session then failed: {failure}"
    for action in dict.fromkeys(denied):
        save_memo(db, tid, "needs-you", f"Needs permission: {action}",
                  f"The session tried to use {action} and was denied. Allow it in the "
                  "agent's permission settings, then retry the task.")
    if denied and state == "done":
        # A run that worked around a refused action needs a human look before it counts.
        state = "review"
    return state, note
