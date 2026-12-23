"""Schema change -> proposed mapping patch (heuristic) -> verification by execution -> human review.

  propose  : schema changes (`dynocel check`) -> proposed spec patches (heuristic, no LLM)
             -> each proposal is verified on the current data right away.
  approve  : verify again on the latest data; if it passes, the patch is appended to the overlay
             `<spec>.approved.yaml` next to the spec, the version goes up and the schema
             baseline is updated.
  reject   : store the reason; the same patch is not proposed again.

The base spec (hand-written, commented) is never overwritten: active spec = base spec + overlay
patches in order (`load_active_spec`). The overlay is the version registry.

CLI, output is one line of JSON (`--text` for people):
    dynocel review list    --spec app.yaml
    dynocel review propose --spec app.yaml --dotenv .env
    dynocel review approve <id> --spec app.yaml --dotenv .env --reviewer alice
    dynocel review reject  <id> --spec app.yaml --dotenv .env --reviewer alice --reason "..."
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

from . import activities, engine, impact, snapshot, validate_ocel
from .diff import diff


class State:
    """Work files of one spec: `<root>/<spec name>/` (baseline, proposals, history) + patch overlay.
    Demo mode is kept apart in `<root>/demo/`: simulated decisions must not touch the active
    spec or the baseline of a real DB."""

    def __init__(self, spec, root="output", demo: bool = False):
        self.spec, self.demo = Path(spec).resolve(), demo
        self.root = Path(root) / "demo" if demo else Path(root)
        self.dir = self.root / self.spec.stem
        self.baseline = self.dir / "baseline_snapshot.json"
        self.proposals = self.dir / "proposals.json"
        self.frames = self.dir / "last_active_frames.pkl"
        self.hub = self.dir / "history.sqlite"
        self.activities = self.dir / "activities.sqlite"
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
        except ValueError:      # a corrupt proposals file must not block extraction
            return 0


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# overlay: active spec = base spec + approved patches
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
            src.setdefault("optional", {})[op["table"]] = op["columns"]   # older DBs and demo data keep working
            s["objects"].update(copy.deepcopy(op["objects"]))
            s["events"].update(copy.deepcopy(op["events"]))
            s.setdefault("o2o", []).extend(copy.deepcopy(op["o2o"]))
            if op.get("tenant_filter") and s.get("tenant"):
                s["tenant"]["filters"][op["table"]] = op["tenant_filter"]
        elif op["op"] == "ignore_table":
            s.setdefault("ignore", []).append({"table": op["table"], "reason": op["reason"]})
        else:
            raise engine.SpecError(f"unknown patch op: {op['op']}")
    errors = engine.check_spec(s)
    if errors:
        raise engine.SpecError("The patched spec is invalid:\n- " + "\n- ".join(errors))
    return s


def load_active_spec(st: State) -> dict:
    spec = engine.load_spec(st.spec)
    for p in st.patches():
        spec = apply_ops(spec, p["ops"])
        spec["version"] = p["version"]
    return spec


def physical_lineage(lineage: dict, spec: dict, columns: Optional[Dict[str, List[str]]] = None) -> dict:
    """Lineage uses the names in the spec; translate source.renames aliases to physical DB columns.
    With `columns` (the current schema), an alias is used only when its physical column exists:
    a column that disappears together with its alias still shows up as BREAKING."""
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
    """{table: {columns}} that rules compare with text literals (`status = 'Cancelled'`).
    Only there can a new value make events go missing; document codes are left out."""
    lineage, _ = engine.spec_lineage(spec, columns)
    sql = dict(engine.iter_rules(spec))
    picked = {}
    for rule, tabs in lineage.items():
        names = {a or b for a, b in _FILTER_RE.findall(sql[rule])}
        picked[rule] = {t: [c for c in cols if c in names] for t, cols in tabs.items()}
    return snapshot.watched_columns(physical_lineage(picked, spec, columns))


def impact_report(spec: dict, old: dict, now: dict) -> List[dict]:
    """Classify the changes from baseline to current schema. Lineage comes from the union of both
    column sets, so it needs no demo data and still works after a column the rules read is gone."""
    cols = {t: list(v["columns"]) for t, v in old["tables"].items()}
    now_cols = {t: list(v["columns"]) for t, v in now["tables"].items()}
    for t, cs in now_cols.items():
        cols[t] = cols.get(t, []) + [c for c in cs if c not in cols.get(t, [])]
    lineage, broken = engine.spec_lineage(spec, cols)
    for rule, e in broken.items():
        print(f"WARNING: rule {rule} cannot run on this schema: {e}", file=sys.stderr)
    return impact.classify(diff(old, now), physical_lineage(lineage, spec, now_cols), spec, now)


# --------------------------------------------------------------------------
# proposal heuristics
# --------------------------------------------------------------------------
_OID_RE = re.compile(r"oid\('(\w+)',\s*(?:\w+\.)?\w+\)\s+AS\s+oid", re.I)
_FROM_RE = re.compile(r"\bFROM\s+(\w+)", re.I)


def table_objects(spec: dict) -> Dict[str, tuple]:
    """source table -> (object type, oid prefix), from the object SQL (first UNION branch)."""
    out = {}
    for name, o in spec["objects"].items():
        m, f = _OID_RE.search(o["sql"]), _FROM_RE.search(o["sql"])
        table = f and f.group(1).removesuffix(engine.HIST)     # foreign keys name the base table
        if m and f and table not in out:
            out[table] = (name, m.group(1))
    return out


def _singular_title(table: str) -> str:
    words = table.split("__")[-1].split("_")     # drop the multi-DB namespace (<alias>__)
    if words[-1].endswith("s") and not words[-1].endswith("ss"):
        words[-1] = words[-1][:-1]
    return " ".join(w.capitalize() for w in words)


def propose_rename(ch: dict, snap: dict) -> List[dict]:
    t, old = ch["table"], ch["column"]
    out = []
    for cand in ch["detail"]["candidates"]:
        out.append({
            "title": f"Map new column {t}.{cand} as '{old}'",
            "level": "patch",
            "rationale": (f"Column {t}.{old} is gone and {t}.{cand} appeared with the same type "
                          f"({ch['detail']['type']}); probably a rename. The patch adds a "
                          f"source.renames alias, so every rule keeps reading '{old}' without "
                          f"changing any SQL. The regression check must be identical if the candidate is right."),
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
    ignore = {"title": f"Ignore table {t} (not part of the process)", "level": "patch",
              "rationale": "Add it to `ignore` when the table is a lookup/audit table, not a process object.",
              "ops": [{"op": "ignore_table", "table": t, "reason": "approved by reviewer: not a process object"}]}
    if len(pk) != 1:
        return [ignore]       # the heuristic only handles single-column PKs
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
            notes.append(f"FK {col} -> {ref} has no object type in the spec, skipped")
    # tenant isolation: follow an FK to a table that is already filtered (runs later, dict order)
    tfilters = (spec.get("tenant") or {}).get("filters", {})
    ref_pk = lambda r: (snap["tables"].get(r, {}).get("primary_key") or ["id"])[0]  # noqa: E731
    tenant_filter = next((f"{col} IN (SELECT {ref_pk(ref)} FROM {ref})" for col, ref in fks if ref in tfilters), None)
    param = (spec.get("tenant") or {}).get("param")
    if param in tbl["columns"]:
        tenant_filter = f"{param} = :tenant"
    if tenant_filter is None and tfilters:
        notes.append("no path to the tenant: the table is not filtered per tenant")
    event = f"{title} Created"
    add = {
        "title": f"Add object type {otype} + event '{event}' from table {t}",
        "level": "minor",
        "rationale": (f"New table {t} has PK {pkc} and time column {ts}: a candidate object type "
                      f"with a creation event. FKs to mapped tables become E2O "
                      f"'of' and O2O 'belongs to'." + (" " + "; ".join(notes) if notes else "")),
        "ops": [{"op": "add_table", "table": t, "columns": list(tbl["columns"]),
                 "objects": {otype: {"rationale": f"proposed automatically from table {t}",
                                     "sql": f"SELECT {sel_obj} FROM {t}"}},
                 "events": {event: {"rationale": f"proposed automatically: {t}.{ts} as the creation time",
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
        elif ch["kind"] == "TABLE_ADDED" and r["class"] == impact.OPPORTUNITY and not r["ignored"]:
            props = propose_table(ch, snap, spec)
        else:
            continue
        for p in props:
            p.update(change_key=_key(ch), change_class=r["class"], change_reason=r["reason"])
            p["id"] = hashlib.sha1(json.dumps(p["ops"], sort_keys=True).encode()).hexdigest()[:10]
            out.append(p)
    return out


def unhandled(report: List[dict]) -> List[dict]:
    """BREAKING changes without an automatic proposal (e.g. a dropped column with no rename candidate)."""
    renamed = {(r["change"]["table"], r["change"]["column"]) for r in report
               if r["change"]["kind"] == "POSSIBLE_RENAME"}
    return [{"key": _key(r["change"]), "reason": r["reason"], "affected": r["affected"]}
            for r in report if r["class"] == impact.BREAKING
            and r["change"]["kind"] != "POSSIBLE_RENAME"
            and (r["change"]["table"], r["change"]["column"]) not in renamed]


# --------------------------------------------------------------------------
# verification by execution
# --------------------------------------------------------------------------
_TYPE_COL = {"events": "ocel:activity", "relations": "ocel:activity",
             "objects": "ocel:type", "object_changes": "ocel:type"}


def _canon(df) -> List[str]:
    return sorted(df.astype(str).to_csv(index=False, header=False).splitlines())


def verify(old_spec: dict, new_spec: dict, data, last_frames=None) -> dict:
    """`last_frames`: regression reference when the old spec cannot run on the new schema."""
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    try:
        old = engine.extract(old_spec, data)
    except engine.SpecError:
        old = None          # the old spec is broken on this schema (BREAKING): compare with the last active log
    try:
        new = engine.extract(new_spec, data)
        add("SQL can run", True, f"{len(new_spec['events'])} events, {len(new_spec['objects'])} object types")
    except Exception as e:  # SpecError / sqlite error
        add("SQL can run", False, str(e)[:500])
        return {"ok": False, "checks": checks, "counts": {}}

    try:
        stats = validate_ocel.validate_or_raise(new.frames)
        add("Valid OCEL 2.0 structure", True, json.dumps(stats))
    except Exception as e:
        add("Valid OCEL 2.0 structure", False, str(e)[:500])

    ref = old.frames if old is not None else last_frames
    if ref is None:
        add("Regression: existing types unchanged", False,
            "no reference: the old spec fails and `dynocel check --save` was not run before the schema changed.")
    else:
        diffs = []
        for f, col in _TYPE_COL.items():
            o, n = ref[f], new.frames[f]
            n = n[n[col].isin(set(o[col]))][[c for c in o.columns if c in n.columns]]
            o = o[[c for c in o.columns if c in n.columns]]
            if _canon(o) != _canon(n):
                diffs.append(f"{f}: {len(o)} old rows vs {len(n)} new rows differ")
        old_oids = set(ref["objects"]["ocel:oid"])
        n = new.frames["o2o"]
        n = n[n["ocel:oid"].isin(old_oids) & n["ocel:oid_2"].isin(old_oids)]
        if _canon(ref["o2o"]) != _canon(n):
            diffs.append("o2o differs")
        add("Regression: existing types unchanged", not diffs, "; ".join(diffs) or "identical")

    ev, ob = new.frames["events"], new.frames["objects"]
    ref_ev = set(ref["events"]["ocel:activity"]) if ref is not None else set()
    ref_ob = set(ref["objects"]["ocel:type"]) if ref is not None else set()
    counts = {"events": len(ev), "objects": len(ob),
              "new_event_types": ev[~ev["ocel:activity"].isin(ref_ev)]["ocel:activity"].value_counts().to_dict(),
              "new_object_types": ob[~ob["ocel:type"].isin(ref_ob)]["ocel:type"].value_counts().to_dict()}
    return {"ok": all(c["ok"] for c in checks), "checks": checks, "counts": counts}


def last_active_frames(st: State):
    """OCEL log (all tenants) from the last `check --save` or approval."""
    return pd.read_pickle(st.frames) if st.frames.exists() else None


def save_active_frames(st: State, spec: dict, data) -> None:
    try:
        frames = engine.extract(spec, data).frames
    except engine.SpecError:
        return            # the active spec is already broken on this schema: keep the old reference
    st.dir.mkdir(parents=True, exist_ok=True)
    pd.to_pickle(frames, st.frames)


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def open_source(spec: dict, st: State, dotenv=None):
    """(load_data, take_snapshot) for a live DB, received activities or --demo."""
    types = spec.get("source", {}).get("activities")
    if st.demo or types:
        def _load():
            return engine.load_demo(spec) if st.demo else activities.load(types, st.activities)

        def _snap():
            data = _load()
            watch = filter_watch(spec, {t: list(df.columns) for t, df in data.items() if df is not None})
            return snapshot.from_frames(data, watch)

        return (_load, _snap)
    urls = engine.database_urls(spec, dotenv)
    schema = engine.source_schema(spec)

    def _snap_db():
        cols = engine.namespaced({a: snapshot.columns_postgres(u, schema) for a, u in urls.items()})
        return snapshot.from_postgres_multi(urls, filter_watch(spec, cols), schema)

    return (lambda: engine.load_postgres_multi(spec, dotenv), _snap_db)


def _maybe_rebaseline(st: State, items: List[dict], take_snapshot) -> bool:
    """The schema baseline only advances when no proposal is pending: an undecided change
    must not be absorbed by the baseline and vanish from detection."""
    if any(x["status"] == "pending" for x in items):
        return False
    st.baseline.write_text(json.dumps(take_snapshot(), indent=1, default=str), encoding="utf-8")
    return True


def cmd_list(st: State) -> dict:
    return {"version": load_active_spec(st)["version"], "proposals": st.load_proposals(),
            "history": [{k: p[k] for k in ("version", "title", "reviewer", "approved_at")} for p in st.patches()]}


def cmd_propose(st: State, dotenv=None) -> dict:
    spec = load_active_spec(st)
    load_data, take_snapshot = open_source(spec, st, dotenv)
    now = take_snapshot()
    if not st.baseline.exists():
        return {"error": "No schema baseline yet. Save a baseline first."}
    old = json.loads(st.baseline.read_text(encoding="utf-8"))
    data = load_data()
    report = impact_report(spec, old, now)

    last = last_active_frames(st)
    items = st.load_proposals()
    by_id = {p["id"]: p for p in items}
    fresh = set()
    rejected_keys = {p["change_key"] for p in items if p["status"] == "rejected"}
    active_changes = {p.get("change") for p in st.patches()}   # decisions still in effect
    for p in make_proposals(report, now, spec):
        prev = by_id.get(p["id"])
        if prev is not None and prev["status"] != "pending":
            # An earlier approval only holds while its patch is still in the overlay.
            # Overlay entry removed (rollback) -> the change may be proposed again.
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
    for p in by_id.values():       # older pending ones: verify again against the current active spec
        if p["status"] == "pending" and p["id"] not in fresh:
            try:
                p["verification"] = verify(spec, apply_ops(spec, p["ops"]), data, last)
            except engine.SpecError as e:
                p["verification"] = {"ok": False, "counts": {},
                                     "checks": [{"name": "Patch can be applied", "ok": False, "detail": str(e)}]}
    st.save_proposals(list(by_id.values()))
    return {"version": spec["version"], "proposals": list(by_id.values()), "unhandled": unhandled(report)}


def cmd_approve(st: State, pid: str, reviewer: str, dotenv=None) -> dict:
    items = st.load_proposals()
    p = next((x for x in items if x["id"] == pid), None)
    if p is None or p["status"] != "pending":
        return {"error": "Proposal not found or already decided"}
    spec = load_active_spec(st)
    load_data, take_snapshot = open_source(spec, st, dotenv)
    data = load_data()
    new_spec = apply_ops(spec, p["ops"])
    v = verify(spec, new_spec, data, last_active_frames(st))   # verify again on the latest data
    p["verification"] = v
    if not v["ok"]:
        st.save_proposals(items)
        return {"error": "Verification failed; the proposal was not applied.", "proposal": p}

    version = _bump(spec["version"], p["level"])
    patches = st.patches() + [{
        "version": version, "title": p["title"], "rationale": p["rationale"],
        "change": p["change_key"], "reviewer": reviewer, "approved_at": _now(), "ops": p["ops"]}]
    st.overlay.write_text("# Mapping patches APPROVED by a reviewer (managed by `dynocel review`).\n"
                  f"# Active spec = {st.spec.name} + the patches below, in order. Remove an entry to roll back.\n"
                  + yaml.safe_dump({"patches": patches}, sort_keys=False, allow_unicode=True), encoding="utf-8")
    p.update(status="approved", reviewer=reviewer, decided_at=_now(), version=version)
    for x in items:       # alternative proposals for the same change are superseded
        if x["status"] == "pending" and x["change_key"] == p["change_key"]:
            x.update(status="superseded", decided_at=_now(), reason=f"superseded by {pid}")
    st.save_proposals(items)
    save_active_frames(st, new_spec, data)
    rebased = _maybe_rebaseline(st, items, take_snapshot)
    return {"ok": True, "version": version, "proposal": p, "baseline_updated": rebased}


def cmd_reject(st: State, pid: str, reviewer: str, reason: str, dotenv=None) -> dict:
    if not reason:
        return {"error": "A rejection reason is required"}
    items = st.load_proposals()
    p = next((x for x in items if x["id"] == pid), None)
    if p is None or p["status"] != "pending":
        return {"error": "Proposal not found or already decided"}
    p.update(status="rejected", reviewer=reviewer, reason=reason, decided_at=_now())
    st.save_proposals(items)
    rebased = False
    if not any(x["status"] == "pending" for x in items):
        rebased = _maybe_rebaseline(st, items, open_source(load_active_spec(st), st, dotenv)[1])
    return {"ok": True, "proposal": p, "baseline_updated": rebased}


def add_source_args(ap: argparse.ArgumentParser) -> None:
    """Arguments shared by run, check and review."""
    ap.add_argument("--spec", required=True, help="YAML mapping spec")
    ap.add_argument("--dotenv", help=".env file with the database URLs")
    ap.add_argument("--demo", action="store_true",
                    help="use source.demo instead of PostgreSQL; state is kept apart in <state>/demo/")
    ap.add_argument("--state", default="output", help="folder for baseline, proposals, history and logs (default ./output)")


def format_text(res: dict) -> str:
    if "proposals" not in res:
        p = res.get("proposal", {})
        lines = [f"ERROR: {res['error']}" if "error" in res else
                 f"{p['status']}: {p['title']}" + (f" (mapping is now v{res['version']})" if "version" in res else "")]
        items = [p] if "error" in res and p else []
    else:
        lines, items = [f"mapping v{res['version']}, {len(res['proposals'])} proposal(s)"], res["proposals"]
    for p in items:
        lines.append(f"\n{p['id']}  {p['status']}  {p['title']}")
        lines += [f"    {'ok  ' if c['ok'] else 'FAIL'} {c['name']}: {c['detail']}" for c in p["verification"]["checks"]]
    lines += [f"\nno automatic proposal for {u['key']}: {u['reason']}" for u in res.get("unhandled", [])]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dynocel review", description="Proposed mapping patches + human review")
    ap.add_argument("action", choices=["list", "propose", "approve", "reject"])
    ap.add_argument("id", nargs="?")
    add_source_args(ap)
    ap.add_argument("--reviewer", default="unknown")
    ap.add_argument("--reason", default="")
    ap.add_argument("--text", action="store_true", help="readable output instead of JSON")
    a = ap.parse_args(argv)
    if a.action in ("approve", "reject") and not a.id:
        ap.error(f"{a.action} needs a proposal <id> (see `dynocel review list`)")
    st = State(a.spec, a.state, a.demo)
    if a.action == "list":
        res = cmd_list(st)
    elif a.action == "propose":
        res = cmd_propose(st, a.dotenv)
    elif a.action == "approve":
        res = cmd_approve(st, a.id, a.reviewer, a.dotenv)
    else:
        res = cmd_reject(st, a.id, a.reviewer, a.reason, a.dotenv)
    print(format_text(res) if a.text else json.dumps(res, ensure_ascii=False, default=str))
    return 0

