"""REST API tests: the `tickets` example (activities) and the `orders` example in demo mode. No PostgreSQL."""
from __future__ import annotations

import datetime as dt
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dynocel import activities, cli, engine, server

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
SECRET, OTHER = "s" * 16, "o" * 16
SAMPLE = json.loads((EXAMPLES / "tickets" / "activities.json").read_text(encoding="utf-8"))
BASE = "/api/v1/mappings/tickets"


def _client(tmp_path, example, demo=False):
    specs = tmp_path / "specs"
    shutil.copytree(EXAMPLES / example, specs, ignore=shutil.ignore_patterns("output", "__pycache__", "*.approved.yaml"))
    app = server.create_app(specs, tmp_path / "state", server.parse_keys(f"app:{SECRET}:*; other:{OTHER}:else"), demo=demo)
    return TestClient(app, headers={"X-API-Key": SECRET})


@pytest.fixture()
def api(tmp_path):
    return _client(tmp_path, "tickets")


def _created(**change):
    return {"type": "ticket.created", "occurred_at": "2026-03-02T08:00:00Z",
            "data": {"ticket_id": 1, "customer_id": "c", "subject": "s"}, **change}


def test_send_extract_read(api):
    assert api.post(f"{BASE}/activities", json=SAMPLE).json() == {"received": 4, "stored": 4, "duplicates": 0}
    s = api.post(f"{BASE}/extract").json()
    assert s["events_per_activity"] == {"Create Ticket": 2, "Assign Ticket": 1, "Close Ticket": 1}
    assert s["objects_per_type"] == {"Ticket": 2, "Customer": 2, "Agent": 1}
    assert not {"sqlite", "json"} & set(s) and api.get(f"{BASE}/summary").json() == s
    t = api.get(f"{BASE}/trace", params={"oid": "ticket_1"}).json()["timeline"]
    assert [e["activity"] for e in t] == ["Create Ticket", "Assign Ticket", "Close Ticket"]
    log = api.get(f"{BASE}/log", params={"format": "json"}).json()
    assert {e["id"]: e["time"][:19] for e in log["events"]}["a3"] == "2026-03-02T09:30:00"      # +07:00 -> UTC
    assert api.get(f"{BASE}/log").content.startswith(b"SQLite format 3")
    assert api.get(f"{BASE}/trace", params={"oid": "nope"}).status_code == 404


def test_same_activity_twice_is_stored_once(api):
    api.post(f"{BASE}/activities", json=SAMPLE)
    assert api.post(f"{BASE}/activities", json=SAMPLE).json()["duplicates"] == 4
    assert api.post(f"{BASE}/activities", json=[_created(), _created()]).json()["stored"] == 1      # no id
    r = api.post(f"{BASE}/activities", json=[_created(id="new"), _created(id="a1")])
    assert r.status_code == 409 and "a1" in r.json()["detail"]
    assert api.post(f"{BASE}/activities", json=_created(id="new")).json()["stored"] == 1      # the batch was rolled back


@pytest.mark.parametrize("bad,message", [
    (_created(type="ticket.lost"), "unknown activity type"),
    (_created(data={"ticket_id": 1}), "missing field(s): customer_id, subject"),
    (_created(data={**_created()["data"], "Subject": "x"}), "only in case"),
    (_created(data={**_created()["data"], "actor": "x"}), "reserved"),
    (_created(data={**_created()["data"], "n": 2**63}), "64 bits"),
    (_created(occurred_at="0001-01-01T00:00:00Z"), "out of range"),
    (_created(occurred_at="2026-03-02T08:00:00"), "timezone"),
    (_created(extra=1), "extra"),
])
def test_bad_activities_are_refused_and_do_not_block_extraction(api, bad, message):
    api.post(f"{BASE}/activities", json=SAMPLE)
    r = api.post(f"{BASE}/activities", json=[_created(id="good"), bad])
    assert r.status_code == 422 and message in r.text, r.text
    assert api.post(f"{BASE}/activities", json=SAMPLE).json()["duplicates"] == 4


