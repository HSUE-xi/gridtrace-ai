"""Validate shared fixtures without external services or a persistent database."""
import json
from pathlib import Path
from datetime import datetime
from fastapi.testclient import TestClient
from main import make_app
from models import EVENT, HEART
from storage import Store

ROOT = Path(__file__).resolve().parent / "examples" / "v0.2"


def fixture(name):
    return json.loads((ROOT / (name + ".json")).read_text(encoding="utf8"))


def capture(path):
    clock = [datetime.fromisoformat(fixture("event")["occurred_at"]).timestamp()]
    db = Store("sqlite:///" + path.as_posix(), lambda: clock[0])
    base = "/api/v1/runs/RAIN-002"
    with TestClient(make_app(db)) as api:
        from test_clients import service_clients
        service_clients(api, db)
        api.post(base + "/devices", json=fixture("register")).raise_for_status()
        for name in ("event", "water", "heartbeat"):
            topic = HEART if name == "heartbeat" else EVENT
            result = db.ingest(topic, (ROOT / (name + ".json")).read_bytes())
            assert result == ("heartbeat" if topic == HEART else "created")
            clock[0] += 1
        routes = ["/api/v1/events?run_id=RAIN-002", "/api/v1/incidents?run_id=RAIN-002",
                  "/api/v1/runs"] + [base + "/" + part for part in
                  ("devices", "locations", "device-status", "connectivity-summary",
                   "connectivity-logs", "incidents/INC-02")]
        return {route: api.get(route).raise_for_status().json() for route in routes}


def test_frontend_snapshot(tmp_path):
    result = capture(tmp_path / "contract.db")
    expected = fixture("responses")
    for data in (result, expected):
        events = data["/api/v1/events?run_id=RAIN-002"]
        assert events["total"] == 2
        for event in events["items"]:
            assert event.pop("id") and event["device_verified"]
    assert result == expected


def test_handoff():
    data = {p.stem: fixture(p.stem) for p in ROOT.glob("*.json")}
    assert {x["run_id"] for x in data.values() if "run_id" in x} == {"RAIN-002"}
    event, req, pred = map(fixture, ("event", "model-request", "model-result"))
    for k in ("source_id", "event_id", "waveform_ref", "incident_id"):
        assert event[k] == req[k] == pred[k]
    assert len(req["voltage_v"]) == len(req["current_a"]) == req["sample_rate_hz"] // 60
    assert abs(sum(pred["probabilities"].values()) - 1) < 1e-6
    assert max(pred["probabilities"].values()) == pred["confidence"] < .6
    assert pred["cause"] == "UNKNOWN"
    ctx, trial, result, draft = map(fixture, ("agent-context", "trial-request", "trial-result", "draft"))
    assert ctx["blocked_devices"] == trial["excluded_devices"]
    assert trial["request_id"] == result["request_id"]
    assert ctx["state_version"] == trial["state_version"] == result["state_version"] == draft["state_version"]
    assert draft["plans"] == result["plans"] and draft["evidence"] == trial["evidence"]
    assert [e["event_id"] for e in draft["evidence"]] == [event["event_id"], fixture("water")["event_id"]]
    review, decision, approved, execute = map(fixture, ("review", "decision", "approved", "execute"))
    assert draft.items() <= review.items()
    assert decision.items() <= approved.items() and approved["status"] == "STANDBY"
    assert review["version"] == decision["version"] == execute["version"]
    assert execute["plan_id"] == decision["plan_id"] == draft["recommended_id"]
    plan, = [p for p in draft["plans"] if p["passed"] and p["plan_id"] == execute["plan_id"]]
    final = fixture("verification")
    cmd_ids = set()
    for n, step in enumerate(plan["steps"], 1):
        suffix = "" if n == 1 else f"-{n}"
        cmd, reply = fixture("command" + suffix), fixture("reply" + suffix)
        assert step.items() <= cmd.items() <= reply.items()
        assert cmd["step"] == n and cmd["execution_id"] == final["execution_id"]
        assert cmd["command_id"] not in cmd_ids
        cmd_ids.add(cmd["command_id"])
        assert step["device_id"] not in ctx["blocked_devices"]
        assert reply["actual"] == final["switches"][step["device_id"]] == step["target"]
        assert reply["completed_at"] < final["observed_at"]
    assert fixture("query").items() <= fixture("command").items()
    check = plan["check"]
    reading, = final["measurements"]
    assert reading["device_id"] == check["device_id"]
    assert check["min_voltage_v"] <= reading["voltage_v"] <= check["max_voltage_v"]
