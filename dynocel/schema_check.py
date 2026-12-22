"""Potret skema sumber, bandingkan dengan baseline, laporkan dampak ke aturan spec.

    dynocel check --spec app.yaml --dotenv .env --save    # simpan baseline
    dynocel check --spec app.yaml --dotenv .env           # cek perubahan
"""
from __future__ import annotations

import argparse
import json

from . import impact, review


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dynocel check", description="Deteksi perubahan skema + dampak ke spec OCEL")
    review.add_source_args(ap)
    ap.add_argument("--save", action="store_true", help="simpan snapshot sekarang sebagai baseline")
    ap.add_argument("--json", action="store_true", help="keluaran JSON (untuk web), exit 0 walau BREAKING")
    a = ap.parse_args(argv)

    st = review.State(a.spec, a.state, a.demo)
    spec = review.load_active_spec(st)
    load_data, take_snapshot = review.open_source(spec, a.dotenv, a.demo)
    now = take_snapshot()
    base = st.baseline

    if a.save or not base.exists():
        base.parent.mkdir(parents=True, exist_ok=True)
        base.write_text(json.dumps(now, indent=1, default=str), encoding="utf-8")
        review.save_active_frames(st, spec, load_data())   # pembanding regresi untuk usulan nanti
        if a.json:
            print(json.dumps({"status": "baseline_saved", "hash": now["hash"], "changes": []}))
        else:
            print(f"[dynocel] baseline disimpan -> {base} (hash {now['hash'][:12]})")
        return 0

    old = json.loads(base.read_text(encoding="utf-8"))
    report = review.impact_report(spec, old, now)
    if a.json:
        print(json.dumps({
            "status": "breaking" if any(r["class"] == impact.BREAKING for r in report)
                      else ("changed" if report else "ok"),
            "hash": now["hash"], "baseline_hash": old.get("hash"),
            "changes": [{"class": r["class"], "kind": r["change"]["kind"],
                         "target": r["change"]["table"] + (f".{r['change']['column']}" if r["change"]["column"] else ""),
                         "reason": r["reason"], "affected": r["affected"]} for r in report],
        }, default=str))
        return 0
    if not report:
        print(f"[dynocel] tidak ada perubahan (hash {now['hash'][:12]})")
        return 0
    print(impact.format_report(report))
    if any(r["class"] == impact.BREAKING for r in report):
        print(f"[dynocel] jalankan: dynocel review propose --spec {a.spec}")
        return 1
    return 0

