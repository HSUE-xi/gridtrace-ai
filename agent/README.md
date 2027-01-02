# GridTrace Agent（v0.2）

本目錄提供 GridTrace Agent 服務入口（`agent.app:app`，預設埠 `8001`）、三組受限內網 HTTP 適配器（`backend`、`simulator`、`model`）及唯讀整合探測工具（`python -B -m agent.probe`）。Agent 不直連資料庫或 MQTT，不核准且不下達任何設備控制指令。

## Compose 建置與啟動

- **Build context**：`./agent`（Dockerfile 位於 `agent/Dockerfile`，基底映像與平台共用 `python:3.12-slim-bookworm`，以非 root `USER 10001` 執行，僅白名單複製產品 `.py` 與 `requirements.txt`）。
- **移除假 `command:`**：Compose 服務設定請勿覆寫佔位／假 `command:`，直接使用 Dockerfile 預設啟動命令：
  `python -B -m uvicorn agent.app:app --host 0.0.0.0 --port 8001`
- **網路與環境**：容器僅掛載 `app` 內網；映像內建 `GRIDTRACE_NETWORK_MODE=compose`，限定連線 `http://backend:8000`、`http://simulator:8003`、`http://model:8002`，禁止代理、重導向與任意遠端位址。
- **探活端點**：僅暴露 `GET /health`（無依賴即回 `200`，`downstream_checked: false`，不洩漏環境密鑰，不提供控制或公開提交端點）。

## 容器內唯讀整合探測（`agent.probe`）

於執行中的 Agent 容器透過**非互動 `stdin` 管線**單行傳入專用 Agent 密碼（程式會直接拒絕互動 TTY，禁止把明文密碼寫入命令參數、shell 歷史或環境檔）：

```sh
# 互動殼層安全範例（不回顯、不落入 shell 歷史，送完立即清除變數）
stty -echo; printf 'Agent 密碼：' >&2; IFS= read -r pw; stty echo; printf '\n' >&2
printf '%s\n' "$pw" | docker compose exec -T agent python -B -m agent.probe --username agent --run-id RAIN-002 --incident-id INC-02
unset pw
```

> 禁止使用 `echo '<密碼>' | ...` 或將密碼放入命令參數／`.env`；`agent.probe` 若偵測到 `stdin` 為互動 TTY 會直接以退出碼 `2` 拒絕。

- **標準輸入**：單行密碼（換行結束）；程式會登入 `backend`、查驗事故與設備、讀 `simulator` context 與波形、呼叫 `model` 並核對 `run_id`/`incident_id`/`source_id`/`event_id`/`waveform_ref`，完成後自動登出並輸出去敏 JSON 摘要。
- **退出碼**：`0` 通過、`2` 輸入／密碼／TTY 錯誤、`3` 後端失敗或資料不一致、`4` 模擬器／波形失敗、`5` 模型失敗。

## 限制與邊界

1. `agent.probe` 為**唯讀檢查**，不產生或提交草稿、不核准、不下達任何開關指令，也不依賴 `examples/`。
2. 平台現階段 `model`／`simulator` 若為固定 `RAIN-002` mock，摘要會標註 `is_mock: true`，僅供契約與連線探測，不得視為正式模型或跨組全流程驗收。
3. 標準 `RAIN-002` 僅註冊 5 台設備（不含自訂 S2 邊界開關 `SW-04`），探測會明確標示 `SW-04` 註冊不一致限制，絕不補造設備。
