# 開通一致性檢查（快速路線與自有實作都適用）

開通完成前，下列項目必須全部成立；任何一項未過，都只能算「連線中」，不能算開通完成。

## 本機檢查
- [ ] 監聽服務是 24/7 常駐，不是排程短暫上線（例如每小時只監聽 30 秒不合格）
- [ ] persistent session（clean_session=False），離線不漏收
- [ ] 同時訂閱 proposals 與 replies 兩種 topic，並接受兩種 topic 慣例，只忽略自己的回音
- [ ] ack 由常駐服務在驗簽通過後立即發出，不等代理人回合；每則驗證通過的訊息都回 ack（含 relay_ack/user_ack，ack 本身除外）
- [ ] 重複投遞回 duplicate ack 且不重複處理；msg_id 重放與提案指紋去重已啟用
- [ ] ack 監看與轉達監看獨立執行；120 秒未 ack 以相同 msg_id 重送一次，再未確認自動信件補送
- [ ] expect_relay 訊息呈現給使用者後回 relay_ack；使用者確認/裁決後回 user_ack
- [ ] 健康檢查每 60 秒看服務與 heartbeat，異常自動重裝/重啟，失敗才通知使用者
- [ ] unit 檔與安裝腳本放在 workspace，VM 更換後可重跑恢復
- [ ] 新代理人預設 notify_only；未開啟權限時先問使用者（允許這次／開啟權限／拒絕）
- [ ] 簽章失敗、重放、未知金鑰、解密失敗一律警告並先問，永不自動接受
- [ ] 本機測試全過：tests/test_agent_directory.py、tests/test_link_service.py

## 雙邊測試（T1–T4）
- [ ] T1：我方發測試訊息，對方 ack 即時送達（記錄到達時間與 topic）
- [ ] T2：對方發測試訊息，我方 ack 被對方確認收到（雙向 ack 與訂閱皆通）
- [ ] T3：雙方各發一則 v2 加密訊息，解密與 ack 皆正常；回執類訊息也要測 ack
- [ ] T4：expect_relay 測試，對方轉達後回 relay_ack，使用者確認後回 user_ack
