"""Builds a pm4py OCEL object from the engine frames + SQLite/JSON export."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict

import pandas as pd
from pm4py.objects.ocel.obj import OCEL


def build(frames: Dict[str, pd.DataFrame]) -> OCEL:
    return OCEL(events=frames["events"], objects=frames["objects"],
                relations=frames["relations"], o2o=frames["o2o"],
                object_changes=frames["object_changes"])


def _counts(o: OCEL) -> dict:
    return {"events": len(o.events), "objects": len(o.objects), "relations": len(o.relations),
            "o2o": len(o.o2o), "object_changes": len(o.object_changes)}


def _json_counts(path: str) -> dict:
    """Counted from the file itself: the pm4py reader takes the first change of an attribute
    without an initial value as that initial value, so it reports fewer object changes."""
    d = json.loads(Path(path).read_text(encoding="utf-8"))

    def total(items, key):
        return sum(len(x.get(key, [])) for x in items)

    return {"events": len(d["events"]), "objects": len(d["objects"]),
            "relations": total(d["events"], "relationships"), "o2o": total(d["objects"], "relationships"),
            "object_changes": sum(not a["time"].startswith("1970-01-01T00:00:00")
                                  for o in d["objects"] for a in o.get("attributes", []))}


def export(ocel: OCEL, sqlite_path: str, json_path: str | None = None) -> None:
    """Write, then read back; fail hard when the file does not match the frames.
    pm4py writers silently drop objects without E2O."""
    import pm4py
    want = _counts(ocel)
    pm4py.write_ocel2_sqlite(ocel, sqlite_path)
    got = {"sqlite": _counts(pm4py.read_ocel2_sqlite(sqlite_path))}
    if json_path:
        pm4py.write_ocel2_json(ocel, json_path)
        got["json"] = _json_counts(json_path)
    bad = {k: v for k, v in got.items() if v != want}
    if bad:
        raise ValueError(f"export does not match the frames {want}: {bad}")
