# Muse 整合

建構這個環境的目的，是讓你的 Muse 獲得「調用位置通知」的能力：之後你用自然語言交代，Muse 自己建立圍欄、等待事件、發出文字或語音提醒、並在事件發生時接著處理——像多了一個它能隨時呼叫的工具，而不是多一個你要手動維護的 App。

| 你說 | Muse 調用的能力 | 底層機制 |
|---|---|---|
| 「經過某店提醒我」 | 建立一次性位置通知 | 查證座標 → 寫入 `fences.json` → waypoint 同步到手機 |
| 「開車接近施工點先語音提醒」 | 建立語音位置通知 | 提前＋到點圍欄組 → TTS 預合成 → Bark `soundUrl` |
| 「把那個提醒取消／改半徑」 | 修改或刪除通知 | 改 `fences.json`，手機 region 自動收斂 |
| 「我現在在哪附近」 | 查詢位置狀態 | 讀 `locations.jsonl` 最後一筆（標示時間與精度） |
| （你什麼都不用說） | 事件回應 | watcher hook 喚醒 → 讀 `events.jsonl` → 回報或接著做事 |

這套系統在 Muse 上跑的關鍵，是把「金鑰、喚醒、語音」三件事都接到 Muse 的原生機制上，讓代理人能全自動運作、你開車時不用按任何允許。

## 1. Bark 金鑰進 Secure Vault（custom connector）

不要把 Bark device key 寫進程式、設定檔或環境變數。註冊成 Muse custom connector，程式只拿到 surrogate（`hsurr:`），Muse 在核准的請求送往註冊 host 時才換上真金鑰：

```json
{
  "provider": "bark-push",
  "auth_scheme": "api_key",
  "placement": "query_param:device_key",
  "api_hosts": ["api.day.app"]
}
```

實測筆記：金鑰放 URL path segment 時 surrogate 沒有被換上，改放 `device_key` query 參數才通。發送 helper 就是 [muse/bark_send_muse.py](../muse/bark_send_muse.py)，服務透過 `BARK_SEND_CMD` 呼叫它（systemd unit 已預設）。

同理，語音片段的上傳也走「已批准的通道」：把 `VOICE_UPLOAD_CMD` 指向一個用既有 GitHub 連接上傳檔案的 helper，合成→上傳→Bark 全程不跳批准卡片。若每次上傳都要你按允許，開車廣播就廢了——這是設計時第一個要解的問題。

## 2. Watcher hook：腳本盯，變化才喚醒

不要用排程每 5 分鐘叫醒代理人檢查（token 燃燒）。[hooks/owntracks-watch.sh](../hooks/owntracks-watch.sh) 是 Muse watcher hook：

- 服務掛掉 → 腳本自己重跑 `install-service.sh` 修復，修好只記 log；修不好才喚醒代理人。
- `events.jsonl` 有超過 watermark 的新事件 → 喚醒代理人處理（例如在聊天室簡短回報「已提醒」），代理人處理完更新 watermark。
- 超過 24 小時沒位置更新 → 每天最多喚醒一次提醒你檢查手機。
- 其餘時間 silent，零 token。

把 hook 註冊成約每 5 分鐘執行一次即可。先用 dry-run 分別驗證「健康時沉默」與「有新事件時喚醒」兩種情況再正式啟用。

## 3. 語音：Muse 系統 TTS

預設 `TTS_CMD` 用 Muse 系統語音（`/opt/hatch/bin/tts speak --language zh`），合成一句約數秒，台灣口音、不用另外裝模型。想換聲音或語言，改 `TTS_CMD` 模板即可（任何能寫出音檔的 TTS 都行，後面 ffmpeg 轉 CAF 的步驟不變）。

選 TTS 時實聽實測，不要只看規格：口音對不對、合成要幾秒，都直接決定開車時能不能用。

## 4. 代理人工作流（建議寫進你的常設規則）

- **通知分級**：重要或開車相關 → Bark 語音；其他 → 文字；深夜自動降級文字。不要所有事情都響喇叭。
- **地點通知預設**：Bark horn + critical + volume 8 + call（約 30 秒），外加聊天室一句簡短回報。
- **出門前建圍欄**：你說行程，代理人查證座標與路況、建一次性圍欄（提前 + 到點）、預合成語音、設當晚到期；回程會經過的點 persistent 到當晚為止。
- **半徑依路線調整**：地點在巷子裡就放大半徑涵蓋大馬路；高速路段提前圍欄要更寬（位置回報間隔 20–30 秒，100 km/h 下一格就是 600–800 m）。
- **驗證分三層講**：已送出（API 200）≠ 已收到（手機跳通知）≠ 已播放（真的出聲）。回報時講清楚驗到哪一層。
- **自動做了什麼就回報什麼**：建了哪些圍欄、半徑多少、何時到期、語音內容是什麼，一次講完。

## 5. Muse 直接使用位置通知

MQTT 訂閱給 Muse 的不只是「發提醒的時機」，而是完整的位置感知能力。語音廣播是 Bark 那一側的呈現方式，與 MQTT 無關；即使不用語音，下面這些都成立：

- **建圍欄**：使用者用自然語言交代地點與事項，Muse 查證座標（不要猜）、依實際路線決定半徑（店在巷子裡就放大涵蓋大馬路、高速路段提前量要夠）、寫入 `fences.json` 並設到期。服務下一次評估就生效，waypoint 會在手機活動時自動同步。
- **事件後續處理**：watcher 喚醒後，Muse 讀 `events.jsonl` 的新事件（哪個圍欄、距離、時間），除了確認 Bark 已送，還能依常設規則接著做事：聊天室簡短回報、查即時資訊再決定是否追加廣播、建立下一個地點的圍欄、或在授權範圍內通知其他聯絡人。處理完更新 watermark，避免重複喚醒。
- **查詢狀態**：讀 `locations.jsonl` 最後一筆與 `fences.json`/`state.json`，回答目前位置、圍欄是否還啟用、是否已觸發。回報時標示位置時間與 GPS 精度（`acc`），過舊的位置要明說，不要假裝即時。
- **行程型通知**：出門前一次建好整條路線的圍欄組（提前預告＋到點確認、去程回程、當晚到期），途中 Muse 只在事件發生時被喚醒，不用全程盯著位置燒 token。

位置資料只留在資料目錄（見下），Muse 對外溝通時不要把精確座標或軌跡帶出去，除非使用者明確要求。

## 6. 資料放哪

- 程式：這個 repo（可公開）。
- 資料：`~/workspace/owntracks/`（config、fences、state、events、locations）——**永遠不進 git**。代理人讀 events、改 fences 都在這裡。
- VM 被更換時：重跑 `install-service.sh` 復原服務；資料目錄在持久儲存上，不受影響。
