"""Jalankan mapping deklaratif -> log OCEL 2.0.

    dynocel run --spec app.yaml --dotenv .env [--tenant 1]
    dynocel run --spec app.yaml --dotenv .env --pull
      (pull inkremental: simpan versi baris ke <state>/<spec>/history.sqlite; jalankan berkala)
    dynocel run --spec app.yaml --demo --lineage-only

Validasi & export: validate_ocel.py + build_ocel.py (pm4py hanya untuk export).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import engine, history, validate_ocel
from .review import State, add_source_args, load_active_spec


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dynocel run", description="Mapping deklaratif -> OCEL 2.0")
    add_source_args(ap)
    ap.add_argument("--tenant", help="hanya satu tenant (butuh `tenant` di spec)")
    ap.add_argument("--sqlite", help="path output OCEL 2.0 SQLite (default: <state>/<mapping>.sqlite)")
    ap.add_argument("--json", help="path output OCEL 2.0 JSON (opsional)")
    ap.add_argument("--summary", help="tulis ringkasan JSON")
    ap.add_argument("--lineage", help="tulis lineage aturan -> kolom sumber ke JSON")
    ap.add_argument("--lineage-only", action="store_true",
                    help="hanya cetak lineage, tanpa export")
    ap.add_argument("--pull", action="store_true",
                    help="pull inkremental: catat versi baris tabel spec.history ke hub, "
                         "lalu ekstrak dari histori (butuh `history` di spec)")
    a = ap.parse_args(argv)

    if not a.lineage_only:
        try:
            from . import build_ocel
        except ImportError:
            print('ERROR: export butuh pm4py: pip install "dynocel[export]"', file=sys.stderr)
            return 2
    st = State(a.spec, a.state, a.demo)
    spec = load_active_spec(st)   # spec dasar + patch yang disetujui reviewer
    mode = "demo" if a.demo else "db"
    data = engine.load_demo(spec) if a.demo else engine.load_postgres_multi(spec, a.dotenv)
    tenant = None
    if a.tenant is not None:
        tenant = int(a.tenant) if a.tenant.lstrip("-").isdigit() else a.tenant

    hub = None
    if a.pull:
        if not spec.get("history"):
            print("ERROR: --pull butuh bagian `history` di spec", file=sys.stderr)
            return 2
        hub = st.hub
        stats = history.record(spec, data, hub)   # selalu semua tenant: filter tenant -> delete palsu
        print(f"[dynocel] pull -> {hub}: " + ", ".join(
            f"{t} +{s['I']}/~{s['U']}/-{s['D']}" for t, s in stats.items()))

    try:
        res = engine.extract(spec, data, tenant=tenant, history=hub)
    except engine.SpecError as e:
        print(f"[dynocel] {e}", file=sys.stderr)
        return 3

    ws = res.workspace
    pending_n = st.pending_count()
    print(f"[dynocel] mapping {spec['mapping']} v{spec['version']} | sumber: {mode}"
          + (f" | tenant={tenant}" if tenant is not None else ""))
    if pending_n:
        print(f"[dynocel] PERHATIAN: ada {pending_n} usulan perubahan mapping menunggu review "
              f"(jalankan `dynocel review list --spec {a.spec}`)")
    print(f"[dynocel] tabel sumber: " + ", ".join(
        f"{t}={n}" for t, n in sorted(ws.row_counts.items())))
    if ws.added_optional:
        print(f"[dynocel] struktur opsional absen (diisi NULL -> fallback): "
              + ", ".join(ws.added_optional))
    used = {t for lin in res.lineage.values() for t in lin}
    unused = sorted(set(ws.tables) - used)
    ignored = {i["table"] for i in spec.get("ignore", [])}
    unknown = [t for t in unused if t not in ignored and not t.endswith(engine.HIST)]
    if unknown:
        print(f"[dynocel] PERHATIAN: tabel sumber tidak dipakai & tidak di-ignore: {unknown}")

    if a.lineage or a.lineage_only:
        txt = json.dumps(res.lineage, indent=1, ensure_ascii=False)
        if a.lineage:
            Path(a.lineage).write_text(txt, encoding="utf-8")
            print(f"[dynocel] lineage -> {a.lineage}")
        if a.lineage_only:
            print(txt)
            return 0

    stats = validate_ocel.validate_or_raise(res.frames)
    print(f"[dynocel] validasi OK: {stats}")
    if res.pruned:
        print(f"[dynocel] objek referensi tanpa event dibuang: {res.pruned}")

    out = Path(a.sqlite) if a.sqlite else st.root / f"{spec['mapping']}.sqlite"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()   # pm4py menambah ke file yang ada; mulai bersih supaya idempotent
    build_ocel.export(build_ocel.build(res.frames), str(out), a.json)
    print(f"[dynocel] export -> {out}" + (f" + {a.json}" if a.json else ""))
    if a.summary:
        write_summary(res.frames, a.summary, tenant=tenant, mode=mode,
                      sqlite=str(out), json_path=a.json, spec=spec,
                      pruned=res.pruned, pending=pending_n)
        print(f"[dynocel] summary -> {a.summary}")
    return 0


def write_summary(frames, path, *, tenant, mode, sqlite, json_path, spec, pruned=None, pending=0):
    """Ringkasan JSON hasil run (jumlah per tipe, rentang waktu)."""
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

