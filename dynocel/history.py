"""Incremental pull: row version history per pull (append-only).

A source DB only holds the latest state. Each `record()` compares the tables
listed in `spec.history` ({table: PK column}) with their latest version in a
SQLite hub and appends a new version for rows that changed (`_op` I/U) or
disappeared (`_op` D = hard delete; row content = previous version).
The append-only hub follows Bosmans et al. (Stack't); it is not CDC.

`frames()` exposes the history to the engine as `<table>__hist` tables with the
meta columns `_ver`, `_op`, `_pulled_at`, `_last` (1 = latest version per PK)
plus the row columns. Without a hub, history = current state (one version per
row), so specs that read `__hist` still work with --demo or a single run.

Limitations: changes between two consecutive pulls are not visible (only the
version at pull time); the time of a hard delete is that of the first pull that
no longer finds the row (an upper bound).
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Dict, Optional

import pandas as pd

from .engine import HIST, normalize_frame, _fmt_ts

META = ["_ver", "_op", "_pulled_at", "_last"]
DDL = ("CREATE TABLE IF NOT EXISTS versions (tbl TEXT, pk TEXT, ver INTEGER, op TEXT, "
       "pulled_at TEXT, row TEXT, PRIMARY KEY (tbl, pk, ver))")


def _pk_cols(pk):
    return [pk] if isinstance(pk, str) else list(pk)


def _rows(df: pd.DataFrame, pk) -> Dict[str, str]:
    cols = [str(c) for c in df.columns]
    out = {}
    for r in normalize_frame(df):
        d = dict(zip(cols, r))
        out[json.dumps([d[c] for c in _pk_cols(pk)])] = json.dumps(d, sort_keys=True, default=str)
    return out


def record(spec: dict, data: Dict[str, pd.DataFrame], path, pulled_at=None) -> Dict[str, dict]:
    """Store one pull in the hub. Returns {table: {I: n, U: n, D: n}}."""
    pulled_at = _fmt_ts(pulled_at if pulled_at is not None else pd.Timestamp.now(tz="UTC"))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    stats = {}
    try:
        with con:   # one transaction: a failed pull leaves no partial hub
            con.execute(DDL)
            for t, pk in (spec.get("history") or {}).items():
                if t not in data:
                    continue   # table not loaded: do not treat all its rows as deleted
                cur = _rows(data[t], pk)
                last = {k: (v, op, row) for k, v, op, row in con.execute(
                    "SELECT pk, ver, op, row FROM versions v WHERE tbl = ? AND ver = "
                    "(SELECT MAX(ver) FROM versions WHERE tbl = v.tbl AND pk = v.pk)", (t,))}
                new = []
                for k, row in cur.items():
                    prev = last.get(k)
                    if prev is None:
                        new.append((t, k, 1, "I", pulled_at, row))
                    # compare values, not text: 1 and 1.0 (older hubs) are the same value
                    elif prev[1] == "D" or (prev[2] != row and json.loads(prev[2]) != json.loads(row)):
                        new.append((t, k, prev[0] + 1, "U", pulled_at, row))
                for k, (ver, op, row) in last.items():
                    if k not in cur and op != "D":
                        new.append((t, k, ver + 1, "D", pulled_at, row))
                con.executemany("INSERT INTO versions VALUES (?, ?, ?, ?, ?, ?)", new)
                stats[t] = {o: sum(r[3] == o for r in new) for o in "IUD"}
    finally:
        con.close()
    return stats


def frames(spec: dict, data: Dict[str, pd.DataFrame], path=None) -> Dict[str, pd.DataFrame]:
    """{<table>__hist: df} for every table in spec.history."""
    hist = spec.get("history") or {}
    renames = spec.get("source", {}).get("renames", {}) or {}
    use_hub = path is not None and Path(path).exists()
    con = sqlite3.connect(str(path)) if use_hub else None
    out = {}
    try:
        for t in hist:
            if use_hub:
                q = con.execute(
                    "SELECT ver, op, pulled_at, row, ver = MAX(ver) OVER (PARTITION BY pk) "
                    "FROM versions WHERE tbl = ? ORDER BY pk, ver", (t,)).fetchall()
                recs = []
                for ver, op, at, row, last in q:
                    d = json.loads(row)
                    for phys, logical in renames.get(t, {}).items():   # column renamed in the DB
                        if phys in d and logical not in d:
                            d[logical] = d.pop(phys)
                    recs.append({"_ver": ver, "_op": op, "_pulled_at": at, "_last": last, **d})
                cols = list(data[t].columns) if t in data else []
                df = pd.DataFrame(recs)
                out[t + HIST] = df if recs else pd.DataFrame(columns=META + cols)
            elif t in data:
                df = data[t].rename(columns={p: l for p, l in renames.get(t, {}).items()
                                             if l not in data[t].columns})
                df.insert(0, "_last", 1)
                df.insert(0, "_pulled_at", None)
                df.insert(0, "_op", "I")
                df.insert(0, "_ver", 1)
                out[t + HIST] = df
    finally:
        if con is not None:
            con.close()
    return out
