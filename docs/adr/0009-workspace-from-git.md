# ADR 0009：遠端 session 的 workspace 由 hare-core 從 git clone

- 狀態：已採用（第 3 階段計畫 5.5 實作）
- 日期：2026-12-21

## 背景

`session.create` 的 `workspace` 是 hare-core 檔案系統上的絕對路徑，由 client 送來，通常是 client 的 cwd（[總計畫](../design/cloud-native.md) B6）。
client 和 hare-core 在同一台機器時，這沒有問題；在第 1、2 階段，它變成「hare-core 那邊的路徑」：
compose 掛載 `./` 到 `/workspace`，K8s 由 initContainer 把一個 repo clone 到 `/workspace/repo`，整個 Pod 的 session 共用它（[ADR 0007](0007-run-hare-core-on-kubernetes.md)）。

第 3 階段讓另一台機器上的 `hare chat` 經 WebSocket 連進來（[ADR 0008](0008-websocket-and-token-auth.md)），這個設計就出現兩個問題：

1. **client 的 cwd 在 hare-core 那邊不存在**，遠端使用者也不知道 hare-core 的檔案系統長什麼樣子。
2. **任意路徑等於任意讀寫。** 遠端連線若能把 `workspace` 指到 `/data`，模型就能讀寫其他 session 的紀錄、任務和記憶。

總計畫 §7 留下的待決定事項是：每個 session 從 git clone，還是上傳壓縮檔。

## 決定

1. **`session.create` 新增 `repo: {url, ref}`，和 `workspace` 只能擇一。**
   hare-core 把 repo clone 到 clone 根目錄下、以 session id 命名的目錄，那個路徑就是 session 的 workspace；路徑由 hare-core 決定，client 不能指定。
   `ref` 可以是分支、tag 或 commit，空白代表遠端的預設分支。沒有設定 clone 根目錄的 hare-core 不接受 `repo`。
   哪些連線只能用 `repo`、不能用 `workspace`，是授權的問題，見 [ADR 0010](0010-remote-connections-have-a-permission-cap.md)。
2. **clone 完成才回應 `session.create`。**
   第 3 階段計畫的 M14 在 Pod 裡量到中型 repo 約 2 秒、大型約 13 秒，同步就夠了。clone 以非同步子行程執行，不擋住其他連線，並且有逾時。
3. **session 檔記下 clone 的來源。** 除了 workspace 路徑，也記下 `repo` 的 `url`、`ref` 和實際 checkout 的 commit。
   在 workspace 裡跑 `git diff <commit>`，就看得出模型改了什麼，即使 `ref` 是之後會移動的分支。
4. **`session.resume` 沿用記下的 workspace，不重新 clone。** 模型沒提交的修改都還在，對話能接著做。
   repo 目錄不見了時，恢復失敗並說明原因，不悄悄重新 clone 一份。
