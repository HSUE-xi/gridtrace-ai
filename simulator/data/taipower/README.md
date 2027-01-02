# 台電公開用電曲線資料說明

## 1. 官方來源與下載紀錄
- **資料來源**：台灣電力公司（Taipower）官網公開用電曲線資料（100% 台灣官方公開資料，符合競賽無中國開發元件規定）
  - 區域用電曲線 CSV：`https://www.taipower.com.tw/d006/loadGraph/loadGraph/data/loadareas.csv` → 本機存檔 `loadareas_20261230.csv`
  - 即時負載參數 JSON：`https://www.taipower.com.tw/d006/loadGraph/loadGraph/data/loadpara.json` → 本機存檔 `loadpara_20261230.json`
- **資料時間**：民國 115 年 12 月 30 日（`2026-12-30`）`00:00`～`18:50`，共 **114 筆**有效 10 分鐘資料點。
- **交叉核對**：`18:50` 四欄區域負載加總為 `2,999.7` 萬瓩（`29,997 MW`），與 `loadpara_20261230.json` 之 `curr_load: "2999.7"` 完全一致。

## 2. 使用方式與模擬聲明
- 壓測腳本 `scripts/run_load_profile_stress.py` 僅取用四區域加總之**相對趨勢曲線（正規化倍率）**，套用至現有六區段 11.4 kV OpenDSS 模擬電網進行尖／離峰壓測。
- **聲明**：電網拓樸、變電所電壓、線路額定電流與基準負載仍為專題假設參數，僅負載變化趨勢參考台電公開用電資料；所有壓測結果均標記為模擬結果（`is_simulated=True`），不可宣稱台電實測配電效能。
