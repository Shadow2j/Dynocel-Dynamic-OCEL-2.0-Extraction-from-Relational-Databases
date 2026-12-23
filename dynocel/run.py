"""Run a declarative mapping -> OCEL 2.0 log.

    dynocel run --spec app.yaml --dotenv .env [--tenant 1]
    dynocel run --spec app.yaml --dotenv .env --pull
      (incremental pull: store row versions in <state>/<spec>/history.sqlite; run it regularly)
    dynocel run --spec app.yaml --demo --lineage-only

Validation & export: validate_ocel.py + build_ocel.py (pm4py is only used for export).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import engine, history, validate_ocel
from .review import State, add_source_args, load_active_spec, open_source


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dynocel run", description="Declarative mapping -> OCEL 2.0")
    add_source_args(ap)
    ap.add_argument("--tenant", help="extract a single tenant (needs `tenant` in the spec)")
    ap.add_argument("--sqlite", help="OCEL 2.0 SQLite output path (default: <state>/<mapping>.sqlite)")
    ap.add_argument("--json", help="OCEL 2.0 JSON output path (optional)")
    ap.add_argument("--summary", help="write a JSON summary")
    ap.add_argument("--lineage", help="write rule -> source column lineage as JSON")
    ap.add_argument("--lineage-only", action="store_true",
                    help="only print the lineage, no export")
    ap.add_argument("--pull", action="store_true",
                    help="incremental pull: record row versions of the spec.history tables in the hub, "
                         "then extract from the history (needs `history` in the spec)")
    a = ap.parse_args(argv)

    if not a.lineage_only:
        try:
            from . import build_ocel
        except ImportError:
            print('ERROR: export needs pm4py: pip install "dynocel[export]"', file=sys.stderr)
            return 2
    st = State(a.spec, a.state, a.demo)
    spec = load_active_spec(st)   # base spec + reviewer-approved patches
    mode = "demo" if a.demo else "activities" if spec.get("source", {}).get("activities") else "db"
    data = open_source(spec, st, a.dotenv)[0]()
    tenant = None
    if a.tenant is not None:
        tenant = int(a.tenant) if a.tenant.lstrip("-").isdigit() else a.tenant

    hub = None
    if a.pull:
        if not spec.get("history"):
            print("ERROR: --pull needs a `history` section in the spec", file=sys.stderr)
            return 2
        hub = st.hub
        stats = history.record(spec, data, hub)   # always all tenants: a tenant filter would record false deletes
        print(f"[dynocel] pull -> {hub}: " + ", ".join(
            f"{t} +{s['I']}/~{s['U']}/-{s['D']}" for t, s in stats.items()))

    try:
        res = engine.extract(spec, data, tenant=tenant, history=hub)
    except engine.SpecError as e:
        print(f"[dynocel] {e}", file=sys.stderr)
        return 3

    ws = res.workspace
    pending_n = st.pending_count()
    print(f"[dynocel] mapping {spec['mapping']} v{spec['version']} | source: {mode}"
          + (f" | tenant={tenant}" if tenant is not None else ""))
    if pending_n:
        print(f"[dynocel] WARNING: {pending_n} mapping proposal(s) waiting for review "
              f"(run `dynocel review list --spec {a.spec}`)")
    print(f"[dynocel] source tables: " + ", ".join(
        f"{t}={n}" for t, n in sorted(ws.row_counts.items())))
    if ws.added_optional:
        print(f"[dynocel] optional structures missing (filled with NULL): "
              + ", ".join(ws.added_optional))
    used = {t for lin in res.lineage.values() for t in lin}
    unused = sorted(set(ws.tables) - used)
    ignored = {i["table"] for i in spec.get("ignore", [])}
    unknown = [t for t in unused if t not in ignored and not t.endswith(engine.HIST)]
    if unknown:
        print(f"[dynocel] WARNING: source tables neither used nor ignored: {unknown}")

    if a.lineage or a.lineage_only:
        txt = json.dumps(res.lineage, indent=1, ensure_ascii=False)
        if a.lineage:
            Path(a.lineage).write_text(txt, encoding="utf-8")
            print(f"[dynocel] lineage -> {a.lineage}")
        if a.lineage_only:
            print(txt)
            return 0

    try:
        stats = validate_ocel.validate_or_raise(res.frames)
    except ValueError as e:
        print(f"[dynocel] {e}", file=sys.stderr)
        return 3
    if not stats["n_events"]:
        print("[dynocel] the source has no events to export", file=sys.stderr)
        return 3
    print(f"[dynocel] validation OK: {stats}")
    if res.pruned:
        print(f"[dynocel] reference objects without events dropped: {res.pruned}")

    out = Path(a.sqlite) if a.sqlite else st.root / f"{spec['mapping']}.sqlite"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()   # pm4py appends to an existing file; start clean to stay idempotent
    build_ocel.export(build_ocel.build(res.frames), str(out), a.json)
    print(f"[dynocel] export -> {out}" + (f" + {a.json}" if a.json else ""))
    if a.summary:
        write_summary(res.frames, a.summary, tenant=tenant, mode=mode,
                      sqlite=str(out), json_path=a.json, spec=spec,
                      pruned=res.pruned, pending=pending_n)
        print(f"[dynocel] summary -> {a.summary}")
    return 0


def write_summary(frames, path, *, tenant, mode, sqlite, json_path, spec, pruned=None, pending=0):
    """JSON summary of a run (counts per type, time range)."""
    from datetime import datetime, timezone
    ev, ob = frames["events"], frames["objects"]
    summary = {
        "tenant": tenant, "mode": mode,
        "engine": f"dynocel:{spec['mapping']} v{spec['version']}",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "n_events": len(ev), "n_objects": len(ob),
        "n_activities": int(ev["ocel:activity"].nunique()) if len(ev) else 0,
        "n_object_types": int(ob["ocel:type"].nunique()) if len(ob) else 0,
        "n_e2o": len(frames["relations"]), "n_o2o": len(frames["o2o"]),
        "n_changes": len(frames["object_changes"]),
        "pruned_reference_objects": pruned or {},
        "pending_proposals": pending,
        "events_per_activity": ev["ocel:activity"].value_counts().to_dict() if len(ev) else {},
        "objects_per_type": ob["ocel:type"].value_counts().to_dict() if len(ob) else {},
        "time_min": str(ev["ocel:timestamp"].min()) if len(ev) else None,
        "time_max": str(ev["ocel:timestamp"].max()) if len(ev) else None,
        "sqlite": sqlite, "json": json_path,
    }
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

