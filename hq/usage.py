"""Token and cost accounting for every model call HQ makes: chat, Learn and tasks.

OpenCode reports usage on each `step_finish` event (one model call). Claude Code
reports it once per run on its `result` event, split by model in `modelUsage`.
Costs are what the CLI reports; subscription or free models may report $0.
"""

import sqlite3

from . import backends, store

SOURCES = ("chat", "learn", "task")
PERIODS = {
    "today": "date(at,'localtime')=date('now','localtime')",
    "7 days": "at>=datetime('now','-7 days')",
    "30 days": "at>=datetime('now','-30 days')",
    "all time": "1",
}


def _int(value):
    return value if type(value) is int and value > 0 else 0


def _cost(value):
    return float(value) if isinstance(value, (int, float)) and value > 0 else 0.0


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
    return usage if any(usage.values()) else None


def from_claude(data):
    """Usage of one Claude Code run as [(model, usage)], or []."""
    if data.get("type") != "result":
        return []
    found = []
    per_model = data.get("modelUsage")
    if isinstance(per_model, dict):
        for name, u in per_model.items():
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
                found.append((backends.CLAUDE + str(name), usage))
    if found:
        return found
    u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    usage = {
        "input": _int(u.get("input_tokens")),
        "output": _int(u.get("output_tokens")),
        "reasoning": 0,
        "cache_read": _int(u.get("cache_read_input_tokens")),
        "cache_write": _int(u.get("cache_creation_input_tokens")),
        "cost": _cost(data.get("total_cost_usd")),
    }
    return [("", usage)] if any(usage.values()) else []


def total(usage):
    return sum(usage[k] for k in ("input", "output", "reasoning", "cache_read", "cache_write"))


def record(source, ref, directory, model, usage):
    """Store one usage entry and add it to the running totals of its turn or task."""
    table = "tasks" if source == "task" else "turns"
    try:
        _record(table, source, ref, directory, model, usage)
    except sqlite3.Error:
        pass  # Accounting must never fail the run it is measuring.


def _record(table, source, ref, directory, model, usage):
    with store.connect() as db:
        db.execute(
            """INSERT INTO usage(source,ref,directory,model,input,output,reasoning,
               cache_read,cache_write,cost) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (source, ref, directory, model or "default", usage["input"], usage["output"],
             usage["reasoning"], usage["cache_read"], usage["cache_write"], usage["cost"]),
        )
        db.execute(f"UPDATE {table} SET tokens=tokens+?,cost=cost+? WHERE id=?",
                   (total(usage), usage["cost"], ref))


SUMS = """count(*) AS calls,sum(input) AS input,sum(output+reasoning) AS output,
          sum(cache_read) AS cache_read,sum(cache_write) AS cache_write,
          sum(input+output+reasoning+cache_read+cache_write) AS tokens,sum(cost) AS cost"""


def summary(rows, period="30 days", directory=None):
    """Totals per period, then breakdowns by source, model and task for `period`."""
    scope, args = ("directory=?", (directory,)) if directory else ("1", ())
    where = f"{PERIODS[period]} AND {scope}"
    return {
        "period": period,
        "periods": {name: rows(f"SELECT {SUMS} FROM usage WHERE {clause} AND {scope}", args)[0]
                    for name, clause in PERIODS.items()},
        "sources": rows(f"SELECT source,{SUMS} FROM usage WHERE {where} GROUP BY source "
                        "ORDER BY sum(cost) DESC,tokens DESC", args),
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
