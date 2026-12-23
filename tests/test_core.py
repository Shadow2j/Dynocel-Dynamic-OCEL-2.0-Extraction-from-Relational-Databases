"""Contract tests of the core with the `examples/orders` spec, without PostgreSQL."""
from __future__ import annotations

import copy
import json
import re
import shutil
from pathlib import Path

import pandas as pd
import pytest

from dynocel import cli, engine, history, review, trace, validate_ocel

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "orders"


@pytest.fixture()
def app(tmp_path):
    """An editable copy of the example: (spec, state folder, function that changes the demo schema)."""
    d = tmp_path / "app"
    shutil.copytree(EXAMPLE, d, ignore=shutil.ignore_patterns("__pycache__", "output", "*.approved.yaml"))

    def mutate(code: str):
        src = (EXAMPLE / "demo.py").read_text(encoding="utf-8").replace("def build():", "def original():")
        (d / "demo.py").write_text(f"{src}\n\ndef build():\n    data = original()\n{code}\n    return data\n",
                                   encoding="utf-8")
    return d / "orders.yaml", tmp_path / "state", mutate


@pytest.fixture()
def spec():
    return engine.load_spec(EXAMPLE / "orders.yaml")


def _json(capsys, *args):
    capsys.readouterr()
    assert cli.main([str(a) for a in args]) == 0
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


# ---- spec --------------------------------------------------------------------
@pytest.mark.parametrize("change,message", [
    (lambda s: s.pop("events"), "missing required key: events"),
    (lambda s: s.update(spec_format=2), "spec_format 2 is not supported"),
    (lambda s: s["source"].update(databases={"a": "A_URL"}), "source: use either"),
    (lambda s: s["events"]["Cancel Order"].update(e2o=[]), "events.Cancel Order: missing e2o"),
    (lambda s: s["o2o"][0].update(target="Orderr"), "object type 'Orderr' is not defined"),
])
def test_invalid_spec_names_the_problem(spec, change, message):
    change(spec)
    assert any(message in e for e in engine.check_spec(spec)), engine.check_spec(spec)


@pytest.mark.parametrize("sql,ok", [
    ("SELECT * FROM t", False), ("SELECT h.*, 1 AS x FROM t h", False), ("SELECT a, h.* FROM t h", False),
    ("SELECT COUNT(*) AS oid FROM t", True), ("SELECT a, b * c AS oid FROM t", True)])
def test_star_rejected(sql, ok):
    s = {"mapping": "m", "version": "1.0.0", "objects": {"X": {"sql": sql}}, "events": {}}
    assert (not engine.check_spec(s)) == ok


def test_single_and_multi_database_names(monkeypatch):
    monkeypatch.setenv("X_URL", "x")
    monkeypatch.setenv("Y_URL", "y")
    assert engine.database_urls({"source": {"database": "X_URL"}}) == {"": "x"}
    assert engine.database_urls({"source": {"databases": {"a": "X_URL", "b": "Y_URL"}}}) == {"a": "x", "b": "y"}
    assert set(engine.namespaced({"": {"t": 1}})) == {"t"}
    assert set(engine.namespaced({"a": {"t": 1}, "b": {"t": 2}})) == {"a__t", "b__t"}
    with pytest.raises(engine.SpecError, match="has no source.database"):
        engine.database_urls({"source": {}})


# ---- extraction ---------------------------------------------------------------
def test_extract_content_and_determinism(spec):
    data = engine.load_demo(spec)
    r = engine.extract(spec, data)
    validate_ocel.validate_or_raise(r.frames)
    assert r.frames["events"]["ocel:activity"].value_counts().to_dict() == \
        {"Create Order": 3, "Receive Payment": 2, "Cancel Order": 1}
    assert r.pruned == {"Customer": 1}
    shuffled = {t: df.iloc[::-1].reset_index(drop=True) for t, df in data.items()}
    again = engine.extract(spec, shuffled)
    assert all(r.frames[k].equals(again.frames[k]) for k in r.frames)


def test_tenant_isolation(spec):
    data = engine.load_demo(spec)
    ids = [set(engine.extract(spec, data, tenant=t).frames["objects"]["ocel:oid"]) for t in (1, 2)]
    assert ids == [{"cus_1", "so_1", "so_2", "pay_1"}, {"cus_2", "so_3", "pay_2"}]


