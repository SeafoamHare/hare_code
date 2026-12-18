# ADR 0005：session 檔是對話的唯一事實來源，歷史從事件重建

- 狀態：已採用
- 日期：2026-12-15（2026-12-18 從設計文件整理成 ADR）

## 背景

模型看到的對話歷史只在記憶體裡，hare 一關就沒了。要能接著上次的對話，就得把它存下來。
同時，`JsonlRecorder` 已經把每個事件逐行寫進 session 檔，給 `hare replay` 用，裡面幾乎有歷史的全部內容。

後來的功能也會改變歷史：context 快滿時要壓縮，subagent 有自己的對話。這些也要決定記在哪裡。

## 決定

1. **不另外存歷史。** 恢復時讀 session 檔的事件，照 agent loop 的規則重新算出歷史（`agent/resume.py`）。
2. **session 檔只追加，不改寫。** 壓縮也是一筆事件（`history.cleared`、`history.compacted`）：重建時在同一個地方再做一次，原文仍然留在檔案裡。
   唯一的例外是當機時只寫到一半的最後一行，恢復前會截掉。
3. **一個 session 一個檔，subagent 也寫在裡面。** subagent 的事件帶著 `agent` 欄位；重建歷史時只看根 agent 的事件。
4. **同一時間只有一個行程能寫。** 打開檔案的行程持有檔案鎖，直到關閉。
5. **恢復的是對話，不是授權，也不是當時的環境。** 「這個 session 不再問」的同意要重新給；規則、指示、記憶和 skill 用現在的版本。

## 考慮過的其他做法

- **另開一個歷史檔**：會有兩個事實來源，當機時可能只寫進其中一個，恢復時要先決定信哪個；工具輸出裡的敏感內容也會多存一份。
- **讓 loop 直接用重建規則維護歷史**：執行和恢復就一定一致，但 loop 的每個分支都要改寫，風險比恢復這個功能本身還大。
- **壓縮時改寫 session 檔**：失去原文，`hare replay` 和事後查證都需要完整的紀錄。
- **`history.compacted` 帶整份壓縮後的歷史**：每次壓縮都多存一份；只記摘要和保留的起點，就能算出同一份結果。
- **每個 subagent 一個檔**：要看一次完整的工作，得把好幾個檔對起來。

## 影響

- **凡是會改變歷史的事，都必須是一筆事件。** 直接改記憶體裡的歷史、卻沒有送出事件，恢復後的對話就會不同。
- **重建規則必須和 loop 一致。** 測試會比對同一次執行中 `rebuild_history(紀錄)` 和 `runner.history`，兩者必須相等；改 loop 的規則時，兩邊要一起改。
- **事件格式要維持相容。** 移除或修改欄位會讓舊的 session 檔無法恢復。沒有 `session.started` 的舊檔只能用 `hare replay` 看。
- **session 檔含有敏感內容**，例如工具讀到的檔案全文，所以新建的檔案權限是 0600。送給 client 的事件則是截短過的（[ADR 0003](0003-push-events-as-notifications.md)），不能拿來重建歷史。
- **hare-core 綁在本機磁碟上。** 要跑多個副本，或在重新部署後保留 session，就得先決定 session 檔放在哪裡、檔案鎖用什麼取代。

細節見 [session-resume](../design/session-resume.md)、[compaction](../design/compaction.md#7-事件與恢復)、
[subagents](../design/subagents.md#7-事件session-檔與恢復)。
