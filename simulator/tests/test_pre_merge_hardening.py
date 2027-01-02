"""合併前深度健檢 8 大項修復回歸測試。"""

from __future__ import annotations

import atexit
import json
import math
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError

from scripts import run_phase4_smoke, run_rain002_publisher
from src import api as api_module
from src import state_store as state_store_module
from src.ieee13_grid import IEEE13Grid
from src.locator import RuleBasedFaultLocator
from src.mqtt_publisher import (
    BackendAuthClient,
    MqttQoS1Publisher,
    Rain002PublisherService,
    _encode_utf8,
    _is_query_ready,
    build_rain002_bundle,
    derive_rain_event_ids,
)
from src.opendss_runtime import is_on_opendss_thread
from src.restoration import RestorationPlanner
from src.schemas import (
    ActiveFaultSpec,
    GridStateSnapshot,
    LocateRequest,
    PlanEvaluateRequest,
    RestorationPlan,
)
from src.six_section_grid import SixSectionGrid
from src.state_store import SimulatorStateStore
from src.v02_adapter import _parse_rfc3339
from src.v02_schemas import SafeId, TrialCheck, TrialPlanResult, TrialStep


# ---------------------------------------------------------------------------
# 1. src/api.py
# ---------------------------------------------------------------------------


def test_api_lazy_import_does_not_lock_or_fail_on_bad_env(tmp_path: Path) -> None:
    """匯入 src.api.create_app 不得觸發模組層 create_app() 搶鎖或因環境變數炸裂。"""
    sim_root = Path(__file__).resolve().parent.parent
    corrupt_state = tmp_path / "corrupt_state.json"
    corrupt_state.write_text("{broken json", encoding="utf-8")

    env_bad = {
        **os.environ,
        "SIMULATOR_STATE_FILE": str(corrupt_state),
        "SIMULATOR_ALLOW_HTTP_CONTROL": "not-a-bool",
    }
    proc_bad = subprocess.run(
        [sys.executable, "-c", "from src.api import create_app; print(callable(create_app))"],
        cwd=str(sim_root),
        env=env_bad,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 0, proc_bad.stderr
    assert "True" in proc_bad.stdout

    # 設定合法 SIMULATOR_STATE_FILE 時，匯入 create_app 後自行建立實例絕不會搶鎖衝突
    valid_state = tmp_path / "valid_state.json"
    env_ok = {
        **os.environ,
        "SIMULATOR_STATE_FILE": str(valid_state),
        "SIMULATOR_ALLOW_HTTP_CONTROL": "true",
    }
    proc_ok = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from fastapi.testclient import TestClient; "
                "from src.api import create_app; "
                "app = create_app(); "
                "exec('with TestClient(app) as c: assert c.get(\"/health\").status_code == 200')"
            ),
        ],
        cwd=str(sim_root),
        env=env_ok,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr

    # 驗證 PEP 562 懶載入並快取 src.api:app
    orig_default = api_module._default_app
    api_module._default_app = None
    try:
        lazy_app_1 = api_module.app
        lazy_app_2 = api_module.app
        assert lazy_app_1 is lazy_app_2
        with pytest.raises(AttributeError):
            _ = getattr(api_module, "non_existent_attr_xyz")
    finally:
        if api_module._default_app is not None and api_module._default_app.state.state_store is not None:
            api_module._default_app.state.state_store.release_lock()
        api_module._default_app = orig_default


def test_api_lifespan_reentry_reacquires_state_lock(tmp_path: Path) -> None:
    """同實例第二次進入 lifespan 必須重新取得狀態檔獨占鎖。"""
    state_file = tmp_path / "reentry.json"
    app = api_module.create_app(state_file=state_file)

    with TestClient(app) as c1:
        assert c1.get("/health").status_code == 200
        with pytest.raises(RuntimeError, match="獨占鎖定"):
            api_module.create_app(state_file=state_file)

    # 離開第一個 lifespan 後鎖已釋放，再次進入同實例 lifespan 應重新持鎖
    with TestClient(app) as c2:
        assert c2.get("/health").status_code == 200
        with pytest.raises(RuntimeError, match="獨占鎖定"):
            api_module.create_app(state_file=state_file)

    # 離開第二個 lifespan 後鎖已釋放，新實例可接手
    app_next = api_module.create_app(state_file=state_file)
    with TestClient(app_next) as c3:
        assert c3.get("/health").status_code == 200


def test_api_http_exception_with_dict_detail_returns_json_not_500() -> None:
    """StarletteHTTPException detail 為 dict 時不得因不可雜湊而回 500。"""
    app = api_module.create_app(state_file="")

    @app.get("/_test/dict-http-error")
    def _raise_dict_error() -> None:
        raise HTTPException(409, detail={"code": "STALE_DRAFT", "reason": "version mismatch"})

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/_test/dict-http-error")
        assert resp.status_code == 409
        assert resp.json() == {
            "detail": {"code": "STALE_DRAFT", "reason": "version mismatch"},
            "is_simulated": True,
        }


