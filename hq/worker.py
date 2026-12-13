import asyncio
import fcntl
import json
import os
import signal
import time

from . import store


def log_path(task_id):
    folder = store.home() / "logs"
    folder.mkdir(exist_ok=True)
    return folder / f"task-{task_id}.log"


def parse_event(line):
    try:
        data = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def describe(data):
    part = data.get("part") or {}
    if data.get("type") == "error":
        error = data.get("error")
        return (
            str(error.get("message") or error)
            if isinstance(error, dict)
            else str(error or "OpenCode failed")
        )
    if data.get("type") == "text":
        return str(part.get("text", ""))
    if data.get("type") == "tool_use":
        return f"› {part.get('tool', 'Tool')} · {part.get('state', {}).get('status', '')}"
    return ""


def evidence(task_id):
    path = log_path(task_id)
    if not path.exists():
        return "Waiting for output…"
    with path.open("rb") as file:
        file.seek(max(0, path.stat().st_size - 50000))
        lines = file.read().decode(errors="replace").splitlines()
    output = []
    for line in lines:
        if line.startswith("--- Attempt "):
            output.clear()
        elif line:
            data = parse_event(line)
            output.append(describe(data) if data else line)
    return "\n".join(filter(None, output)) or "Waiting for output…"


async def invoke(task, title, prompt, timeout, *, auto=False, log=None, on_text=None):
    command = [
        os.environ.get("HQ_OPENCODE", "opencode"),
        "run",
        "--standalone",
        "--format",
        "json",
        "--title",
        title,
    ]
    if task["model"]:
        command += ["--model", task["model"]]
    if task["session"]:
        command += ["--session", task["session"]]
    if auto:
        command += ["--auto"]
    if on_text:
        command += ["--agent", "plan"]
    command += [prompt]
    process = None
    try:
        async with asyncio.timeout(timeout):
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=task["directory"],
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.DEVNULL,
                start_new_session=True,
                limit=4 * 1024 * 1024,
            )

            error = ""

            last_line = ""
            while line := await process.stdout.readline():
                if log:
                    log.write(line)
                data = parse_event(line)
                if not data:
                    last_line = line.decode(errors="replace").strip()[:500]
                if data.get("type") == "error":
                    error = describe(data)
                sid = data.get("sessionID") or (data.get("part") or {}).get("sessionID")
                if sid and not task["session"]:
                    table = "turns" if on_text else "tasks"
                    store.execute(f"UPDATE {table} SET session=? WHERE id=?", (sid, task["id"]))
                    task["session"] = sid
                if on_text and data.get("type") == "text":
                    on_text(describe(data))
            result = await process.wait()
            if error or result:
                raise RuntimeError(error or last_line or f"OpenCode exited {result}")
    finally:
        if process and process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
            except ProcessLookupError:
                pass


async def run_task(task, auto, timeout):
    task_id = task["id"]
    prompt = f"""You are {task["name"]}.
Role: {task["instructions"]}
Task: {task["title"]}
Objective: {task["objective"]}
Decisions: {task["decisions"]}
Acceptance criteria: {task["criteria"]}
Human guidance / previous result: {task["note"]}
Work on this assigned task. Finish with evidence for each acceptance criterion,
changed files or artifact paths, verification results, and any blockers or decisions
requiring human judgment. Do not claim success without evidence.
"""
    status, note = "blocked", "Worker stopped. Inspect session before retrying."
    store.event(f"Started #{task_id} · {task['name']}")
    try:
        with log_path(task_id).open("ab", buffering=0) as log:
            log.write(f"\n--- Attempt {time.ctime()} ---\n".encode())
            await invoke(task, f"HQ #{task_id}: {task['title']}", prompt, timeout, auto=auto, log=log)
        status, note = "review", "Check the evidence against the criteria."
    except Exception as exc:  # noqa: BLE001 - isolate worker jobs
        note = str(exc) or type(exc).__name__
    finally:
        store.transition(task_id, status, note)


async def serve(concurrency=3, auto=False, timeout=3600):
    from .chat import run_turn

    lock = (store.home() / "worker.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("A worker is already running for this HQ_HOME.")
    for row in store.rows("SELECT id FROM tasks WHERE status IN ('running','stopping')"):
        store.transition(row["id"], "blocked", "Worker interrupted; inspect session before retrying.")
    store.execute("""UPDATE turns SET status='failed',answer=answer || ' [Interrupted. Please resend.]'
                     WHERE status='running'""")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    active = {}
    store.event("Worker online")
    try:
        while not stop.is_set():
            store.execute("INSERT OR REPLACE INTO meta VALUES ('heartbeat',?)", (str(time.time()),))
            active = {tid: job for tid, job in active.items() if not job.done()}
            for row in store.rows("SELECT id FROM tasks WHERE status='stopping'"):
                if row["id"] in active and not active[row["id"]].cancelling():
                    active[row["id"]].cancel()
            # Reserve chat capacity so a full task queue never blocks conversation.
            while sum(key < 0 for key in active) < 2 and (turn := store.claim_turn()):
                active[-turn["id"]] = asyncio.create_task(run_turn(turn, timeout))
            while sum(key > 0 for key in active) < concurrency:
                task = store.claim()
                if task is None:
                    break
                active[task["id"]] = asyncio.create_task(run_task(task, auto, timeout))
            try:
                await asyncio.wait_for(stop.wait(), 1)
            except TimeoutError:
                pass
    finally:
        for job in active.values():
            if not job.cancelling():
                job.cancel()
        await asyncio.gather(*active.values(), return_exceptions=True)
        store.execute("DELETE FROM meta WHERE key='heartbeat'")
        store.event("Worker offline")
        lock.close()
