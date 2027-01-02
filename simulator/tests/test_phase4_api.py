"""以實際 OpenDSS 模擬與 HTTP 請求驗證配電網服務契約。"""

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response

from src.api import create_app
from src.config_loader import DEFAULT_FAULT_TYPES_REL, resolve_project_path
from src.schemas import LocateRequest
from src.six_section_grid import SixSectionGrid


TEST_CONTROL_TOKEN = "test-backend-control-token"
TEST_AUTH_HEADERS = {"Authorization": f"Bearer {TEST_CONTROL_TOKEN}"}


@pytest.fixture
def service() -> Iterator[tuple[FastAPI, TestClient]]:
    """每個案例從獨立的六區段基準電網開始。"""
    app = create_app(SixSectionGrid(), control_token=TEST_CONTROL_TOKEN)
    with TestClient(app, headers=TEST_AUTH_HEADERS) as client:
        yield app, client


Service = tuple[FastAPI, TestClient]


def body(response: Response, expected: int = 200) -> dict[str, Any]:
    """檢查狀態碼及模擬標記後取出回應。"""
    assert response.status_code == expected, response.text[:400]
    data = response.json()
    assert data["is_simulated"] is True
    return data


def assert_same_grid(before: dict[str, Any], after: dict[str, Any]) -> None:
    """逐項精確比對電網組態與量測，略過每次重新產生的時間戳記。"""
    for key in ("switch_states", "bus_voltages_pu", "switch_currents_a",
                "fault_asset_id", "active_faults", "load_scale"):
        assert after[key] == before[key], key


def test_health_and_catalog(service: Service) -> None:
    app, client = service
    assert body(client.get("/health")) == {
        "status": "ok", "site_id": app.state.grid.site_id,
        "service": "smart-grid-diagnostics-api", "is_simulated": True,
    }
    catalog = body(client.get("/fault-types"))
    expected = json.loads(resolve_project_path(DEFAULT_FAULT_TYPES_REL).read_text(encoding="utf-8"))
    assert catalog == expected
    assert len({entry["code"] for entry in catalog["fault_types"]}) >= 5


def test_baseline_state(service: Service) -> None:
    app, client = service
    state = body(client.get("/grid/state"))
    assert state["site_id"] == app.state.grid.site_id
    assert state["converged"] is True
    assert state["switch_states"]["SW_TIE"] is False
    assert state["switch_currents_a"]["SW_TIE"] == 0
    assert state["fault_asset_id"] is None and state["load_scale"] == 1
    assert state["bus_voltages_pu"]
    assert all(0.95 <= v <= 1.05 for v in state["bus_voltages_pu"].values())
    assert state["line_loading_pct"] and 0 < state["max_loading_pct"] < 100
    assert state["anomalies"] == []


@pytest.mark.parametrize("asset_id", [None, "S1", "S2", "S3", "S6"])
def test_locate_measurements(service: Service, asset_id: str | None) -> None:
    """只傳實際量測給定位器，保留故障注入位置作為獨立答案。"""
    app, client = service
    if asset_id:
        with app.state.lock:
            app.state.grid.apply_fault(asset_id)
    state = body(client.get("/grid/state"))
    measurements = LocateRequest.model_validate(state).model_dump(exclude_none=True)
    result = body(client.post("/locate", json=measurements))
    assert result["site_id"] == state["site_id"]
    assert result["suspected_asset_id"] == asset_id
    assert result["is_fault_detected"] is bool(asset_id)
    assert result["status"] == ("fault_located" if asset_id else "normal")
    if asset_id:
        assert result["confidence"] > 0.7
        assert result["evidence"] and result["reasons"]
        assert result["triggered_switches"] and result["fault_type_candidates"]


def test_custom_topology(service: Service) -> None:
    _, client = service
    topology = {
        "site_id": "SITE_BRANCH", "is_simulated": False,
        "switches": [
            {"asset_id": "INLET", "downstream_section_id": "NORTH"},
            {"asset_id": "BRANCH", "downstream_section_id": "EAST"},
        ],
        "sections": [
            {"asset_id": "NORTH", "downstream_switch_ids": ["BRANCH"]},
            {"asset_id": "EAST"},
        ],
    }
    result = body(client.post("/locate", json={
        "site_id": topology["site_id"], "topology_spec": topology,
        "switch_currents_a": {"INLET": 800, "BRANCH": 750},
    }))
    assert result["site_id"] == topology["site_id"]
    assert result["suspected_asset_id"] == "EAST" and result["is_fault_detected"]
    assert result["triggered_switches"] == ["INLET", "BRANCH"]


