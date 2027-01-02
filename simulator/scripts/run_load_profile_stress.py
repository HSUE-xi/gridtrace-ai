"""台電公開用電負載曲線 × 六區段 OpenDSS 尖／離峰壓力測試腳本。

說明：
- 讀取 `data/taipower/loadareas_20261230.csv`（114 筆真實 10 分鐘用電資料）。
- 使用四區域加總之相對趨勢正規化為 OpenDSS `load_scale`：
  1. `normalized_mean_1x`：以當日平均總負載為 1.0（日常波動壓測）。
  2. `peak_scaled_1p75x`：將當日峰值等比例放大至 1.75x（模擬高負載日，呈現離峰可轉供、尖峰逼近／觸發攔截的邊界）。
- 針對每一時段執行正常潮流與 `S1` 故障轉供試算（`try...finally` 完整還原狀態），
  產出 `reports/taipower_load_profile_stress.csv` 與 `logs/taipower_load_profile_summary.json`。
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.restoration import RestorationPlanner
from src.six_section_grid import SixSectionGrid

TAIPOWER_CSV_REL = Path("data/taipower/loadareas_20261230.csv")
REPORT_CSV_REL = Path("reports/taipower_load_profile_stress.csv")
SUMMARY_JSON_REL = Path("logs/taipower_load_profile_summary.json")


def _normalize_time_label(raw: str) -> str:
    label = raw.strip()
    if ":" not in label and label.isdigit():
        return f"{int(label):02d}:00"
    return label


def load_taipower_curve(csv_path: Path) -> list[tuple[str, float]]:
    """讀取台電 10 分鐘用電曲線，回傳 (時間字串, 四區加總萬瓩)。"""
    points: list[tuple[str, float]] = []
    with csv_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            row = [cell.strip() for cell in line.strip().split(",")]
            if len(row) < 5 or not row[0] or not row[0][0].isdigit():
                continue
            total_10mw = sum(float(v) for v in row[1:5])
            points.append((_normalize_time_label(row[0]), total_10mw))
    if not points:
        raise ValueError(f"無法從 {csv_path} 解析出有效用電曲線資料。")
    return points


def run_stress_test() -> dict:
    csv_path = PROJECT_ROOT / TAIPOWER_CSV_REL
    points = load_taipower_curve(csv_path)
    totals = [p[1] for p in points]
    mean_total = sum(totals) / len(totals)
    min_total = min(totals)
    max_total = max(totals)

    grid = SixSectionGrid()
    planner = RestorationPlanner(grid)
    s1_plan = planner.generate_plans("S1")[0]
    baseline_switches = grid.get_switch_states().copy()

    scenarios = [
        ("normalized_mean_1x", 1.0),
        ("peak_scaled_1p75x", 1.75 * (mean_total / max_total)),
    ]

    report_rows: list[dict] = []
    summary_scenarios: dict[str, dict] = {}

    for scenario_name, mult in scenarios:
        safe_count = 0
        blocked_count = 0
        all_restored = True
        worst_v_min = 99.0
        worst_v_max = 0.0
        peak_loading = 0.0
        first_blocked_time: str | None = None
        min_scale = 99.0
        max_scale = 0.0

        for time_label, total_10mw in points:
            scale = round((total_10mw / mean_total) * mult, 4)
            min_scale = min(min_scale, scale)
            max_scale = max(max_scale, scale)

            snap = grid.snapshot_state()
            try:
                grid.set_load_scale(scale)
                normal_tel = grid.solve_and_measure()
            finally:
                grid.restore_state(snap)

            eval_res = planner.evaluate_plan(
                s1_plan,
                load_scale=scale,
                ensure_fault_applied=True,
            )
            all_restored = all_restored and eval_res.state_restored
            if eval_res.is_safe:
                safe_count += 1
            else:
                blocked_count += 1
                if first_blocked_time is None:
                    first_blocked_time = time_label

            v_min = eval_res.min_voltage_pu if eval_res.min_voltage_pu is not None else 0.0
            v_max = eval_res.max_voltage_pu if eval_res.max_voltage_pu is not None else 0.0
            worst_v_min = min(worst_v_min, v_min)
            worst_v_max = max(worst_v_max, v_max)
            peak_loading = max(peak_loading, eval_res.max_loading_pct)

            report_rows.append(
                {
                    "scenario": scenario_name,
                    "time": time_label,
                    "taipower_total_10mw": round(total_10mw, 1),
                    "load_scale": scale,
                    "normal_v_min_pu": normal_tel.min_energized_voltage_pu,
                    "normal_v_max_pu": normal_tel.max_energized_voltage_pu,
                    "normal_max_loading_pct": round(normal_tel.max_loading_pct, 2),
                    "s1_restore_is_safe": eval_res.is_safe,
                    "s1_restore_v_min_pu": eval_res.min_voltage_pu,
                    "s1_restore_v_max_pu": eval_res.max_voltage_pu,
                    "s1_restore_max_loading_pct": round(eval_res.max_loading_pct, 2),
                    "s1_restore_violations_count": len(eval_res.violations),
                    "state_restored": eval_res.state_restored,
                    "is_simulated": True,
                    "load_profile_source": "taipower_public_loadareas_20261230",
                }
            )

        assert grid.get_switch_states() == baseline_switches, "壓測後開關狀態遭汙染！"
        summary_scenarios[scenario_name] = {
            "total_points": len(points),
            "load_scale_range": [round(min_scale, 4), round(max_scale, 4)],
            "s1_restore_safe_count": safe_count,
            "s1_restore_blocked_count": blocked_count,
            "first_blocked_time": first_blocked_time,
            "worst_restore_v_min_pu": round(worst_v_min, 4),
            "worst_restore_v_max_pu": round(worst_v_max, 4),
            "peak_restore_loading_pct": round(peak_loading, 2),
            "all_state_restored": all_restored,
        }

    report_path = PROJECT_ROOT / REPORT_CSV_REL
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(report_rows[0].keys()))
        writer.writeheader()
        writer.writerows(report_rows)

    summary = {
        "source_file": str(TAIPOWER_CSV_REL).replace("\\", "/"),
        "source_url": "https://www.taipower.com.tw/d006/loadGraph/loadGraph/data/loadareas.csv",
        "data_date": "2026-12-30",
        "valid_points": len(points),
        "time_range": [points[0][0], points[-1][0]],
        "taipower_total_10mw_stats": {
            "min": round(min_total, 1),
            "mean": round(mean_total, 1),
            "max": round(max_total, 1),
            "peak_time": max(points, key=lambda p: p[1])[0],
            "trough_time": min(points, key=lambda p: p[1])[0],
        },
        "is_simulated": True,
        "parameter_note": "電網拓樸與額定值為專題假設模擬參數；負載變化曲線趨勢取自台電公開用電資料。",
        "scenarios": summary_scenarios,
    }

    summary_path = PROJECT_ROOT / SUMMARY_JSON_REL
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    result = run_stress_test()
    print(json.dumps(result, ensure_ascii=False, indent=2))
