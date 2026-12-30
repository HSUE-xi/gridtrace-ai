# GridTrace AI — 智慧電網模擬、故障定位與復電試算模組（OpenDSS）

本目錄提供六區段 11.4 kV 雙饋線 OpenDSS 模擬電網、通用規則式故障定位、隔離與轉供安全試算（防狀態汙染）、IEEE 13-Bus 標準電網驗證、台電公開用電曲線尖離峰壓測，以及對齊團隊 `CONTRACT.md` 與 `examples/v0.2` 之 `/api/v1/*` 雙軌 FastAPI 服務。

> **數據來源與模擬聲明**：完整來源、授權、下載日期與模擬假設聲明請見 **[DATA_SOURCES.md](DATA_SOURCES.md)**。所有模擬輸出皆標記 `is_simulated=True`。

## 目錄結構

```text
simulator/
├── configs/           # 電網拓樸、故障類別、IEEE 13 與 v0.2 設備對應設定檔
├── data/
│   ├── ieee13/        # 官方 EPRI/IEEE 13-Bus 標準測試電網 DSS 定義檔
│   └── taipower/      # 台電官網公開用電曲線（2026-12-30，114 筆）
├── reports/           # 量化評估 CSV（六區段、IEEE 13、台電曲線壓測）
├── scripts/           # 演示、量化評估與台電曲線壓測腳本
├── src/               # 核心模組與 FastAPI 服務（舊版端點 + /api/v1/* v0.2 契約）
├── tests/             # pytest 自動化測試（98 項）
├── DATA_SOURCES.md    # 數據與技術規格來源總表（評審答辯依據）
├── requirements.txt   # 直接相依套件精確鎖版（8 項）
└── requirements-lock.txt # 完整直接＋遞移相依鎖版（33 項）
```

## 快速啟動與測試

請於 `simulator/` 目錄內執行：

```powershell
# 安裝鎖定版本相依套件（建議獨立虛擬環境）
python -m pip install -r requirements.txt

# 執行全量自動化測試（Windows 建議加 -p no:faulthandler）
py -m pytest -p no:faulthandler -v

# 啟動 FastAPI 服務（本機測試埠 8003，Swagger UI: http://127.0.0.1:8003/docs）
py -m uvicorn src.api:app --host 127.0.0.1 --port 8003
```

## API 端點摘要

### 核心模擬端點
- `GET /health`、`GET /fault-types`、`GET /grid/state`
- `POST /locate`：規則式故障定位（支援 W5 轉供動態方向重建與雙電源閉環 `ambiguous` 判定）
- `POST /plans/evaluate`：OpenDSS 隔離與復電試算（`snapshot/restore` 保證防狀態汙染）
- `POST /switches/{id}/operate`：人工核准後操作開關並重讀量測（同步遞增 v0.2 `state_version`）

### v0.2 契約雙軌適配層（`/api/v1`）
- `GET /api/v1/runs/{run_id}/context`
- `GET /api/v1/runs/{run_id}/waveforms/{waveform_ref}`
- `POST /api/v1/trials`（防重 / 409 版本與內容衝突 / 實際供電路徑禁用檢查 / `trial_id` ≤ 80 字元）
- `POST /api/v1/commands`（`command_id` 全域防重，先保存快照再遞增版本）
- `POST /api/v1/queries`
- `GET /api/v1/runs/{run_id}/executions/{execution_id}/verification`（未知執行回 404、潮流未收斂回 503、真實 UTC 微秒時間戳）

## 量化評估結果（模擬數據）
- **六區段 11.4 kV 電網**（`reports/six_section_metrics.csv`）：定位正確率 **`100.00%`**、FPR `0.00%`、FNR `0.00%`
- **IEEE 13-Bus 標準電網**（`reports/ieee13_metrics.csv`）：`ratio_threshold` 定位正確率 **`83.08%`**、FPR `0.00%`、FNR `16.92%`
- **台電曲線壓測**（`reports/taipower_load_profile_stress.csv`）：一般負載 `114/114` 通過；尖峰 `1.75x` 離峰 `51` 通過 / 高負載 `63` 攔截
