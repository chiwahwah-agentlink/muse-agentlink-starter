# 分享給朋友：直接貼給你的 Muse

把下面整段複製，貼給你自己的 Muse，它就會照著建置這套位置通知環境。你本人只需要做手機上的幾個步驟（裝 App、匯入設定、給權限），其餘由 Muse 完成並逐層驗證。

```text
請幫我建一套「位置通知」能力環境，讓你之後能直接調用位置通知：
我用自然語言交代地點和事項，你建立圍欄、等待事件、用文字或語音提醒我，
事件發生時你被喚醒接著處理。不要做成要我手動維護的 App。

實作參考這個開源 repo（已實測運作的版本）：
https://github.com/chiwahwah-agentlink/muse-agentlink-starter/tree/main/muse-owntracks-bark-voice

先完整讀 README.md、docs/SETUP.md、docs/muse-integration.md、SECURITY.md，
再開始。原則：
- 少問但問對：需要我決定的事一次批次問完（例如 broker 用公開的先跑通、
  還是我自己的；提醒要語音還是文字就好；通知強度偏好），其餘你依文件
  預設決定並回報，不要一步一問。
- 吸收建置負擔：能自己做的都做完，只留手機上必須我本人操作的步驟，
  並把那些步驟列成清單一次給我，講清每步為什麼需要我做。
- 秘密永不進聊天、git、log 或公開 repo：topic secret 用 128-bit 隨機產生，
  只放進 chmod 600 的設定檔和手機 .otrc；Bark device key 註冊成 custom
  connector 進 Secure Vault（placement 用 query_param:device_key，
  不要放 URL path），程式只拿 surrogate。
- 不要把我的位置、軌跡、圍欄清單分享給任何人或上傳到公開地方；
  語音片段若放公開 URL，只播非敏感內容、檔名不可猜、定期清理。

建置步驟照 SETUP.md，特別注意我們踩過的坑：
1. 手機先開 OwnTracks → Settings → Remote Control →
   Allow external configuration，再匯入 .otrc；順序反了會被拒絕
   （URI or file configuration not allowed）。
2. .otrc 的 userId、username、deviceId 缺一不可，缺了手機不發佈位置；
   subTopic 結尾必須是 /cmd（寫成 # 的話遠端指令永遠不處理）；
   cmd、remoteConfiguration、allowRemoteLocation 開啟，cleanSession 關閉。
3. 位置權限提醒我給「永遠」＋「精確位置」；Bark 提醒我開 Critical Alerts。
4. 服務端：fence_service 用 systemd 常駐，watcher hook 用腳本盯、
   變化才喚醒你（不要排程輪詢叫醒你檢查，浪費 token）。
5. 語音用你的系統 TTS 合成 → ffmpeg 轉 .caf（≤30 秒、≤6 MB）→
   經已批准通道上傳取得公開 URL → Bark soundUrl 播放，
   同時帶 sound=horn 當下載失敗備援，語音不要加 call（會循環）；
   檔名每次唯一，避免 Bark 用 URL 快取播到舊片段。
   上傳通道要選不用我每次按允許的，否則開車廣播不能用。

完成後逐層驗證，不要只說「已送出」：
① 位置有進來（locations 有新資料）
② waypoint 有同步（手機 region 清單與伺服器圍欄一致）
③ 測試圍欄真的觸發（我實際走進去，Bark 響、事件有記錄）
④ 語音真的出聲（鎖屏狀態下聽到聲音，不是只看到通知）
哪一層還沒驗證就明說，不要宣稱全部完成。

最後把日常用法教我，並確認我的預設偏好後記下來：
- 地點通知預設 Bark horn + critical + volume 8 + call 約 30 秒；
  語音提醒不 loop；重要或開車相關才用語音，其他文字，深夜自動降級文字。
- 一次性行程圍欄當晚自動到期清除；去回程都會經過的點可當天提醒兩次。
- 半徑依我實際經過的路線調整（店在巷子裡就放大涵蓋大馬路；
  高速路段提前圍欄要更寬），開車提醒分提前預告＋到點確認兩段。
- 之後我說「經過某地提醒我」你就直接建圍欄並回報建了什麼、
  半徑多少、何時到期，不用再問我技術細節。
```
