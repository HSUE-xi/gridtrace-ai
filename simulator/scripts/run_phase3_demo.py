"""Phase 3 六區段 11.4 kV 故障隔離、轉供復電試算與防狀態汙染驗證腳本。

執行方式（專案根目錄）：
    py scripts/run_phase3_demo.py

本腳本示範並驗證：
1. S1~S6 額定正常負載下，自動產生隔離與聯絡開關借電方案並通過 OpenDSS 安全試算。
2. 刻意降額（調低聯絡開關 SW_TIE 額定電流）導致負載率 > 100% 而被擋下。
3. 刻意大幅加載（高負載倍率）導致受電節點電壓跌破 0.95 pu 且線路／開關超限而被擋下。
4. 不安全自訂方案（未隔離故障段就閉合聯絡開關）被擋下。
5. 所有試算結束後，電網開關狀態、故障狀態、負載倍率與基準電壓與試算前 100% 一致。
結果寫入 logs/phase3_restoration_demo.json。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.config_loader import resolve_project_path
from src.restoration import RestorationPlanner
from src.schemas import PlanEvaluateRequest, SwitchAction
from src.six_section_grid import SixSectionGrid

OUTPUT_JSON_REL = Path("logs") / "phase3_restoration_demo.json"
PARAMETER_NOTE = "本試算結果皆基於假設模擬參數之 OpenDSS 潮流模型（is_simulated=True）。"


def run_demo(output_json_path: str | Path = OUTPUT_JSON_REL) -> dict[str, Any]:
    """執行 Phase 3 復電試算示範並輸出 JSON 記錄檔。"""
    grid = SixSectionGrid()
    planner = RestorationPlanner(grid)

    # 紀錄試算前之基準狀態，作為防狀態汙染總稽核基準
    switches_before = grid.get_switch_states()
    faults_before = [f.model_dump() for f in grid.get_active_faults()]
    load_scale_before = grid.get_load_scale()
    baseline_telemetry_before = grid.solve_and_measure()

    # 1. 額定正常負載下：S1~S6 全部故障區段自動隔離＋聯絡開關轉供試算（預期全部安全通過）
    normal_section_results: dict[str, list[dict[str, Any]]] = {}
    for section_id in grid.get_section_ids():
        evals = planner.evaluate_fault_restoration(section_id)
        normal_section_results[section_id] = [e.model_dump() for e in evals]

    # 2. 超限擋下案例 A：刻意調低聯絡開關 SW_TIE 額定電流至 50 A，S1 轉供時負載率超過 100% 應被擋下
    blocked_derated_tie = planner.evaluate_fault_restoration(
        "S1",
        rated_current_overrides={"SW_TIE": 50.0},
    )

    # 3. 超限擋下案例 B：刻意將負載倍率拉升至 3.2x，S1 轉供時受電末端電壓跌破 0.95 pu 且設備過載應被擋下
    blocked_heavy_load = planner.evaluate_fault_restoration(
        "S1",
        load_scale=3.2,
    )

    # 4. 超限擋下案例 C：自訂不安全方案（未先切斷 S1 兩端開關即直接閉合 SW_TIE），應被擋下
    unsafe_custom_req = PlanEvaluateRequest(
        site_id=grid.site_id,
        fault_asset_id="S1",
        candidate_actions=[
            SwitchAction(
                asset_id="SW_TIE",
                closed=True,
                reason="錯誤示範：未隔離 S1 即直接閉合聯絡開關。",
            )
        ],
    )
    blocked_unisolated = planner.evaluate_request(unsafe_custom_req)

    # 5. 防狀態汙染總稽核：確認所有試算完畢後，電網開關、故障、負載倍率與基準電壓與起初完全一致
    switches_after = grid.get_switch_states()
    faults_after = [f.model_dump() for f in grid.get_active_faults()]
    load_scale_after = grid.get_load_scale()
    baseline_telemetry_after = grid.solve_and_measure()

    state_integrity = {
        "switch_states_unchanged": switches_before == switches_after,
        "active_faults_unchanged": faults_before == faults_after,
        "load_scale_unchanged": load_scale_before == load_scale_after,
        "baseline_voltages_unchanged": (
            baseline_telemetry_before.bus_voltages_pu == baseline_telemetry_after.bus_voltages_pu
        ),
        "switches_before": switches_before,
        "switches_after": switches_after,
    }
    all_integrity_ok = all(
        [
            state_integrity["switch_states_unchanged"],
            state_integrity["active_faults_unchanged"],
            state_integrity["load_scale_unchanged"],
            state_integrity["baseline_voltages_unchanged"],
        ]
    )
    state_integrity["all_verified"] = all_integrity_ok

    payload: dict[str, Any] = {
        "site_id": grid.site_id,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "is_simulated": True,
        "parameter_note": PARAMETER_NOTE,
        "normal_safe_restoration_by_section": normal_section_results,
        "blocked_cases": {
            "derated_tie_switch_50a": [e.model_dump() for e in blocked_derated_tie],
            "heavy_load_3_2x_voltage_and_loading": [e.model_dump() for e in blocked_heavy_load],
            "unisolated_fault_custom_plan": [e.model_dump() for e in blocked_unisolated],
        },
        "state_integrity_check": state_integrity,
    }

    out_path = resolve_project_path(output_json_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)

    return payload


def main() -> None:
    result = run_demo()
    print("=== Phase 3 故障隔離、轉供復電試算與防狀態汙染驗證（is_simulated=True）===")
    for sec_id, evals in result["normal_safe_restoration_by_section"].items():
        top = evals[0]
        print(
            f"[正常通過] 故障 {sec_id} -> {top['plan_id']}: is_safe={top['is_safe']}, "
            f"V_min={top['min_voltage_pu']:.4f} pu, V_max={top['max_voltage_pu']:.4f} pu, "
            f"max_loading={top['max_loading_pct']:.2f}%, restored={top['restored_assets']}, "
            f"state_restored={top['state_restored']}"
        )

    for case_name, evals in result["blocked_cases"].items():
        top = evals[0]
        print(
            f"[超限擋下] {case_name}: is_safe={top['is_safe']}, "
            f"V_min={top['min_voltage_pu']}, max_loading={top['max_loading_pct']:.2f}%, "
            f"violations={len(top['violations'])} 條, state_restored={top['state_restored']}"
        )
        for v in top["violations"][:3]:
            print(f"    - {v}")

    integrity = result["state_integrity_check"]
    print(f"防狀態汙染總稽核 all_verified={integrity['all_verified']}")
    print(f"結果已輸出至：{OUTPUT_JSON_REL}")


if __name__ == "__main__":
    main()