def test_lineage_needs_only_column_names(spec):
    data = engine.load_demo(spec)
    lineage, broken = engine.spec_lineage(spec, {t: list(df.columns) for t, df in data.items()})
    assert not broken and lineage == engine.extract(spec, data).lineage
    assert lineage["events.Cancel Order"] == {"orders": ["id", "status", "updated_at"]}


def test_broken_rule_is_reported_not_raised(spec):
    cols = {t: list(df.columns) for t, df in engine.load_demo(spec).items()}
    cols["payments"].remove("paid_at")
    _, broken = engine.spec_lineage(spec, cols)
    assert list(broken) == ["events.Receive Payment"]


def test_log_without_relations_is_invalid(spec):
    f = dict(engine.extract(spec, engine.load_demo(spec)).frames)
    f["relations"] = f["relations"].iloc[0:0]
    with pytest.raises(ValueError, match="events without an E2O relation"):
        validate_ocel.validate_or_raise(f)


# ---- history -----------------------------------------------------------------
def test_history_keeps_deleted_rows(spec, tmp_path):
    data, hub = engine.load_demo(spec), tmp_path / "hub.sqlite"
    history.record(spec, data, hub, "2026-02-01")
    after = {**data, "orders": data["orders"].query("id != 2")}
    assert history.record(spec, after, hub, "2026-02-02") == {"orders": {"I": 0, "U": 0, "D": 1}}
    ev = engine.extract(spec, after, history=hub).frames["events"].set_index("ocel:eid")["ocel:timestamp"]
    assert str(ev["e_delete_2"]).startswith("2026-02-02") and {"e_order_2", "e_cancel_2"} <= set(ev.index)


def test_null_in_other_row_is_not_a_change(tmp_path):
    s, hub = {"history": {"t": "id"}}, tmp_path / "h.sqlite"
    history.record(s, {"t": pd.DataFrame({"id": [1, 2], "wh": [5, 6]})}, hub, "2026-01-01")
    r = history.record(s, {"t": pd.DataFrame({"id": [1, 2, 3], "wh": [5, 7, None]})}, hub, "2026-01-02")
    assert r == {"t": {"I": 1, "U": 1, "D": 0}}


# ---- schema changes and review ------------------------------------------------
def test_only_filter_columns_are_watched(spec):
    cols = {t: list(df.columns) for t, df in engine.load_demo(spec).items()}
    watch = {t: c for t, c in review.filter_watch(spec, cols).items() if c}
    assert watch == {"orders": {"status"}}


def test_review_rename_cycle(app, capsys):
    path, state, mutate = app
    args = ("--spec", path, "--state", state, "--demo")
    assert _json(capsys, "check", *args, "--save", "--json")["status"] == "baseline_saved"
    before = engine.extract(engine.load_spec(path), engine.load_demo(engine.load_spec(path))).frames
    mutate("    data['payments'] = data['payments'].rename(columns={'order_code': 'order_ref'})"
           ".assign(memo=['x', 'y'])")
    assert _json(capsys, "check", *args, "--json")["status"] == "breaking"

    props = {p["ops"][0]["to"]: p for p in _json(capsys, "review", "propose", *args)["proposals"]}
    assert {k: p["verification"]["ok"] for k, p in props.items()} == {"order_ref": True, "memo": False}
    assert "error" in _json(capsys, "review", "approve", props["memo"]["id"], *args)
    assert "error" in _json(capsys, "review", "reject", props["memo"]["id"], *args)      # no reason
    done = _json(capsys, "review", "approve", props["order_ref"]["id"], *args, "--reviewer", "tester")
    assert done["version"] == "1.0.1" and done["baseline_updated"]

    st = review.State(path, state, demo=True)
    active = review.load_active_spec(st)
    after = engine.extract(active, engine.load_demo(active)).frames
    assert all(before[k].equals(after[k]) for k in before)
    # demo decisions do not touch the live spec
    live = review.State(path, state)
    assert not live.overlay.exists() and review.load_active_spec(live)["version"] == "1.0.0"
    st.overlay.unlink()          # rollback
    assert review.load_active_spec(st)["version"] == "1.0.0"


