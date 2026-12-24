# ADR 0010：經 WebSocket 的連線，能做的事由伺服器依連線來源設上限

- 狀態：已採用（第 3 階段計畫 5.5 實作）
- 日期：2026-12-21

## 背景

ADR 0008 讓持有 token 的人從叢集外連進來，但 token 只回答「是誰」，不回答「能做什麼」（[ADR 0008](0008-websocket-and-token-auth.md)）。
到目前為止，任何連上 hare-core 的 client 都能做三件危險的事：

1. **`session.create` 指定任意的 `workspace` 絕對路徑。** 指到 `/data`，模型的 `read_file`、`write_file`、`bash` 就能讀寫其他 session 的紀錄、任務和記憶。
2. **把 `bash`、`write` 設成 `allow`。** 使用者核准是防止模型執行危險指令的唯一防線（[ADR 0004](0004-tool-permission-model.md)），而 client 自己就能把它關掉。
3. **對任何 session 送 `tool.approve`、訂閱所有 session。**

在本機，這些風險已經被接受：能連上 `127.0.0.1` 的程式，本來就能以使用者的身分執行指令（[ADR 0002](0002-tcp-ndjson-transport.md) 的 S3 修訂）。
從遠端連進來時，情況不同：

- 遠端 session 的 workspace 是別人的 repo（[ADR 0009](0009-workspace-from-git.md)）。repo 裡的 `HARE.md` 和 skill 會載入，等於讓 repo 的作者能對模型下指示（prompt injection）。
- token 可能外洩。外洩的 token 若能建立 `bash: allow` 的 session，就等於叢集裡一個不需要核准的遠端 shell。

## 決定

1. **權限依連線的來源決定，由伺服器判斷。**
   來源是接受這條連線的監聽器（TCP 或 WebSocket），不看 client 送來的任何欄位。
   TCP 只聽 `127.0.0.1`，能連的只有 Pod 裡的行程與經 K8s API 驗證的 `port-forward`（[ADR 0007](0007-run-hare-core-on-kubernetes.md)），所以維持現在的權限；WebSocket 受下面的限制。
2. **WebSocket 不能指定 `workspace` 路徑，只能用 `repo`。** 路徑由 hare-core 決定（ADR 0009）。
3. **`bash`、`write` 的模式有上限，預設 `ask`。**
   上限是伺服器設定（`HARE_REMOTE_BASH_MAX`、`HARE_REMOTE_WRITE_MAX`），套在**最後生效的模式**上，不只是 client 要求的值：伺服器預設（`HARE_BASH`、`HARE_WRITE`）或 session 檔記下的模式是 `allow` 時，遠端也只拿得到上限。
   上限只會收緊，不會放寬：ADR 0004 的拒絕規則照樣優先，`deny` 的工具不會因為上限是 `ask` 而變成可以問。
4. **`session.resume` 一樣受限。** 經 WebSocket 恢復時，模式套用上限；記下的 workspace 必須在 clone 根目錄底下，否則拒絕。
   不然恢復一個本機建立、workspace 指向任意路徑或設成 `allow` 的 session，就能繞過第 2、3 點。
5. **判斷集中在 `SessionRegistry` 一個地方**，建立與恢復 session 都經過它，不散在各個 handler。
6. **這一階段假設只有一位使用者。**（已由 [ADR 0014](0014-sessions-have-an-owner.md) 取代） 持有 token 的人都是同一個人，所以 session 仍然共用，任何通過驗證的連線都能送 `tool.approve`、訂閱所有 session。

7. **client 明確要求超過上限時回錯誤；預設值或 session 檔記下的值超過上限時降為上限。**（5.5 實作時決定）
   - 明確要求 `bash: allow` 卻只拿到 `ask`，client 會以為不用核准，結果每個指令都停下來等；回 `INVALID_PARAMS`（`data` 是 `{"bash": "allow", "error": "... HARE_REMOTE_BASH_MAX"}`），`hare chat` 印成 `hare: --bash allow: ...`，使用者知道要找伺服器管理者。
   - client 沒要求、是伺服器的預設（`HARE_BASH=allow`）或恢復的 session 記下的模式超過上限時，client 沒有做錯事，所以不拒絕，而是降為上限；session 實際拿到的模式寫在 `session.started`、`session.resumed` 和 session 檔裡。
   - 檢查在 clone 之前：因為模式被拒絕的 session 不會白白 clone 一份 repo。

