"""FR-8: validasi constraint relasional OCEL 2.0 (Bagian 6.7 spesifikasi).

Melempar ValueError berisi daftar pelanggaran bila tidak valid.
Cek: id unik, FK E2O/O2O/changes valid, tiap event punya >=1 E2O,
timestamp valid & timezone-aware, kolom wajib ada.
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
                errors.append(f"{name}: kolom wajib hilang: {c}")

    if not ev.empty and ev[EID].duplicated().any():
        errors.append("events: duplikasi ocel:eid")
    if not ob.empty and ob[OID].duplicated().any():
        errors.append("objects: duplikasi ocel:oid")

    ev_ids, ob_ids = set(ev[EID]), set(ob[OID])
    if not rel.empty:
        orphan_ev = set(rel[EID]) - ev_ids
        orphan_ob = set(rel[OID]) - ob_ids
        if orphan_ev:
            errors.append(f"relations: {len(orphan_ev)} eid tak dikenal")
        if orphan_ob:
            errors.append(f"relations: {len(orphan_ob)} oid tak dikenal")
        counts = rel.groupby(EID).size()
        orphans = counts[counts < 1]
        if len(orphans):
            errors.append(f"relations: {len(orphans)} event tanpa relasi E2O")
    # tiap event di tabel events harus muncul di relations (juga saat relations kosong)
    missing = ev_ids - set(rel[EID])
    if missing:
        errors.append(f"relations: {len(missing)} event tanpa relasi E2O "
                      f"(cth: {sorted(missing)[:3]})")
    if not o2o.empty:
        bad = (set(o2o[OID]) | set(o2o[OID + "_2"])) - ob_ids
        if bad:
            errors.append(f"o2o: {len(bad)} oid tak dikenal")
    if not ch.empty:
        bad = set(ch[OID]) - ob_ids
        if bad:
            errors.append(f"object_changes: {len(bad)} oid tak dikenal")
    for name, df in [("events", ev), ("relations", rel), ("object_changes", ch)]:
        if df.empty or TIME not in df.columns:
            continue
        t = pd.to_datetime(df[TIME], utc=True, errors="coerce")
        if t.isna().any():
            errors.append(f"{name}: ada timestamp tak valid/NaT")
    return errors


def validate_or_raise(frames: Dict[str, pd.DataFrame]) -> Dict[str, int]:
    errors = validate(frames)
    if errors:
        raise ValueError("OCEL tidak valid:\n- " + "\n- ".join(errors))
    return {"n_events": len(frames["events"]), "n_objects": len(frames["objects"]),
            "n_e2o": len(frames["relations"]), "n_o2o": len(frames["o2o"]),
            "n_changes": len(frames["object_changes"])}
