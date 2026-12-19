"""Token and cost accounting for every model call HQ makes: chat and tasks.

Each row is one OpenCode step or one Claude Code run per model, never a running total.
OpenCode reports a step on `step_finish`, also in resumed sessions. Claude Code reports a
run on its `result` event, but since v2.1.277 that event's `modelUsage` and
`total_cost_usd` include the spend restored from earlier runs of a resumed session. HQ
records `model_usage_since_last_result` instead; for CLIs without it, HQ subtracts what
it already recorded for that session. Claude Code reports a run only on a normal exit
or SIGINT, so HQ interrupts it with SIGINT. A run that still ends without a report is
recorded from its assistant messages: input and cache tokens are exact; output is a
lower bound and cost is unknown (`partial`). Costs are what the CLI reports; subscription
or free models may report $0.
"""

import json
import logging
import os
import re
import sqlite3
import tempfile
import uuid
from datetime import date, datetime, time, timezone

from . import backends, store

logger = logging.getLogger(__name__)

FIELDS = ("input", "output", "reasoning", "cache_read", "cache_write")
PERIODS = {
    "today": "date(at,'localtime')=date('now','localtime')",
    "7 days": "at>=datetime('now','-7 days')",
    "30 days": "at>=datetime('now','-30 days')",
    "all time": "1",
}
# From this Claude Code version a resumed session's totals carry its earlier runs.
RESTORES_TOTALS = (2, 1, 277)
STAMP = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")


def _int(value):
    return value if type(value) is int and value > 0 else 0


def _cost(value):
    return float(value) if isinstance(value, (int, float)) and value > 0 else 0.0


def empty():
    return dict.fromkeys(FIELDS, 0) | {"cost": 0.0}


def add(target, spent):
    for key in (*FIELDS, "cost"):
        target[key] += spent[key]
    return target


def subtract(total, base):
    """One run's share of a session total, given what HQ already recorded for the session.
    A total below that amount means the CLI started counting afresh: it is all this run's."""
    if any(total[k] < base[k] for k in FIELDS) or total["cost"] < base["cost"] - 1e-9:
        return dict(total)
    return {k: total[k] - base[k] for k in FIELDS} | {"cost": max(0.0, total["cost"] - base["cost"])}


def from_opencode(data):
    """Usage of one OpenCode step, or None."""
    if data.get("type") != "step_finish":
        return None
    part = data.get("part") or {}
    tokens = part.get("tokens")
    if not isinstance(tokens, dict):
        return None
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    usage = {
        "input": _int(tokens.get("input")),
        "output": _int(tokens.get("output")),
        "reasoning": _int(tokens.get("reasoning")),
        "cache_read": _int(cache.get("read")),
        "cache_write": _int(cache.get("write")),
        "cost": _cost(part.get("cost")),
    }
    if not any(usage.values()):
        return None
    if key := part.get("id") or data.get("id"):
        usage["event_id"] = key
    return usage


def _per_model(value):
    """{model: usage} from a Claude Code `modelUsage`-style mapping (thinking is in output)."""
    found = {}
    for name, u in (value if isinstance(value, dict) else {}).items():
        if not isinstance(u, dict):
            continue
        usage = {
            "input": _int(u.get("inputTokens")),
            "output": _int(u.get("outputTokens")),
            "reasoning": 0,
            "cache_read": _int(u.get("cacheReadInputTokens")),
            "cache_write": _int(u.get("cacheCreationInputTokens")),
            "cost": _cost(u.get("costUSD")),
        }
        if any(usage.values()):
            found[str(name)] = usage
    return found


def _version(text):
    parts = re.findall(r"\d+", str(text or ""))[:3]
    return tuple(map(int, parts)) if len(parts) == 3 else None


