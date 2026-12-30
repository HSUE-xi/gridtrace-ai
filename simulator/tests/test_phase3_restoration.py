"""Phase 3 故障隔離、復電試算與防狀態汙染鐵律單元測試。"""

from __future__ import annotations

import pytest

from src.restoration import RestorationPlanner
from src.schemas import PlanEvaluateRequest, SwitchAction
from src.six_section_grid import SixSectionGrid


@pytest.fixture()
def grid_and_planner() -> tuple[SixSectionGrid, RestorationPlanner]:
    grid = SixSectionGrid()
    planner = RestorationPlanner(grid)
    return grid, planner


def test_generate_plans_for_head_middle_and_tail_sections(
    grid_and_planner: tuple[SixSectionGrid, RestorationPlanner],
) -> None:
    """驗證首段(S1)、中段(S2)、末端(S3)皆能自動產生正確的隔離與聯絡開關操作步驟。"""
    _, planner = grid_and_planner

    # 首段 S1：切斷 SW_F1_CB 與 SW_S1_S2，閉合 SW_TIE 復電 S2, S3
    plans_s1 = planner.generate_plans("S1")
    assert len(plans_s1) == 1
    p1 = plans_s1[0]
    actions_s1 = {a.asset_id: a.closed for a in p1.all_actions}
    assert actions_s1 == {"SW_F1_CB": False, "SW_S1_S2": False, "SW_TIE": True}
    assert p1.isolated_assets == ["S1"]
    assert p1.restored_assets == ["S2", "S3"]

    # 中段 S2：切斷 SW_S1_S2 與 SW_S2_S3，閉合 SW_TIE 復電 S3（S1 維持原 F1 供電）
    plans_s2 = planner.generate_plans("S2")
    p2 = plans_s2[0]
    actions_s2 = {a.asset_id: a.closed for a in p2.all_actions}
    assert actions_s2 == {"SW_S1_S2": False, "SW_S2_S3": False, "SW_TIE": True}
    assert p2.isolated_assets == ["S2"]
    assert p2.restored_assets == ["S3"]

    # 末端 S3：切斷 SW_S2_S3 且維持 SW_TIE 開啟，無需轉供
    plans_s3 = planner.generate_plans("S3")
    p3 = plans_s3[0]
    actions_s3 = {a.asset_id: a.closed for a in p3.all_actions}
    assert actions_s3 == {"SW_S2_S3": False, "SW_TIE": False}
    assert p3.isolated_assets == ["S3"]
    assert p3.restored_assets == []


@pytest.mark.parametrize("section_id", ["S1", "S2", "S3", "S4", "S5", "S6"])
def test_normal_restoration_passes_safely_for_all_six_sections(
    grid_and_planner: tuple[SixSectionGrid, RestorationPlanner],
    section_id: str,
) -> None:
    """驗證額定正常負載下，S1~S6 任一區段故障皆可安全隔離與轉供復電通過。"""
    _, planner = grid_and_planner
    results = planner.evaluate_fault_restoration(section_id)
    assert len(results) >= 1

    best = results[0]
    assert best.is_safe is True
    assert best.converged is True
    assert best.violations == []
    assert best.state_restored is True
    assert best.min_voltage_pu is not None and best.min_voltage_pu >= 0.95
    assert best.max_voltage_pu is not None and best.max_voltage_pu <= 1.05
    assert best.max_loading_pct <= 100.0


def test_blocked_when_tie_switch_rating_exceeded(
    grid_and_planner: tuple[SixSectionGrid, RestorationPlanner],
) -> None:
    """驗證刻意調低聯絡開關 SW_TIE 額定電流導致負載率 > 100% 時，試算必擋下並回報違規。"""
    _, planner = grid_and_planner
    results = planner.evaluate_fault_restoration(
        "S1",
        rated_current_overrides={"SW_TIE": 50.0},
    )
    res = results[0]
    assert res.is_safe is False
    assert res.max_loading_pct > 100.0
    assert res.state_restored is True
    assert any("SW_TIE" in v and "負載率超限" in v for v in res.violations)


def test_blocked_when_heavy_load_violates_voltage_and_loading(
    grid_and_planner: tuple[SixSectionGrid, RestorationPlanner],
) -> None:
    """驗證刻意加載導致受電節點電壓跌破 0.95 pu 及設備超載時，試算必擋下。"""
    _, planner = grid_and_planner
    results = planner.evaluate_fault_restoration("S1", load_scale=3.2)
    res = results[0]
    assert res.is_safe is False
    assert res.state_restored is True
    assert res.min_voltage_pu is not None and res.min_voltage_pu < 0.95
    assert res.max_loading_pct > 100.0
    assert any("電壓低於下限" in v for v in res.violations)
    assert any("負載率超限" in v for v in res.violations)


