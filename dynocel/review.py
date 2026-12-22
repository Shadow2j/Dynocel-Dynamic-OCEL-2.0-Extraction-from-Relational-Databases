"""Perubahan skema -> usulan patch mapping (heuristik) -> verifikasi eksekusi -> review manusia.

  propose  : perubahan skema (`dynocel check`) -> usulan patch spec (heuristik, tanpa LLM)
             -> tiap usulan langsung diverifikasi pada data live.
  approve  : verifikasi ulang pada data terkini; lolos -> patch ditambahkan ke overlay
             `<spec>.approved.yaml` di sebelah spec, versi naik, baseline skema diperbarui.
  reject   : simpan alasan; perubahan yang sama tidak diusulkan lagi.

Spec dasar (tulisan tangan, berkomentar) tidak pernah ditimpa: spec aktif = spec dasar +
patch overlay berurutan (`load_active_spec`). Overlay = registry versi.

CLI, semua keluaran JSON satu baris:
    dynocel review list    --spec app.yaml
    dynocel review propose --spec app.yaml --dotenv .env
    dynocel review approve <id> --spec app.yaml --dotenv .env --reviewer budi
    dynocel review reject  <id> --spec app.yaml --dotenv .env --reviewer budi --reason "..."
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd
import yaml

from . import engine, impact, snapshot, validate_ocel
from .diff import diff


class State:
    """File kerja satu spec: `<root>/<nama spec>/` (baseline, usulan, histori) + overlay patch.
    Mode demo terpisah di `<root>/demo/`: keputusan simulasi tidak boleh menyentuh spec aktif
    dan baseline DB sungguhan."""

    def __init__(self, spec, root="output", demo: bool = False):
        self.spec, self.demo = Path(spec).resolve(), demo
        self.root = Path(root) / "demo" if demo else Path(root)
        self.dir = self.root / self.spec.stem
        self.baseline = self.dir / "baseline_snapshot.json"
        self.proposals = self.dir / "proposals.json"
        self.frames = self.dir / "last_active_frames.pkl"
        self.hub = self.dir / "history.sqlite"
        name = self.spec.stem + ".approved.yaml"
        self.overlay = self.dir / name if demo else self.spec.with_name(name)

    def patches(self) -> List[dict]:
        if not self.overlay.exists():
            return []
        return (yaml.safe_load(self.overlay.read_text(encoding="utf-8")) or {}).get("patches", [])

    def load_proposals(self) -> List[dict]:
        return json.loads(self.proposals.read_text(encoding="utf-8")) if self.proposals.exists() else []

    def save_proposals(self, items: List[dict]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.proposals.write_text(json.dumps(items, indent=1, ensure_ascii=False, default=str), encoding="utf-8")

    def pending_count(self) -> int:
        try:
            return sum(1 for x in self.load_proposals() if x.get("status") == "pending")
        except ValueError:      # file usulan rusak tidak boleh menghalangi ekstraksi
            return 0


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# overlay: spec aktif = spec dasar + patch yang disetujui
# --------------------------------------------------------------------------
def _bump(version: str, level: str) -> str:
    ma, mi, pa = (int(x) for x in version.split("."))
    return f"{ma}.{mi + 1}.0" if level == "minor" else f"{ma}.{mi}.{pa + 1}"


def apply_ops(spec: dict, ops: List[dict]) -> dict:
    s = copy.deepcopy(spec)
    src = s.setdefault("source", {})
    for op in ops:
        if op["op"] == "rename_column":
            src.setdefault("renames", {}).setdefault(op["table"], {})[op["to"]] = op["from"]
        elif op["op"] == "add_table":
            src.setdefault("optional", {})[op["table"]] = op["columns"]   # DB lama/demo tetap jalan
            s["objects"].update(copy.deepcopy(op["objects"]))
            s["events"].update(copy.deepcopy(op["events"]))
            s.setdefault("o2o", []).extend(copy.deepcopy(op["o2o"]))
            if op.get("tenant_filter") and s.get("tenant"):
                s["tenant"]["filters"][op["table"]] = op["tenant_filter"]
        elif op["op"] == "ignore_table":
            s.setdefault("ignore", []).append({"table": op["table"], "reason": op["reason"]})
        else:
            raise engine.SpecError(f"op patch tidak dikenal: {op['op']}")
    errors = engine.check_spec(s)
    if errors:
        raise engine.SpecError("Spec hasil patch tidak valid:\n- " + "\n- ".join(errors))
    return s


def load_active_spec(st: State) -> dict:
    spec = engine.load_spec(st.spec)
    for p in st.patches():
        spec = apply_ops(spec, p["ops"])
        spec["version"] = p["version"]
    return spec


def physical_lineage(lineage: dict, spec: dict, columns: Optional[Dict[str, List[str]]] = None) -> dict:
    """Lineage memakai nama di spec; terjemahkan alias source.renames ke nama kolom fisik DB.
    Dengan `columns` (skema sekarang), alias hanya dipakai bila kolom fisiknya memang ada:
    kolom yang hilang bersama aliasnya tetap terlihat BREAKING."""
    ren = spec.get("source", {}).get("renames", {})
    inv = {t: {logical: phys for phys, logical in m.items()} for t, m in ren.items()}

    def names(t, c):
        phys = inv.get(t, {}).get(c)
        if phys is None:
            return {c}
        if columns is None:
            return {phys}
        have = columns.get(t, [])
        return {c} if c in have else {phys} if phys in have else {c, phys}

    return {rule: {t: sorted(set().union(*(names(t, c) for c in cols))) for t, cols in tabs.items()}
            for rule, tabs in lineage.items()}


_FILTER_RE = re.compile(r"(?:\w+\.)?\b(\w+)(?:\s*,\s*[^()]*\))?\s*(?:=|<>|!=|(?:NOT\s+)?IN\s*\()\s*'"
                        r"|\bCASE\s+(?:\w+\.)?(\w+)\s+WHEN\s+'", re.I)


def filter_watch(spec: dict, columns: Dict[str, List[str]]) -> Dict[str, set]:
    """{tabel: {kolom}} yang dibandingkan dengan literal teks di aturan (`status = 'Cancelled'`).
    Hanya di kolom ini nilai baru bisa membuat event hilang; kode dokumen tidak ikut."""
    lineage, _ = engine.spec_lineage(spec, columns)
    sql = dict(engine.iter_rules(spec))
    picked = {}
    for rule, tabs in lineage.items():
        names = {a or b for a, b in _FILTER_RE.findall(sql[rule])}
        picked[rule] = {t: [c for c in cols if c in names] for t, cols in tabs.items()}
    return snapshot.watched_columns(physical_lineage(picked, spec, columns))


def impact_report(spec: dict, old: dict, now: dict) -> List[dict]:
    """Klasifikasi perubahan baseline -> skema sekarang. Lineage dari gabungan kolom keduanya,
    jadi tidak butuh data demo dan tetap jalan saat kolom yang dibaca aturan sudah hilang."""
    cols = {t: list(v["columns"]) for t, v in old["tables"].items()}
    now_cols = {t: list(v["columns"]) for t, v in now["tables"].items()}
    for t, cs in now_cols.items():
        cols[t] = cols.get(t, []) + [c for c in cs if c not in cols.get(t, [])]
    lineage, broken = engine.spec_lineage(spec, cols)
    for rule, e in broken.items():
        print(f"PERHATIAN: aturan {rule} tidak bisa dijalankan pada skema ini: {e}", file=sys.stderr)
    return impact.classify(diff(old, now), physical_lineage(lineage, spec, now_cols), spec, now)


# --------------------------------------------------------------------------
# heuristik pengusul
# --------------------------------------------------------------------------
_OID_RE = re.compile(r"oid\('(\w+)',\s*(?:\w+\.)?\w+\)\s+AS\s+oid", re.I)
_FROM_RE = re.compile(r"\bFROM\s+(\w+)", re.I)


def table_objects(spec: dict) -> Dict[str, tuple]:
    """tabel sumber -> (tipe objek, prefix oid), dari SQL objek (cabang pertama UNION)."""
    out = {}
    for name, o in spec["objects"].items():
        m, f = _OID_RE.search(o["sql"]), _FROM_RE.search(o["sql"])
        if m and f and f.group(1) not in out:
            out[f.group(1)] = (name, m.group(1))
    return out


def _singular_title(table: str) -> str:
    words = table.split("__")[-1].split("_")     # buang namespace multi-DB (<alias>__)
    if words[-1].endswith("s") and not words[-1].endswith("ss"):
        words[-1] = words[-1][:-1]
    return " ".join(w.capitalize() for w in words)


def propose_rename(ch: dict, snap: dict) -> List[dict]:
    t, old = ch["table"], ch["column"]
    out = []
    for cand in ch["detail"]["candidates"]:
        out.append({
            "title": f"Petakan kolom baru {t}.{cand} sebagai '{old}'",
            "level": "patch",
            "rationale": (f"Kolom {t}.{old} hilang dan {t}.{cand} muncul dengan tipe sama "
                          f"({ch['detail']['type']}); kemungkinan rename. Patch menambah alias "
                          f"source.renames sehingga semua aturan tetap membaca '{old}' tanpa "
                          f"mengubah SQL. Regresi harus identik bila kandidat benar."),
            "ops": [{"op": "rename_column", "table": t, "from": old, "to": cand}],
        })
    return out


def propose_table(ch: dict, snap: dict, spec: dict) -> List[dict]:
    t, d = ch["table"], ch["detail"]
    tbl = snap["tables"][t]
    known = table_objects(spec)
    title = _singular_title(t)
    otype = title.replace(" ", "")
    if otype in spec["objects"]:
        otype += "Record"
    pk = tbl["primary_key"]
    ts = "created_at" if "created_at" in d["time_columns"] else d["time_columns"][0]
    fks = [(f["columns"][0], f["ref_table"]) for f in tbl["foreign_keys"] if len(f["columns"]) == 1]
    fk_cols = {c for c, _ in fks}
    attrs = [c for c in tbl["columns"] if c not in pk and c not in fk_cols and c not in d["time_columns"]]
    ignore = {"title": f"Abaikan tabel {t} (bukan bagian proses)", "level": "patch",
              "rationale": "Tambahkan ke `ignore` bila tabel ini lookup/audit, bukan objek proses.",
              "ops": [{"op": "ignore_table", "table": t, "reason": "disetujui reviewer: bukan objek proses"}]}
    if len(pk) != 1:
        return [ignore]       # heuristik hanya untuk PK satu kolom (id / pkid)
    pkc = pk[0]

    sel_obj = ", ".join([f"oid('{t}', {pkc}) AS oid"] + attrs)
    e2o = [{"column": "subject_obj", "type": otype, "qualifier": "subject"}]
    ev_cols = [f"oid('e_{t}_create', {pkc}) AS eid", f"{ts} AS time", f"oid('{t}', {pkc}) AS subject_obj"]
    o2o, notes = [], []
    for col, ref in fks:
        if ref in known:
            rtype, prefix = known[ref]
            ev_cols.append(f"oid('{prefix}', {col}) AS {col}_obj")
            e2o.append({"column": f"{col}_obj", "type": rtype, "qualifier": "of"})
            o2o.append({"source": otype, "target": rtype, "qualifier": "belongs to",
                        "sql": f"SELECT oid('{t}', {pkc}) AS src, oid('{prefix}', {col}) AS tgt "
                               f"FROM {t} WHERE {col} IS NOT NULL"})
        else:
            notes.append(f"FK {col} -> {ref} tidak punya tipe objek di spec, dilewati")
    # isolasi tenant: ikut FK ke tabel yang sudah difilter (dijalankan setelahnya, urutan dict)
    tfilters = (spec.get("tenant") or {}).get("filters", {})
    ref_pk = lambda r: (snap["tables"].get(r, {}).get("primary_key") or ["id"])[0]  # noqa: E731
    tenant_filter = next((f"{col} IN (SELECT {ref_pk(ref)} FROM {ref})" for col, ref in fks if ref in tfilters), None)
    param = (spec.get("tenant") or {}).get("param")
    if param in tbl["columns"]:
        tenant_filter = f"{param} = :tenant"
    if tenant_filter is None and tfilters:
        notes.append("tidak ada jalur ke tenant: tabel tidak difilter per tenant")
    event = f"{title} Created"
    add = {
        "title": f"Tambah tipe objek {otype} + event '{event}' dari tabel {t}",
        "level": "minor",
        "rationale": (f"Tabel baru {t} punya PK id dan kolom waktu {ts}: kandidat tipe objek "
                      f"dengan event pembuatan. FK ke tabel yang sudah dipetakan menjadi E2O "
                      f"'of' dan O2O 'belongs to'." + (" " + "; ".join(notes) if notes else "")),
        "ops": [{"op": "add_table", "table": t, "columns": list(tbl["columns"]),
                 "objects": {otype: {"rationale": f"diusulkan otomatis dari tabel {t}",
                                     "sql": f"SELECT {sel_obj} FROM {t}"}},
                 "events": {event: {"rationale": f"diusulkan otomatis: {t}.{ts} sebagai waktu pembuatan",
                                    "sql": f"SELECT {', '.join(ev_cols)} FROM {t}",
                                    "attributes": [], "e2o": e2o}},
                 "o2o": o2o, "tenant_filter": tenant_filter}],
    }
    return [add, ignore]


def _key(change: dict) -> str:
    return f"{change['kind']}:{change['table']}.{change['column'] or ''}"


def make_proposals(report: List[dict], snap: dict, spec: dict) -> List[dict]:
    out = []
    for r in report:
        ch = r["change"]
        if ch["kind"] == "POSSIBLE_RENAME" and r["class"] == impact.BREAKING:
            props = propose_rename(ch, snap)
        elif ch["kind"] == "TABLE_ADDED" and r["class"] == impact.PELUANG and not r["ignored"]:
            props = propose_table(ch, snap, spec)
        else:
            continue
        for p in props:
            p.update(change_key=_key(ch), change_class=r["class"], change_reason=r["reason"])
            p["id"] = hashlib.sha1(json.dumps(p["ops"], sort_keys=True).encode()).hexdigest()[:10]
            out.append(p)
    return out


def unhandled(report: List[dict]) -> List[dict]:
    """BREAKING yang tidak bisa diusulkan otomatis (mis. kolom hilang tanpa kandidat rename)."""
    renamed = {(r["change"]["table"], r["change"]["column"]) for r in report
               if r["change"]["kind"] == "POSSIBLE_RENAME"}
    return [{"key": _key(r["change"]), "reason": r["reason"], "affected": r["affected"]}
            for r in report if r["class"] == impact.BREAKING
            and r["change"]["kind"] != "POSSIBLE_RENAME"
            and (r["change"]["table"], r["change"]["column"]) not in renamed]


# --------------------------------------------------------------------------
# verifikasi berbasis eksekusi
# --------------------------------------------------------------------------
_TYPE_COL = {"events": "ocel:activity", "relations": "ocel:activity",
             "objects": "ocel:type", "object_changes": "ocel:type"}


def _canon(df) -> List[str]:
    return sorted(df.astype(str).to_csv(index=False, header=False).splitlines())


def verify(old_spec: dict, new_spec: dict, data, last_frames=None) -> dict:
    """`last_frames`: pembanding regresi saat spec lama tidak bisa jalan di skema baru."""
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    try:
        old = engine.extract(old_spec, data)
    except engine.SpecError:
        old = None          # spec lama memang rusak di skema ini (BREAKING): regresi pakai log aktif terakhir
    try:
        new = engine.extract(new_spec, data)
        add("SQL dapat dijalankan", True, f"{len(new_spec['events'])} event, {len(new_spec['objects'])} tipe objek")
    except Exception as e:  # SpecError / sqlite error
        add("SQL dapat dijalankan", False, str(e)[:500])
        return {"ok": False, "checks": checks, "counts": {}}

    try:
        stats = validate_ocel.validate_or_raise(new.frames)
        add("Struktur OCEL 2.0 valid", True, json.dumps(stats))
    except Exception as e:
        add("Struktur OCEL 2.0 valid", False, str(e)[:500])

    ref = old.frames if old is not None else last_frames
    if ref is None:
        add("Regresi: tipe lama tidak berubah", False,
            "tidak ada pembanding: spec lama gagal dan `dynocel check --save` belum dijalankan sebelum skema diubah.")
    else:
        diffs = []
        for f, col in _TYPE_COL.items():
            o, n = ref[f], new.frames[f]
            n = n[n[col].isin(set(o[col]))][[c for c in o.columns if c in n.columns]]
            o = o[[c for c in o.columns if c in n.columns]]
            if _canon(o) != _canon(n):
                diffs.append(f"{f}: {len(o)} baris lama vs {len(n)} baris baru berbeda isi")
        old_oids = set(ref["objects"]["ocel:oid"])
        n = new.frames["o2o"]
        n = n[n["ocel:oid"].isin(old_oids) & n["ocel:oid_2"].isin(old_oids)]
        if _canon(ref["o2o"]) != _canon(n):
            diffs.append("o2o berbeda")
        add("Regresi: tipe lama tidak berubah", not diffs, "; ".join(diffs) or "identik")

    ev, ob = new.frames["events"], new.frames["objects"]
    ref_ev = set(ref["events"]["ocel:activity"]) if ref is not None else set()
    ref_ob = set(ref["objects"]["ocel:type"]) if ref is not None else set()
    counts = {"events": len(ev), "objects": len(ob),
              "new_event_types": ev[~ev["ocel:activity"].isin(ref_ev)]["ocel:activity"].value_counts().to_dict(),
              "new_object_types": ob[~ob["ocel:type"].isin(ref_ob)]["ocel:type"].value_counts().to_dict()}
    return {"ok": all(c["ok"] for c in checks), "checks": checks, "counts": counts}


def last_active_frames(st: State):
    """Log OCEL (semua tenant) dari `check --save` atau persetujuan terakhir."""
    return pd.read_pickle(st.frames) if st.frames.exists() else None


def save_active_frames(st: State, spec: dict, data) -> None:
    try:
        frames = engine.extract(spec, data).frames
    except engine.SpecError:
        return            # spec aktif sudah rusak di skema ini: pertahankan pembanding lama
    st.dir.mkdir(parents=True, exist_ok=True)
    pd.to_pickle(frames, st.frames)


# --------------------------------------------------------------------------
# perintah
# --------------------------------------------------------------------------
def open_source(spec: dict, dotenv=None, demo: bool = False):
    """(muat_data, ambil_snapshot) untuk DB live atau mode --demo."""
    if demo:
        def _snap():
            data = engine.load_demo(spec)
            watch = filter_watch(spec, {t: list(df.columns) for t, df in data.items() if df is not None})
            return snapshot.from_frames(data, watch)

        return (lambda: engine.load_demo(spec), _snap)
    urls = engine.database_urls(spec, dotenv)
    schema = engine.source_schema(spec)

    def _snap_db():
        cols = engine.namespaced({a: snapshot.columns_postgres(u, schema) for a, u in urls.items()})
        return snapshot.from_postgres_multi(urls, filter_watch(spec, cols), schema)

    return (lambda: engine.load_postgres_multi(spec, dotenv), _snap_db)


def _maybe_rebaseline(st: State, items: List[dict], take_snapshot) -> bool:
    """Baseline skema hanya maju bila tidak ada usulan pending: perubahan yang belum
    diputuskan tidak boleh 'tertelan' baseline dan hilang dari deteksi."""
    if any(x["status"] == "pending" for x in items):
        return False
    st.baseline.write_text(json.dumps(take_snapshot(), indent=1, default=str), encoding="utf-8")
    return True


def cmd_list(st: State) -> dict:
    return {"version": load_active_spec(st)["version"], "proposals": st.load_proposals(),
            "history": [{k: p[k] for k in ("version", "title", "reviewer", "approved_at")} for p in st.patches()]}


def cmd_propose(st: State, dotenv=None) -> dict:
    spec = load_active_spec(st)
    load_data, take_snapshot = open_source(spec, dotenv, st.demo)
    now = take_snapshot()
    if not st.baseline.exists():
        return {"error": "Belum ada baseline skema. Simpan baseline dulu."}
    old = json.loads(st.baseline.read_text(encoding="utf-8"))
    data = load_data()
    report = impact_report(spec, old, now)

    last = last_active_frames(st)
    items = st.load_proposals()
    by_id = {p["id"]: p for p in items}
    fresh = set()
    rejected_keys = {p["change_key"] for p in items if p["status"] == "rejected"}
    active_changes = {p.get("change") for p in st.patches()}   # keputusan yang masih berlaku
    for p in make_proposals(report, now, spec):
        prev = by_id.get(p["id"])
        if prev is not None and prev["status"] != "pending":
            # Persetujuan lama hanya berlaku selama patch-nya masih ada di overlay.
            # Entri overlay dihapus (rollback) -> perubahan itu boleh diusulkan lagi.
            if prev["status"] != "approved" or prev.get("change_key") in active_changes:
                continue
            for k in ("reviewer", "decided_at", "version", "reason"):
                prev.pop(k, None)
        p["status"] = "pending"
        p["created_at"] = _now()
        p["previously_rejected"] = p["change_key"] in rejected_keys
        p["patch_yaml"] = yaml.safe_dump(p["ops"], sort_keys=False, allow_unicode=True)
        p["verification"] = verify(spec, apply_ops(spec, p["ops"]), data, last)
        by_id[p["id"]] = p
        fresh.add(p["id"])
    for p in by_id.values():       # pending lama: verifikasi ulang terhadap spec aktif terkini
        if p["status"] == "pending" and p["id"] not in fresh:
            try:
                p["verification"] = verify(spec, apply_ops(spec, p["ops"]), data, last)
            except engine.SpecError as e:
                p["verification"] = {"ok": False, "counts": {},
                                     "checks": [{"name": "Patch dapat diterapkan", "ok": False, "detail": str(e)}]}
    st.save_proposals(list(by_id.values()))
    return {"version": spec["version"], "proposals": list(by_id.values()), "unhandled": unhandled(report)}


def cmd_approve(st: State, pid: str, reviewer: str, dotenv=None) -> dict:
    items = st.load_proposals()
    p = next((x for x in items if x["id"] == pid), None)
    if p is None or p["status"] != "pending":
        return {"error": "Usulan tidak ditemukan / sudah diputuskan"}
    spec = load_active_spec(st)
    load_data, take_snapshot = open_source(spec, dotenv, st.demo)
    data = load_data()
    new_spec = apply_ops(spec, p["ops"])
    v = verify(spec, new_spec, data, last_active_frames(st))   # verifikasi ulang pada data terkini
    p["verification"] = v
    if not v["ok"]:
        st.save_proposals(items)
        return {"error": "Verifikasi ulang gagal; usulan tidak diterapkan.", "proposal": p}

    version = _bump(spec["version"], p["level"])
    patches = st.patches() + [{
        "version": version, "title": p["title"], "rationale": p["rationale"],
        "change": p["change_key"], "reviewer": reviewer, "approved_at": _now(), "ops": p["ops"]}]
    st.overlay.write_text("# Patch mapping yang DISETUJUI reviewer (dikelola `dynocel review`).\n"
                  f"# Spec aktif = {st.spec.name} + patch di bawah, berurutan. Hapus entri untuk rollback.\n"
                  + yaml.safe_dump({"patches": patches}, sort_keys=False, allow_unicode=True), encoding="utf-8")
    p.update(status="approved", reviewer=reviewer, decided_at=_now(), version=version)
    for x in items:       # usulan alternatif untuk perubahan yang sama gugur
        if x["status"] == "pending" and x["change_key"] == p["change_key"]:
            x.update(status="superseded", decided_at=_now(), reason=f"digantikan {pid}")
    st.save_proposals(items)
    save_active_frames(st, new_spec, data)
    rebased = _maybe_rebaseline(st, items, take_snapshot)
    return {"ok": True, "version": version, "proposal": p, "baseline_updated": rebased}


def cmd_reject(st: State, pid: str, reviewer: str, reason: str, dotenv=None) -> dict:
    if not reason:
        return {"error": "Alasan penolakan wajib diisi"}
    items = st.load_proposals()
    p = next((x for x in items if x["id"] == pid), None)
    if p is None or p["status"] != "pending":
        return {"error": "Usulan tidak ditemukan / sudah diputuskan"}
    p.update(status="rejected", reviewer=reviewer, reason=reason, decided_at=_now())
    st.save_proposals(items)
    rebased = False
    if not any(x["status"] == "pending" for x in items):
        rebased = _maybe_rebaseline(st, items, open_source(load_active_spec(st), dotenv, st.demo)[1])
    return {"ok": True, "proposal": p, "baseline_updated": rebased}


def add_source_args(ap: argparse.ArgumentParser) -> None:
    """Argumen yang sama untuk run, check, dan review."""
    ap.add_argument("--spec", required=True, help="spec mapping YAML")
    ap.add_argument("--dotenv", help="file .env berisi URL database")
    ap.add_argument("--demo", action="store_true",
                    help="data dari source.demo, bukan PostgreSQL; state terpisah di <state>/demo/")
    ap.add_argument("--state", default="output", help="folder baseline, usulan, histori, dan log (default ./output)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dynocel review", description="Usulan patch mapping + review manusia")
    ap.add_argument("action", choices=["list", "propose", "approve", "reject"])
    ap.add_argument("id", nargs="?")
    add_source_args(ap)
    ap.add_argument("--reviewer", default="unknown")
    ap.add_argument("--reason", default="")
    a = ap.parse_args(argv)
    if a.action in ("approve", "reject") and not a.id:
        ap.error(f"{a.action} butuh <id> usulan (lihat `dynocel review list`)")
    st = State(a.spec, a.state, a.demo)
    if a.action == "list":
        res = cmd_list(st)
    elif a.action == "propose":
        res = cmd_propose(st, a.dotenv)
    elif a.action == "approve":
        res = cmd_approve(st, a.id, a.reviewer, a.dotenv)
    else:
        res = cmd_reject(st, a.id, a.reviewer, a.reason, a.dotenv)
    print(json.dumps(res, ensure_ascii=False, default=str))
    return 0

