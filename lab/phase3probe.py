"""Run with the isolated Phase 3 compose overlay."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4
import httpx
import paho.mqtt.client as mqtt


def sample(name):
    data = json.loads(Path("/app/samples", name + ".json").read_text())
    data["run_id"] = rid
    return data


def send(name):
    topic = "heartbeat" if name == "heartbeat" else "events"
    payload = sample(name)
    if topic == "events":
        payload["event_id"] += suffix
    info = client.publish("gridtrace/v1/simulator/" + topic, json.dumps(payload), qos=1)
    info.wait_for_publish(5)
    assert info.is_published()


suffix = "-" + uuid4().hex[:12]
rid = "P3" + suffix
base = "runs/" + rid
case = base + "/incidents/INC-02"
post = case + "/drafts"
client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="probe" + suffix)
client.username_pw_set("producer", Path("/run/mqkeys/producer").read_text())
ready = Event()
client.on_connect = lambda c, u, f, rc, p: ready.set() if not rc.is_failure else None
client.connect("127.0.0.1", 1883)
client.loop_start()
try:
    assert ready.wait(5)
    with httpx.Client(base_url="http://127.0.0.1:8000/api/v1/", timeout=6, trust_env=False) as api:
        print("batch", rid)
        from identities import services
        services(api)
        reg = sample("register")
        reg["interval_seconds"] = 10
        api.post(base + "/devices", json=reg).raise_for_status()
        for name in ("event", "water", "heartbeat"):
            send(name)
        for _ in range(80):
            if (api.get(case).status_code == 200 and api.get(case).json()["event_count"] == 2
                    and api.get(base + "/connectivity-summary").json()["counts"] == {"ONLINE": 2}):
                break
            time.sleep(.1)
        else:
            raise RuntimeError("MQTT events or heartbeat unavailable")
        ctx = sample("agent-context")
        api.put(base + "/context", json=ctx).raise_for_status()
        body = sample("draft")
        for e in body["evidence"]:
            e["event_id"] += suffix
        with ThreadPoolExecutor(5) as pool:
            results = list(pool.map(lambda _: api.post(post, json=body), range(5)))
        assert sorted(r.status_code for r in results) == [200, 200, 200, 200, 201]
        assert len({r.json()["draft_id"] for r in results}) == 1
        old = results[0].json()
        assert old["status"] == "PENDING_REVIEW" and old["version"] == 1
        assert api.post(post, json=dict(body, source_id="conflict")).status_code == 409
        body["submission_id"] = "SUB-03"
        assert api.post(post, json=dict(body, recommended_id="P2")).status_code == 422
        assert api.post(post, json=dict(body, evidence=body["evidence"][:1])).status_code == 422
        new = api.post(post, json=body).raise_for_status().json()
        assert new["version"] == 2
        assert api.get("drafts/" + old["draft_id"]).json()["status"] == "SUPERSEDED"
        for plan in sample("trial-result")["plans"]:
            assert api.get(case + "/trials/" + plan["trial_id"]).json()["plan"] == plan
        ctx["state_version"] += 1
        assert api.put(base + "/context", json=ctx).json()["expired"] == 1
        assert api.get("drafts/" + new["draft_id"]).json()["status"] == "EXPIRED"
        body["submission_id"] = "SUB-04"
        assert api.post(post, json=body).status_code == 409
        body["state_version"] += 1
        assert api.post(post, json=body).status_code == 409
        for p in body["plans"]:
            p["trial_id"] += "-new"
        assert api.post(post, json=body).json()["version"] == 3
        rows = api.get(post).json()
        assert [r["status"] for r in rows["items"]] == ["PENDING_REVIEW","EXPIRED","SUPERSEDED"]
        api.post(base + "/end").raise_for_status()
        assert api.get(post).json()["items"][0]["status"] == "EXPIRED"
        print("PASS: MQTT 2 events + heartbeat, concurrent POST, duplicate/conflict,"
              " evidence, ranking, 3 versions, 4 trials, expiry and retrial")
finally:
    client.disconnect()
    client.loop_stop()
