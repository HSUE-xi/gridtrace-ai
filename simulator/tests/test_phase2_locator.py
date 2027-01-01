"""Phase 2 通用規則式故障定位引擎單元測試。"""

from __future__ import annotations

import pytest

from src.config_loader import load_fault_catalog
from src.locator import RuleBasedFaultLocator, locate_fault
from src.schemas import LocateRequest
from src.six_section_grid import SixSectionGrid


@pytest.fixture()
def grid_and_locator() -> tuple[SixSectionGrid, RuleBasedFaultLocator]:
    grid = SixSectionGrid()
    baseline = grid.solve_and_measure()
    locator = RuleBasedFaultLocator(
        topology_spec=grid.get_topology_spec(),
        fault_catalog=grid.get_fault_catalog(),
        baseline_currents_a=baseline.switch_currents_a,
    )
    return grid, locator


@pytest.mark.parametrize("section_id", ["S1", "S2", "S3", "S4", "S5", "S6"])
def test_locate_all_six_sections_three_phase_short(
    grid_and_locator: tuple[SixSectionGrid, RuleBasedFaultLocator],
    section_id: str,
) -> None:
    """驗證 S1~S6 每一區段發生三相短路時皆能精準定位至對應區段。"""
    grid, locator = grid_and_locator
    grid.apply_fault(section_id=section_id, fault_type="three_phase_short")
    snapshot = grid.solve_and_measure()

    result = locator.locate_from_snapshot(snapshot)
    assert result.site_id == grid.site_id
    assert result.is_fault_detected is True
    assert result.suspected_asset_id == section_id
    assert result.status == "fault_located"
    assert result.confidence >= 0.85
    assert result.is_simulated is True
    assert len(result.evidence) >= 1
    assert len(result.reasons) >= 1
    assert "three_phase_short" in result.fault_type_candidates


def test_locate_all_configured_fault_types_from_catalog(
    grid_and_locator: tuple[SixSectionGrid, RuleBasedFaultLocator],
) -> None:
    """驗證動態讀取 configs/fault_types.json 所有故障類別皆可正確定位且不寫死類別。"""
    grid, locator = grid_and_locator
    catalog = load_fault_catalog()

    for spec in catalog.fault_types:
        for section_id in grid.get_section_ids():
            grid.reset_to_baseline()
            grid.apply_fault(section_id=section_id, fault_type=spec.code)
            snapshot = grid.solve_and_measure()
            result = locator.locate_from_snapshot(snapshot)

            assert result.is_fault_detected is True, f"{section_id} / {spec.code} 漏偵測"
            assert result.suspected_asset_id == section_id, (
                f"{section_id} / {spec.code} 定位錯誤：{result.suspected_asset_id}"
            )
            assert result.fault_type_candidates, "應輸出動態推估之故障類別候選"
            assert set(result.fault_type_candidates).issubset(set(catalog.codes()))


@pytest.mark.parametrize("load_scale", [0.5, 1.0, 1.5, 2.0])
def test_normal_and_high_load_no_false_positive(
    grid_and_locator: tuple[SixSectionGrid, RuleBasedFaultLocator],
    load_scale: float,
) -> None:
    """驗證正常運轉與高負載正常運轉皆不會產生誤報。"""
    grid, locator = grid_and_locator
    grid.set_load_scale(load_scale)
    snapshot = grid.solve_and_measure()

    result = locator.locate_from_snapshot(snapshot)
    assert result.is_fault_detected is False
    assert result.suspected_asset_id is None
    assert result.status == "normal"
    assert result.triggered_switches == []
    assert result.fault_type_candidates == []


