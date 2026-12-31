# GridTrace AI｜v0.2 開發基準版

各組可直接依本版平行開發。所有例子只用於本機合成電網，不連接真實設備。版本 v0.2 是協作文件版號。後端仍為 v0.1，沿用 HTTP /api/v1、MQTT v1、schema_version "1.0"。舊版 RAIN-001 測試仍有效，請勿混用兩輪 ID。

**實作範圍**　Phase 1、2 及 [Phase 3 後端](PHASE3.md) 已實作，詳見 [OpenAPI](openapi.json) 與 [環境說明](README.md)。[Phase 4](PHASE4.md) 已實作登入與決定。Phase 5～7 仍以範例對接。文件沒有授權操作任何實際電網。

## 先跑同一輪 RAIN-002

[按角色取用全部範例](examples/v0.2/README.md) · [前端查詢快照](examples/v0.2/responses.json)

|角色|第一個交付|驗收點|
|---|---|---|
|平台與 Agent|依 platform 設定測試環境，串起 context、model、trial、draft|同一事故得到兩個方案，排除 P2 並說明理由|
|模擬與試算|註冊 5 台設備，發兩筆告警與週期心跳，實作試算假回覆|B2 低電壓與 B3 水位異常都歸 INC-02，兩個量測點在線|
|模型|讀 model-request，回 model-result|回傳原始來源和事件 ID，低信心顯示 UNKNOWN|
|前端|先讀 responses、review、approved、changes|B3 有開關和水位計，核准後顯示待命，另按執行|
|後端|維護格式、收件、查詢與測試|執行 python -m pytest -q，快照與跨組引用均通過|

### 本機三步驗收

1. 依 README 啟動後端。本機 Broker 需先由平台組啟動，並在啟動後端前設定 MQTT_PORT=1883。GET /health 的 mqtt 為 true 才送 MQTT。未啟動 Broker 也能用 responses.json 或測試驗收。
2. 在專案根目錄用 PowerShell 執行下列命令。發送端需另備 Mosquitto 用戶端，依團隊環境提供授權，不把憑證寫進命令或檔案。首次心跳後 10 秒內查詢，持續展示須依下節更新心跳。
3. 預期兩筆事件、同一事故、兩個 ONLINE。重新播放相同事件不加筆數。全新展示輪次請換 run_id、所有 event_id 及下游引用。

```powershell
$api = 'http://127.0.0.1:8000/api/v1'
$dir = 'examples/v0.2'
# 先依 PHASE4.md 登記 simulator 帳號，以下在 PowerShell 7 執行
$identity = Get-Credential -Message 'GridTrace simulator'
$login = @{ username = $identity.UserName; password = $identity.GetNetworkCredential().Password } | ConvertTo-Json
$session = Invoke-RestMethod -Method Post -Uri "$api/auth/login" -ContentType 'application/json' -Body $login
$login = $null
$simHeaders = @{ Authorization = "Bearer $($session.access_token)" }
Invoke-RestMethod -Headers $simHeaders -Method Post -Uri "$api/runs/RAIN-002/devices" -ContentType 'application/json' -InFile "$dir/register.json"
mosquitto_pub -h 127.0.0.1 -p 1883 -q 1 -t gridtrace/v1/simulator/events -f "$dir/event.json"
mosquitto_pub -h 127.0.0.1 -p 1883 -q 1 -t gridtrace/v1/simulator/events -f "$dir/water.json"
mosquitto_pub -h 127.0.0.1 -p 1883 -q 1 -t gridtrace/v1/simulator/heartbeat -f "$dir/heartbeat.json"
Invoke-RestMethod -Headers $simHeaders -Uri "$api/incidents?run_id=RAIN-002"
Invoke-RestMethod -Headers $simHeaders -Uri "$api/runs/RAIN-002/connectivity-summary"
Invoke-RestMethod -Method Post -Headers $simHeaders -Uri "$api/auth/logout"
$session = $simHeaders = $identity = $null
```

## 平台組｜連線和資料規則

|服務名|預設連接埠|責任與限制|
|---|---:|---|
|backend|8000|本機 http://127.0.0.1:8000/api/v1，單一 worker。容器目標 http://backend:8000/api/v1|
|postgres|5432|專案專用測試庫 gridtrace，僅後端連線。現有程式無 DATABASE_URL 時用 SQLite|
|mosquitto|1883|MQTT 3.1.1，QoS 1，retain=false，僅限隔離本機網路|
|agent / model / simulator|8001 / 8002 / 8003|模擬服務內網通訊，HTTP 路徑均以 /api/v1 起算|
|frontend|5173|本機同源代理 /api 到 backend，輪詢每 2 秒|

容器是目標部署方式。目前 receiver.py 的 Broker 固定 127.0.0.1，MQTT_PORT 未設時關閉；獨立容器串接前需支援主機名 mosquitto。現有 MQTT_USER、MQTT_PASSWORD 由執行環境供應。禁止提交憑證。第一版只在本機開發，未完成驗證與權限控管前不公開服務。

