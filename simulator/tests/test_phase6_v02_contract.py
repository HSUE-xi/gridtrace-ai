"""GridTrace AI v0.2 契約整合測試（對齊 HSUE-xi/gridtrace-ai examples/v0.2 規範）。"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from src.api import create_app
from src.v02_adapter import rank_plans_v1
from src.v02_schemas import TrialCheck, TrialPlanResult, TrialStep


def _make_trial_payload(
    *,
    run_id: str = "RAIN-002",
    incident_id: str = "INC-02",
    request_id: str = "REQ-02",
    state_version: int = 11,
    excluded_devices: list[str] | None = None,
) -> dict:
    return {
        "run_id": run_id,
        "incident_id": incident_id,
        "request_id": request_id,
        "state_version": state_version,
        "excluded_devices": ["SW-03"] if excluded_devices is None else excluded_devices,
        "evidence": [
            {
                "source_id": "sim-01",
                "event_id": "EV-201",
                "checked_at": "2027-01-04T02:30:03Z",
                "measurements": {"voltage_v": 165.2, "current_a": 32.8},
            },
            {
                "source_id": "sim-01",
                "event_id": "EV-202",
                "checked_at": "2027-01-04T02:30:03Z",
                "measurements": {"water_m": 0.82},
            },
        ],
    }


def _parse_utc(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def test_v02_context_and_waveform_endpoints() -> None:
    app = create_app()
    client = TestClient(app)

    ctx_resp = client.get("/api/v1/runs/RAIN-002/context")
    assert ctx_resp.status_code == 200
    ctx = ctx_resp.json()
    assert ctx["run_id"] == "RAIN-002"
    assert ctx["incident_id"] == "INC-02"
    assert ctx["state_version"] == 11
    assert ctx["water_m"] >= 0.80
    assert "SW-03" in ctx["blocked_devices"]
    assert ctx["switches"] == {
        "SW-01": "CLOSED",
        "SW-02": "OPEN",
        "SW-03": "CLOSED",
        "SW-04": "CLOSED",
    }

    wf_resp = client.get("/api/v1/runs/RAIN-002/waveforms/WAVE-02")
    assert wf_resp.status_code == 200
    wf = wf_resp.json()
    assert wf["sample_rate_hz"] == 960
    assert len(wf["voltage_v"]) == 16
    assert len(wf["current_a"]) == 16
    assert wf["event_id"] == "EV-201"

    missing_wf = client.get("/api/v1/runs/RAIN-002/waveforms/WAVE-MISSING")
    assert missing_wf.status_code == 404


def test_v02_trial_runs_opendss_excludes_blocked_and_preserves_state() -> None:
    app = create_app()
    client = TestClient(app)

    before_switches = app.state.grid.get_switch_states().copy()
    before_version = app.state.v02_adapter.state_version

    # 正常水位（無淹水證據、無排除清單）時，P1 應通過 OpenDSS 潮流試算
    payload = {
        **_make_trial_payload(excluded_devices=[]),
        "evidence": [
            {
                "source_id": "sim-01",
                "event_id": "EV-201",
                "checked_at": "2027-01-04T02:30:03Z",
                "measurements": {"voltage_v": 165.2, "current_a": 32.8},
            },
            {
                "source_id": "sim-01",
                "event_id": "EV-202",
                "checked_at": "2027-01-04T02:30:03Z",
                "measurements": {"water_m": 0.35},
            },
        ],
    }
    resp = client.post("/api/v1/trials", json=payload)
    assert resp.status_code == 200
    data = resp.json()

    assert data["run_id"] == "RAIN-002"
    assert data["incident_id"] == "INC-02"
    assert data["request_id"] == "REQ-02"
    assert data["state_version"] == before_version

    plans = {plan["plan_id"]: plan for plan in data["plans"]}
    assert data["plans"][0]["plan_id"] == "P1"
    assert plans["P1"]["passed"] is True
    assert plans["P1"]["peak_load_pct"] is not None
    assert plans["P1"]["peak_load_pct"] <= 100.0
    assert plans["P1"]["check"] == {
        "device_id": "MT-01",
        "min_voltage_v": 209.0,
        "max_voltage_v": 231.0,
    }
    assert {"device_id": "SW-01", "target": "OPEN"} in plans["P1"]["steps"]
    assert {"device_id": "SW-04", "target": "OPEN"} in plans["P1"]["steps"]
    assert {"device_id": "SW-02", "target": "CLOSED"} in plans["P1"]["steps"]

    # 當 SW-03 仍為 CLOSED 時，若排除清單含 SW-03，P1 供電路徑實際經過 SW-03 故亦須被擋下
    blocked_resp = client.post(
        "/api/v1/trials",
        json=_make_trial_payload(request_id="REQ-02-BLOCKED", excluded_devices=["SW-03"]),
    )
    assert blocked_resp.status_code == 200
    blocked_plans = {plan["plan_id"]: plan for plan in blocked_resp.json()["plans"]}
    assert blocked_plans["P1"]["passed"] is False
    assert blocked_plans["P1"]["steps"] == []
    assert blocked_plans["P1"]["check"] is None
    assert "SW-03" in blocked_plans["P1"]["reason"]
    assert blocked_plans["P2"]["passed"] is False
    assert blocked_plans["P2"]["steps"] == []
    assert blocked_plans["P2"]["check"] is None
    assert "SW-03" in blocked_plans["P2"]["reason"]

    # 試算絕不可改變 state_version 與開關狀態
    assert app.state.v02_adapter.state_version == before_version
    assert app.state.grid.get_switch_states() == before_switches


def test_v02_trial_idempotency_and_409_conflict_and_strict_fields() -> None:
    app = create_app()
    client = TestClient(app)

    payload = _make_trial_payload(request_id="REQ-IDEMP-1")
    r1 = client.post("/api/v1/trials", json=payload)
    r2 = client.post("/api/v1/trials", json=payload)
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json() == r2.json()

    # 同鍵 (run_id + request_id) 但內容不同 -> 409 Conflict
    conflict_payload = _make_trial_payload(request_id="REQ-IDEMP-1", excluded_devices=[])
    r_conflict = client.post("/api/v1/trials", json=conflict_payload)
    assert r_conflict.status_code == 409

    # 輸入拒收額外鍵（CONTRACT.md extra=forbid）
    bad_payload = {**payload, "request_id": "REQ-BAD-1", "unexpected_field": 123}
    r_bad = client.post("/api/v1/trials", json=bad_payload)
    assert r_bad.status_code == 422


def test_v02_commands_queries_idempotency_and_verification_flow() -> None:
    app = create_app(control_token="test-v02-control-token")
    client = TestClient(app, headers={"Authorization": "Bearer test-v02-control-token"})

    cmd1 = {
        "run_id": "RAIN-002",
        "execution_id": "X-02",
        "command_id": "CMD-21",
        "step": 1,
        "device_id": "SW-01",
        "target": "OPEN",
    }
    cmd2 = {
        "run_id": "RAIN-002",
        "execution_id": "X-02",
        "command_id": "CMD-22",
        "step": 2,
        "device_id": "SW-02",
        "target": "CLOSED",
    }

    r1 = client.post("/api/v1/commands", json=cmd1)
    assert r1.status_code == 200
    reply1 = r1.json()
    assert reply1["status"] == "SUCCEEDED"
    assert reply1["actual"] == "OPEN"

    # 重送相同 command_id -> 回傳原結果且不重複遞增 state_version
    version_after_cmd1 = app.state.v02_adapter.state_version
    r1_dup = client.post("/api/v1/commands", json=cmd1)
    assert r1_dup.status_code == 200
    assert r1_dup.json() == reply1
    assert app.state.v02_adapter.state_version == version_after_cmd1

    # 同 command_id 但內容不同 -> 409
    r1_conflict = client.post("/api/v1/commands", json={**cmd1, "target": "CLOSED"})
    assert r1_conflict.status_code == 409

    # 查詢原指令（模擬逾時後 query）
    q1 = client.post(
        "/api/v1/queries",
        json={"run_id": "RAIN-002", "execution_id": "X-02", "command_id": "CMD-21"},
    )
    assert q1.status_code == 200
    assert q1.json() == reply1

    # 執行第二步閉合聯絡開關
    r2 = client.post("/api/v1/commands", json=cmd2)
    assert r2.status_code == 200
    reply2 = r2.json()
    assert reply2["status"] == "SUCCEEDED"
    assert reply2["actual"] == "CLOSED"

    # 獨立驗證快照：observed_at 必須嚴格晚於最後一步 completed_at，且電壓在 209~231 V 內
    ver_resp = client.get("/api/v1/runs/RAIN-002/executions/X-02/verification")
    assert ver_resp.status_code == 200
    ver = ver_resp.json()
    assert ver["switches"]["SW-01"] == "OPEN"
    assert ver["switches"]["SW-02"] == "CLOSED"
    assert _parse_utc(ver["observed_at"]) > _parse_utc(reply2["completed_at"])
    mt_list = [m for m in ver["measurements"] if m["device_id"] == "MT-01"]
    assert len(mt_list) == 1
    assert 209.0 <= mt_list[0]["voltage_v"] <= 231.0


def test_v02_rank_plans_v1_ordering_rules() -> None:
    def _plan(
        pid: str,
        *,
        passed: bool,
        crit: int,
        users: int,
        n_steps: int,
    ) -> TrialPlanResult:
        steps = [TrialStep(device_id="SW-01", target="OPEN")] * n_steps if passed else []
        check = TrialCheck(device_id="MT-01", min_voltage_v=209, max_voltage_v=231) if passed else None
        return TrialPlanResult(
            plan_id=pid,
            trial_id=f"T-{pid}",
            passed=passed,
            steps=steps,
            reason="test",
            restored_users=users,
            critical_sites=crit,
            peak_load_pct=50.0 if passed else None,
            check=check,
        )

    ranked = rank_plans_v1(
        [
            _plan("P_FAIL", passed=False, crit=99, users=999, n_steps=0),
            _plan("P_B", passed=True, crit=1, users=100, n_steps=2),
            _plan("P_A", passed=True, crit=1, users=100, n_steps=2),
            _plan("P_FEW", passed=True, crit=1, users=100, n_steps=1),
            _plan("P_USER", passed=True, crit=1, users=120, n_steps=3),
            _plan("P_CRIT", passed=True, crit=2, users=10, n_steps=4),
        ]
    )
    assert [p.plan_id for p in ranked] == ["P_CRIT", "P_USER", "P_FEW", "P_A", "P_B", "P_FAIL"]
