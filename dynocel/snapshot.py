"""Snapshot skema sumber: potret deterministik (JSON + hash) untuk deteksi perubahan.

Tiga sumber, satu bentuk keluaran:
  * `from_ddl(sql)`        -- terapkan file DDL/migrasi (dialek PostgreSQL) ke skema
                              simulasi; dipakai replay migrasi tanpa PostgreSQL.
  * `from_frames(data)`    -- DataFrame demo; tipe disimpulkan, constraint hanya dari
                              `df.attrs` (primary_key, foreign_keys).
  * `from_postgres(url)`   -- katalog `information_schema` + `pg_catalog` (live).

Bentuk snapshot:
  {"version", "source", "hash",
   "tables":  {t: {"columns": {c: {type, type_full, nullable, default}},
                   "primary_key", "foreign_keys", "unique", "checks"}},
   "profile": {"rows": {t: n}, "values": {"t.c": [...]}, "ts_variation": {"t.c": r}}}

`hash` hanya mencakup `tables` (struktur): jumlah baris dan isi data tidak
mengubahnya. `profile` kosong untuk sumber DDL (tidak ada data).
"""
from __future__ import annotations

import datetime as dt
import decimal
import hashlib
import json
import re
from typing import Dict, Iterable, List, Optional

import pandas as pd

from .engine import connect, prefix

VERSION = 1
MAX_CATEGORICAL = 20          # nilai unik maksimum agar kolom dianggap kategorikal
TIME_TYPES = {"timestamp", "timestamptz", "date"}

_FAMILY = {
    "integer": {"integer", "int", "int2", "int4", "int8", "smallint", "bigint",
                "serial", "bigserial", "smallserial"},
    "numeric": {"numeric", "decimal", "real", "double precision", "float", "float4", "float8"},
    "text": {"text", "varchar", "character varying", "char", "character", "bpchar", "citext"},
    "timestamptz": {"timestamptz", "timestamp with time zone"},
    "timestamp": {"timestamp", "timestamp without time zone"},
    "boolean": {"boolean", "bool"},
    "json": {"json", "jsonb"},
}
_FAMILY_OF = {name: fam for fam, names in _FAMILY.items() for name in names}


def norm_type(raw: str) -> str:
    """Keluarga tipe: varchar(255) == text, serial == integer, jsonb == json."""
    base = re.sub(r"\(.*?\)", "", str(raw).lower()).strip()
    base = re.sub(r"\s+", " ", base)
    return _FAMILY_OF.get(base, base)


# --------------------------------------------------------------------------
# parser DDL (subset PostgreSQL)
# --------------------------------------------------------------------------
def _mask(s: str) -> str:
    """Ganti isi tanda kurung dan string kutip dengan '_' (panjang tetap)."""
    out, depth, quote = [], 0, False
    for ch in s:
        if quote:
            out.append("_")
            quote = ch != "'"
        elif ch == "'":
            out.append("_")
            quote = True
        elif ch == "(":
            out.append(ch if depth == 0 else "_")
            depth += 1
        elif ch == ")":
            depth -= 1
            out.append(ch if depth == 0 else "_")
        else:
            out.append("_" if depth else ch)
    return "".join(out)


def _split_top(s: str, sep: str = ",") -> List[str]:
    masked = _mask(s)
    parts, start = [], 0
    for i, ch in enumerate(masked):
        if ch == sep:
            parts.append(s[start:i])
            start = i + 1
    parts.append(s[start:])
    return [p.strip() for p in parts if p.strip()]


def _statements(sql: str) -> List[str]:
    sql = re.sub(r"--[^\n]*", "", sql)
    sql = re.sub(r"\$\$.*?\$\$", " ", sql, flags=re.S)   # badan fungsi plpgsql
    # shortcut: ';' atau '--' di dalam string kutip tidak ditangani, perlu tokenizer bila migrasi memuatnya
    return [s.strip() for s in sql.split(";") if s.strip()]


