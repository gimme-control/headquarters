import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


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
    CREATE TABLE IF NOT EXISTS notices (
        id INTEGER PRIMARY KEY, message TEXT NOT NULL, task_id INTEGER REFERENCES tasks(id),
        created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    """)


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
        db.executemany(
            "INSERT INTO agents(name,instructions) VALUES (?,?)",
            [
                (
                    "Chief of Staff",
                    "Identify the highest-impact bottleneck. Ground recommendations in evidence and distinguish facts from assumptions.",
                ),
                (
                    "CTO",
                    "Implement focused engineering changes. Verify acceptance criteria and report test results and remaining blockers.",
                ),
                (
                    "Researcher",
                    "Research the assigned question. Cite sources, challenge assumptions, and provide a concrete recommendation.",
                ),
            ],
        )


def transition(task_id, status, note=""):
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        task = db.execute("SELECT title,status FROM tasks WHERE id=?", (task_id,)).fetchone()
        current = task["status"]
        if status == "queued":
            if current not in ("blocked", "review", "done"):
                raise ValueError("Task is already active.")
            if db.execute(
                "SELECT 1 FROM decisions WHERE task_id=? AND answer=''", (task_id,)
            ).fetchone():
                raise ValueError("Answer the linked decisions first.")
        if status == "done" and current != "review":
            raise ValueError("Only tasks in review can be accepted.")
        if status == "stop":
            if current not in ("queued", "running"):
                raise ValueError("Task is no longer active.")
            status = "blocked" if current == "queued" else "stopping"
        if current == "stopping":
            status, note = "blocked", "Stopped by operator."
        db.execute(
            "UPDATE tasks SET status=?,note=?,updated=CURRENT_TIMESTAMP WHERE id=?",
            (status, note, task_id),
        )
        db.execute("INSERT INTO events(message) VALUES (?)", (f"{task['title']} → {status}",))
        if status in ("review", "blocked", "done"):
            label = {"review": "Ready for review", "blocked": "Blocked", "done": "Accepted"}[status]
            db.execute(
                "INSERT INTO notices(message,task_id) VALUES (?,?)",
                (f"{label} · #{task_id} {task['title']}", task_id),
            )


def claim_turn():
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        turn = db.execute("""SELECT t.*,a.name,a.instructions,a.model FROM turns t
            JOIN agents a ON a.id=t.agent_id WHERE t.status='queued'
            AND NOT EXISTS (SELECT 1 FROM turns r WHERE r.status='running'
                AND r.agent_id=t.agent_id AND r.directory=t.directory)
            ORDER BY t.id LIMIT 1""").fetchone()
        if not turn:
            return None
        result = dict(turn)
        previous = db.execute(
            """SELECT session FROM turns WHERE agent_id=? AND directory=?
            AND session!='' ORDER BY id DESC LIMIT 1""",
            (turn["agent_id"], turn["directory"]),
        ).fetchone()
        if previous:
            result["session"] = previous["session"]
        db.execute(
            "UPDATE turns SET status='running',session=? WHERE id=?", (result["session"], turn["id"])
        )
        return result


def request_decision(question, options, task_id):
    with connect() as db:
        if (
            task_id
            and not db.execute(
                """UPDATE tasks SET status='blocked',note='Awaiting decision'
                WHERE id=? AND status IN ('queued','blocked','review')""",
                (task_id,),
            ).rowcount
        ):
            raise ValueError("Task already started. Stop it before linking.")
        db.execute(
            "INSERT INTO decisions(question,options,task_id) VALUES (?,?,?)",
            (question, options, task_id),
        )
    event(f"Decision requested: {question}")


def claim():
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        task = db.execute("""SELECT t.*, a.name, a.instructions, a.model,
            coalesce(o.title || ': ' || o.metric || ' (current: ' || o.progress || ')','') AS objective,
            coalesce((SELECT group_concat(question || ' ' || answer, char(10))
                      FROM decisions WHERE task_id=t.id),'') AS decisions
            FROM tasks t JOIN agents a ON a.id=t.agent_id
            LEFT JOIN objectives o ON o.id=t.objective_id WHERE t.status='queued'
            AND NOT EXISTS (SELECT 1 FROM decisions WHERE task_id=t.id AND answer='')
            AND NOT EXISTS (SELECT 1 FROM tasks r WHERE r.status IN ('running','stopping') AND r.directory=t.directory)
            ORDER BY t.priority, t.id LIMIT 1""").fetchone()
        if task:
            db.execute(
                "UPDATE tasks SET status='running',updated=CURRENT_TIMESTAMP WHERE id=?", (task["id"],)
            )
        return dict(task) if task else None
