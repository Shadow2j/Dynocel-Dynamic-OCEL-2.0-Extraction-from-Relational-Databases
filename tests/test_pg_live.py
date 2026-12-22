"""Tests against a real PostgreSQL server, in a temporary database that is created and dropped.

Server: env DYNOCEL_TEST_PG_URL (localhost only, the user must be allowed to CREATE DATABASE).
Skipped when it is not set.
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest

psycopg2 = pytest.importorskip("psycopg2")

from dynocel import cli, engine, history

SPEC = """
mapping: mini
version: 1.0.0
source: {databases: {app: MINI_DB_URL}, schema: retail}
history: {app__orders: id}
objects:
  Order: {sql: "SELECT DISTINCT oid('o', id) AS oid FROM app__orders__hist"}
events:
  Create Order:
    sql: "SELECT oid('e_new', id) AS eid, created_at AS time, oid('o', id) AS o FROM app__orders__hist WHERE _ver = 1"
    e2o: [{column: o, type: Order, qualifier: subject}]
  Cancel Order:
    sql: |
      SELECT oid('e_cancel', id) AS eid, updated_at AS time, oid('o', id) AS o
      FROM app__orders WHERE status = 'Cancelled'
    e2o: [{column: o, type: Order, qualifier: subject}]
"""


@pytest.fixture(params=["databases", "database"])
def db(tmp_path, request):
    base = os.environ.get("DYNOCEL_TEST_PG_URL")
    if not base or urlparse(base).hostname not in ("localhost", "127.0.0.1"):
        pytest.skip("needs a local PostgreSQL")
    try:
        admin = psycopg2.connect(base, connect_timeout=3)
    except psycopg2.OperationalError:
        pytest.skip("PostgreSQL is unreachable")
    admin.autocommit = True
    name = f"dynocel_test_{uuid.uuid4().hex[:8]}"
    admin.cursor().execute(f"CREATE DATABASE {name}")
    con = None
    try:
        url = base.rsplit("/", 1)[0] + "/" + name
        con = psycopg2.connect(url)
        con.autocommit = True
        cur = con.cursor()
        cur.execute("""CREATE SCHEMA retail;
            CREATE TABLE retail.orders (id int PRIMARY KEY, code text, status text, warehouse_id int,
                                        created_at timestamptz, updated_at timestamptz);
            INSERT INTO retail.orders SELECT i, 'O-' || i % 3, CASE WHEN i % 2 = 0 THEN 'Open' ELSE 'Cancelled' END,
                   1, timestamptz '2026-01-01 00:00Z' + i * interval '1 hour', '2026-02-01 00:00Z'
            FROM generate_series(1, 20) i""")
        spec = tmp_path / "mini.yaml"
        text = SPEC
        if request.param == "database":       # one DB: table names without a prefix
            text = text.replace("databases: {app: MINI_DB_URL}", "database: MINI_DB_URL").replace("app__", "")
        spec.write_text(text, encoding="utf-8")
        env = tmp_path / "mini.env"
        env.write_text(f"MINI_DB_URL={url}\n", encoding="utf-8")
        yield cur, url, spec, env
    finally:
        if con is not None:
            con.close()
        admin.cursor().execute(f"DROP DATABASE {name} WITH (FORCE)")
        admin.close()


def _check(capsys, spec, env, *flags):
    rc = cli.main(["check", "--spec", str(spec), "--dotenv", str(env),
                   "--state", str(spec.parent / "state"), "--json", *flags])
    assert rc == 0
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_connection_is_read_only(db):
    con = engine.connect(db[1])
    try:
        with pytest.raises(psycopg2.errors.ReadOnlySqlTransaction):
            con.cursor().execute("DELETE FROM retail.orders")
    finally:
        con.close()


def test_schema_check_without_demo_in_other_schema(db, capsys):
    """A spec without source.demo, schema `retail`, value drift through the CLI."""
    cur, _, spec, env = db
    assert _check(capsys, spec, env, "--save")["status"] == "baseline_saved"
    assert _check(capsys, spec, env)["changes"] == []
    cur.execute("INSERT INTO retail.orders VALUES (21, 'O-NEW', 'Refunded', 1, now(), now())")
    r = _check(capsys, spec, env)
    assert [(c["class"], c["kind"], c["target"]) for c in r["changes"]] == \
        [("DRIFT", "VALUE_DRIFT", r["changes"][0]["target"])], r
    assert r["changes"][0]["target"].endswith("orders.status")
    cur.execute("ALTER TABLE retail.orders RENAME COLUMN updated_at TO changed_at")
    assert _check(capsys, spec, env)["status"] == "breaking"


def test_example_database_matches_demo_data(db):
    example = Path(__file__).resolve().parents[1] / "examples" / "orders"
    db[0].execute((example / "db" / "01_schema.sql").read_text(encoding="utf-8"))
    spec = engine.load_spec(example / "orders.yaml")
    live = engine.extract(spec, engine.load_postgres(db[1])).frames
    demo = engine.extract(spec, engine.load_demo(spec)).frames
    assert {k: v.to_csv() for k, v in live.items()} == {k: v.to_csv() for k, v in demo.items()}


def test_pull_records_only_real_changes(db, tmp_path):
    cur, _, path, env = db
    spec, hub = engine.load_spec(path), tmp_path / "hub.sqlite"
    pull = lambda: history.record(spec, engine.load_postgres_multi(spec, env), hub).popitem()[1]  # noqa: E731
    assert pull() == {"I": 20, "U": 0, "D": 0}
    cur.execute("""INSERT INTO retail.orders VALUES (21, 'O-21', 'Open', NULL, now(), now());
                   UPDATE retail.orders SET status = 'Cancelled' WHERE id = 2;
                   DELETE FROM retail.orders WHERE id = 4""")
    assert pull() == {"I": 1, "U": 1, "D": 1}
    assert pull() == {"I": 0, "U": 0, "D": 0}
