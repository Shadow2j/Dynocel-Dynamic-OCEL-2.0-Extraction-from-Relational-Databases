"""Impact analysis: schema changes + spec lineage -> an impact class per change.

Classes:
  BREAKING     spec rules read a table/column that was dropped, renamed or changed type
  OPPORTUNITY  new structure not used yet: a table with PK + time column, a new FK, a new
               time column (tables in `ignore` stay OPPORTUNITY but are flagged `ignored`:
               an earlier human decision is shown again, not silenced)
  DRIFT        new values in a column the spec reads
  NEUTRAL      everything else

Input `lineage` = `Result.lineage` from the engine (rule -> {table: [columns]}). For "new"
changes (ADDED), `affected` lists spec rules that ALREADY read the element (the spec is
ahead of the schema, e.g. optional columns); that is information, not what sets the class.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from .snapshot import TIME_TYPES

BREAKING, OPPORTUNITY, DRIFT, NEUTRAL = "BREAKING", "OPPORTUNITY", "DRIFT", "NEUTRAL"
MIN_TS_VARIATION = 0.01       # timestamps varying in < 1% of rows are not an event source


def _readers(lineage: Dict[str, Dict[str, List[str]]], table: str, col: Optional[str] = None) -> List[str]:
    return sorted(rule for rule, tabs in lineage.items()
                  if table in tabs and (col is None or col in tabs[table]))


def classify(changes: List[dict], lineage: dict, spec: dict, new: Optional[dict] = None) -> List[dict]:
    ignored = {i["table"] for i in spec.get("ignore", [])}
    optional = spec.get("source", {}).get("optional", {})
    fk_cols = {(c["table"], col) for c in changes if c["kind"] == "FK_ADDED"
               for col in c["detail"]["columns"]}
    ts_var = (new or {}).get("profile", {}).get("ts_variation", {})
    out = []
    for ch in changes:
        k, t, c, d = ch["kind"], ch["table"], ch["column"], ch["detail"]
        cols = c.split(",") if c else []
        affected = sorted({r for col in (cols or [None]) for r in _readers(lineage, t, col)}) \
            if k not in ("TABLE_ADDED", "TABLE_DROPPED") else _readers(lineage, t)
        cls, why, human = NEUTRAL, "not read by the spec / ordinary attribute", False

        if k in ("TABLE_DROPPED", "COLUMN_DROPPED", "COLUMN_TYPE_CHANGED", "POSSIBLE_RENAME"):
            if affected:
                cls, why = BREAKING, f"read by {len(affected)} spec rule(s)"
                if c in optional.get(t, []) or (c is None and t in optional):
                    why += " (optional in the spec: the engine fills NULL and the rule falls back, no error)"
            human = k == "POSSIBLE_RENAME"       # the catalog cannot confirm this
            if human:
                why += f"; candidate new names: {', '.join(d['candidates'])}"
        elif k == "TABLE_ADDED":
            if d["primary_key"] and d["time_columns"]:
                cls, why = OPPORTUNITY, f"table with a PK and time columns ({', '.join(d['time_columns'])})"
        elif k == "COLUMN_ADDED":
            if d["type"] in TIME_TYPES:
                cls, why = OPPORTUNITY, "new time column"
                if ts_var.get(f"{t}.{c}", 1.0) < MIN_TS_VARIATION:
                    cls, why = NEUTRAL, "time column varies in < 1% of rows: not an event source"
            elif (t, c) in fk_cols:
                cls, why = OPPORTUNITY, "new FK column"
        elif k == "FK_ADDED":
            cls, why = OPPORTUNITY, f"new relation to {d['ref_table']}"
        elif k == "CHECK_CHANGED" and d["added"] and affected:
            cls, why = DRIFT, f"new enum values: {', '.join(d['added'])}"
        elif k == "VALUE_DRIFT":
            if affected:
                cls, why = DRIFT, f"new values in the data: {', '.join(d['new_values'])}"
        if t in ignored and cls != NEUTRAL:
            why += "; the table is in the spec's `ignore` (earlier human decision, review again)"
        out.append({"change": ch, "class": cls, "reason": why, "affected": affected,
                    "ignored": t in ignored, "needs_human": human})
    return out


def format_report(impacts: List[dict]) -> str:
    lines = []
    for i in impacts:
        ch = i["change"]
        target = ch["table"] + (f".{ch['column']}" if ch["column"] else "")
        extra = f"  -> {', '.join(i['affected'])}" if i["class"] == BREAKING else ""
        lines.append(f"{i['class']:11} {ch['kind']:20} {target:36} {i['reason']}{extra}")
    return "\n".join(lines)