@pytest.mark.parametrize("extra", [
    {"topology_spec": {"sections": []}}, {"topology_spec": {"switches": []}},
    {"site_id": "SITE_UNKNOWN"},
])
def test_invalid_location(service: Service, extra: dict[str, Any]) -> None:
    _, client = service
    assert body(client.post("/locate", json={"switch_currents_a": {}, **extra}), 400)["detail"]


@pytest.mark.parametrize(("overrides", "safe"), [
    ({}, True),
    ({"rated_current_overrides": {"SW_TIE": 50.0}}, False),
    ({"load_scale": 3.2}, False),
    ({"candidate_actions": [{"asset_id": "SW_TIE", "closed": True}]}, False),
], ids=["額定條件", "聯絡開關降額", "高負載", "未隔離轉供"])
def test_evaluate_plans(service: Service, overrides: dict[str, Any], safe: bool) -> None:
    app, client = service
    before = body(client.get("/grid/state"))
    with app.state.lock:
        snapshot = app.state.grid.snapshot_state()
    result = body(client.post("/plans/evaluate", json={"fault_asset_id": "S1", **overrides}))
    assert_same_grid(before, body(client.get("/grid/state")))
    with app.state.lock:
        assert app.state.grid.snapshot_state() == snapshot
    first = result["plans"][0]
    assert result["recommended_plan_id"] == (first["plan_id"] if safe else None)
    for key in ("site_id", "fault_asset_id", "is_safe", "converged", "bus_voltages_pu",
                "min_voltage_pu", "max_voltage_pu", "max_loading_pct", "violations"):
        assert result[key] == first[key], key
    assert result["fault_asset_id"] == "S1" and result["site_id"] == before["site_id"]
    assert result["state_restored"] and all(p["state_restored"] and p["is_simulated"] for p in result["plans"])
    assert result["bus_voltages_pu"] and result["max_loading_pct"] > 0
    assert result["is_safe"] is safe
    assert bool(result["violations"]) is (not safe)
    if safe:
        assert result["converged"] and result["violations"] == []
    if "rated_current_overrides" in overrides:
        assert result["max_loading_pct"] > 100
    if "load_scale" in overrides:
        assert result["min_voltage_pu"] < 0.95
    if "candidate_actions" in overrides:
        assert any("隔離未完成" in v for v in result["violations"])


@pytest.mark.parametrize(("payload", "status"), [
    ({}, 400), ({"fault_asset_id": "UNKNOWN"}, 404),
    ({"fault_asset_id": "S1", "site_id": "SITE_UNKNOWN"}, 400),
    ({"fault_asset_id": "S1", "load_scale": 0}, 400),
    ({"fault_asset_id": "S1", "rated_current_overrides": {"SW_TIE": -1}}, 400),
    ({"fault_asset_id": "S1", "candidate_actions": [
        {"asset_id": "SW_F1_CB", "closed": False}, {"asset_id": "UNKNOWN", "closed": True},
    ]}, 404),
])
def test_plan_errors_restore_state(service: Service, payload: dict[str, Any], status: int) -> None:
    """從既有故障與非預設負載試算，涵蓋開關操作到一半才發生的錯誤。"""
    app, client = service
    with app.state.lock:
        app.state.grid.set_load_scale(1.2)
        app.state.grid.apply_fault("S3")
    before = body(client.get("/grid/state"))
    assert body(client.post("/plans/evaluate", json=payload), status)["detail"]
    assert_same_grid(before, body(client.get("/grid/state")))


@pytest.mark.parametrize(("asset_id", "extra", "status"), [
    ("SW_TIE", {"approved": False}, 403), ("SW_TIE", {}, 403),
    ("SW_NON_EXISTENT", {"approved": False}, 404),
    ("SW_NON_EXISTENT", {"approved": True}, 404),
])
def test_rejected_switch_operation(
    service: Service, asset_id: str, extra: dict[str, bool], status: int,
) -> None:
    _, client = service
    before = body(client.get("/grid/state"))
    error = body(client.post(f"/switches/{asset_id}/operate", json={"closed": True, **extra}), status)
    assert ("人工核准" if status == 403 else "找不到開關") in error["detail"]
    after = body(client.get("/grid/state"))
    assert after["switch_states"]["SW_TIE"] is False
    assert_same_grid(before, after)


def test_approved_switch_sequence(service: Service) -> None:
    app, client = service
    with app.state.lock:
        app.state.grid.apply_fault("S1")
    for asset_id, closed in (("SW_F1_CB", False), ("SW_S1_S2", False), ("SW_TIE", True)):
        result = body(client.post(f"/switches/{asset_id}/operate", json={
            "closed": closed, "approved": True, "operator_note": "模擬隔離與轉供",
        }))
        assert result["asset_id"] == asset_id and result["approved"] is True
        assert result["operator_note"] == "模擬隔離與轉供"
        assert result["previous_closed"] is (not closed) and result["current_closed"] is closed
        state = result["telemetry"]
        assert state["is_simulated"] and state["fault_asset_id"] == "S1"
        assert state["switch_states"][asset_id] is closed
        assert state["bus_voltages_pu"]["b_s1_out"] == 0
        for bus in ("b_s2_out", "b_s3_out"):
            voltage = state["bus_voltages_pu"][bus]
            assert (0.95 <= voltage <= 1.05) if closed else (voltage == 0)
        current = state["switch_currents_a"][asset_id]
        assert (current > 0) if closed else (current == 0)


