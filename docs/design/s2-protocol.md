# S2 協定規劃：新增的 Command 與推送事件

狀態：已決定。`protocol/` 的定義已依本文件實作，`WIRE_PROTOCOL.md` 已重新產生；daemon 端的 handler 和事件送出還沒做。
後來補上的全域概覽（`core.subscribe`）和補發事件（`since_seq`）也已經定義在 `protocol/`。

S2 的目標是把 agent loop 搬進 hare-core，讓 TUI 透過連線來對話和觀看過程。
這份文件主要規劃連線上的格式。把 agent 搬進 hare-core 的步驟，以及 `AgentRunner` 的介面，見第 7 節。

## 0. 現況與限制

| 現況 | 對 S2 的影響 |
|---|---|
| 只有 `core.ping` 一個 method | 對話相關的 method 全部要新增 |
| `protocol/events.py` 只有 `core.started`，而且沒有任何地方送出 | 推送事件的格式和送出機制都要新做 |
| ADR 0002：同一條連線上的請求依序處理 | 一個 turn 可能跑好幾分鐘，所以 `turn.start` 必須**立刻回應**，turn 在背景執行，否則 `turn.cancel` 會被卡住 |
| `RpcClient.call` 送出後，把下一行當成自己的回應 | 連線上開始有事件之後，client 必須能分辨「回應」和「事件」 |
| `MAX_LINE_BYTES = 64 KiB` | `read_file` 一次最多回 2000 行 × 2000 字元，可能好幾 MB，不能原樣推送 |
| `protocol` 不依賴 `hare_code` 的其他模組 | 推送事件不能直接用 `agent.events` 的 model，要在 `protocol` 另外定義一份，再由 core 轉換 |

## 1. 事件在連線上怎麼傳：用 JSON-RPC notification 包起來

**建議**：daemon 推送的每個事件，都是一則從 server 送往 client 的 JSON-RPC notification。

```json
{"jsonrpc":"2.0","method":"event","params":{"session_id":"s-1","seq":7,"at":"2026-12-09T14:03:12.5+08:00","event":{"type":"tool.started","turn":2,"call":{"id":"t1","name":"read_file","input":{"path":"README.md"}}}}}
```

client 讀到一行時，這樣分類：

| 這一行有 | 代表 |
|---|---|
| `id`（加上 `result` 或 `error`） | 某個請求的回應，依 `id` 交給等待中的呼叫 |
| `method`，沒有 `id` | 推送事件，交給事件處理器 |

為什麼選這個做法：

- 不會脫離 ADR 0001 的 JSON-RPC 2.0。LSP 也是用 server 送出的 notification 推送診斷結果。
- 只用一個 method（`event`），`params.event` 沿用現有的依 `type` 區分的 union，client 只需要一個地方解析事件。
- 另一個做法是一行直接是 `{"type": ...}` 這樣的裸物件。這樣做 client 還是得先分類，而且 nc 看到的訊息會有兩種完全不同的形狀，所以不採用。

`params` 的欄位：

| 欄位 | 型別 | 說明 |
|---|---|---|
| `session_id` | string | session 事件：它屬於哪個 session。daemon 事件（`session.created` 等）：它描述的是哪個 session |
| `seq` | int ≥ 1 | 這個事件流的編號。session 事件用該 session 的 EventBus 編號，和錄影檔的 `seq` 一樣；daemon 事件用 daemon 那個 EventBus 自己的編號。同一個事件流裡出現跳號，代表有事件遺失 |
| `at` | 帶時區的 datetime | 事件發生的時間 |
| `event` | `Event` | 見第 3 節 |

## 2. 新增的 Command

所有 method 的 params 和 result 都定義在 `protocol/commands.py`。
還沒有 handler 的 method 先放在 `PLANNED_METHODS`，`WIRE_PROTOCOL.md` 會把它們列成「預留方法」，呼叫會得到 `METHOD_NOT_FOUND`。
寫好 handler 並在 `build_dispatch_table()` 註冊時，同一個改動裡把它移到 `METHODS`；`tests/unit/core/test_app.py` 會檢查 `METHODS` 和實際註冊的 method 完全相同。

### 命名：`session.*` 與 `turn.*`（已決定）

method 的前綴代表它作用在什麼東西上：

- `session.*` 作用在整段對話上，例如結束它（`session.close`）會讓 history 一起消失。
- `turn.*` 只作用在正在跑的那一輪，例如 `turn.cancel` 停掉這一輪後，session 和 history 都留著，可以接著問。

也比較過全部用 `session.*` 的做法（`session.prompt`、`session.interrupt`，Zed 的 Agent Client Protocol 就是類似的命名）。
兩種做法在技術上完全相同，params 都帶 `session_id`，daemon 的處理也一樣。
最後選 `turn.*`，因為從名稱就看得出影響範圍，而且不會出現 `session.cancel` 和 `session.close` 這種容易混淆的一對。

推送事件（`turn.started`、`turn.finished` 等）的名稱跟這個決定無關，本來就沿用內部事件的名稱。

### `session.create`

建立一個 session，也就是一段對話的 history、LLM、工具和錄影檔。

| params | 型別 | 預設 | 說明 |
|---|---|---|---|
| `workspace` | string | 必填 | 絕對路徑。client 傳自己的 cwd，daemon 用它建立 `ToolContext` |
| `llm` | `"echo"` 或 `"nim"` | `"echo"` | 和 `hare chat --llm` 一樣 |
| `model` | string 或 null | null | null 代表使用 daemon 設定裡的 `nim_model` |
| `max_steps` | int ≥ 1 或 null | null | null 代表使用 loop 的預設值 |
| `record` | bool | true | 是否寫 session 錄影檔（路徑由 daemon 的 `session_dir` 決定） |

| result | 型別 | 說明 |
|---|---|---|
| `session_id` | string | 之後的呼叫都要帶它 |
| `workspace` | string | 解析後的實際路徑 |
| `llm_name` | string | 例如 `NIM z-ai/glm-5.3-flash`，TUI 的標題列可以顯示 |
| `session_file` | string 或 null | 錄影檔路徑，可以交給 `hare replay` |

