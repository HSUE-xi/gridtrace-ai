"""第 4 輪 Codex Code Review 修復項目回歸測試（B1/B2/B3/B5/B9/B10/W1/W2/W5/W6）。"""

from __future__ import annotations

import math
import socket
import struct
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api import create_app
from src.ieee13_grid import IEEE13Grid
from src.locator import RuleBasedFaultLocator
from src.mqtt_publisher import (
    DEFAULT_TOPIC_EVENTS,
    DEFAULT_TOPIC_HEARTBEAT,
    MAX_MQTT_PAYLOAD_BYTES,
    BackendAuthClient,
    MqttQoS1Publisher,
    Rain002PublisherService,
    build_rain002_bundle,
)
from src.schemas import LocateRequest
from src.six_section_grid import SixSectionGrid


def test_b1_login_404_raises_clear_phase4_version_error() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    with BackendAuthClient("http://127.0.0.1:8000", transport=httpx.MockTransport(_handler)) as client:
        with pytest.raises(httpx.HTTPStatusError, match="Phase 4"):
            client.login("sim-svc", "dummy-test-pass")


def test_b2_bundle_derives_distinct_event_ids_for_new_run_id() -> None:
    b1 = build_rain002_bundle(run_id="RAIN-002", occurred_at="2027-01-04T02:30:00Z")
    b2 = build_rain002_bundle(run_id="RAIN-003", occurred_at="2027-01-04T02:30:00Z")
    assert [e["event_id"] for e in b1["events"]] == ["EV-201", "EV-202"]
    b2_ids = [e["event_id"] for e in b2["events"]]
    assert b2_ids[0].startswith("EV-RAIN-003-") and b2_ids[0].endswith("-01")
    assert b2_ids[1].startswith("EV-RAIN-003-") and b2_ids[1].endswith("-02")
    assert len(b2_ids[0]) <= 80 and len(b2_ids[1]) <= 80
    assert b2_ids != ["EV-201", "EV-202"]
    assert b1["events"][0]["occurred_at"] == "2027-01-04T02:30:00Z"


def test_b3_and_w2_multi_round_heartbeat_and_logout_status() -> None:
    published: list[tuple[str, dict]] = []

    class _MemPublisher:
        def publish_json(self, topic: str, payload: dict, qos: int = 1) -> None:
            published.append((topic, payload))

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "tok-hb-1", "token_type": "bearer"})
        if request.url.path == "/api/v1/runs/RAIN-002/devices":
            return httpx.Response(200, json={"registered": 5})
        if request.url.path == "/api/v1/auth/logout":
            return httpx.Response(503, json={"detail": "unavailable"})
        return httpx.Response(404)

    ticks = iter(["2027-01-04T02:30:05Z", "2027-01-04T02:30:10Z"])
    with BackendAuthClient("http://127.0.0.1:8000", transport=httpx.MockTransport(_handler)) as client:
        service = Rain002PublisherService(client, _MemPublisher())
        summary = service.run_once(
            username="sim-svc",
            password="dummy-test-pass",
            query_after=False,
            heartbeat_rounds=3,
            heartbeat_interval_s=0.0,
            timestamp_fn=lambda: next(ticks),
        )
        assert client.is_authenticated is False

    assert summary["heartbeats_sent"] == 3
    assert summary["logout_ok"] is False
    hbs = [p for t, p in published if t == DEFAULT_TOPIC_HEARTBEAT]
    assert [h["sequence"] for h in hbs] == [1, 2, 3]
    assert hbs[1]["sent_at"] == "2027-01-04T02:30:05Z"
    assert hbs[2]["sent_at"] == "2027-01-04T02:30:10Z"
    assert len([p for t, p in published if t == DEFAULT_TOPIC_EVENTS]) == 2


def test_b5_trial_omitted_water_evidence_inherits_context_flood_block() -> None:
    app = create_app()
    client = TestClient(app)

    payload = {
        "run_id": "RAIN-002",
        "incident_id": "INC-02",
        "request_id": "REQ-NO-WATER-EV",
        "state_version": 11,
        "excluded_devices": [],
        "evidence": [
            {
                "source_id": "sim-01",
                "event_id": "EV-201",
                "checked_at": "2027-01-04T02:30:03Z",
                "measurements": {"voltage_v": 165.2, "current_a": 32.8},
            }
        ],
    }
    resp = client.post("/api/v1/trials", json=payload)
    assert resp.status_code == 200
    plans = {p["plan_id"]: p for p in resp.json()["plans"]}
    assert plans["P1"]["passed"] is False
    assert "SW-03" in plans["P1"]["reason"]