5. **clone 是 hare-core 代替遠端使用者執行的外部程式，必須守住這幾條原則：**
   - **只用 https。** 不接受其他協定，submodule 與重新導向也一樣；網址不能帶帳號密碼，因為網址會寫進 session 檔和 log。
   - **輸入不能變成 git 的選項或設定。** 檢查 `url` 與 `ref` 的格式，並放在 `--` 之後；不讀 Pod 裡任何 git 設定檔。
   - **git 拿不到 hare-core 的祕密。** 環境變數和 bash 工具用同一份白名單，API 金鑰不傳給 git。
   - **不執行 repo 裡的任何東西。** 不 clone submodule，clone 後也不跑任何安裝指令。
   - **要嘛完整、要嘛沒有。** 失敗、逾時或 hare-core 關機時，不留下一半的 repo，也不建立 session 檔。
   具體的參數、環境變數和錯誤分類見[第 3 階段計畫 3.6](../design/cloud-native-phase3.md#36-workspace每個-session-從-git-clone)。
6. **repo 的內容是不受信任的輸入。**
   repo 裡的 `HARE.md` 和 `.hare/skills` 仍然會載入，因為那正是專案給 agent 的說明；但它們只是給模型看的文字，不能放行任何呼叫（[ADR 0004](0004-tool-permission-model.md) 第 4 點）。
   權限規則與 MCP server 只從 `/etc/hare` 讀，repo 裡的檔案改不了它們，這一點要有測試保護。
   repo 的作者仍然能對模型下指示（prompt injection），這是 ADR 0010 把遠端的 `bash`、`write` 上限預設為 `ask` 的理由之一。
7. **不做自動清理。** session 關閉後 workspace 保留，`--resume` 才接得回來。磁碟滿了時 clone 失敗並說明原因，手動清理的方法寫進 RUNBOOK。
   保留期限等第 6 階段 session 外部化時一起設計。

## 擋得住什麼、擋不住什麼

| 情況 | 擋得住嗎 | 靠什麼 |
|---|---|---|
| 遠端連線把 workspace 指到 `/data` 或 `/` | 擋得住 | `repo` 的路徑由 hare-core 決定；WebSocket 不接受 `workspace`（ADR 0010） |
| 用 `file://`、`ssh://`、`ext::` 讓 hare-core 讀本機檔案或執行指令 | 擋得住 | 只用 https |
| 用以 `-` 開頭的 `ref` 或 URL 注入 git 選項 | 擋得住 | 輸入檢查，並放在 `--` 之後 |
| git 拿到 API 金鑰 | 擋得住 | 環境變數白名單 |
| 帳號密碼寫進 session 檔或 log | 擋得住 | 網址不能帶帳密 |
| clone 失敗留下一半的 repo | 擋得住 | 先 clone 到暫時目錄，失敗就整個刪掉 |
| repo 裡的檔案改變權限規則或加入 MCP server | 擋得住 | 規則與 MCP 設定只從 `/etc/hare` 讀 |
| repo 的 `HARE.md` 或 skill 叫模型做壞事 | **擋不住，只能攔下來** | 遠端預設 `ask`，每次執行或寫入都要人同意（ADR 0010） |
| 巨大的 repo 或很多 session 佔滿磁碟 | **擋不住** | 只有逾時，沒有大小上限；錯誤訊息說明磁碟不足，RUNBOOK 寫手動清理 |
| 一個 session 的指令改到另一個 session 的 repo | **擋不住** | 同一個 Pod、同一個 PVC（ADR 0007）。打開沙箱後擋得住：每個沙箱只掛載自己的 repo（[ADR 0013](0013-run-commands-in-a-sandbox-pod.md)） |
| clone 私人 repo | 不支援 | 憑證的保管與傳遞留到第 6 階段 |

## 考慮過的其他做法

- **client 上傳 workspace 的壓縮檔**：client 端不用有 git，也能帶沒提交的修改。但要新增大型二進位訊息、上傳大小與解壓縮的防護（路徑穿越、壓縮炸彈），session 結束後模型改了什麼也只能再下載整包比較。coding agent 實際上就是在操作一個 repo，clone 下來可以直接用 `git diff`。
- **繼續共用 initContainer clone 的一個 repo**：多個 session 同時改同一份檔案，也無法讓不同 session 用不同的 repo 或分支。
- **讓遠端連線指定路徑，但限制在 `/workspace` 底下**：還是要靠別的方式把檔案放進那個目錄，而且要處理符號連結與 `..`；有了 `repo`，路徑由 hare-core 自己決定，就不需要這種檢查。
- **淺層 clone（`--depth 1`）**：clone 比較快，但模型常用 `git log`、`git blame` 了解程式。M14 量到的完整 clone 時間可接受，所以不做；之後需要時再改成選項。
- **每次 `resume` 重新 clone**：可以保證 workspace 乾淨，但會丟掉模型沒提交的修改，和恢復對話的目的相反。
- **先回應、再用事件回報 clone 進度**：client 要多處理一種「session 已建立、但還不能開始對話」的狀態。M14 的數字還不需要，所以延後。

## 影響

- **協定**：`session.create` 多了 `repo`，和 `workspace` 擇一；`session.started` 多了 clone 的來源。兩者都是新增的欄位，舊 client 不受影響。
- **新增設定**：hare-core 的 clone 根目錄與 clone 逾時；client 的 `hare chat --repo`。名稱與預設值見第 3 階段計畫第 3 節。
- **hare-core 的映像要有 `git`**；第 2 階段的 initContainer 已經用到它，改成由 hare-core 自己執行。
- **移除第 2 階段的 initContainer 與 chart 的 `workspace.git` values**，K8s 裡只剩這一種 clone 方式。兩種並存，使用者分不清模型改的是哪一份。
- **本機 TCP 的用法不變**：沒有 `--repo` 時仍然送 cwd 當 `workspace`，既有的測試和文件都不用改。

刻意延後：

| 延後的事 | 什麼時候需要 |
|---|---|
| 私人 repo 的憑證 | 要讓 agent 操作私人程式碼時（第 6 階段） |
| workspace 的保留期限與自動清理 | session 外部化、多副本時（第 6 階段） |
| repo 大小上限、每個 session 的磁碟配額 | workspace 外部化時（延到第 6 階段）。沙箱沿用同一個 PVC，`subPath` 沒有個別配額（[ADR 0013](0013-run-commands-in-a-sandbox-pod.md) 第 7 點） |
| 把模型的修改推回遠端（commit、push、開 PR） | 需要憑證，與私人 repo 一起 |
| clone 進度事件 | 有 repo 需要超過數十秒才 clone 得完時 |