- MQTT 主題前綴 gridtrace/v1/simulator/。模擬器發 events、heartbeat，後端訂閱。預留模擬器發 replies，後端發 commands、queries，對端各自訂閱。其餘服務不直接存取 MQTT。以獨立帳號與最低權限設定 ACL。
- 後端單一 client_id 為 gridtrace-core-v1，clean_session=false。平台組啟用持久化，離線佇列初值每用戶端 2000 筆，達 80% 告警。寫入完成才確認，異常中斷後修復並重啟，超限需按來源清單核對補送。
- JSON UTF-8，單筆 MQTT 最多 262144 bytes。時間 RFC 3339 帶時區，輸出 UTC。ID 為 1～80 個英數字、底線、連字號或點，區分大小寫。避免單獨使用 . 或 .. 作路徑。輸入只用已定義鍵，數值需有限。假服務範例各鍵預設必填，null 表示該值不適用。已實作格式以 Schema 為準。
- HTTP 查詢逾時 5 秒，可退避重試兩次。寫入不得盲目重試。相同防重鍵與內容回原結果，鍵同內容不同回 409。清單回 items、total，limit 預設 100、上限 1000，offset 從 0 開始。

## Phase 1、2｜已實作

- POST /runs/{run_id}/devices 接 [註冊](examples/v0.2/register.json)。模擬器產生批次，一次登記 1～1000 台，成功即 running。位置 A1～C3 可共用，設備 ID 批次內唯一。switch、meter、water 分別代表開關、電表、水位計。清單重排可重送，內容改變須新批次。POST /runs/{run_id}/{action} 空 body，pause 暫停計時，resume 延續序號，end 結束。停止時發送端也應停止送件，事件接收器目前不阻擋遲到事件。
- events 收 [低電壓](examples/v0.2/event.json) 和 [高水位](examples/v0.2/water.json)。每個來源跨批次唯一 event_id，重送沿用原值。相同來源和事件 ID 內容衝突時保留原件並另存衝突，格式錯誤只記原因、長度與時間。run_id 必填，incident_id 可空，以兩者歸組。待核對設備先保存，註冊後按來源與設備補對。device_verified 不等於操作授權。
- severity 用 LOW、MEDIUM、HIGH、CRITICAL。event_type 優先 UNDERVOLTAGE、HIGH_WATER、OVERCURRENT、SWITCH_FAULT。measurements 可省略，voltage_v、current_a 為有效值 V、A，water_m 為公尺。waveform_ref 只傳識別碼，禁止網址。無波形填 null。
- heartbeat 收[整批心跳](examples/v0.2/heartbeat.json)。interval_seconds 預設 5，接受 1～3600。每次更新 sent_at，sequence 每批從 1 遞增，舊序號忽略。meter、water 每次列出，缺席或 reporting=false 不更新。首次有效回報前 PENDING，之後 ONLINE，漏 2 次 DELAYED，漏 3 次 OFFLINE。整批漏 3 次則全為 UNKNOWN，記一筆來源中斷。由後端接收時間判斷，保留最後量測與時間。連線狀態不表示帶電。
- GET /events 可依 run_id、device_id、incident_id、event_type、severity、start、end、order=asc|desc 篩選，/events/{id} 用後端 UUID。GET /incidents 可依 run_id、device_id 查詢。GET /runs，及 /runs/{run_id}/ 下的 devices、devices/{device_id}、locations、device-status、connectivity-summary、connectivity-logs、incidents/{incident_id}、incidents/{incident_id}/events。
- 現行 HTTP 回 200，找不到單筆 404，清單衝突或非法批次切換 409，輸入不符 422，錯誤讀 detail。現行 Schema 見 [註冊](examples/Registration.schema.json)、[事件](examples/Event.schema.json)、[心跳](examples/Heartbeat.schema.json)。

## Phase 3｜模型、試算及 Agent 草稿管理

第 5 項提交及管理已在後端實作。第 1～4 項的上游服務可先依 [範例索引](examples/v0.2/README.md) 回固定內容。預設單次 HTTP 請求逾時 5 秒，缺少關鍵資料不得產生可執行方案。

