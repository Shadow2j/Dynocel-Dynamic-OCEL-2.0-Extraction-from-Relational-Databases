"""Declarative mapping engine -> OCEL 2.0 frames.

Steps:
  1. Load the YAML spec (`load_spec`).
  2. Load source tables into in-memory SQLite (`Workspace`): normalize types
     (timestamp -> ISO UTC text, JSON -> text, Decimal -> float), add missing
     optional structures, apply tenant filters.
  3. Run every SQL rule and record its lineage (tables, columns read) through
     the SQLite authorizer.
  4. Assemble frames with PM4Py column names in deterministic order, ready for
     validate_ocel and then build_ocel.

No dependencies beyond pandas and PyYAML (sqlite3 ships with Python).
"""
from __future__ import annotations

import datetime as dt
import decimal
import importlib.util
import json
import math
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

from . import activities

EID, ACT, TIME = "ocel:eid", "ocel:activity", "ocel:timestamp"
OID, OTYPE, QUAL = "ocel:oid", "ocel:type", "ocel:qualifier"
FIELD, VALUE = "ocel:field", "ocel:value"

TS_FMT = "%Y-%m-%d %H:%M:%S.%f+00:00"   # fixed width -> text order = time order
SPEC_FORMAT = 1


class SpecError(ValueError):
    """The spec is invalid or cannot run on the source schema."""


# --------------------------------------------------------------------------
# spec
# --------------------------------------------------------------------------
def load_spec(path) -> dict:
    try:
        import yaml
    except ImportError as e:  # pragma: no cover
        raise SystemExit("PyYAML is not installed: pip install pyyaml") from e
    spec = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    errors = check_spec(spec)
    if errors:
        raise SpecError("Invalid spec:\n- " + "\n- ".join(errors))
    spec["_path"] = str(Path(path).resolve())
    return spec


def check_spec(spec: dict) -> List[str]:
    """Structural validation of the spec (does not touch the database)."""
    err: List[str] = []
    for key in ("mapping", "version", "objects", "events"):
        if key not in spec:
            err.append(f"missing required key: {key}")
    if spec.get("spec_format", SPEC_FORMAT) != SPEC_FORMAT:
        err.append(f"spec_format {spec['spec_format']!r} is not supported by this dynocel version (supported: {SPEC_FORMAT})")
    src = spec.get("source") or {}
    if src.get("database") and src.get("databases"):
        err.append("source: use either `database` (one DB) or `databases` (several DBs), not both")
    if "activities" in src:
        if src.get("database") or src.get("databases"):
            err.append("source: use either `activities` or a database, not both")
        err += activities.check_source(src["activities"])
    if err:
        return err
    otypes = set(spec["objects"])
    for name, o in spec["objects"].items():
        if "sql" not in o:
            err.append(f"objects.{name}: missing sql")
        if not isinstance(o.get("reference", False), bool):
            err.append(f"objects.{name}: 'reference' must be true/false")
    for name, e in spec["events"].items():
        if "sql" not in e:
            err.append(f"events.{name}: missing sql")
        if not e.get("e2o"):
            err.append(f"events.{name}: missing e2o (OCEL 2.0: every event needs >= 1 object)")
        for r in e.get("e2o", []):
            if r.get("type") not in otypes:
                err.append(f"events.{name}.e2o: object type '{r.get('type')}' is not defined")
            for k in ("column", "qualifier"):
                if k not in r:
                    err.append(f"events.{name}.e2o: '{k}' is missing")
    for i, r in enumerate(spec.get("o2o", [])):
        for k in ("source", "target", "qualifier", "sql"):
            if k not in r:
                err.append(f"o2o[{i}]: '{k}' is missing")
        for k in ("source", "target"):
            if k in r and r[k] not in otypes:
                err.append(f"o2o[{i}]: object type '{r[k]}' is not defined")
    for i, c in enumerate(spec.get("object_changes", [])):
        if c.get("object_type") not in otypes:
            err.append(f"object_changes[{i}]: object type '{c.get('object_type')}' is not defined")
        if "from_event" in c:
            ev = spec["events"].get(c["from_event"])
            if ev is None:
                err.append(f"object_changes[{i}]: event '{c['from_event']}' does not exist")
            elif c.get("object_column") not in {r.get("column") for r in ev.get("e2o", [])}:
                err.append(f"object_changes[{i}]: object_column '{c.get('object_column')}' "
                           f"is not an e2o column of event '{c['from_event']}'")
            if "value" not in c:
                err.append(f"object_changes[{i}]: 'value' is required with from_event")
        elif "sql" not in c:
            err.append(f"object_changes[{i}]: needs 'sql' or 'from_event'")
    if not err:
        err += [f"{rid}: list columns explicitly instead of '*' (lineage would record columns the rule does not use)"
                for rid, sql in iter_rules(spec) if _STAR_RE.search(sql)]
    return err


