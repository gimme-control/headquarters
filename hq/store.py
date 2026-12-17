import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

HQ_INSTRUCTIONS = (
    "Act independently within agreed limits. Explain tradeoffs without recommending "
    "a choice. Distinguish facts from assumptions."
)


def model_id(value):
    if not isinstance(value, str) or (
        value and not re.fullmatch(r"[\w][\w.-]*/[^\s/#]+(?:/[^\s/#]+)*(?:#[^\s/#]+)?", value)
    ):
        raise ValueError("Use provider/model or provider/model#variant.")
    return value


def home():
    path = Path(os.environ.get("HQ_HOME", "~/.local/share/bottleneck-hq")).expanduser().resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def connect():
    db = sqlite3.connect(home() / "hq.db", timeout=20)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS agents (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
        instructions TEXT NOT NULL, model TEXT NOT NULL DEFAULT '');
    CREATE TABLE IF NOT EXISTS objectives (
        id INTEGER PRIMARY KEY, title TEXT NOT NULL, metric TEXT NOT NULL,
        progress TEXT NOT NULL DEFAULT 'Not measured');
    CREATE TABLE IF NOT EXISTS tasks (
        id INTEGER PRIMARY KEY, title TEXT NOT NULL, agent_id INTEGER NOT NULL REFERENCES agents(id),
        directory TEXT NOT NULL, criteria TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 2,
        objective_id INTEGER REFERENCES objectives(id), status TEXT NOT NULL DEFAULT 'queued',
        session TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
        created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS decisions (
        id INTEGER PRIMARY KEY, question TEXT NOT NULL, options TEXT NOT NULL,
        task_id INTEGER REFERENCES tasks(id), answer TEXT NOT NULL DEFAULT '');
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY, message TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS turns (
        id INTEGER PRIMARY KEY, agent_id INTEGER NOT NULL REFERENCES agents(id),
        directory TEXT NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '',
        session TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'queued');
    CREATE INDEX IF NOT EXISTS thread ON turns(agent_id,directory,id);
    CREATE TABLE IF NOT EXISTS dependencies (
        task_id INTEGER REFERENCES tasks(id), parent INTEGER REFERENCES tasks(id),
        PRIMARY KEY(task_id,parent), CHECK(parent < task_id));
    CREATE TABLE IF NOT EXISTS notices (
        id INTEGER PRIMARY KEY, message TEXT NOT NULL, task_id INTEGER REFERENCES tasks(id),
        created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS context (
        id INTEGER PRIMARY KEY, category TEXT NOT NULL, body TEXT NOT NULL,
        involvement TEXT NOT NULL DEFAULT 'Default', source TEXT NOT NULL,
        task_id INTEGER REFERENCES tasks(id), objective_id INTEGER UNIQUE REFERENCES objectives(id),
        decision_id INTEGER REFERENCES decisions(id),
        archived INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS revisions (
        id INTEGER PRIMARY KEY, entry INTEGER NOT NULL REFERENCES context(id),
        snapshot TEXT NOT NULL, source TEXT NOT NULL, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS findings (
        id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
        message TEXT NOT NULL, seen INTEGER NOT NULL DEFAULT 0, created TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS relays (
        id INTEGER PRIMARY KEY, turn_id INTEGER REFERENCES turns(id),
        task_id INTEGER REFERENCES tasks(id), instruction TEXT NOT NULL,
        mode TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, receipt TEXT NOT NULL DEFAULT '',
        created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE INDEX IF NOT EXISTS relay_task ON relays(task_id,status);
    CREATE TABLE IF NOT EXISTS usage (
        id INTEGER PRIMARY KEY, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        source TEXT NOT NULL, ref INTEGER NOT NULL, directory TEXT NOT NULL,
        model TEXT NOT NULL, input INTEGER NOT NULL DEFAULT 0, output INTEGER NOT NULL DEFAULT 0,
        reasoning INTEGER NOT NULL DEFAULT 0, cache_read INTEGER NOT NULL DEFAULT 0,
        cache_write INTEGER NOT NULL DEFAULT 0, cost REAL NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS usage_at ON usage(at);
    """)
    db.execute("BEGIN IMMEDIATE")
    columns = {r["name"] for r in db.execute("PRAGMA table_info(tasks)")}
    for name, definition in {
        "deleted": "INTEGER NOT NULL DEFAULT 0",
        "complexity": "TEXT NOT NULL DEFAULT ''",
        "read_only": "INTEGER NOT NULL DEFAULT 0",
        "route_reason": "TEXT NOT NULL DEFAULT ''",
        "assigned": "TEXT NOT NULL DEFAULT ''",
        "launch_model": "TEXT",
        "reported_model": "TEXT NOT NULL DEFAULT ''",
        "activity": "TEXT NOT NULL DEFAULT ''",
        "attempt": "INTEGER NOT NULL DEFAULT 0",
    }.items():
        if name not in columns:
            db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
    for table in ("tasks", "decisions"):
        if not any(r["name"] == "inbox" for r in db.execute(f"PRAGMA table_info({table})")):
            db.execute(f"ALTER TABLE {table} ADD COLUMN inbox INTEGER NOT NULL DEFAULT 0")
    for table in ("tasks", "turns"):
        if not any(
            row["name"] == "chosen_model" for row in db.execute(f"PRAGMA table_info({table})")
        ):
            db.execute(f"ALTER TABLE {table} ADD COLUMN chosen_model TEXT")
    if not any(r["name"] == "kind" for r in db.execute("PRAGMA table_info(decisions)")):
        db.execute("ALTER TABLE decisions ADD COLUMN kind TEXT NOT NULL DEFAULT 'Required'")
        db.execute("ALTER TABLE decisions ADD COLUMN source TEXT NOT NULL DEFAULT 'You'")
        db.execute("UPDATE decisions SET kind='Made' WHERE answer!=''")
        db.execute(
            """UPDATE agents SET instructions=?
            WHERE name='Chief of Staff' AND instructions='Identify the highest-impact bottleneck. Ground recommendations in evidence and distinguish facts from assumptions.'""",
            (HQ_INSTRUCTIONS,),
        )
    if not any(r["name"] == "origin_kind" for r in db.execute("PRAGMA table_info(decisions)")):
        db.execute("ALTER TABLE decisions ADD COLUMN origin_kind TEXT")
        db.execute("UPDATE decisions SET origin_kind=kind")
    if not any(r["name"] == "facts" for r in db.execute("PRAGMA table_info(decisions)")):
        db.execute("ALTER TABLE decisions ADD COLUMN facts TEXT NOT NULL DEFAULT ''")
        db.execute("UPDATE decisions SET facts=options WHERE source='You' AND answer=''")
        db.execute(
            """UPDATE agents SET instructions=? WHERE id=(SELECT min(id) FROM agents)
               AND instructions='Act independently within agreed limits. Ground recommendations in evidence and distinguish facts from assumptions.'""",
            (HQ_INSTRUCTIONS,),
        )
    if not any(r["name"] == "topic" for r in db.execute("PRAGMA table_info(turns)")):
        db.execute("ALTER TABLE turns ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
        db.execute("ALTER TABLE turns ADD COLUMN mode TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX IF NOT EXISTS learning_thread ON turns(topic,id)")
    turn_columns = {r["name"] for r in db.execute("PRAGMA table_info(turns)")}
    for name in ("replied", "reported_model"):
        if name not in turn_columns:
            db.execute(f"ALTER TABLE turns ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    # Running usage totals, kept beside the per-call rows in `usage`.
    for table in ("tasks", "turns"):
        existing = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
        if "tokens" not in existing:
            db.execute(f"ALTER TABLE {table} ADD COLUMN tokens INTEGER NOT NULL DEFAULT 0")
        if "cost" not in existing:
            db.execute(f"ALTER TABLE {table} ADD COLUMN cost REAL NOT NULL DEFAULT 0")
    from .memory import remember

    for goal in db.execute(
        "SELECT * FROM objectives WHERE id NOT IN (SELECT objective_id FROM context WHERE objective_id IS NOT NULL)"
    ):
        remember(
            db,
            {
                "category": "Objective",
                "body": goal["title"],
                "metric": goal["metric"],
                "progress": goal["progress"],
            },
            "Existing objective",
            objective_id=goal["id"],
        )
    db.commit()


def rows(sql, args=()):
    with connect() as db:
        return [dict(row) for row in db.execute(sql, args)]


def execute(sql, args=()):
    with connect() as db:
        return db.execute(sql, args).lastrowid


def event(message):
    execute("INSERT INTO events(message) VALUES (?)", (message,))


def seed():
    with connect() as db:
        initialize(db)
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM agents LIMIT 1").fetchone():
            return
        db.execute("INSERT INTO agents(name,instructions) VALUES ('HQ',?)", (HQ_INSTRUCTIONS,))


def trash(task_id, restore=False):
    """Keep logs and linked records recoverable without releasing dependent work."""
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task or bool(task["deleted"]) != restore:
            raise ValueError("Task changed. Refresh Operations.")
        if task["status"] in ("running", "stopping"):
            raise ValueError("Stop the task before deleting it.")
        if restore:
            conflict = db.execute(
                """SELECT t.id FROM dependencies d JOIN tasks t ON d.parent=t.id
                   WHERE d.task_id=? AND t.deleted AND t.status!='done'""", (task_id,)
            ).fetchone()
            if conflict:
                raise ValueError(f"Restore prerequisite #{conflict['id']} first.")
        elif task["status"] != "done":
            conflict = db.execute(
                """SELECT t.id FROM dependencies d JOIN tasks t ON d.task_id=t.id
                   WHERE d.parent=? AND NOT t.deleted AND t.status!='done'""", (task_id,)
            ).fetchone()
            if conflict:
                raise ValueError(f"Delete dependent task #{conflict['id']} first.")
        db.execute(
            """UPDATE tasks SET deleted=?,inbox=0,
               note=CASE WHEN status='queued' THEN 'Paused by operator.' ELSE note END,
               status=CASE WHEN status='queued' THEN 'blocked' ELSE status END
               WHERE id=?""", (not restore, task_id)
        )


def transition(task_id, status, note="", *, report=None, share=False):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        apply_transition(db, task_id, status, note, report=report, share=share)


def apply_transition(db, task_id, status, note="", *, report=None, share=False):
    """Transition inside the caller's transaction (shared by UI and chat HQ_RETRY)."""
    task = db.execute("SELECT title,status FROM tasks WHERE id=? AND deleted=0", (task_id,)).fetchone()
    if not task:
        raise ValueError("Task deleted.")
    current = task["status"]
    if report is not None:
        from .memory import record_report

        if current not in ("running", "stopping"):
            raise ValueError("Task is no longer running.")
        failure = note if status == "blocked" else None
        status, note = record_report(db, task_id, report, failure=failure)
    if status == "queued":
        if current not in ("blocked", "review", "done"):
            raise ValueError("Task is already active.")
        if db.execute(
            "SELECT 1 FROM decisions WHERE task_id=? AND kind='Required' AND answer=''",
            (task_id,),
        ).fetchone():
            raise ValueError("Answer the linked decisions first.")
        if note.strip():
            from .memory import remember

            remember(
                db,
                {"category": "Instruction", "body": note},
                f"Guidance · task #{task_id}",
                task_id=None if share else task_id,
            )
            # Context is editable until dispatch; don't send a stale copy in the task note.
            note = ""
    if status == "done" and current != "review" and report is None:
        raise ValueError("Only tasks in review can be accepted.")
    if status == "stop":
        if current not in ("queued", "running"):
            raise ValueError("Task is no longer active.")
        status = "blocked" if current == "queued" else "stopping"
    if current == "stopping":
        status, note = "blocked", "Stopped by operator."
    db.execute(
        """UPDATE tasks SET status=?,note=?,updated=CURRENT_TIMESTAMP,
           inbox=max(inbox,0) WHERE id=?""",
        (status, note, task_id),
    )
    db.execute("INSERT INTO events(message) VALUES (?)", (f"{task['title']} → {status}",))
    if status in ("review", "done", "blocked"):
        from .learning import deliver_pending

        # Instructions relayed from Learn while the task ran resume it now, together.
        if deliver_pending(db, task_id, status):
            return
    if status in ("review", "blocked") and note != "Awaiting decision":
        label = {"review": "Ready for review", "blocked": "Blocked"}[status]
        db.execute(
            "INSERT INTO notices(message,task_id) VALUES (?,?)",
            (f"{label} · #{task_id} {task['title']}", task_id),
        )


def claim_turn():
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        turn = db.execute("""SELECT t.*,a.name,a.instructions,coalesce(t.chosen_model,a.model) AS model FROM turns t
            JOIN agents a ON a.id=t.agent_id WHERE t.status='queued'
            AND NOT EXISTS (SELECT 1 FROM turns r WHERE r.status IN ('running','stopping')
                AND r.agent_id=t.agent_id AND r.directory=t.directory AND r.topic=t.topic)
            ORDER BY t.id LIMIT 1""").fetchone()
        if not turn:
            return None
        result = dict(turn)
        # Sessions belong to one CLI: only resume one from the same backend, and
        # never one from before the last /clear.
        previous = db.execute(
            """SELECT session,status FROM turns WHERE agent_id=? AND directory=? AND topic=''
            AND (status='cleared' OR (session!=''
                 AND (coalesce(chosen_model,'') LIKE 'claude-code/%')=(? LIKE 'claude-code/%')))
            ORDER BY id DESC LIMIT 1""",
            (turn["agent_id"], turn["directory"], turn["model"] or ""),
        ).fetchone()
        if previous and previous["status"] != "cleared" and not turn["topic"]:
            result["session"] = previous["session"]
        if turn["topic"]:
            result["session"] = learn_session(db, turn)
        db.execute(
            "UPDATE turns SET status='running',session=? WHERE id=?",
            (result["session"], turn["id"]),
        )
        return result


def learn_session(db, turn):
    """A Learn thread resumes its own read-only session for a bounded number of turns,
    then starts afresh (the prompt always carries the bounded thread history)."""
    from .learning import SESSION_TURNS

    previous = db.execute(
        """SELECT session FROM turns WHERE topic=? AND status='sent' AND session!=''
           AND id>coalesce((SELECT max(id) FROM turns WHERE topic=? AND status='cleared'),0)
           AND (coalesce(chosen_model,'') LIKE 'claude-code/%')=(? LIKE 'claude-code/%')
           ORDER BY id DESC LIMIT 1""",
        (turn["topic"], turn["topic"], turn["model"] or ""),
    ).fetchone()
    if not previous:
        return ""
    used = db.execute("SELECT count(*) FROM turns WHERE topic=? AND session=?",
                      (turn["topic"], previous["session"])).fetchone()[0]
    return previous["session"] if used < SESSION_TURNS else ""


def request_decision(question, options, task_id, kind="Required", answer=""):
    from .memory import record_decision

    with connect() as db:
        record_decision(
            db,
            {"kind": kind, "question": question, "reason": options, "answer": answer},
            "You",
            task_id,
        )


def workspace(directory):
    path = Path(directory).resolve()
    return next((p for p in (path, *path.parents) if (p / ".git").exists()), path)


def claim():
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        active = [(workspace(r["directory"]), r["read_only"]) for r in db.execute(
            "SELECT directory,read_only FROM tasks WHERE status IN ('running','stopping')"
        )]
        candidates = db.execute("""SELECT t.*, a.name, a.instructions, coalesce(t.chosen_model,a.model) AS model,
            coalesce(o.title || ': ' || o.metric || ' (current: ' || o.progress || ')','') AS objective,
            coalesce((SELECT group_concat(question || ' ' || answer || ' · ' || options, char(10))
                      FROM decisions d WHERE d.task_id=t.id AND answer!=''
                      AND NOT EXISTS (SELECT 1 FROM context c WHERE c.decision_id=d.id)),'') AS decisions
            FROM tasks t JOIN agents a ON a.id=t.agent_id
            LEFT JOIN objectives o ON o.id=t.objective_id AND NOT EXISTS
                (SELECT 1 FROM context WHERE objective_id=o.id AND archived=1)
            WHERE t.status='queued' AND t.deleted=0
            AND NOT EXISTS (SELECT 1 FROM decisions WHERE task_id=t.id AND kind='Required' AND answer='')
            AND NOT EXISTS (SELECT 1 FROM dependencies d JOIN tasks p ON p.id=d.parent
                            WHERE d.task_id=t.id AND p.status!='done')
            ORDER BY t.priority, t.id""")
        for row in candidates:
            root = workspace(row["directory"])
            if any(not (reader and row["read_only"]) and
                   (root.is_relative_to(other) or other.is_relative_to(root))
                   for other, reader in active):
                continue
            task = dict(row)
            if task["complexity"]:
                task["name"] = f"Agent #{task['id']}"
            task["parents"] = [dict(p) for p in db.execute(
                """SELECT p.id,p.title,p.note FROM dependencies d JOIN tasks p ON p.id=d.parent
                   WHERE d.task_id=?""", (task["id"],)
            )]
            db.execute(
                """UPDATE tasks SET status='running',updated=CURRENT_TIMESTAMP,
                   assigned=?,chosen_model=?,launch_model=NULL,reported_model='',activity='Starting',
                   attempt=attempt+1 WHERE id=?""",
                (task["name"], task["model"], task["id"]),
            )
            return task
