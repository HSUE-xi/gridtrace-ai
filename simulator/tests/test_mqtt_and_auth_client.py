"""MQTT 3.1.1 QoS 1 發送端與 Phase 4 auth/login 認證用戶端整合測試。"""

from __future__ import annotations

import json
import socket
import struct
import threading
from typing import Any

import httpx

from src.mqtt_publisher import (
    DEFAULT_TOPIC_EVENTS,
    DEFAULT_TOPIC_HEARTBEAT,
    BackendAuthClient,
    MqttQoS1Publisher,
    Rain002PublisherService,
    build_rain002_bundle,
)


def _recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("unexpected EOF")
        buf.extend(chunk)
    return bytes(buf)


def _recv_remaining_length(conn: socket.socket) -> int:
    multiplier = 1
    value = 0
    while True:
        b = _recv_exact(conn, 1)[0]
        value += (b & 127) * multiplier
        if (b & 128) == 0:
            return value
        multiplier *= 128


def _start_mini_mqtt_broker(expected_messages: int) -> tuple[int, list[tuple[str, dict[str, Any]]], threading.Thread]:
    """於 127.0.0.1 隨機埠啟動極簡 TCP MQTT 3.1.1 Broker 替身，驗證封包並回送 CONNACK/PUBACK。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(expected_messages)
    port = srv.getsockname()[1]
    received: list[tuple[str, dict[str, Any]]] = []

    def _serve() -> None:
        try:
            for _ in range(expected_messages):
                conn, _ = srv.accept()
                with conn:
                    # CONNECT
                    c_hdr = _recv_exact(conn, 1)[0]
                    assert c_hdr == 0x10
                    c_len = _recv_remaining_length(conn)
                    _recv_exact(conn, c_len)
                    # CONNACK (accepted)
                    conn.sendall(b"\x20\x02\x00\x00")

                    # PUBLISH QoS 1
                    p_hdr = _recv_exact(conn, 1)[0]
                    assert (p_hdr & 0xF0) == 0x30
                    assert ((p_hdr >> 1) & 0x03) == 1
                    p_len = _recv_remaining_length(conn)
                    p_body = _recv_exact(conn, p_len)
                    t_len = struct.unpack("!H", p_body[:2])[0]
                    topic = p_body[2 : 2 + t_len].decode("utf-8")
                    pkt_id = struct.unpack("!H", p_body[2 + t_len : 4 + t_len])[0]
                    payload = json.loads(p_body[4 + t_len :].decode("utf-8"))
                    received.append((topic, payload))
                    # PUBACK
                    conn.sendall(bytes([0x40, 0x02]) + struct.pack("!H", pkt_id))

                    # DISCONNECT
                    d_hdr = _recv_exact(conn, 2)
                    assert d_hdr == b"\xE0\x00"
        finally:
            srv.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return port, received, thread


def test_rain002_bundle_matches_v02_examples() -> None:
    bundle = build_rain002_bundle(timestamp_fn=lambda: "2027-01-04T02:30:00Z")
    reg = bundle["register"]
    assert reg["run_id"] == "RAIN-002"
    assert reg["interval_seconds"] == 5
    assert [d["device_id"] for d in reg["devices"]] == ["SW-01", "SW-02", "SW-03", "MT-01", "WL-01"]
    assert [e["event_id"] for e in bundle["events"]] == ["EV-201", "EV-202"]
    assert bundle["heartbeat"]["sequence"] == 1
    assert [d["device_id"] for d in bundle["heartbeat"]["devices"]] == ["MT-01", "WL-01"]


def test_rain002_publisher_end_to_end_with_auth_and_tcp_mqtt_broker() -> None:
    """驗證登入 -> 帶 Bearer 註冊設備 -> MQTT QoS 1 兩告警一心跳 -> 查詢 -> 登出完整閉環。"""
    port, received_mqtt, broker_thread = _start_mini_mqtt_broker(expected_messages=3)
    seen_http: list[tuple[str, str, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization")
        seen_http.append((request.method, request.url.path, auth))
        if request.url.path == "/api/v1/auth/login":
            body = json.loads(request.content.decode("utf-8"))
            assert body["username"] == "sim-svc"
            assert body["password"] == "dummy-test-pass-12345"
            return httpx.Response(
                200,
                json={"access_token": "tok-test-001", "token_type": "bearer", "role": "simulator", "expires_in": 3600},
            )
        if request.url.path == "/api/v1/runs/RAIN-002/devices":
            assert auth == "Bearer tok-test-001"
            return httpx.Response(200, json={"registered": 5})
        if request.url.path == "/api/v1/runs/RAIN-002/context":
            assert auth == "Bearer tok-test-001"
            return httpx.Response(200, json={"synced": True})
        if request.url.path == "/api/v1/incidents":
            assert auth == "Bearer tok-test-001"
            return httpx.Response(200, json=[{"incident_id": "INC-02"}])
        if request.url.path == "/api/v1/runs/RAIN-002/connectivity-summary":
            assert auth == "Bearer tok-test-001"
            return httpx.Response(200, json={"online": 2})
        if request.url.path == "/api/v1/auth/logout":
            assert auth == "Bearer tok-test-001"
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"detail": "not found"})

    publisher = MqttQoS1Publisher(host="127.0.0.1", port=port, username="mqtt-u", password="mqtt-p")
    with BackendAuthClient("http://127.0.0.1:8000", transport=httpx.MockTransport(_handler)) as client:
        service = Rain002PublisherService(client, publisher)
        summary = service.run_once(
            username="sim-svc",
            password="dummy-test-pass-12345",
            context_payload={"state_version": 11},
        )
        assert client.is_authenticated is False

    broker_thread.join(timeout=5.0)
    assert summary["events_published"] == 2
    assert summary["heartbeat_published"] is True
    assert summary["context_synced"] is True
    assert summary["is_simulated"] is True

    assert [t for t, _ in received_mqtt] == [
        DEFAULT_TOPIC_EVENTS,
        DEFAULT_TOPIC_EVENTS,
        DEFAULT_TOPIC_HEARTBEAT,
    ]
    assert [p.get("event_id") for _, p in received_mqtt[:2]] == ["EV-201", "EV-202"]
    assert received_mqtt[2][1]["sequence"] == 1

    assert [path for _, path, _ in seen_http] == [
        "/api/v1/auth/login",
        "/api/v1/runs/RAIN-002/devices",
        "/api/v1/runs/RAIN-002/context",
        "/api/v1/incidents",
        "/api/v1/runs/RAIN-002/connectivity-summary",
        "/api/v1/auth/logout",
    ]


def test_backend_auth_client_logs_out_on_mqtt_failure() -> None:
    """即使 MQTT 發佈中途失敗，finally 仍保證呼叫 logout 並清除記憶體 token。"""
    logout_called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal logout_called
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(
                200,
                json={"access_token": "tok-err-001", "token_type": "bearer", "role": "simulator", "expires_in": 3600},
            )
        if request.url.path == "/api/v1/runs/RAIN-002/devices":
            return httpx.Response(200, json={"registered": 5})
        if request.url.path == "/api/v1/auth/logout":
            logout_called = True
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    class _FailingPublisher:
        def publish_json(self, topic: str, payload: dict[str, Any], qos: int = 1) -> None:
            raise ConnectionError("模擬 Broker 斷線")

    with BackendAuthClient("http://127.0.0.1:8000", transport=httpx.MockTransport(_handler)) as client:
        service = Rain002PublisherService(client, _FailingPublisher())
        try:
            service.run_once(username="sim-svc", password="dummy-test-pass-12345")
            raise AssertionError("預期應拋出 ConnectionError")
        except ConnectionError:
            pass
        assert client.is_authenticated is False
        assert logout_called is True