class ClaudeRun:
    """Usage of one Claude Code process, collected from its stream-json events."""

    def __init__(self):
        self.run_id = uuid.uuid4().hex
        self.result_ids = set()
        self.version = None
        self.session = ""
        self.reported = {}  # model -> per-run usage from result events
        self.totals = {}  # model -> session total, from a CLI without per-run figures
        self.messages = {}  # message id -> model, one per API call
        self.pending = {}  # message id -> (model, usage) not yet covered by a result

    def observe(self, data):
        kind = data.get("type")
        if isinstance(data.get("session_id"), str) and data["session_id"]:
            self.session = data["session_id"]
        if kind == "system" and data.get("subtype") == "init":
            self.version = _version(data.get("claude_code_version"))
        elif kind == "assistant":
            message = data.get("message") if isinstance(data.get("message"), dict) else {}
            mid, model, u = message.get("id"), message.get("model"), message.get("usage")
            if isinstance(mid, str) and isinstance(model, str) and isinstance(u, dict):
                self.messages[mid] = model
                # Input and cache figures are final here; output is a placeholder.
                self.pending[mid] = (model, {
                    "input": _int(u.get("input_tokens")), "output": _int(u.get("output_tokens")),
                    "reasoning": 0, "cache_read": _int(u.get("cache_read_input_tokens")),
                    "cache_write": _int(u.get("cache_creation_input_tokens")), "cost": 0.0})
        elif kind == "result":
            result_id = data.get("uuid") or data.get("id")
            if isinstance(result_id, str) and result_id:
                if result_id in self.result_ids:
                    return
                self.result_ids.add(result_id)
            since = data.get("model_usage_since_last_result")
            u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            if isinstance(since, dict):
                if not _per_model(since) and self.pending:
                    return  # A zeroed report (e.g. after a crash) leaves the calls pending.
                for model, spent in _per_model(since).items():
                    add(self.reported.setdefault(model, empty()), spent)
            elif totals := _per_model(data.get("modelUsage")):
                self.totals = totals
            elif any(_int(u.get(k)) for k in ("input_tokens", "output_tokens")):
                # Oldest CLIs: one run total, model unknown.
                add(self.reported.setdefault("", empty()), {
                    "input": _int(u.get("input_tokens")), "output": _int(u.get("output_tokens")),
                    "reasoning": 0, "cache_read": _int(u.get("cache_read_input_tokens")),
                    "cache_write": _int(u.get("cache_creation_input_tokens")),
                    "cost": _cost(data.get("total_cost_usd"))})
            elif self.pending:
                return
            self.pending.clear()

    def entries(self, recorded):
        """[(model, usage, basis)] for this run. `recorded(model)` returns what HQ already
        stored for this session and model; it is subtracted from session totals."""
        found = [(model, dict(spent), "run") for model, spent in self.reported.items()]
        restores = self.version is None or self.version >= RESTORES_TOTALS
        for model, total in self.totals.items():
            found.append((model, subtract(total, recorded(model)) if restores else total, "run"))
        partial = {}
        for model, spent in self.pending.values():
            add(partial.setdefault(model, empty()), spent)
        found += [(model, spent, "partial") for model, spent in partial.items()]
        result = []
        for model, spent, basis in found:
            if not any(spent.values()):
                continue
            calls = sum(1 for mid, name in self.messages.items()
                        if name == model and (mid in self.pending) == (basis == "partial"))
            result.append((model, dict(spent, calls=max(1, calls)), basis))
        return result


def total(usage):
    return sum(usage[k] for k in FIELDS)


def _insert(db, source, ref, directory, model, usage, session, basis, event_key, at):
    cur = db.execute(
        """INSERT INTO usage(source,ref,directory,model,input,output,reasoning,
           cache_read,cache_write,cost,session,calls,basis,event_key,at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(event_key) DO NOTHING""",
        (source, ref, directory, model or "default", *(usage[k] for k in FIELDS), usage["cost"],
         session or "", usage.get("calls", 1), basis, event_key, at),
    )
    if not cur.rowcount:
        return
    table = "tasks" if source == "task" else "turns"
    db.execute(f"UPDATE {table} SET tokens=tokens+?,cost=cost+? WHERE id=?",
               (total(usage), usage["cost"], ref))


def _save(packet):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for model, spent, basis in packet["entries"]:
            key = json.dumps([packet["key"], model if basis != "step" else "", basis])
            if basis == "cumulative":
                row = db.execute(
                    f"""SELECT {",".join(f"coalesce(sum({k}),0)" for k in FIELDS)},coalesce(sum(cost),0)
                        FROM usage WHERE session=? AND model=?""",
                    (packet["session"], model)).fetchone()
                spent = subtract(spent, dict(zip((*FIELDS, "cost"), row))) | {"calls": spent["calls"]}
                if not total(spent) and not spent["cost"]:
                    continue
                basis = "run"
            _insert(db, packet["source"], packet["ref"], packet["directory"], model,
                    spent, packet["session"], basis, key, packet["at"])


