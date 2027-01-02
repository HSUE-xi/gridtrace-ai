# GridTrace AI｜v0.2 開發基準版

先讀 [團隊技術規格](CONTRACT.md) 與 [Phase 3 串接及測試](PHASE3.md)。[OpenAPI](openapi.json) 包含 Phase 1～4 後端。請使用 [v0.2 範例](examples/v0.2/README.md) 的 RAIN-002 與 [查詢樣本](examples/v0.2/responses.json)。模型、模擬器、Agent 由外部服務提供。[Phase 4 登入與人工審核](PHASE4.md) 已開放，執行指令仍待 Phase 5。舊版 RAIN-001 保留作回歸測試。

## 全隊開發環境

用 Docker 一次啟動資料庫、MQTT、後端、模擬器，以及 model 和 agent 兩個假服務。只供本機開發，不可公開部署。只想單獨跑後端，請看下一節「本機執行」。

### 1. 需要的軟體

- Git
- Docker Desktop，並保持開啟。Compose 需支援 `docker compose up --wait`

不需要另外安裝 Python、PostgreSQL、Mosquitto 或 OpenDSS。電腦的 8000、8001、8002、8003 埠要先空出來。

### 2. 建立 .env

`.env` 存放密碼，每個人各自產生，不可提交或傳給別人。以下指令會依 [.env.example](.env.example) 產生隨機密碼，不會覆蓋已有的 `.env`。請在專案根目錄執行。

Windows PowerShell：

```powershell
if (Test-Path .env) { '.env already exists' } else {
  $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
  $names = @(Get-Content .env.example -Encoding UTF8 | Where-Object { $_ -match '=change-me$' } | ForEach-Object { $_.Split('=')[0] })
  $names + 'SIMULATOR_CONTROL_TOKEN' | ForEach-Object {
    $bytes = New-Object byte[] 32
    $rng.GetBytes($bytes)
    $_ + '=' + [BitConverter]::ToString($bytes).Replace('-', '').ToLower()
  } | Set-Content .env -Encoding ascii
}
```

macOS 或 Linux：

```bash
[ -e .env ] || { grep '=change-me$' .env.example | cut -d= -f1; echo SIMULATOR_CONTROL_TOKEN; } | while read -r name; do echo "$name=$(openssl rand -hex 32)"; done > .env
```

**已經有 `.env` 的人**只要補上開關密鑰 `SIMULATOR_CONTROL_TOKEN`。以下指令只新增這一項，不會改動其他密碼，已經有了就不會重複新增。不要刪掉 `.env` 重新產生，否則密碼會和已建立的資料庫對不上。補完後執行第 3 步。

Windows PowerShell：

```powershell
if (Select-String -Path .env -Pattern '^SIMULATOR_CONTROL_TOKEN=.' -Quiet) { 'SIMULATOR_CONTROL_TOKEN already exists' } else {
  $bytes = New-Object byte[] 32
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  Add-Content .env -Encoding ascii -Value ("`r`nSIMULATOR_CONTROL_TOKEN=" + [BitConverter]::ToString($bytes).Replace('-', '').ToLower())
}
```

macOS 或 Linux：

```bash
grep -q '^SIMULATOR_CONTROL_TOKEN=.' .env || printf '\nSIMULATOR_CONTROL_TOKEN=%s\n' "$(openssl rand -hex 32)" >> .env
```

### 3. 啟動

```powershell
docker compose up -d --build --wait
```

第一次要下載映像檔和套件，會比較久。指令正常結束就表示六個服務都健康。更新程式後，再執行同一行即可。

|服務|從自己電腦連|從其他容器連|說明|
|---|---|---|---|
|backend|http://127.0.0.1:8000/docs|`http://backend:8000`|後端|
|simulator|http://127.0.0.1:8003/docs|`http://simulator:8003`|OpenDSS 模擬器|
|model|http://127.0.0.1:8002/health|`http://model:8002`|**假服務**，不看請求內容，固定回 RAIN-002 範例|
|agent|http://127.0.0.1:8001/health|`http://agent:8001`|**假服務**，只有健康檢查|
|mosquitto|預設不開放，見第 7 節|`mosquitto:1883`|MQTT，必須登入，只有 backend 和 simulator 連得到|
|postgres|不開放|`postgres:5432`|只有 backend 連得到|

### 4. 登入帳號

第一次啟動會建立五個開發帳號，帳號名稱和角色相同，密碼在自己的 `.env`。登入方式與完整權限見 [PHASE4.md](PHASE4.md)。

|帳號|給誰用|密碼變數|
|---|---|---|
|admin|管理帳號的人，不能審核|`LOGIN_ADMIN_PASSWORD`|
|operator|測試核准或退回草稿的人|`LOGIN_OPERATOR_PASSWORD`|
|viewer|只需要查詢資料的人，例如前端|`LOGIN_VIEWER_PASSWORD`|
|agent|Agent 服務，提交草稿|`LOGIN_AGENT_PASSWORD`|
|simulator|模擬器，註冊設備和同步快照|`LOGIN_SIMULATOR_PASSWORD`|