def test_new_table_proposal_uses_declared_keys(app, capsys):
    path, state, mutate = app
    args = ("--spec", path, "--state", state, "--demo")
    _json(capsys, "check", *args, "--save", "--json")
    mutate("""    ship = pd.DataFrame([{'id': 1, 'tenant_id': 1, 'order_id': 1, 'created_at': ts('2026-01-06 12:00')}])
    ship.attrs = {'primary_key': ['id'], 'foreign_keys': [
        {'columns': ['order_id'], 'ref_table': 'orders', 'ref_columns': ['id']}]}
    data['shipments'] = ship""")
    props = _json(capsys, "review", "propose", *args)["proposals"]
    add = next(p for p in props if p["ops"][0]["op"] == "add_table")
    assert add["verification"]["ok"], add["verification"]
    assert add["verification"]["counts"]["new_event_types"] == {"Shipment Created": 1}
    assert add["ops"][0]["tenant_filter"] == "tenant_id = :tenant"
    # the FK reaches Order although its rule reads orders__hist
    assert [(r["source"], r["target"]) for r in add["ops"][0]["o2o"]] == [("Shipment", "Order")]


def test_stale_rename_does_not_hide_breaking(spec):
    from dynocel import snapshot
    data = engine.load_demo(spec)
    active = review.apply_ops(copy.deepcopy(spec), [
        {"op": "rename_column", "table": "payments", "from": "order_code", "to": "order_ref"}])
    now = snapshot.from_frames({**data, "payments": data["payments"].drop(columns="order_code")})
    report = review.impact_report(active, snapshot.from_frames(data), now)
    assert ("BREAKING", "order_code") in {(r["class"], r["change"]["column"]) for r in report}


# ---- CLI -----------------------------------------------------------------------
def test_run_and_trace(app, capsys):
    pytest.importorskip("pm4py")
    path, state, _ = app
    summary = state / "s.json"
    assert cli.main(["run", "--spec", str(path), "--state", str(state), "--demo", "--summary", str(summary)]) == 0
    assert json.loads(summary.read_text(encoding="utf-8"))["n_events"] == 6
    log = state / "demo" / "orders.sqlite"
    t = _json(capsys, "trace", "--db", log, "--oid", "so_1", "--json")
    assert [e["activity"] for e in t["timeline"]] == ["Create Order", "Receive Payment"]
    assert trace.trace_object(log, prefer=("Payment",))["oid"] == "pay_1"


def test_cli_errors_are_short(app, capsys, monkeypatch):
    path, state, _ = app
    monkeypatch.delenv("APP_DB_URL", raising=False)
    assert cli.main(["check", "--spec", str(path), "--state", str(state)]) == 2
    assert "APP_DB_URL" in capsys.readouterr().err
    assert cli.main(["no-such-command"]) == 2
    assert cli.main(["run", "--spec", str(path.with_name("nope.yaml"))]) == 2
    assert "nope.yaml" in capsys.readouterr().err
    monkeypatch.setenv("APP_DB_URL", "postgresql://u:secret@localhost:1/x")
    assert cli.main(["check", "--spec", str(path), "--state", str(state)]) == 2
    err = capsys.readouterr().err
    assert "cannot connect to the database" in err and "secret" not in err


def test_review_text_output(app, capsys):
    path, state, mutate = app
    args = ["--spec", str(path), "--state", str(state), "--demo"]
    cli.main(["check", *args, "--save"])
    mutate("    data['payments'] = data['payments'].rename(columns={'order_code': 'order_ref'})")
    pid = _json(capsys, "review", "propose", *args)["proposals"][0]["id"]
    assert cli.main(["review", "list", "--text", *args]) == 0
    out = capsys.readouterr().out
    assert pid in out and "pending" in out and "ok   SQL can run" in out
    cli.main(["review", "approve", pid, "--text", *args])
    assert "approved: Map new column payments.order_ref" in capsys.readouterr().out
    cli.main(["review", "approve", pid, "--text", *args])
    assert capsys.readouterr().out.startswith("ERROR: Proposal not found")


def test_json_export_keeps_changes_without_initial_value(app, tmp_path):
    path, state, _ = app
    out = tmp_path / "log.json"
    assert cli.main(["run", "--spec", str(path), "--state", str(state), "--demo", "--json", str(out)]) == 0
    changes = [(o["id"], a["value"]) for o in json.loads(out.read_text(encoding="utf-8"))["objects"]
               for a in o.get("attributes", []) if not a["time"].startswith("1970")]
    assert changes == [("so_2", "Cancelled")]


def test_core_has_no_application_names():
    bad = re.compile(r"koperasi|kop\.env|\balur\b|\bpos\b|zava|salesorder", re.I)
    hits = [f"{p.name}:{i}" for p in (ROOT / "dynocel").glob("*.py")
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if bad.search(line)]
    assert not hits, hits