def pending():
    return sorted((store.home() / "pending-usage").glob("*.json"))


def recover():
    """Replay oldest first so resumed session totals see earlier runs. Safe across processes."""
    for path in pending():
        try:
            packet = json.loads(path.read_text())
            _save(packet)
            path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue  # Another process finished this packet.
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
            logger.exception("Usage pending in %s", path)
            return False
    return True


def _queue(source, ref, directory, session, key, entries):
    # Publish atomically before writing SQLite. A crash after commit can replay harmlessly.
    now = datetime.now(timezone.utc)
    packet = dict(source=source, ref=ref, directory=str(directory), session=session,
                  key=key, entries=entries, at=now.strftime("%Y-%m-%d %H:%M:%S"))
    folder = store.home() / "pending-usage"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as out:
            json.dump(packet, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, folder / (now.strftime("%Y%m%d%H%M%S%f") + uuid.uuid4().hex + ".json"))
    except OSError:
        logger.exception("Cannot spool usage. Writing directly to SQLite.")
        _save(packet)  # Surface a dual storage failure to the worker.
        return
    recover()


def record(source, ref, directory, model, usage, session="", basis="step", *, event_id=None):
    key = ["opencode", session, event_id or usage.get("event_id") or uuid.uuid4().hex]
    _queue(source, ref, directory, session, key, [(model, usage, basis)])


def record_run(source, ref, directory, run, fallback_model=""):
    # Delay subtraction until replay, under the same transaction as insertion.
    cumulative = run.session and (run.version is None or run.version >= RESTORES_TOTALS)
    entries = []
    for model, spent, basis in run.entries(lambda _: empty()):
        if cumulative and model in run.totals and basis == "run":
            basis = "cumulative"
        entries.append((backends.CLAUDE + model if model else fallback_model, spent, basis))
    if entries:
        key = ["claude", run.session, sorted(run.result_ids) or run.run_id]
        _queue(source, ref, directory, run.session, key, entries)


def migrate(db):
    """Convert rows stored before per-run accounting (basis ''). Their Claude Code rows held
    the session's running total, so each resumed run counted every earlier run again.
    Idempotent: a worker started before an update can still add such rows."""
    legacy = db.execute("SELECT * FROM usage WHERE basis='' ORDER BY id").fetchall()
    if not legacy:
        return
    db.execute("UPDATE usage SET basis='step' WHERE basis='' AND model NOT LIKE ?",
               (backends.CLAUDE + "%",))
    groups = {}
    for row in legacy:
        if not row["model"].startswith(backends.CLAUDE):
            continue
        if row["source"] == "task":
            found = db.execute("SELECT session FROM tasks WHERE id=?", (row["ref"],)).fetchone()
        else:  # Historical linked turns could share the task session.
            found = db.execute("""SELECT coalesce(nullif(t.session,''),k.session) FROM turns t
                LEFT JOIN tasks k ON k.id=t.task_id WHERE t.id=?""", (row["ref"],)).fetchone()
        session = (found[0] if found else "") or ""
        if not session:
            db.execute("UPDATE usage SET basis='legacy' WHERE id=?", (row["id"],))
            continue
        groups.setdefault((session, row["model"]), set()).add(row["id"])
    touched = set()
    for (session, model), ids in groups.items():
        running = empty()
        rows = db.execute(f"""SELECT * FROM usage WHERE (session=? AND model=?)
            OR id IN ({",".join("?" * len(ids))}) ORDER BY id""", (session, model, *ids)).fetchall()
        for row in rows:
            values = {k: row[k] for k in (*FIELDS, "cost")}
            if row["id"] not in ids:
                add(running, values)  # Already a per-run row.
                continue
            spent, running = subtract(values, running), values
            db.execute(f"""UPDATE usage SET {",".join(f"{k}=?" for k in (*FIELDS, "cost"))},
                session=?,basis='migrated' WHERE id=?""",
                       (*(spent[k] for k in (*FIELDS, "cost")), session, row["id"]))
            touched.add(("tasks" if row["source"] == "task" else "turns", row["ref"]))
    for table, ref in touched:
        sources = "source='task'" if table == "tasks" else "source!='task'"
        db.execute(f"""UPDATE {table} SET
            tokens=(SELECT coalesce(sum({"+".join(FIELDS)}),0) FROM usage WHERE ref=? AND {sources}),
            cost=(SELECT coalesce(sum(cost),0) FROM usage WHERE ref=? AND {sources}) WHERE id=?""",
                   (ref, ref, ref))


