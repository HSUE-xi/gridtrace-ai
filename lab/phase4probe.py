"""Two real operators race over HTTP on MQTT-fed synthetic incidents."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
from threading import Barrier, Event
import time
from uuid import uuid4

import httpx
import paho.mqtt.client as mqtt
from identities import lab_login


def sample(name):
    return json.loads(Path("/app/samples", name + ".json").read_text())


def identity(api, admin, name, role):
    creds = dict(username=name, password=secrets.token_urlsafe(32))
    api.post("accounts", headers=admin, json=dict(creds, role=role)).raise_for_status()
    response = api.post("auth/login", json=creds).raise_for_status()
    return {"Authorization": "Bearer " + response.json()["access_token"]}


def run(api, client):
    suffix = "-" + uuid4().hex[:10]
    rid = "P4" + suffix
    print("batch", rid)
    admin = lab_login(api, "labadmin")
    agent = lab_login(api, "agent")
    sim = lab_login(api, "simulator")
    a, b, viewer = [identity(api, admin, name + suffix, role) for name, role in
                    [("a", "operator"), ("b", "operator"), ("v", "viewer")]]
    base = "runs/" + rid
    reg = dict(sample("register"), run_id=rid, interval_seconds=15)
    api.post(base + "/devices", headers=sim, json=reg).raise_for_status()
    ctx = dict(sample("agent-context"), run_id=rid)
    api.put(base + "/context", headers=sim, json=ctx).raise_for_status()

    def send(topic, data):
        info = client.publish("gridtrace/v1/simulator/" + topic, json.dumps(data), qos=1)
        info.wait_for_publish(4)
        assert info.is_published()

    def prepare(i):
        iid = "INC-" + str(i)
        path = base + "/incidents/" + iid
        body = dict(sample("draft"), run_id=rid, incident_id=iid)
        for e, name in zip(body["evidence"], ["event", "water"]):
            e["event_id"] += suffix + "-" + str(i)
            send("events", dict(sample(name), run_id=rid, incident_id=iid, event_id=e["event_id"]))
        send("heartbeat", dict(sample("heartbeat"), run_id=rid, sequence=i))
        for _ in range(100):
            if (api.get(path, headers=viewer).json().get("event_count") == 2
                    and api.get(base + "/connectivity-summary", headers=viewer).json()["counts"] == {"ONLINE": 2}):
                break
            time.sleep(.05)
        else:
            raise RuntimeError("Missing events or heartbeat")
        d = api.post(path + "/drafts", headers=agent, json=body).raise_for_status().json()
        return "drafts/" + d["draft_id"] + "/decisions"

    approve, reject = sample("decision"), sample("return")
    path = prepare(1)
    assert api.post(path, json=approve).status_code == 401
    for h in (viewer, agent, sim, admin):
        assert api.post(path, headers=h, json=approve).status_code == 403
    assert api.post(path, headers=a, json=dict(approve, plan_id="P2")).status_code == 422
    receipt = api.post(path, headers=a, json=approve).raise_for_status().json()
    assert receipt["status"] == "STANDBY"
    assert api.post(path, headers=b, json=reject).status_code == 409
    path = prepare(2)
    assert api.post(path, headers=b, json=dict(reject, reason=" ")).status_code == 422
    assert api.post(path, headers=b, json=reject).json()["status"] == "RETURNED"
    assert api.get(path[:-1], headers=agent).json()["reason"] == reject["reason"]
    path = prepare(3)
    gate = Barrier(2)

    def decide(pair):
        gate.wait(timeout=5)
        return api.post(path, headers=pair[0], json=pair[1])

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(decide, [(a, approve), (b, reject)]))
    assert sorted(r.status_code for r in responses) == [201, 409]
    assert len({r.json()["status"] for r in responses}) == 1
    print("race 201/409", responses[0].json()["status"])
    path = prepare(4)
    api.put(base + "/context", headers=sim, json=dict(ctx, state_version=12)).raise_for_status()
    stale = api.post(path, headers=a, json=approve)
    assert stale.status_code == 409 and stale.json()["status"] == "EXPIRED"
    api.post("accounts/a" + suffix + "/revoke", headers=admin).raise_for_status()
    assert api.get("auth/me", headers=a).status_code == 401
    api.post("auth/logout", headers=b).raise_for_status()
    assert api.get("auth/me", headers=b).status_code == 401
    api.post(base + "/end", headers=sim).raise_for_status()
    for prefix in ("a", "b", "v"):
        api.patch("accounts/" + prefix + suffix, headers=admin, json={"enabled": False}).raise_for_status()
    for h in (sim, agent, admin):
        api.post("auth/logout", headers=h).raise_for_status()
    print("PASS: 4 drafts, 3 decisions, 1 expired, sessions revoked or logged out")


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="p4-" + uuid4().hex[:10])
client.username_pw_set("producer", Path("/run/mqkeys/producer").read_text())
ready = Event()
client.on_connect = lambda c, u, f, rc, p: ready.set() if not rc.is_failure else None
client.connect("127.0.0.1", 1883)
client.loop_start()
try:
    assert ready.wait(5)
    with httpx.Client(base_url="http://127.0.0.1:8000/api/v1/", timeout=15, trust_env=False) as api:
        run(api, client)
finally:
    client.disconnect()
    client.loop_stop()
