import json
from pathlib import Path
import random
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func
from main import make_app
from models import EVENT, HEART
from storage import Store, conflicts, errors

BASE = "/api/v1"
RUN = BASE + "/runs/RAIN-001"


def example(name):
    return json.loads(Path(f"examples/{name}.json").read_text())


@pytest.fixture
def core(tmp_path):
    clock = [1000]
    db = Store("sqlite:///" + (tmp_path / "data.db").as_posix(), lambda: clock[0])
    with TestClient(make_app(db)) as api:
        from test_clients import service_clients
        service_clients(api, db)
        yield api, db, clock


def send(db, obj, topic=EVENT):
    return db.ingest(topic, json.dumps(obj).encode())


def test_replay(core):
    api, db, _ = core
    sample = example("event")
    reg = example("register")
    entries = [dict(sample, event_id=f"E{i}", measurements={"current_a": i}) for i in range(100)]
    batch = entries + entries[:30]
    random.Random(42).shuffle(batch)
    assert [send(db, item) for item in batch].count("duplicate") == 30
    assert not api.get(BASE + "/events").json()["items"][0]["device_verified"]
    assert api.post(RUN + "/devices", json=reg).status_code == 200
    assert send(db, dict(entries[0], measurements={"current_a": -1})) == "conflict"
    for key in ("run_id", "event_id"):
        assert send(db, {k: v for k, v in sample.items() if k != key}) == "invalid"
    assert db.ingest(EVENT, b"{") == "invalid"
    with db.tx() as c:
        assert c.scalar(select(func.count()).select_from(conflicts)) == 1
        assert c.scalar(select(func.count()).select_from(errors)) == 3
    items = []
    for offset in range(0, 100, 17):
        data = api.get(BASE + f"/events?limit=17&offset={offset}").json()
        assert data["total"] == 100
        items.extend(data["items"])
    assert all(i["device_verified"] for i in items)
    assert {i["event_id"]: i["measurements"] for i in items} == {
        i["event_id"]: i["measurements"] for i in entries}
    assert api.get(BASE + "/events/" + items[0]["id"]).json() == items[0]
    assert api.get(RUN + "/incidents/INC-01/events").json()["total"] == 100
    for item in entries:
        send(db, dict(item, run_id="RAIN-002", event_id="next" + item["event_id"]))
    assert api.get(BASE + "/events").json()["total"] == 200
    assert api.get(BASE + "/incidents").json()["total"] == 2
    assert send(db, dict(entries[0], source_id="other")) == "created"
    assert send(db, dict(sample, incident_id=None, device_id="NEW")) == "created"
    assert not api.get(BASE + "/events?device_id=NEW").json()["items"][0]["device_verified"]
    assert api.get(RUN + "/incidents/INC-01").json()["event_count"] == 101


def test_registration(core):
    api, db, _ = core
    reg = example("register")
    reg["devices"].append(dict(device_id="SW-02", kind="switch", location="B2"))
    assert api.post(RUN + "/devices", json=reg).is_success
    reg["devices"].reverse()
    assert api.post(RUN + "/devices", json=reg).is_success
    reg["devices"][0]["location"] = "A2"
    assert api.post(RUN + "/devices", json=reg).status_code == 409
    assert len(api.get(RUN + "/locations").json()["items"][4]["devices"]) == 3
    assert api.post(RUN + "/end").is_success
    reg["run_id"] = "RAIN-002"
    assert api.post(BASE + "/runs/RAIN-002/devices", json=reg).is_success
    assert api.get(RUN + "/devices/SW-02").json()["location"] == "B2"
    assert api.get(RUN + "/connectivity-summary").json()["phase"] == "ended"


def test_monitor(core):
    api, db, clock = core
    api.post(RUN + "/devices", json=example("register")).raise_for_status()
    send(db, example("event"))
    beat = example("heartbeat")

    def point():
        return api.get(RUN + "/device-status").json()["items"][0]

    def pulse(seq, ok):
        beat["devices"][0]["reporting"] = ok
        return send(db, dict(beat, sequence=seq), HEART)

    assert point()["status"] == "PENDING"
    pulse(1, True)
    assert point()["status"] == "ONLINE"
    for i, status in enumerate(["ONLINE", "DELAYED", "OFFLINE"], 2):
        clock[0] += 5
        pulse(i, False)
        assert point()["status"] == status
    assert pulse(2, True) == "ignored"
    assert point()["last_measurement"]["voltage_v"] == 165.2
    pulse(5, True)
    assert point()["status"] == "ONLINE"
    api.post(RUN + "/pause").raise_for_status()
    clock[0] += 100
    assert point()["status"] == "ONLINE"
    api.post(RUN + "/resume").raise_for_status()
    assert point()["status"] == "ONLINE"
    clock[0] += 15
    db.sweep()
    assert point()["status"] == "UNKNOWN"
    clock[0] += 10
    assert api.get(RUN + "/connectivity-summary").json()["counts"] == {"UNKNOWN": 2}
    pulse(6, True)
    assert point()["status"] == "ONLINE"
    history = api.get(RUN + "/connectivity-logs").json()["items"]
    assert [r["status"] for r in history] == ["OFFLINE", "ONLINE", "SOURCE_DOWN", "SOURCE_UP"]
