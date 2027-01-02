"""執行 RAIN-002 第一交付 MQTT 發送端與 Phase 4 auth/login 整合腳本。

帳密僅透過環境變數讀取（絕不寫死）：
- GRIDTRACE_API_URL（預設 http://127.0.0.1:8000）
- GRIDTRACE_SIM_USER
- GRIDTRACE_SIM_PASSWORD
- MQTT_HOST（預設 127.0.0.1）
- MQTT_PORT（預設 1883）
- MQTT_USER（選填）
- MQTT_PASSWORD（選填）
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.mqtt_publisher import (
    BackendAuthClient,
    MqttQoS1Publisher,
    Rain002PublisherService,
    build_rain002_bundle,
)


def fetch_simulator_context(
    simulator_url: str,
    run_id: str,
    *,
    timeout_s: float = 5.0,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """向模擬器取得指定批次的 Agent context 快照（停用系統 Proxy 環境變數）。"""
    normalized = simulator_url.rstrip("/")
    if normalized.endswith("/api/v1"):
        normalized = normalized[: -len("/api/v1")]
    with httpx.Client(
        base_url=f"{normalized}/api/v1",
        timeout=timeout_s,
        transport=transport,
        trust_env=False,
    ) as client:
        resp = client.get(f"/runs/{run_id}/context")
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("模擬器 context 回應格式無效（預期為 JSON 物件）。")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description="GridTrace AI RAIN-002 模擬器發送端")
    parser.add_argument("--dry-run", action="store_true", help="僅輸出將送出之 JSON payload，不連線")
    parser.add_argument("--run-id", default="RAIN-002", help="批次識別碼（預設 RAIN-002）")
    parser.add_argument("--no-query", action="store_true", help="發送後不查詢 incidents / connectivity")
    parser.add_argument("--heartbeat-rounds", type=int, default=1, help="連續發送心跳次數（預設 1）")
    parser.add_argument("--heartbeat-interval", type=float, default=5.0, help="心跳間隔秒數（預設 5.0）")
    parser.add_argument("--start-sequence", type=int, default=1, help="心跳起始序號（預設 1）")
    parser.add_argument(
        "--sync-context",
        action="store_true",
        help="發送前向模擬器取得 context 並同步至後端 PUT /runs/{run_id}/context",
    )
    parser.add_argument(
        "--simulator-url",
        default=None,
        help="模擬器 HTTP 位址（預設讀取 SIMULATOR_API_URL 或 http://127.0.0.1:8003）",
    )
    args = parser.parse_args()

    if args.start_sequence < 1:
        print("錯誤：--start-sequence 必須 >= 1。", file=sys.stderr)
        return 2

    bundle = build_rain002_bundle(run_id=args.run_id, sequence=args.start_sequence)
    if args.dry_run:
        print(json.dumps(bundle, ensure_ascii=False, indent=2))
        return 0

    sim_user = os.environ.get("GRIDTRACE_SIM_USER", "")
    sim_password = os.environ.get("GRIDTRACE_SIM_PASSWORD", "")
    if not sim_user or not sim_password:
        print("錯誤：請先透過環境變數 GRIDTRACE_SIM_USER 與 GRIDTRACE_SIM_PASSWORD 提供 simulator 帳號。", file=sys.stderr)
        return 2

    api_url = (os.environ.get("GRIDTRACE_API_URL") or "").strip() or "http://127.0.0.1:8000"
    mqtt_host = (os.environ.get("MQTT_HOST") or "").strip() or "127.0.0.1"
    mqtt_port = int((os.environ.get("MQTT_PORT") or "").strip() or "1883")
    mqtt_user = os.environ.get("MQTT_USER") or None
    mqtt_password = os.environ.get("MQTT_PASSWORD") or None

    context_payload: dict[str, Any] | None = None
    if args.sync_context:
        simulator_url = (
            (args.simulator_url or os.environ.get("SIMULATOR_API_URL") or "").strip()
            or "http://127.0.0.1:8003"
        )
        context_payload = fetch_simulator_context(simulator_url, args.run_id)

    publisher = MqttQoS1Publisher(
        host=mqtt_host,
        port=mqtt_port,
        username=mqtt_user,
        password=mqtt_password,
    )
    with BackendAuthClient(api_url) as client:
        service = Rain002PublisherService(client, publisher)
        summary = service.run_once(
            username=sim_user,
            password=sim_password,
            bundle=bundle,
            context_payload=context_payload,
            query_after=not args.no_query,
            heartbeat_rounds=args.heartbeat_rounds,
            heartbeat_interval_s=args.heartbeat_interval,
        )
    # 僅輸出非敏感驗收摘要與查詢計數，避免列印完整後端回應本文
    safe_summary: dict[str, object] = {
        "run_id": summary["run_id"],
        "events_published": summary["events_published"],
        "heartbeats_sent": summary["heartbeats_sent"],
        "context_synced": summary["context_synced"],
        "logout_ok": summary["logout_ok"],
        "is_simulated": summary["is_simulated"],
        "query_checked": not args.no_query,
    }
    if not args.no_query:
        incidents = summary.get("incidents")
        if isinstance(incidents, list):
            incidents_count: int | None = len(incidents)
        elif isinstance(incidents, dict) and isinstance(incidents.get("items"), list):
            incidents_count = len(incidents["items"])
        elif isinstance(incidents, dict) and isinstance(incidents.get("incidents"), list):
            incidents_count = len(incidents["incidents"])
        else:
            incidents_count = None
        safe_summary["incidents_count"] = incidents_count

        conn = summary.get("connectivity_summary")
        if isinstance(conn, dict):
            conn_summary: dict[str, Any] = {}
            if isinstance(conn.get("phase"), str):
                conn_summary["phase"] = conn["phase"]
            if isinstance(conn.get("source_down"), bool):
                conn_summary["source_down"] = conn["source_down"]
            raw_counts = conn.get("counts")
            if isinstance(raw_counts, dict):
                conn_summary["counts"] = {
                    str(k): v
                    for k, v in raw_counts.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                }
            for k in (
                "status",
                "online",
                "offline",
                "reporting",
                "missing",
                "total",
                "devices_total",
                "devices_online",
            ):
                v = conn.get(k)
                if v is not None and isinstance(v, (int, float, bool, str)):
                    conn_summary[k] = v
            safe_summary["connectivity_counts"] = conn_summary
        elif isinstance(conn, list):
            safe_summary["connectivity_counts"] = {"items": len(conn)}
        else:
            safe_summary["connectivity_counts"] = None
    print(json.dumps(safe_summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