API key 只存在 daemon 端的環境變數或 `.env`，**client 永遠不傳送 key**。

### `session.subscribe` / `session.unsubscribe`

讓目前這條連線開始或停止收到這個 session 的事件。

| method | params | result |
|---|---|---|
| `session.subscribe` | `{session_id, since_seq}` | `{last_seq: int, turn_running: bool, replay_from: int \| null}` |
| `session.unsubscribe` | `{session_id}` | `{}` |

- 建立 session 和訂閱分成兩個呼叫，各自單純。建立後還沒有 turn，所以在兩個呼叫之間不會漏掉事件。
- 連線斷開時，daemon 自動取消這條連線的所有訂閱（見第 4.4 節，由這條連線的 `EventForwarder` 負責）。
- 一個 session 可以被多條連線訂閱，例如 TUI 正在看，另一個終端機同時執行 `hare chat`。一條連線也可以同時訂閱多個 session，以及 daemon 範圍的事件。

#### 補發過去的事件：`since_seq`

從全域概覽點進一個已經跑到一半的 run 時，只收之後的事件，畫面會缺掉前面的過程。所以每個 session 在記憶體裡保留最近的事件，訂閱時可以要求補發。

| `since_seq` | 意思 |
|---|---|
| `null`（預設） | 只要之後的新事件 |
| `0` | 先補發緩衝區裡所有的事件，再接著送新事件 |
| `n`（n ≥ 1） | 先補發 `seq > n` 的事件，再接著送新事件。用在斷線重連，`n` 是上次收到的最後一個 `seq` |

- **緩衝區**：每個 `AgentRunner` 保留最近 `REPLAY_BUFFER_EVENTS` 筆事件（暫定 1000 筆，環狀緩衝，最舊的先丟）。
- **`replay_from`**：補發的第一筆事件的 `seq`；沒有要補發的事件時為 `null`。如果它大於 `since_seq + 1`，表示中間有事件已經被擠出緩衝區，client 應該提示「較早的過程請看錄影檔」。
- **不重複、不遺漏**：daemon 在同一段同步程式碼裡，先把緩衝區裡要補發的事件放進 forwarder 的佇列，再把 forwarder 掛到 session 的 bus 上，中間沒有 `await`。`EventBus.emit()` 也是同步的，所以不會有事件剛好落在兩步之間，被補發一次又即時送一次，或是兩邊都沒送到。
- **格式和順序**：補發的事件跟即時事件一樣，都是 `method: "event"` 的 notification，依 `seq` 由小到大送出，client 只需要一套渲染邏輯。補發的事件和 `session.subscribe` 的回應哪個先到不保證，client 依 `seq` 排序即可。
- 緩衝區外更早的事件，只能從錄影檔（`session_file`）讀取，S2 不提供透過連線查詢完整 history 的方法。

### `turn.start`

送出使用者輸入，開始一個 turn。**turn 開始執行後就立刻回應**，過程和結果都透過事件傳送。

| params | result |
|---|---|
| `{session_id, text}`（`text` 不可只有空白） | `{turn: int}`，等於接下來 `turn.started` 事件的 `turn` |

- 同一個 session 同一時間只能有一個 turn。已經有 turn 在跑時，回應 `TURN_IN_PROGRESS`。
- 不保證 `turn.start` 的回應和 `turn.started` 事件哪個先到。client 用 `session_id` 加 `turn` 對應兩者。

### `turn.cancel`

| params | result |
|---|---|
| `{session_id}` | `{cancelled: bool}`：false 代表沒有正在執行的 turn |

取消的結果以 `turn.cancelled` 事件送出，和 Ctrl+C 走同一條路：loop 收到 `CancelledError`，history 保持合法。

### `session.close`

| params | result |
|---|---|
| `{session_id}` | `{}` |

如果有 turn 正在執行，先取消它，接著關閉錄影檔，再移除 session。daemon 關閉時，對所有 session 做同樣的事。

client 當掉時沒有人會送 `session.close`。session 是共用的，所以斷線本身不會關閉它；daemon 只在它連續 24 小時沒人用之後自動關閉
（`HARE_SESSION_IDLE_HOURS`）。「有人用」是指有 turn 在跑、有連線訂閱它，或建立它的連線還在。最後一項不能省：
TUI 只訂閱選中的那個 session，只看訂閱的話，會關掉它建立的其他 session。client 看到的和別人關閉它時一樣，都是 `session.closed`，協定不變。
沒有採用的做法：斷線後很快關閉（client 可能回來）、限制總數並關掉最舊的（關閉的時機取決於別人，難以預期）。

### 全域概覽：`core.subscribe` / `core.unsubscribe`

TUI 可能同時顯示「所有 session 的概覽」和「單一 run 的詳細過程」。兩者需要的東西不同：

| | 全域概覽 | 單一 run |
|---|---|---|
| 要看什麼 | 有哪些 session、各自閒置還是執行中、最近一個 turn 的結果、累計用量 | 一個 session 的完整過程：回覆文字、工具呼叫、preview |
| 事件 | 少，只有狀態變化 | 多，第 3 節的 8 種全部 |
| 訂閱方式 | `core.subscribe` | `session.subscribe` |

概覽不是去訂閱每一個 session，否則會收到所有 session 的完整內容，而且新建立的 session 也不會通知任何人。
做法是讓 `SessionRegistry` 自己持有一個 daemon 範圍的 bus（`core/overview.py` 的 `OverviewBus`），在 session 建立、關閉，或 turn 狀態改變時送出摘要事件（第 3 節）。它不是 `agent.events.EventBus`：那個只載 agent 內部的事件，要經過 `to_wire()` 轉換；概覽事件本來就是 wire 格式的摘要，所以 `OverviewBus` 自己編 `seq`、蓋時間，直接交給連線的 `send_event()`。
訂閱哪個範圍，就是把這條連線的 `EventForwarder` 掛到哪個 bus 上：daemon 的 bus，或是某個 session 的 bus。不需要另外做中央廣播器。