_STAR_RE = re.compile(r"(?:\bSELECT\s+(?:DISTINCT\s+)?|,\s*)(?:\w+\.)?\*", re.I)   # not COUNT(*) / a * b


def iter_rules(spec: dict):
    """(rule_id, sql) for every SQL rule in the spec; used for lineage."""
    for name, o in spec["objects"].items():
        yield f"objects.{name}", o["sql"]
    for name, e in spec["events"].items():
        yield f"events.{name}", e["sql"]
    for r in spec.get("o2o", []):
        yield f"o2o.{r['source']}->{r['target']}:{r['qualifier']}", r["sql"]
    for c in spec.get("object_changes", []):
        if "sql" in c:
            yield f"object_changes.{c['object_type']}.{c['field']}", c["sql"]


# --------------------------------------------------------------------------
# source value normalization
# --------------------------------------------------------------------------
def _fmt_ts(v) -> Optional[str]:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    t = pd.Timestamp(v)
    if pd.isna(t):
        return None
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return t.strftime(TS_FMT)


def _scalar(v):
    if v is None:
        return None
    if hasattr(v, "item") and not isinstance(v, (str, bytes)):   # numpy scalar
        try:
            v = v.item()
        except (ValueError, AttributeError):
            pass
    if isinstance(v, float) and math.isnan(v):
        return None
    if v is pd.NaT:
        return None
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    if isinstance(v, (dt.datetime, pd.Timestamp)):
        return _fmt_ts(v)
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    return v


def normalize_frame(df: pd.DataFrame) -> List[tuple]:
    cols = []
    for c in df.columns:
        s = df[c]
        if pd.api.types.is_datetime64_any_dtype(s):
            cols.append([_fmt_ts(v) for v in s])
        else:
            cols.append([_scalar(v) for v in s.astype(object)])
    return list(zip(*cols)) if cols else []


# --------------------------------------------------------------------------
# extra SQL functions
# --------------------------------------------------------------------------
def _sql_oid(prefix, x):
    if x is None:
        return None
    if isinstance(x, float) and x.is_integer():
        x = int(x)
    return f"{prefix}_{x}"


def _sql_ts_add(ts, seconds):
    if ts is None or seconds is None:
        return None
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return (t + pd.Timedelta(seconds=float(seconds))).strftime(TS_FMT)


def _allow_all(*_args):
    return sqlite3.SQLITE_OK


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


