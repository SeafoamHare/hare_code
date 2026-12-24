# ADR 0014：session 有擁有者，經 WebSocket 只能操作自己的

- 狀態：已採用（第 5 階段計畫 5.5 實作，2026-12-24 在 AKS 上線）
- 日期：2026-12-23

## 背景

沙箱（[ADR 0013](0013-run-commands-in-a-sandbox-pod.md)）隔開了各個 session 的指令，但沒有隔開使用它們的人。
[ADR 0010](0010-remote-connections-have-a-permission-cap.md) 第 6 點假設只有一位使用者，所以任何持有 token 的人都能：

- 對別人的 session 送 `turn.start`，等於借用他的沙箱和 repo。
- 替別人回答核准，而核准是防止模型執行危險指令的主要防線（[ADR 0004](0004-tool-permission-model.md)）。
- 訂閱、恢復別人的 session，讀到整段對話。
- 透過全域記憶影響別人：它會載入每個 session 的 system prompt，一個人存下的內容就成了對另一個人的模型下的指示。

## 決定

1. **擁有者是一個名字，寫在 token 雜湊檔裡。**
   一行是 `<雜湊> <名字>`，同一個名字可以有多個 token。名字只能用小寫英數和 `.`、`_`、`-`，因為它也是目錄名。
   `principal`（雜湊的前 8 碼）仍然用來在 log 裡分辨是哪一把 token，但不當成擁有者：token 會輪替，身分要比憑證活得久。
   只有雜湊的舊格式照常可用，名字就是它的 `principal`。

2. **`session.started` 記下擁有者，恢復時不變。**
   session 檔是唯一的事實來源（[ADR 0005](0005-session-file-is-the-source-of-truth.md)），所以重啟後仍然知道是誰的。
   經 TCP 恢復別人的 session，擁有者還是原來的人。

3. **有名字的連線只碰得到自己的 session。**
   `session.*`、`turn.*`、`tool.approve` 用在別人的 session，一律回 `SESSION_NOT_FOUND`，內容和真的不存在時相同，不透露它存在。
   總覽只有自己的 session，`seq` 也各自編號：共用編號的話，跳號會透露別人正在使用。
   `session.resume` 不指定 id 時，只找自己最近的一個。

4. **TCP 不受限制，留給管理使用。** 它只聽 loopback；在 K8s 上連得到它，就代表已經有 K8s 的權限（[ADR 0008](0008-websocket-and-token-auth.md)）。
   沒有設定 token 的 WebSocket 也不受限制：hare-core 只准它聽 loopback，同一台機器本來就能用 TCP。
   這兩種連線建立的 session 沒有擁有者，有名字的連線看不到它們。

5. **記憶跟著擁有者分開**，放在 `<HARE_MEMORY_DIR>/owners/<名字>`，包含全域與各專案的。看的是 session 的擁有者，不是目前的連線，所以管理者經 TCP 恢復別人的 session 時，用的還是那個人的記憶。
   `HARE_INSTRUCTIONS`、`HARE_SKILLS_DIR` 與規則仍然共用：那是伺服器管理者寫的，不是模型寫的。

6. **判斷集中在 `SessionRegistry` 取得 session 的地方**，那裡一定要傳入連線，所以新增方法時不會漏掉（和 ADR 0010 第 5 點相同）。

7. **`make k8s-token`、`make cloud-token` 用 `TOKEN_NAME` 指定名字，預設 `default`。**
   只換掉這個名字的舊 token，其他名字的保留。沒有名字的雜湊來自只有一位使用者的時候，所以只有替 `default` 產生時才一起換掉；替別人產生時不動它，免得管理者自己被擋在外面。

## 擋得住什麼、擋不住什麼

「擋得住」的前提是 `HARE_SANDBOX=k8s`。沒有沙箱時，模型的指令就在 hare-core 的 Pod 裡，讀得到所有人的檔案，也連得到不受限制的 TCP。

| 情況 | 擋得住嗎 | 靠什麼 |
|---|---|---|
| 持有 token 的人操作、訂閱、恢復別人的 session，或替他回答核准 | 擋得住 | 第 3 點 |
| 用猜的 session id 查出別人有沒有這個 session | 擋得住 | 回覆和不存在時相同 |
| 一個人的模型寫下的記憶，進到別人的 system prompt | 擋得住 | 第 5 點 |
| client 自稱是別人 | 擋得住 | 名字來自 token 雜湊檔，不看 client 的欄位 |
| 某人的 token 外洩 | **只限縮範圍** | 碰不到別人的 session，但能操作那個人的全部 session，直到換掉 token |
| 一個人用完沙箱名額或 LLM 額度，影響別人 | **擋不住** | `HARE_SANDBOX_MAX` 由所有人共用，沒有個別配額 |
| MCP server 的狀態在使用者之間共用 | **擋不住** | 整個 hare-core 共用一組 server；預設沒有設定任何 server |
| 能連到 TCP 的人操作所有 session | **擋不住** | 刻意的，見第 4 點 |

## 考慮過的其他做法

- **綁定 `principal`**：不用改檔案格式，但 `make cloud-token` 每次都換新 token，輪替一次就再也接不回自己的 session。
- **現在就做 OIDC**：ADR 0008、0010 把它排在第 5 階段。它解決的是「怎麼發身分」，和沙箱無關；有了擁有者之後，OIDC 只是換一個名字的來源，所以延到第 6 階段。
- **別人的 session 回「沒有權限」**：比較好懂，但等於告訴對方這個 id 存在。
- **總覽在送出前過濾同一串事件**：實作較少，但 `seq` 會跳號。
- **每個人一個 hare-core**：隔離更徹底，但資源、部署與 LLM 金鑰都要乘上人數。

## 影響

- **沒有擁有者的舊 session 只能經 TCP 恢復。** 在這之前經 WebSocket 建立的也一樣；檔案裡沒有記錄是誰的，不能猜。
- **以前存的記憶不會自動搬移。** 要給某個人繼續用，就把 `global/`、`projects/` 移到 `owners/<名字>/` 底下。
- **雜湊檔有了名字之後，舊版的 hare-core 讀不懂，會拒絕啟動。** 要先部署新版再換 token；退回舊版時，要先把名字拿掉。
- **協定**：`session.started`、`session.resumed` 多了 `owner`。
- 取代 [ADR 0010](0010-remote-connections-have-a-permission-cap.md) 第 6 點。

刻意延後：

| 延後的事 | 什麼時候需要 |
|---|---|
| OIDC／SSO | 使用者多到不適合手動發 token（第 6 階段） |
| 依身分或角色給不同的上限、每人的配額 | 使用者需要不同的權限或用量時（第 6 階段） |
| 把 session 分享給另一個人 | 有人需要時 |
