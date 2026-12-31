"""Run only in the dedicated Compose lab, through real HTTP and MQTT."""
import json
import random
import statistics
import time
import uuid
from pathlib import Path
from threading import Event
import httpx
import paho.mqtt.client as mqtt

import sys
sys.path.insert(0, "/app")
from identities import services
api = httpx.Client(base_url="http://127.0.0.1:8000/api/v1/", trust_env=False, timeout=5)
services(api)
ready = Event()
client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="gt-test-" + uuid.uuid4().hex[:10])
client.username_pw_set("producer", Path("/run/mqkeys/producer").read_text())
client.on_connect = lambda c, u, flags, rc, props: ready.set() if not rc.is_failure else None
client.connect("127.0.0.1", 1883)
client.loop_start()
assert ready.wait(6)
assert api.get("/../../health").raise_for_status().json()["mqtt"]


def sample(name):
    return json.loads(Path("/app/samples", name + ".json").read_text())


def send(data, channel="events"):
    payload = data if isinstance(data, bytes) else json.dumps(data).encode()
    info = client.publish("gridtrace/v1/simulator/" + channel, payload, qos=1, retain=False)
    info.wait_for_publish(3)
    assert info.is_published()


def until(fetch, check, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = fetch()
        if check(value):
            return value
        time.sleep(.05)
    raise AssertionError("Condition not met in time")


def get(path):
    return api.get(path).raise_for_status().json()


def run(stress):
    rid = ("LOAD-" if stress else "CHECK-") + uuid.uuid4().hex[:10]
    print("run", rid)
    path = "runs/" + rid + "/"
    reg = dict(sample("register"), run_id=rid, interval_seconds=2)
    api.post(path + "devices", json=reg).raise_for_status()
    assert api.post(path + "devices", json=reg).status_code == 200
    assert api.post(path + "devices", json=dict(reg, interval_seconds=4)).status_code == 409
    hb = dict(sample("heartbeat"), run_id=rid)
    seq = 0

    def beat():
        nonlocal seq
        seq += 1
        send(dict(hb, sequence=seq), "heartbeat")

    def online():
        return get(path + "connectivity-summary")["counts"] == {"ONLINE": 2}

    beat()
    until(online, bool)
    count = 600 if stress else 100
    original = [dict(sample("event" if i % 2 == 0 else "water"),
                     run_id=rid, event_id=f"{rid}-{i}") for i in range(count)]
    batch = original.copy()
    if not stress:
        batch += original[:30]
        random.Random(42).shuffle(batch)
    timings, queries = [], []
    start = time.monotonic()
    for i, msg in enumerate(batch):
        if stress:
            time.sleep(max(0, start + i / 10 - time.monotonic()))
            if i % 20 == 0:
                beat()
        sent = time.monotonic()
        send(msg)
        if stress:
            deadline = sent + 3
            while time.monotonic() < deadline:
                before = time.monotonic()
                total = get("events?limit=1&run_id=" + rid)["total"]
                queries.append((time.monotonic() - before) * 1000)
                if total == i + 1:
                    break
                time.sleep(.005)
            assert total == i + 1
            timings.append((time.monotonic() - sent) * 1000)
    if stress:
        time.sleep(max(0, start + 60 - time.monotonic()))
        print("seconds", round(time.monotonic() - start, 2))
        for label, vals in [("publish_to_visible", timings), ("http_query", queries)]:
            print(label, "n", len(vals), "mean_ms", round(statistics.mean(vals), 2),
                  "p95_ms", round(statistics.quantiles(vals, n=100)[94], 2))
    else:
        send(dict(original[0], measurements={"current_a": 999}))
        send(b"{")
        send({"run_id": rid})
        beat()
    result = until(lambda: get("events?limit=1000&run_id=" + rid), lambda r: r["total"] == count)
    expected = {o["event_id"]: o for o in original}
    for item in result["items"]:
        assert item["device_verified"]
        msg = expected.pop(item["event_id"])
        for key, val in msg.items():
            if key == "occurred_at":
                from datetime import datetime
                assert datetime.fromisoformat(item[key]) == datetime.fromisoformat(val)
            else:
                assert item[key] == val
    assert not expected
    assert get(path + "incidents/INC-02")["event_count"] == count
    if not stress:
        until(lambda: get(path + "connectivity-summary"), lambda r: r["source_down"])
        assert get(path + "connectivity-summary")["counts"] == {"UNKNOWN": 2}
        beat()
        until(online, bool)
        assert [x["status"] for x in get(path + "connectivity-logs")["items"]] == [
            "SOURCE_DOWN", "SOURCE_UP"]
        print("source outage/recovery OK")
    api.post(path + "end").raise_for_status()
    print("verified", count, "unique events", len(batch) - count, "replays", seq, "heartbeats")


try:
    run(False)
    run(True)
finally:
    client.disconnect()
    client.loop_stop()
    api.close()