# --------------------------------------------------------------------------
# source workspace
# --------------------------------------------------------------------------
@dataclass
class Workspace:
    """Source tables in in-memory SQLite, ready for the spec rules."""
    con: sqlite3.Connection
    tables: Dict[str, List[str]]                       # table -> columns (after optional ones)
    added_optional: List[str] = field(default_factory=list)
    row_counts: Dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_frames(cls, data: Dict[str, pd.DataFrame], spec: dict,
                    tenant=None) -> "Workspace":
        con = sqlite3.connect(":memory:")
        con.create_function("oid", 2, _sql_oid, deterministic=True)
        con.create_function("ts_add", 2, _sql_ts_add, deterministic=True)
        tables: Dict[str, List[str]] = {}
        for t, df in data.items():
            if df is None:
                continue
            cols = [str(c) for c in df.columns]
            con.execute(f"CREATE TABLE {_q(t)} ({', '.join(_q(c) for c in cols) or '_empty'})")
            rows = normalize_frame(df)
            if rows and cols:
                con.executemany(
                    f"INSERT INTO {_q(t)} VALUES ({', '.join('?' * len(cols))})", rows)
            tables[t] = cols
        ws = cls(con, tables)
        ws._apply_renames(spec.get("source", {}).get("renames", {}))
        ws._add_optional(spec.get("source", {}).get("optional", {}))
        if tenant is not None:
            ws._apply_tenant(spec, tenant)
        ws.row_counts = {t: con.execute(f"SELECT COUNT(*) FROM {_q(t)}").fetchone()[0]
                         for t in ws.tables}
        return ws

    def _apply_renames(self, renames: Dict[str, Dict[str, str]]) -> None:
        """source.renames {table: {physical_column: name_in_spec}}: maps a column renamed in the DB
        back to the name the rules read. Skipped when the physical column does not exist."""
        for t, m in (renames or {}).items():
            for phys, logical in m.items():
                cols = self.tables.get(t, [])
                if phys in cols and logical not in cols:
                    self.con.execute(f"ALTER TABLE {_q(t)} RENAME COLUMN {_q(phys)} TO {_q(logical)}")
                    cols[cols.index(phys)] = logical

    def _add_optional(self, optional: Dict[str, List[str]]) -> None:
        for t, cols in (optional or {}).items():
            if t not in self.tables:
                self.con.execute(f"CREATE TABLE {_q(t)} ({', '.join(_q(c) for c in cols)})")
                self.tables[t] = list(cols)
                self.added_optional.append(f"{t} (table)")
                continue
            for c in cols:
                if c not in self.tables[t]:
                    self.con.execute(f"ALTER TABLE {_q(t)} ADD COLUMN {_q(c)}")
                    self.tables[t].append(c)
                    self.added_optional.append(f"{t}.{c}")

    def _apply_tenant(self, spec: dict, tenant) -> None:
        conf = spec.get("tenant")
        if not conf:
            raise SpecError("--tenant was given but the spec does not define 'tenant'")
        for t, expr in conf["filters"].items():
            if t in self.tables:
                # NULL counts as no match (same as pandas df[df.col == x])
                self.con.execute(f"DELETE FROM {_q(t)} WHERE NOT COALESCE(({expr}), 0)",
                                 {"tenant": tenant})

    # ---- execution + lineage ----------------------------------------------
    def query(self, sql: str) -> pd.DataFrame:
        cur = self.con.execute(sql)
        cols = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)

    def lineage(self, sql: str) -> Dict[str, List[str]]:
        """Source columns read by a query, taken from the SQLite authorizer."""
        reads: Dict[str, set] = {}

        def auth(action, arg1, arg2, dbname, source):
            if action == sqlite3.SQLITE_READ and arg1 in self.tables and arg2:
                if arg1.endswith(HIST):   # pull history -> columns of its base table (impact analysis)
                    if arg2.startswith("_"):
                        return sqlite3.SQLITE_OK
                    arg1 = arg1[:-len(HIST)]
                reads.setdefault(arg1, set()).add(arg2)
            return sqlite3.SQLITE_OK

        self.con.set_authorizer(auth)
        try:
            self.con.execute("EXPLAIN " + sql).fetchall()
        finally:
            # set_authorizer(None) needs Python 3.11; use a permissive authorizer
            self.con.set_authorizer(_allow_all)
        return {t: sorted(c) for t, c in sorted(reads.items())}


# --------------------------------------------------------------------------
# data sources
# --------------------------------------------------------------------------
def load_demo(spec: dict) -> Dict[str, pd.DataFrame]:
    ref = spec.get("source", {}).get("demo")
    if not ref:
        raise SpecError("the spec has no source.demo")
    path, func = ref.rsplit(":", 1)
    p = (Path(spec["_path"]).parent / path).resolve()    # relative to the spec file
    mod_spec = importlib.util.spec_from_file_location(f"_demo_{spec['mapping']}", p)
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    return getattr(mod, func)()


def connect(database_url: str):
    """Connect to a source DB. Forced read-only; all queries see the same snapshot of the DB."""
    import psycopg2
    try:
        con = psycopg2.connect(database_url)
    except psycopg2.OperationalError as e:
        raise SpecError(f"cannot connect to the database: {e}".strip()) from e
    con.set_session(readonly=True, isolation_level="REPEATABLE READ")
    return con


def source_schema(spec: dict) -> str:
    return spec.get("source", {}).get("schema") or "public"


def load_postgres(database_url: str, schema: str = "public",
                  only: Optional[set] = None) -> Dict[str, pd.DataFrame]:
    """Every table in the schema (or only those in `only`)."""
    con = connect(database_url)
    try:
        cur = con.cursor()
        cur.execute("SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = %s AND table_type = 'BASE TABLE' ORDER BY 1", (schema,))
        names = [r[0] for r in cur.fetchall()]
        data = {}
        for t in names:
            if only is not None and t not in only:
                continue
            cur.execute(f'SELECT * FROM "{schema}"."{t}" ORDER BY 1')
            cols = [d[0] for d in cur.description]
            # object: otherwise integer columns containing NULL become float (1 -> 1.0)
            data[t] = pd.DataFrame(cur.fetchall(), columns=cols, dtype=object)
        return data
    finally:
        con.close()