前綴用 `core.*`，因為它作用的對象是 daemon 本身，跟 `core.ping` 一樣（見上面的命名原則）。

| method | params | result |
|---|---|---|
| `core.subscribe` | `{}` | `{last_seq: int, sessions: [SessionSummary]}` |
| `core.unsubscribe` | `{}` | `{}` |

- **訂閱時一併回傳快照**：`sessions` 是訂閱當下所有 session 的狀態，`last_seq` 是 daemon 事件流當下的編號。快照和訂閱在同一段同步程式碼裡完成，之後的變化都會以事件送來。
  如果分成「先 list、再 subscribe」兩次呼叫，中間建立的 session 可能兩邊都沒有，所以不提供單獨的 `session.list`。
- 連線斷開時一樣自動取消。

`SessionSummary` 的欄位：

| 欄位 | 型別 | 說明 |
|---|---|---|
| `session_id` | string | |
| `workspace` | string | 和 `session.create` 的 result 相同 |
| `llm_name` | string | 和 `session.create` 的 result 相同 |
| `state` | `"idle"` 或 `"running"` | 有沒有 turn 正在執行 |
| `turns` | int ≥ 0 | 到目前為止開始過的 turn 數 |
| `last_outcome` | `"finished"`、`"failed"`、`"cancelled"` 或 null | 最近一個結束的 turn 怎麼結束的；還沒有 turn 結束過時為 null |
| `usage` | `TokenUsage` 或 null | 這個 session 所有 turn 的用量總和；LLM 不回報用量時為 null |

### 新的錯誤碼

-32768 到 -32000 是 JSON-RPC 規格保留的範圍，ADR 0001 規定 hare 自己的錯誤碼不能用這個範圍，所以從 1001 開始編號。