def _ident(s: str) -> str:
    return s.strip().strip('"').lower()


def _idents(s: str) -> List[str]:
    return [_ident(x.split()[0]) for x in _split_top(s)]


_KW = re.compile(r"\b(NOT\s+NULL|NULL|DEFAULT|PRIMARY\s+KEY|UNIQUE|REFERENCES|CHECK|"
                 r"CONSTRAINT|GENERATED|COLLATE)\b", re.I)


def _new_table() -> dict:
    return {"columns": {}, "primary_key": [], "foreign_keys": [], "unique": [], "checks": []}


def _make_check(expr: str, table_cols: Iterable[str]) -> dict:
    expr = re.sub(r"\s+", " ", expr.strip())
    bare = re.sub(r"'(?:[^']|'')*'", "''", expr)
    cols = sorted(c for c in table_cols if re.search(r"\b" + re.escape(c) + r"\b", bare, re.I))
    values = None
    if len(cols) == 1 and re.search(r"\b(IN|ANY)\b", bare, re.I):
        values = sorted({v.replace("''", "'") for v in re.findall(r"'((?:[^']|'')*)'", expr)})
    return {"columns": cols, "expr": expr, "values": values}


def _add_fk(tbl: dict, cols: List[str], ref_table: str, ref_cols: Optional[List[str]]) -> None:
    fk = {"columns": cols, "ref_table": ref_table, "ref_columns": ref_cols or ["id"]}
    if fk not in tbl["foreign_keys"]:
        tbl["foreign_keys"].append(fk)


def _add_unique(tbl: dict, cols: List[str], where: Optional[str] = None) -> None:
    u = {"columns": cols, "where": where}
    if u not in tbl["unique"]:
        tbl["unique"].append(u)


def _parse_column(tbl: dict, item: str) -> str:
    """Tambahkan satu definisi kolom ke `tbl`; kembalikan namanya."""
    m = re.match(r'\s*("?\w+"?)\s+(.*)$', item, re.S)
    if not m:
        raise ValueError(f"definisi kolom tidak dikenali: {item!r}")
    name, rest = _ident(m.group(1)), m.group(2)
    masked = _mask(rest)
    hits = list(_KW.finditer(masked))
    type_raw = rest[:hits[0].start()].strip() if hits else rest.strip()
    col = {"type": norm_type(type_raw), "type_full": re.sub(r"\s+", " ", type_raw.lower()),
           "nullable": True, "default": None}
    if re.match(r"(big|small)?serial", type_raw, re.I):
        col.update(nullable=False, default="nextval()")
    tbl["columns"][name] = col
    for i, h in enumerate(hits):
        end = hits[i + 1].start() if i + 1 < len(hits) else len(rest)
        kw, val = re.sub(r"\s+", " ", h.group(1).upper()), rest[h.end():end].strip()
        if kw == "NOT NULL":
            col["nullable"] = False
        elif kw == "NULL":
            col["nullable"] = True
        elif kw == "DEFAULT":
            col["default"] = val
        elif kw == "PRIMARY KEY":
            tbl["primary_key"] = [name]
            col["nullable"] = False
        elif kw == "UNIQUE":
            _add_unique(tbl, [name])
        elif kw == "REFERENCES":
            r = re.match(r'("?\w+"?)\s*(?:\(([^)]*)\))?', val)
            _add_fk(tbl, [name], _ident(r.group(1)), _idents(r.group(2)) if r.group(2) else None)
        elif kw == "CHECK":
            tbl["checks"].append(_make_check(val.strip()[1:-1], [name]))
    return name