NS = "__"   # namespace separator for multi-database sources
HIST = "__hist"   # suffix of pull history tables (history.py): <table>__hist


def prefix(alias: str) -> str:
    """Table prefix: `<alias>__` for source.databases, empty for source.database."""
    return alias + NS if alias else ""


def database_urls(spec: dict, dotenv=None) -> Dict[str, str]:
    """source.databases {alias: ENV_NAME} -> {alias: url}; source.database ENV_NAME -> {"": url}.
    Values come from os.environ, overridden by the .env file (KEY=VALUE lines). A missing variable
    raises SpecError, so no partial log is produced."""
    import os
    env = dict(os.environ)
    if dotenv:
        for line in Path(dotenv).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    src = spec.get("source", {})
    dbs = {"": src["database"]} if src.get("database") else src.get("databases") or {}
    if not dbs:
        raise SpecError("the spec has no source.database, source.databases or source.activities (to run without a DB, use --demo)")
    missing = [f"{a} ({k})" if a else k for a, k in dbs.items() if not env.get(k)]
    if missing:
        raise SpecError("database URL is not set: " + ", ".join(missing))
    return {a: env[k] for a, k in dbs.items()}


def namespaced(per_alias: Dict[str, Dict[str, pd.DataFrame]]) -> Dict[str, pd.DataFrame]:
    """{alias: {table: df}} -> {alias__table: df}, so tables from different DBs do not clash."""
    return {prefix(a) + t: df for a, data in per_alias.items() for t, df in data.items()}


def load_postgres_multi(spec: dict, dotenv=None) -> Dict[str, pd.DataFrame]:
    """All tables from source.database(s)."""
    schema = source_schema(spec)
    return namespaced({a: load_postgres(u, schema) for a, u in database_urls(spec, dotenv).items()})


# --------------------------------------------------------------------------
# spec execution
# --------------------------------------------------------------------------
@dataclass
class Result:
    frames: Dict[str, pd.DataFrame]
    lineage: Dict[str, Dict[str, List[str]]]
    workspace: Workspace
    pruned: Dict[str, int] = field(default_factory=dict)   # reference objects without events, per type


def _times(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s, utc=True, format="ISO8601")


