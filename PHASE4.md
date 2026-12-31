# Phase 4｜帳號、權限與人工決定

依 [v0.2](CONTRACT.md) 開發。HTTP 基底為 /api/v1，請參照 [OpenAPI](openapi.json)。僅用於本機合成電網。核准完成即停在 STANDBY，沒有開關指令或執行 API。

## 第一次登入

使用全新的本機開發資料庫。確認資料庫目標後，在專案根目錄互動終端執行 `.\.venv\Scripts\python.exe auth.py`，輸入 15～256 字元的初始密碼。僅空帳號表可建立首位 admin。這是應用程式帳號，不是作業系統使用者。用相同資料庫啟動 README 所列的單一 worker。Docker 測試改走下方專用流程，毋須讀取測試憑證。

1. POST /auth/login 以 JSON 送 username 和 password。請勿記錄請求、完整回應或 Authorization。成功回傳 access_token、token_type、role、expires_in，請在用戶端記憶體暫存。之後以 Authorization 的 Bearer 方式附上工作階段識別碼。GET /auth/me 回傳帳號、角色及 expires_at（Unix 秒）。POST /auth/logout 撤銷本次登入。
2. 管理員透過 POST /accounts 建立每人獨立帳號，必要欄位為 username、password、role。GET /accounts 只列基本資料。PATCH /accounts/{username} 可改 role 或 enabled，變更後所有該帳號工作階段失效，不允許修改自己的角色和狀態。POST /accounts/{username}/revoke 撤銷指定帳號的所有現有工作階段。
3. 工作階段預設一小時，伺服器只存隨機識別碼的摘要。使用個別隨機鹽和 scrypt 產生密碼驗證值。單程序內同帳號 60 秒最多連續嘗試 5 次，成功後清除計數。這些是開發預設。帳號或登入資料庫不可用時，應停止操作。
4. 除登入、健康檢查及開發文件外，現有 API 都需要登入。舊用戶端須同步更新。401 重新登入，403 不得改用其他身分重試，409 重讀草稿，422 依 detail 修正輸入，429 稍後再試，503 不可假定決定已生效。請先查決定再處理不確定的回應。

## 身分與權限

所有已登入角色都可讀取模擬資料、草稿和試算。下表列出額外權限。角色名稱區分大小寫，每個帳號只有一個角色。

|角色|額外權限|
|---|---|
|viewer|唯讀，不能查閱審核人和決定理由|
|operator|查閱決定、核准或退回|
|admin|帳號管理、撤銷工作階段、查閱決定，不能審核|
|agent|提交草稿，查詢去除審核人識別的決定及退回原因|
|simulator|註冊設備、控制批次、同步快照，不能審核|

HTTP 服務身分和 MQTT 帳號分開管理。HTTP 角色限制操作類型，未實作跨組織資料隔離或逐來源授權。完整稽核及人員登入前端留待後續階段。

## 交付給前端和 Agent

- GET /drafts/{draft_id} 取得版本與候選方案。只對最新 PENDING_REVIEW 顯示可決定狀態。模擬器須先 PUT /runs/{run_id}/context 同步快照。核准時需要批次運行中、對應版本、依賴量測在線、開關及原始試算相符。
- POST /drafts/{draft_id}/decisions 用 [核准](examples/v0.2/decision.json) 或 [退回](examples/v0.2/return.json)。用戶端須帶當前 version。APPROVE 必須選通過試算且有步驟和檢核條件的方案。選非推薦方案必填理由。RETURN 不選方案，必填理由。空白理由不算有效。
- 成功回 201，格式見 [核准回條](examples/v0.2/approved.json)。決定和草稿狀態同交易保存。每個版本有獨立 draft_id，資料庫限制每個 draft_id 只有一筆決定。重複或競爭者回 409，含 code、message、draft_id、version、status。GET /drafts/{draft_id}/decision 可讀回決定、時間與有權查閱的欄位。
- 退回後草稿保留 RETURNED。Agent 讀回原因並以新 submission_id 重送修正版。核准後的 STANDBY 只記錄當時決定，不代表持續有效的執行權。Phase 5 須另按執行並再次驗證最新版本、設備、快照和人員權限。

## Docker 重跑

先確認 Docker Desktop 在 desktop-linux，專用名稱 gtlab04 未被其他專案佔用。沿用 [基礎環境](lab/README.md) 的官方映像，從根目錄執行以下命令。請勿以舊版資料卷替代本次專用資料卷。

```powershell
docker build -t gtlab04-core:local -f lab/Dockerfile .
docker compose -p gtlab04 -f lab/compose.yaml -f lab/phase4.yaml up -d --pull never --wait api
docker compose -p gtlab04 -f lab/compose.yaml -f lab/phase4.yaml run --rm --no-deps --pull never -T probe
```

首次啟動時自動建立合成管理員、Agent 與模擬器帳號，密碼隨機產生，保存在專用測試資料卷。每次 probe 建立新批次、兩位合成值班員和一位檢視者，成功結束後停用這三個人員帳號並撤銷工作階段。不得分享憑證卷。詳見 [Docker 測試結果](lab/PHASE4_RESULTS.md)。
