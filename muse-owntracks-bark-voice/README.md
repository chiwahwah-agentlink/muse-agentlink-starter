# OwnTracks + Bark + 語音廣播（Muse 實作）

**把這個環境建起來，你的 Muse 就多了一種能力：調用位置通知。**

這不是一個要你手動操作的 App，而是一層給 [Muse](https://muse.ai) 個人代理人用的能力基礎設施。環境（OwnTracks + MQTT broker + 圍欄服務 + Bark + watcher hook）建置一次之後，日常使用就是對 Muse 說話：

- 「經過某店提醒我買東西」→ Muse 建好一次性圍欄，你經過時手機響提醒
- 「前方有施工管制，先提醒我」→ Muse 建提前＋到點圍欄、預合成語音，你開車接近時手機自己出聲
- 「我到家了嗎／提醒還在嗎」→ Muse 讀位置與圍欄狀態直接回答
- 事件發生時 Muse 被喚醒接著處理，不用你盯著

這是一套在 Muse 上實際運作的地理通知系統，開源出來給同樣在玩 Muse 深度用法的人參考。核心想法只有一句：

> **手機只負責回報位置，判斷和提醒全部在伺服器端——所以 Muse 隨時能建立、修改、查詢和回應位置通知，不用碰你的手機設定。**

圍欄（geofence）由代理人在伺服器上建立、修改、到期自動清除；你出門前說一句，代理人就把圍欄建好，語音預先合成好，你開車經過時手機自己出聲。

*English summary: server-side geofencing for an AI agent. OwnTracks publishes phone locations over MQTT; a small Python service evaluates fences (hysteresis + cooldown + expiry), syncs waypoints back to the phone, and alerts via Bark — including spoken alerts using Bark's `soundUrl` with a TTS-generated `.caf`. Built for Muse (Secure Vault credential surrogate, watcher hook, system TTS), but the core service runs on any Linux box.*

## 架構

```
iPhone OwnTracks ──MQTT/TLS──▶ MQTT broker ──MQTT/WSS──▶ fence_service.py（Muse VM）
        ▲                                                      │
        │ setWaypoints / clearWaypoints（cmd topic）            │ 進入圍欄
        └──────────────────────────────────────────────────────┤
                                                               ▼
                                          Bark 推播（horn / critical / call）
                                          或 soundUrl 語音 .caf 直接出聲
                                                               │
                                          events.jsonl ──▶ watcher hook ──▶ 代理人
```

三個通道各司其職：

- **OwnTracks + MQTT**：位置上行、waypoint 下行。手機端不用手動建圍欄，伺服器推什麼它就有什麼。
- **Bark**：提醒下行。`critical + volume 8 + call` 讓提醒穿透靜音模式響約 30 秒；語音提醒則用 Bark 的 `soundUrl` 播放預先合成的 `.caf`，手機直接「說話」。
- **events.jsonl + watcher hook**：代理人感知。便宜的腳本每 5 分鐘檢查，沒事就沉默（零 token），有新事件、服務掛掉修不好、或超過 24 小時沒位置才喚醒代理人。

## 不是只有語音廣播：三種能力分開看

容易混淆的是，這套系統其實是三件事疊在一起，通道彼此獨立：

| 能力 | 通道 | 誰用 |
|---|---|---|
| **位置感知** | OwnTracks → MQTT 訂閱 | Muse 直接讀位置與事件，判斷你在哪、到哪了 |
| **位置通知** | 圍欄進入 → Bark 推播 + watcher 喚醒代理人 | 你收到提醒；Muse 同時被喚醒做後續處理 |
| **語音廣播** | Bark `soundUrl` 播放 TTS 合成的 `.caf` | 手機直接出聲，跟 MQTT 無關 |

語音只是通知的一種呈現方式。拿掉語音，位置感知與位置通知照樣成立；拿掉 Bark，Muse 還是能靠 MQTT 訂閱知道你的位置並在事件發生時被喚醒。

**Muse 可以直接使用位置通知**，不只是被動轉發提醒：

- 你用自然語言交代（「經過某店提醒我」「到家前先查明天天氣」），Muse 查證座標、依路線決定半徑、寫入 `fences.json`，圍欄立刻生效，不用你碰手機設定
- 進入圍欄時 watcher hook 喚醒 Muse，它讀 `events.jsonl` 知道你到了哪個點，除了 Bark 提醒，還能接著做事：在聊天室回報、查即時路況再決定下一句廣播、串連下一個圍欄、或依你授權的規則通知其他人
- Muse 隨時能讀最後位置與圍欄狀態回答「我現在在哪附近」「提醒還在嗎」，並誠實標示位置的新舊與 GPS 誤差
- 一次性行程圍欄當晚自動到期清除，Muse 不用記得回來收尾

## 為什麼這樣設計（實測踩過的坑）

- **伺服器端判斷，不用手機原生圍欄**：代理人隨時能建/改/刪圍欄（一次性、當晚到期、去程回程都提醒），不用碰手機。手機原生圍欄建好後就定死，還會在你已經在範圍內時建好而永遠不觸發。
- **遲滯 + 冷卻**：GPS 在圍欄邊界抖動會連續觸發。進入用半徑、離開用「半徑 + max(100 m, 25%)」，加上每圍欄 30 分鐘冷卻，抖動只響一次，真正回程再進來還是會響。
- **waypoint 同步要先 clear 再 set**：`setWaypoints` 只合併不刪除；不先 `clearWaypoints`，刪掉的圍欄會留在手機上繼續跳 OwnTracks 自己的通知。
- **公開 broker 不送 retained 訊息**：所以同步改成「手機有活動（代表它現在連著）就推」，並在發現手機還留著已刪除的 region 時立刻重推，推完用 `waypoints` 查詢驗證收斂。
- **語音是預合成的**：Bark 不朗讀文字。流程是 TTS → ffmpeg 轉 `.caf`（≤30 秒、≤6 MB）→ 上傳公開 URL → Bark `soundUrl` 播放，同時帶 `sound=horn` 當下載失敗備援。檔名每次唯一，避免 Bark 用 URL 快取播到舊片段；語音不加 `call`，不然會循環播放。
- **開車提醒分兩段**：寬半徑的「提前提醒」圍欄先語音預告（例如 1 km 外），窄半徑的「到點」圍欄再確認。依經過地點觸發，不依時間——像導航一樣。
- **店在巷子裡時半徑要放大**：圍欄中心是店家地址，但你開車走的是大馬路，半徑要涵蓋你實際經過的路線，提醒才會在還來得及靠邊時響。
- **一次性圍欄自己消失**：`expires_at` 到期後評估跳過、檔案自動清除，不會隔天還留在清單裡。

## 快速開始

完整步驟見 [docs/SETUP.md](docs/SETUP.md)，Muse 專屬部分（Bark 金鑰進 Secure Vault、watcher hook、代理人工作流）見 [docs/muse-integration.md](docs/muse-integration.md)，隱私與安全取捨見 [SECURITY.md](SECURITY.md)。分享給朋友時，直接把 [docs/paste-to-your-muse.md](docs/paste-to-your-muse.md) 裡那段貼給對方的 Muse 即可。

```bash
git clone https://github.com/chiwahwah-agentlink/muse-agentlink-starter.git
cd muse-agentlink-starter/muse-owntracks-bark-voice
python3 tests/test_evaluator.py          # 先跑合成測試（不連網、不發推播）
cp examples/config.example.json ~/workspace/owntracks/config.json   # 填 broker 與 topic secret，chmod 600
cp examples/fences.example.json ~/workspace/owntracks/fences.json   # 改成你的地點
bash install-service.sh                  # 建 venv、裝 systemd 服務、啟動
```

語音廣播單獨試：

```bash
python3 src/voice_broadcast.py "前方施工管制，請減速慢行" --dry-run   # 只合成轉檔
GITHUB_TOKEN=... GITHUB_REPO=you/voice-clips \
  python3 src/voice_broadcast.py "前方施工管制，請減速慢行"          # 上傳 + Bark 出聲
```

## 檔案導覽

| 路徑 | 用途 |
|---|---|
| `src/fence_service.py` | 核心服務：MQTT 訂閱、圍欄評估、waypoint 同步、Bark 發送、到期清除 |
| `src/bark_send.py` | 獨立版 Bark 發送（金鑰走環境變數） |
| `muse/bark_send_muse.py` | Muse 版 Bark 發送（金鑰在 Secure Vault，程式只拿 surrogate） |
| `src/voice_broadcast.py` | TTS → CAF → 上傳 → Bark `soundUrl` 語音管線 |
| `src/push_waypoints.py` / `src/wp_check.py` | 手動推送 waypoint / 驗證手機 region 收斂 |
| `hooks/owntracks-watch.sh` | Muse watcher hook：腳本盯、變化才喚醒代理人 |
| `systemd/` + `install-service.sh` | 服務安裝與 VM 更換後的復原路徑 |
| `examples/` | config / fences / OwnTracks `.otrc` 範例（全是佔位符） |
| `tests/test_evaluator.py` | 圍欄評估合成測試（一次性、抖動、冷卻、到期、語音傳遞） |

## 授權

MIT，見 [LICENSE](LICENSE)。OwnTracks、Bark、Muse 為各自專案/產品，本 repo 與其官方無隸屬關係。
