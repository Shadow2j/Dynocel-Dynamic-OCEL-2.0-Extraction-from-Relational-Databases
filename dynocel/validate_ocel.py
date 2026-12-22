"""Validates the relational constraints of OCEL 2.0 (section 6.7 of the specification).

Raises ValueError with the list of violations when the log is invalid.
Checks: unique ids, valid E2O/O2O/changes references, every event has >= 1 E2O,
valid timezone-aware timestamps, required columns present.
"""
from __future__ import annotations

from typing import Dict, List

import pandas as pd

EID, ACT, TIME = "ocel:eid", "ocel:activity", "ocel:timestamp"
OID, OTYPE, QUAL = "ocel:oid", "ocel:type", "ocel:qualifier"
FIELD = "ocel:field"


def validate(frames: Dict[str, pd.DataFrame]) -> List[str]:
    errors: List[str] = []
    ev, ob, rel = frames["events"], frames["objects"], frames["relations"]
    o2o, ch = frames["o2o"], frames["object_changes"]

    for name, df, cols in [("events", ev, [EID, ACT, TIME]),
                           ("objects", ob, [OID, OTYPE]),
                           ("relations", rel, [EID, ACT, TIME, OID, OTYPE, QUAL]),
                           ("o2o", o2o, [OID, OID + "_2", QUAL])]:
        for c in cols:
            if c not in df.columns:
                errors.append(f"{name}: missing required column: {c}")

    if not ev.empty and ev[EID].duplicated().any():
        errors.append("events: duplicate ocel:eid")
    if not ob.empty and ob[OID].duplicated().any():
        errors.append("objects: duplicate ocel:oid")

    ev_ids, ob_ids = set(ev[EID]), set(ob[OID])
    if not rel.empty:
        orphan_ev = set(rel[EID]) - ev_ids
        orphan_ob = set(rel[OID]) - ob_ids
        if orphan_ev:
            errors.append(f"relations: {len(orphan_ev)} unknown eid")
        if orphan_ob:
            errors.append(f"relations: {len(orphan_ob)} unknown oid")
        counts = rel.groupby(EID).size()
        orphans = counts[counts < 1]
        if len(orphans):
            errors.append(f"relations: {len(orphans)} events without an E2O relation")
    # every event must appear in relations (also when relations is empty)
    missing = ev_ids - set(rel[EID])
    if missing:
        errors.append(f"relations: {len(missing)} events without an E2O relation "
                      f"(e.g. {sorted(missing)[:3]})")
    if not o2o.empty:
        bad = (set(o2o[OID]) | set(o2o[OID + "_2"])) - ob_ids
        if bad:
            errors.append(f"o2o: {len(bad)} unknown oid")
    if not ch.empty:
        bad = set(ch[OID]) - ob_ids
        if bad:
            errors.append(f"object_changes: {len(bad)} unknown oid")
    for name, df in [("events", ev), ("relations", rel), ("object_changes", ch)]:
        if df.empty or TIME not in df.columns:
            continue
        t = pd.to_datetime(df[TIME], utc=True, errors="coerce")
        if t.isna().any():
            errors.append(f"{name}: contains invalid/NaT timestamps")
    return errors


def validate_or_raise(frames: Dict[str, pd.DataFrame]) -> Dict[str, int]:
    errors = validate(frames)
    if errors:
        raise ValueError("Invalid OCEL:\n- " + "\n- ".join(errors))
    return {"n_events": len(frames["events"]), "n_objects": len(frames["objects"]),
            "n_e2o": len(frames["relations"]), "n_o2o": len(frames["o2o"]),
            "n_changes": len(frames["object_changes"])}
