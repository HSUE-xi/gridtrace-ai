# 數據與技術規格來源總表（評審答辯依據）

> **重要聲明**：本模組所有電網模擬輸出皆明確標記 `is_simulated=True`，屬於**模擬結果**，不可宣稱實際電力公司場域之實測成效。

## 1. OpenDSS 與 OpenDSSDirect.py（核心模擬引擎）
- **OpenDSS（EPRI）**：
  - 官方專案：Electric Power Research Institute (EPRI) — Open Distribution System Simulator
  - 官方來源：<https://sourceforge.net/projects/electricdss/> / <https://www.epri.com/pages/sa/opendss>
  - 授權：BSD 3-Clause 開源授權
- **OpenDSSDirect.py（Python 介面）**：
  - PyPI 套件：`opendssdirect.py==0.9.4`（底層 `dss-python-backend==0.14.5`）
  - 官方發布頁：<https://pypi.org/project/opendssdirect.py/0.9.4/>
  - 原始碼倉庫：<https://github.com/dss-extensions/OpenDSSDirect.py>
  - 授權：依 PyPI 0.9.4 與上游 `LICENSE` 之自訂開源授權條款（再散布須保留原文通知）：<https://raw.githubusercontent.com/dss-extensions/OpenDSSDirect.py/master/LICENSE>
- **選型理由**：原生支援三相不平衡配電網潮流與短路計算、純 Python 整合、免商業授權。不採用 IEEE 14-bus（輸電網案例）、MATPOWER（需 MATLAB/Octave）、pandapower/SimBench（轉換成本高且需重測既有驗證）。

## 2. IEEE 13-Bus 標準測試電網（計算正確性驗證）
- **官方來源**：IEEE Power & Energy Society (PES) Test Feeders / EPRI OpenDSS 官方範例定義檔
  - 本機定義檔：[`data/ieee13/IEEE13Nodeckt.dss`](data/ieee13/IEEE13Nodeckt.dss)、[`data/ieee13/IEEELineCodes.DSS`](data/ieee13/IEEELineCodes.DSS)、[`data/ieee13/IEEE13Node_BusXY.csv`](data/ieee13/IEEE13Node_BusXY.csv)（詳細說明見 [`data/ieee13/README.md`](data/ieee13/README.md)）
  - IEEE PES 官方頁面：<https://cmte.ieee.org/pes-testfeeders/resources/>
  - 授權通知保留說明：參考來源庫 `dss-extensions/electricdss-tst` 授權條款（<https://raw.githubusercontent.com/dss-extensions/electricdss-tst/master/License.txt>），再散布時應保留原授權與出處聲明。
- **引用說明**：
  - W. H. Kersting, *"Radial Distribution Test Feeders,"* IEEE Power Engineering Society Winter Meeting, 2001.
- **用途與限制**：
  - 驗證 OpenDSS 潮流／不平衡短路與通用規則定位演算法之正確性（量化結果見 [`reports/ieee13_metrics.csv`](reports/ieee13_metrics.csv)：`ratio_threshold` 定位正確率 `83.08%`、FPR `0.00%`、FNR `16.92%`）。
  - **IEEE 13 僅包含單一饋線**，不能證明「向第二條饋線借電轉供」可行；跨饋線轉供安全試算一律使用六區段雙饋線模型驗證。

## 3. 台電公開用電曲線（尖離峰負載壓測）
- **官方來源**：台灣電力公司（Taipower）官網公開用電資訊（台灣官方公開資料）
  - 區域用電曲線 CSV：<https://www.taipower.com.tw/d006/loadGraph/loadGraph/data/loadareas.csv> → 本機存檔 [`data/taipower/loadareas_20261230.csv`](data/taipower/loadareas_20261230.csv)
  - 即時負載參數 JSON：<https://www.taipower.com.tw/d006/loadGraph/loadGraph/data/loadpara.json> → 本機存檔 [`data/taipower/loadpara_20261230.json`](data/taipower/loadpara_20261230.json)
  - 開放資料宣告：<https://branch.taipower.com.tw/d102/xmdoc/cont?sq=&xsmsid=0M242581318415697143>
- **下載日期與筆數**：**2026-12-30**，`00:00`～`18:50`（每 10 分鐘 1 筆，共 **114 筆**有效紀錄）。
- **交叉核對結果**：`18:50` 四區域負載加總為 **`2,999.7` 萬瓩（`29,997 MW`）**，與 `loadpara_20261230.json` 內之 `curr_load: "2999.7"` **完全一致**。
- **使用方式與模擬限制聲明**：
  - 壓測腳本 [`scripts/run_load_profile_stress.py`](scripts/run_load_profile_stress.py) **僅借用四區域加總之尖／離峰相對曲線形狀（正規化倍率）**，套用至六區段 11.4 kV 模擬電網進行壓測。
  - 電網拓樸、變電所電壓、線路阻抗與額定電流均為**專題假設模擬參數**，**不可宣稱**此曲線為該條模擬饋線的實測負載。
  - 壓測結果見 [`reports/taipower_load_profile_stress.csv`](reports/taipower_load_profile_stress.csv)（`normalized_mean_1x`: 114/114 安全通過；`peak_scaled_1p75x`: 51 離峰通過 / 63 高負載攔截、首個攔截點 `08:30`、峰值負載率 `108.47%`）。

## 4. 六區段 11.4 kV 雙饋線模擬電網（假設參數）
- **設定檔**：[`configs/grid_six_section.json`](configs/grid_six_section.json)、[`configs/fault_types.json`](configs/fault_types.json)
- **假設參數聲明**：兩條 11.4 kV 饋線（F1: S1–S3；F2: S4–S6）、區段開關（`SW_F1_CB`、`SW_S1_S2`、`SW_S2_S3`、`SW_F2_CB`、`SW_S4_S5`、`SW_S5_S6`）、常開聯絡開關 `SW_TIE`、線路阻抗、長度、負載與額定電流均為**專題假設參數**，非電力公司實測資料。
- **量化報表**：[`reports/six_section_metrics.csv`](reports/six_section_metrics.csv)（定位正確率 `100.00%`、FPR `0.00%`、FNR `0.00%`）。
- **低壓基準與 v0.2 契約映射**：[`configs/v02_mapping.json`](configs/v02_mapping.json) 對齊團隊 `CONTRACT.md` 與 `examples/v0.2`：
  - 電壓驗收區間：`220 V ±5%`（`209.0～231.0 V`），對應 `0.95～1.05 pu`。
  - `SW-01` → `SW_F1_CB`、`SW-02` → `SW_TIE`、`SW-03` → `SW_S2_S3`、`SW-04` → `SW_S1_S2`、`MT-01` → `b_s3_out`、`WL-01` → `WL_S3_FLOOD`。
  - `RAIN-002` 為模擬批次 ID（`run_id`），水位感測來源為 `WL-01`（欄位 `water_m`，單位 `m`，警戒門檻 `0.80 m`）。
  - 底層 OpenDSS 復電試算逐母線、逐相檢核**全網受電電壓**與**全部開關／線路負載率**。

## 5. 競賽合規與相依套件清單
- 直接相依鎖版：[`requirements.txt`](requirements.txt)（8 個套件）
- 完整遞移鎖版：[`requirements-lock.txt`](requirements-lock.txt)（33 個套件）
- 所有套件皆為歐美／國際主流開源軟體（PyPI 可查驗），未引入任何中國開發的軟體、模型、套件或工具。
