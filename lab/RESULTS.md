# gtlab02 首次整合測試紀錄

環境為 Docker Desktop Linux、PostgreSQL 16.16、Mosquitto 2.1.4、FastAPI 0.170.4。三個服務均未發布主機埠。入庫前事件表為空，使用全新 gtlab02_pgdata。gt_app 僅額外授予測試庫 CONNECT 及同名 schema 所有權，無 superuser、createdb、createrole。建立 5 張表與 16 個索引（含主鍵與唯一約束）。

|批次|結果|
|---|---|
|CHECK-8e1e7ff1d9|100 筆不同事件，另亂序重送 30 次。原始資料逐欄比對通過。內容衝突 1 筆、無效 JSON 與缺欄各 1 筆。停送心跳與恢復產生 SOURCE_DOWN、SOURCE_UP 各 1 筆。|
|LOAD-8b3a18f06d|60.0 秒送出 600 筆事件。可見延遲平均 13.72 ms，P95 20.06 ms。HTTP 查詢 628 次，平均 11.99 ms，P95 14.91 ms。|

PostgreSQL 獨立核對兩批分別 100、600 個不同事件 ID，所有設備已核對，批次狀態均 ended。兩批合計 34 則心跳、700 筆事件、1 筆衝突、2 筆錯誤、2 筆連線紀錄。FastAPI 健康檢查 database=ok、mqtt=true。前後核對原有 12 個容器的 ID、起訖時間、重啟次數與狀態完全一致。

保留服務、兩個已完成的初始化容器、映像、專用網路及 5 個專用資料卷，詳見 [重跑說明](README.md)。一次性 probe 已自動移除。本次未測 Broker 或 PostgreSQL 當機、佇列溢位、跨主機網路及 Phase 3 之後的操作。
