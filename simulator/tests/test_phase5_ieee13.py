"""Phase 5：IEEE 13-Bus 標準電網與共用故障定位引擎整合測試。"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from scripts.run_phase5_ieee13 import run_evaluation
from src.ieee13_grid import IEEE13Grid
from src.locator import RuleBasedFaultLocator


@pytest.fixture
def ieee13_grid() -> IEEE13Grid:
    """建立乾淨的 IEEE 13-Bus 模擬電網實例。"""
    return IEEE13Grid()


def test_ieee13_baseline_converges_and_valid_voltages(ieee13_grid: IEEE13Grid) -> None:
    """基準潮流必須收斂，主要節點電壓落於合理範圍，且 RG60 逐相電壓符合標準特徵。"""
    snap = ieee13_grid.solve_and_measure()
    assert snap.converged is True
    assert snap.is_simulated is True
    assert snap.site_id == "SITE_IEEE13_4P16KV"
    assert snap.fault_asset_id is None
    assert snap.anomalies == []

    # 基準保守代表電壓（各相最小值）位於 0.95~1.05 pu
    assert snap.min_energized_voltage_pu is not None
    assert snap.max_energized_voltage_pu is not None
    assert 0.95 <= snap.min_energized_voltage_pu <= 1.00
    assert 1.00 <= snap.max_energized_voltage_pu <= 1.05

    # RG60 穩壓器出口官方標準高於 1.03 pu（A/C 相約 1.056 pu）
    rg60 = snap.bus_phase_voltages_pu["rg60"]
    assert rg60["A"] > 1.03 and rg60["C"] > 1.03
    # 確認單相節點相別正確
    assert list(snap.bus_phase_voltages_pu["611"].keys()) == ["C"]
    assert list(snap.bus_phase_voltages_pu["652"].keys()) == ["A"]
    assert sorted(snap.bus_phase_voltages_pu["645"].keys()) == ["B", "C"]
    assert sorted(snap.bus_phase_voltages_pu["684"].keys()) == ["A", "C"]


def test_ieee13_single_and_two_phase_fault_clamping_no_crash(ieee13_grid: IEEE13Grid) -> None:
    """對單相與兩相節點注入三相短路時，必須自動裁切相數並穩定收斂不崩潰。"""
    expected_clamps = {
        "SEC_632_645": [2, 3],
        "SEC_645_646": [2, 3],
        "SEC_671_684": [1, 3],
        "SEC_684_611": [3],
        "SEC_684_652": [1],
    }
    for sec_id, expected_phases in expected_clamps.items():
        meta = ieee13_grid.apply_fault(sec_id, fault_type="three_phase_short")
        assert meta["phase_clamped"] is True
        assert meta["applied_phases"] == expected_phases
        snap = ieee13_grid.solve_and_measure()
        assert snap.converged is True
        assert snap.fault_asset_id == sec_id


def test_ieee13_invalid_target_phase_raises_value_error(ieee13_grid: IEEE13Grid) -> None:
    """指定不存在的相別注入故障時應明確拋出 ValueError。"""
    with pytest.raises(ValueError, match="不存在第 1 相"):
        ieee13_grid.apply_fault("SEC_684_611", fault_type="single_line_to_ground", target_phase=1)


def test_ieee13_switch_state_snapshot_and_restore(ieee13_grid: IEEE13Grid) -> None:
    """確認官方實體開關 SW_671_692 可操作且 snapshot/restore 完整還原狀態。"""
    snap_before = ieee13_grid.snapshot_state()
    base_tel = ieee13_grid.solve_and_measure()

    ieee13_grid.set_switch_state("SW_671_692", False)
    ieee13_grid.apply_fault("SEC_671_680", fault_type="three_phase_short")
    ieee13_grid.set_load_scale(1.2)
    modified_states = ieee13_grid.get_switch_states()
    assert modified_states["SW_671_692"] is False

    ieee13_grid.restore_state(snap_before)
    restored_states = ieee13_grid.get_switch_states()
    restored_tel = ieee13_grid.solve_and_measure()
    assert restored_states == snap_before.switch_states
    assert restored_states["SW_671_692"] is True
    assert restored_tel.fault_asset_id is None
    assert restored_tel.switch_currents_a == base_tel.switch_currents_a
    # [W2] 確認 _last_fault_metadata 已隨 restore_state() 完整清空
    assert ieee13_grid.get_last_fault_metadata() == []


def test_ieee13_restore_state_rebuilds_fault_metadata(ieee13_grid: IEEE13Grid) -> None:
    """從含故障快照還原時，_last_fault_metadata 應精準還原（含顯式自訂 phases 與裁切案例）。"""
    ieee13_grid.apply_fault("SEC_684_611", fault_type="three_phase_short")
    clamped_snap = ieee13_grid.snapshot_state()

    # 顯式指定 phases=1 覆寫 three_phase_short 預設 3 相，不應被誤判為 phase_clamped=True
    ieee13_grid.apply_fault("SEC_650_632", fault_type="three_phase_short", phases=1)
    custom_phase_snap = ieee13_grid.snapshot_state()
    assert ieee13_grid.get_last_fault_metadata()[0]["requested_phases"] == 1
    assert ieee13_grid.get_last_fault_metadata()[0]["phase_clamped"] is False

    ieee13_grid.restore_state(clamped_snap)
    meta_clamped = ieee13_grid.get_last_fault_metadata()
    assert len(meta_clamped) == 1
    assert meta_clamped[0]["fault_asset_id"] == "SEC_684_611"
    assert meta_clamped[0]["requested_phases"] == 3
    assert meta_clamped[0]["applied_phases"] == [3]
    assert meta_clamped[0]["phase_clamped"] is True

    ieee13_grid.restore_state(custom_phase_snap)
    meta_custom = ieee13_grid.get_last_fault_metadata()
    assert len(meta_custom) == 1
    assert meta_custom[0]["fault_asset_id"] == "SEC_650_632"
    assert meta_custom[0]["requested_phases"] == 1
    assert meta_custom[0]["applied_phases"] == [1]
    assert meta_custom[0]["phase_clamped"] is False

    # 驗證外部手動構造快照（不在 cache 中）也不會誤判 phase_clamped=True
    fresh_grid = IEEE13Grid()
    fresh_grid.restore_state(custom_phase_snap)
    meta_fresh = fresh_grid.get_last_fault_metadata()
    assert len(meta_fresh) == 1
    assert meta_fresh[0]["requested_phases"] == 1
    assert meta_fresh[0]["phase_clamped"] is False


def test_ieee13_line_overload_included_in_max_loading_and_anomalies(
    ieee13_grid: IEEE13Grid,
) -> None:
    """[W3] 當線路額定電流低於開關且超過 100% 時，max_loading_pct 與 anomalies 必須反映線路過載。"""
    snap_before = ieee13_grid.snapshot_state()
    snap_with_override = snap_before.model_copy(
        update={"rated_current_overrides": {"Line.650632": 300.0}}
    )
    ieee13_grid.restore_state(snap_with_override)
    tel = ieee13_grid.solve_and_measure()

    line_loading = tel.line_loading_pct["Line.650632"]
    assert line_loading > 100.0
    assert tel.max_loading_pct >= line_loading
    assert any("區段線路 Line.650632 過載" in msg for msg in tel.anomalies)

    ieee13_grid.restore_state(snap_before)


def test_ieee13_locator_three_phase_short_all_sections_ratio_mode(ieee13_grid: IEEE13Grid) -> None:
    """在基準倍率門檻模式下，共用定位引擎應準確命中全部 13 個區段之低阻抗短路。"""
    topo = ieee13_grid.get_topology_spec()
    topo["limits"] = dict(topo["limits"])
    topo["limits"]["min_fault_current_a"] = 100.0

    base = ieee13_grid.solve_and_measure()
    locator = RuleBasedFaultLocator(
        topology_spec=topo,
        fault_catalog=ieee13_grid.get_fault_catalog(),
        baseline_currents_a=dict(base.switch_currents_a),
        use_ratio_threshold=True,
    )

    # 正常情境不誤報
    normal_res = locator.locate_from_snapshot(base)
    assert normal_res.is_fault_detected is False
    assert normal_res.status == "normal"

    # 全部 13 區段三相短路（含兩/單相自動裁切與低壓 634）
    for sec_id in ieee13_grid.get_section_ids():
        ieee13_grid.reset_to_baseline()
        ieee13_grid.apply_fault(sec_id, fault_type="three_phase_short")
        snap = ieee13_grid.solve_and_measure()
        res = locator.locate_from_snapshot(snap)
        assert res.is_fault_detected is True, f"{sec_id} 未偵測到故障"
        assert res.suspected_asset_id == sec_id, (
            f"{sec_id} 定位錯誤，預測為 {res.suspected_asset_id}"
        )


def test_ieee13_metrics_csv_generation(tmp_path: Path) -> None:
    """驗證 run_evaluation() 產出合法 CSV、含兩種模式總表且全數標記 is_simulated=True。"""
    out_csv = tmp_path / "ieee13_metrics_test.csv"
    ratio_sum, global_sum, detail_rows = run_evaluation(output_csv_path=out_csv)

    assert out_csv.exists()
    assert ratio_sum["is_simulated"] is True
    assert global_sum["is_simulated"] is True
    # 13 區段 * 5 故障類別 + 3 正常 = 68 組/模式 -> 136 筆明細
    assert len(detail_rows) == 136
    assert ratio_sum["false_positive_rate_pct"] == 0.0
    assert ratio_sum["localization_accuracy_pct"] > global_sum["localization_accuracy_pct"]

    with out_csv.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 138  # 2 SUMMARY + 136 DETAIL
    assert all(row["is_simulated"] == "True" for row in rows)
    # [W6] 確認摘要已拆帳預設故障全區段 (13/13) 與實際三相區段 (8/8)
    assert "default(three_phase_short)=100.00% (13/13)" in ratio_sum["fault_type"]
    assert "actual_3ph=100.00% (8/8)" in ratio_sum["fault_type"]
    assert "default(three_phase_short)=92.31% (12/13)" in global_sum["fault_type"]
    assert "actual_3ph=87.50% (7/8)" in global_sum["fault_type"]