def test_generic_branching_tree_topology_not_hardcoded() -> None:
    """驗證定位引擎完全不寫死 S1~S6，可直接套用於任意多分支樹狀電網拓樸（如 IEEE 13-Bus）。"""
    branching_topology = {
        "site_id": "SITE_CUSTOM_TREE_TEST",
        "base_kv": 4.16,
        "is_simulated": True,
        "limits": {
            "voltage_min_pu": 0.95,
            "voltage_max_pu": 1.05,
            "fault_current_threshold_a": 300.0,
            "fault_current_ratio_threshold": 2.2,
        },
        "switches": [
            {
                "asset_id": "SW_TRUNK",
                "is_tie": False,
                "is_feeder_head": True,
                "normally_closed": True,
                "rated_current_a": 600.0,
                "fault_current_threshold_a": 700.0,
                "upstream_section_id": None,
                "downstream_section_id": "SEC_TRUNK",
                "downstream_switch_ids": ["SW_LAT_A", "SW_LAT_B"],
            },
            {
                "asset_id": "SW_LAT_A",
                "is_tie": False,
                "is_feeder_head": False,
                "normally_closed": True,
                "rated_current_a": 200.0,
                "fault_current_threshold_a": 250.0,
                "upstream_section_id": "SEC_TRUNK",
                "downstream_section_id": "SEC_LAT_A",
                "downstream_switch_ids": [],
            },
            {
                "asset_id": "SW_LAT_B",
                "is_tie": False,
                "is_feeder_head": False,
                "normally_closed": True,
                "rated_current_a": 150.0,
                "fault_current_threshold_a": 180.0,
                "upstream_section_id": "SEC_TRUNK",
                "downstream_section_id": "SEC_LAT_B",
                "downstream_switch_ids": ["SW_LAT_B2"],
            },
            {
                "asset_id": "SW_LAT_B2",
                "is_tie": False,
                "is_feeder_head": False,
                "normally_closed": True,
                "rated_current_a": 100.0,
                "fault_current_threshold_a": 120.0,
                "upstream_section_id": "SEC_LAT_B",
                "downstream_section_id": "SEC_LAT_B2",
                "downstream_switch_ids": [],
            },
        ],
        "sections": [
            {
                "asset_id": "SEC_TRUNK",
                "upstream_switch_id": "SW_TRUNK",
                "downstream_switch_ids": ["SW_LAT_A", "SW_LAT_B"],
            },
            {
                "asset_id": "SEC_LAT_A",
                "upstream_switch_id": "SW_LAT_A",
                "downstream_switch_ids": [],
            },
            {
                "asset_id": "SEC_LAT_B",
                "upstream_switch_id": "SW_LAT_B",
                "downstream_switch_ids": ["SW_LAT_B2"],
            },
            {
                "asset_id": "SEC_LAT_B2",
                "upstream_switch_id": "SW_LAT_B2",
                "downstream_switch_ids": [],
            },
        ],
    }

    # 測試分支末端 SEC_LAT_B2 故障：幹道與 B 分支皆越限，A 分支正常
    req_b2 = LocateRequest(
        site_id="SITE_CUSTOM_TREE_TEST",
        switch_currents_a={
            "SW_TRUNK": 1500.0,
            "SW_LAT_A": 80.0,
            "SW_LAT_B": 1300.0,
            "SW_LAT_B2": 1250.0,
        },
    )
    res_b2 = locate_fault(branching_topology, req_b2)
    assert res_b2.is_fault_detected is True
    assert res_b2.suspected_asset_id == "SEC_LAT_B2"
    assert res_b2.status == "fault_located"

    # 測試幹道 SEC_TRUNK 故障：僅幹道越限，兩分支皆低於各自門檻
    req_trunk = LocateRequest(
        site_id="SITE_CUSTOM_TREE_TEST",
        switch_currents_a={
            "SW_TRUNK": 2200.0,
            "SW_LAT_A": 40.0,
            "SW_LAT_B": 30.0,
            "SW_LAT_B2": 15.0,
        },
    )
    res_trunk = locate_fault(branching_topology, req_trunk)
    assert res_trunk.is_fault_detected is True
    assert res_trunk.suspected_asset_id == "SEC_TRUNK"


def test_ambiguous_simultaneous_multi_feeder_fault(
    grid_and_locator: tuple[SixSectionGrid, RuleBasedFaultLocator],
) -> None:
    """驗證當兩條饋線同時出現越限開關時，能回報 ambiguous 並降低信心值。"""
    grid, locator = grid_and_locator
    req = LocateRequest(
        site_id=grid.site_id,
        switch_currents_a={
            "SW_F1_CB": 4200.0,
            "SW_S1_S2": 4180.0,
            "SW_S2_S3": 20.0,
            "SW_F2_CB": 3500.0,
            "SW_S4_S5": 3490.0,
            "SW_S5_S6": 3480.0,
            "SW_TIE": 0.0,
        },
    )
    result = locator.locate(req)
    assert result.is_fault_detected is True
    assert result.status == "ambiguous"
    assert result.confidence < 0.80


