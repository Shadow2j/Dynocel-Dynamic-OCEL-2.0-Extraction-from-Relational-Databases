"""Change detector: two snapshots -> a list of typed changes.

Every change is a JSON-serializable dict:
  {"kind": ..., "table": ..., "column": ... or None, "detail": {...}}
Output order is deterministic (table, kind, column).
"""
from __future__ import annotations

import json
from typing import Dict, List

from .snapshot import TIME_TYPES

KINDS = ["TABLE_ADDED", "TABLE_DROPPED", "COLUMN_ADDED", "COLUMN_DROPPED",
         "COLUMN_TYPE_CHANGED", "NULLABILITY_CHANGED", "FK_ADDED", "FK_DROPPED",
         "CHECK_CHANGED", "POSSIBLE_RENAME", "VALUE_DRIFT"]


def _chg(kind: str, table: str, column, **detail) -> dict:
    return {"kind": kind, "table": table, "column": column, "detail": detail}


def _fk_key(fk: dict) -> str:
    return json.dumps([fk["columns"], fk["ref_table"], fk["ref_columns"]])


def _check_map(tbl: dict) -> Dict[str, dict]:
    return {",".join(c["columns"]) or c["expr"]: c for c in tbl["checks"]}


def _diff_table(t: str, old: dict, new: dict) -> List[dict]:
    out: List[dict] = []
    oc, nc = old["columns"], new["columns"]
    dropped = [c for c in oc if c not in nc]
    added = [c for c in nc if c not in oc]
    for c in dropped:
        out.append(_chg("COLUMN_DROPPED", t, c, type=oc[c]["type"]))
    for c in added:
        out.append(_chg("COLUMN_ADDED", t, c, type=nc[c]["type"], nullable=nc[c]["nullable"]))
    for c in dropped:       # not visible in the catalog: drop + add of the same type = rename candidate
        cand = [a for a in added if nc[a]["type"] == oc[c]["type"]]
        if cand:
            out.append(_chg("POSSIBLE_RENAME", t, c, candidates=cand, type=oc[c]["type"]))
    for c in oc.keys() & nc.keys():
        if oc[c]["type"] != nc[c]["type"]:
            out.append(_chg("COLUMN_TYPE_CHANGED", t, c, old=oc[c]["type"], new=nc[c]["type"]))
        if None not in (oc[c]["nullable"], nc[c]["nullable"]) and oc[c]["nullable"] != nc[c]["nullable"]:
            out.append(_chg("NULLABILITY_CHANGED", t, c, old=oc[c]["nullable"], new=nc[c]["nullable"]))

    ofk = {_fk_key(f): f for f in old["foreign_keys"]}
    nfk = {_fk_key(f): f for f in new["foreign_keys"]}
    for k in sorted(nfk.keys() - ofk.keys()):
        out.append(_chg("FK_ADDED", t, ",".join(nfk[k]["columns"]), **nfk[k]))
    for k in sorted(ofk.keys() - nfk.keys()):
        out.append(_chg("FK_DROPPED", t, ",".join(ofk[k]["columns"]), **ofk[k]))

    och, nch = _check_map(old), _check_map(new)
    for k in sorted(och.keys() | nch.keys()):
        o, n = och.get(k), nch.get(k)
        ov = set(o["values"]) if o and o["values"] is not None else None
        nv = set(n["values"]) if n and n["values"] is not None else None
        if o and n and o["values"] is not None and n["values"] is not None:
            if ov != nv:
                out.append(_chg("CHECK_CHANGED", t, k, added=sorted(nv - ov), removed=sorted(ov - nv)))
        elif (o and o["expr"]) != (n and n["expr"]):
            out.append(_chg("CHECK_CHANGED", t, k,
                            added=sorted(nv or []), removed=sorted(ov or []),
                            old_expr=o and o["expr"], new_expr=n and n["expr"]))
    return out


def diff(old: dict, new: dict) -> List[dict]:
    ot, nt = old["tables"], new["tables"]
    out: List[dict] = []
    for t in nt.keys() - ot.keys():
        tbl = nt[t]
        out.append(_chg("TABLE_ADDED", t, None, columns=list(tbl["columns"]),
                        primary_key=tbl["primary_key"],
                        time_columns=[c for c, v in tbl["columns"].items() if v["type"] in TIME_TYPES],
                        foreign_keys=[f["ref_table"] for f in tbl["foreign_keys"]]))
    for t in ot.keys() - nt.keys():
        out.append(_chg("TABLE_DROPPED", t, None, columns=list(ot[t]["columns"])))
    for t in ot.keys() & nt.keys():
        out.extend(_diff_table(t, ot[t], nt[t]))

    # value drift: only columns profiled in both snapshots, in tables that already existed
    ov, nv = old["profile"].get("values", {}), new["profile"].get("values", {})
    for key in ov.keys() & nv.keys():
        fresh = sorted(set(nv[key]) - set(ov[key]))
        if fresh:
            t, _, c = key.partition(".")
            out.append(_chg("VALUE_DRIFT", t, c, new_values=fresh))
    out.sort(key=lambda x: (x["table"], KINDS.index(x["kind"]), x["column"] or ""))
    return out
