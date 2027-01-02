"""實際呼叫配電網模擬服務，驗證回應並保存完整冒煙測試紀錄。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

# 直接執行本腳本時，讓匯入位置與專案根目錄一致。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.api import create_app
from src.config_loader import resolve_project_path
from src.schemas import LocateRequest


REPORT_PATH = Path("logs/phase4_api_smoke.json")


def check(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def run_smoke() -> dict[str, Any]:
    """以同一個模擬電網依序執行診斷、試算及開關操作。"""
    smoke_token = "local-smoke-control-token"
    app = create_app(control_token=smoke_token, allow_http_control=True, state_file="")
    steps: list[dict[str, Any]] = []
    with TestClient(app, headers={"Authorization": f"Bearer {smoke_token}"}) as client:
        def call(
            name: str, method: str, path: str,
            payload: dict[str, Any] | None = None, expected: int = 200,
        ) -> dict[str, Any]:
            response = client.request(method, path, json=payload)
            check(
                response.status_code == expected,
                f"{name} 預期 HTTP {expected}，收到 {response.status_code}：{response.text[:300]}",
            )
            try:
                data = response.json()
            except ValueError as exc:
                raise RuntimeError(
                    f"{name} 回應非合法 JSON（HTTP {response.status_code}）：{response.text[:300]}"
                ) from exc
            check(data.get("is_simulated") is True, f"{name} 缺少模擬標記。")
            steps.append({
                "name": name, "method": method, "path": path, "request": payload,
                "status_code": response.status_code, "response": data,
            })
            return data

        health = call("服務健康狀態", "GET", "/health")
        check(health["status"] == "ok", "健康檢查失敗。")
        catalog = call("故障類別目錄", "GET", "/fault-types")
        check(len(catalog["fault_types"]) >= 5, "故障類別不足五類。")
        baseline = call("基準電網量測", "GET", "/grid/state")
        check(baseline["converged"] and not baseline["switch_states"]["SW_TIE"], "基準電網狀態異常。")
        normal = call("基準故障定位", "POST", "/locate", LocateRequest.model_validate(baseline).model_dump())
        check(normal["status"] == "normal" and not normal["is_fault_detected"], "基準量測誤判為故障。")

        with app.state.lock:
            app.state.grid.apply_fault("S2")
        fault = call("S2 故障量測", "GET", "/grid/state")
        located = call("S2 故障定位", "POST", "/locate", LocateRequest.model_validate(fault).model_dump())
        check(located["suspected_asset_id"] == "S2" and located["is_fault_detected"], "S2 故障定位錯誤。")
        with app.state.lock:
            app.state.grid.clear_faults()

        safe = call("S1 額定復電試算", "POST", "/plans/evaluate", {"fault_asset_id": "S1"})
        check(safe["is_safe"] and safe["state_restored"] and not safe["violations"]
              and safe["recommended_plan_id"] == safe["plans"][0]["plan_id"], "額定試算失敗。")
        limited = call("S1 降額復電試算", "POST", "/plans/evaluate", {
            "fault_asset_id": "S1", "rated_current_overrides": {"SW_TIE": 50.0},
        })
        check(not limited["is_safe"] and limited["state_restored"] and limited["max_loading_pct"] > 100
              and limited["recommended_plan_id"] is None and bool(limited["violations"]),
              "聯絡開關降額後未正確阻擋超限或誤填推薦方案。")
        call("未核准操作", "POST", "/switches/SW_TIE/operate", {"closed": True, "approved": False}, 403)
        call("未知開關操作", "POST", "/switches/SW_NON_EXISTENT/operate", {"closed": True, "approved": True}, 404)
        restored = call("比對試算與拒絕操作後的量測", "GET", "/grid/state")
        for field in ("switch_states", "switch_currents_a", "bus_voltages_pu", "fault_asset_id", "load_scale"):
            check(restored[field] == baseline[field], f"電網狀態遭改動：{field}。")

        with app.state.lock:
            app.state.grid.apply_fault("S1")
        prior = call("隔離前的 S1 故障量測", "GET", "/grid/state")
        for asset_id, closed in (("SW_F1_CB", False), ("SW_S1_S2", False), ("SW_TIE", True)):
            operation = call(f"核准操作 {asset_id}", "POST", f"/switches/{asset_id}/operate", {
                "closed": closed, "approved": True, "operator_note": "模擬 S1 隔離與轉供",
            })
            check(operation["previous_closed"] is prior["switch_states"][asset_id], f"{asset_id} 操作前狀態錯誤。")
            prior = operation["telemetry"]
            check(operation["current_closed"] is closed and prior["switch_states"][asset_id] is closed,
                  f"{asset_id} 操作後狀態錯誤。")
            check(prior["switch_currents_a"][asset_id] > 0 if closed else prior["switch_currents_a"][asset_id] == 0,
                  f"{asset_id} 操作後電流異常。")
            for bus in ("b_s2_out", "b_s3_out"):
                voltage = prior["bus_voltages_pu"][bus]
                check(0.95 <= voltage <= 1.05 if closed else voltage == 0, f"節點 {bus} 電壓異常。")
        check(prior["bus_voltages_pu"]["b_s1_out"] == 0, "S1 故障區段未隔離。")

    return {
        "site_id": health["site_id"], "is_simulated": True, "steps": steps,
        "summary": {
            "requests_passed": len(steps), "fault_types": len(catalog["fault_types"]),
            "located_asset_id": located["suspected_asset_id"], "safe_plan_id": safe["recommended_plan_id"],
            "derated_max_loading_pct": limited["max_loading_pct"],
            "restored_voltages_pu": {bus: prior["bus_voltages_pu"][bus] for bus in ("b_s2_out", "b_s3_out")},
        },
    }


def main() -> None:
    report = run_smoke()
    output = resolve_project_path(REPORT_PATH)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    summary = report["summary"]
    print(f"通過 {summary['requests_passed']} 個模擬請求，定位 {summary['located_asset_id']}，"
          f"降額負載率 {summary['derated_max_loading_pct']:.2f}%，完整紀錄見 {REPORT_PATH.as_posix()}。")


if __name__ == "__main__":
    main()