## 擋得住什麼、擋不住什麼

| 情況 | 擋得住嗎 | 靠什麼 |
|---|---|---|
| 遠端連線把 workspace 指到 `/data` 或 `/` | 擋得住 | WebSocket 不接受 `workspace` |
| 恢復一個 workspace 指向任意路徑的本機 session | 擋得住 | 恢復時 workspace 必須在 clone 根目錄底下 |
| 遠端連線建立或恢復 `bash: allow` 的 session | 擋得住 | 上限套在最後生效的模式上 |
| client 自稱是本機或送出偽造的來源欄位 | 擋得住 | 來源由監聽器決定，不看 client 的欄位 |
| repo 的 `HARE.md` 或 skill 叫模型執行或寫入東西 | **擋不住，只能攔下來** | 預設上限是 `ask`，每次執行或寫入都要人同意 |
| 持有 token 的人自己按下同意 | **擋不住** | 核准防的是模型，不是使用者 |
| 外洩的 token 被用來回答其他 session 的核准 | **擋不住** | 假設只有一位使用者，session 共用。第 5 階段起，外洩的 token 只碰得到同一個名字的 session（[ADR 0014](0014-sessions-have-an-owner.md)） |
| 模型的指令連 `127.0.0.1:7437`，以 TCP 的權限建立 `allow` 的 session | **擋不住** | 同 Pod，和 ADR 0007、0008 相同。打開沙箱後擋得住：指令在別的 Pod 執行（[ADR 0013](0013-run-commands-in-a-sandbox-pod.md)） |

## 考慮過的其他做法

- **依 token 給不同的權限（scope）**：比較有彈性，但這一階段只有一位使用者、一種用途，每把 token 的權限都會一樣。多人時由 OIDC 的身分與角色決定，到時一起設計。
- **遠端完全不准 `bash` 和 `write`**：coding agent 靠它們工作，等於遠端不能用。`ask` 讓人留在每一次執行與寫入的路徑上。
- **只限制 client 要求的值**：伺服器預設或 session 檔記下的 `allow` 會原封不動地生效，恢復一個舊 session 就能繞過。
- **在每個 handler 各自檢查連線來源**：漏一個就是漏洞，和 ADR 0008 不把驗證做成 JSON-RPC method 的理由相同。
- **TCP 也套用上限**：TCP 能連的只有 Pod 裡的行程和 `port-forward`，本機開發也靠它設 `allow`。真正的缺口是模型的指令能連 TCP，這要靠沙箱解決，不是靠上限。

## 影響

- **新增設定**：hare-core 的 `HARE_REMOTE_BASH_MAX`、`HARE_REMOTE_WRITE_MAX`，預設 `ask`。
- **協定**：`session.create`、`session.resume` 對 WebSocket 連線多了限制，拒絕與降級的行為（第 7 點）寫進 [WIRE_PROTOCOL](../WIRE_PROTOCOL.md) 的 `session.create`、`session.resume`。本機 TCP 的行為不變。
- **實作**：連線的來源是 `Connection.remote`，由 `SocketServer` 依接受連線的監聽器設定（`EventForwarder(remote=...)`）；判斷都在 `SessionRegistry._capped` 與 `resume` 的 workspace 檢查。
- **遠端使用 `--bash allow` 需要伺服器管理者調高上限**，這是刻意的：放棄核准是伺服器的決定，不是 client 的。
- 這是 [ADR 0004](0004-tool-permission-model.md) 的延伸：工具聲明與 `Policy` 的判定順序不變，只是在決定 session 的模式時多了一個依連線來源的上限。

刻意延後：

| 延後的事 | 什麼時候需要 |
|---|---|
| session 只有擁有者能核准、訂閱 | 已在第 5 階段加入，綁定名字而不是 `principal`（[ADR 0014](0014-sessions-have-an-owner.md)） |
| 依身分或角色給不同的上限 | 改用 OIDC 時（延到第 6 階段，理由見 ADR 0014） |
| 模型的指令連不到 TCP | 已在第 5 階段加入，打開沙箱時有效（[ADR 0013](0013-run-commands-in-a-sandbox-pod.md)）。`bash`、`write` 的上限仍然維持 `ask` |
