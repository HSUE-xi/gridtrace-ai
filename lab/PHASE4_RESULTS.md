# Phase 4｜Docker 整合測試報告

批次 P4-7ea4379554 使用全新 gtlab04 PostgreSQL、Mosquitto 和 FastAPI。probe 透過真實 HTTP 登入和 MQTT QoS 1 收送合成資料。Agent、模擬器與值班員行為由測試程式模擬，未連接 OpenDSS 或真實開關。

|事故|情境|PostgreSQL 核對|
|---|---|---|
|INC-1|未登入 401，檢視者、Agent、模擬器、管理員 403，失敗方案 422，合法核准後再退回 409|STANDBY，1 筆決定|
|INC-2|空白理由 422，填寫理由後退回，Agent 取得原因|RETURNED，1 筆決定|
|INC-3|兩名不同值班員同時送核准和退回，分別得到 409 與 201|RETURNED，1 筆決定，先完成者可能因重跑而異|
|INC-4|電網快照版本前進，舊草稿審核回 409|EXPIRED，0 筆決定|

新建 10 張表與 25 個索引（含主鍵及唯一約束），含本階段 accounts、sessions、decisions。資料庫 gt_app 僅另授測試庫連線及同名 schema 管理權，無超級使用者、建庫或建立角色權。首次送件前 3 個初始測試帳號，事件、工作階段、決定各 0。

最終查回 1 批、8 筆告警、4 則心跳、4 版草稿、8 筆試算、3 筆決定。6 個合成帳號中 3 個臨時人員已停用，3 個測試環境帳號保留，工作階段為 0。撤銷及登出後查詢身分均回 401。沒有發送模擬開關指令。

保留 3 個運行服務、3 個已完成初始化容器、gtlab04-core:local 映像、內部網路與 6 個專用資料卷（pgdata、messages、dbkeys、mqkeys、appkeys、testusers）。未開主機埠。測試 probe 已自動移除。僅測單 worker，不涵蓋分散式部署、前端登入或 Phase 5 執行。

本次測試前後比對 22 個原有容器，識別碼、啟停時間、重啟次數與狀態均一致。另完成本機 pytest 47 項（含 15 項 Phase 4），全數通過，保留 Starlette TestClient 搭配 httpx 的棄用警告。