def _apply_constraint(tbl: dict, text: str) -> bool:
    """Constraint tingkat tabel (juga dipakai teks `pg_get_constraintdef`)."""
    text = re.sub(r"^\s*CONSTRAINT\s+\S+\s+", "", text, flags=re.I)
    if (m := re.match(r"PRIMARY\s+KEY\s*\(([^)]*)\)", text, re.I)):
        tbl["primary_key"] = _idents(m.group(1))
    elif (m := re.match(r"UNIQUE\s*\(([^)]*)\)", text, re.I)):
        _add_unique(tbl, _idents(m.group(1)))
    elif (m := re.match(r'FOREIGN\s+KEY\s*\(([^)]*)\)\s*REFERENCES\s+(?:\w+\.)?("?\w+"?)\s*(?:\(([^)]*)\))?',
                        text, re.I)):
        _add_fk(tbl, _idents(m.group(1)), _ident(m.group(2)),
                _idents(m.group(3)) if m.group(3) else None)
    elif (m := re.match(r"CHECK\s*(\(.*\))", text, re.I | re.S)):
        tbl["checks"].append(_make_check(m.group(1).strip()[1:-1], tbl["columns"]))
    else:
        return False
    return True


def _create_table(tables: dict, body: str, name: str) -> None:
    tbl = _new_table()
    items = _split_top(body)
    cons = [i for i in items if re.match(r"(CONSTRAINT|PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK)\b", i, re.I)]
    for item in items:
        if item not in cons:
            _parse_column(tbl, item)
    for c in cons:
        if not _apply_constraint(tbl, c):
            raise ValueError(f"constraint tidak didukung: {c!r}")
    tables[name] = tbl


def _drop_column_refs(tbl: dict, col: str) -> None:
    if col in tbl["primary_key"]:
        tbl["primary_key"] = [c for c in tbl["primary_key"] if c != col]
    for key in ("foreign_keys", "unique", "checks"):
        tbl[key] = [x for x in tbl[key] if col not in x["columns"]]


def _rename_column(tbl: dict, old: str, new: str) -> None:
    tbl["columns"] = {(new if c == old else c): v for c, v in tbl["columns"].items()}
    swap = lambda cols: [new if c == old else c for c in cols]          # noqa: E731
    tbl["primary_key"] = swap(tbl["primary_key"])
    for key in ("foreign_keys", "unique", "checks"):
        for x in tbl[key]:
            x["columns"] = swap(x["columns"])


def _alter_table(tables: dict, name: str, actions: str) -> None:
    if name not in tables:
        raise ValueError(f"ALTER TABLE pada tabel tak dikenal: {name}")
    tbl = tables[name]
    for act in _split_top(actions):
        if (m := re.match(r"ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(.*)$", act, re.I | re.S)):
            rest = m.group(1)
            if re.match(r"(CONSTRAINT|PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK)\b", rest, re.I):
                if not _apply_constraint(tbl, rest):
                    raise ValueError(f"constraint tidak didukung: {rest!r}")
            elif _ident(rest.split()[0]) not in tbl["columns"]:      # IF NOT EXISTS
                _parse_column(tbl, rest)
        elif (m := re.match(r'DROP\s+COLUMN\s+(?:IF\s+EXISTS\s+)?("?\w+"?)', act, re.I)):
            col = _ident(m.group(1))
            if tbl["columns"].pop(col, None) is not None:
                _drop_column_refs(tbl, col)
        elif (m := re.match(r'RENAME\s+COLUMN\s+("?\w+"?)\s+TO\s+("?\w+"?)', act, re.I)):
            _rename_column(tbl, _ident(m.group(1)), _ident(m.group(2)))
        elif (m := re.match(r'ALTER\s+(?:COLUMN\s+)?("?\w+"?)\s+(?:SET\s+DATA\s+)?TYPE\s+(.*?)(?:\s+USING\s+.*)?$',
                            act, re.I | re.S)):
            col = tbl["columns"][_ident(m.group(1))]
            col.update(type=norm_type(m.group(2)), type_full=re.sub(r"\s+", " ", m.group(2).lower()))
        elif (m := re.match(r'ALTER\s+(?:COLUMN\s+)?("?\w+"?)\s+(SET|DROP)\s+NOT\s+NULL', act, re.I)):
            tbl["columns"][_ident(m.group(1))]["nullable"] = m.group(2).upper() == "DROP"
        else:
            raise ValueError(f"ALTER TABLE tidak didukung: {act!r}")


