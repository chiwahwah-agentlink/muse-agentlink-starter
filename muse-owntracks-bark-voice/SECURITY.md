# 安全與隱私

這套系統處理的是**即時位置**，先把取捨講清楚再決定怎麼部署。

## 資料流經誰

| 環節 | 誰看得到什麼 |
|---|---|
| MQTT broker | 你的即時位置明文（TLS 只保護傳輸，broker 本身看得到） |
| Bark 伺服器（api.day.app） | 通知標題與內文明文 |
| 語音片段的公開 URL | 任何拿到 URL 的人都能聽；放公開 repo 就是任何人都能聽 |
| 伺服器上的 `locations.jsonl` | 你的歷史軌跡，存在你自己的機器上 |

## Broker 選擇

- **自己的 broker（推薦）**：Mosquitto/EMQX 自架，開 TLS、帳號密碼、topic ACL（手機只能發自己的 topic、服務只能訂閱與下 cmd）。位置不經過第三方。
- **公開 broker（快速跑通用）**：方便，但位置明文經過第三方，且 topic secret 是唯一防線——secret 必須是 128-bit 隨機、永不公開、洩漏就換。也要接受公開 broker 不保證 retained 訊息與可用性。

## 金鑰與 secret 的紅線

- Bark device key、topic secret、broker 密碼：只進 Secure Vault / chmod 600 的設定檔，永不進 git、聊天、log、公開 repo、通知內文。
- 本 repo 的 `.gitignore` 已擋下 `config.json`、`fences.json`、state、events、locations、`proxy.env`、`.otrc` 與音檔；但 `.gitignore` 不是保險，push 前請自己再掃一次（例如 `git status` + 關鍵字搜尋你的 secret 片段）。
- Bark 通知內文不要放敏感資訊（公開 Bark 伺服器看得到明文）。
- 語音片段只播非敏感內容（路況、一般提醒），檔名用不可猜的隨機值，舊片段定期清理。

## 位置資料的保存

- `locations.jsonl` 會一直長大，也等於一份軌跡紀錄。依你的需求定期輪替/刪除；不需要歷史軌跡的話，可以改 `handle_location` 不落盤、只評估圍欄。
- `events.jsonl` 含觸發當下的座標，同樣視為私人資料。
- 圍欄清單本身（`fences.json`）會洩漏你常去的地點與行程，不要分享。

## 威脅模型之外

- 拿到 Bark key 的人可以對你的手機發任意通知（包括語音）；key 洩漏就在 Bark App 重置。
- 拿到 topic secret + broker 連線方式的人可以偽造位置觸發圍欄、或訂閱你的位置；這就是為什麼 secret 要夠長、broker 要能換。
- 本專案不處理手機遺失、帳號被盜等問題；OwnTracks 與 Bark 的帳號安全請自行顧好。
