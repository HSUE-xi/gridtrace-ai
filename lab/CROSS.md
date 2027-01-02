# 跨模組測試操作

[首次結果](CROSS_RESULTS.md) · [Compose 測試覆蓋](cross.yaml)

從 gridtrace-ai 根目錄執行。限 Docker Desktop Linux 的獨立本機測試。已有 gtcross 服務時，只跑下列命令。每次新增兩個批次，不會清空歷史資料。

```powershell
.\.venv\Scripts\python.exe lab/cross_run.py
```

先確認服務為本專案建立，且仍在執行。測試腳本只在 gtcross-simulator-1 和 gtcross-backend-1 內執行，會使用環境中的合成帳密，不輸出憑證。兩批均在有效心跳時間內執行，若主機過慢造成失聯，應查明原因並以新批次重測。

## 全新環境

準備唯讀來源目錄 ../gt-integration-src，使用平台 848be0ef5802189854c304e8c7abe015d8c47125。需包含 compose.yaml、receiver.py、deploy、simulator 及 examples/v0.2/model-result.json。僅使用已審查的固定版本，來源目錄不得有 .env。確認 gtcross 專案名、資料卷和映像標籤均未被使用，且已備妥 postgres:16-bookworm 與 eclipse-mosquitto:2。

```powershell
docker build -t gtcross-simulator:local -f ../gt-integration-src/deploy/simulator/Dockerfile ../gt-integration-src
docker build -t gtcross-mocks:local -f ../gt-integration-src/deploy/mocks/Dockerfile ../gt-integration-src
docker build -t gtcross-backend:local -f lab/Dockerfile .
.\.venv\Scripts\python.exe lab/cross_start.py ../gt-integration-src
.\.venv\Scripts\python.exe lab/cross_run.py
```

cross_start.py 使用隨機測試憑證，不讀取團隊 .env。只應首次啟動。覆蓋層改用本機後端映像，唯讀掛載原版平台啟動程式、receiver.py 和映射。停用 HTTP 控制、取消所有主機埠、網路限內部使用。資料庫使用獨立應用角色。Broker 健康檢查不在參數傳密碼，登入和訊息交換另由服務與實測驗證。normal_case.py 在第二實例建立獨立合成配置，保留原始豪雨配置。

如需暫停，可停止以下測試容器，保留新資料卷。先確認名稱與專案再操作。

```powershell
docker stop gtcross-backend-1 gtcross-agent-1 gtcross-model-1 gtcross-normal-1 gtcross-simulator-1 gtcross-mosquitto-1 gtcross-postgres-1
```

本次環境以一次性全新建置為主。若保留原容器重新啟動，先啟動資料庫及 Broker，確認就緒後再啟動其他服務。正常水位實例每次啟動會使用新的臨時合成檔。重啟恢復仍待專項驗證。