def test_concurrent_evaluate_and_measure(service: Service) -> None:
    """同時送出試算與讀取請求，讀取端只能觀察到原電網。"""
    _, client = service
    before = body(client.get("/grid/state"))
    barrier = Barrier(2, timeout=10)

    def evaluate() -> dict[str, Any]:
        barrier.wait()
        return body(client.post("/plans/evaluate", json={"fault_asset_id": "S1", "load_scale": 3.2}))

    def measure() -> dict[str, Any]:
        barrier.wait()
        return body(client.get("/grid/state"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        plan = pool.submit(evaluate)
        state = pool.submit(measure)
        assert plan.result()["is_safe"] is False
        assert_same_grid(before, state.result())
    assert_same_grid(before, body(client.get("/grid/state")))


def test_app_states_are_independent(service: Service) -> None:
    """交錯呼叫兩個服務時，各自保有其已核准的開關狀態。"""
    app, first = service
    path = "/switches/SW_F1_CB/operate"
    body(first.post(path, json={"closed": False, "approved": True}))
    other = create_app(SixSectionGrid(), control_token=TEST_CONTROL_TOKEN)
    assert other.state.lock is app.state.lock
    with TestClient(other, headers=TEST_AUTH_HEADERS) as second:
        assert body(second.get("/grid/state"))["switch_states"]["SW_F1_CB"] is True
        assert body(first.get("/grid/state"))["switch_states"]["SW_F1_CB"] is False
        assert body(second.get("/grid/state"))["switch_states"]["SW_F1_CB"] is True


def test_operate_restore_failure_resets_active_grid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """開關操作失敗且快照還原也拋錯時，必須重置 _active_grid 避免沿用異常狀態。"""
    import src.api as api_module

    grid = SixSectionGrid()
    app = create_app(grid, control_token=TEST_CONTROL_TOKEN)
    orig_restore = grid.restore_state
    monkeypatch.setattr(grid, "set_switch_state", lambda *_: (_ for _ in ()).throw(RuntimeError("操作失敗")))
    monkeypatch.setattr(grid, "restore_state", lambda *_: (_ for _ in ()).throw(RuntimeError("還原失敗")))

    with TestClient(app, raise_server_exceptions=False, headers=TEST_AUTH_HEADERS) as client:
        response = client.post("/switches/SW_TIE/operate", json={"closed": True, "approved": True})
        assert response.status_code == 500
        assert api_module._active_grid is None

        # 恢復原始方法後，後續讀取必須重新載入並恢復健康狀態。
        monkeypatch.setattr(grid, "restore_state", orig_restore)
        state = body(client.get("/grid/state"))
        assert state["switch_states"]["SW_TIE"] is False
        assert api_module._active_grid is grid


def test_evaluate_restore_failure_resets_active_grid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/plans/evaluate 發生非預期還原例外或 state_restored=False 時，必須重置 _active_grid。"""
    import src.api as api_module

    grid = SixSectionGrid()
    app = create_app(grid)
    orig_eval = app.state.planner.evaluate_request

    with TestClient(app, raise_server_exceptions=False) as client:
        # 情況 1：restore_state 拋出非 KeyError/ValueError 例外
        monkeypatch.setattr(
            app.state.planner,
            "evaluate_request",
            lambda *_: (_ for _ in ()).throw(RuntimeError("試算還原失敗")),
        )
        res = client.post("/plans/evaluate", json={"fault_asset_id": "S1"})
        assert res.status_code == 500
        assert api_module._active_grid is None

        # 情況 2：回傳結果 state_restored=False
        monkeypatch.setattr(app.state.planner, "evaluate_request", orig_eval)
        state = body(client.get("/grid/state"))
        assert state["switch_states"]["SW_TIE"] is False
        assert api_module._active_grid is grid

        def fake_unrestored(req: Any) -> list[Any]:
            results = orig_eval(req)
            return [r.model_copy(update={"state_restored": False, "is_safe": False}) for r in results]

        monkeypatch.setattr(app.state.planner, "evaluate_request", fake_unrestored)
        res2 = body(client.post("/plans/evaluate", json={"fault_asset_id": "S1"}))
        assert res2["state_restored"] is False
        assert res2["recommended_plan_id"] is None
        assert api_module._active_grid is None
