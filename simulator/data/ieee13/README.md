# IEEE 13-Node Test Feeder OpenDSS 模型說明

## 1. 官方來源
本目錄的 OpenDSS 模型檔案取自 OpenDSS 社群與 EPRI 官方測試案例套件（開源專案 `dss-extensions/electricdss-tst`，對應 EPRI OpenDSS `Version8/Distrib/IEEETestCases/13Bus/`）：

- `IEEE13Nodeckt.dss`（8,354 bytes）
  - 來源：`https://raw.githubusercontent.com/dss-extensions/electricdss-tst/master/Version8/Distrib/IEEETestCases/13Bus/IEEE13Nodeckt.dss`
  - 說明：標準 IEEE 13-Node Test Feeder 主電路檔（60 Hz、SourceBus 115 kV、Substation Bus 650 4.16 kV、Bus 634 0.48 kV）。
- `IEEELineCodes.DSS`（12,032 bytes）
  - 來源：`https://raw.githubusercontent.com/dss-extensions/electricdss-tst/master/Version8/Distrib/IEEETestCases/IEEELineCodes.DSS`
  - 說明：因原本 `13Bus/IEEELineCodes.DSS` 內容僅為 `redirect ../IEEELineCodes.DSS`，為維持本目錄自給自足且可於離線環境直接重現（零外部依賴、不改動 `IEEE13Nodeckt.dss` 原文），直接放置上一層的官方 `IEEELineCodes.DSS`。
- `IEEE13Node_BusXY.csv`（243 bytes）
  - 來源：`https://raw.githubusercontent.com/dss-extensions/electricdss-tst/master/Version8/Distrib/IEEETestCases/13Bus/IEEE13Node_BusXY.csv`
  - 說明：各節點二維繪圖座標。

## 2. 網路拓樸與相別特性
IEEE 13-Node Test Feeder 是高度不平衡的標準配電測試饋線，含：
- **三相主幹與變壓器區段**：
  - `SourceBus` (115 kV) → `Transformer.Sub` → `650` (4.16 kV) → `Reg1/Reg2/Reg3` → `RG60`
  - `Line.650632` (`RG60` → `632`, 2000 ft, 3-phase, `mtx601`)
  - `Line.632670` (`632` → `670`, 667 ft, 3-phase, `mtx601`，集中分散負載點)
  - `Line.670671` (`670` → `671`, 1333 ft, 3-phase, `mtx601`)
  - `Line.671680` (`671` → `680`, 1000 ft, 3-phase, `mtx601`)
  - `Line.632633` (`632` → `633`, 500 ft, 3-phase, `mtx602`) → `Transformer.XFM1` → `634` (0.48 kV)
  - `Line.671692` (`671` → `692`, 3-phase 開關 `Switch=y`)
  - `Line.692675` (`692` → `675`, 500 ft, 3-phase 地下電纜, `mtx606`)
- **兩相分支**：
  - `Line.632645` (`632.3.2` → `645.3.2`, 500 ft, 2-phase, `mtx603`)
  - `Line.645646` (`645.3.2` → `646.3.2`, 300 ft, 2-phase, `mtx603`)
  - `Line.671684` (`671.1.3` → `684.1.3`, 300 ft, 2-phase, `mtx604`)
- **單相分支**：
  - `Line.684611` (`684.3` → `611.3`, 300 ft, 1-phase, `mtx605`)
  - `Line.684652` (`684.1` → `652.1`, 800 ft, 1-phase 地下電纜, `mtx607`)

## 3. 模擬與假設聲明
- 原始 IEEE 13-Node Test Feeder 僅定義 `Line.671692` 一具實體開關。為對接本專案的通用開關電流監測定位架構（`site_id` / `asset_id`），`configs/ieee13_config.json` 與 `src/ieee13_grid.py` 會將各區段線路（`Line.*`）與變壓器首端電流映射為**模擬監測點（虛擬量測開關）**，該額定電流與故障判斷門檻屬**假設模擬參數**，報表結果均標記 `is_simulated=true`。
- 基準模型未修改任何官方負載、線路阻抗、穩壓器參數或電容器設定，保留 `IEEE13Nodeckt.dss` 原文以利與標準文獻交叉驗證。