1. 模擬器透過 GET /runs/{run_id}/waveforms/{waveform_ref} 提供 model-request。Agent 轉交模型 POST /predict，回 model-result。測試訊號為 60 Hz、960 Hz 取樣，兩個等長的瞬時值陣列 voltage_v、current_a，時間遞增，16 點一週期，首版以單週期測串接。非訓練資料規格。找不到波形或模型逾時記 UNKNOWN，不捏造機率。
2. 模型回 TREE、ANIMAL、NORMAL 機率，總和 1（誤差不超過 0.000001），confidence 取最大值。低於 0.60 或同分則 UNKNOWN。缺波形跳過模型。淹水由獨立情境規則判斷。
3. Agent 從模擬器 GET /runs/{run_id}/context 取 agent-context。雨量 mm/h、線路餘裕 kW。此合成案例水位達 0.80 m 即排除 B3 的 SW-03。試算 POST /trials 傳 trial-request，回 trial-result。以 run_id + request_id 防重。state_version 代表模擬電網快照，試算不可改動目前狀態。
4. 分別檢查連通性、容量，再做潮流驗證。示例以 220 V 的 95%～105%、負載不超過 100% 作合成驗收值，僅適用此模擬。未通過者仍列原因，steps 空、check 為 null。固定排序 v1 只比較合格者，優先 critical_sites 多、restored_users 多、步驟少、plan_id 字典序小。無合格方案時 recommended_id 為 null，禁止核准。
5. Agent POST /runs/{run_id}/incidents/{incident_id}/drafts 至後端。提交 draft，回 201 review。比對路徑、證據、試算 ID、結果和排序。相同事故內 submission_id 防重，版本由後端遞增，舊版保留但不可審核。關鍵點失聯、依賴開關改變或快照已被取代時，受影響草稿標 EXPIRED，重算後再送。Agent 只有查詢和提交權。

## Phase 4、5｜人工審核已開放，模擬執行預留

- 個人帳號採伺服器工作階段。GET /drafts/{id} 取 review。檢視者唯讀，管理員管帳號但無核准權，只有值班員能決定及執行。Agent 和模擬器用獨立服務身分，不能核准。
- POST /drafts/{id}/decisions 傳 decision 或 return。只允許最新、有效且通過試算的方案。非推薦與退回必填理由。退回後狀態 RETURNED，Agent 須交新版。以交易保證同版第一個有效決定生效，競爭者回 409 及最新狀態。核准回 approved，狀態 STANDBY，**此時不得送指令**。
- 值班員另按執行，POST /decisions/{id}/execute 傳 execute，以決定 ID 和 request_id 去重，每筆決定只建立一個任務。再次檢查權限、批次 running、設備已確認、關鍵量測在線、快照與方案版本。通過回 202 和 execution_id、status=RUNNING。缺身分 401，權限不足 403，失效 409（見 error），格式 422，服務不可用 503。
- 後端先持久化每一步再送 commands，模擬器在 replies 回覆，step 從 1 開始，target 僅 OPEN 或 CLOSED。command_id 全域唯一，重複指令回已存結果，不重做。核對 run_id、execution_id、command_id、step、設備和實際狀態，SUCCEEDED 且 actual 符合才送下一步。FAILED 停止，保留已完成步驟，不自動回滾。
- 5 秒未回覆時先暫停，送 queries 查同一 ID，回 replies。再等 5 秒仍未知或回 UNKNOWN 就轉 NEEDS_REVIEW，不重發操作。重啟先核對原指令和最新狀態，符合才允許值班員按繼續。意外狀態變動須重新試算。
- 最後從模擬器 GET /runs/{run_id}/executions/{execution_id}/verification 讀取全新快照，observed_at 須晚於最後一步完成時間。開關和電壓均符合 check 才能標 SUCCEEDED。資料缺失或不符轉 NEEDS_REVIEW，不能以單一回覆宣告復電。

## Phase 6、7｜恢復、稽核與驗收

前端目前每 2 秒輪詢完整快照。後續 GET /changes?after=40 回 changes，依 seq 遞增，只取大於游標的項目，處理完成保存 next_after。has_more 為 true 時立即補頁，游標過期回 410 並重拉快照。不同權限可見序號可能不連續。

登入、權限修改、審核、執行、結果和拒絕原因留不可經 API 改刪的紀錄，包含操作者、時間、版本及狀態變化。管理員看全站，值班員看相關事故，檢視者只看去敏摘要。資料庫異常時停止核准與執行。

|驗收層級|通過條件|
|---|---|
|本機契約測試|100 筆亂序加 30 次重送，核對內容、衝突與錯誤。新範例比對 API 回應，忽略隨機 UUID。跨組 ID、時序、步驟及模擬驗證值一致|
|平台整合，待測|實際 PostgreSQL、Mosquitto 和服務帳號。每秒 10 筆持續 60 秒，600 筆逐筆核對，記錄入庫和查詢延遲。測中斷、重連及佇列上限|
|全流程，待測|10 輪不同批次的豪雨，從事件到人工核准、另按執行、最終驗證。不得重複操作。另測退回、舊版本、無權限、逾時及重啟。保留測試報告、核對結果、延遲統計與去敏時間線|

## 變更方式

隊友可直接採用上述預設。需要變更時提供受影響服務、舊欄位、新 JSON 範例和原因。後端先核對相容性，再同步更新文件、範例與測試。已實作接收器拒絕額外欄位，新增欄位也要先協調。破壞性變更另開訊息版本，不原地改寫舊格式。
