"""Phase 1 展示腳本：驗證六區段 11.4 kV OpenDSS 基準潮流與 S1–S6 故障模擬輸出。

執行方式（專案根目錄）：
    py scripts/run_phase1_demo.py
輸出檔案：
    logs/phase1_faults.json
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.six_section_grid import SixSectionGrid


def run_phase1_demo(output_path: Path | None = None) -> dict:
    """執行基準潮流與 S1–S6 故障注入展示，並將結構化結果寫入 JSON。"""
    grid = SixSectionGrid()
    topology = grid.get_topology_spec()
    catalog = grid.get_fault_catalog()
    default_fault = catalog.default_fault_type

    # 1. 正常供電基準潮流驗證
    grid.reset_to_baseline()
    baseline = grid.solve_and_measure()

    # 2. 針對 S1–S6 依序注入預設故障（three_phase_short）與額外可設定故障類別抽樣
    section_fault_runs: list[dict] = []
    for sec_id in grid.get_section_ids():
        grid.reset_to_baseline()
        grid.apply_fault(sec_id, fault_type=default_fault)
        snap = grid.solve_and_measure()
        section_fault_runs.append(snap.model_dump())

    # 3. 展示由 configs/fault_types.json 動態讀取之其他故障類別（於 S2 抽樣）
    extensible_fault_samples: list[dict] = []
    for spec in catalog.fault_types:
        if spec.code == default_fault:
            continue
        grid.reset_to_baseline()
        grid.apply_fault("S2", fault_type=spec.code)
        snap = grid.solve_and_measure()
        extensible_fault_samples.append(snap.model_dump())

    # 回復基準狀態
    grid.reset_to_baseline()

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "site_id": grid.site_id,
        "is_simulated": True,
        "parameter_note": topology.get("parameter_note", "假設模擬參數"),
        "default_fault_type": default_fault,
        "available_fault_types": [spec.model_dump() for spec in catalog.fault_types],
        "baseline": baseline.model_dump(),
        "section_fault_simulations": section_fault_runs,
        "extensible_fault_samples_s2": extensible_fault_samples,
    }

    target_path = output_path or (PROJECT_ROOT / "logs" / "phase1_faults.json")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with target_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)

    return payload


def main() -> None:
    payload = run_phase1_demo()
    baseline = payload["baseline"]
    print(f"=== Phase 1 六區段 11.4 kV 模擬電網驗證（{payload['site_id']}）===")
    print(
        f"[基準正常潮流] 收斂={baseline['converged']} | "
        f"電壓範圍={baseline['min_energized_voltage_pu']:.4f} ~ "
        f"{baseline['max_energized_voltage_pu']:.4f} pu | "
        f"最大負載率={baseline['max_loading_pct']:.2f}% | "
        f"SW_TIE={baseline['switch_states']['SW_TIE']}"
    )
    print(f"[基準開關電流 A] {baseline['switch_currents_a']}")
    print("\n[S1~S6 預設三相短路故障模擬]")
    for run in payload["section_fault_simulations"]:
        print(
            f"  - 故障區段 {run['fault_asset_id']} ({run['fault_type']}): "
            f"開關電流={run['switch_currents_a']} | "
            f"最低電壓={run['min_energized_voltage_pu']:.4f} pu"
        )
    print("\n[S2 可擴充故障類別抽樣（configs/fault_types.json）]")
    for run in payload["extensible_fault_samples_s2"]:
        print(
            f"  - 故障類別 {run['fault_type']}: "
            f"SW_F1_CB={run['switch_currents_a']['SW_F1_CB']:.1f} A, "
            f"SW_S1_S2={run['switch_currents_a']['SW_S1_S2']:.1f} A, "
            f"SW_S2_S3={run['switch_currents_a']['SW_S2_S3']:.1f} A"
        )
    print("\n已輸出結構化模擬紀錄至：logs/phase1_faults.json")


if __name__ == "__main__":
    main()