def test_api_multi_instance_activate_grid_preserves_direct_grid_mutations() -> None:
    """無論目標實例是否為作用中，跨實例切換皆不得抹除直接施加於 app.state.grid 的變更。"""
    # 情境 A：先變更作用中實例 app1，再建立並切換至 app2
    app1 = api_module.create_app(state_file="")
    with app1.state.lock:
        app1.state.grid.apply_fault("S2")
        app1.state.grid.set_load_scale(1.25)

    app2 = api_module.create_app(state_file="")
    with TestClient(app2) as c2, TestClient(app1) as c1:
        s2 = c2.get("/grid/state").json()
        assert s2["fault_asset_id"] is None
        assert s2["load_scale"] == pytest.approx(1.0)

        s1 = c1.get("/grid/state").json()
        assert s1["fault_asset_id"] == "S2"
        assert s1["load_scale"] == pytest.approx(1.25)

    # 情境 B：app1 與 app2 皆已建立，雙向對「非作用中」實例直接施加變更並交錯／併發查詢
    app_a = api_module.create_app(state_file="")
    app_b = api_module.create_app(state_file="")  # 此時 _active_grid 指向 app_b.state.grid
    with app_a.state.lock:
        app_a.state.grid.apply_fault("S3")
        app_a.state.grid.set_load_scale(1.15)
        app_a.state.grid.set_switch_state("SW_F1_CB", False)

    with TestClient(app_a) as ca, TestClient(app_b) as cb:
        sb_1 = cb.get("/grid/state").json()
        assert sb_1["fault_asset_id"] is None
        assert sb_1["load_scale"] == pytest.approx(1.0)
        assert sb_1["switch_states"]["SW_F1_CB"] is True

        sa_1 = ca.get("/grid/state").json()
        assert sa_1["fault_asset_id"] == "S3"
        assert sa_1["load_scale"] == pytest.approx(1.15)
        assert sa_1["switch_states"]["SW_F1_CB"] is False

        # 此時 _active_grid 指向 app_a，再對非作用中的 app_b 直接施加變更
        with app_b.state.lock:
            app_b.state.grid.apply_fault("S5")
            app_b.state.grid.set_load_scale(1.35)

        def _query_a() -> dict[str, Any]:
            return ca.get("/grid/state").json()

        def _query_b() -> dict[str, Any]:
            return cb.get("/grid/state").json()

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs_a = [pool.submit(_query_a) for _ in range(4)]
            futs_b = [pool.submit(_query_b) for _ in range(4)]
            for res_a in (f.result() for f in futs_a):
                assert res_a["fault_asset_id"] == "S3"
                assert res_a["load_scale"] == pytest.approx(1.15)
                assert res_a["switch_states"]["SW_F1_CB"] is False
            for res_b in (f.result() for f in futs_b):
                assert res_b["fault_asset_id"] == "S5"
                assert res_b["load_scale"] == pytest.approx(1.35)
                assert res_b["switch_states"]["SW_F1_CB"] is True


# ---------------------------------------------------------------------------
# 2. src/state_store.py
# ---------------------------------------------------------------------------


def test_state_store_atexit_unregister_and_fork_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """release_lock() 必須反註冊 atexit，重新 acquire_lock() 再註冊；fork 重置清空鎖集合。"""
    registered: list[Any] = []
    unregistered: list[Any] = []
    orig_reg = atexit.register
    orig_unreg = atexit.unregister

    def _track_reg(fn: Any, *args: Any, **kwargs: Any) -> Any:
        registered.append(fn)
        return orig_reg(fn, *args, **kwargs)

    def _track_unreg(fn: Any) -> None:
        unregistered.append(fn)
        orig_unreg(fn)

    monkeypatch.setattr(atexit, "register", _track_reg)
    monkeypatch.setattr(atexit, "unregister", _track_unreg)

    store = SimulatorStateStore(tmp_path / "lock_test.json")
    assert len(registered) == 0

    store.acquire_lock()
    store.acquire_lock()  # 冪等重入
    assert len(registered) == 1
    assert store.path in state_store_module._ACTIVE_STATE_PATHS

    store.release_lock()
    assert len(unregistered) == 1
    assert store.path not in state_store_module._ACTIVE_STATE_PATHS

    # 重新取得鎖時再次註冊
    store.acquire_lock()
    assert len(registered) == 2
    store.release_lock()
    assert len(unregistered) == 2

    # 測試 fork 重置輔助函式
    fake_path = tmp_path / "fork_fake.json"
    state_store_module._ACTIVE_STATE_PATHS.add(fake_path)
    state_store_module._reset_state_locks_after_fork()
    assert fake_path not in state_store_module._ACTIVE_STATE_PATHS


# ---------------------------------------------------------------------------
# 3. src/ieee13_grid.py
# ---------------------------------------------------------------------------


