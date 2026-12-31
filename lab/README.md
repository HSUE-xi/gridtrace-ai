# GridTrace AI 獨立整合環境

Phase 4 請改用 [gtlab04 專用指令](../PHASE4.md)，以下為先前階段的測試。新版 Docker 映像會在空白測試庫建立合成身分，另使用 testusers 專用憑證卷。

從 gridtrace-ai 目錄執行，固定使用 Docker Desktop 的 desktop-linux 和 Compose 專案 gtlab02。只在確認該名稱和資料卷屬於這個測試環境後重用。未對主機發布連接埠。

## 首次啟動

請先確認 gtlab02 專案名稱、同名前綴的資料卷及 gtlab02-core:local 映像標籤沒有被其他專案使用。以下指令會下載官方映像並建立本機測試環境。

```powershell
docker pull postgres:16-bookworm
docker pull eclipse-mosquitto:2
docker build -t gtlab02-core:local -f lab/Dockerfile .
docker compose -p gtlab02 -f lab/compose.yaml up -d --pull never --wait api
```

## 檢查服務與重跑測試

可對照[首次測試報告](RESULTS.md)。健康檢查預期顯示 database 為 ok、mqtt 為 true。

```powershell
docker compose -p gtlab02 -f lab/compose.yaml ps -a
docker compose -p gtlab02 -f lab/compose.yaml exec -T api python -B -c "import httpx; print(httpx.get('http://127.0.0.1:8000/health').json())"
docker compose -p gtlab02 -f lab/compose.yaml run --rm --no-deps --pull never -T probe
```

最後一行新增兩輪測試，不會清空既有資料。每次預期 700 筆不同事件、30 次重送、1 筆衝突、2 筆錯誤與中斷恢復各 1 筆。以實際 MQTT QoS 1 傳送，HTTP 查回後比對內容。來源中斷用暫停合成心跳測試，沒有關掉 Broker。負載模式以每 100 ms 一筆為目標，逐筆查詢可見性，延遲含 MQTT、資料庫、HTTP 及輪詢等待，並非純 SQL 耗時。

## 僅停止或重新啟動本環境

```powershell
docker compose -p gtlab02 -f lab/compose.yaml stop api broker db
docker compose -p gtlab02 -f lab/compose.yaml up -d --pull never --wait api
```

如需重建後端映像，從專案根目錄執行 docker build -t gtlab02-core:local -f lab/Dockerfile . 後再執行上面的 up。預先備妥 python:3.12-bookworm、postgres:16-bookworm、eclipse-mosquitto:2。沒有掛載主機上的資料庫。專案網路為 internal，FastAPI 與 Mosquitto 共用網路命名空間，只監聽其中的 loopback。使用 compose exec 查詢，主機瀏覽器無法直接連入。

dbseed 與 mqttseed 為一次性初始化服務，Exited (0) 為正常。gtlab02_pgdata 存資料庫，gtlab02_messages 存 Broker 工作階段，另三個 keys 資料卷存隨機產生的測試憑證，不要匯出或提交。測試應用帳號僅管理 gt_app schema。Broker 啟用帳密及主題權限。此環境限單機受信任開發，probe 與服務使用專案內部憑證卷。請保留成套資料卷，不要在其中放真實資料。
