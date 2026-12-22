"""Show the trace of one object from an OCEL 2.0 SQLite log.

    dynocel trace --db log.sqlite                       # summary + trace of the first object
    dynocel trace --db log.sqlite --oid so_1 [--json]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path


def trace_object(db_path: str | Path, oid: str | None = None, prefer: tuple = ()) -> dict:
    """`prefer`: object types listed first in the samples and used as the default object."""
    path = Path(db_path)
    if not path.exists():
        return {"error": f"Log file not found: {path}"}
    c = sqlite3.connect(str(path))
    try:
        events_per_type = {
            t: n for t, n in c.execute("SELECT ocel_type, count(*) FROM event GROUP BY 1 ORDER BY 2 DESC")
        }
        objects_per_type = {
            t: n for t, n in c.execute("SELECT ocel_type, count(*) FROM object GROUP BY 1 ORDER BY 2 DESC")
        }
        sample_oids = [
            {"oid": o, "type": t}
            for o, t in sorted(c.execute("SELECT ocel_id, ocel_type FROM object"),
                               key=lambda r: (prefer.index(r[1]) if r[1] in prefer else len(prefer), r[0]))[:40]
        ]
        if not oid:
            if not sample_oids:
                return {
                    "error": "The log has no objects.",
                    "events_per_type": events_per_type,
                    "objects_per_type": objects_per_type,
                    "sample_oids": [],
                }
            oid = sample_oids[0]["oid"]

        obj_row = c.execute("SELECT ocel_type FROM object WHERE ocel_id = ?", (oid,)).fetchone()
        if obj_row is None:
            return {
                "error": f"Object '{oid}' was not found in the log.",
                "oid": oid,
                "events_per_type": events_per_type,
                "objects_per_type": objects_per_type,
                "sample_oids": sample_oids,
            }
        object_type = obj_row[0]

        maps = dict(c.execute("SELECT ocel_type, ocel_type_map FROM event_map_type"))
        timeline = []
        for eid, etype in c.execute(
            "SELECT e.ocel_id, e.ocel_type FROM event_object eo "
            "JOIN event e ON e.ocel_id = eo.ocel_event_id WHERE eo.ocel_object_id = ?",
            (oid,),
        ):
            ts_row = c.execute(f'SELECT ocel_time FROM "event_{maps[etype]}" WHERE ocel_id = ?', (eid,)).fetchone()
            ts = ts_row[0] if ts_row else ""
            related = [
                {"oid": o, "qualifier": q}
                for o, q in c.execute(
                    "SELECT ocel_object_id, ocel_qualifier FROM event_object WHERE ocel_event_id = ? "
                    "AND ocel_object_id != ? ORDER BY 1",
                    (eid, oid),
                )
            ]
            timeline.append({"timestamp": ts, "event_id": eid, "activity": etype, "related": related})
        timeline.sort(key=lambda r: (r["timestamp"], r["event_id"]))
        return {
            "oid": oid,
            "object_type": object_type,
            "events_per_type": events_per_type,
            "objects_per_type": objects_per_type,
            "sample_oids": sample_oids,
            "timeline": timeline,
        }
    finally:
        c.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dynocel trace", description="Trace of one object from an OCEL 2.0 log")
    ap.add_argument("--db", required=True, help="OCEL 2.0 SQLite log")
    ap.add_argument("--oid", help="object ocel_id (default: the first object)")
    ap.add_argument("--prefer", default="", help="object types to list first, comma separated")
    ap.add_argument("--json", action="store_true", help="structured JSON output")
    a = ap.parse_args(argv)

    res = trace_object(a.db, a.oid, tuple(t for t in a.prefer.split(",") if t))
    if a.json:
        print(json.dumps(res, ensure_ascii=False, default=str))
        return 0
    if "error" in res:
        print(f"ERROR: {res['error']}")
        return 1

    print("== events per type")
    for t, n in res["events_per_type"].items():
        print(f"  {n:>3}  {t}")
    print("== objects per type")
    for t, n in res["objects_per_type"].items():
        print(f"  {n:>3}  {t}")

    print(f"\n== trace of {res['oid']} ({res['object_type']})")
    for row in res["timeline"]:
        others = [f"{r['oid']}({r['qualifier']})" for r in row["related"]]
        print(f"  {row['timestamp']}  {row['activity']:<26} -> {', '.join(others)}")
    return 0

