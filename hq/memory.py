"""Shared context, its revision log and the decision ledger."""

import json
import re

from . import store

CATEGORIES = ("Company", "Objective", "Instruction", "Preference", "Decision", "Knowledge")
LEVELS = ("Default", "Handle it", "Keep me informed", "Involve me")
KINDS = ("Required", "Proposed", "Made")

POLICY = """Handle routine, reversible work within the user's scope on your own. Current Context
overrides older session memories; archived or absent rules are not standing instructions.
Involvement applies only to its stated subject: Handle it = proceed and record meaningful
choices; Keep me informed = proceed and surface relevant findings; Involve me = ask before
meaningful choices. Otherwise escalate only consequential, hard-to-reverse or genuinely
ambiguous choices. Before making consequential architectural changes or unresolved product or taste tradeoffs,
pause and ask. Explain the evidence, stakes and remaining uncertainty. A one-off decision is not blanket authorization.
Record each meaningful product choice you make, with rationale, as one line:
HQ_DECISION {"kind":"Made","question":"Which option?","reason":"Tradeoffs and rationale","answer":"Choice made"}
When a step needs human judgment, use kind Required (stop that work) or Proposed
(nonblocking) with facts and no answer; the user decides, so state facts without a pick:
HQ_DECISION {"kind":"Required","question":"Which storage layout?","facts":"A: 20ms, 2GB. B: 32ms, 1GB. Test: local run.","reason":"Latency versus memory"}
Never invent measurements or decisions. No duplicate or trivial decisions."""


# Backstop for explicit endorsements, including those in pre-upgrade output.
# Keeping original rationales out of open questions is independent of this filter.
ADVICE = re.compile(
    r"\b(?:recommend(?:s|ed|ing)?|recommendations?(?! (?:system|engine|model|algorithm)s?\b)|"
    r"(?:you|we) should|(?:i|we)(?:'d|’d| would)? (?:pick|choose|go with|prefer|select|"
    r"suggest|favor|favour|lean (?:to|toward|towards))|(?:i|we)(?:'d|’d| would) use|"
    r"(?:best|better|preferred|suggested|obvious|clear) (?:option|choice|approach|pick|bet|winner)|"
    r"(?:my|our) (?:pick|vote|choice|advice)|(?:the )?winner is|is (?:the )?best(?!\?))\b"
    r"|(?:^|[.!:]\s+)(?:go with|pick|choose|opt for)\s+(?:option\s+)?\S+",
    re.IGNORECASE,
)


def neutral(value, fallback=""):
    plain = " ".join(value.replace("*", "").replace("_", "").split())
    return fallback if ADVICE.search(plain) else value


def neutral_lines(value):
    return "\n".join(line for line in value.splitlines() if not line or neutral(line))


def decision_question(row):
    if row["source"] == "You":
        return row["question"]
    return neutral(row["question"], "Decision needed · inspect the linked work")


def text(data, key):
    if not isinstance(data, dict):
        raise TypeError("Expected a JSON object.")
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing {key}.")
    return value.strip()


def active(task_id=None):
    return store.rows(
        """SELECT c.*,o.metric,o.progress FROM context c LEFT JOIN objectives o ON o.id=c.objective_id
           WHERE archived=0 AND (task_id IS NULL OR task_id=?) ORDER BY c.id""",
        (task_id,),
    )


def entries(task_id=None, *, editable=False):
    """Active Context in compact form. `editable` keeps the id/version chat needs to edit."""
    found = []
    for e in active(task_id):
        if e["category"] == "Knowledge":
            continue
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
    revised = {r["entry"] for r in store.rows("SELECT DISTINCT entry FROM revisions WHERE id>?",
                                              (since,))}
    current = [e for e in entries(task_id, editable=True) if e["id"] in revised]
    gone = store.rows(
        f"""SELECT body FROM context WHERE archived=1 AND (task_id IS NULL OR task_id=?)
            AND id IN ({",".join("?" * len(revised))})""", (task_id, *revised)
    ) if revised else []
    for e in current:
        e.pop("id"), e.pop("version")
    return current, [r["body"] for r in gone]


def prompt(task_id=None, items=None):
    items = entries(task_id) if items is None else items
    return POLICY + "\nCurrent Context:\n" + json.dumps(items, ensure_ascii=False)


def remember(db, data, source, *, task_id=None, objective_id=None, decision_id=None):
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
    if data.get("category") == "Knowledge":
        raise ValueError("Edit your learning background in Learn or Context.")
    return remember(db, data, f"Chat #{turn['id']} · {quote}")


def record_decision(db, data, source, task_id=None, *, worker_report=False):
    kind = text(data, "kind")
    question = text(data, "question")
    facts = text(data, "facts") if data.get("facts") else ""
    reason = text(data, "reason") if kind == "Made" or data.get("reason") or not facts else facts
    if kind != "Made":
        if source == "You":
            facts = reason
        else:
            question = neutral(question, "Decision needed · inspect the linked work")
            facts = neutral(facts)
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
            task_id=None if share else tid,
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


def record_report(db, tid, lines, *, failure=None):
    status, note = "review", "No verified completion reported. Check the evidence."
    required = finished = False
    error = None
    denied = []
    for line in dict.fromkeys(lines):
        try:
            prefix, payload = line.split(" ", 1)
            data = json.loads(payload)
            if prefix == "HQ_DECISION":
                record_decision(db, data, f"Task #{tid}", tid, worker_report=True)
                required |= data["kind"].strip() == "Required"
            elif prefix == "HQ_UPDATE":
                message = neutral(text(data, "message"), f"New findings · Work #{tid}")
                memo = data.get("memo")
                memo = memo.strip() if isinstance(memo, str) else ""
                db.execute("INSERT INTO findings(message,task_id,memo,routine) VALUES(?,?,?,?)",
                           (message, tid, memo, data.get("routine") is True))
                db.execute("INSERT INTO notices(message,task_id) VALUES(?,?)", (message, tid))
                db.execute("INSERT INTO events(message) VALUES(?)", (message,))
            elif prefix == "HQ_DENIED":
                denied = [str(a) for a in data["actions"]]
                message = (f"Permission denied in work #{tid}: " + "; ".join(denied)[:400]
                           + ". Allow it in the agent's permission settings, then retry.")
                db.execute("INSERT INTO findings(message,task_id) VALUES(?,?)", (message, tid))
                db.execute("INSERT INTO notices(message,task_id) VALUES(?,?)", (message, tid))
            elif prefix == "HQ_RESULT":
                if finished:
                    raise ValueError("Conflicting worker results. Inspect the log.")
                finished = True
                status, note = text(data, "status"), text(data, "summary")
                if status not in ("done", "blocked"):
                    raise ValueError("Unknown result status.")
        except (ValueError, TypeError) as exc:
            # A broken result must not roll back valid choices or release a gate.
            error = f"Invalid worker report: {exc}"
    if required:
        return "blocked", "Awaiting decision"
    if failure is not None:
        return "blocked", failure
    if error:
        return "blocked", error
    if denied and status == "done":
        # A run that worked around a refused action needs a human look before it counts.
        return "review", f"{note} · Permission denied: {'; '.join(denied)[:300]}"
    return status, note