def test_b9_verification_rejects_single_phase_overvoltage() -> None:
    app = create_app()
    adapter = app.state.v02_adapter
    adapter._execution_last_completed[("RAIN-002", "EXEC-OV")] = datetime.now(timezone.utc) - timedelta(seconds=1)

    orig_solve = adapter._grid.solve_and_measure

    def _patched_solve():
        tel = orig_solve()
        # 模擬單相過壓：A/B 相 1.0 pu (220 V)，C 相 1.0909 pu (240 V)
        tel.bus_phase_voltages_pu["b_s3_out"] = {"A": 1.0, "B": 1.0, "C": 1.0909}
        tel.bus_voltages_pu["b_s3_out"] = 1.0
        return tel

    adapter._grid.solve_and_measure = _patched_solve
    try:
        client = TestClient(app)
        resp = client.get("/api/v1/runs/RAIN-002/executions/EXEC-OV/verification")
        assert resp.status_code == 503
        assert "C相電壓越限" in resp.json()["detail"]
    finally:
        adapter._grid.solve_and_measure = orig_solve


def _start_bad_ack_broker(connack: bytes, puback: bytes | None = None) -> tuple[int, threading.Thread]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def _serve() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(connack)
                if puback is not None:
                    conn.recv(4096)
                    conn.sendall(puback)
        finally:
            srv.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    return port, t


def test_b10_and_w1_mqtt_validation_and_strict_ack_headers() -> None:
    pub = MqttQoS1Publisher(host="127.0.0.1", port=1883, timeout_s=1.0)
    with pytest.raises(ValueError, match="空字串"):
        pub.publish_json("", {"ok": True})
    with pytest.raises(ValueError, match="萬用字元"):
        pub.publish_json("gridtrace/+/events", {"ok": True})
    with pytest.raises(ValueError, match="NaN|JSON|out of range|Out of range"):
        pub.publish_json(DEFAULT_TOPIC_EVENTS, {"v": float("nan")})
    with pytest.raises(ValueError, match="契約上限"):
        pub.publish_json(DEFAULT_TOPIC_EVENTS, {"blob": "x" * (MAX_MQTT_PAYLOAD_BYTES + 1)})

    # 錯誤 CONNACK flags
    port_c, tc = _start_bad_ack_broker(b"\x20\x02\x02\x00")
    with pytest.raises(ConnectionError, match="CONNACK flags"):
        MqttQoS1Publisher(host="127.0.0.1", port=port_c, timeout_s=2.0).publish_json(
            DEFAULT_TOPIC_EVENTS, {"a": 1}
        )
    tc.join(timeout=2.0)

    # 錯誤 PUBACK fixed header (低四位非 0)
    port_p, tp = _start_bad_ack_broker(b"\x20\x02\x00\x00", b"\x41\x02\x00\x01")
    with pytest.raises(ConnectionError, match="PUBACK"):
        MqttQoS1Publisher(host="127.0.0.1", port=port_p, timeout_s=2.0).publish_json(
            DEFAULT_TOPIC_EVENTS, {"a": 1}
        )
    tp.join(timeout=2.0)


def test_w5_locator_partial_currents_returns_unresolved() -> None:
    grid = SixSectionGrid()
    locator = RuleBasedFaultLocator(topology_spec=grid.get_topology_spec())
    # 只提供一顆開關的正常電流，其他閉合非聯絡開關缺測
    res = locator.locate(LocateRequest(switch_currents_a={"SW_F1_CB": 100.0}))
    assert res.status == "unresolved"
    assert res.confidence < 0.5
    assert res.is_fault_detected is False


def test_w6_grid_rejects_nan_and_inf_load_scale() -> None:
    six = SixSectionGrid()
    ieee = IEEE13Grid()
    for grid in (six, ieee):
        with pytest.raises(ValueError, match="有限"):
            grid.set_load_scale(math.nan)
        with pytest.raises(ValueError, match="有限"):
            grid.set_load_scale(math.inf)
    with pytest.raises(ValueError, match="有限"):
        six.set_rated_current_override("SW_F1_CB", math.inf)
