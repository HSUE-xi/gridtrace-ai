# GridTrace AI 後端｜v0.1

先讀 [平行開發草案](CONTRACT.md)。[HTTP 請求規格](openapi.json) 可匯入 API 工具。前端可直接讀取[查詢回應樣本](examples/responses.json)。模擬器可對照 [設備註冊](examples/Registration.schema.json)、[告警](examples/Event.schema.json)、[心跳](examples/Heartbeat.schema.json) 的 JSON Schema。examples/draft.json 僅供 Phase 3 討論。

## 本機執行

Windows PowerShell，在此目錄使用 Python 3.12。已經有 .venv 時可略過建立環境與安裝步驟。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1
```

開啟 http://127.0.0.1:8000/docs 。預設 SQLite，首次啟動在本目錄新建 gridtrace.db。要測 PostgreSQL，請先準備全新專用測試庫，透過受保護的環境變數 DATABASE_URL 指向 postgresql+psycopg 驅動。啟動時自動建立缺少的表，不負責升級舊表。請勿連到既有業務資料庫。

預設 MQTT 關閉。啟動前設 MQTT_PORT 為本機 Broker 連接埠，按需透過環境提供 MQTT_USER、MQTT_PASSWORD。GET /health 的 mqtt 為 null 表示未啟用。僅限本機單程序、單一接收端，請勿公開部署。未實作帳號、操作核准或模擬指令。入庫失敗時中止接收且不確認該訊息，修復後需重啟，重送依賴 Broker 保留工作階段。

## 驗收

```powershell
.\.venv\Scripts\python.exe -m pytest -q --junitxml=reports/tests.xml
$env:LOAD_TEST='1'
.\.venv\Scripts\python.exe -m pytest test_wire.py -qs --junitxml=reports/load.xml
```

測試使用臨時 SQLite，網路測試僅綁定 127.0.0.1 隨機埠。test_wire.py 用精簡 MQTT 測試端發送 QoS 1 封包給 Paho，等待提交後的 PUBACK，並經 Uvicorn 查詢。沒有測 Broker 的發佈轉送、持久佇列、斷線補送或 PostgreSQL。首輪 600 筆合成事件逐筆核對 ID 與電流，耗時 59.94 秒，平均發送至確認 7.20 ms，平均 HTTP 抽查 3.17 ms。這組數字只代表本機測試。

## 暫定設計

- 單批次一個來源，設備清單及連線狀態存 JSON 快照。事故從事件歸組讀取。連線日誌、接收錯誤與衝突獨立存表。事件的 device_verified 僅表示清單匹配，不能當成執行授權。
- models.py 集中收件格式，state.py 管時間與狀態，storage.py 處理交易，receiver.py 管 MQTT，main.py 是 HTTP 入口。export_contract.py 僅在輸出檔不存在時建立檔案。
- 暫定只接受三種設備。失聯判斷以後端收到有效心跳的時間為準。尚未有首次有效回報時保持 PENDING。已知限制包括時鐘偏移、延遲舊封包、批次結束後遲到的事件與大批量並行寫入，整合前需跟模擬器確認。
