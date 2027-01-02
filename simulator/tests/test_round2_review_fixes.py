"""Codex Round 2 審查 Blocker B1–B6 與邊界條件回歸測試。"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from src.api import create_app
from src.config_loader import load_fault_catalog
from src.locator import RuleBasedFaultLocator
from src.restoration import RestorationPlanner
from src.schemas import RestorationPlan, SwitchAction, TelemetrySnapshot
from src.six_section_grid import SixSectionGrid


def test_b1_missing_measurements_and_isolated_missing_phases_are_unsafe() -> None:
    """B1：隔離母線缺相或開關／線路量測為空時，絕不可回報 is_safe=True。"""
    grid = SixSectionGrid()
    topo = grid.get_topology_spec()
    plan = RestorationPlan(
        plan_id="PLAN_TEST_MISSING",
        site_id=grid.site_id,
        fault_asset_id="S1",
        description="量測缺失測試方案",
        isolation_actions=[
            SwitchAction(asset_id="SW_F1_CB", closed=False, reason="test"),
            SwitchAction(asset_id="SW_S1_S2", closed=False, reason="test"),
        ],
        restoration_actions=[SwitchAction(asset_id="SW_TIE", closed=True, reason="test")],
        all_actions=[],
        isolated_assets=["S1"],
        restored_assets=["S2", "S3"],
    )

    # 正常受電母線皆假設為 1.0 pu 三相齊全；隔離母線只給 A 相 0.0 pu；開關與線路量測全空
    bus_phase_voltages: dict[str, dict[str, float]] = {
        "sub_bus": {"A": 1.0, "B": 1.0, "C": 1.0},
        "b_s1_in": {"A": 0.0},
        "b_s1_out": {"A": 0.0},
    }
    for sec in topo["sections"]:
        if sec["asset_id"] == "S1":
            continue
        for key in ("bus1", "bus2", "fault_bus"):
            if sec.get(key):
                bus_phase_voltages[sec[key]] = {"A": 1.0, "B": 1.0, "C": 1.0}

    telemetry = TelemetrySnapshot(
        site_id=grid.site_id,
        timestamp_utc=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        converged=True,
        bus_voltages_pu={b: min(ps.values()) for b, ps in bus_phase_voltages.items()},
        bus_phase_voltages_pu=bus_phase_voltages,
        switch_states=grid.get_switch_states(),
        switch_currents_a={},
        switch_phase_currents_a={},
        switch_measurements={},
        line_measurements={},
        max_loading_pct=0.0,
        is_simulated=True,
    )

    res = RestorationPlanner._build_evaluation_result(
        plan=plan,
        topology=topo,
        telemetry=telemetry,
        v_min_limit=0.95,
        v_max_limit=1.05,
        loading_limit=100.0,
        state_restored=True,
    )
    assert res.is_safe is False
    assert any("隔離" in v and "相別" in v for v in res.violations)
    assert any("開關" in v and "缺少" in v for v in res.violations)
    assert any("線路" in v and "缺少" in v for v in res.violations)


def test_b2_b3_trial_stale_version_409_and_legacy_operate_bumps_version() -> None:
    """B3：新試算過期 state_version 回 409；舊版 /switches/{id}/operate 亦須遞增 state_version。"""
    app = create_app(control_token="test-r2-token")
    client = TestClient(app, headers={"Authorization": "Bearer test-r2-token"})

    # 先以正確版本 11 建立一筆試算（應成功）
    payload_ok = {
        "run_id": "RAIN-002",
        "incident_id": "INC-02",
        "request_id": "REQ-VER-OK",
        "state_version": 11,
        "excluded_devices": [],
        "evidence": [],
    }
    r_ok = client.post("/api/v1/trials", json=payload_ok)
    assert r_ok.status_code == 200

    # 新請求帶過期版本 10 -> 409
    r_stale = client.post(
        "/api/v1/trials",
        json={**payload_ok, "request_id": "REQ-VER-STALE", "state_version": 10},
    )
    assert r_stale.status_code == 409

    # 舊版開關操作核准執行後，v0.2 state_version 應從 11 -> 12
    op_resp = client.post(
        "/switches/SW_F1_CB/operate",
        json={"closed": False, "approved": True, "operator_note": "同步版本測試"},
    )
    assert op_resp.status_code == 200
    assert app.state.v02_adapter.state_version == 12

    # 舊防重請求仍回原結果（防重優先於版本比對）
    r_replay = client.post("/api/v1/trials", json=payload_ok)
    assert r_replay.status_code == 200
    assert r_replay.json() == r_ok.json()


def test_b4_command_save_state_failure_does_not_bump_version_or_cache() -> None:
    """B4：execute_command 若保存狀態失敗，不得殘留錯誤 state_version 或防重快取。"""
    app = create_app(control_token="test-r2-token")
    adapter = app.state.v02_adapter
    client = TestClient(app, headers={"Authorization": "Bearer test-r2-token"})

    before_version = adapter.state_version
    before_switches = app.state.grid.get_switch_states().copy()
    orig_save = adapter._save_state

    def _boom() -> None:
        raise RuntimeError("模擬保存快照失敗")

    adapter._save_state = _boom
    cmd = {
        "run_id": "RAIN-002",
        "execution_id": "X-FAIL",
        "command_id": "CMD-FAIL-SAVE",
        "step": 1,
        "device_id": "SW-01",
        "target": "OPEN",
    }
    try:
        try:
            client.post("/api/v1/commands", json=cmd)
            raise AssertionError("預期應拋出保存失敗例外")
        except RuntimeError:
            pass
    finally:
        adapter._save_state = orig_save

    assert adapter.state_version == before_version
    assert app.state.grid.get_switch_states() == before_switches
    q_resp = client.post(
        "/api/v1/queries",
        json={"run_id": "RAIN-002", "execution_id": "X-FAIL", "command_id": "CMD-FAIL-SAVE"},
    )
    assert q_resp.status_code == 404


def test_b5_verification_unknown_execution_404_and_no_future_timestamp() -> None:
    """B5：未知執行回 404；成功驗證之 observed_at 保留微秒且不晚於目前 UTC 時間。"""
    app = create_app(control_token="test-r2-token")
    client = TestClient(app, headers={"Authorization": "Bearer test-r2-token"})

    r_missing = client.get("/api/v1/runs/RAIN-002/executions/X-UNKNOWN/verification")
    assert r_missing.status_code == 404

    cmd = {
        "run_id": "RAIN-002",
        "execution_id": "X-TIME",
        "command_id": "CMD-TIME-1",
        "step": 1,
        "device_id": "SW-01",
        "target": "OPEN",
    }
    r_cmd = client.post("/api/v1/commands", json=cmd)
    assert r_cmd.status_code == 200
    # 補齊 step 2 閉合 SW-02 恢復 MT-01 供電（未復電時 verification 會正確回 503）
    r_cmd2 = client.post(
        "/api/v1/commands",
        json={
            "run_id": "RAIN-002",
            "execution_id": "X-TIME",
            "command_id": "CMD-TIME-2",
            "step": 2,
            "device_id": "SW-02",
            "target": "CLOSED",
        },
    )
    assert r_cmd2.status_code == 200
    done_at = datetime.fromisoformat(r_cmd2.json()["completed_at"].replace("Z", "+00:00"))

    r_ver = client.get("/api/v1/runs/RAIN-002/executions/X-TIME/verification")
    now_utc = datetime.now(timezone.utc)
    assert r_ver.status_code == 200
    obs_at = datetime.fromisoformat(r_ver.json()["observed_at"].replace("Z", "+00:00"))
    assert obs_at > done_at
    assert obs_at <= now_utc


def test_b6_w5_partial_switch_states_and_dual_source_loop_ambiguity() -> None:
    """B6：部分 switch_states 不失轉供方向；雙電源閉環時聯絡開關方向標記為 ambiguous。"""
    grid = SixSectionGrid()
    catalog = load_fault_catalog()
    locator = RuleBasedFaultLocator(grid.get_topology_spec(), catalog)

    # 只提供有變更的三顆開關狀態（其餘開關未回報，應保留常態閉合推定）
    partial_states = {"SW_F1_CB": False, "SW_S1_S2": False, "SW_TIE": True}
    grid.set_switch_state("SW_F1_CB", False)
    grid.set_switch_state("SW_S1_S2", False)
    grid.set_switch_state("SW_TIE", True)
    grid.apply_fault("S2", fault_type="three_phase_short")
    snap = grid.solve_and_measure()

    res_partial = locator.locate_from_measurements(
        switch_currents_a=snap.switch_currents_a,
        switch_states=partial_states,
    )
    assert res_partial.status == "fault_located"
    assert res_partial.suspected_asset_id == "S2"

    # 雙電源閉環：F1 與 F2 出口皆閉合且聯絡開關閉合，SW_TIE 越限時應回報 ambiguous
    loop_states = {
        "SW_F1_CB": True,
        "SW_S1_S2": True,
        "SW_S2_S3": True,
        "SW_F2_CB": True,
        "SW_S4_S5": True,
        "SW_S5_S6": True,
        "SW_TIE": True,
    }
    loop_currents = {sw_id: 50.0 for sw_id in loop_states}
    loop_currents["SW_F1_CB"] = 600.0
    loop_currents["SW_F2_CB"] = 600.0
    loop_currents["SW_TIE"] = 500.0
    res_loop = locator.locate_from_measurements(
        switch_currents_a=loop_currents,
        switch_states=loop_states,
    )
    assert res_loop.is_fault_detected is True
    assert res_loop.status == "ambiguous"


def test_trial_id_length_bounded_and_path_safe_id_validation() -> None:
    """request_id 達 76/77/80 字元時 trial_id 不超過 80 字元；非法路徑 ID 回 422。"""
    app = create_app()
    client = TestClient(app)

    for length in (76, 77, 80):
        req_id = "R" * length
        resp = client.post(
            "/api/v1/trials",
            json={
                "run_id": "RAIN-002",
                "incident_id": "INC-02",
                "request_id": req_id,
                "state_version": 11,
                "excluded_devices": [],
                "evidence": [
                {
                    "source_id": "sim-01",
                    "event_id": "EV-301",
                    "checked_at": "2027-01-04T02:30:03Z",
                    "measurements": {"water_m": 0.35},
                }
            ],
            },
        )
        assert resp.status_code == 200
        for plan in resp.json()["plans"]:
            assert 1 <= len(plan["trial_id"]) <= 80

    # GET 路徑非法 ID（如含空白或過長）應在入口回 422
    bad_id = "A" * 81
    assert client.get(f"/api/v1/runs/{bad_id}/context").status_code == 422
    assert client.get(f"/api/v1/runs/RAIN-002/waveforms/{bad_id}").status_code == 422
    assert client.get(f"/api/v1/runs/RAIN-002/executions/{bad_id}/verification").status_code == 422


def test_s2_fault_with_high_water_blocks_sw02() -> None:
    """檢查報告驗收項 1：S2 故障且水位 >= 0.80 m（SW-03 排除）時，系統絕不會核准合上 SW-02。"""
    app = create_app()
    adapter = app.state.v02_adapter
    adapter._mapping["default_fault_section"] = "S2"
    client = TestClient(app)

    ctx = client.get("/api/v1/runs/RAIN-002/context").json()
    assert ctx["water_m"] >= 0.80
    assert "SW-03" in ctx["blocked_devices"]

    resp = client.post(
        "/api/v1/trials",
        json={
            "run_id": "RAIN-002",
            "incident_id": "INC-02",
            "request_id": "REQ-S2-FLOOD",
            "state_version": ctx["state_version"],
            "excluded_devices": ["SW-03"],
            "evidence": [
                {
                    "source_id": "sim-01",
                    "event_id": "EV-S2-FLOOD",
                    "checked_at": "2027-01-04T02:30:03Z",
                    "measurements": {"water_m": 0.82},
                }
            ],
        },
    )
    assert resp.status_code == 200
    plans = resp.json()["plans"]
    assert all(p["passed"] is False for p in plans)
    for plan in plans:
        assert not any(s["device_id"] == "SW-02" and s["target"] == "CLOSED" for s in plan["steps"])
        assert "SW-03" in plan["reason"]


def test_s3_fault_never_closes_sw02() -> None:
    """檢查報告驗收項 2：S3 故障時只隔離 SW-03，絕不會閉合聯絡開關 SW-02。"""
    # 1. 核心規劃器層級
    grid = SixSectionGrid()
    planner = RestorationPlanner(grid)
    s3_plan = planner.generate_plans("S3")[0]
    action_map = {a.asset_id: a.closed for a in s3_plan.all_actions}
    assert action_map.get("SW_TIE") is False
    assert s3_plan.restored_assets == []

    # 2. v0.2 契約適配層級
    app = create_app()
    adapter = app.state.v02_adapter
    adapter._mapping["default_fault_section"] = "S3"
    client = TestClient(app)

    resp = client.post(
        "/api/v1/trials",
        json={
            "run_id": "RAIN-002",
            "incident_id": "INC-03",
            "request_id": "REQ-S3-NO-TIE",
            "state_version": adapter.state_version,
            "excluded_devices": [],
            "evidence": [
                {
                    "source_id": "sim-01",
                    "event_id": "EV-301",
                    "checked_at": "2027-01-04T02:30:03Z",
                    "measurements": {"water_m": 0.35},
                }
            ],
        },
    )
    assert resp.status_code == 200
    plans = {p["plan_id"]: p for p in resp.json()["plans"]}
    assert plans["P1"]["passed"] is True
    assert not any(s["device_id"] == "SW-02" and s["target"] == "CLOSED" for s in plans["P1"]["steps"])
    assert {"device_id": "SW-03", "target": "OPEN"} in plans["P1"]["steps"]
    # Round 3：末端隔離無轉供區段，不可虛報復電戶數或要求已隔離的 MT-01 電壓
    assert plans["P1"]["restored_users"] == 0
    assert plans["P1"]["critical_sites"] == 0
    assert plans["P1"]["check"] is None


def test_round3_b1_omitted_loading_pct_and_b2_water_evidence_auto_exclude_and_b6_loop() -> None:
    """Round 3 回歸測試：省略 loading_pct 判不安全、水位證據自動排除 SW-03、閉環單出口過流仍 ambiguous。"""
    from src.schemas import LineMeasurement, SwitchMeasurement

    # B1：省略 loading_pct（依賴 Pydantic default=0.0）
    grid = SixSectionGrid()
    topo = grid.get_topology_spec()
    plan = RestorationPlanner(grid).generate_plans("S1")[0]
    snap = grid.solve_and_measure()
    omitted_sw = {
        sw_id: SwitchMeasurement(asset_id=sw_id, closed=m.closed, rated_current_a=m.rated_current_a)
        for sw_id, m in snap.switch_measurements.items()
    }
    omitted_ln = {
        ln_id: LineMeasurement(asset_id=ln_id, section_id=m.section_id, rated_current_a=m.rated_current_a)
        for ln_id, m in snap.line_measurements.items()
    }
    bad_snap = snap.model_copy(
        update={
            "switch_measurements": omitted_sw,
            "line_measurements": omitted_ln,
            "bus_phase_voltages_pu": {
                **snap.bus_phase_voltages_pu,
                "b_s1_in": {"A": 0.0, "B": 0.0, "C": 0.0},
                "b_s1_out": {"A": 0.0, "B": 0.0, "C": 0.0},
            },
        }
    )
    res_b1 = RestorationPlanner._build_evaluation_result(
        plan=plan,
        topology=topo,
        telemetry=bad_snap,
        v_min_limit=0.95,
        v_max_limit=1.05,
        loading_limit=100.0,
        state_restored=True,
    )
    assert res_b1.is_safe is False
    assert any("負載率缺失" in v for v in res_b1.violations)

    # B2：呼叫端漏傳 excluded_devices，但 evidence 含 water_m=0.82 -> 服務端自動排除 SW-03
    app = create_app()
    adapter = app.state.v02_adapter
    adapter._mapping["default_fault_section"] = "S2"
    client = TestClient(app)
    r_b2 = client.post(
        "/api/v1/trials",
        json={
            "run_id": "RAIN-002",
            "incident_id": "INC-02",
            "request_id": "REQ-WATER-AUTO-EX",
            "state_version": adapter.state_version,
            "excluded_devices": [],
            "evidence": [
                {
                    "source_id": "sim-01",
                    "event_id": "EV-WL",
                    "checked_at": "2027-01-04T02:30:03Z",
                    "measurements": {"water_m": 0.82},
                }
            ],
        },
    )
    assert r_b2.status_code == 200
    assert all(p["passed"] is False for p in r_b2.json()["plans"])

    # B6：雙電源閉環下僅 F1 出口過流，仍須判定 ambiguous
    locator = RuleBasedFaultLocator(topo, load_fault_catalog())
    all_closed = {sw["asset_id"]: True for sw in topo["switches"]}
    currents = {sw_id: 50.0 for sw_id in all_closed}
    currents["SW_F1_CB"] = 600.0
    res_b6 = locator.locate_from_measurements(switch_currents_a=currents, switch_states=all_closed)
    assert res_b6.status == "ambiguous"