def test_upstream_sensor_dropout_still_locates_downstream_section(
    grid_and_locator: tuple[SixSectionGrid, RuleBasedFaultLocator],
) -> None:
    """驗證中間開關感測器漏報時，仍可透過可達下游圖定位至最下游越限區段並附註警告。"""
    grid, locator = grid_and_locator
    req = LocateRequest(
        site_id=grid.site_id,
        switch_currents_a={
            "SW_F1_CB": 3600.0,
            "SW_S1_S2": 0.0,  # 模擬中間感測器漏報
            "SW_S2_S3": 3550.0,
            "SW_F2_CB": 90.0,
            "SW_S4_S5": 60.0,
            "SW_S5_S6": 30.0,
            "SW_TIE": 0.0,
        },
    )
    result = locator.locate(req)
    assert result.is_fault_detected is True
    assert result.suspected_asset_id == "S3"
    assert any("SW_S1_S2" in r for r in result.reasons)


def test_missing_or_unknown_switch_measurements_returns_unresolved(
    grid_and_locator: tuple[SixSectionGrid, RuleBasedFaultLocator],
) -> None:
    """驗證量測字典為空或不含任何拓樸已知開關時，回傳 unresolved 而非誤判為 normal。"""
    grid, locator = grid_and_locator

    empty_res = locator.locate(LocateRequest(site_id=grid.site_id, switch_currents_a={}))
    assert empty_res.status == "unresolved"
    assert empty_res.is_fault_detected is False
    assert empty_res.suspected_asset_id is None
    assert empty_res.confidence == 0.0

    unknown_res = locator.locate(
        LocateRequest(site_id=grid.site_id, switch_currents_a={"SW_UNKNOWN_999": 500.0})
    )
    assert unknown_res.status == "unresolved"
    assert unknown_res.is_fault_detected is False
    assert unknown_res.confidence == 0.0


def test_ratio_threshold_guards_against_zero_baseline_and_zero_division() -> None:
    """驗證倍率模式下若基準電流為 0 且未設下限時，不會除零也不會以 0 A 誤觸發。"""
    topo = {
        "site_id": "SITE_ZERO_GUARD_TEST",
        "base_kv": 11.4,
        "is_simulated": True,
        "limits": {
            "fault_current_ratio_threshold": 2.0,
            "min_fault_current_a": 0.0,
        },
        "switches": [
            {
                "asset_id": "SW_ZERO_BASE",
                "is_tie": False,
                "is_feeder_head": True,
                "normally_closed": True,
                "rated_current_a": 100.0,
                "baseline_current_a": 0.0,
                "upstream_section_id": None,
                "downstream_section_id": "SEC_ZERO",
                "downstream_switch_ids": [],
            }
        ],
        "sections": [
            {
                "asset_id": "SEC_ZERO",
                "upstream_switch_id": "SW_ZERO_BASE",
                "downstream_switch_ids": [],
            }
        ],
    }
    locator = RuleBasedFaultLocator(
        topology_spec=topo,
        baseline_currents_a={"SW_ZERO_BASE": 0.0},
        use_ratio_threshold=True,
    )
    # 基準為 0 且無全域門檻時，應安全後備至 rated_current_a * 1.1 = 110 A
    assert locator.get_switch_threshold_a("SW_ZERO_BASE") > 0.0

    normal_res = locator.locate_from_measurements({"SW_ZERO_BASE": 0.0})
    assert normal_res.status == "normal"
    assert normal_res.is_fault_detected is False

    fault_res = locator.locate_from_measurements({"SW_ZERO_BASE": 300.0})
    assert fault_res.status == "fault_located"
    assert fault_res.is_fault_detected is True
    assert fault_res.suspected_asset_id == "SEC_ZERO"