def test_blocked_when_custom_plan_fails_to_isolate_fault(
    grid_and_planner: tuple[SixSectionGrid, RestorationPlanner],
) -> None:
    """驗證未隔離故障段即閉合聯絡開關的不安全自訂方案會被 OpenDSS 試算擋下。"""
    grid, planner = grid_and_planner
    req = PlanEvaluateRequest(
        site_id=grid.site_id,
        fault_asset_id="S1",
        candidate_actions=[
            SwitchAction(asset_id="SW_TIE", closed=True, reason="未隔離即閉合聯絡開關"),
        ],
    )
    results = planner.evaluate_request(req)
    res = results[0]
    assert res.is_safe is False
    assert res.state_restored is True
    assert len(res.violations) >= 1


def test_anti_state_pollution_preserves_switches_faults_and_voltages(
    grid_and_planner: tuple[SixSectionGrid, RestorationPlanner],
) -> None:
    """防狀態汙染鐵律：無論安全通過或超限擋下，試算前後開關、故障、負載倍率與基準電壓必完全一致。"""
    grid, planner = grid_and_planner

    # 先設定非預設初始狀態（注入 S2 故障，確認試算後仍精準回到此狀態）
    grid.apply_fault("S2", fault_type="three_phase_short")
    before_switches = grid.get_switch_states()
    before_faults = grid.get_active_faults()
    before_load_scale = grid.get_load_scale()
    before_telemetry = grid.solve_and_measure()

    # 連續執行正常試算與高負載＋降額超限試算
    safe_res = planner.evaluate_fault_restoration("S2")
    assert safe_res[0].is_safe is True
    assert safe_res[0].state_restored is True

    blocked_res = planner.evaluate_fault_restoration(
        "S1",
        load_scale=3.0,
        rated_current_overrides={"SW_TIE": 40.0, "LINE_S4": 80.0},
    )
    assert blocked_res[0].is_safe is False
    assert blocked_res[0].state_restored is True

    # 斷言所有狀態與電壓 100% 還原
    after_switches = grid.get_switch_states()
    after_faults = grid.get_active_faults()
    after_load_scale = grid.get_load_scale()
    after_telemetry = grid.solve_and_measure()

    assert after_switches == before_switches
    assert after_faults == before_faults
    assert after_load_scale == before_load_scale
    assert after_telemetry.bus_voltages_pu == before_telemetry.bus_voltages_pu
    assert after_telemetry.switch_currents_a == before_telemetry.switch_currents_a


def test_anti_state_pollution_even_when_exception_raised(
    grid_and_planner: tuple[SixSectionGrid, RestorationPlanner],
) -> None:
    """防狀態汙染鐵律（例外安全）：試算中途發生例外時，finally 仍保證完整還原電網狀態。"""
    grid, planner = grid_and_planner
    before_switches = grid.get_switch_states()
    before_faults = grid.get_active_faults()
    before_load_scale = grid.get_load_scale()
    before_voltages = grid.solve_and_measure().bus_voltages_pu

    # 案例 1：試算已操作開關並修改負載倍率後，於求解前拋出 RuntimeError
    plan = planner.generate_plans("S1")[0]

    def _boom() -> None:
        raise RuntimeError("模擬 OpenDSS 試算中途意外崩潰")

    with pytest.raises(RuntimeError, match="模擬 OpenDSS 試算中途意外崩潰"):
        planner.evaluate_plan(
            plan,
            load_scale=2.8,
            rated_current_overrides={"SW_TIE": 30.0},
            _post_action_hook=_boom,
        )

    assert grid.get_switch_states() == before_switches
    assert grid.get_active_faults() == before_faults
    assert grid.get_load_scale() == before_load_scale
    assert grid.solve_and_measure().bus_voltages_pu == before_voltages

    # 案例 2：自訂方案含不存在的開關名稱導致 KeyError，先前的操作也必完整回滾
    bad_req = PlanEvaluateRequest(
        site_id=grid.site_id,
        fault_asset_id="S1",
        load_scale=2.5,
        candidate_actions=[
            SwitchAction(asset_id="SW_F1_CB", closed=False, reason="先開啟有效開關"),
            SwitchAction(asset_id="SW_NOT_EXIST", closed=True, reason="刻意觸發 KeyError"),
        ],
    )
    with pytest.raises(KeyError):
        planner.evaluate_request(bad_req)

    assert grid.get_switch_states() == before_switches
    assert grid.get_active_faults() == before_faults
    assert grid.get_load_scale() == before_load_scale
    assert grid.solve_and_measure().bus_voltages_pu == before_voltages


