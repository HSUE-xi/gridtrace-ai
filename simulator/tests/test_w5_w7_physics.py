"""W5（轉供後動態供電方向定位）與 W7（跨變壓器阻抗折算＋相間短路接線）回歸測試。"""

from __future__ import annotations

from src.config_loader import load_fault_catalog
from src.ieee13_grid import IEEE13Grid
from src.locator import RuleBasedFaultLocator
from src.opendss_runtime import get_dss, run_on_opendss_thread
from src.six_section_grid import SixSectionGrid


def test_w5_backfeed_restoration_dynamic_direction_locates_s3_and_s2() -> None:
    """S1 隔離並閉合 SW_TIE 由 F2 倒灌供電時，二次故障發生於 S3 應精準定位為 S3。"""
    grid = SixSectionGrid()
    catalog = load_fault_catalog()
    locator = RuleBasedFaultLocator(grid.get_topology_spec(), catalog)

    # 隔離 S1，改由 F2 經 SW_TIE 倒灌供電給 S3 -> S2
    grid.set_switch_state("SW_F1_CB", False)
    grid.set_switch_state("SW_S1_S2", False)
    grid.set_switch_state("SW_TIE", True)

    # 情境 A：倒灌路徑上 S3 發生二次故障（應觸發 SW_TIE，SW_S2_S3 不越限）
    grid.apply_fault("S3", fault_type="three_phase_short")
    snap_s3 = grid.solve_and_measure()
    res_s3 = locator.locate_from_snapshot(snap_s3)
    assert res_s3.is_fault_detected is True
    assert res_s3.status == "fault_located"
    assert res_s3.suspected_asset_id == "S3"
    assert "SW_TIE" in res_s3.triggered_switches

    # 情境 B：倒灌路徑更下游的 S2 發生二次故障（應觸發 SW_TIE 與 SW_S2_S3，最下游指向 S2）
    grid.apply_fault("S2", fault_type="three_phase_short")
    snap_s2 = grid.solve_and_measure()
    res_s2 = locator.locate_from_snapshot(snap_s2)
    assert res_s2.is_fault_detected is True
    assert res_s2.status == "fault_located"
    assert res_s2.suspected_asset_id == "S2"
    assert "SW_S2_S3" in res_s2.triggered_switches


def test_w7_transformer_turns_ratio_impedance_referral_for_ieee13_lv_bus() -> None:
    """IEEE 13-Bus 634 低壓側（0.48 kV）短路經 XFM1 折算後，首選類別應為低阻抗三相短路。"""
    grid = IEEE13Grid()
    catalog = load_fault_catalog()
    baseline = grid.solve_and_measure()
    locator = RuleBasedFaultLocator(
        grid.get_topology_spec(),
        catalog,
        baseline_currents_a=baseline.switch_currents_a,
        use_ratio_threshold=True,
    )

    grid.apply_fault("SEC_633_634", fault_type="three_phase_short")
    snap = grid.solve_and_measure()
    res = locator.locate_from_snapshot(snap)

    assert res.is_fault_detected is True
    assert res.suspected_asset_id == "SEC_633_634"
    assert res.fault_type_candidates[0] == "three_phase_short"


def test_w7_animal_contact_uses_true_line_to_line_bus2_fault() -> None:
    """animal_contact（fault_mode=line_to_line）應建立真正的相間跨接短路（Bus2 非接地）。"""
    grid = SixSectionGrid()
    grid.apply_fault("S2", fault_type="animal_contact")
    snap = grid.solve_and_measure()

    # 驗證 OpenDSS Fault 元件確為相間跨接（bus2 不為預設接地 .0），於專用 OpenDSS 執行緒讀取
    def _read_fault_buses() -> list[str]:
        dss = get_dss()
        dss.Circuit.SetActiveElement("Fault.FAULT_0")
        return list(dss.CktElement.BusNames())

    bus_names = run_on_opendss_thread(_read_fault_buses)
    assert len(bus_names) >= 2
    assert bus_names[0].lower().endswith(".1")
    assert bus_names[1].lower().endswith(".2")

    # 驗證物理特徵：A/B 相電流大幅升高且接近對稱，C 相維持低基準電流
    phases = snap.switch_phase_currents_a["SW_S1_S2"]
    assert phases["A"] > 500.0
    assert phases["B"] > 500.0
    assert abs(phases["A"] - phases["B"]) / max(phases["A"], phases["B"]) < 0.15
    assert phases["C"] < 150.0