| 常數 | 碼 | 什麼時候出現 |
|---|---|---|
| `SESSION_NOT_FOUND` | 1001 | `session_id` 不存在或已經關閉 |
| `TURN_IN_PROGRESS` | 1002 | 這個 session 已經有 turn 在執行，或正在壓縮（[compaction 6](compaction.md#6-手動壓縮compact)） |
| `LLM_UNAVAILABLE` | 1003 | 選了 `nim`，但 daemon 沒有 `NVIDIA_API_KEY`。這是 daemon 端的設定問題，不是 params 寫錯 |
| `SESSION_OPEN` | 1004 | `session.resume` 的 session 還開著，或另一個 hare 行程正在寫它的 session 檔（[session-resume](session-resume.md)） |
| `CANNOT_COMPACT` | 1005 | `session.compact` 沒有可以摘要的 turn，或壓縮關掉了（[compaction 6](compaction.md#6-手動壓縮compact)） |

`workspace` 不存在或不是資料夾時，回應既有的 `INVALID_PARAMS`，並在 `data` 說明原因。

## 3. 推送事件（`params.event`）

`agent/events.py` 的 8 種內部事件，各自對應一種推送事件，`type` 名稱完全相同。差別在於推送事件不含完整的 `Message` 物件，大欄位也會截斷。

| type | 欄位 | 和內部事件的差別 |
|---|---|---|
| `turn.started` | `turn`, `text` | 相同 |
| `llm.requested` | `turn`, `step` | 相同 |
| `llm.replied` | `turn`, `step`, `stop_reason`, `text`, `tool_uses`, `usage` | `message` 攤平成 `text`（所有 TextBlock 串接）和 `tool_uses: [{id, name, input}]` |
| `tool.started` | `turn`, `call: {id, name, input}` | 相同 |
| `tool.finished` | `turn`, `tool_use_id`, `name`, `is_error`, `preview`, `content_chars`, `truncated`, `duration_ms` | 完整的 `content` 換成最多 4096 字元（`PREVIEW_MAX_CHARS`）的 `preview`。完整內容只存在 session 錄影檔 |
| `turn.finished` | `turn`, `steps`, `usage` | 相同 |
| `turn.failed` | `turn`, `error`, `usage` | 相同 |
| `turn.cancelled` | `turn`, `usage` | 相同 |

- `turn.started`、`llm.replied`、`tool.started`、`turn.failed` 另有 `truncated`，平常是 `false`；事件長到一行放不下時才截斷並設為 `true`（見下面的「64 KiB 單行上限」）。
- `usage` 和 `stop_reason` 在 `protocol` 裡各定義一份（`TokenUsage`，欄位和 `agent.llm.Usage` 相同）。另外加一個單元測試，確保兩邊欄位一致，避免日後只改了一邊。
- core 新增一個轉換函式 `to_wire(record) -> EventParams`，只有它同時認得兩邊的 model。
- `core.started`：TUI 用 `core.ping` 就能確認版本，不需要這個事件。**建議在 S2 移除它**，避免協定裡留著永遠不會送出的事件。

### daemon 範圍的摘要事件

只送給 `core.subscribe` 的訂閱者，不會出現在 session 的事件流裡。session 的訂閱者已經有 `turn.*` 事件，不需要再收一份摘要。

| type | 欄位 | 什麼時候送出 |
|---|---|---|
| `session.created` | `summary: SessionSummary` | `session.create` 成功之後 |
| `session.updated` | `summary: SessionSummary` | turn 開始時（`state` 變成 `running`、`turns` 加 1），以及 turn 結束時（`state` 變回 `idle`，並更新 `last_outcome` 和 `usage`） |
| `session.closed` | 沒有其他欄位 | `session.close` 之後，或 daemon 關閉時 |

`params.session_id` 和 `summary.session_id` 一定相同。

`session.updated` 由 `SessionRegistry` 送到 daemon 的 bus：它訂閱每個 session 的 bus，看到 `turn.started`、`turn.finished`、`turn.failed`、`turn.cancelled` 時更新摘要並送出。`AgentRunner` 不知道 daemon 的存在（見第 7 節）。所以同時訂閱兩邊的 client，看到 `turn.finished` 和 `session.updated` 的先後不保證。（目前的實作裡 `SessionRegistry` 在建立 session 時就訂閱了它的 bus，比任何 client 都早，所以同一條連線上 `session.updated` 會先到；但 client 不應該依賴這一點。）

摘要的 `usage` 是各個 turn 的 `usage` 加總，沒有回報用量的 turn 不算進去；沒有任何 turn 回報過時為 null。

### 64 KiB 單行上限

- `tool.finished` 改用 `preview`，解決最大的來源。
- `llm.replied.text` 和 `tool_uses[].input` 的長度受 LLM 的 `max_tokens` 限制，但使用者貼上的長文字可能讓 `turn.started.text` 和 `turn.start` 的請求超過上限。
- S2 把 `MAX_LINE_BYTES` 提高到 1 MiB（ADR 0002 本來就預告要重新檢討這個上限）。
- **已完成。** 只提高上限還不夠：`turn.start` 的請求剛好放得下時，`turn.started` 用更多外層欄位包住同一段文字，就會超過上限。收到的 client 會斷線，而且之後每次補發都再斷一次，這個 session 就再也沒人能觀看。所以 daemon 端還有一道防線，`core/wire.py` 的 `event_line()`：
  - 序列化後放得下的事件原樣送出。放不下時，把 `text`、`error` 和工具參數裡的字串截斷（依序試 64 Ki、4096、256 個字元），並設 `truncated: true`。
  - 工具參數裡的字串都截短後仍放不下（例如一大串數字），就把 `input` 換成 `{}`。
  - `id` 用來配對呼叫和結果，不截斷。萬一連這樣都放不下，就不送這個事件並記一筆 error log，client 從 `seq` 的缺口得知。
  - 只影響送到 client 的那一行，history 和 session 錄影檔保留全文。

## 4. 概念與訊息流

### 4.1 session、turn、step、event

前三個是**一段工作的範圍**，有開始也有結束，一層包一層。event 不是範圍，而是**通知「某件事剛發生」的一則訊息**。

| 名詞 | 是什麼 | 下面例子裡有幾個 |
|---|---|---|
| session | 一段對話。保存 history、LLM、工具、EventBus、錄影檔 | 1 |
| turn | 使用者送出一句話，到 agent 給出最終回答 | 1 |
| step | turn 裡呼叫一次 LLM | 2 |
| event | 範圍開始、結束，或中間發生某件事時送出的通知 | 8 |

以「README 有幾行？」這個 turn 為例，它有 2 個 step，第 1 個 step 執行了一次工具，總共送出 8 個 event：

```
turn 1 ─────────────────────────────────────────────── turn.started
  step 1 ── llm.requested → llm.replied（要求 read_file）
            tool.started → tool.finished
  step 2 ── llm.requested → llm.replied（「120 行」）
─────────────────────────────────────────────────────── turn.finished
```

所以 event 既不是 turn 也不是 step。`turn.*` 事件標出 turn 的開頭和結尾，`llm.*` 事件標出每個 step 的開頭和結尾，`tool.*` 事件標出每次工具執行的開頭和結尾。
TUI 不需要知道 loop 怎麼寫，只要依序收到這些通知，就能畫出整個過程。

### 4.2 連線上的三種訊息

TCP 連線上每一行都是一則 JSON-RPC 訊息，只有三種：

| 種類 | 方向 | 怎麼認 | 例子 |
|---|---|---|---|
| request | client → daemon | 有 `id` 和 `method` | `{"jsonrpc":"2.0","id":3,"method":"turn.start","params":{...}}` |
| response | daemon → client | 有 `id` 和 `result` 或 `error` | `{"jsonrpc":"2.0","id":3,"result":{"turn":1}}` |
| notification（event） | daemon → client | 有 `method`，沒有 `id` | `{"jsonrpc":"2.0","method":"event","params":{...}}` |

Command 是 request 和 response 一問一答；event 是 daemon 主動送出、不需要回應的 notification。

### 4.3 循序圖的表示法

- lifeline 是類別的實例（`:類別`）、角色（使用者），或元件（`«module» agent.loop`）。function 和 method 都畫成訊息，不當成 lifeline。
- `run_turn` 是 `agent.loop` 模組裡的函式，不屬於任何物件，所以用元件 lifeline `«module» agent.loop` 代表它的執行。
- 實線箭頭是呼叫，虛線箭頭是回傳。`--)` 是非同步送出、不等待回應的訊息，用在 event 上。
- `:RpcClient` 和 `:SocketServer` 之間的訊息都是**跨越 TCP 連線的一行 JSON**，其他訊息都在同一個行程裡。
- S2 才會新增的類別：`:TUI`、`:SessionRegistry`、`:AgentRunner`、`:EventForwarder`。其他類別現在已經存在。

### 4.4 循序圖 A：建立 session 並訂閱事件

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant T as :TUI
    participant C as :RpcClient
    participant S as :SocketServer
    participant D as :Dispatcher
    participant R as :SessionRegistry
    participant A as :AgentRunner
    participant B as :EventBus
    participant F as :EventForwarder

    U->>T: 啟動 hare tui
    T->>C: «create» RpcClient.connect(host, port, on_event=self.on_agent_event)
    C->>S: 建立 TCP 連線
    S->>F: «create» EventForwarder(writer)（每條連線一個）
    T->>C: call("session.create", SessionCreateCommand)
    C->>S: request 行 {id:1, method:"session.create"}
    S->>D: handle_line(line)
    D->>R: create(params)
    R->>A: «create» AgentRunner(llm, tools, recorder)
    A->>B: «create» EventBus()
    A->>B: subscribe(recorder)
    R-->>D: SessionCreatedResult
    D-->>S: response bytes
    S-->>C: response 行 {id:1, result:{session_id:"s-1"}}
    C-->>T: SessionCreatedResult
    T->>C: call("session.subscribe", {session_id})
    C->>S: request 行 {id:2, method:"session.subscribe"}
    S->>D: handle_line(line, forwarder)
    D->>R: subscribe("s-1", forwarder, since_seq=null)
    R->>B: subscribe(forwarder.on_record)
    B-->>R: unsubscribe 函式
    R->>F: add_subscription("s-1", unsubscribe)
    R-->>D: SubscribedResult {last_seq:0}
    D-->>S: response bytes
    S-->>C: response 行 {id:2, result:{last_seq:0}}
    C-->>T: SubscribedResult
```

到這裡 session 已經存在，`:EventBus` 有兩個訂閱者：錄影檔，以及這條連線的 `:EventForwarder`。還沒有任何 turn，也還沒有送出任何 event。

**`EventForwarder` 以連線為單位**，在連線建立時（第 4 步）就建立，不是每次訂閱才建立。
一條連線訂閱多個 session 或 daemon 的事件時，都是把同一個 forwarder 掛到不同的 bus 上，所以每條連線只有一個佇列、一個寫出者，不會有兩個寫出者搶同一條 socket。
forwarder 記下每次訂閱拿到的 unsubscribe 函式（第 22 步）。連線結束時，不論是 EOF、寫入失敗，還是佇列滿了被關閉，它都會在 `finally` 裡逐一呼叫這些函式，退出所有的訂閱。
`EventBus` 不會自動移除出錯的訂閱者，所以這一步必須由 forwarder 自己做。

### 4.5 循序圖 B：一個 turn 的完整過程

為了讓圖保持可讀，省略了 `:Dispatcher`（`turn.start` 跟圖 A 一樣經過它）和錄影檔（它跟 `:EventForwarder` 同時收到每一筆 record）。
第一個 event 畫出完整路徑 `emit → on_record → notification 行 → on_event`，後面的 event 走同一條路，只畫頭尾兩段。

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant T as :TUI
    participant C as :RpcClient
    participant S as :SocketServer
    participant A as :AgentRunner
    participant L as «module» agent.loop
    participant M as :OpenAIChatLLM
    participant G as :ToolRegistry
    participant B as :EventBus
    participant F as :EventForwarder

    U->>T: 輸入「README 有幾行？」
    T->>C: call("turn.start", {session_id, text})
    C->>S: request 行 {id:3, method:"turn.start"}
    S->>A: start(text)
    A->>L: «create task» run_turn(history, text, events=bus)
    A-->>S: TurnStartResult {turn:1}
    S-->>C: response 行 {id:3, result:{turn:1}}
    C-->>T: {turn:1}
    Note over S,L: turn 在背景 task 裡執行，連線已經空出來，可以接著處理 turn.cancel

    rect rgba(128, 128, 128, 0.08)
    Note over L,F: turn 1 開始
    L->>B: emit(TurnStarted)
    B->>F: on_record(Record seq=1)
    F--)C: event 行 turn.started
    C--)T: on_event(turn.started)

    rect rgba(83, 74, 183, 0.10)
    Note over L,M: step 1
    L->>B: emit(LLMRequested step=1)
    F--)C: event 行 llm.requested
    L->>M: complete(system, messages, tools)
    M-->>L: reply（tool_use read_file）
    L->>B: emit(LLMReplied step=1)
    F--)C: event 行 llm.replied
    L->>B: emit(ToolStarted)
    F--)C: event 行 tool.started
    L->>G: run(call)
    G-->>L: ToolResultBlock
    L->>B: emit(ToolFinished)
    F--)C: event 行 tool.finished（preview）
    end

    rect rgba(83, 74, 183, 0.10)
    Note over L,M: step 2
    L->>B: emit(LLMRequested step=2)
    F--)C: event 行 llm.requested
    L->>M: complete(system, messages, tools)
    M-->>L: reply（「120 行」）
    L->>B: emit(LLMReplied step=2)
    F--)C: event 行 llm.replied
    end

    L->>B: emit(TurnFinished)
    F--)C: event 行 turn.finished
    C--)T: on_event(turn.finished)
    Note over L,F: turn 1 結束
    end

    L-->>A: 最終的 assistant Message（task 結束）
    T->>U: 顯示「120 行」
```

`turn.start` 的 response（第 7 步）和 `turn.started` event 是兩則獨立的訊息，到達順序不保證，client 用 `session_id` 加 `turn` 把它們對起來。

### 4.6 循序圖 C：取消正在執行的 turn

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant T as :TUI
    participant C as :RpcClient
    participant S as :SocketServer
    participant A as :AgentRunner
    participant L as «module» agent.loop
    participant M as :OpenAIChatLLM
    participant B as :EventBus
    participant F as :EventForwarder

    Note over L,M: turn 2 執行中，loop 正在等 complete() 回覆
    L->>M: complete(system, messages, tools)
    U->>T: 按下取消鍵
    T->>C: call("turn.cancel", {session_id})
    C->>S: request 行 {id:5, method:"turn.cancel"}
    S->>A: cancel()
    A->>L: task.cancel()
    A-->>S: TurnCancelResult {cancelled:true}
    S-->>C: response 行 {id:5, result:{cancelled:true}}
    C-->>T: {cancelled:true}
    Note over L,M: 等待中的 await complete() 拋出 CancelledError，HTTP 請求跟著中斷
    L->>B: emit(TurnCancelled)
    F--)C: event 行 turn.cancelled
    C--)T: on_event(turn.cancelled)
    T->>U: 顯示「已取消」，可以輸入下一句