def test_ieee13_redirect_preserves_cwd_and_avoids_redundant_rebuild(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IEEE13Grid 不得改變 os.getcwd()，且連續求解應透過 _ensure_model_loaded() 重用模型。"""
    orig_cwd = os.getcwd()
    grid = IEEE13Grid()
    assert os.getcwd() == orig_cwd

    snap1 = grid.solve_and_measure()
    assert snap1.converged is True
    assert os.getcwd() == orig_cwd

    rebuild_calls = 0
    orig_rebuild = grid._rebuild_opendss_model

    def _counting_rebuild() -> None:
        nonlocal rebuild_calls
        rebuild_calls += 1
        orig_rebuild()

    monkeypatch.setattr(grid, "_rebuild_opendss_model", _counting_rebuild)
    snap2 = grid.solve_and_measure()
    assert snap2.converged is True
    assert rebuild_calls == 0
    assert os.getcwd() == orig_cwd


def test_ieee13_run_dss_raises_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """IEEE13Grid._run_dss() 必須檢核 dss.Error.Description() 並拋出 RuntimeError。"""
    import src.ieee13_grid as ieee13_module

    grid = IEEE13Grid()

    class _FakeText:
        def Command(self, _: str) -> None:
            pass

    class _FakeError:
        def Description(self) -> str:
            return "simulated OpenDSS command error"

    class _FakeDss:
        Text = _FakeText()
        Error = _FakeError()

    monkeypatch.setattr(ieee13_module, "get_dss", lambda: _FakeDss())
    with pytest.raises(RuntimeError, match="OpenDSS 指令執行失敗"):
        grid._run_dss("SomeCommand")


def test_ieee13_slg_low_impedance_not_marked_deenergized() -> None:
    """三相節點 671 單相低阻抗短路時，B/C 相仍帶電，不得誤判為整節點失電 0.0 pu。"""
    grid = IEEE13Grid()
    grid.apply_fault("SEC_670_671", fault_type="single_line_to_ground", r_ohm=1e-4)
    snap = grid.solve_and_measure()

    assert snap.converged is True
    p671 = snap.bus_phase_voltages_pu["671"]
    assert p671["B"] > 1.1 and p671["C"] > 1.1
    assert "節點 671 失電 (0.0 pu)" not in snap.anomalies
    assert any("節點 671 電壓過低" in msg for msg in snap.anomalies)


def test_ieee13_apply_fault_and_restore_validation_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IEEE13Grid 須拒絕非有限 r_ohm／快照數值與未知開關，且重建失敗時回滾記憶體狀態。"""
    grid = IEEE13Grid()
    for bad_r in (math.inf, -math.inf, math.nan, 0.0, -1.0):
        with pytest.raises(ValueError):
            grid.apply_fault("SEC_650_632", r_ohm=bad_r)

    snap = grid.snapshot_state()
    bad_sw_snap = snap.model_copy(update={"switch_states": {**snap.switch_states, "SW_BOGUS": True}})
    with pytest.raises(ValueError, match="未知開關"):
        grid.restore_state(bad_sw_snap)

    bad_scale_snap = GridStateSnapshot.model_construct(
        site_id=grid.site_id,
        switch_states=snap.switch_states,
        active_faults=[],
        load_scale=math.inf,
        rated_current_overrides={},
    )
    with pytest.raises(ValueError, match="負載倍率"):
        grid.restore_state(bad_scale_snap)

    bad_override_snap = GridStateSnapshot.model_construct(
        site_id=grid.site_id,
        switch_states=snap.switch_states,
        active_faults=[],
        load_scale=1.0,
        rated_current_overrides={"Line.650632": math.nan},
    )
    with pytest.raises(ValueError, match="額定電流"):
        grid.restore_state(bad_override_snap)

    # 重建失敗時回滾 _active_faults 與 _last_fault_metadata
    monkeypatch.setattr(
        grid,
        "_rebuild_opendss_model",
        lambda: (_ for _ in ()).throw(RuntimeError("模擬重建失敗")),
    )
    with pytest.raises(RuntimeError, match="模擬重建失敗"):
        grid.apply_fault("SEC_650_632", fault_type="three_phase_short")
    assert grid.get_active_faults() == []
    assert grid.get_last_fault_metadata() == []


# ---------------------------------------------------------------------------
# 4. src/six_section_grid.py, src/schemas.py, src/restoration.py
# ---------------------------------------------------------------------------


def test_six_section_slg_collapse_phase_and_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    """SixSectionGrid 單相接地崩潰相須納入欠壓與 min_energized_voltage_pu；重建失敗須回滾。"""
    grid = SixSectionGrid()
    for bad_r in (math.inf, math.nan, 0.0, -0.5):
        with pytest.raises(ValueError):
            grid.apply_fault("S1", r_ohm=bad_r)

    grid.apply_fault("S1", fault_type="single_line_to_ground", r_ohm=1e-4)
    snap = grid.solve_and_measure()
    assert snap.converged is True
    assert snap.bus_phase_voltages_pu["b_s1_out"]["A"] <= 1e-3
    assert snap.bus_phase_voltages_pu["b_s1_out"]["B"] > 1.0
    assert snap.min_energized_voltage_pu is not None and snap.min_energized_voltage_pu < 0.01
    assert any("b_s1_out (A相) 電壓過低" in msg for msg in snap.anomalies)

    grid.reset_to_baseline()
    # restore_state 驗證非有限 load_scale / rated_current_overrides
    base_snap = grid.snapshot_state()
    bad_snap = GridStateSnapshot.model_construct(
        site_id=grid.site_id,
        switch_states=base_snap.switch_states,
        active_faults=[],
        load_scale=math.nan,
        rated_current_overrides={},
    )
    with pytest.raises(ValueError, match="負載倍率"):
        grid.restore_state(bad_snap)

    bad_ov_snap = GridStateSnapshot.model_construct(
        site_id=grid.site_id,
        switch_states=base_snap.switch_states,
        active_faults=[],
        load_scale=1.0,
        rated_current_overrides={"SW_TIE": -5.0},
    )
    with pytest.raises(ValueError, match="額定電流"):
        grid.restore_state(bad_ov_snap)

    # set_load_scale / set_rated_current_override / apply_fault 重建失敗時回滾
    monkeypatch.setattr(
        grid,
        "_rebuild_opendss_model",
        lambda: (_ for _ in ()).throw(RuntimeError("模擬重建中斷")),
    )
    with pytest.raises(RuntimeError, match="模擬重建中斷"):
        grid.set_load_scale(1.8)
    assert grid.get_load_scale() == pytest.approx(1.0)

    with pytest.raises(RuntimeError, match="模擬重建中斷"):
        grid.set_rated_current_override("SW_TIE", 100.0)
    assert grid.get_rated_current_overrides() == {}

    with pytest.raises(RuntimeError, match="模擬重建中斷"):
        grid.apply_fault("S1")
    assert grid.get_active_faults() == []


def test_schemas_reject_non_finite_and_negative_locate_currents() -> None:
    """Pydantic 模型必須拒絕 NaN/Inf 與負數開關電流。"""
    with pytest.raises(ValidationError):
        ActiveFaultSpec(fault_asset_id="S1", bus_name="b_s1_out", fault_type="three_phase_short", r_ohm=math.inf)
    with pytest.raises(ValidationError):
        GridStateSnapshot(site_id="SITE", switch_states={}, load_scale=math.inf)
    with pytest.raises(ValidationError):
        LocateRequest(switch_currents_a={"SW_F1_CB": math.nan})
    with pytest.raises(ValidationError):
        LocateRequest(switch_currents_a={"SW_F1_CB": -1.0})
    with pytest.raises(ValidationError):
        LocateRequest(switch_currents_a={"SW_F1_CB": 100.0}, fault_threshold_a=math.inf)
    with pytest.raises(ValidationError):
        PlanEvaluateRequest(fault_asset_id="S1", load_scale=math.inf)


def test_restoration_validates_limits_and_excludes_shared_healthy_bus() -> None:
    """evaluate_plan 驗證限值合法性；共用母線拓樸不可把健康上游母線誤列為 isolated_buses。"""
    grid = SixSectionGrid()
    planner = RestorationPlanner(grid)
    plan = planner.generate_plans("S1")[0]

    with pytest.raises(ValueError, match="voltage_min_pu"):
        planner.evaluate_plan(plan, voltage_min_pu=math.nan)
    with pytest.raises(ValueError, match="voltage_max_pu"):
        planner.evaluate_plan(plan, voltage_max_pu=math.inf)
    with pytest.raises(ValueError, match="max_loading_limit_pct"):
        planner.evaluate_plan(plan, max_loading_limit_pct=-10.0)
    with pytest.raises(ValueError, match="電壓下限"):
        planner.evaluate_plan(plan, voltage_min_pu=1.08, voltage_max_pu=0.95)

    # 驗證 evaluate_plan 在單次 OpenDSS 專用執行緒呼叫中原子執行
    hook_on_worker: list[bool] = []
    res_atomic = planner.evaluate_plan(
        plan,
        _post_action_hook=lambda: hook_on_worker.append(is_on_opendss_thread()),
    )
    assert res_atomic.is_safe is True
    assert hook_on_worker == [True]

    # 構造共用母線拓樸：健康段 SEC_UP (source->bus_shared) 與隔離段 SEC_ISO (bus_shared->bus_iso)
    shared_topo = {
        "site_id": "SITE_SHARED_BUS",
        "source": {"bus": "source"},
        "switches": [],
        "sections": [
            {"asset_id": "SEC_UP", "bus1": "source", "bus2": "bus_shared", "available_phases": [1, 2, 3]},
            {"asset_id": "SEC_ISO", "bus1": "bus_shared", "bus2": "bus_iso", "available_phases": [1, 2, 3]},
        ],
    }
    base_tel = grid.solve_and_measure().model_copy(
        update={
            "site_id": "SITE_SHARED_BUS",
            "bus_voltages_pu": {"source": 1.0, "bus_shared": 0.99, "bus_iso": 0.0},
            "bus_phase_voltages_pu": {
                "source": {"A": 1.0, "B": 1.0, "C": 1.0},
                "bus_shared": {"A": 0.99, "B": 0.99, "C": 0.99},
                "bus_iso": {"A": 0.0, "B": 0.0, "C": 0.0},
            },
            "switch_measurements": {},
            "line_measurements": {},
        }
    )
    iso_plan = RestorationPlan(
        plan_id="PLAN_SHARED",
        site_id="SITE_SHARED_BUS",
        fault_asset_id="SEC_ISO",
        description="共用母線隔離測試",
        isolated_assets=["SEC_ISO"],
        restored_assets=[],
    )
    res = RestorationPlanner._build_evaluation_result(
        plan=iso_plan,
        topology=shared_topo,
        telemetry=base_tel,
        v_min_limit=0.95,
        v_max_limit=1.05,
        loading_limit=100.0,
        state_restored=True,
    )
    assert res.is_safe is True
    assert res.violations == []


# ---------------------------------------------------------------------------
# 5. src/locator.py
# ---------------------------------------------------------------------------


def test_locator_reads_baseline_max_current_a_from_ieee13_config() -> None:
    """RuleBasedFaultLocator 須同時支援 baseline_max_current_a（對齊 ieee13_config.json）。"""
    ieee = IEEE13Grid()
    locator = RuleBasedFaultLocator(ieee.get_topology_spec(), use_ratio_threshold=True)
    threshold = locator.get_switch_threshold_a("SW_684_652")
    assert threshold == pytest.approx(62.7 * 1.65, rel=1e-3)


def test_locator_missing_downstream_switch_no_fake_zero_and_lower_confidence() -> None:
    """下游相鄰開關缺測時絕不可偽造 0.00 A 佐證與高信心定位。"""
    grid = SixSectionGrid()
    locator = RuleBasedFaultLocator(grid.get_topology_spec())

    # 模擬 S3 故障但遺失 SW_S2_S3 電流量測
    req_missing = LocateRequest(
        site_id=grid.site_id,
        switch_currents_a={
            "SW_F1_CB": 3200.0,
            "SW_S1_S2": 3180.0,
            "SW_F2_CB": 90.0,
            "SW_S4_S5": 60.0,
            "SW_S5_S6": 30.0,
            "SW_TIE": 0.0,
        },
    )
    res_missing = locator.locate(req_missing)
    assert res_missing.is_fault_detected is True
    assert not any("SW_S2_S3 電流 0.00 A" in ev for ev in res_missing.evidence)
    assert any("SW_S2_S3" in ev and "缺少電流量測" in ev for ev in res_missing.evidence)
    assert any("SW_S2_S3" in r and "缺少電流量測" in r for r in res_missing.reasons)
    assert res_missing.confidence < 0.75

    # 對照組：有完整下游量測（SW_S2_S3=20 A）時信心較高
    req_full = LocateRequest(
        site_id=grid.site_id,
        switch_currents_a={**req_missing.switch_currents_a, "SW_S2_S3": 20.0},
    )
    res_full = locator.locate(req_full)
    assert res_full.confidence > res_missing.confidence + 0.2


# ---------------------------------------------------------------------------
# 6. src/v02_adapter.py & src/v02_schemas.py
# ---------------------------------------------------------------------------


def test_v02_redundant_step_filtering_p2_and_non_finite_failed_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_trial() 濾除冗餘開關步驟、P2 使用含水位排除之 switch 裝置、非有限負載率回 None。"""
    app = api_module.create_app(control_token="tok-v02", state_file="")
    adapter = app.state.v02_adapter
    client = TestClient(app, headers={"Authorization": "Bearer tok-v02"})

    # 1. S3 故障於基準狀態下 SW-02 原為 OPEN，P1 不得輸出冗餘的 SW-02 -> OPEN
    adapter._mapping["default_fault_section"] = "S3"
    r_s3 = client.post(
        "/api/v1/trials",
        json={
            "run_id": "RAIN-002",
            "incident_id": "INC-03",
            "request_id": "REQ-S3-CLEAN",
            "state_version": adapter.state_version,
            "excluded_devices": [],
            "evidence": [
                {
                    "source_id": "sim-01",
                    "event_id": "EV-LOW-W",
                    "checked_at": "2027-01-04T02:30:03Z",
                    "measurements": {"water_m": 0.30},
                }
            ],
        },
    )
    assert r_s3.status_code == 200
    p1_s3 = r_s3.json()["plans"][0]
    assert p1_s3["passed"] is True
    assert p1_s3["steps"] == [{"device_id": "SW-03", "target": "OPEN"}]

    # 2. 切回 S1，只傳非開關 excluded_devices=["WL-01"] 且低水位 -> 不應生成假 switch P2
    adapter._mapping["default_fault_section"] = "S1"
    r_wl = client.post(
        "/api/v1/trials",
        json={
            "run_id": "RAIN-002",
            "incident_id": "INC-02",
            "request_id": "REQ-WL-ONLY",
            "state_version": adapter.state_version,
            "excluded_devices": ["WL-01"],
            "evidence": [
                {
                    "source_id": "sim-01",
                    "event_id": "EV-LOW-W",
                    "checked_at": "2027-01-04T02:30:03Z",
                    "measurements": {"water_m": 0.30},
                }
            ],
        },
    )
    assert r_wl.status_code == 200
    assert [p["plan_id"] for p in r_wl.json()["plans"]] == ["P1"]

    # 3. 高水位自動排除（excluded_devices=[]）應自動產生對照方案 P2
    r_auto_p2 = client.post(
        "/api/v1/trials",
        json={
            "run_id": "RAIN-002",
            "incident_id": "INC-02",
            "request_id": "REQ-AUTO-P2",
            "state_version": adapter.state_version,
            "excluded_devices": [],
            "evidence": [
                {
                    "source_id": "sim-01",
                    "event_id": "EV-HI-W",
                    "checked_at": "2027-01-04T02:30:03Z",
                    "measurements": {"water_m": 0.85},
                }
            ],
        },
    )
    assert r_auto_p2.status_code == 200
    assert {p["plan_id"] for p in r_auto_p2.json()["plans"]} == {"P1", "P2"}

    # 4. 失敗方案若 max_loading_pct 為 NaN -> peak_load_pct 回 None，不爆 500
    orig_eval = adapter._planner.evaluate_plan

    def _nan_eval(plan: RestorationPlan, **kwargs: Any) -> Any:
        res = orig_eval(plan, **kwargs)
        return res.model_copy(update={"is_safe": False, "max_loading_pct": math.nan, "violations": ["模擬異常"]})

    monkeypatch.setattr(adapter._planner, "evaluate_plan", _nan_eval)
    r_nan = client.post(
        "/api/v1/trials",
        json={
            "run_id": "RAIN-002",
            "incident_id": "INC-02",
            "request_id": "REQ-NAN-LOAD",
            "state_version": adapter.state_version,
            "excluded_devices": [],
            "evidence": [
                {
                    "source_id": "sim-01",
                    "event_id": "EV-LOW-W",
                    "checked_at": "2027-01-04T02:30:03Z",
                    "measurements": {"water_m": 0.30},
                }
            ],
        },
    )
    assert r_nan.status_code == 200
    assert r_nan.json()["plans"][0]["passed"] is False
    assert r_nan.json()["plans"][0]["peak_load_pct"] is None


def test_v02_failed_command_unmapped_switch_strict_types_and_state_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """驗證 FAILED 不寫入完成表、拒收未映射開關、strict=True 拒收 bool->int、載入狀態嚴檢。"""
    app = api_module.create_app(control_token="tok-v02", state_file="")
    adapter = app.state.v02_adapter
    client = TestClient(app, headers={"Authorization": "Bearer tok-v02"})

    # 1. 未映射內部開關名 SW_F2_CB -> 404
    r_unmapped = client.post(
        "/api/v1/commands",
        json={
            "run_id": "RAIN-002",
            "execution_id": "X-UNMAP",
            "command_id": "CMD-UNMAP",
            "step": 1,
            "device_id": "SW_F2_CB",
            "target": "OPEN",
        },
    )
    assert r_unmapped.status_code == 404

    # 2. strict=True 拒收 JSON bool 隱式轉 int (step: true)
    r_bool_step = client.post(
        "/api/v1/commands",
        json={
            "run_id": "RAIN-002",
            "execution_id": "X-BOOL",
            "command_id": "CMD-BOOL",
            "step": True,
            "device_id": "SW-01",
            "target": "OPEN",
        },
    )
    assert r_bool_step.status_code == 422

    # 3. FAILED 指令不得寫入 _execution_last_completed，/verification 必須回 404
    orig_solve = adapter._grid.solve_and_measure

    def _mismatched_solve() -> Any:
        tel = orig_solve()
        return tel.model_copy(update={"switch_states": {**tel.switch_states, "SW_F1_CB": True}})

    monkeypatch.setattr(adapter._grid, "solve_and_measure", _mismatched_solve)
    r_fail = client.post(
        "/api/v1/commands",
        json={
            "run_id": "RAIN-002",
            "execution_id": "X-FAIL-ONLY",
            "command_id": "CMD-FAIL-ONLY",
            "step": 1,
            "device_id": "SW-01",
            "target": "OPEN",
        },
    )
    assert r_fail.status_code == 200
    assert r_fail.json()["status"] == "FAILED"
    assert ("RAIN-002", "X-FAIL-ONLY") not in adapter._execution_last_completed

    monkeypatch.setattr(adapter._grid, "solve_and_measure", orig_solve)
    r_ver = client.get("/api/v1/runs/RAIN-002/executions/X-FAIL-ONLY/verification")
    assert r_ver.status_code == 404

    # 4. _parse_rfc3339 拒收 naive 時間
    with pytest.raises(ValueError, match="時區"):
        _parse_rfc3339("2027-01-04T02:30:00")

    # 5. load_persistent_state 驗證 command_cache.completed_at 與拒絕重複鍵
    base_state = adapter.export_persistent_state()
    bad_cmd_state = {
        **base_state,
        "command_cache": {
            "CMD-NAIVE": {
                "sig": "sig-1",
                "reply": {
                    "run_id": "RAIN-002",
                    "execution_id": "X-1",
                    "command_id": "CMD-NAIVE",
                    "step": 1,
                    "device_id": "SW-01",
                    "target": "OPEN",
                    "status": "SUCCEEDED",
                    "actual": "OPEN",
                    "completed_at": "2027-01-04T02:30:00",
                },
            }
        },
    }
    with pytest.raises(ValueError, match="時區"):
        adapter.load_persistent_state(bad_cmd_state)

    dup_exec_state = {
        **base_state,
        "execution_last_completed": [
            {"run_id": "RAIN-002", "execution_id": "X-1", "completed_at": "2027-01-04T02:30:00Z"},
            {"run_id": "RAIN-002", "execution_id": "X-1", "completed_at": "2027-01-04T02:30:05Z"},
        ],
    }
    with pytest.raises(ValueError, match="重複鍵"):
        adapter.load_persistent_state(dup_exec_state)


# ---------------------------------------------------------------------------
# 7. src/mqtt_publisher.py & scripts/run_rain002_publisher.py
# ---------------------------------------------------------------------------


def test_backend_auth_client_normalizes_api_v1_url_and_disables_trust_env() -> None:
    """BackendAuthClient 移除結尾 /api/v1 防雙重路徑，並停用 trust_env。"""
    seen_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "tok-norm"})
        if request.url.path == "/api/v1/auth/logout":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    with BackendAuthClient("http://backend:8000/api/v1/", transport=httpx.MockTransport(_handler)) as client:
        assert client._client._trust_env is False
        client.login("sim-svc", "dummy-pass")
    assert seen_paths == ["/api/v1/auth/login", "/api/v1/auth/logout"]


def test_rain002_publisher_sleep_before_timestamp_and_short_polling() -> None:
    """第 2 輪心跳先 sleep 再取時間戳；MQTT 發佈後短輪詢等待後端入庫。"""
    order: list[str] = []
    poll_count = 0

    class _MemPub:
        def publish_json(self, topic: str, payload: dict[str, Any], qos: int = 1) -> None:
            pass

    def _sleep(sec: float) -> None:
        order.append(f"sleep:{sec}")

    def _ts() -> str:
        order.append("ts")
        return "2027-01-04T02:30:05Z"

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "tok-poll"})
        if request.url.path == "/api/v1/runs/RAIN-002/devices":
            return httpx.Response(200, json={"registered": 5})
        if request.url.path == "/api/v1/incidents":
            poll_count += 1
            return httpx.Response(200, json=[] if poll_count == 1 else [{"incident_id": "INC-02"}])
        if request.url.path == "/api/v1/runs/RAIN-002/connectivity-summary":
            return httpx.Response(
                200,
                json={"status": "PENDING"} if poll_count == 1 else {"status": "ONLINE", "online": 2},
            )
        if request.url.path == "/api/v1/auth/logout":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    with BackendAuthClient("http://127.0.0.1:8000", transport=httpx.MockTransport(_handler)) as client:
        svc = Rain002PublisherService(client, _MemPub())
        summary = svc.run_once(
            username="sim-svc",
            password="dummy-pass",
            heartbeat_rounds=2,
            heartbeat_interval_s=5.0,
            query_poll_attempts=3,
            query_poll_interval_s=0.1,
            sleep_fn=_sleep,
            timestamp_fn=_ts,
        )
    assert order[:2] == ["sleep:5.0", "ts"]
    assert poll_count == 2
    assert summary["incidents"] == [{"incident_id": "INC-02"}]
    assert summary["connectivity_summary"] == {"status": "ONLINE", "online": 2}


def test_rain002_bundle_hash_collision_free_and_mqtt_publisher_guards() -> None:
    """非 RAIN-002 批次事件 ID 區分大小寫不撞鍵且 <= 80；MQTT 檢核 password-without-user 與 UTF-8 長度。"""
    b_lower = build_rain002_bundle(run_id="rain_01")
    b_upper = build_rain002_bundle(run_id="RAIN.01")
    b_long_a = build_rain002_bundle(run_id="A" * 40 + "1")
    b_long_b = build_rain002_bundle(run_id="A" * 40 + "2")

    ids_set = {
        tuple(e["event_id"] for e in b["events"])
        for b in (b_lower, b_upper, b_long_a, b_long_b)
    }
    assert len(ids_set) == 4
    for pair in ids_set:
        for ev_id in pair:
            assert 1 <= len(ev_id) <= 80

    p1 = MqttQoS1Publisher()
    p2 = MqttQoS1Publisher()
    assert p1.client_id.startswith("gridtrace-sim-")
    assert p1.client_id != p2.client_id

    with pytest.raises(ValueError, match="username"):
        MqttQoS1Publisher(password="only-password")

    with pytest.raises(ValueError, match="65535"):
        _encode_utf8("x" * 65536)


def test_run_rain002_publisher_cli_empty_port_start_sequence_and_summary(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 支援 --start-sequence、空字串 MQTT_PORT 回退 1883，並輸出非敏感查詢計數摘要。"""
    monkeypatch.setattr(sys, "argv", ["run_rain002_publisher.py", "--dry-run", "--start-sequence", "7"])
    assert run_rain002_publisher.main() == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["heartbeat"]["sequence"] == 7

    # 模擬非 dry-run 且 MQTT_PORT=""
    captured_port: list[int] = []

    class _FakePub:
        def __init__(self, host: str, port: int, **kwargs: Any) -> None:
            captured_port.append(port)

        def publish_json(self, topic: str, payload: dict[str, Any], qos: int = 1) -> None:
            pass

    class _FakeClient:
        def __init__(self, api_url: str) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def login(self, username: str, password: str) -> dict[str, Any]:
            return {"token_type": "bearer"}

        def register_devices(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
            return {"registered": 5}

        def get_incidents(self, run_id: str) -> Any:
            return [{"incident_id": "INC-02"}]

        def get_connectivity_summary(self, run_id: str) -> Any:
            return {"status": "ONLINE", "online": 2, "secret_blob": "should-not-print"}

        def logout(self) -> bool:
            return True

    monkeypatch.setenv("GRIDTRACE_SIM_USER", "sim-svc")
    monkeypatch.setenv("GRIDTRACE_SIM_PASSWORD", "dummy-pass")
    monkeypatch.setenv("MQTT_PORT", "")
    monkeypatch.setattr(run_rain002_publisher, "MqttQoS1Publisher", _FakePub)
    monkeypatch.setattr(run_rain002_publisher, "BackendAuthClient", _FakeClient)
    monkeypatch.setattr(sys, "argv", ["run_rain002_publisher.py", "--start-sequence", "3"])

    assert run_rain002_publisher.main() == 0
    assert captured_port == [1883]
    out = json.loads(capsys.readouterr().out)
    assert out["incidents_count"] == 1
    assert out["connectivity_counts"] == {"status": "ONLINE", "online": 2}
    assert "secret_blob" not in json.dumps(out)


# ---------------------------------------------------------------------------
# 8. scripts/run_phase4_smoke.py
# ---------------------------------------------------------------------------


def test_phase4_smoke_passes_even_when_allow_http_control_env_is_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_phase4_smoke 顯式開啟 allow_http_control=True，不受外部環境變數阻斷。"""
    monkeypatch.setenv("SIMULATOR_ALLOW_HTTP_CONTROL", "false")
    report = run_phase4_smoke.run_smoke()
    assert report["is_simulated"] is True
    assert report["summary"]["located_asset_id"] == "S2"


# ---------------------------------------------------------------------------
# 9. Phase A 跨組契約對齊與邊界強化回歸測試
# ---------------------------------------------------------------------------


def test_phase_a_is_query_ready_matches_real_responses_schema_and_polls() -> None:
    """_is_query_ready 須對齊 responses.json（counts.ONLINE 與 event_count 總計）。"""
    inc_one = {"items": [{"incident_id": "INC-02", "event_count": 1}]}
    inc_two = {"items": [{"incident_id": "INC-02", "event_count": 2}]}
    conn_pending = {"phase": "running", "source_down": False, "counts": {"PENDING": 2}}
    conn_online = {"phase": "running", "source_down": False, "counts": {"ONLINE": 2}}

    # (a) PENDING -> False；event_count=1 < 2 -> False；ONLINE=2 且 event_count=2 -> True
    assert _is_query_ready(inc_two, conn_pending, expected_event_count=2) is False
    assert _is_query_ready(inc_one, conn_online, expected_event_count=2) is False
    assert _is_query_ready(inc_two, conn_online, expected_event_count=2) is True

    # 實測於 Rain002PublisherService.run_once() 中由未就緒輪詢至就緒
    poll_round = 0
    sleeps: list[float] = []

    class _MemPub:
        def publish_json(self, topic: str, payload: dict[str, Any], qos: int = 1) -> None:
            pass

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_round
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "tok-real"})
        if request.url.path == "/api/v1/runs/RAIN-002/devices":
            return httpx.Response(200, json={"registered": 5})
        if request.url.path == "/api/v1/incidents":
            poll_round += 1
            return httpx.Response(200, json=inc_one if poll_round == 1 else inc_two)
        if request.url.path == "/api/v1/runs/RAIN-002/connectivity-summary":
            return httpx.Response(200, json=conn_pending if poll_round < 3 else conn_online)
        if request.url.path == "/api/v1/auth/logout":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    with BackendAuthClient("http://127.0.0.1:8000", transport=httpx.MockTransport(_handler)) as client:
        svc = Rain002PublisherService(client, _MemPub())
        summary = svc.run_once(
            username="sim-svc",
            password="dummy-pass",
            query_poll_attempts=5,
            query_poll_interval_s=0.1,
            sleep_fn=sleeps.append,
        )
    assert poll_round == 3
    assert len(sleeps) == 2
    assert summary["incidents"] == inc_two
    assert summary["connectivity_summary"] == conn_online


def test_phase_a_non_ascii_run_id_derives_valid_safe_id_and_waveform_consistency() -> None:
    """非 ASCII 中文 run_id 衍生合法 SafeId，且多批次 waveform.event_id 與 bundle 一致。"""
    safe_id_adapter = TypeAdapter(SafeId)

    ev_zh1 = derive_rain_event_ids("暴雨-01")
    ev_zh2 = derive_rain_event_ids("暴雨測試")
    assert ev_zh1 != ev_zh2
    for ev_id in (*ev_zh1, *ev_zh2):
        assert safe_id_adapter.validate_python(ev_id) == ev_id
        assert ev_id.isascii()
        assert 1 <= len(ev_id) <= 80

    # RAIN-002 維持原 EV-201；RAIN-003 的 waveform.event_id 與 build_rain002_bundle 一致
    app = api_module.create_app(state_file="")
    with TestClient(app) as client:
        wf_002 = client.get("/api/v1/runs/RAIN-002/waveforms/WAVE-02")
        assert wf_002.status_code == 200
        assert wf_002.json()["event_id"] == "EV-201"

        bundle_003 = build_rain002_bundle(run_id="RAIN-003")
        wf_003 = client.get("/api/v1/runs/RAIN-003/waveforms/WAVE-02")
        assert wf_003.status_code == 200
        assert wf_003.json()["event_id"] == bundle_003["events"][0]["event_id"]


def test_phase_a_trial_plan_result_enforces_failed_plan_invariants() -> None:
    """TrialPlanResult 必須拒收 passed=False 卻攜帶 steps 或 check。"""
    with pytest.raises(ValidationError, match="steps"):
        TrialPlanResult(
            plan_id="P2",
            trial_id="T-REQ-2",
            passed=False,
            steps=[TrialStep(device_id="SW-01", target="OPEN")],
            reason="路徑禁用",
            restored_users=0,
            critical_sites=0,
            peak_load_pct=None,
            check=None,
        )

    with pytest.raises(ValidationError, match="check"):
        TrialPlanResult(
            plan_id="P2",
            trial_id="T-REQ-2",
            passed=False,
            steps=[],
            reason="路徑禁用",
            restored_users=0,
            critical_sites=0,
            peak_load_pct=None,
            check=TrialCheck(device_id="MT-01", min_voltage_v=209.0, max_voltage_v=231.0),
        )

    valid_failed = TrialPlanResult(
        plan_id="P2",
        trial_id="T-REQ-2",
        passed=False,
        steps=[],
        reason="路徑禁用",
        restored_users=0,
        critical_sites=0,
        peak_load_pct=None,
        check=None,
    )
    assert valid_failed.passed is False


def test_phase_a_cli_real_connectivity_summary_and_sync_context(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 正確摘要 phase/source_down/counts，並支援 --sync-context 與 --simulator-url。"""
    # 1. 單測 fetch_simulator_context URL 正規化與回應解析
    seen_sim_urls: list[str] = []

    def _sim_handler(request: httpx.Request) -> httpx.Response:
        seen_sim_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "run_id": "RAIN-003",
                "incident_id": "INC-02",
                "state_version": 11,
                "switches": {"SW-01": "CLOSED"},
            },
        )

    ctx_data = run_rain002_publisher.fetch_simulator_context(
        "http://sim-host:8003/api/v1/",
        "RAIN-003",
        transport=httpx.MockTransport(_sim_handler),
    )
    assert seen_sim_urls == ["http://sim-host:8003/api/v1/runs/RAIN-003/context"]
    assert ctx_data["state_version"] == 11

    # 2. 整合測試 CLI --sync-context 與真實 responses.json connectivity 格式摘要
    synced_payloads: list[tuple[str, dict[str, Any]]] = []
    fetched_args: list[tuple[str, str]] = []

    class _FakePub:
        def __init__(self, host: str, port: int, **kwargs: Any) -> None:
            pass

        def publish_json(self, topic: str, payload: dict[str, Any], qos: int = 1) -> None:
            pass

    class _FakeClient:
        def __init__(self, api_url: str) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def login(self, username: str, password: str) -> dict[str, Any]:
            return {"token_type": "bearer"}

        def register_devices(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
            return {"registered": 5}

        def sync_context(self, run_id: str, payload: dict[str, Any]) -> dict[str, Any]:
            synced_payloads.append((run_id, payload))
            return {"synced": True}

        def get_incidents(self, run_id: str) -> Any:
            return {"items": [{"incident_id": "INC-02", "event_count": 2}]}

        def get_connectivity_summary(self, run_id: str) -> Any:
            return {
                "phase": "running",
                "source_down": False,
                "counts": {"ONLINE": 2},
                "internal_secret": "must-not-appear",
            }

        def logout(self) -> bool:
            return True

    def _fake_fetch(simulator_url: str, run_id: str, **_: Any) -> dict[str, Any]:
        fetched_args.append((simulator_url, run_id))
        return {"run_id": run_id, "state_version": 11, "switches": {"SW-01": "CLOSED"}}

    monkeypatch.setenv("GRIDTRACE_SIM_USER", "sim-svc")
    monkeypatch.setenv("GRIDTRACE_SIM_PASSWORD", "dummy-pass")
    monkeypatch.setattr(run_rain002_publisher, "MqttQoS1Publisher", _FakePub)
    monkeypatch.setattr(run_rain002_publisher, "BackendAuthClient", _FakeClient)
    monkeypatch.setattr(run_rain002_publisher, "fetch_simulator_context", _fake_fetch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run_rain002_publisher.py",
            "--run-id",
            "RAIN-003",
            "--sync-context",
            "--simulator-url",
            "http://sim-custom:8003",
        ],
    )

    assert run_rain002_publisher.main() == 0
    assert fetched_args == [("http://sim-custom:8003", "RAIN-003")]
    assert synced_payloads == [
        ("RAIN-003", {"run_id": "RAIN-003", "state_version": 11, "switches": {"SW-01": "CLOSED"}})
    ]

    out = json.loads(capsys.readouterr().out)
    assert out["context_synced"] is True
    assert out["incidents_count"] == 1
    assert out["connectivity_counts"] == {
        "phase": "running",
        "source_down": False,
        "counts": {"ONLINE": 2},
    }
    assert "internal_secret" not in json.dumps(out)
