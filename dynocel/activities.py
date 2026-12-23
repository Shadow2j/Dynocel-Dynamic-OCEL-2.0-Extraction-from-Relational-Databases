"""Activities sent by applications (`POST /activities`): an append-only store that the rules read as tables.

The spec lists the accepted activity types and the fields each one must have:

    source:
      activities:
        ticket.created: [ticket_id, customer_id]

Every type becomes one table; characters that are not letters, digits or `_` in the type become `_`
(`ticket_created`). Its columns are `activity_id`, `occurred_at`, `actor` and the fields of `data`.
Input is checked before it is stored: the store is never cleaned up, so one bad row would block
every later extraction.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Dict, List

import pandas as pd

RESERVED = ("activity_id", "occurred_at", "actor")
MAX_EXTRA_FIELDS = 200      # per type; SQLite allows 2000 columns


class InvalidActivity(ValueError):
    """The activities do not match the spec; nothing was stored."""


class ActivityConflict(ValueError):
    """An ID was used before for a different activity; nothing was stored."""


def table_name(activity_type: str) -> str:
    return re.sub(r"\W", "_", activity_type)


def check_source(types) -> List[str]:
    """Errors in `source.activities` of a spec."""
    if not isinstance(types, dict) or not types:
        return ["source.activities: list at least one activity type with its fields"]
    err, tables = [], {}
    for t, fields in types.items():
        if not isinstance(t, str) or not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
            err.append(f"source.activities.{t}: must be a list of field names")
            continue
        low = [f.casefold() for f in fields]
        if len(set(low)) < len(low):
            err.append(f"source.activities.{t}: duplicate field")
        if set(low) & set(RESERVED):
            err.append(f"source.activities.{t}: {', '.join(RESERVED)} are added automatically")
        other = tables.setdefault(table_name(t).casefold(), t)
        if other != t:
            err.append(f"source.activities: '{other}' and '{t}' both become table {table_name(t)}")
    return err


def _problem(types: dict, item: dict) -> str | None:
    if item["type"] not in types:
        return f"unknown activity type '{item['type']}'"
    declared, data = types[item["type"]], item["data"]
    missing = [f for f in declared if f not in data]
    if missing:
        return f"missing field(s): {', '.join(missing)}"
    known = {f.casefold(): f for f in declared}
    seen = set()
    for f in data:
        low = f.casefold()
        if low in RESERVED or low in seen or known.get(low, f) != f:
            return f"field name '{f}' is reserved or differs from another field only in case"
        seen.add(low)
    if any(isinstance(v, int) and not -2**63 <= v < 2**63 for v in [*data.values(), item["actor"]]):
        return "integers must fit in 64 bits; send larger ones as text"
    if not 1970 <= item["occurred_at"].astimezone(dt.timezone.utc).year < 2262:
        return "occurred_at is out of range"
    return None


def store(types: dict, path: Path, items: List[dict]) -> dict:
    """Store all items or none. Each has `type`, `occurred_at` (aware datetime), `data`, `actor`, `id` (or None).
    Without an ID, an activity with exactly the same content counts as sent twice."""
    rows, errors = [], []
    for i, item in enumerate(items):
        problem = _problem(types, item)
        if problem is None:
            try:
                body = json.dumps({"type": item["type"],
                                   "occurred_at": item["occurred_at"].astimezone(dt.timezone.utc).isoformat(),
                                   "actor": item["actor"], "data": item["data"]},
                                  sort_keys=True, ensure_ascii=False, allow_nan=False)
                raw = body.encode()
                (item["id"] or "").encode()
            except ValueError:      # NaN, Infinity or text that is not valid Unicode
                problem = "contains NaN, Infinity or invalid Unicode"
        if problem:
            errors.append(f"activity {i}: {problem}")
        else:
            rows.append((item["id"] or "auto-" + hashlib.sha256(raw).hexdigest(), body))
    if errors:
        raise InvalidActivity("; ".join(errors[:20]))

    path.parent.mkdir(parents=True, exist_ok=True)
    stored, now = 0, dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    with closing(sqlite3.connect(path, timeout=30, isolation_level=None)) as con:
        con.execute("CREATE TABLE IF NOT EXISTS activities (seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, "
                    "body TEXT NOT NULL, received_at TEXT NOT NULL)")
        con.execute("BEGIN IMMEDIATE")
        try:
            for aid, body in rows:
                old = con.execute("SELECT body FROM activities WHERE id = ?", (aid,)).fetchone()
                if old is None:
                    con.execute("INSERT INTO activities (id, body, received_at) VALUES (?, ?, ?)", (aid, body, now))
                    stored += 1
                elif old[0] != body:
                    raise ActivityConflict(f"id '{aid}' was already used for a different activity")
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    return {"received": len(rows), "stored": stored, "duplicates": len(rows) - stored}


def load(types: dict, path: Path) -> Dict[str, pd.DataFrame]:
    """One table per activity type in the spec, also when nothing was received yet."""
    rows: Dict[str, list] = {t: [] for t in types}
    if path.exists():
        with closing(sqlite3.connect(path, timeout=30)) as con:
            for aid, body in con.execute("SELECT id, body FROM activities ORDER BY seq"):
                a = json.loads(body)
                if a["type"] in rows:
                    rows[a["type"]].append({**a["data"], "activity_id": aid, "actor": a["actor"],
                                            "occurred_at": pd.Timestamp(a["occurred_at"])})
    out = {}
    for t, items in rows.items():
        cols = [*RESERVED, *types[t]]
        taken = {c.casefold() for c in cols}
        for f in dict.fromkeys(f for r in items for f in r):      # fields the spec does not list
            if f.casefold() not in taken and len(cols) < len(types[t]) + MAX_EXTRA_FIELDS:
                taken.add(f.casefold())
                cols.append(f)
        # object: otherwise integer columns with missing values become float
        out[table_name(t)] = pd.DataFrame(items, columns=cols, dtype=object)
    return out