```

response 只表示「取消的要求已經送達」。turn 真正停下來，要等 `turn.cancelled` event。取消之後 session 和 history 都還在，跟 `hare chat` 裡按 Ctrl+C 的效果一樣。

### 4.7 循序圖 D：全域概覽，再切換到一個正在執行的 run

TUI 先訂閱全域概覽，看到另一個 client 建立了新 session；接著使用者點進正在執行中的 `s-2`，用 `since_seq=0` 補發它前面的過程。
這裡有兩個 bus：`:OverviewBus` 屬於 daemon，`s-2 :EventBus` 屬於 session `s-2`。`:Dispatcher` 省略，跟圖 A 一樣經過它。

```mermaid
sequenceDiagram
    autonumber
    participant T as :TUI
    participant C as :RpcClient
    participant S as :SocketServer
    participant R as :SessionRegistry
    participant RB as :OverviewBus
    participant A as s-2 :AgentRunner
    participant B as s-2 :EventBus
    participant F as :EventForwarder

    T->>C: call("core.subscribe", {})
    C->>S: request 行 {id:3, method:"core.subscribe"}
    S->>R: subscribe_overview(forwarder)
    R->>RB: subscribe(forwarder.send_event)
    R->>F: add_subscription("core", unsubscribe)
    R-->>S: {last_seq:5, sessions:[s-1 idle, s-2 running]}
    S-->>C: response 行 {id:3}
    C-->>T: 畫出概覽
    Note over R,RB: 另一個 client 呼叫 session.create，建立了 s-3
    R->>RB: emit(session.created s-3)
    RB->>F: send_event(EventParams seq=6)
    F--)C: event 行 session.created
    C--)T: on_agent_event → 概覽多一列
    T->>C: call("session.subscribe", {session_id:"s-2", since_seq:0})
    C->>S: request 行 {id:4, method:"session.subscribe"}
    S->>R: subscribe("s-2", forwarder, since_seq=0)
    R->>A: replay_and_subscribe(forwarder, since_seq=0)
    A->>F: enqueue(緩衝區裡 seq 1..12 的 records)
    A->>B: subscribe(forwarder.on_record)
    Note over A,B: 補發和掛上 bus 在同一段同步程式碼裡，中間沒有 await
    A-->>R: {last_seq:12, turn_running:true, replay_from:1}
    R-->>S: SubscribedResult
    S-->>C: response 行 {id:4}
    F--)C: event 行 seq 1..12（補發）
    C--)T: on_agent_event → 畫出 s-2 到目前為止的過程
    B->>F: on_record(Record seq=13，即時)
    F--)C: event 行 tool.finished
    Note over A,B: s-2 的 turn 結束。R 建立 s-2 時就訂閱了它的 bus，所以比 F 先收到
    B->>R: on_record(turn.finished)
    R->>RB: emit(session.updated s-2 idle)
    RB->>F: send_event(EventParams seq=7)
    F--)C: event 行 session.updated
    C--)T: on_agent_event → 概覽的 s-2 變成 idle
    B->>F: on_record(turn.finished)
    F--)C: event 行 turn.finished
