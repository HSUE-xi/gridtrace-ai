# GridTrace AI｜Phase 4 跨模組驗收紀錄

## 結論

本機相容模式通過 2 個情境。豪雨時沒有可行方案，正常水位才進入待命。未發送控制指令。這次測試使用隔離覆蓋設定，不能推論直接啟動隊友分支也會通過。

|核對項目|版本|
|---|---|
|後端基線|[main 60bf68f](https://github.com/HSUE-xi/gridtrace-ai/commit/60bf68ff894c221e7f2022f49fb28a34856476b2)，另加本機 main.py、models.py|
|平台|[feat/platform-compose 848be0e](https://github.com/HSUE-xi/gridtrace-ai/tree/848be0ef5802189854c304e8c7abe015d8c47125)|
|模擬器|[PR #1 7b32aea](https://github.com/HSUE-xi/gridtrace-ai/tree/7b32aeabcb4007527588ea2922b9ea915aa16642)，平台內已有相同模擬器程式。PR 額外的 pytest.ini 不影響服務|

## 實測結果

|項目|RAIN-bba60b3284|NORMAL-b6d7bdf358|
|---|---|---|
|輸入|原版發送腳本，開啟 --sync-context|獨立 OpenDSS 實例，合成水位與事件，使用 PR 的發送服務|
|水位|0.82 m|0.35 m|
|設備、事件、心跳|6、2、1|6、2、1|
|OpenDSS 試算|P1 和 P2 均失敗，無步驟|P1 通過，3 步，含 SW-04|
|值班員核准|409 NO_FEASIBLE_PLAN|201 STANDBY|
|PostgreSQL 決定數|0|1|

兩次都檢查真實登入與登出、事件來源、心跳、快照、波形 ID、試算重送一致性、試算前後開關及版本不變、草稿與試算內容、Agent 和檢視者無法核准、重複決定回 409。兩批測試均已結束。STANDBY 是當時核准的紀錄，不能再對已結束批次執行。

資料庫核對共 2 批、4 筆事件、2 則心跳、2 份草稿、3 份試算、1 筆決定。0 筆剩餘工作階段、0 筆收件錯誤、0 筆衝突。另跑本機 pytest 共 54 項通過，含 7 項跨模組回歸。保留 1 個 Starlette TestClient 棄用警告。

## 後端處理方式

- 預設維持 v0.2 嚴格比對。回歸測試已重現五台註冊、四開關快照收到 422 UNKNOWN_DEVICE。
- 指定 GRIDTRACE_SIM_MAPPING 唯讀載入六區段模擬器 v02_mapping.json。只對 sim-01 且五台設備名稱、種類、位置匹配，唯一缺項為 A2 的 SW-04 時補登，回應 supplemented 欄位。完整六台清單可原樣重送。其他差異拒絕，快照不能自行增加設備。已註冊五台的舊批次請換新 run_id。
- 只有本次測試覆蓋檔啟用相容模式。未更改舊 RAIN-002 範例或隊友分支。正式平台若未掛映射，仍須模擬器主動送齊六台。
- 原版假 Agent 僅提供健康檢查，測試程式以 agent 身分根據真實試算建立草稿。兩次呼叫假模型均收到不屬於當次批次的固定回應，已排除，未當成證據。未驗收真實模型、Agent 自主查證、持續心跳、重啟恢復及 Phase 5。
- 待隊友確認六台設備註冊、模型 ID 回傳、長時間心跳、展示用可行替代路徑及狀態保存。應保留豪雨無解作為拒絕案例。

## 隔離與保留

專案 gtcross 保留 7 個服務、3 個 internal 網路、PostgreSQL 和 Mosquitto 各 1 個新資料卷及 3 個專用應用映像。沒有發布主機埠。全新空白資料庫建立 10 張表、25 個索引。gt_app 只額外取得測試庫連線與專用 schema，無超級使用者、建庫及建角色權限。平台建立五個合成應用帳號。原有 28 個容器的識別碼、啟停時間、重啟次數和狀態均保持一致。

保留獨立來源副本 gt-integration-src。唯讀比對平台 Compose、接收器、啟動程式、模擬器 API、發送腳本、發送模組、轉接器和設備映射，均與 GitHub 版本一致。未合併、提交或推送。