def run_spec(spec: dict, ws: Workspace) -> Result:
    lineage: Dict[str, Dict[str, List[str]]] = {}
    broken: List[str] = []
    for rid, sql in iter_rules(spec):
        try:
            lineage[rid] = ws.lineage(sql)
        except sqlite3.Error as e:
            broken.append(f"{rid}: {e}")
    if broken:
        raise SpecError("Rules cannot run on the source schema "
                        "(likely a BREAKING change):\n- " + "\n- ".join(broken))

    objects, events, e2o, o2o, changes = [], [], [], [], []
    for otype, o in spec["objects"].items():
        df = ws.query(o["sql"])
        if "oid" not in df.columns:
            raise SpecError(f"objects.{otype}: the query does not return an 'oid' column")
        df = df.rename(columns={"oid": OID})
        df.insert(1, OTYPE, otype)
        objects.append(df)

    ev_frames: Dict[str, pd.DataFrame] = {}
    for act, e in spec["events"].items():
        df = ws.query(e["sql"])
        missing = {"eid", "time"} - set(df.columns)
        missing |= {r["column"] for r in e["e2o"]} - set(df.columns)
        missing |= set(e.get("attributes", [])) - set(df.columns)
        if missing:
            raise SpecError(f"events.{act}: columns missing from the query result: {sorted(missing)}")
        df["time"] = _times(df["time"])
        ev_frames[act] = df
        # one event may span several rows (e.g. one per order line); time/attributes must agree
        cols = ["eid", "time"] + list(e.get("attributes", []))
        ev = df[cols].drop_duplicates()
        clash = ev.loc[ev["eid"].duplicated(), "eid"]
        if len(clash):
            raise SpecError(f"events.{act}: time/attributes differ between rows with the same eid: "
                            f"{sorted(set(clash))[:5]}")
        ev = ev.rename(columns={"eid": EID, "time": TIME})
        ev.insert(1, ACT, act)
        events.append(ev)
        for r in e["e2o"]:
            rel = df.loc[df[r["column"]].notna(), ["eid", "time", r["column"]]]
            e2o.append(pd.DataFrame({EID: rel["eid"], ACT: act, TIME: rel["time"],
                                     OID: rel[r["column"]], OTYPE: r["type"],
                                     QUAL: r["qualifier"]}))

    for r in spec.get("o2o", []):
        df = ws.query(r["sql"])
        df = df[df["src"].notna() & df["tgt"].notna()]
        o2o.append(pd.DataFrame({OID: df["src"], OID + "_2": df["tgt"], QUAL: r["qualifier"]}))

    for c in spec.get("object_changes", []):
        if "from_event" in c:
            src = ev_frames[c["from_event"]]
            src = src[src[c["object_column"]].notna()]
            df = pd.DataFrame({OID: src[c["object_column"]], TIME: src["time"],
                               VALUE: c["value"]})
        else:
            df = ws.query(c["sql"])
            df = pd.DataFrame({OID: df["oid"], TIME: _times(df["time"]), VALUE: df["value"]})
        df.insert(1, OTYPE, c["object_type"])
        df.insert(3, FIELD, c["field"])
        changes.append(df[[OID, OTYPE, TIME, FIELD, VALUE]])

    def cat(parts, cols):
        parts = [p for p in parts if len(p)]
        if not parts:
            return pd.DataFrame({c: [] for c in cols})
        df = pd.concat(parts, ignore_index=True)
        return df[cols + [c for c in df.columns if c not in cols]]

    ch = cat(changes, [OID, OTYPE, TIME, FIELD, VALUE]).drop_duplicates().sort_values(
        [TIME, OID, FIELD]).reset_index(drop=True)
    # pm4py/OCEL 2.0 format: the value sits in a column named after the attribute, which both writers read
    for fld in sorted(ch[FIELD].unique()):
        ch[fld] = ch[VALUE].where(ch[FIELD] == fld)
    ch = ch.drop(columns=VALUE)

    # pm4py drops objects without E2O on write and read: drop the allowed ones explicitly
    # and fail on the rest, so no object disappears silently
    obj = cat(objects, [OID, OTYPE])
    used = set(pd.concat([e[OID] for e in e2o])) if e2o else set()
    idle = obj[~obj[OID].isin(used)]
    ref = {t for t, o in spec["objects"].items() if o.get("reference")}
    bad = idle[~idle[OTYPE].isin(ref)]
    if len(bad):
        raise SpecError("non-reference objects without events (add an E2O or narrow the object rule): " +
                        ", ".join(f"{t}: {sorted(g[OID])[:5]}" for t, g in bad.groupby(OTYPE)))
    pruned = idle[OTYPE].value_counts().sort_index().to_dict()
    gone = set(idle[OID])
    objects = [obj[~obj[OID].isin(gone)]]
    o2o = [x[~x[OID].isin(gone) & ~x[OID + "_2"].isin(gone)] for x in o2o]
    ch = ch[~ch[OID].isin(gone)].reset_index(drop=True)

    # deterministic order -> idempotent
    frames = {
        "events": cat(events, [EID, ACT, TIME]).sort_values([TIME, EID]).reset_index(drop=True),
        "objects": cat(objects, [OID, OTYPE]).sort_values([OTYPE, OID]).reset_index(drop=True),
        "relations": cat(e2o, [EID, ACT, TIME, OID, OTYPE, QUAL]).drop_duplicates().sort_values(
            [TIME, EID, OID]).reset_index(drop=True),
        "o2o": cat(o2o, [OID, OID + "_2", QUAL]).drop_duplicates().sort_values(
            [OID, OID + "_2", QUAL]).reset_index(drop=True),
        "object_changes": ch,
    }
    return Result(frames, lineage, ws, pruned)


def spec_lineage(spec: dict, columns: Dict[str, List[str]]) -> tuple:
    """(lineage, {rule: error}) from column names alone, without data. Rules that cannot run
    on those columns are reported, not raised, so a schema check still produces a report."""
    data = {t: pd.DataFrame(columns=list(c)) for t, c in columns.items()}
    if spec.get("history"):
        from . import history as hist
        data.update(hist.frames(spec, data))
    ws = Workspace.from_frames(data, spec)
    lineage, broken = {}, {}
    for rid, sql in iter_rules(spec):
        try:
            lineage[rid] = ws.lineage(sql)
        except sqlite3.Error as e:
            broken[rid] = str(e)
    return lineage, broken


def extract(spec: dict, data: Dict[str, pd.DataFrame], tenant=None, history=None) -> Result:
    """One step: source frames + spec -> OCEL frames.
    `history` = path of the incremental pull hub; a spec with `history` but no hub uses the
    current state as the only version."""
    if spec.get("history"):
        from . import history as hist
        data = {**data, **hist.frames(spec, data, history)}
    return run_spec(spec, Workspace.from_frames(data, spec, tenant))