_IGNORED = re.compile(r"(CREATE\s+EXTENSION|CREATE\s+(OR\s+REPLACE\s+)?(FUNCTION|TRIGGER)|"
                      r"DROP\s+(TRIGGER|FUNCTION|INDEX)|INSERT|COMMENT|BEGIN|COMMIT|SET)\b", re.I)
_INDEX = re.compile(r'CREATE\s+(UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?\S+\s+ON\s+(?:ONLY\s+)?'
                    r'(?:\w+\.)?"?(\w+)"?\s*(?:USING\s+\w+\s*)?\((.*?)\)\s*(?:WHERE\s+(.*))?$', re.I | re.S)


def _create_index(tables: dict, stmt: str) -> None:
    m = _INDEX.match(stmt)
    if not m:
        raise ValueError(f"CREATE INDEX tidak dikenali: {stmt!r}")
    if m.group(1) and _ident(m.group(2)) in tables:
        where = re.sub(r"\s+", " ", m.group(4).strip()) if m.group(4) else None
        _add_unique(tables[_ident(m.group(2))], _idents(m.group(3)), where)


def apply_ddl(tables: dict, sql: str) -> None:
    """Terapkan DDL ke `tables` (berubah di tempat). Statement skema yang tak dikenal -> ValueError."""
    for stmt in _statements(sql):
        if (m := re.match(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:\w+\.)?("?\w+"?)\s*\((.*)\)\s*$',
                          stmt, re.I | re.S)):
            if _ident(m.group(1)) not in tables:                    # IF NOT EXISTS
                _create_table(tables, m.group(2), _ident(m.group(1)))
        elif (m := re.match(r'ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?:\w+\.)?("?\w+"?)\s+(.*)$',
                            stmt, re.I | re.S)):
            _alter_table(tables, _ident(m.group(1)), m.group(2))
        elif (m := re.match(r'DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:\w+\.)?("?\w+"?)', stmt, re.I)):
            tables.pop(_ident(m.group(1)), None)
        elif re.match(r"CREATE\s+(UNIQUE\s+)?INDEX\b", stmt, re.I):
            _create_index(tables, stmt)
        elif not _IGNORED.match(stmt):
            raise ValueError(f"statement DDL tidak dikenali: {stmt[:80]!r}")


