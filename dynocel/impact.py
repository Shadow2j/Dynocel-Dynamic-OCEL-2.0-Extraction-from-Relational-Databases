"""Analisis dampak: perubahan skema + lineage spec -> kelas dampak per perubahan.

Kelas:
  BREAKING  aturan spec membaca tabel/kolom yang hilang, berganti tipe, atau di-rename
  PELUANG   struktur baru yang belum dipakai: tabel ber-PK + kolom waktu, FK baru,
            kolom waktu baru (tabel ada di `ignore` tetap PELUANG, diberi tanda
            `ignored` -- keputusan lama manusia ditampilkan ulang, bukan dibisukan)
  DRIFT     nilai baru pada kolom yang dibaca spec
  NETRAL    selain itu

Input `lineage` = `Result.lineage` dari engine (rule -> {tabel: [kolom]}). Untuk
perubahan "baru" (ADDED), `affected` berisi aturan spec yang SUDAH membaca elemen itu
(spec lebih maju dari skema, mis. kolom opsional); itu informasi, bukan penentu kelas.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from .snapshot import TIME_TYPES

BREAKING, PELUANG, DRIFT, NETRAL = "BREAKING", "PELUANG", "DRIFT", "NETRAL"
MIN_TS_VARIATION = 0.01       # variasi timestamp < 1% baris bukan sumber event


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
        cls, why, human = NETRAL, "tidak dibaca spec / atribut biasa", False

        if k in ("TABLE_DROPPED", "COLUMN_DROPPED", "COLUMN_TYPE_CHANGED", "POSSIBLE_RENAME"):
            if affected:
                cls, why = BREAKING, f"{len(affected)} aturan spec membaca elemen ini"
                if c in optional.get(t, []) or (c is None and t in optional):
                    why += " (opsional di spec: engine menambal NULL -> fallback sintetis, tanpa error)"
            human = k == "POSSIBLE_RENAME"       # tidak bisa dipastikan dari katalog
            if human:
                why += f"; kandidat nama baru: {', '.join(d['candidates'])}"
        elif k == "TABLE_ADDED":
            if d["primary_key"] and d["time_columns"]:
                cls, why = PELUANG, f"tabel ber-PK dengan kolom waktu ({', '.join(d['time_columns'])})"
        elif k == "COLUMN_ADDED":
            if d["type"] in TIME_TYPES:
                cls, why = PELUANG, "kolom waktu baru"
                if ts_var.get(f"{t}.{c}", 1.0) < MIN_TS_VARIATION:
                    cls, why = NETRAL, "kolom waktu bervariasi < 1% baris: bukan sumber event"
            elif (t, c) in fk_cols:
                cls, why = PELUANG, "kolom FK baru"
        elif k == "FK_ADDED":
            cls, why = PELUANG, f"relasi baru ke {d['ref_table']}"
        elif k == "CHECK_CHANGED" and d["added"] and affected:
            cls, why = DRIFT, f"nilai enum baru: {', '.join(d['added'])}"
        elif k == "VALUE_DRIFT":
            if affected:
                cls, why = DRIFT, f"nilai baru di data: {', '.join(d['new_values'])}"
        if t in ignored and cls != NETRAL:
            why += "; tabel ada di `ignore` spec (keputusan manusia sebelumnya, tinjau ulang)"
        out.append({"change": ch, "class": cls, "reason": why, "affected": affected,
                    "ignored": t in ignored, "needs_human": human})
    return out


def format_report(impacts: List[dict]) -> str:
    lines = []
    for i in impacts:
        ch = i["change"]
        target = ch["table"] + (f".{ch['column']}" if ch["column"] else "")
        extra = f"  -> {', '.join(i['affected'])}" if i["class"] == BREAKING else ""
        lines.append(f"{i['class']:9} {ch['kind']:20} {target:36} {i['reason']}{extra}")
    return "\n".join(lines)
