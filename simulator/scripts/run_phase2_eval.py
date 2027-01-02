"""Phase 2 六區段 11.4 kV 配電網規則式故障定位全面評估腳本。

執行方式（專案根目錄）：
    py scripts/run_phase2_eval.py

本腳本會動態讀取 configs/fault_types.json 定義之所有故障類別，
針對 S1~S6 區段逐一執行 OpenDSS 故障模擬與定位，並加入多組正常／高負載正常情境，
最終計算「定位正確率、誤報率、漏偵測率」並輸出至 reports/six_section_metrics.csv。
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config_loader import resolve_project_path
from src.locator import RuleBasedFaultLocator
from src.six_section_grid import SixSectionGrid

OUTPUT_CSV_REL = Path("reports") / "six_section_metrics.csv"
PARAMETER_NOTE = "假設模擬參數之 OpenDSS 規則引擎評估結果（非實場量測）"

NORMAL_LOAD_SCALES: list[tuple[str, float]] = [
    ("NORMAL_LIGHT_0.5X", 0.5),
    ("NORMAL_BASELINE_1.0X", 1.0),
    ("NORMAL_PEAK_1.3X", 1.3),
    ("NORMAL_HEAVY_1.6X", 1.6),
    ("NORMAL_HIGH_1.8X", 1.8),
    ("NORMAL_EXTREME_2.0X", 2.0),
]


def run_evaluation(output_csv_path: str | Path = OUTPUT_CSV_REL) -> dict[str, Any]:
    """執行完整 Phase 2 規則定位評估並寫入 CSV 報表。"""
    grid = SixSectionGrid()
    topology = grid.get_topology_spec()
    fault_catalog = grid.get_fault_catalog()
    baseline_snapshot = grid.solve_and_measure()

    locator = RuleBasedFaultLocator(
        topology_spec=topology,
        fault_catalog=fault_catalog,
        baseline_currents_a=baseline_snapshot.switch_currents_a,
    )

    records: list[dict[str, Any]] = []
    fault_total = 0
    normal_total = 0
    true_positive_detected = 0
    exact_location_correct = 0
    false_positive_count = 0
    false_negative_count = 0
    by_fault_type: dict[str, dict[str, int]] = {}

    # 1. 故障情境：所有區段 (S1~S6) x configs/fault_types.json 全部故障類別
    for fault_spec in fault_catalog.fault_types:
        code = fault_spec.code
        by_fault_type[code] = {"total": 0, "exact": 0, "missed": 0}

        for section_id in grid.get_section_ids():
            grid.reset_to_baseline()
            grid.apply_fault(section_id=section_id, fault_type=code)
            telemetry = grid.solve_and_measure()
            result = locator.locate_from_snapshot(telemetry)

            fault_total += 1
            by_fault_type[code]["total"] += 1

            is_detected = bool(result.is_fault_detected)
            is_exact = is_detected and (result.suspected_asset_id == section_id)
            is_fn = not is_detected

            if is_detected:
                true_positive_detected += 1
            if is_exact:
                exact_location_correct += 1
                by_fault_type[code]["exact"] += 1
            if is_fn:
                false_negative_count += 1
                by_fault_type[code]["missed"] += 1

            max_sw_current = max(telemetry.switch_currents_a.values(), default=0.0)
            records.append(
                {
                    "record_type": "case",
                    "case_id": f"FAULT_{section_id}_{code}",
                    "site_id": grid.site_id,
                    "scenario_category": "fault",
                    "fault_type": code,
                    "load_scale": 1.0,
                    "expected_fault_detected": True,
                    "expected_asset_id": section_id,
                    "predicted_fault_detected": is_detected,
                    "predicted_asset_id": result.suspected_asset_id or "",
                    "is_exact_match": is_exact,
                    "false_positive": False,
                    "false_negative": is_fn,
                    "confidence": result.confidence,
                    "status": result.status,
                    "top_fault_type_candidate": (
                        result.fault_type_candidates[0] if result.fault_type_candidates else ""
                    ),
                    "triggered_switches": ";".join(result.triggered_switches),
                    "max_switch_current_a": round(max_sw_current, 3),
                    "localization_accuracy": "",
                    "overall_accuracy": "",
                    "false_positive_rate": "",
                    "false_negative_rate": "",
                    "is_simulated": True,
                    "parameter_note": PARAMETER_NOTE,
                }
            )

    # 2. 正常與高負載正常情境（驗證零誤報）
    for case_id, load_scale in NORMAL_LOAD_SCALES:
        grid.reset_to_baseline()
        grid.set_load_scale(load_scale)
        telemetry = grid.solve_and_measure()
        result = locator.locate_from_snapshot(telemetry)

        normal_total += 1
        is_detected = bool(result.is_fault_detected)
        is_fp = is_detected
        is_exact = not is_detected

        if is_fp:
            false_positive_count += 1

        max_sw_current = max(telemetry.switch_currents_a.values(), default=0.0)
        records.append(
            {
                "record_type": "case",
                "case_id": case_id,
                "site_id": grid.site_id,
                "scenario_category": "normal",
                "fault_type": "none",
                "load_scale": load_scale,
                "expected_fault_detected": False,
                "expected_asset_id": "",
                "predicted_fault_detected": is_detected,
                "predicted_asset_id": result.suspected_asset_id or "",
                "is_exact_match": is_exact,
                "false_positive": is_fp,
                "false_negative": False,
                "confidence": result.confidence,
                "status": result.status,
                "top_fault_type_candidate": (
                    result.fault_type_candidates[0] if result.fault_type_candidates else ""
                ),
                "triggered_switches": ";".join(result.triggered_switches),
                "max_switch_current_a": round(max_sw_current, 3),
                "localization_accuracy": "",
                "overall_accuracy": "",
                "false_positive_rate": "",
                "false_negative_rate": "",
                "is_simulated": True,
                "parameter_note": PARAMETER_NOTE,
            }
        )

    grid.reset_to_baseline()

    total_cases = fault_total + normal_total
    true_negative_count = normal_total - false_positive_count
    localization_accuracy = exact_location_correct / fault_total if fault_total > 0 else 0.0
    overall_accuracy = (
        (exact_location_correct + true_negative_count) / total_cases if total_cases > 0 else 0.0
    )
    false_positive_rate = false_positive_count / normal_total if normal_total > 0 else 0.0
    false_negative_rate = false_negative_count / fault_total if fault_total > 0 else 0.0

    summary_row = {
        "record_type": "summary",
        "case_id": "SUMMARY_ALL",
        "site_id": grid.site_id,
        "scenario_category": "all",
        "fault_type": "all",
        "load_scale": "",
        "expected_fault_detected": "",
        "expected_asset_id": "",
        "predicted_fault_detected": "",
        "predicted_asset_id": "",
        "is_exact_match": f"{exact_location_correct + true_negative_count}/{total_cases}",
        "false_positive": false_positive_count,
        "false_negative": false_negative_count,
        "confidence": "",
        "status": "completed",
        "top_fault_type_candidate": "",
        "triggered_switches": "",
        "max_switch_current_a": "",
        "localization_accuracy": round(localization_accuracy, 6),
        "overall_accuracy": round(overall_accuracy, 6),
        "false_positive_rate": round(false_positive_rate, 6),
        "false_negative_rate": round(false_negative_rate, 6),
        "is_simulated": True,
        "parameter_note": PARAMETER_NOTE,
    }
    records.append(summary_row)

    out_path = resolve_project_path(output_csv_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(records[0].keys())
    with out_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(records)

    return {
        "output_csv": str(out_path),
        "total_cases": total_cases,
        "fault_cases": fault_total,
        "normal_cases": normal_total,
        "true_positive_detected": true_positive_detected,
        "exact_location_correct": exact_location_correct,
        "false_positive_count": false_positive_count,
        "false_negative_count": false_negative_count,
        "localization_accuracy": localization_accuracy,
        "overall_accuracy": overall_accuracy,
        "false_positive_rate": false_positive_rate,
        "false_negative_rate": false_negative_rate,
        "by_fault_type": by_fault_type,
        "is_simulated": True,
    }


def main() -> None:
    metrics = run_evaluation()
    print("=== Phase 2 六區段 11.4 kV 故障定位評估結果（is_simulated=True）===")
    print(f"總測試情境數：{metrics['total_cases']}（故障 {metrics['fault_cases']} 組、正常/高負載 {metrics['normal_cases']} 組）")
    print(f"定位正確率 (Localization Accuracy)：{metrics['localization_accuracy'] * 100:.2f}% ({metrics['exact_location_correct']}/{metrics['fault_cases']})")
    print(f"整體正確率 (Overall Accuracy)：     {metrics['overall_accuracy'] * 100:.2f}%")
    print(f"誤報率 (False Positive Rate)：      {metrics['false_positive_rate'] * 100:.2f}% ({metrics['false_positive_count']}/{metrics['normal_cases']})")
    print(f"漏偵測率 (False Negative Rate)：    {metrics['false_negative_rate'] * 100:.2f}% ({metrics['false_negative_count']}/{metrics['fault_cases']})")
    print("各故障類別明細：")
    for code, stat in metrics["by_fault_type"].items():
        print(f"  - {code}: 精準定位 {stat['exact']}/{stat['total']}，漏偵測 {stat['missed']}")
    print(f"報表已輸出至：{OUTPUT_CSV_REL}")


if __name__ == "__main__":
    main()