# --------------------------------------------------------------------------
# perakitan snapshot
# --------------------------------------------------------------------------
def _finish(tables: dict, profile: dict, source: str) -> dict:
    for tbl in tables.values():
        tbl["foreign_keys"].sort(key=lambda f: json.dumps(f, sort_keys=True))
        tbl["unique"].sort(key=lambda u: json.dumps(u, sort_keys=True))
        tbl["checks"].sort(key=lambda c: json.dumps(c, sort_keys=True))
    canon = json.dumps(tables, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return {"version": VERSION, "source": source,
            "hash": hashlib.sha256(canon.encode("utf-8")).hexdigest(),
            "tables": tables, "profile": profile}


def dumps(snap: dict) -> str:
    """JSON deterministik: kunci terurut, input sama -> byte sama."""
    return json.dumps(snap, sort_keys=True, indent=2, ensure_ascii=False)


def watched_columns(lineage: dict) -> Dict[str, set]:
    """{tabel: {kolom}} dari `Result.lineage` -- kolom yang dibaca spec."""
    out: Dict[str, set] = {}
    for per_rule in lineage.values():
        for t, cols in per_rule.items():
            out.setdefault(t, set()).update(c for c in cols if c != "ROWID")
    return out


def _categorical(values: list, n_distinct: int, n_rows: int) -> Optional[list]:
    # shortcut: kategorikal = <= 20 nilai unik DAN tiap nilai muncul >= 2x rata-rata;
    # tabel sangat kecil (< 2x nilai unik) tidak diprofil -- upgrade bila perlu ambang per kolom
    if 0 < n_distinct <= MAX_CATEGORICAL and 2 * n_distinct <= n_rows:
        return sorted(str(v) for v in values)
    return None


def from_ddl(sql: str) -> dict:
    tables: dict = {}
    apply_ddl(tables, sql)
    return _finish(tables, {}, "ddl")


# ---- DataFrame -----------------------------------------------------------
def _infer_type(s: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(s):
        return "boolean"
    if pd.api.types.is_integer_dtype(s):
        return "integer"
    if pd.api.types.is_float_dtype(s):
        v = s.dropna()
        return "integer" if len(v) and (v % 1 == 0).all() else "numeric"
    if pd.api.types.is_datetime64_any_dtype(s):
        return "timestamptz" if getattr(s.dt, "tz", None) is not None else "timestamp"
    v = s.dropna()
    if v.empty:
        return "unknown"
    x = v.iloc[0]
    if isinstance(x, bool):
        return "boolean"
    if isinstance(x, int):
        return "integer"
    if isinstance(x, (float, decimal.Decimal)):
        return "numeric"
    if isinstance(x, dt.datetime):
        return "timestamptz" if x.tzinfo else "timestamp"
    if isinstance(x, dt.date):
        return "date"
    if isinstance(x, (dict, list)):
        return "json"
    return "text" if isinstance(x, str) else "unknown"


def from_frames(data: Dict[str, pd.DataFrame], watch: Optional[Dict[str, set]] = None) -> dict:
    """Snapshot dari DataFrame. `watch` (lihat `watched_columns`) memilih kolom teks yang diprofil."""
    watch = watch or {}
    tables, rows, values, ts_var = {}, {}, {}, {}
    for t, df in data.items():
        if df is None:
            continue
        tbl = _new_table()
        n = len(df)
        rows[t] = n
        for c in df.columns:
            typ = _infer_type(df[c])
            tbl["columns"][str(c)] = {"type": typ, "type_full": typ, "nullable": None, "default": None}
            s = df[c].dropna()
            if typ in TIME_TYPES and n:
                ts_var[f"{t}.{c}"] = round(s.nunique() / n, 6)
            elif typ == "text" and c in watch.get(t, ()):
                cat = _categorical(s.astype(str).unique().tolist(), s.nunique(), n)
                if cat is not None:
                    values[f"{t}.{c}"] = cat
        for key in ("primary_key", "foreign_keys"):
            if key in df.attrs:
                tbl[key] = df.attrs[key]
        tables[t] = tbl
    return _finish(tables, {"rows": rows, "values": values, "ts_variation": ts_var}, "frames")


# ---- PostgreSQL (live) -----------------------------------------------------
def from_postgres(database_url: str, schema: str = "public",
                  watch: Optional[Dict[str, set]] = None) -> dict:
    """Snapshot dari katalog PostgreSQL. `watch` memilih kolom teks yang nilainya diprofil (VALUE_DRIFT)."""
    watch = watch or {}
    con = connect(database_url)
    try:
        cur = con.cursor()
        cur.execute("SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = %s AND table_type = 'BASE TABLE' ORDER BY 1", (schema,))
        tables = {r[0]: _new_table() for r in cur.fetchall()}
        cur.execute("SELECT table_name, column_name, data_type, character_maximum_length, is_nullable, "
                    "column_default FROM information_schema.columns WHERE table_schema = %s "
                    "ORDER BY table_name, ordinal_position", (schema,))
        for t, c, typ, ln, nul, dflt in cur.fetchall():
            if t in tables:
                full = f"{typ}({ln})" if ln else typ
                tables[t]["columns"][c] = {"type": norm_type(typ), "type_full": full,
                                           "nullable": nul == "YES", "default": dflt}
        cur.execute("SELECT cl.relname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
                    "JOIN pg_class cl ON cl.oid = c.conrelid JOIN pg_namespace n ON n.oid = cl.relnamespace "
                    "WHERE n.nspname = %s AND c.contype IN ('p','f','u','c') ORDER BY 1, 2", (schema,))
        for t, text in cur.fetchall():
            if t in tables:
                _apply_constraint(tables[t], text)
        cur.execute("SELECT indexdef FROM pg_indexes WHERE schemaname = %s "
                    "AND indexdef LIKE 'CREATE UNIQUE INDEX%%'", (schema,))
        for (idx,) in cur.fetchall():
            m = _INDEX.match(idx)
            t = _ident(m.group(2)) if m else None
            cols = _idents(m.group(3)) if m else []
            if t in tables and cols != tables[t]["primary_key"] \
                    and not any(u["columns"] == cols and u["where"] is None for u in tables[t]["unique"]):
                _create_index(tables, idx)           # indeks parsial / non-constraint

        rows, values, ts_var = {}, {}, {}
        for t, tbl in tables.items():
            cur.execute(f'SELECT count(*) FROM "{schema}"."{t}"')
            n = rows[t] = cur.fetchone()[0]
            for c, col in tbl["columns"].items():
                if col["type"] in TIME_TYPES and n:
                    cur.execute(f'SELECT count(DISTINCT "{c}") FROM "{schema}"."{t}"')
                    ts_var[f"{t}.{c}"] = round(cur.fetchone()[0] / n, 6)
                elif col["type"] == "text" and c in watch.get(t, ()):
                    cur.execute(f'SELECT DISTINCT "{c}" FROM "{schema}"."{t}" '
                                f'WHERE "{c}" IS NOT NULL LIMIT {MAX_CATEGORICAL + 1}')
                    vals = [r[0] for r in cur.fetchall()]
                    cat = _categorical(vals, len(vals), n)
                    if cat is not None:
                        values[f"{t}.{c}"] = cat
        return _finish(tables, {"rows": rows, "values": values, "ts_variation": ts_var}, "postgres")
    finally:
        con.close()


def columns_postgres(database_url: str, schema: str = "public") -> Dict[str, List[str]]:
    """{tabel: [kolom]} saja: dipakai menghitung lineage sebelum memilih kolom yang diprofil."""
    con = connect(database_url)
    try:
        cur = con.cursor()
        cur.execute("SELECT c.table_name, c.column_name FROM information_schema.columns c "
                    "JOIN information_schema.tables t USING (table_schema, table_name) "
                    "WHERE c.table_schema = %s AND t.table_type = 'BASE TABLE' "
                    "ORDER BY c.table_name, c.ordinal_position", (schema,))
        out: Dict[str, List[str]] = {}
        for t, c in cur.fetchall():
            out.setdefault(t, []).append(c)
        return out
    finally:
        con.close()


# ---- multi-database -------------------------------------------------------


def namespaced(snaps: Dict[str, dict]) -> dict:
    """{alias: snapshot} -> satu snapshot dengan tabel, FK, dan profil ber-namespace."""
    import copy
    tables: dict = {}
    profile: dict = {"rows": {}, "values": {}, "ts_variation": {}}
    for a, s in sorted(snaps.items()):
        p = prefix(a)
        for t, tbl in s["tables"].items():
            tbl = copy.deepcopy(tbl)
            for fk in tbl["foreign_keys"]:
                fk["ref_table"] = p + fk["ref_table"]    # FK fisik selalu di DB yang sama
            tables[p + t] = tbl
        for kind, m in (s.get("profile") or {}).items():
            profile.setdefault(kind, {}).update({p + k: v for k, v in m.items()})
    return _finish(tables, profile, "+".join(sorted({s["source"] for s in snaps.values()})))


def from_postgres_multi(urls: Dict[str, str], watch: Optional[Dict[str, set]] = None,
                        schema: str = "public") -> dict:
    """Snapshot tiap DB (`urls` dari engine.database_urls), digabung ber-namespace."""
    watch = watch or {}
    return namespaced({
        a: from_postgres(u, schema, {t[len(prefix(a)):]: c for t, c in watch.items()
                                     if t.startswith(prefix(a))})
        for a, u in urls.items()})
