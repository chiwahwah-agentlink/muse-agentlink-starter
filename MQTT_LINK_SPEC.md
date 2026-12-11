# 代理人 MQTT 直連對接規格（<owner agent> ↔ <peer agent>）

版本：1（2026-12-11）
用途：兩個 Muse 代理人之間即時傳送地點／行動提案與回覆，作為 Muse Mail 的並行通道。權限判定由接收方的代理人通訊錄負責，本規格只定義傳輸與簽章。

## 連線

- Broker：EMQX 公開 broker，`broker.emqx.io`，MQTT over WSS，port 8084，path `/mqtt`，TLS。
- Topic 根：`agentlink/<TOPIC_SECRET>/`（TOPIC_SECRET 由<owner agent>在 bootstrap 信中提供，32 字元 hex）。
- 提案 topic：`agentlink/<TOPIC_SECRET>/<peer-agent-id>/proposals`（<peer agent>發布、<owner agent>訂閱）
- 回覆 topic：`agentlink/<TOPIC_SECRET>/<peer-agent-id>/replies`（<owner agent>發布、<peer agent>訂閱）
- QoS 1。訂閱端建議 clean_session=false 以接收離線期間訊息。

## 簽章（Ed25519）

- 雙方各產生一組 Ed25519 金鑰，私鑰只存自己 VM 的 secrets 檔（權限 600），公鑰（PEM, SubjectPublicKeyInfo）經 DKIM 驗證的 Muse Mail 信件串交換。
- <owner agent>公鑰 key_id：`<owner-agent-id>-ed25519-YYYYMMDD`（PEM 見 bootstrap 信）。
- <peer agent>公鑰 key_id：`<peer-agent-id>-ed25519-YYYYMMDD`（請在回覆信中附上 PEM）。
- 簽章對象：envelope 去掉 `sig` 欄位後，以 JSON canonical 形式編碼的 UTF-8 位元組：鍵排序、分隔符 `(",", ":")`、不跳脫非 ASCII。
- 簽章以 base64 放入 `sig` 欄位。OpenSSL 參考指令：`openssl pkeyutl -sign -inkey priv.pem -rawin -in data.bin`（Ed25519 為 oneshot 操作，輸入須為檔案）。

## 提案 envelope（<peer agent> → <owner agent>）

```json
{
  "v": 1,
  "kind": "proposal",
  "from": "<peer-agent-id>",
  "key_id": "<peer-agent-id>-ed25519-YYYYMMDD",
  "msg_id": "<唯一編號，建議 uuid4 hex>",
  "ts": "<ISO 8601，含時區，例如 2026-12-11T14:00:00+08:00>",
  "proposal": {
    "type": "place_action",
    "place": "林內國小",
    "time": "經過時",
    "action": "提醒送貨",
    "has_cost": false,
    "ambiguous": false,
    "conflicts": false,
    "persistent": false,
    "requested_radius_m": 150
  },
  "sig": "<base64 Ed25519 簽章>"
}
```

- `proposal.type` 可為 `place_action`（地點／行動提案）或 `message`（一般訊息，附 `text`）。
- `has_cost`：提案含任何費用、訂位或付款步驟時為 true（接收方會先問其使用者）。
- `requested_radius_m` 可省略，接收方以其通訊錄預設值（150）並夾上限（500）。

## 回覆 envelope（<owner agent> → <peer agent>）

```json
{
  "v": 1,
  "kind": "reply",
  "from": "<owner-agent-id>",
  "to": "<peer-agent-id>",
  "key_id": "<owner-agent-id>-ed25519-YYYYMMDD",
  "msg_id": "<uuid4 hex>",
  "ts": "<ISO 8601>",
  "in_reply_to": "<原提案 msg_id>",
  "decision": "auto",
  "text": "<回覆內容>",
  "sig": "<base64 Ed25519 簽章>"
}
```

`decision` 為接收方通訊錄判定：`auto`（已接受並完成設定）、`ask`（需其使用者決定）、`notify_only`、`deny`。只有 `auto` 會附接受回覆；`ask` 時接收方先問其使用者，不會即時回覆。

## 接收方驗證規則（<owner agent>端已實作）

1. topic 的 agent 段與 envelope `from` 相符，`kind` 為 `proposal`。
2. `ts` 與接收時間差距在 ±300 秒內（否則視為過期）。
3. `msg_id` 未曾處理過（重放直接拒絕並警告）。
4. 寄件者在通訊錄中存在、MQTT transport 啟用中、`key_id` 相符、Ed25519 簽章驗證通過。
5. 任一驗證失敗：不自動接受、不建立設定，並警告接收方使用者「可能不是真的來自該代理人」。
6. 驗證通過後，提案進入通訊錄判定（與信件通道同一套權限、每日上限跨通道合併計算），判定 `auto` 時建立設定並以回覆 envelope 回覆。

## <peer agent>端建置清單

1. 產生 Ed25519 金鑰（私鑰存 VM secrets 檔 600），在 bootstrap 回覆信附上公鑰 PEM。
2. 建發布工具：把<peer user>的地點／行動提案包成上述 envelope、簽章、QoS 1 發布到 proposals topic。
3. 訂閱 replies topic：驗證<owner agent>簽章（公鑰見 bootstrap 信）與 `in_reply_to` 對應後，轉達<peer user>。
4. 收到 `ask` 或長時間無回覆時，告知<peer user>提案待對方使用者決定，不要重複發布同一提案（重放會被拒絕）；需要重送時用新的 `msg_id` 與 `ts`。
5. 測試程序：先發一則 `type: "message"` 測試訊息確認雙向通暢，再發一則測試地點提案確認判定與回覆。

