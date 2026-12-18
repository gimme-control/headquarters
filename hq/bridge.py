"""HQ actions and the server end of a private SSH stdio connection."""

import json
import os
import sqlite3
import sys
from pathlib import Path

from . import chat, inbox, learning, memory, routing, session, store, usage, worker

# Only these records are needed for navigation. Logs are requested on demand.
VIEWS = {
    "agents": "",
    "tasks": "",
    "dependencies": "",
    "decisions": "",
    "objectives": "",
    "context": "",
    "revisions": "",
    "turns": """WHERE id IN (SELECT id FROM turns WHERE directory=? AND topic=''
                AND agent_id=(SELECT min(id) FROM agents) ORDER BY id DESC LIMIT 100)
                OR id IN (SELECT id FROM turns WHERE topic=? AND topic!='' ORDER BY id DESC LIMIT 50)""",
    "findings": "",
    "relays": "WHERE id IN (SELECT id FROM relays ORDER BY id DESC LIMIT 300)",
    "events": "ORDER BY id DESC LIMIT 4",
    "notices": "ORDER BY id DESC LIMIT 100",
    "meta": "WHERE key='heartbeat'",
}


def perform(action, v):
    """Use the same validated mutations for local and remote UIs."""
    if action == "chat":
        return chat.send(v["agent"], os.getcwd(), v["question"])
    if action in ("clear", "stop_turn", "retry"):
        command = {"clear": chat.clear, "stop_turn": chat.stop, "retry": chat.retry}[action]
        return command(v.get("topic", ""), v["agent"], os.getcwd())
    if action == "usage":
        if v.get("period") not in usage.PERIODS:
            raise ValueError("Unknown usage period.")
        return usage.summary(store.rows, v["period"], os.getcwd() if v.get("project") else None)
    if action == "learn":
        return learning.send(v["subject"], v.get("question", ""), v.get("finding"))
    if action == "memo":
        from . import memos
        return memos.request(int(v["finding"]))
    if action == "inbox":
        return inbox.update(v["key"], v["add"])
    if action in ("trash", "restore"):
        return store.trash(v["id"], restore=action == "restore")
    if action == "settings":
        model = store.model_id(v["model"])
        if "instructions" in v:
            if not v["instructions"]:
                raise ValueError("Instructions are required.")
            store.execute(
                "UPDATE agents SET instructions=?,model=? WHERE id=?",
                (v["instructions"], model, v["id"]),
            )
        else:
            store.execute("UPDATE agents SET model=? WHERE id=?", (model, v["id"]))
    elif action == "task":
        if not v["title"] or not v["criteria"]:
            raise ValueError("Add a task and describe what counts as success.")
        directory = Path(v["directory"]).expanduser().resolve()
        if not v["directory"] or not directory.is_dir():
            raise ValueError("Choose an existing directory.")
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            origin = db.execute("""INSERT INTO turns(agent_id,directory,question,chosen_model,topic,mode,status)
                SELECT id,?,?,model,'manual','manual','sent' FROM agents ORDER BY id LIMIT 1""",
                (str(directory), "Manual assignment: " + v["title"] + "\n" + v["criteria"])).lastrowid
            db.execute("""INSERT INTO tasks(title,agent_id,directory,criteria,priority,objective_id,
                       chosen_model,complexity,origin) VALUES (?,?,?,?,?,?,?,?,?)""",
                       (v["title"], v["agent"], str(directory), v["criteria"], v["priority"],
                        v["objective"] or None, store.model_id(v["model"]),
                        routing.complexity(v["title"] + " " + v["criteria"]), origin))
        store.event("Queued: " + v["title"])
    elif action == "transition":
        if v["status"] not in ("stop", "queued", "done"):
            raise ValueError("Unknown work action.")
        store.transition(v["id"], v["status"], v["note"], share=v.get("share", False))
    elif action == "context":
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            memory.remember(db, v, "You")
    elif action == "answer":
        row = store.rows("SELECT * FROM decisions WHERE id=?", (v["id"],))[0]
        if row["answer"] != v["previous"]:
            raise ValueError("Decision changed. Reopen it.")
        memory.answer_decision(row, v["answer"], v.get("share"), v.get("resume"))
    elif action == "decision":
        store.request_decision(
            v["question"], v["options"], v["task"] or None, v["kind"], v["answer"]
        )
    else:
        raise ValueError("Unknown HQ action.")


def snapshot(previous, tid, topic=""):
    """Send only changed collections, from one consistent SQLite read."""
    current = {}
    with store.connect() as db:
        db.execute("BEGIN")
        for table, clause in VIEWS.items():
            args = (os.getcwd(), topic) if table == "turns" else ()
            current[table] = [dict(r) for r in db.execute(f"SELECT * FROM {table} {clause}", args)]
    result = {"directory": os.getcwd(), "home": str(store.home()), "tables": {}}
    for table, rows in current.items():
        if previous.get(table) != rows:
            result["tables"][table] = rows
    if tid is not None:
        current["log"] = [int(tid), worker.evidence(int(tid))]
        if current["log"] != previous.get("log"):
            result["log"] = current["log"]
    previous.clear()
    previous.update(current)
    return result


def session_chunk(data):
    """Read-only slice of a task's captured session stream for the cloud UI."""
    rows = store.rows("SELECT * FROM tasks WHERE id=?", (int(data["task"]),))
    if not rows:
        raise ValueError("Unknown task.")
    offset = data.get("offset")
    return session.chunk_for(rows[0], None if offset is None else int(offset), 256 * 1024)


def main():
    store.seed()
    previous = {}
    for line in sys.stdin:
        request = json.loads(line)
        try:
            action = request["action"]
            data = request["data"]
            if action == "models":
                value = routing.available_models(Path(data["directory"]).expanduser())
            elif action == "sync":
                value = None
            elif action == "session":
                value = session_chunk(data)
            else:
                value = perform(action, data)
            response = snapshot(previous, request.get("tid"), request.get("topic", ""))
            response["value"] = value
        except (ValueError, OSError, sqlite3.Error) as exc:
            response = {"error": str(exc)}
        print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