MQTT 帳號和登入帳號是分開的，只有 `backend` 和 `simulator` 兩個，密碼是 `MQTT_BACKEND_PASSWORD` 和 `MQTT_SIMULATOR_PASSWORD`。

操作模擬開關（`POST /switches/{id}/operate`、`/api/v1/commands`、`/api/v1/queries`）要另外帶 `Authorization: Bearer <SIMULATOR_CONTROL_TOKEN>`。這個密鑰只給 backend 和 simulator，**不可給 agent 或 model**。後端目前只收到密鑰，還沒有使用它。

### 5. 送一批測試資料

```powershell
docker compose exec simulator python scripts/run_rain002_publisher.py --run-id DEV-001
```

它會登入、註冊設備、送兩筆事件和一筆心跳。每次都要換新的 `--run-id`。心跳停止約 15 秒後，設備狀態會變成 UNKNOWN，這是正常的。要持續在線，可加上 `--heartbeat-rounds 60`。

### 6. 看狀態和紀錄

```powershell
docker compose ps -a
docker compose logs -f backend
```

`-f` 會持續顯示，按 `Ctrl+C` 離開。把 `backend` 換成其他服務名稱，就能看該服務的紀錄。

### 7. 從自己的電腦連 MQTT（除錯用）

平常不需要。要用電腦上的 MQTT 工具，或在 Docker 外執行模擬器時，才開放 `127.0.0.1:1883`：

```powershell
docker compose -f compose.yaml -f compose.debug.yaml up -d --wait
```

連線要用 MQTT 帳號 `backend` 或 `simulator`，密碼在自己的 `.env`。[CONTRACT.md](CONTRACT.md)「本機三步驗收」的 `mosquitto_pub` 指令也要先開啟這個模式，並加上帳號密碼。

用完切回預設，1883 就會關閉：

```powershell
docker compose up -d --wait
```

兩次切換都會重建 mosquitto，後端會自動重新連線，資料會保留。

### 8. 停止

```powershell
docker compose stop
```

事件和帳號都會保留，下次用第 3 步的指令啟動。**不要執行 `docker compose down -v`**，它會刪除資料庫。

### 9. 把假服務換成真的

以 model 為例，agent 做法相同，埠是 8001：

1. 準備自己的 Dockerfile，程式要監聽 `0.0.0.0:8002`，並提供 `GET /health`。
2. 在 [compose.yaml](compose.yaml) 的 `model` 區塊，把 `build` 改成自己的 Dockerfile，並刪除 `command`。映像檔裡沒有 Python 的話，`healthcheck` 也要改。
3. 服務名稱、埠和 `networks: [app]` 保持不變，其他服務就不用跟著改。需要的金鑰放 `.env`，並在 `.env.example` 補上變數名稱。
4. 執行 `docker compose up -d --build --wait`，確認六個服務都健康。

兩個假服務都換掉後，就可以刪除 `deploy/mocks/`。

### 已知限制

- **改密碼：** 資料庫和登入帳號建立後，只改 `.env` 不會更新它們的密碼，反而會讓後端連不上資料庫。MQTT 密碼則會在重新執行第 3 步後生效。
- **模擬器狀態：** 開關狀態只存在記憶體，重啟或重建後歸零。模擬器當掉時不會自動重啟，請先用 `docker compose logs simulator` 留下紀錄，再執行第 3 步。
- **後端寫入失敗：** 後端會中斷 MQTT 並變成 unhealthy，但不會自動重啟。排除原因後執行 `docker compose restart backend`。
- **除錯模式會降低隔離：** 預設情況下 agent 和 model 連不到 mosquitto。用第 7 節開放 1883 期間，它們用 IP 或經由主機就碰得到，只靠帳密擋住。用完請切回預設，也不要把 MQTT 密碼交給 agent 或 model。
- **重送測試：** `examples/v0.2/event.json` 的事件編號固定，資料又會保留，所以只有第一次送會增加一筆，之後都不會增加。

## 本機執行

Windows PowerShell，在此目錄使用 Python 3.12。已經有 .venv 時可略過建立環境與安裝步驟。
首次使用空白開發庫時，安裝依賴後先執行 `.\.venv\Scripts\python.exe auth.py` 建立第一位應用管理員，再啟動服務。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1
```

開啟 http://127.0.0.1:8000/docs 。預設 SQLite，首次啟動在本目錄新建 gridtrace.db。要測 PostgreSQL，請先準備全新專用測試庫，透過受保護的環境變數 DATABASE_URL 指向 postgresql+psycopg 驅動。啟動時自動建立缺少的表，不負責升級舊表。請勿連到既有業務資料庫。

預設 MQTT 關閉。啟動前設 MQTT_PORT 為本機 Broker 連接埠，按需透過環境提供 MQTT_USER、MQTT_PASSWORD。GET /health 的 mqtt 為 null 表示未啟用。僅限本機單程序、單一接收端，請勿公開部署。登入和核准只適用本機模擬，尚未實作執行指令。入庫失敗時中止接收且不確認該訊息，修復後需重啟，重送依賴 Broker 保留工作階段。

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