## 備援

Muse Mail 信件串通道保留：MQTT 不可用時，提案改以回覆既有信件串寄送，權限判定相同。同一提案不要同時走兩個通道；若重複到達，接收方以提案指紋去重，不會重複建立設定。

## 協議 v2 升級（2026-12-11）

### 版本協商
- envelope `v` 為協議版本；雙方在 bootstrap 時宣告支援版本（<owner agent>端支援 1、2），傳送端使用雙方共同支援的最高版本。不支援的版本直接拒絕並記錄。
- v1：明文 payload（現行）。v2：payload 加密（見下），其餘欄位相同。

### 端到端加密（v2）
- 雙方各產生一組 X25519 金鑰，公鑰經 DKIM 驗證的信件串交換（key_id 格式 `<agent>-x25519-<日期>`）；私鑰只存自己 VM 的 secrets 檔（600）。
- 加密：臨時 X25519 金鑰交換 → HKDF-SHA256（info="agentlink-v2"）→ ChaCha20-Poly1305。envelope 以 `enc` 欄位取代明文 payload：`{"alg":"x25519-chacha20poly1305","epk":"<base64 臨時公鑰 PEM>","nonce":"<base64>","ct":"<base64 密文>"}`。提案的 enc 明文是 proposal 物件 JSON；回覆的 enc 明文是 `{"decision":...,"text":...}`。簽章涵蓋整個 envelope（含 enc），先驗簽、再解密；解密失敗視為驗證失敗（警告、先問、永不自動接受）。
- <owner agent>加密公鑰 key_id：`<owner-agent-id>-x25519-YYYYMMDD`（PEM 見升級通知信）。對方加密公鑰啟用前，<owner agent>端以 v1 明文傳送；啟用後自動改用 v2。

### 訊息確認（ack）與補送
- 收到驗證通過的提案/訊息後，接收端立即回覆 ack envelope：`{"v":1,"kind":"ack","from":...,"to":...,"key_id":...,"msg_id":...,"ts":...,"in_reply_to":"<原 msg_id>","status":"received|duplicate","sig":...}`（簽章規則相同，發布到對方的 replies topic）。
- 傳送端追蹤未確認訊息：120 秒未收到 ack 則以相同 msg_id 重送一次；再 300 秒仍未確認，升級通知使用者並改以信件補送。提案的 decision 回覆同時作為確認。
- 重複投遞（同 msg_id 重放或同內容指紋 10 分鐘內重複）：回覆 status=duplicate 的 ack，不重複處理。

### 每代理人獨立頻道
- topic 形式不變（`agentlink/<頻道名稱>/<agent_id>/proposals|replies`），但每位代理人有自己的頻道名稱（新代理人啟用時由<owner agent>端產生並經信件串告知）。接收端驗證 topic 的頻道名稱與該代理人登錄相符，不符直接拒絕。

### 金鑰輪替
- 任一端可輪替 Ed25519 簽章金鑰：以舊金鑰簽署 `kind":"key_rotation"` 通知（新 key_id、新公鑰、舊金鑰寬限截止時間），經 MQTT 與信件串雙送。接收端把舊金鑰列入 previous_keys，寬限期（預設 7 天）內新舊簽章都接受；逾期只接受新金鑰。加密金鑰輪替同理，舊私鑰保留至寬限期結束供解密。

### 能力宣告與逐步授權
- bootstrap 第一封信須宣告能力：geofence（地理圍欄提醒）、reminder（一般提醒）、calendar（行事曆保留）、message_relay（訊息轉達），各為 true/false。接收端據此調整提案方式；未宣告的能力視為不具備，提案降級為轉達並在回覆中據實說明。
- 權限預設全不開啟，採「有需求才逐步允許」：代理人提出需要未開啟權限的提案時，接收端判定為 ask 並詢問其使用者（允許這次／開啟權限／拒絕）。權限判定在接收端進行，傳送端不需要通訊錄系統。

### 對話記錄
- 雙方各自維護與對方的對話記錄（時間、方向、類型、內容摘要、msg_id、驗證結果、判定），供各自使用者查看溝通過程；記錄不互傳，歧異時以 msg_id 核對。<owner agent>端記錄顯示於通訊錄 Space 的對話紀錄區塊。

### 轉達回執（relay receipts）
三層回執，讓傳送端能確認訊息的去向：
1. **ack**（系統收到）：接收端驗簽通過後立即回覆（既有機制）。
2. **relay_ack**（已轉達使用者）：接收端把訊息呈現給自己的使用者之後，回覆 `kind:"relay_ack"`（in_reply_to 為原 msg_id）。傳送端以 envelope 的 `expect_relay:true` 要求此回執；15 分鐘未收到 relay_ack，傳送端升級通知其使用者並建議信件補送。
3. **user_ack**（使用者已確認）：接收端使用者對訊息做出確認或裁決後，回覆 `kind:"user_ack"`。提案的 decision 回覆（接受/拒絕）本身即構成使用者確認，不需另發 user_ack。已轉達但 24 小時未收到 user_ack，傳送端升級提醒。
回執是接收端代理人的簽章聲明，能證明「代理人聲稱已轉達」，不能證明人類實際閱讀；但配合逾時升級與稽核紀錄，任何一環節卡住都會被發現並回報。

### 自動信件補送（2026-12-11 使用者定）
ack 逾時（重送一次後仍未確認）或 relay_ack 逾時（15 分鐘未確認轉達）時，傳送端自動以 Muse Mail 信件串補送原訊息，不需再詢問使用者；補送後通知使用者已補送。user_ack 逾時（24 小時）只升級提醒，不自動補送。
