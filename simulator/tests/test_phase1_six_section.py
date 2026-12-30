"""Phase 1 單元測試：驗證六區段 11.4 kV OpenDSS 模型、故障注入、JSON 結構與狀態快照還原。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.run_phase1_demo import run_phase1_demo
from src.config_loader import load_fault_catalog, load_grid_config
from src.six_section_grid import SixSectionGrid


@pytest.fixture()
def grid() -> SixSectionGrid:
    """建立獨立六區段電網實例並確保處於基準狀態。"""
    instance = SixSectionGrid()
    instance.reset_to_baseline()
    return instance


def test_config_and_fault_catalog_loading() -> None:
    """確認設定檔使用 site_id / asset_id 且可動態載入多種故障類別。"""
    grid_cfg = load_grid_config()
    catalog = load_fault_catalog()

    assert grid_cfg["site_id"] == "SITE_SIX_SECTION_11KV"
    assert grid_cfg["is_simulated"] is True
    assert len(grid_cfg["feeders"]) == 2
    assert len(grid_cfg["sections"]) == 6
    assert len(grid_cfg["switches"]) == 7

    raw_text = json.dumps(grid_cfg, ensure_ascii=False)
    forbidden_keys = ("home" + "_id", "circuit" + "_id")
    for key in forbidden_keys:
        assert key not in raw_text

    codes = set(catalog.codes())
    assert {"three_phase_short", "tree_contact", "animal_contact", "flooding"}.issubset(codes)


def test_baseline_voltage_within_limits_and_tie_open(grid: SixSectionGrid) -> None:
    """確認正常供電下所有受電節點電壓皆在 0.95~1.05 pu、聯絡開關常開且無異常。"""
    snap = grid.solve_and_measure()

    assert snap.converged is True
    assert snap.is_simulated is True
    assert snap.fault_asset_id is None
    assert snap.fault_type is None
    assert snap.switch_states["SW_TIE"] is False
    assert snap.switch_currents_a["SW_TIE"] == 0.0

    # 兩條饋線正常皆有負載電流
    assert snap.switch_currents_a["SW_F1_CB"] > 50.0
    assert snap.switch_currents_a["SW_F2_CB"] > 50.0
    assert snap.switch_currents_a["SW_F1_CB"] > snap.switch_currents_a["SW_S1_S2"] > snap.switch_currents_a["SW_S2_S3"] > 0.0
    assert snap.switch_currents_a["SW_F2_CB"] > snap.switch_currents_a["SW_S4_S5"] > snap.switch_currents_a["SW_S5_S6"] > 0.0

    # 所有節點逐相電壓均須在 0.95~1.05 pu 內
    assert snap.min_energized_voltage_pu is not None
    assert snap.max_energized_voltage_pu is not None
    assert 0.95 <= snap.min_energized_voltage_pu <= 1.05
    assert 0.95 <= snap.max_energized_voltage_pu <= 1.05
    assert snap.max_loading_pct < 100.0
    assert snap.anomalies == []


@pytest.mark.parametrize(
    ("section_id", "expected_high_switches", "expected_low_switches"),
    [
        ("S1", ["SW_F1_CB"], ["SW_S1_S2", "SW_S2_S3", "SW_F2_CB", "SW_TIE"]),
        ("S2", ["SW_F1_CB", "SW_S1_S2"], ["SW_S2_S3", "SW_F2_CB", "SW_TIE"]),
        ("S3", ["SW_F1_CB", "SW_S1_S2", "SW_S2_S3"], ["SW_F2_CB", "SW_TIE"]),
        ("S4", ["SW_F2_CB"], ["SW_S4_S5", "SW_S5_S6", "SW_F1_CB", "SW_TIE"]),
        ("S5", ["SW_F2_CB", "SW_S4_S5"], ["SW_S5_S6", "SW_F1_CB", "SW_TIE"]),
        ("S6", ["SW_F2_CB", "SW_S4_S5", "SW_S5_S6"], ["SW_F1_CB", "SW_TIE"]),
    ],
)
def test_three_phase_fault_signature_all_six_sections(
    grid: SixSectionGrid,
    section_id: str,
    expected_high_switches: list[str],
    expected_low_switches: list[str],
) -> None:
    """驗證 S1~S6 任一區段發生三相短路時，僅上游開關出現顯著故障電流。"""
    threshold_a = float(grid.get_topology_spec()["limits"]["fault_current_threshold_a"])
    grid.apply_fault(section_id, fault_type="three_phase_short")
    snap = grid.solve_and_measure()

    assert snap.converged is True
    assert snap.fault_asset_id == section_id
    assert snap.fault_type == "three_phase_short"

    for sw_id in expected_high_switches:
        assert snap.switch_currents_a[sw_id] > threshold_a * 3, (
            f"{section_id} 故障時預期 {sw_id} 出現高故障電流，實際 {snap.switch_currents_a[sw_id]} A"
        )
    for sw_id in expected_low_switches:
        assert snap.switch_currents_a[sw_id] < threshold_a, (
            f"{section_id} 故障時預期 {sw_id} 不應出現故障電流，實際 {snap.switch_currents_a[sw_id]} A"
        )


def test_extensible_fault_types_from_config(grid: SixSectionGrid) -> None:
    """確認所有定義於 configs/fault_types.json 的故障類別皆可注入並產生可區別之過電流。"""
    catalog = grid.get_fault_catalog()
    threshold_a = float(grid.get_topology_spec()["limits"]["fault_current_threshold_a"])

    for spec in catalog.fault_types:
        grid.reset_to_baseline()
        grid.apply_fault("S2", fault_type=spec.code)
        snap = grid.solve_and_measure()
        assert snap.converged is True
        assert snap.fault_type == spec.code
        assert snap.switch_currents_a["SW_S1_S2"] > threshold_a, (
            f"故障類別 {spec.code} 於 S2 注入後 SW_S1_S2 電流 {snap.switch_currents_a['SW_S1_S2']} A 低於門檻 {threshold_a} A"
        )
        assert snap.switch_currents_a["SW_S2_S3"] < threshold_a


def test_snapshot_and_restore_prevents_state_pollution(grid: SixSectionGrid) -> None:
    """驗證 snapshot_state / restore_state 可完整還原開關狀態、故障、負載倍率與基準電壓。"""
    baseline_snap = grid.solve_and_measure()
    saved_state = grid.snapshot_state()

    try:
        # 刻意大幅改變開關狀態、故障與負載倍率
        grid.apply_fault("S1", fault_type="three_phase_short")
        grid.set_switch_state("SW_F1_CB", False)
        grid.set_switch_state("SW_S1_S2", False)
        grid.set_switch_state("SW_TIE", True)
        grid.set_load_scale(1.6)
        grid.set_rated_current_override("SW_TIE", 120.0)
        trial_snap = grid.solve_and_measure()
        assert trial_snap.switch_states["SW_TIE"] is True
        assert trial_snap.switch_states["SW_F1_CB"] is False
        assert trial_snap.bus_voltages_pu["b_s1_out"] == 0.0
    finally:
        grid.restore_state(saved_state)

    restored_snap = grid.solve_and_measure()
    assert grid.get_switch_states() == saved_state.switch_states
    assert grid.get_active_faults() == []
    assert grid.get_load_scale() == pytest.approx(1.0)
    assert restored_snap.switch_states == baseline_snap.switch_states
    assert restored_snap.bus_voltages_pu == pytest.approx(baseline_snap.bus_voltages_pu, abs=1e-5)
    assert restored_snap.switch_currents_a == pytest.approx(baseline_snap.switch_currents_a, abs=1e-3)


def test_phase1_demo_script_generates_valid_json(tmp_path: Path) -> None:
    """確認 run_phase1_demo 可產出合規且完整的結構化 JSON 檔案。"""
    out_file = tmp_path / "phase1_faults_test.json"
    payload = run_phase1_demo(output_path=out_file)

    assert out_file.exists()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded["site_id"] == "SITE_SIX_SECTION_11KV"
    assert loaded["is_simulated"] is True
    assert len(loaded["section_fault_simulations"]) == 6
    assert {item["fault_asset_id"] for item in loaded["section_fault_simulations"]} == {
        "S1", "S2", "S3", "S4", "S5", "S6"
    }
    assert payload["baseline"]["converged"] is True


def test_multiple_grid_instances_do_not_pollute_each_other() -> None:
    """驗證多個 SixSectionGrid 實例交錯操作時，OpenDSS 單例不會產生跨實例狀態汙染（B2 回歸測試）。"""
    grid_a = SixSectionGrid()
    grid_b = SixSectionGrid()
    assert grid_a._dss_model_name != grid_b._dss_model_name

    # 在 grid_a 進行故障注入、開關切換與加載，不應影響 grid_b
    grid_a.apply_fault("S1", fault_type="three_phase_short")
    grid_a.set_switch_state("SW_F1_CB", False)
    grid_a.set_switch_state("SW_S1_S2", False)
    grid_a.set_switch_state("SW_TIE", True)
    grid_a.set_load_scale(1.4)

    # 切回 grid_b 讀取開關與求解，必須仍為乾淨基準狀態
    assert grid_b.get_switch_states()["SW_F1_CB"] is True
    assert grid_b.get_switch_states()["SW_S1_S2"] is True
    assert grid_b.get_switch_states()["SW_TIE"] is False
    snap_b = grid_b.solve_and_measure()
    assert snap_b.converged is True
    assert snap_b.fault_asset_id is None
    assert snap_b.switch_states["SW_TIE"] is False
    assert snap_b.switch_currents_a["SW_TIE"] == 0.0
    assert snap_b.bus_voltages_pu["b_s1_out"] > 0.99

    # 再切回 grid_a 確認先前變更完好保留
    assert grid_a.get_switch_states()["SW_F1_CB"] is False
    assert grid_a.get_switch_states()["SW_S1_S2"] is False
    assert grid_a.get_switch_states()["SW_TIE"] is True
    snap_a = grid_a.solve_and_measure()
    assert snap_a.converged is True
    assert snap_a.fault_asset_id == "S1"
    assert snap_a.switch_states["SW_TIE"] is True
    assert snap_a.switch_currents_a["SW_TIE"] > 50.0
    assert snap_a.bus_voltages_pu["b_s1_out"] == 0.0


def test_restore_state_raises_when_engine_switch_state_diverges(
    grid: SixSectionGrid,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """驗證 restore_state() 的開關狀態自檢能實際捕捉預期與引擎狀態不一致（W1 回歸測試）。"""
    saved_state = grid.snapshot_state()
    tampered = dict(saved_state.switch_states)
    tampered["SW_TIE"] = not tampered["SW_TIE"]

    monkeypatch.setattr(grid, "get_switch_states", lambda: dict(tampered))
    with pytest.raises(RuntimeError, match="還原不一致"):
        grid.restore_state(saved_state)

