"""Phase 5：標準 IEEE 13-Bus 測試電網導入與共用定位引擎驗證腳本。

執行流程：
1. 載入官方標準 IEEE 13-Node Test Feeder（``data/ieee13/IEEE13Nodeckt.dss``）。
2. 執行基準潮流求解並印出電壓／電流與官方實體開關確認。
3. 使用與 Phase 2 完全相同之 ``RuleBasedFaultLocator``，同時評估：
   - ``ratio_threshold``（依各監測開關基準電流倍率 1.65x，下限 100 A）
   - ``global_threshold``（單一全域固定門檻 800 A，作為跨層級／高阻抗限制對照組）
4. 測試範圍涵蓋全部 13 個區段 × ``configs/fault_types.json`` 全部 5 類故障（共 65 組），
   加上正常基準／輕載／高載共 3 組無故障情境（總計 68 組真實 OpenDSS 模擬）。
5. 輸出明細與指標總表至 ``reports/ieee13_metrics.csv``，全程標記 ``is_simulated=True``。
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
from src.ieee13_grid import IEEE13Grid
from src.locator import RuleBasedFaultLocator

REPORT_REL_PATH = Path("reports") / "ieee13_metrics.csv"
MIN_FAULT_CURRENT_FLOOR_A = 100.0
NORMAL_LOAD_SCALES = [
    ("normal_baseline", 1.0),
    ("normal_light_load", 0.5),
    ("normal_heavy_load", 1.3),
]


def _classify_outcome(expected_section: str | None, is_fault_detected: bool, predicted: str | None) -> str:
    """將單筆定位結果分類為 TP_EXACT / TP_WRONG_LOC / FN / TN / FP。"""
    if expected_section is None:
        return "FP" if is_fault_detected else "TN"
    if not is_fault_detected:
        return "FN"
    if predicted == expected_section:
        return "TP_EXACT"
    return "TP_WRONG_LOC"


def _compute_summary(
    mode_name: str,
    rows: list[dict[str, Any]],
    default_fault_type: str,
) -> dict[str, Any]:
    """依明細列計算定位正確率、整體正確率、誤報率與漏偵測率。"""
    fault_rows = [r for r in rows if r["scenario_type"] == "fault"]
    normal_rows = [r for r in rows if r["scenario_type"] == "normal"]

    total_fault = len(fault_rows)
    total_normal = len(normal_rows)
    tp_exact = sum(1 for r in fault_rows if r["outcome"] == "TP_EXACT")
    tp_wrong = sum(1 for r in fault_rows if r["outcome"] == "TP_WRONG_LOC")
    fn = sum(1 for r in fault_rows if r["outcome"] == "FN")
    tn = sum(1 for r in normal_rows if r["outcome"] == "TN")
    fp = sum(1 for r in normal_rows if r["outcome"] == "FP")

    loc_acc = (tp_exact / total_fault * 100.0) if total_fault else 0.0
    overall_acc = ((tp_exact + tn) / (total_fault + total_normal) * 100.0) if (total_fault + total_normal) else 0.0
    fpr = (fp / total_normal * 100.0) if total_normal else 0.0
    fnr = (fn / total_fault * 100.0) if total_fault else 0.0

    # 依 catalog.default_fault_type 動態拆帳：全部區段 vs 實際施加三相之區段（未經相數裁切）
    default_fault_rows = [r for r in fault_rows if r["fault_type"] == default_fault_type]
    default_fault_exact = sum(1 for r in default_fault_rows if r["outcome"] == "TP_EXACT")
    default_fault_acc = (
        default_fault_exact / len(default_fault_rows) * 100.0
        if default_fault_rows
        else 0.0
    )

    actual_3ph_rows = [
        r
        for r in default_fault_rows
        if not r["phase_clamped"] and len([p for p in str(r["applied_phases"]).split("|") if p]) == 3
    ]
    actual_3ph_exact = sum(1 for r in actual_3ph_rows if r["outcome"] == "TP_EXACT")
    actual_3ph_acc = (
        actual_3ph_exact / len(actual_3ph_rows) * 100.0
        if actual_3ph_rows
        else 0.0
    )

    return {
        "row_type": "SUMMARY",
        "mode": mode_name,
        "site_id": rows[0]["site_id"] if rows else "SITE_IEEE13_4P16KV",
        "scenario_id": f"SUMMARY_{mode_name}",
        "scenario_type": "all",
        "expected_asset_id": "",
        "fault_type": (
            f"default({default_fault_type})={default_fault_acc:.2f}% "
            f"({default_fault_exact}/{len(default_fault_rows)}); "
            f"actual_3ph={actual_3ph_acc:.2f}% "
            f"({actual_3ph_exact}/{len(actual_3ph_rows)})"
        ),
        "fault_bus": "",
        "phase_type": "",
        "kv_ll": "",
        "requested_phases": "",
        "applied_phases": "",
        "phase_clamped": "",
        "r_ohm": "",
        "load_scale": "",
        "converged": "",
        "upstream_switch_id": "",
        "upstream_current_a": "",
        "baseline_current_a": "",
        "threshold_a": "",
        "is_fault_detected": "",
        "predicted_asset_id": "",
        "outcome": (
            f"TP_EXACT={tp_exact},TP_WRONG={tp_wrong},FN={fn},TN={tn},FP={fp}"
        ),
        "confidence": "",
        "localization_accuracy_pct": round(loc_acc, 2),
        "overall_accuracy_pct": round(overall_acc, 2),
        "false_positive_rate_pct": round(fpr, 2),
        "false_negative_rate_pct": round(fnr, 2),
        "notes": "假設模擬參數（官方 IEEE 13-Bus 網架 + 虛擬開關額定與門檻）",
        "is_simulated": True,
    }


def run_evaluation(output_csv_path: Path | None = None) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """執行 IEEE 13-Bus 全量故障與正常情境定位評估並寫出 CSV。"""
    grid = IEEE13Grid()
    topo = grid.get_topology_spec()
    catalog = grid.get_fault_catalog()

    sections_by_id = {sec["asset_id"]: sec for sec in topo["sections"]}

    # 基準潮流求解
    baseline_snap = grid.solve_and_measure()
    if not baseline_snap.converged:
        raise RuntimeError("IEEE 13-Bus 基準潮流未收斂！")

    topo_with_floor = dict(topo)
    topo_with_floor["limits"] = dict(topo["limits"])
    topo_with_floor["limits"]["min_fault_current_a"] = MIN_FAULT_CURRENT_FLOOR_A

    # 同一套 RuleBasedFaultLocator：模式 A（基準倍率）與模式 B（單一全域門檻）
    ratio_locator = RuleBasedFaultLocator(
        topology_spec=topo_with_floor,
        fault_catalog=catalog,
        baseline_currents_a=dict(baseline_snap.switch_currents_a),
        use_ratio_threshold=True,
    )
    global_locator = RuleBasedFaultLocator(
        topology_spec=topo,
        fault_catalog=catalog,
        fault_threshold_a=float(topo["limits"]["fault_current_threshold_a"]),
        use_ratio_threshold=False,
    )

    locators = [
        ("ratio_threshold", ratio_locator),
        ("global_threshold", global_locator),
    ]

    # 先執行所有 OpenDSS 情境並快取快照（確保兩模式比較完全相同之量測資料）
    scenarios: list[dict[str, Any]] = []

    for label, scale in NORMAL_LOAD_SCALES:
        grid.reset_to_baseline()
        grid.set_load_scale(scale)
        snap = grid.solve_and_measure()
        scenarios.append(
            {
                "scenario_id": label,
                "scenario_type": "normal",
                "expected_asset_id": None,
                "fault_type": "none",
                "fault_bus": "",
                "phase_type": "",
                "kv_ll": "",
                "requested_phases": "",
                "applied_phases": "",
                "phase_clamped": False,
                "r_ohm": "",
                "load_scale": scale,
                "upstream_switch_id": "",
                "snapshot": snap,
            }
        )

    for sec_id in grid.get_section_ids():
        sec = sections_by_id[sec_id]
        for f_spec in catalog.fault_types:
            grid.reset_to_baseline()
            meta = grid.apply_fault(sec_id, fault_type=f_spec.code)
            snap = grid.solve_and_measure()
            scenarios.append(
                {
                    "scenario_id": f"{sec_id}__{f_spec.code}",
                    "scenario_type": "fault",
                    "expected_asset_id": sec_id,
                    "fault_type": f_spec.code,
                    "fault_bus": meta["bus_spec"],
                    "phase_type": sec.get("phase_type", ""),
                    "kv_ll": sec.get("kv_ll", ""),
                    "requested_phases": meta["requested_phases"],
                    "applied_phases": meta["applied_phases"],
                    "phase_clamped": meta["phase_clamped"],
                    "r_ohm": meta["r_ohm"],
                    "load_scale": 1.0,
                    "upstream_switch_id": sec["upstream_switch_id"],
                    "snapshot": snap,
                }
            )

    # 還原基準狀態，避免殘留
    grid.reset_to_baseline()

    detail_rows: list[dict[str, Any]] = []
    summaries: dict[str, dict[str, Any]] = {}

    for mode_name, locator in locators:
        mode_rows: list[dict[str, Any]] = []
        for sc in scenarios:
            snap = sc["snapshot"]
            result = locator.locate_from_snapshot(snap)
            outcome = _classify_outcome(
                sc["expected_asset_id"], result.is_fault_detected, result.suspected_asset_id
            )
            up_sw = sc["upstream_switch_id"]
            if up_sw:
                up_curr = snap.switch_currents_a.get(up_sw, 0.0)
                base_curr = baseline_snap.switch_currents_a.get(up_sw, 0.0)
                th_a = round(locator.get_switch_threshold_a(up_sw), 2)
            else:
                up_curr = max(snap.switch_currents_a.values()) if snap.switch_currents_a else 0.0
                base_curr = max(baseline_snap.switch_currents_a.values()) if baseline_snap.switch_currents_a else 0.0
                th_a = ""

            notes_parts: list[str] = []
            if sc["phase_clamped"]:
                notes_parts.append("單/兩相節點自動裁切相數")
            if sc["kv_ll"] == 0.48:
                notes_parts.append("低壓0.48kV經XFM1降壓")
            if outcome == "FN":
                notes_parts.append("未達門檻（高阻抗或跨變壓器衰減）")
            elif outcome == "TP_WRONG_LOC":
                notes_parts.append(f"誤判至 {result.suspected_asset_id}")
            elif outcome == "FP":
                notes_parts.append(f"無故障誤報（觸發：{','.join(result.triggered_switches)}）")

            row = {
                "row_type": "DETAIL",
                "mode": mode_name,
                "site_id": snap.site_id,
                "scenario_id": sc["scenario_id"],
                "scenario_type": sc["scenario_type"],
                "expected_asset_id": sc["expected_asset_id"] or "",
                "fault_type": sc["fault_type"],
                "fault_bus": sc["fault_bus"],
                "phase_type": sc["phase_type"],
                "kv_ll": sc["kv_ll"],
                "requested_phases": sc["requested_phases"],
                "applied_phases": (
                    "|".join(str(p) for p in sc["applied_phases"])
                    if isinstance(sc["applied_phases"], list)
                    else ""
                ),
                "phase_clamped": sc["phase_clamped"],
                "r_ohm": sc["r_ohm"],
                "load_scale": sc["load_scale"],
                "converged": snap.converged,
                "upstream_switch_id": up_sw,
                "upstream_current_a": round(up_curr, 2),
                "baseline_current_a": round(base_curr, 2),
                "threshold_a": th_a,
                "is_fault_detected": result.is_fault_detected,
                "predicted_asset_id": result.suspected_asset_id or "",
                "outcome": outcome,
                "confidence": result.confidence,
                "localization_accuracy_pct": "",
                "overall_accuracy_pct": "",
                "false_positive_rate_pct": "",
                "false_negative_rate_pct": "",
                "notes": "；".join(notes_parts),
                "is_simulated": True,
            }
            mode_rows.append(row)
            detail_rows.append(row)

        summaries[mode_name] = _compute_summary(
            mode_name,
            mode_rows,
            default_fault_type=catalog.default_fault_type,
        )

    csv_path = output_csv_path if output_csv_path is not None else resolve_project_path(REPORT_REL_PATH)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = list(summaries["ratio_threshold"].keys())
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerow(summaries["ratio_threshold"])
        writer.writerow(summaries["global_threshold"])
        writer.writerows(detail_rows)

    return summaries["ratio_threshold"], summaries["global_threshold"], detail_rows


def main() -> None:
    """CLI 進入點：執行 Phase 5 並印出關鍵驗證摘要。"""
    grid = IEEE13Grid()
    base = grid.solve_and_measure()
    rg60_phases = base.bus_phase_voltages_pu.get("rg60", {})
    print("=== Phase 5: IEEE 13-Bus 標準配電網基準潮流（is_simulated=True） ===")
    print(f"site_id: {base.site_id} | converged: {base.converged}")
    print(f"節點保守最低~最高電壓: {base.min_energized_voltage_pu} ~ {base.max_energized_voltage_pu} pu")
    print(f"RG60 穩壓器出口逐相電壓: {rg60_phases}")
    print(f"基準最大負載率: {base.max_loading_pct}% | anomalies: {base.anomalies}")

    ratio_sum, global_sum, detail_rows = run_evaluation()
    print("\n=== 共用 RuleBasedFaultLocator 評估總表（假設門檻模擬結果） ===")
    for s in (ratio_sum, global_sum):
        print(
            f"[{s['mode']}] "
            f"定位正確率={s['localization_accuracy_pct']:.2f}% | "
            f"整體正確率={s['overall_accuracy_pct']:.2f}% | "
            f"誤報率={s['false_positive_rate_pct']:.2f}% | "
            f"漏偵測率={s['false_negative_rate_pct']:.2f}% | "
            f"{s['fault_type']} | {s['outcome']}"
        )

    print("\n=== ratio_threshold 模式之非完全命中案例明細 ===")
    misses = [
        r for r in detail_rows
        if r["mode"] == "ratio_threshold" and r["outcome"] not in ("TP_EXACT", "TN")
    ]
    if not misses:
        print("無")
    else:
        for r in misses:
            print(
                f"  {r['scenario_id']:38s} outcome={r['outcome']:12s} "
                f"I={r['upstream_current_a']:8.2f}A (th={r['threshold_a']}A) {r['notes']}"
            )

    print(f"\n報表已輸出至：{REPORT_REL_PATH.as_posix()}")


if __name__ == "__main__":
    main()
