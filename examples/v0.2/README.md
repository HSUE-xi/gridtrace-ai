# RAIN-002｜各組 JSON 對照表

[回到 v0.2 開發基準](../../CONTRACT.md)。每份 JSON 都是單一訊息或一份回應，可直接解析。Phase 1～4 後端可依 [登入說明](../../PHASE4.md) 串接。試算服務和 Phase 5 後續流程使用假資料。時間固定於示例批次。

## 目前可測

|用途|資料|
|---|---|
|平台組連線預設，供閱讀比對，不含帳密|[platform](platform.json)|
|模擬器先 POST 設備，再發送告警及心跳|[register](register.json) → [event](event.json) + [water](water.json) → [heartbeat](heartbeat.json)|
|前端依 HTTP 路徑取對應值，含九宮格、兩筆告警、一筆事故|[responses](responses.json)|

## 跨組介面（執行與驗證預留）

|開發者與動作|請求或輸入|回應或預期|
|---|---|---|
|模型組預測|[model-request](model-request.json)|[model-result](model-result.json)，低信心|
|Agent 查證|[agent-context](agent-context.json)|排除 SW-03|
|模擬器試算|[trial-request](trial-request.json)|[trial-result](trial-result.json)|
|Agent 交付後端|[draft](draft.json)|[review](review.json)|
|前端審查|[decision](decision.json) 或 [return](return.json)|[approved](approved.json) 僅對應核准。過期看 [error](error.json)|
|前端另按執行|[execute](execute.json)|[changes](changes.json) 展示稽核與輪詢|
|後端和模擬器第一步|[command](command.json)|[reply](reply.json)|
|若第一步逾時，查詢原指令|[query](query.json)|已完成則回相同 [reply](reply.json)|
|後端和模擬器第二步|[command-2](command-2.json)|[reply-2](reply-2.json)|
|後端獨立確認結果|[verification](verification.json)|SW-01 開、SW-02 閉、MT-01 為 220 V|

請勿將這些合成資料作為實際電網控制參數。
