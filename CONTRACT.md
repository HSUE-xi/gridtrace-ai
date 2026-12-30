# GridTrace AI｜平行開發介面草案 v0.1

適用於九宮格豪雨模擬。以下皆為合成資料與暫定介面，僅限本機模擬。隊友可先從 examples 複製同一輪資料。Phase 1、2 是本次實作範圍，之後的介面只供製作假服務。

## 各組先做什麼

|負責範圍|可以先做|需要回覆的問題|
|---|---|---|
|模擬與試算|用 register、event、heartbeat 三份 JSON 寫發送端，先模擬 B2 低電壓|能產生跨批次唯一事件 ID、事故 ID 和遞增心跳序號嗎？可提供開關狀態、試算編號、驗證條件與指令結果查詢嗎？|
|平台與 Agent|提供本機 MQTT，依 draft.json 製作提交假資料|確認 Broker 位址、持久工作階段、各服務主題權限與容器內 API 位址。Agent 能一次交付多方案和查證依據嗎？|
|模型|以來源和事件 ID 關聯波形，先回傳原因類別和信心分數|波形參照要用哪種識別碼？請確認取樣率、通道、單位、類別與未知原因表示法。|
|前端|依查詢格式做事故清單、九宮格與設備狀態。把核准、執行做成兩個動作|確認位置 A1～C3、同格多設備、五種狀態與輪詢間隔是否可用。|
|後端|提供事件去重、設備快照、狀態查詢、測試資料與介面文件|收到回覆後集中調整欄位與測試，破壞相容性時升版。|

## Phase 1、2 串接順序

HTTP 基底 http://127.0.0.1:8000/api/v1 。JSON UTF-8，識別碼區分大小寫，限英數、底線、連字號與點，最長 80 字。時間帶時區，回傳 UTC。MQTT 3.1.1，QoS 1，retain=false。請勿在訊息中放密碼、憑證或含權杖的網址。

1. POST /runs/RAIN-001/devices 傳 [register.json](examples/register.json)。一次註冊批次和完整設備，成功即 running。每輪一個模擬來源，換輪時換 run_id 和 event_id。設備位置與 ID 分開，switch 不列入量測點，meter、water 需回報。相同清單重送 200，變更回 409。格式錯誤 422，資源不存在 404。
2. 發送 [event.json](examples/event.json) 至 gridtrace/v1/simulator/events。來源及事件 ID 合併識別，重送內容不變。事故以 run_id 和 incident_id 歸組，可省略 incident_id。未註冊者先存為待核對。量測鍵 voltage_v、current_a、water_m 分別為伏特、安培、公尺。waveform_ref 為選填的不透明識別碼，後端不下載。嚴重度 LOW、MEDIUM、HIGH、CRITICAL。
3. 每 5 秒發 [heartbeat.json](examples/heartbeat.json) 至 gridtrace/v1/simulator/heartbeat。間隔由註冊指定。sequence 在同批次持續遞增，重送或較舊序號忽略。每次列出所有量測點，reporting=false 或缺席不更新該點。以接收時間計時，首次有效回報前 PENDING，正常 ONLINE，漏 2 次 DELAYED，漏 3 次 OFFLINE。來源整批漏 3 次優先顯示 UNKNOWN，只記一筆來源中斷。最後量測與回報時間分開顯示。
4. POST /runs/RAIN-001/pause、/resume、/end（均接在批次 ID 後，空 body）。暫停凍結計時，恢復沿用序號，結束凍結快照。重播請建立新批次。
5. GET /events?run_id=RAIN-001&device_id=MT-01、/events/{id}、/incidents、/runs、/runs/{run_id}/incidents/{incident_id} 及其 /events。事件清單另支援 incident_id、event_type、severity、start、end、order=asc|desc。清單回傳 {"items":[],"total":0}，limit 預設 100、上限 1000，offset 從 0 起。單筆 id 是後端 UUID。
6. GET /runs/{run_id}/ 後接 devices、devices/{device_id}、locations、device-status、connectivity-logs、connectivity-summary。前端暫以 2 秒輪詢，先使用完整快照。狀態只表示通訊品質，不能用來推斷設備是否帶電。

## Phase 3～7 預留規格，尚未開放

- **3 草稿**　預計 POST /runs/{run_id}/incidents/{incident_id}/drafts，見 [draft.json](examples/draft.json)。Agent 一次提交多方案及試算編號、結果、查證時間、量測摘要、來源事件、排序版本。submission_id 防重送，保留歷次版本。僅最新版能送審。依賴的開關改變或關鍵量測失聯即過期，必須重算。範例省略實際驗證門檻，不能直接執行。
- **4 審核**　伺服器端個人工作階段。檢視者唯讀，管理員管帳號，只有值班員能審核。服務身分不可核准。POST /drafts/{id}/decisions 帶 version、decision、plan_id、reason。非推薦方案與退回必填原因，只能選有效且試算通過的方案。同版本僅第一筆有效決定生效，競爭失敗回 409 和最新狀態。退回須交新版。
- **5 模擬執行**　核准只進待命。值班員另 POST /decisions/{id}/execute。重新驗證批次、版本、設備與授權後逐步送出。預留 gridtrace/v1/simulator/commands、replies、queries 三個主題。每步含 run_id、execution_id、command_id、step、device_id、target。模擬器按 command_id 去重。逾時暫停並查原 ID，仍未知交人工。所有步驟成功後，另讀新開關狀態和電壓比對方案條件才成功。
- **6 恢復與稽核**　重啟後核對指令和設備，再由值班員按繼續。GET /changes?after=更新序號 增量輪詢。記錄登入、權限變動、審核、執行、結果與拒絕原因，含操作者、時間、版本和狀態轉換。紀錄不可經 API 改刪。管理員看全站，值班員看事故，檢視者看去敏摘要。資料庫異常時停止核准與執行，告警未入庫不確認，測試持久工作階段與佇列上限。
- **7 驗收**　固定合成模擬器與 Agent 走實際 API、MQTT，替換隊友服務後重跑。每秒 10 筆持續 60 秒，核對 600 筆內容並記錄入庫與查詢延遲。豪雨情境連跑 10 輪，核准與執行分離、無重複操作效果。輸出測試報告、事件核對、延遲統計和去敏時間線。
