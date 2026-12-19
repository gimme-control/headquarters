"""HQ actions and the server end of a private SSH stdio connection."""

import json
import os
import sqlite3
import sys
from pathlib import Path

from . import chat, inbox, memory, routing, session, store, usage, worker, workspaces

# Only these records are needed for navigation. Logs are requested on demand.
VIEWS = {
    "agents": "",
    "tasks": "",
    "dependencies": "",
    "decisions": "",
    "objectives": "",
    "context": "WHERE category!='Knowledge'",
    "revisions": "WHERE entry IN (SELECT id FROM context WHERE category!='Knowledge')",
    "turns": """WHERE id IN (SELECT id FROM turns WHERE directory=? AND topic=''
                AND agent_id=(SELECT min(id) FROM agents) ORDER BY id DESC LIMIT 100)""",
    "findings": "",
    "events": "ORDER BY id DESC LIMIT 4",
    "notices": "ORDER BY id DESC LIMIT 100",
    "meta": "WHERE key='heartbeat'",
}


def perform(action, v):
    """Use the same validated mutations for local and remote UIs."""
    if action == "learn" or (action == "chat" and v.get("topic")):
        raise ValueError("Learn removed. Message the agent through its Session.")
    if action == "chat":
        return chat.send(v["agent"], os.getcwd(), v["question"])
    if action in ("clear", "stop_turn", "retry"):
        if v.get("topic"):
            raise ValueError("This conversation is no longer available. Update the HQ client.")
        command = {"clear": chat.clear, "stop_turn": chat.stop, "retry": chat.retry}[action]
        return command(v["agent"], os.getcwd())
    if action == "git":
        return workspaces.manage(v["id"], v.get("operation", "inspect"), v.get("preview"))
    if action == "usage":
        usage.recover()
        return usage.summary(store.rows, v.get("period"), os.getcwd() if v.get("project") else None,
                             day_start=v.get("today")) | {"pending": len(usage.pending())}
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


def snapshot(previous, tid):
    """Send only changed collections, from one consistent SQLite read."""
    current = {}
    with store.connect() as db:
        db.execute("BEGIN")
        for table, clause in VIEWS.items():
            args = (os.getcwd(),) if table == "turns" else ()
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
            response = snapshot(previous, request.get("tid"))
            response["value"] = value
        except (ValueError, OSError, sqlite3.Error) as exc:
            response = {"error": str(exc)}
        print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