```

`:TUI` 收到的兩種事件都經過同一個 `on_agent_event`，再依 `params.event.type` 和 `params.session_id` 分給概覽或詳細畫面。

## 5. 實作時一起要改的地方

| 位置 | 改動 |
|---|---|
| `rpc_client.py` | **已完成。** 一個 `asyncio.Task` 執行 `RpcClient._read_loop()`，是連線唯一的讀取者：回應依 `id` 交給等待中的 `Future`，事件交給 `connect(on_event=...)` 傳入的處理函式（它必須很快、不阻塞），不認得的 notification 記 log 後略過。逾時或取消只讓那個呼叫失敗，晚到的回應依 `id` 丟掉，連線照常使用。流程見 [ping 一次往返](ping-round-trip.md) 的 C |
| `core/server.py` | **已完成。** 連線建立時建立這條連線的 `EventForwarder`。每條連線只有一個寫出者，回應和事件都經過它，不能交錯寫成半行。daemon 推送事件時不能被 `writer.drain()` 卡住，所以 forwarder 有自己的有界佇列；佇列滿了就記 log 並關閉那條連線，不拖慢 agent。處理下一個請求之前，先等佇列剩不到一半（`wait_for_room`）：請求可以等，agent 的事件不能等。否則 client 一次送出好幾個帶補發的 `session.subscribe`，寫出 task 還沒機會執行，佇列就滿了，讀取正常的 client 也會被斷線。寫入失敗時接住整個 `OSError`，不只 `ConnectionError` |
| `core/dispatch.py` | **已完成。** handler 多收一個 `Connection`：`session.subscribe` 和 `core.subscribe` 需要知道是哪條連線發出的請求（見圖 A 第 18 步）。`Connection` 是只列出 `follow`、`add_subscription`、`drop_subscription` 的 Protocol，真正的實作是 `EventForwarder`，dispatcher 的測試可以換成替身 |
| `agent/` 新增 `runner.py` | `AgentRunner`：保管 history、LLM、工具、session 的 `EventBus`、錄影檔、補發用的環狀緩衝區，並管理背景 turn task。不碰網路，`hare chat --local` 也用它（見第 7 節） |
| `core/` 新增 `sessions.py` | **已完成。** `SessionRegistry`：`session_id` 對應到 `AgentRunner`，建立 session 時組出 LLM、工具和錄影檔，提供 `session.*` 和 `turn.*` 六個方法。LLM 和 system prompt 的組法與 `hare chat --local` 共用 `hare_code/agent_setup.py`。`session_id` 是隨機的 `s-` 加 8 個十六進位字元，因為它也是錄影檔名的一部分，daemon 重啟後不能重複。`workspace` 必須是絕對路徑，相對路徑會相對於 daemon 的 cwd，不是 client 的意思。它也持有 daemon 範圍的 `OverviewBus`，訂閱每個 session 的 bus 來維護摘要、送出 `session.updated`，並提供 `core.subscribe`、`core.unsubscribe`。關閉之後拒絕新的 `session.create`（`INTERNAL_ERROR`，hare-core is shutting down） |
| `core/` 新增 `wire.py` | **已完成。** `to_wire()` 把 agent 的 `Record` 轉成 `EventParams`，`wire_event()` 只轉事件本身。`LLMReplied.message` 攤平成 `text` 和 `tool_uses`，工具結果截成 preview。放在 `core/`，因為 `agent/` 和 `protocol/` 不能互相依賴 |
| `core/app.py` | **已完成。** 關閉 daemon 時先關所有 session（取消正在跑的 turn、關閉錄影檔、送出 `session.closed`），再關連線（等進行中的請求）。先關 session 是為了讓還連著的 client 收到 `turn.cancelled` 和 `session.closed`；`SessionRegistry` 關閉後會拒絕新的 `session.create`，所以不會有 session 在關閉途中冒出來 |
| `core/` 新增 `forwarder.py` | **已完成。** `EventForwarder`：每條連線一個，負責 `to_wire` 轉換、有界佇列、寫出 task，並記下所有訂閱的 unsubscribe 函式，連線結束時全部呼叫。佇列上限是補發緩衝區的 4 倍：處理請求時最多已有一半在排隊，`since_seq=0` 再一次排進整個緩衝區，剩下的留給同時發生的即時事件；滿了就中斷連線（abort，不等 flush），並立刻退出所有訂閱。正常關閉時先把佇列寫完（最多 1 秒）再關，client 不再讀取就中斷連線，不會卡住 daemon 的關閉，所以優雅關閉時進行中請求的回應仍會送出 |
| `protocol/` | **已完成。** 新的 commands（含 `core.subscribe` / `core.unsubscribe`、`since_seq` 和 `replay_from`）、`EventParams`、11 種推送事件、錯誤碼。`SessionId`、`TokenUsage`、`SessionSummary` 放在 `common.py`，因為 result 和事件都會用到，這樣 `commands.py` 和 `events.py` 不必互相 import。result 裡的陣列欄位用 `list`：client 和 dispatch 都是先解析 JSON 再驗證 `dict`，strict 模式下 `tuple` 欄位不接受 `list` |
| `docs/adr/` | **已完成。** ADR 0002 的 S2 修訂記錄單行上限和 server 主動送出 notification；[ADR 0003](../adr/0003-push-events-as-notifications.md) 記錄事件格式、訂閱範圍、快照和補發的決定 |
| `hare chat` | **已完成。** 去掉 `--local` 就透過 hare-core 對話（`cli/remote.py` 的 `RemoteSession`）。`TerminalRenderer` 改讀 wire 事件，`hare chat --local` 和 `hare replay` 都先經過 `wire_event()`，即時顯示、重播和 client 共用一套渲染 |

刻意延後、S2 不做的事：

- **依事件類型篩選（topic）**：訂閱一個範圍，就收到那個範圍的全部事件，不能只訂其中幾種。概覽需要的精簡事件已經由 daemon 範圍的摘要事件提供。
- **透過連線查詢完整 history**：緩衝區外更早的事件只能看錄影檔。
- **驗證**：ADR 0002 已經記下這個缺口。agent 能讀取 workspace 的檔案之後，風險比 S0 大，S3 加入會寫檔或執行指令的工具之前一定要補上。

## 6. 已決定

1. 事件包成 notification，method 名稱只用一個 `event`。
2. `MAX_LINE_BYTES` 提高到 1 MiB，`tool.finished` 只送最多 4096 字元的 preview。
3. 移除從來沒有送出過的 `core.started`。
4. method 名稱維持 `session.*` 與 `turn.*` 兩組（見第 2 節）。
5. 全域概覽用 `SessionRegistry` 持有的 daemon 範圍 `EventBus`，透過 `core.subscribe` 訂閱，訂閱時一併回傳快照；不另外提供 `session.list`，也不做中央廣播器。
6. 補發事件用 `session.subscribe` 的 `since_seq`，加上每個 session 的環狀緩衝區。
7. `EventForwarder` 以連線為單位，在連線建立時建立，連線結束時取消它的所有訂閱。
8. `AgentRunner` 放在 `agent/runner.py`，不碰網路；`SessionRegistry` 和 `EventForwarder` 放在 `core/`。`hare chat --local` 也改用 `AgentRunner`，組裝 session 的程式碼只有一份（見第 7 節）。

## 7. 把 agent 搬進 hare-core

`agent/` 這個套件不用搬：loop、LLM、工具、`EventBus`、錄影檔本來就是不知道自己跑在哪個行程的程式庫。
要搬的是 `cli/commands/chat.py` 裡「組裝並擁有一個 session」的那段程式碼：現在由 `hare` 行程擁有 history、LLM 和錄影檔，搬完後由 hare-core 擁有，client 只送文字、顯示事件。

### 7.1 要搬的東西

| 現在在 `chat.py` | 搬進 hare-core 後 |
|---|---|
| `_make_llm()`：依 `--llm` 建 LLM，讀 `NVIDIA_API_KEY` | `session.create` 的 `llm`、`model`；key 只在 daemon 端，缺 key 回 `LLM_UNAVAILABLE` |
| `ToolContext(workspace)`、`ToolRegistry(default_tools())` | `session.create` 的 `workspace`；路徑不合法回 `INVALID_PARAMS` |
| `_session_file()`、`JsonlRecorder` | daemon 的 `session_dir`；檔名改用 session id，因為 pid 現在是 daemon 的，多個 session 會撞名 |
| `EventBus()`、`history`、`SYSTEM_PROMPT` | `AgentRunner`，活得跟 session 一樣久 |
| `asyncio.run(run_turn(...))` | `turn.start`：在 daemon 的 event loop 建背景 task，立刻回應 |
| Ctrl+C 讓 `asyncio.run` 取消 turn | `turn.cancel`：`task.cancel()`。`run_turn` 被取消時本來就會留下合法的 history |

留在 client：參數解析、`input()` 的 REPL、readline、exit code、Ctrl+C（turn 進行中改送 `turn.cancel`），以及 `TerminalRenderer`（改讀 wire 事件）。

### 7.2 `AgentRunner` 的介面

```python
runner = AgentRunner(llm=llm, tools=tools, system=SYSTEM_PROMPT, max_steps=20, recorder=recorder)
# 回傳 turn 編號；已有 turn 在跑時 raise TurnInProgressError
turn = runner.start_turn("README?")
# True：有 turn 被要求停止
runner.cancel()
# 等目前的 turn 結束；不 raise，失敗已經是 turn.failed
await runner.wait()
# 先補發緩衝區，再掛上 bus；回傳 last_seq、replay_from、unsubscribe
sub = runner.subscribe(handler, since_seq=0)
# 取消 turn、等它結束、關閉錄影檔
await runner.aclose()
```

- **turn task 立即開始（`eager_start=True`）**：`start_turn` 回傳之前，`run_turn` 已經把文字放進 history 並送出 `turn.started`，直到第一次 `await` 才交還控制權。
  如果 task 只是排進佇列，在它開始前被 `turn.cancel` 取消，coroutine 根本不會執行：client 拿到了 turn 編號，卻永遠等不到 `turn.cancelled`。立即開始讓「每個 `turn.start` 都恰好有一個結束事件」成立。
  代價是 `turn.started` 可能比 `turn.start` 的回應先送出，ADR 0003 本來就不保證兩者的順序。
- **失敗不往外丟**：turn 的例外由 task 的完成回呼記進 log。client 從 `turn.failed` 得知，不會出現「Task exception was never retrieved」。
- **不認識 daemon**：`AgentRunner` 不 import `core/` 或 `protocol/`（`tests/unit/agent/test_dependencies.py` 會檢查）。概覽需要的狀態，由 `SessionRegistry` 訂閱它的 bus 自己算。

### 7.3 步驟

每一步結束時 `make check` 都要通過。

1. **`AgentRunner`，`--local` 改用它**：**已完成。** 純重構，行為不變。
2. **`to_wire()`，`TerminalRenderer` 改讀 wire 事件**：**已完成。** 終端機的輸出完全不變：工具錯誤本來就只顯示第一行的前 100 個字元，preview 的第一行和完整結果的第一行相同。
3. **server 的單一寫出者，每條連線一個 `EventForwarder`**：**已完成。** handler 透過 `Connection` 拿到這條連線的 forwarder。
4. **`SessionRegistry` 和 session、turn 的 handler**（`session.create`、`session.subscribe`、`session.unsubscribe`、`turn.start`、`turn.cancel`、`session.close`）：移到 `METHODS`，用 `RpcClient` 寫整合測試跑完一個 turn。**已完成。** `turn.start` 的回應排在 `turn.started` 事件之後：turn 是立刻開始的（`eager_start`），所以 client 可能先收到事件才收到回應，兩者用 `turn` 編號對得起來。
5. **`hare chat` 不加 `--local` 時走 hare-core**：做完就完成 S2 的「搬進 daemon」。**已完成。**
   - 整段對話只用一個 `asyncio.Runner`：連線要活過每一輪。兩輪之間 `input()` 在等，loop 沒在跑，事件先留在 socket 裡。
   - 一輪只靠事件回報，所以 `RemoteSession.run_turn()` 等的是這一輪的結束事件（`turn.finished`、`turn.failed`、`turn.cancelled`），不是回應。連線斷掉時不會有呼叫失敗來通知，所以 `RpcClient` 加了 `wait_closed()`，等到一半斷線就結束對話（結束碼 1）。
   - Ctrl+C 時送出 `turn.cancel`，再等那一輪的 `turn.cancelled`。`turn.cancel` 的回應排在它之前送出的所有事件後面，所以收到回應時，`turn.started` 一定已經到了（如果這一輪有開始的話）。
   - `--record FILE` 只能和 `--local` 一起用：協定只有 `record: bool`，檔案位置由 hare-core 決定。
   - `--workspace` 先轉成絕對路徑再送出。
6. **全域概覽**：daemon 範圍的 bus、`core.subscribe`、`session.updated`。**已完成。** 所有 S2 方法都已提供，`PLANNED_METHODS` 是空的。
7. **TUI**：**已完成。** `hare tui`（`tui/app.py`，用 Textual）。後來改成滾屏風格、改用 prompt_toolkit，見 [tui-scrollback](tui-scrollback.md)。
   - 一條連線同時訂閱概覽和一個 session，就是圖 D 的流程：表格跟著 `session.*` 事件更新，選中的 session 用 `since_seq=0` 重播再接即時事件。換 session 時先退訂舊的；換的動作用一把鎖排隊，快速切換不會留下沒人看的訂閱。
   - 選 Textual 是因為它跑在 asyncio 上：`RpcClient` 的讀取 task 和畫面在同一個 event loop，事件處理函式可以直接更新元件；它也有 `run_test()`，整合測試可以對真的 hare-core 操作畫面。
   - 過程用和 `hare chat` 同一個 `TerminalRenderer` 寫進 `Log` 元件，三個地方（chat、replay、TUI）的輸出格式一致。
   - session 是共用的，離開時只關閉 TUI 自己建立的。

### 7.4 搬完後行為會變的地方

- **`.env` 和 API key 改由 daemon 讀**：`find_env_file()` 從 daemon 啟動時的 cwd 往上找，不是從執行 `hare chat` 的目錄。hare-core 要從有 `.env` 的地方啟動，或者 key 放在它的環境變數裡。已寫進 RUNBOOK。
- **session 檔改由 daemon 寫**：位置看 hare-core 的 `HARE_SESSION_DIR`，檔名是 `<時間>-<session_id>.jsonl`；`hare chat` 開始時印出路徑，`--record FILE` 只剩 `--local` 能用。
- **任何本機程式都能讓 daemon 讀任意目錄**：`workspace` 由 client 傳入。ADR 0002、0003 記下的「沒有驗證」從這一步起變成真的；S2 只有 `read_file` 還可以接受，S3 加入會寫檔的工具前一定要補上。
