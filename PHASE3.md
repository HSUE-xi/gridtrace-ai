# Phase 3｜草稿、復電方案與試算紀錄

以 [RAIN-002](examples/v0.2/README.md) 串接。以下路徑均接在 /api/v1 之後。開發時保留單一 Uvicorn worker，資料庫交易與程序鎖共同保護版本號及重送。執行前先確認是專用本機測試庫，首次啟動自動新增 agent_drafts、trial_results。舊的批次與事件資料表不需更改。

|動作|HTTP|使用方式|
|---|---|---|
|同步快照|PUT /runs/{run_id}/context|轉送模擬器 [agent-context](examples/v0.2/agent-context.json)，只記錄狀態，絕不操作開關|
|提交|POST /runs/{run_id}/incidents/{incident_id}/drafts|[draft](examples/v0.2/draft.json) → 201 [review](examples/v0.2/review.json)，draft_id 由後端產生 UUID|
|歷史|GET /runs/{run_id}/incidents/{incident_id}/drafts|按版本新到舊，limit、offset 分頁，回 items 與 total|
|單版|GET /drafts/{draft_id}|包含完整證據、已通過和被排除的方案。使用後端產生的 ID|
|試算|GET /runs/{run_id}/incidents/{incident_id}/trials/{trial_id}|回批次、事故、state_version 與單個 plan，非集合 trial-result|

## 串接順序

1. 用 [現行規格](CONTRACT.md) 註冊並送兩筆 MQTT 事件，持續送心跳。量測點須在線。批次內有模擬器快照時，請同步開關、禁用設備和最新版本，再提交草稿。這個 PUT 是後端新增的匯入介面，與模擬器的 GET 分開。
2. 草稿必須包含匹配本事故的已確認事件和量測子集、帶時區的查證時間和每個候選方案的獨立試算 ID。來源與事件 ID 合併識別證據。高水位事件達 0.80 m 時須引用，保守排除同格設備。此合成情境在同一事故內持續封鎖，復原請開新事故並更新快照。
3. 採 v1 排序。試算失敗時保留原因，不得附操作或驗證條件。模擬器若回傳通過但零復電、無檢核點的結果，保留該紀錄但不列為可送審方案。沒有合格者請送 recommended_id=null，狀態 NO_FEASIBLE_PLAN。驗證用合成低壓範圍 209～231 V、負載上限 100%。
4. 同事故重送相同 submission_id 及內容回 200 和原版本現況，內容不符回 409。新提交依序編號，取代先前待審版本（SUPERSEDED）。相同試算 ID 只允許重用同一快照的相同結果。新版本為 PENDING_REVIEW 才列入待審。
5. 快照版本前進、開關或封鎖清單變化、來源中斷、依賴量測點 OFFLINE、新高水位告警或批次結束，會讓對應待審版本 EXPIRED。保守地將整批開關變動視為需重新檢查。恢復連線不會復活舊版，請改用新的提交與試算 ID。未同步快照時後端只能依草稿版本和已收到的事件判斷，無法察覺未回報的開關變動。
6. 錯誤使用 FastAPI detail，404 為查無紀錄、409 為狀態或識別碼衝突、422 為欄位、證據或排序不符。範例 error.json 為後續審核介面預留。此版只驗證 Agent 送來的試算資料一致性，不會自行執行潮流計算或驗證上游身分。人員審核與 API 登入請見 [Phase 4](PHASE4.md)，尚未提供開關控制。限本機模擬環境。

## Docker 驗收

在專案根目錄執行。先確認 gtlab03 資源為本專案所有，不要混用 gtlab02 的資料卷。使用 [基礎環境說明](lab/README.md) 所列官方映像。

```powershell
docker build -t gtlab03-core:local -f lab/Dockerfile .
docker compose -p gtlab03 -f lab/compose.yaml -f lab/phase3.yaml up -d --pull never --wait api
docker compose -p gtlab03 -f lab/compose.yaml -f lab/phase3.yaml run --rm --no-deps --pull never -T probe
```

每次 probe 會新增一個獨立批次。首次結果 [P3-f8eab8cea282](lab/PHASE3_RESULTS.md)。
