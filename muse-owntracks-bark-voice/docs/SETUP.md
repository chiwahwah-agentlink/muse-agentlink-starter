# 安裝步驟

## 0. 你需要

- iPhone：[OwnTracks](https://owntracks.org/) 與 [Bark](https://bark.day.app/) 兩個 App
- 一台常駐的 Linux（Muse 的 VM，或你自己的伺服器）跑 `fence_service.py`
- 一個 MQTT broker：自己的（推薦，見 SECURITY.md）或公開 broker（先跑通再說）
- `ffmpeg`（語音轉 CAF 用）

## 1. 決定 topic 與 secret

位置資料的保護方式取決於 broker。用公開 broker 時，任何人都能訂閱猜得到的 topic，所以 topic 裡要放一段 128-bit 隨機 secret：

```bash
openssl rand -hex 16   # 這串就是 topic_secret，只放進 config 與手機設定，永不進 git/聊天
```

Topic 佈局（`<secret>` 為上一步的值）：

- 手機發佈位置：`owntracks/<secret>/<userId>/<deviceId>`
- 服務訂閱：`owntracks/<secret>/#`
- 服務下指令給手機：`owntracks/<secret>/<userId>/<deviceId>/cmd`

用自己的 broker 時一樣保留 secret 當縱深防禦，再加上帳號密碼與 ACL。

## 2. 設定手機 OwnTracks（只做一次，之後新增地點不用再碰手機）

順序很重要，下面每一步都是實測踩過的坑：

1. **先開外部設定開關，再匯入**：OwnTracks →（左上角 ⓘ）→ Settings → Remote Control → 開啟 **Allow external configuration**。沒先開就打開 `.otrc` 檔會被拒絕，跳出「URI or file configuration not allowed」——這不是設定檔壞了，開了開關再重新打開檔案即可。
2. **準備 `.otrc`**：把 [examples/owntracks.otrc.example.json](../examples/owntracks.otrc.example.json) 複製一份，填入 broker host、secret、userId、deviceId，存成 `.otrc` 傳到手機（檔案 App、AirDrop、email 附件都可以）開啟匯入。必填欄位缺一不可：
   - `userId`、`username`（兩者都填同一個值）、`deviceId`：缺 user/device ID 時 OwnTracks 不會發佈位置，表面上看起來像連不上。
   - `pubTopicBase`：`owntracks/<secret>/<userId>/<deviceId>`，手機從這裡發佈位置。
   - `subTopic`：**結尾必須是 `/cmd`**（`owntracks/<secret>/<userId>/<deviceId>/cmd`）。寫成 `owntracks/<secret>/#` 看起來更寬鬆，但手機不會處理遠端指令，waypoint 永遠同步不進去——這是最難查的一個坑，因為其他開關看起來都正常。
   - `cmd: true`、`remoteConfiguration: true`、`allowRemoteLocation: true`、`cleanSession: false`：遠端指令與離線補送相關，一併打開。
   - 手機走原生 MQTT/TLS（port 8883）。broker 若只開 WebSocket，手機端要選支援的傳輸方式。
3. **位置權限**：給「永遠」＋「精確位置」。移動中約每 20–30 秒回報一次、靜止約 3 分鐘一次是正常節奏——這決定了提醒的即時性上限：高速移動時圍欄半徑要留足夠提前量。
4. **驗證匯入成功**：伺服器端 `tail locations.jsonl` 看到新位置進來；再跑 `wp_check.py` 並開著 OwnTracks，確認手機 region 清單與伺服器圍欄一致（`VERIFIED`）。同步清除在手機連著（例如 App 開著）時最可靠，背景短暫連線可能錯過推送，服務會在手機下次活動時自動重推。

匯入後手機會開始發佈位置。注意：手機自己也存一份軌跡，伺服器讀到的是 MQTT 送達的那份；離線期間的點會在重連後補送。之後新增、修改、刪除地點都由伺服器推 waypoint，**不用再匯入設定檔**。

## 3. 設定 Bark

1. 打開 Bark App，首頁的個人 URL 形如 `https://api.day.app/<key>/`，中間那段就是 device key。
2. 在 Bark 設定裡開啟 **Critical Alerts（重要警告）** 權限，否則 `level=critical` 會被降級成一般通知，穿透不了靜音模式。
3. 金鑰的保管方式二選一：
   - **Muse**：註冊成 custom connector，金鑰進 Secure Vault（見 [muse-integration.md](muse-integration.md)）。
   - **獨立伺服器**：放進 chmod 600 的 EnvironmentFile 用 `BARK_DEVICE_KEY` 傳入，永不寫進程式或 git。

先手動驗證一則：

```bash
# Muse 版
python3 muse/bark_send_muse.py --title '測試' --body 'Bark 連接測試' \
  --sound alarm --level critical --volume 8
# 獨立版
BARK_DEVICE_KEY=<key> python3 src/bark_send.py --title '測試' --body 'Bark 連接測試' \
  --sound alarm --level critical --volume 8
```

成功回應形如 `{"code": 200, "message": "success", ...}`。「API 回 200」只證明 Bark 伺服器收下，不證明手機響了——第一次請親眼/親耳確認。

## 4. 設定服務

```bash
mkdir -p ~/workspace/owntracks
cp examples/config.example.json ~/workspace/owntracks/config.json
cp examples/fences.example.json ~/workspace/owntracks/fences.json
chmod 600 ~/workspace/owntracks/config.json
# 編輯 config.json：broker_host/port、transport、topic_secret、topic、user/device
# 編輯 fences.json：你的地點（格式見範例；lat/lon 用地圖查證過的座標，不要猜）
bash install-service.sh
systemctl status owntracks-fence
journalctl -u owntracks-fence -f   # 看到 connected rc=Success 就是連上了
```

傳輸方式的選擇：

- 一般伺服器：`transport: "tcp"`，port 8883。
- Muse VM：出口走 HTTP CONNECT proxy，MQTT 要跑 WSS——`transport: "websockets"`、`ws_path: "/mqtt"`、broker 的 WSS port（例如 EMQX 公開 broker 是 8084）。proxy 從環境變數 `all_proxy` 讀，`install-service.sh` 會把它寫進 `proxy.env`（chmod 600）給 systemd 用。

## 5. 驗證整條鏈（不要只看「已送出」）

依序驗證，每一步分開確認：

1. **位置有進來**：`tail ~/workspace/owntracks/locations.jsonl`，走動時有新行。
2. **waypoint 有同步**：`python3 src/wp_check.py`，開著 OwnTracks 等它印 `VERIFIED`（手機 region 清單與伺服器圍欄一致）。
3. **圍欄會觸發**：先用 `OWNTRACKS_DRY_RUN=1` 跑服務或跑 `python3 tests/test_evaluator.py` 驗邏輯；再建一個你家附近的一次性測試圍欄，實際走進去，確認 Bark 響、且 `events.jsonl` 有一筆 enter。
4. **語音會出聲**：`python3 src/voice_broadcast.py "測試語音廣播" --dry-run` 先驗合成；再正式送一則，鎖屏狀態下確認真的聽到聲音（不是只看到通知）。

## 6. 日常使用模式

- **採買提醒**：一次性圍欄，半徑 300–350 m（涵蓋大馬路），`bark_call` 預設 true 響約 30 秒。
- **開車路況**：兩個圍欄一組——提前圍欄（半徑 ~1 km，語音預告）+ 到點圍欄（半徑 ~300 m，語音或文字確認）；一次性、當晚 `expires_at` 到期；去程回程都會經過的點用 `persistent: true` 加到期時間，冷卻 30 分鐘避免重複吵。
- **語音預合成**：已知地點的句子出發前先合成好上傳，URL 寫進圍欄的 `bark_sound_url`、`bark_call: false`；臨時句子才即時合成（TTS 約數秒 + 上傳數秒，開車即時廣播來得及，但提前量要算進去）。

## 疑難排解

- **匯入 `.otrc` 被拒（URI or file configuration not allowed）**：Allow external configuration 沒先開。開了再重新打開檔案。
- **手機不發佈位置**：`userId`/`username`/`deviceId` 缺了任何一個都不發佈，先檢查 `.otrc` 欄位齊全。
- **waypoint 同步不進手機、遠端指令沒反應**：檢查 `subTopic` 結尾是不是 `/cmd`（寫成 `#` 不行），以及 `cmd`/`remoteConfiguration` 是否開啟。
- **刪了圍欄手機還跳通知**：waypoint 沒同步。`setWaypoints` 只合併；確認服務有在手機活動時推 clear+set，或手動跑 `wp_check.py`。
- **圍欄連續觸發好幾次**：GPS 邊界抖動。遲滯與 30 分鐘冷卻已內建；若還發生，檢查半徑是否太小或中心座標偏了。
- **Bark 有通知但沒聲音/沒語音**：critical 權限沒開、或 `soundUrl` 下載失敗退回 `sound`。檢查 URL 是否公開可下載、結尾 `.caf`、≤30 秒 ≤6 MB；檔名是否跟舊片段重複被快取。
- **位置很久沒更新**：OwnTracks 背景權限、手機是否連上 broker、broker 是否擋了連線。watcher hook 會在超過 24 小時沒位置時喚醒代理人提醒你。
- **OwnTracks 自己的橫幅通知很吵**：那是手機本地通知，跟 Bark 無關；iOS 設定 → OwnTracks → 通知關閉即可，不影響位置回報與 Bark。