@pytest.mark.parametrize("value", ["NaN", "1e999", '"\\ud800"'])
def test_values_that_sqlite_cannot_hold(api, value):
    body = json.dumps(_created()).replace('"s"', value)
    r = api.post(f"{BASE}/activities", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 422, r.text


def test_new_fields_are_accepted_and_reported_by_schema_check(api, tmp_path):
    api.post(f"{BASE}/activities", json=SAMPLE)
    assert api.get(f"{BASE}/schema-check").json()["status"] == "baseline_saved"
    big = 2**53 + 1
    api.post(f"{BASE}/activities", json=_created(data={**_created()["data"], "ticket_id": big, "channel": "chat"}))
    changes = api.get(f"{BASE}/schema-check").json()["changes"]
    assert [c["target"] for c in changes] == ["ticket_created.channel"]
    api.post(f"{BASE}/extract")
    assert api.get(f"{BASE}/trace", params={"oid": f"ticket_{big}"}).status_code == 200      # not rounded


def test_keys(api):
    paths = ["/api/v1/mappings", f"{BASE}/proposals"]
    assert all(api.get(p, headers={"X-API-Key": "x"}).status_code == 401 for p in paths)
    assert api.get("/api/v1/mappings", headers={"X-API-Key": OTHER}).json() == []
    assert api.get(f"{BASE}/proposals", headers={"X-API-Key": OTHER}).status_code == 404
    assert api.get("/health", headers={"X-API-Key": ""}).status_code == 200
    assert [m["mapping"] for m in api.get("/api/v1/mappings").json()] == ["tickets"]


@pytest.mark.parametrize("text", ["", "app", "app:short:*", "app::*", f"app:{SECRET}"])
def test_bad_key_settings_stop_the_server_without_showing_the_secret(text):
    with pytest.raises(engine.SpecError) as e:
        server.parse_keys(text)
    assert SECRET not in str(e.value)


def test_failed_extraction_keeps_the_previous_log(api, tmp_path):
    r = api.post(f"{BASE}/extract")
    assert r.status_code == 422 and "no events" in r.json()["detail"]
    assert api.get(f"{BASE}/log").status_code == 404
    api.post(f"{BASE}/activities", json=SAMPLE)
    before = api.post(f"{BASE}/extract").json()
    spec = tmp_path / "specs" / "tickets.yaml"
    spec.write_text(spec.read_text(encoding="utf-8").replace("AS time, resolution", "AS time, nope AS resolution"), encoding="utf-8")
    r = api.post(f"{BASE}/extract")
    assert r.status_code == 422 and "Close Ticket" in r.json()["detail"]
    assert api.get(f"{BASE}/summary").json() == before
    spec.write_text("mapping: tickets", encoding="utf-8")
    assert TestClient(api.app, raise_server_exceptions=False, headers=api.headers).get(f"{BASE}/proposals").status_code == 500


def test_limits(api):
    assert api.post(f"{BASE}/activities", json=[_created()] * 1001).status_code == 413
    assert api.post(f"{BASE}/activities", content=b" " * (server.MAX_BODY + 1)).status_code == 413
    assert api.post(f"{BASE}/activities", content=iter([b"[]"])).status_code == 411
    assert api.post(f"{BASE}/extract", json={"tenant": "../x"}).status_code == 422
    assert api.post(f"{BASE}/extract", json={"pull": True}).status_code == 422


def test_parallel_senders(tmp_path):
    types = {"t": ["n"]}
    at = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)

    def send(n):
        item = {"id": f"i{n % 40}", "type": "t", "occurred_at": at, "actor": None, "data": {"n": n % 40}}
        return activities.store(types, tmp_path / "a.sqlite", [item])

    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(send, range(120)))
    assert sum(r["stored"] for r in res) == 40
    assert len(activities.load(types, tmp_path / "a.sqlite")["t"]) == 40


def test_database_mapping_tenant_and_review(tmp_path):
    api, base = _client(tmp_path, "orders", demo=True), "/api/v1/mappings/orders"
    assert {m["mapping"] for m in api.get("/api/v1/mappings").json()} == {"first", "orders"}
    assert api.post(f"{base}/extract", json={"tenant": "2"}).json()["n_events"] == 2
    assert api.post(f"{base}/extract").json()["n_events"] == 6
    assert api.get(f"{base}/summary", params={"tenant": "2"}).json()["n_events"] == 2      # kept apart
    assert api.post(f"{base}/activities", json=_created()).status_code == 409
    assert api.post(f"{base}/proposals/detect").status_code == 409      # no baseline yet
    api.post(f"{base}/schema-baseline")
    demo = tmp_path / "specs" / "demo.py"
    demo.write_text(demo.read_text(encoding="utf-8").replace('"order_code"', '"order_ref"'), encoding="utf-8")
    assert api.get(f"{base}/schema-check").json()["status"] == "breaking"
    assert api.post(f"{base}/extract").status_code == 422
    first, *rest = api.post(f"{base}/proposals/detect").json()["proposals"]
    assert api.post(f"{base}/proposals/{first['id']}/reject", json={"reviewer": "ani", "reason": ""}).status_code == 422
    done = api.post(f"{base}/proposals/{first['id']}/approve", json={"reviewer": "--spec=x"}).json()
    assert done["ok"] and done["proposal"]["reviewer"] == "--spec=x"
    assert api.post(f"{base}/extract").json()["n_events"] == 6
    assert api.post(f"{base}/proposals/{first['id']}/approve", json={"reviewer": "ani"}).status_code == 409


@pytest.mark.parametrize("types,message", [
    ({}, "at least one"), ({"a": "x"}, "list of field names"), ({"a": ["actor"]}, "added automatically"),
    ({"a.b": [], "a_b": []}, "both become table"), ({"a": ["x", "X"]}, "duplicate field")])
def test_source_activities_is_checked(types, message):
    assert any(message in e for e in activities.check_source(types))


def test_command_line_reads_the_same_activities(api, tmp_path, capsys):
    api.post(f"{BASE}/activities", json=SAMPLE)
    assert cli.main(["run", "--spec", str(tmp_path / "specs" / "tickets.yaml"), "--state", str(tmp_path / "state")]) == 0
    assert "source: activities" in capsys.readouterr().out
