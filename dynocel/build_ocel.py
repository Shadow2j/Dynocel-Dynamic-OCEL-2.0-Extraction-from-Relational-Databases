"""Builds a pm4py OCEL object from the engine frames + SQLite/JSON export."""
from __future__ import annotations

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


def export(ocel: OCEL, sqlite_path: str, json_path: str | None = None) -> None:
    """Write, then read back; fail hard when the file does not match the frames.
    pm4py writers silently drop objects without E2O."""
    import pm4py
    want = _counts(ocel)
    pm4py.write_ocel2_sqlite(ocel, sqlite_path)
    got = {"sqlite": _counts(pm4py.read_ocel2_sqlite(sqlite_path))}
    if json_path:
        pm4py.write_ocel2_json(ocel, json_path)
        got["json"] = _counts(pm4py.read_ocel2_json(json_path))
    bad = {k: v for k, v in got.items() if v != want}
    if bad:
        raise ValueError(f"export does not match the frames {want}: {bad}")
