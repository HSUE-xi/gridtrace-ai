"""Loopback MQTT 3.1.1 peer and real Uvicorn. No external services."""
import json
import socket
import time
import threading
import os
import statistics
from pathlib import Path
import httpx
import uvicorn
from main import make_app
from models import EVENT
from storage import Store


def read_packet(f):
    kind = f.read(1)[0]
    length = 0
    for shift in (0, 7, 14, 21):
        n = f.read(1)[0]
        length += (n & 127) << shift
        if n < 128:
            return kind, f.read(length)
    raise ValueError("invalid packet")


def publish(f, mid, obj):
    body = len(EVENT).to_bytes(2) + EVENT.encode() + mid.to_bytes(2) + json.dumps(obj).encode()
    size = len(body)
    assert 128 <= size < 16384
    f.write(bytes([0x32, size % 128 + 128, size // 128]) + body)
    assert read_packet(f) == (64, mid.to_bytes(2))


def test_wire(tmp_path, monkeypatch):
    sample = json.loads(Path("examples/event.json").read_text())
    reg = json.loads(Path("examples/register.json").read_text())
    db = Store("sqlite:///" + (tmp_path / "wire.db").as_posix())
    count = 600 if os.getenv("LOAD_TEST") == "1" else 5
    with socket.socket() as broker, socket.socket() as web:
        broker.bind(("127.0.0.1", 0))
        broker.listen()
        broker.settimeout(10)
        web.bind(("127.0.0.1", 0))
        monkeypatch.setenv("MQTT_PORT", str(broker.getsockname()[1]))
        monkeypatch.delenv("MQTT_USER", raising=False)
        app = make_app(db, True)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        t = threading.Thread(target=server.run, kwargs={"sockets": [web]}, daemon=True)
        t.start()
        try:
            with broker.accept()[0] as peer, httpx.Client(
                base_url=f"http://127.0.0.1:{web.getsockname()[1]}/api/v1/", trust_env=False
            ) as api:
                peer.settimeout(5)
                with peer.makefile("rwb", buffering=0) as f:
                    assert read_packet(f)[0] == 16
                    f.write(bytes([32, 2, 0, 0]))
                    kind, body = read_packet(f)
                    assert kind == 130 and EVENT.encode() in body
                    f.write(bytes([144, 4]) + body[:2] + bytes([1, 1]))
                    for _ in range(100):
                        if server.started:
                            break
                        time.sleep(.02)
                    from test_clients import service_clients
                    service_clients(api, db)
                    api.post("runs/RAIN-001/devices", json=reg).raise_for_status()
                    acks, reads, expected = [], [], {}
                    start = time.monotonic()
                    for i in range(count):
                        time.sleep(max(0, start + i / 10 - time.monotonic()))
                        msg = dict(sample, event_id=f"E{i}", measurements={"current_a": i})
                        expected[msg["event_id"]] = msg["measurements"]
                        before = time.monotonic()
                        publish(f, i + 1, msg)
                        after = time.monotonic()
                        acks.append((after - before) * 1000)
                        if i % 10 == 0:
                            assert api.get("events?limit=1").json()["total"] == i + 1
                            reads.append((time.monotonic() - after) * 1000)
                    result = api.get("events?limit=1000").json()
                    assert result["total"] == count
                    assert {e["event_id"]: e["measurements"] for e in result["items"]} == expected
                    print("verified", count, "elapsed_s", round(time.monotonic()-start, 2),
                          "mean_commit_ack_ms", round(statistics.mean(acks), 2),
                          "mean_http_ms", round(statistics.mean(reads), 2))
        finally:
            server.should_exit = True
            t.join(8)
