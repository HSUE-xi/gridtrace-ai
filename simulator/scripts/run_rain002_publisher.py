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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.mqtt_publisher import (
    BackendAuthClient,
    MqttQoS1Publisher,
    Rain002PublisherService,
    build_rain002_bundle,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="GridTrace AI RAIN-002 模擬器發送端")
    parser.add_argument("--dry-run", action="store_true", help="僅輸出將送出之 JSON payload，不連線")
    parser.add_argument("--run-id", default="RAIN-002", help="批次識別碼（預設 RAIN-002）")
    parser.add_argument("--no-query", action="store_true", help="發送後不查詢 incidents / connectivity")
    parser.add_argument("--heartbeat-rounds", type=int, default=1, help="連續發送心跳次數（預設 1）")
    parser.add_argument("--heartbeat-interval", type=float, default=5.0, help="心跳間隔秒數（預設 5.0）")
    args = parser.parse_args()

    bundle = build_rain002_bundle(run_id=args.run_id)
    if args.dry_run:
        print(json.dumps(bundle, ensure_ascii=False, indent=2))
        return 0

    sim_user = os.environ.get("GRIDTRACE_SIM_USER", "")
    sim_password = os.environ.get("GRIDTRACE_SIM_PASSWORD", "")
    if not sim_user or not sim_password:
        print("錯誤：請先透過環境變數 GRIDTRACE_SIM_USER 與 GRIDTRACE_SIM_PASSWORD 提供 simulator 帳號。", file=sys.stderr)
        return 2

    api_url = os.environ.get("GRIDTRACE_API_URL", "http://127.0.0.1:8000")
    mqtt_host = os.environ.get("MQTT_HOST", "127.0.0.1")
    mqtt_port = int(os.environ.get("MQTT_PORT", "1883"))
    mqtt_user = os.environ.get("MQTT_USER") or None
    mqtt_password = os.environ.get("MQTT_PASSWORD") or None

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
            query_after=not args.no_query,
            heartbeat_rounds=args.heartbeat_rounds,
            heartbeat_interval_s=args.heartbeat_interval,
        )
    # 僅輸出驗收摘要欄位，避免列印完整後端回應本文
    safe_summary = {
        "run_id": summary["run_id"],
        "events_published": summary["events_published"],
        "heartbeats_sent": summary["heartbeats_sent"],
        "context_synced": summary["context_synced"],
        "logout_ok": summary["logout_ok"],
        "is_simulated": summary["is_simulated"],
        "query_checked": not args.no_query,
    }
    print(json.dumps(safe_summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