def local_day_start(day=None):
    """The viewer's local midnight as a UTC timestamp in SQLite's format."""
    midnight = datetime.combine(day or date.today(), time())
    return midnight.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# Keep output inclusive for older clients. New clients can display its components.
SUMS = """coalesce(sum(calls),0) AS calls,coalesce(sum(input),0) AS input,
          coalesce(sum(output+reasoning),0) AS output, coalesce(sum(reasoning),0) AS reasoning,
          coalesce(sum(cache_read),0) AS cache_read,
          coalesce(sum(cache_write),0) AS cache_write,
          coalesce(sum(input+output+reasoning+cache_read+cache_write),0) AS tokens,
          coalesce(sum(cost),0) AS cost,coalesce(sum(basis='partial'),0) AS partial"""


def summary(rows, period="30 days", directory=None, day_start=None):
    """Totals per period, then breakdowns by source, project, model and task for `period`.
    `directory` keeps rows of that directory and its subdirectories. `day_start`
    (UTC 'YYYY-MM-DD HH:MM:SS') is when the viewer's day began; otherwise the host's."""
    if period not in PERIODS:
        raise ValueError("Unknown usage period.")
    periods = dict(PERIODS)
    if day_start is not None:
        if not isinstance(day_start, str) or not STAMP.fullmatch(day_start):
            raise ValueError("Invalid start of day.")
        periods["today"] = f"at>='{day_start}'"  # Validated literal.
    scope, args = "1", ()
    if directory:
        base = str(directory).rstrip("/") or "/"
        prefix = base.rstrip("/") + "/"
        scope, args = "(directory=? OR substr(directory,1,?)=?)", (base, len(prefix), prefix)
    where = f"{periods[period]} AND {scope}"
    return {
        "period": period,
        "periods": {name: rows(f"SELECT {SUMS} FROM usage WHERE {clause} AND {scope}", args)[0]
                    for name, clause in periods.items()},
        # Automatic reviews are chat turns. Classify at read time so past runs
        # are included without changing event IDs, recovery or per-turn accounting.
        "sources": rows(
            f"""SELECT category AS source,{SUMS} FROM (
                    SELECT *,CASE WHEN source='chat' AND EXISTS (
                        SELECT 1 FROM turns t WHERE t.id=u.ref AND t.mode='coordinate'
                    ) THEN 'review' ELSE source END AS category
                    FROM usage u WHERE {where}
                ) GROUP BY category ORDER BY sum(cost) DESC,tokens DESC""", args),
        "projects": rows(f"SELECT directory,{SUMS} FROM usage WHERE {where} GROUP BY directory "
                         "ORDER BY sum(cost) DESC,tokens DESC,directory", args),
        "models": rows(f"SELECT model,{SUMS} FROM usage WHERE {where} GROUP BY model "
                       "ORDER BY sum(cost) DESC,tokens DESC", args),
        "tasks": rows(
            f"""SELECT s.*,coalesce(t.title,'(deleted)') AS title FROM
                (SELECT ref AS id,{SUMS} FROM usage WHERE source='task' AND {where} GROUP BY ref) s
                LEFT JOIN tasks t ON t.id=s.id ORDER BY s.cost DESC,s.tokens DESC LIMIT 10""", args),
    }


def tokens_label(n):
    n = n or 0
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def cost_label(cost):
    cost = cost or 0
    return f"${cost:.2f}" if cost >= 0.01 or not cost else "<$0.01"


def brief(tokens, cost):
    """'18.2k tok · $0.04', or '' when nothing was recorded."""
    if not tokens and not cost:
        return ""
    return f"{tokens_label(tokens)} tok · {cost_label(cost)}"
