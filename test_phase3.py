from concurrent.futures import ThreadPoolExecutor
import json
from copy import deepcopy
import pytest
from fastapi.testclient import TestClient
from main import make_app
from models import EVENT, HEART
from storage import Store
from test_contract_v02 import fixture, ROOT


RUN = "/api/v1/runs/RAIN-002"
CASE = RUN + "/incidents/INC-02"
POST = CASE + "/drafts"


@pytest.fixture
def env(tmp_path):
    clock = [2000]
    db = Store("sqlite:///" + (tmp_path / "drafts.db").as_posix(), lambda: clock[0])
    with TestClient(make_app(db)) as api:
        from test_clients import service_clients
        service_clients(api, db)
        api.post(RUN + "/devices", json=fixture("register")).raise_for_status()
        for name in ("event", "water", "heartbeat"):
            db.ingest(HEART if name == "heartbeat" else EVENT, (ROOT / (name + ".json")).read_bytes())
        yield api, db, clock


def test_v02_concurrent(env):
    api, db, clock = env
    body = fixture("draft")
    with ThreadPoolExecutor(5) as pool:
        rows = list(pool.map(lambda _: api.post(POST, json=body), range(5)))
    assert sorted(r.status_code for r in rows) == [200, 200, 200, 200, 201]
    assert len({r.json()["draft_id"] for r in rows}) == 1
    item = rows[0].json()
    assert dict(item, draft_id="D-02") == fixture("review")
    assert api.get("/api/v1/drafts/" + item["draft_id"]).json() == item
    assert api.post(POST, json=dict(body, source_id="other")).status_code == 409
    assert api.get(CASE + "/trials/T-21").json()["plan"] == body["plans"][0]
    assert api.get(CASE + "/trials/T-22").json()["plan"]["passed"] is False
    assert api.get(CASE + "/trials/absent").status_code == 404
    assert api.post(POST, json=dict(body, submission_id="NEW")).json()["version"] == 2
    assert api.post(POST, json=body).json()["status"] == "SUPERSEDED"
    assert api.get(POST + "?limit=1&offset=1").json()["items"][0]["version"] == 1


@pytest.mark.parametrize("bad", ["measurement", "wrong_event", "early", "load", "failed",
                                 "blocked", "rank", "trial", "plan", "version", "voltage", "meter"])
def test_invalid(env, bad):
    api, _, _ = env
    body = fixture("draft")
    first, second = body["plans"]
    ev = body["evidence"][0]
    if bad == "measurement":
        ev["measurements"]["voltage_v"] = 999
    elif bad == "wrong_event":
        ev["event_id"] = "unknown"
    elif bad == "early":
        ev["checked_at"] = "2000-01-01T00:00:00Z"
    elif bad == "load":
        first["peak_load_pct"] = 101
    elif bad == "failed":
        second["steps"] = first["steps"]
    elif bad == "blocked":
        first["steps"][0]["device_id"] = "SW-03"
    elif bad == "rank":
        body["recommended_id"] = "P2"
    elif bad == "trial":
        second["trial_id"] = first["trial_id"]
    elif bad == "plan":
        second["plan_id"] = "P1"
    elif bad == "version":
        body["ranking_version"] = "v2"
    elif bad == "voltage":
        first["check"]["max_voltage_v"] = 240
    elif bad == "meter":
        first["check"]["device_id"] = "SW-01"
    assert api.post(POST, json=body).status_code == 422
    assert api.get(POST).json()["total"] == 0


def test_atomic_collision(env):
    api, _, _ = env
    body = fixture("draft")
    api.post(POST, json=body).raise_for_status()
    body["plans"][0]["trial_id"] = "NEW"
    body["plans"][1]["reason"] = "different"
    assert api.post(POST, json=dict(body, submission_id="SUB-03")).status_code == 409
    assert api.get(CASE + "/trials/NEW").status_code == 404
    assert api.get(POST).json()["items"][0]["status"] == "PENDING_REVIEW"


def test_no_plan(env):
    api, _, _ = env
    body = fixture("draft")
    body["plans"].pop(0)
    body["recommended_id"] = None
    assert api.post(POST, json=body).json()["status"] == "NO_FEASIBLE_PLAN"


@pytest.mark.parametrize("changes", [{"critical_sites": 2, "restored_users": 1},
                                      {"restored_users": 121}, {"steps": [{"device_id": "SW-01",
                                       "target": "OPEN"}]}, {}])
def test_ranking(env, changes):
    api, _, _ = env
    body = fixture("draft")
    other = dict(deepcopy(body["plans"][0]), plan_id="A", trial_id="T-23", **changes)
    body["plans"].append(other)
    assert api.post(POST, json=body).status_code == 422
    assert api.post(POST, json=dict(body, recommended_id="A")).status_code == 201


@pytest.mark.parametrize("change", ["state", "switch", "source", "point", "end"])
def test_expiry(env, change):
    api, db, clock = env
    ctx = fixture("agent-context")
    api.put(RUN + "/context", json=ctx).raise_for_status()
    body = fixture("draft")
    draft = api.post(POST, json=body).raise_for_status().json()
    if change in ("state", "switch"):
        if change == "state":
            ctx["state_version"] += 1
        else:
            ctx["switches"]["SW-01"] = "OPEN"
        assert api.put(RUN + "/context", json=ctx).json()["expired"] == 1
    elif change == "end":
        api.post(RUN + "/end").raise_for_status()
    else:
        clock[0] += 10
        beat = fixture("heartbeat")
        if change == "point":
            beat["devices"][0]["reporting"] = False
            db.ingest(HEART, json.dumps(dict(beat, sequence=2)).encode())
        clock[0] += 5
        db.sweep()
        db.ingest(HEART, json.dumps(dict(fixture("heartbeat"), sequence=3)).encode())
    assert api.get("/api/v1/drafts/" + draft["draft_id"]).json()["status"] == "EXPIRED"
    assert api.post(POST, json=body).json()["status"] == "EXPIRED"


def test_flood_and_retrial(env):
    api, db, _ = env
    body = fixture("draft")
    assert api.post(POST, json=dict(body, evidence=body["evidence"][:1])).status_code == 422
    api.post(POST, json=body).raise_for_status()
    water = dict(fixture("water"), event_id="EV-203")
    assert db.ingest(EVENT, json.dumps(water).encode()) == "created"
    assert api.get(POST).json()["items"][0]["status"] == "EXPIRED"
    body["submission_id"] = "RETRY"
    body["evidence"].append(dict(body["evidence"][1], event_id="EV-203"))
    assert api.post(POST, json=body).json()["detail"] == "RETRIAL_REQUIRED"
    for p in body["plans"]:
        p["trial_id"] += "-new"
    assert api.post(POST, json=body).status_code == 201


def test_no_restoration(env):
    api, _, _ = env
    body = fixture("draft")
    body["plans"][0].update(restored_users=0, critical_sites=0, check=None)
    assert api.post(POST, json=body).status_code == 422
    body["recommended_id"] = None
    assert api.post(POST, json=body).json()["status"] == "NO_FEASIBLE_PLAN"