def test_missing_phase_or_missing_bus_telemetry_is_marked_unsafe(
    grid_and_planner: tuple[SixSectionGrid, RestorationPlanner],
) -> None:
    """回歸測試 B1：健康母線缺相（如 C 相 0.0 pu）或缺少預期受電節點量測時，絕不可誤判安全。"""
    grid, planner = grid_and_planner
    topology = grid.get_topology_spec()
    plan = planner.generate_plans("S1")[0]
    base_telemetry = grid.solve_and_measure()

    # 案例 1：於健康受電母線 b_s2_out 構造缺相（A=1.0, B=1.0, C=0.0），並讓隔離段 S1 失電
    missing_phase_telemetry = base_telemetry.model_copy(deep=True)
    missing_phase_telemetry.bus_phase_voltages_pu["b_s1_in"] = {"A": 0.0, "B": 0.0, "C": 0.0}
    missing_phase_telemetry.bus_phase_voltages_pu["b_s1_out"] = {"A": 0.0, "B": 0.0, "C": 0.0}
    missing_phase_telemetry.bus_phase_voltages_pu["b_s2_out"] = {"A": 1.0, "B": 1.0, "C": 0.0}

    res_missing_phase = RestorationPlanner._build_evaluation_result(
        plan=plan,
        topology=topology,
        telemetry=missing_phase_telemetry,
        v_min_limit=0.95,
        v_max_limit=1.05,
        loading_limit=100.0,
        state_restored=True,
    )
    assert res_missing_phase.is_safe is False
    assert any("b_s2_out" in v and "缺相" in v for v in res_missing_phase.violations)

    # 案例 2：完全缺少量測（空 bus_phase_voltages_pu）應判 is_safe=False 並標記缺少預期受電節點
    empty_telemetry = base_telemetry.model_copy(deep=True)
    empty_telemetry.bus_phase_voltages_pu = {}
    empty_telemetry.bus_voltages_pu = {}

    res_empty = RestorationPlanner._build_evaluation_result(
        plan=plan,
        topology=topology,
        telemetry=empty_telemetry,
        v_min_limit=0.95,
        v_max_limit=1.05,
        loading_limit=100.0,
        state_restored=True,
    )
    assert res_empty.is_safe is False
    assert any("缺少有效相電壓量測資料" in v for v in res_empty.violations)


def test_anti_state_pollution_also_verifies_rated_current_overrides(
    grid_and_planner: tuple[SixSectionGrid, RestorationPlanner],
) -> None:
    """回歸測試 W1：確認 evaluate_plan 還原驗證涵蓋 rated_current_overrides（四類狀態全檢）。"""
    grid, planner = grid_and_planner
    grid.set_rated_current_override("SW_F1_CB", 240.0)
    before_snapshot = grid.snapshot_state()

    results = planner.evaluate_fault_restoration(
        "S1",
        rated_current_overrides={"SW_TIE": 50.0},
    )
    assert results[0].is_safe is False
    assert results[0].state_restored is True

    after_snapshot = grid.snapshot_state()
    assert after_snapshot.rated_current_overrides == before_snapshot.rated_current_overrides
    assert after_snapshot.rated_current_overrides == {"SW_F1_CB": 240.0}


def test_missing_phase_key_and_missing_isolated_bus_are_marked_unsafe(
    grid_and_planner: tuple[SixSectionGrid, RestorationPlanner],
) -> None:
    """回歸測試 B1 剩餘邊界：受電母線缺少相鍵（如缺 C 相鍵）或隔離母線缺測皆必判 is_safe=False。"""
    grid, planner = grid_and_planner
    topology = grid.get_topology_spec()
    plan = planner.generate_plans("S1")[0]
    base_telemetry = grid.solve_and_measure()

    # 案例 1：受電三相母線 b_s2_out 直接缺少 "C" 鍵（僅有 A/B 兩相鍵）
    missing_key_telemetry = base_telemetry.model_copy(deep=True)
    missing_key_telemetry.bus_phase_voltages_pu["b_s1_in"] = {"A": 0.0, "B": 0.0, "C": 0.0}
    missing_key_telemetry.bus_phase_voltages_pu["b_s1_out"] = {"A": 0.0, "B": 0.0, "C": 0.0}
    missing_key_telemetry.bus_phase_voltages_pu["b_s2_out"] = {"A": 1.0, "B": 1.0}

    res_missing_key = RestorationPlanner._build_evaluation_result(
        plan=plan,
        topology=topology,
        telemetry=missing_key_telemetry,
        v_min_limit=0.95,
        v_max_limit=1.05,
        loading_limit=100.0,
        state_restored=True,
    )
    assert res_missing_key.is_safe is False
    assert any("b_s2_out" in v and "缺少預期相別量測鍵" in v and "C" in v for v in res_missing_key.violations)

    # 案例 2：故障隔離母線 b_s1_out 完全缺少量測紀錄（無法確認已隔離失電）
    missing_iso_telemetry = base_telemetry.model_copy(deep=True)
    missing_iso_telemetry.bus_phase_voltages_pu["b_s1_in"] = {"A": 0.0, "B": 0.0, "C": 0.0}
    missing_iso_telemetry.bus_phase_voltages_pu.pop("b_s1_out", None)

    res_missing_iso = RestorationPlanner._build_evaluation_result(
        plan=plan,
        topology=topology,
        telemetry=missing_iso_telemetry,
        v_min_limit=0.95,
        v_max_limit=1.05,
        loading_limit=100.0,
        state_restored=True,
    )
    assert res_missing_iso.is_safe is False
    assert any("b_s1_out" in v and "缺少電壓量測資料" in v for v in res_missing_iso.violations)


