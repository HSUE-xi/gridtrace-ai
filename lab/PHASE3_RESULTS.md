# gtlab03｜Phase 3 驗收

使用全新 gtlab03_pgdata，起始事件、草稿與試算均為 0。測試組合為 Python 3.12、PostgreSQL 16、Mosquitto 2、FastAPI。模擬器和 Agent 由合成資料代替，HTTP、MQTT QoS 1 與資料庫走實際服務。沒有啟動其他分支的 OpenDSS。

|驗證|結果|
|---|---|
|P3-f8eab8cea282 批次|2 筆 MQTT 事件、1 則心跳，兩個量測點在線|
|5 個相同並行請求|1 個 201、4 個 200，共用一個 draft_id|
|防重送、證據、排名|同鍵異內容回 409，漏交高水位或推薦錯誤回 422|
|版本和試算|3 版草稿、4 筆試算。第二版沿用未過期試算，快照更新後須重算|
|快照更新與結束|結束前依版本為 SUPERSEDED、EXPIRED、PENDING_REVIEW。結束後 PostgreSQL 核對為 SUPERSEDED、EXPIRED、EXPIRED|
|回歸|32 個 pytest 案例通過，含 26 個 Phase 3 案例。Starlette 測試用戶端提示 httpx 棄用警告|

共 7 張表、20 個索引（含主鍵和唯一約束）。gt_app 取得測試庫 CONNECT 及自己的 schema，不含建庫、建角色或超級使用者權限。已保留 3 個服務、2 個已結束的初始化容器、gtlab03-core:local、專用 internal 網路與 pgdata、messages、appkeys、dbkeys、mqkeys 五個專用資料卷。未發布主機連接埠。臨時 probe 已結束移除。Docker Desktop 啟動後建立基線，17 個原有容器的 ID、起訖時間、狀態與重啟次數在本次測試前後一致。
