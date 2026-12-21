# S2 協定：Command 與推送事件

狀態：已實作（S2）。這份文件說明協定的規則、名詞和訊息流，以及為什麼這樣設計。

- 每個 method 和事件的確切欄位，以自動產生的 [WIRE_PROTOCOL](../WIRE_PROTOCOL.md) 為準，這裡不重複。
- 事件格式、訂閱範圍、快照和補發的決定，見 [ADR 0003](../adr/0003-push-events-as-notifications.md)。
- S2 之後加入的 method 見各自的設計：`tool.approve`（[bash 4.4](bash.md#44-hare-core-與協定)）、
  `session.resume`（[session-resume](session-resume.md)）、`session.compact`（[compaction 6](compaction.md#6-手動壓縮compact)）。

2026-12-18 精簡過：刪掉了實作前的現況、欄位表和已完成的實作步驟，原文在 git 歷史裡。章節編號沿用原本的，因為程式碼註解會引用，所以沒有第 0 節。

## 1. 事件在連線上怎麼傳：用 JSON-RPC notification 包起來

daemon 推送的每個事件，都是一則從 server 送往 client 的 JSON-RPC notification。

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
| `seq` | int ≥ 1 | 這個事件流的編號。session 事件用該 session 的 EventBus 編號，和 session 檔的 `seq` 一樣；daemon 事件用 daemon 那個 EventBus 自己的編號。同一個事件流裡出現跳號，代表有事件遺失 |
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

建立一個 session，也就是一段對話的 history、LLM、工具和 session 檔。

欄位見 [WIRE_PROTOCOL](../WIRE_PROTOCOL.md#sessioncreate)。

- `workspace` 必須是絕對路徑，由 client 傳自己的 cwd：相對路徑會變成相對於 daemon 的 cwd，不是 client 的意思。
- 沒給的設定用 daemon 的設定。
- `session_id` 是隨機的，因為它也是 session 檔名的一部分，daemon 重啟後不能重複。

API key 只存在 daemon 端的環境變數或 `.env`，**client 永遠不傳送 key**。

### `session.subscribe` / `session.unsubscribe`

讓目前這條連線開始或停止收到這個 session 的事件。

| method | params | result |
|---|---|---|
| `session.subscribe` | `{session_id, since_seq}` | `{last_seq: int, turn_running: bool, replay_from: int \| null}` |
| `session.unsubscribe` | `{session_id}` | `{}` |

- 建立 session 和訂閱分成兩個呼叫，各自單純。建立時就送出的開場事件（`session.started` 等）早於訂閱，要用 `since_seq` 補發；`session.create` 的 result 帶著 `opened_seq`，就是第一筆開場事件的 `seq`。
- 連線斷開時，daemon 自動取消這條連線的所有訂閱（由這條連線的 `EventForwarder` 負責，見第 4.4 節）。
- 一個 session 可以被多條連線訂閱，例如 TUI 正在看，另一個終端機同時執行 `hare chat`。一條連線也可以同時訂閱多個 session，以及 daemon 範圍的事件。

#### 補發過去的事件：`since_seq`

從全域概覽點進一個已經跑到一半的 run 時，只收之後的事件，畫面會缺掉前面的過程。所以每個 session 在記憶體裡保留最近的事件，訂閱時可以要求補發。

| `since_seq` | 意思 |
|---|---|
| `null`（預設） | 只要之後的新事件 |
| `0` | 先補發緩衝區裡所有的事件，再接著送新事件 |
| `n`（n ≥ 1） | 先補發 `seq > n` 的事件，再接著送新事件。用在斷線重連，`n` 是上次收到的最後一個 `seq` |

- **緩衝區**：每個 `AgentRunner` 保留最近 `REPLAY_BUFFER_EVENTS` 筆事件（1000 筆，環狀緩衝，最舊的先丟）。
- **`replay_from`**：補發的第一筆事件的 `seq`；沒有要補發的事件時為 `null`。如果它大於 `since_seq + 1`，表示中間有事件已經被擠出緩衝區，client 應該提示「較早的過程請看 session 檔」。
- **不重複、不遺漏**：daemon 在同一段同步程式碼裡，先把緩衝區裡要補發的事件放進 forwarder 的佇列，再把 forwarder 掛到 session 的 bus 上，中間沒有 `await`。`EventBus.emit()` 也是同步的，所以不會有事件剛好落在兩步之間，被補發一次又即時送一次，或是兩邊都沒送到。
- **格式和順序**：補發的事件跟即時事件一樣，都是 `method: "event"` 的 notification，依 `seq` 由小到大送出，client 只需要一套渲染邏輯。補發的事件和 `session.subscribe` 的回應哪個先到不保證，client 依 `seq` 排序即可。
- 緩衝區外更早的事件，只能從 session 檔（`session_file`）讀取，S2 不提供透過連線查詢完整 history 的方法。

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

如果有 turn 正在執行，先取消它，接著關閉 session 檔，再移除 session。daemon 關閉時，對所有 session 做同樣的事。

client 當掉時沒有人會送 `session.close`。session 是共用的，所以斷線本身不會關閉它；daemon 只在它連續 24 小時沒人用之後自動關閉
（`HARE_SESSION_IDLE_HOURS`）。「有人用」是指有 turn 在跑、有連線訂閱它，或建立它的連線還在。最後一項不能省：
TUI 只訂閱選中的那個 session，只看訂閱的話，會關掉它建立的其他 session。client 看到的和別人關閉它時一樣，都是 `session.closed`，協定不變。
沒有採用的做法：斷線後很快關閉（client 可能回來）、限制總數並關掉最舊的（關閉的時機取決於別人，難以預期）。

### 全域概覽：`core.subscribe` / `core.unsubscribe`

TUI 可能同時顯示「所有 session 的概覽」和「單一 run 的詳細過程」。兩者需要的東西不同：

| | 全域概覽 | 單一 run |
|---|---|---|
| 要看什麼 | 有哪些 session、各自閒置、執行中還是在等核准、最近一個 turn 的結果、累計用量 | 一個 session 的完整過程：回覆文字、工具呼叫、preview |
| 事件 | 少，只有狀態變化 | 多，這個 session 的全部事件 |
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

每個 session 的摘要是一個 `SessionSummary`，欄位見 [WIRE_PROTOCOL](../WIRE_PROTOCOL.md#coresubscribe)。

### 錯誤碼

-32768 到 -32000 是 JSON-RPC 規格保留的範圍，ADR 0001 規定 hare 自己的錯誤碼不能用這個範圍，所以從 1001 開始編號。

| 常數 | 碼 | 什麼時候出現 |
|---|---|---|
| `SESSION_NOT_FOUND` | 1001 | `session_id` 不存在或已經關閉 |
| `TURN_IN_PROGRESS` | 1002 | 這個 session 已經有 turn 在執行，或正在壓縮（[compaction 6](compaction.md#6-手動壓縮compact)） |
| `LLM_UNAVAILABLE` | 1003 | 選了 `nim`，但 daemon 沒有 `NVIDIA_API_KEY`。這是 daemon 端的設定問題，不是 params 寫錯 |
| `SESSION_OPEN` | 1004 | `session.resume` 的 session 還開著，或另一個 hare 行程正在寫它的 session 檔（[session-resume](session-resume.md)） |
| `CANNOT_COMPACT` | 1005 | `session.compact` 沒有可以摘要的 turn，或壓縮關掉了（[compaction 6](compaction.md#6-手動壓縮compact)） |
| `CLONE_FAILED` | 1006 | `session.create` 的 `repo` clone 不下來：repo 或 ref 不存在、連不上、逾時、磁碟滿了（[ADR 0009](../adr/0009-workspace-from-git.md)）。`repo` 本身不合規則是 `INVALID_PARAMS` |

`workspace` 不存在或不是資料夾時，回應既有的 `INVALID_PARAMS`，並在 `data` 說明原因。

## 3. 推送事件（`params.event`）

推送事件和 `agent/events.py` 的內部事件一一對應，`type` 名稱相同。`core/wire.py` 的 `to_wire()` 負責轉換，只有它同時認得兩邊的 model：
`agent/` 和 `protocol/` 不能互相依賴。

推送事件不含完整的 `Message` 物件，大欄位也會截斷。差別最大的兩種：

| type | 和內部事件的差別 |
|---|---|
| `llm.replied` | `message` 攤平成 `text`（所有 TextBlock 串接）和 `tool_uses: [{id, name, input}]` |
| `tool.finished` | 完整的 `content` 換成最多 4096 字元（`PREVIEW_MAX_CHARS`）的 `preview`。完整內容只存在 session 檔 |

### daemon 範圍的摘要事件

只送給 `core.subscribe` 的訂閱者，不會出現在 session 的事件流裡。session 的訂閱者已經有 `turn.*` 事件，不需要再收一份摘要。

| type | 欄位 | 什麼時候送出 |
|---|---|---|
| `session.created` | `summary: SessionSummary` | `session.create` 或 `session.resume` 成功之後 |
| `session.updated` | `summary: SessionSummary` | turn 開始時（`state` 變成 `running`、`turns` 加 1），turn 結束時（`state` 變回 `idle`，並更新 `last_outcome` 和 `usage`），以及開始或結束等待核准時（`state` 是 `waiting`） |
| `session.closed` | 沒有其他欄位 | `session.close` 之後，或 daemon 關閉時 |

`params.session_id` 和 `summary.session_id` 一定相同。

`session.updated` 由 `SessionRegistry` 送到 daemon 的 bus：它訂閱每個 session 的 bus，看到 turn 開始、結束或核准狀態改變時更新摘要並送出。`AgentRunner` 不知道 daemon 的存在（見第 7 節）。所以同時訂閱兩邊的 client，看到 `turn.finished` 和 `session.updated` 的先後不保證。（目前的實作裡 `SessionRegistry` 在建立 session 時就訂閱了它的 bus，比任何 client 都早，所以同一條連線上 `session.updated` 會先到；但 client 不應該依賴這一點。）

摘要的 `usage` 是各個 turn 的 `usage` 加總，沒有回報用量的 turn 不算進去；沒有任何 turn 回報過時為 null。

### 單行上限：1 MiB

一行最長 1 MiB（`MAX_LINE_BYTES`，原本是 64 KiB）。有兩道防線讓事件不超過它：

- `tool.finished` 只送 `preview`，解決最大的來源。
- 只提高上限還不夠：`turn.start` 的請求剛好放得下時，`turn.started` 用更多外層欄位包住同一段文字，就會超過上限。收到的 client 會斷線，而且之後每次補發都再斷一次，這個 session 就再也沒人能觀看。所以 daemon 端還有 `core/wire.py` 的 `event_line()`：
  - 序列化後放得下的事件原樣送出。放不下時，把 `text`、`error` 和工具參數裡的字串截斷（依序試 64 Ki、4096、256 個字元），並設 `truncated: true`。
  - 工具參數裡的字串都截短後仍放不下（例如一大串數字），就把 `input` 換成 `{}`。
  - `id` 用來配對呼叫和結果，不截斷。萬一連這樣都放不下，就不送這個事件並記一筆 error log，client 從 `seq` 的缺口得知。
  - 只影響送到 client 的那一行，history 和 session 檔保留全文。

## 4. 概念與訊息流

### 4.1 session、turn、step、event

前三個是**一段工作的範圍**，有開始也有結束，一層包一層。event 不是範圍，而是**通知「某件事剛發生」的一則訊息**。

| 名詞 | 是什麼 | 下面例子裡有幾個 |
|---|---|---|
| session | 一段對話。保存 history、LLM、工具、EventBus、session 檔 | 1 |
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
- `:TUI` 代表 `hare tui`，實際上是 `tui/controller.py` 的 `TuiController`。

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
    T->>C: «create» RpcClient.connect(host, port, on_event=self._on_event)
    C->>S: 建立 TCP 連線
    S->>F: «create» EventForwarder(writer)（每條連線一個）
    T->>C: call("session.create", SessionCreateCommand)
    C->>S: request 行 {id:1, method:"session.create"}
    S->>D: handle_line(line)
    D->>R: create(params)
    R->>B: «create» EventBus()
    R->>A: «create» AgentRunner(llm, tools, bus, recorder, opening)
    A->>B: subscribe(recorder)
    A->>B: emit(SessionStarted)，seq=1，存進補發緩衝區
    R-->>D: SessionCreatedResult
    D-->>S: response bytes
    S-->>C: response 行 {id:1, result:{session_id:"s-1"}}
    C-->>T: SessionCreatedResult
    T->>C: call("session.subscribe", {session_id, since_seq:0})
    C->>S: request 行 {id:2, method:"session.subscribe"}
    S->>D: handle_line(line, forwarder)
    D->>R: subscribe("s-1", forwarder, since_seq=0)
    R->>A: subscribe(forwarder.follow("s-1"), since_seq=0)
    A->>F: 補發 seq 1（session.started），排進佇列
    A->>B: subscribe(同一個 handler)
    A-->>R: Subscription {last_seq:1, replay_from:1, unsubscribe}
    R->>F: add_subscription("s-1", unsubscribe)
    R-->>D: SubscribedResult {last_seq:1, replay_from:1}
    D-->>S: response bytes
    S-->>C: response 行 {id:2, result:{last_seq:1, replay_from:1}}
    C-->>T: SubscribedResult
```

到這裡 session 已經存在，還沒有任何 turn。`:EventBus` 的訂閱者包括 session 檔和這條連線的 `:EventForwarder`。
建立 session 時就送出的開場事件早於任何訂閱，所以 client 要用 `since_seq` 補發才看得到。圖裡只畫 `session.started`；後面可能還有 `memory.loaded`、`skills.loaded` 和 `mcp.loaded`。

**`EventForwarder` 以連線為單位**，在連線建立時就建立，不是每次訂閱才建立。
一條連線訂閱多個 session 或 daemon 的事件時，都是把同一個 forwarder 掛到不同的 bus 上，所以每條連線只有一個佇列、一個寫出者，不會有兩個寫出者搶同一條 socket。
forwarder 記下每次訂閱拿到的 unsubscribe 函式。連線結束時，不論是 EOF、寫入失敗，還是佇列滿了被關閉，它都會在 `finally` 裡逐一呼叫這些函式，退出所有的訂閱。
`EventBus` 不會自動移除出錯的訂閱者，所以這一步必須由 forwarder 自己做。

### 4.5 循序圖 B：一個 turn 的完整過程

為了讓圖保持可讀，省略了 `:Dispatcher`（`turn.start` 跟圖 A 一樣經過它）和 session 檔（它跟 `:EventForwarder` 同時收到每一筆 record）。
第一個 event 畫出完整路徑 `emit → handler → notification 行 → on_event`，後面的 event 走同一條路，只畫頭尾兩段。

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
    S->>A: start_turn(text)
    A->>L: «create task» run_turn(history, text, events=bus)
    A-->>S: TurnStartResult {turn:1}
    S-->>C: response 行 {id:3, result:{turn:1}}
    C-->>T: {turn:1}
    Note over S,L: turn 在背景 task 裡執行，連線已經空出來，可以接著處理 turn.cancel

    rect rgba(128, 128, 128, 0.08)
    Note over L,F: turn 1 開始
    L->>B: emit(TurnStarted)
    B->>F: handler(Record)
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

`turn.start` 的 response和 `turn.started` event 是兩則獨立的訊息，到達順序不保證，client 用 `session_id` 加 `turn` 把它們對起來。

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
    C--)T: _on_event → 概覽多一列
    T->>C: call("session.subscribe", {session_id:"s-2", since_seq:0})
    C->>S: request 行 {id:4, method:"session.subscribe"}
    S->>R: subscribe("s-2", forwarder, since_seq=0)
    R->>A: subscribe(forwarder.follow("s-2"), since_seq=0)
    A->>F: 補發緩衝區裡 seq 1..12 的 records，排進佇列
    A->>B: subscribe(同一個 handler)
    Note over A,B: 補發和掛上 bus 在同一段同步程式碼裡，中間沒有 await
    A-->>R: {last_seq:12, turn_running:true, replay_from:1}
    R-->>S: SubscribedResult
    S-->>C: response 行 {id:4}
    F--)C: event 行 seq 1..12（補發）
    C--)T: _on_event → 畫出 s-2 到目前為止的過程
    B->>F: handler(Record seq=13，即時)
    F--)C: event 行 tool.finished
    Note over A,B: s-2 的 turn 結束。R 建立 s-2 時就訂閱了它的 bus，所以比 F 先收到
    B->>R: _observe(turn.finished)
    R->>RB: emit(session.updated s-2 idle)
    RB->>F: send_event(EventParams seq=7)
    F--)C: event 行 session.updated
    C--)T: _on_event → 概覽的 s-2 變成 idle
    B->>F: handler(turn.finished)
    F--)C: event 行 turn.finished
```

`:TUI` 收到的兩種事件都經過同一個 `_on_event`，再依 `params.event.type` 和 `params.session_id` 分給概覽或詳細畫面。

## 5. 刻意不做的事

- **依事件類型篩選（topic）**：訂閱一個範圍，就收到那個範圍的全部事件，不能只訂其中幾種。概覽需要的精簡事件已經由 daemon 範圍的摘要事件提供。
- **透過連線查詢完整 history**：緩衝區外更早的事件只能看 session 檔。
- **驗證**：見 [ADR 0002](../adr/0002-tcp-ndjson-transport.md) 的 S3 修訂。

## 6. 已決定

1. 事件包成 notification，method 名稱只用一個 `event`。
2. `MAX_LINE_BYTES` 提高到 1 MiB，`tool.finished` 只送最多 4096 字元的 preview。
3. 移除從來沒有送出過的 `core.started`。
4. method 名稱維持 `session.*` 與 `turn.*` 兩組（見第 2 節）。
5. 全域概覽用 `SessionRegistry` 持有的 daemon 範圍 `OverviewBus`，透過 `core.subscribe` 訂閱，訂閱時一併回傳快照；不另外提供 `session.list`，也不做中央廣播器。
6. 補發事件用 `session.subscribe` 的 `since_seq`，加上每個 session 的環狀緩衝區。
7. `EventForwarder` 以連線為單位，在連線建立時建立，連線結束時取消它的所有訂閱。
8. `AgentRunner` 放在 `agent/runner.py`，不碰網路；`SessionRegistry` 和 `EventForwarder` 放在 `core/`。`hare chat --local` 也用 `AgentRunner`（見第 7 節）。

## 7. 把 agent 搬進 hare-core

S2 之前，history、LLM 和 session 檔由 `hare` 行程擁有；現在由 hare-core 的 `AgentRunner` 擁有，client 只送文字、顯示事件。
`agent/` 這個套件不知道自己跑在哪個行程，所以 `hare chat --local` 也用同一個 `AgentRunner`。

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
# 取消 turn、等它結束、關閉 session 檔
await runner.aclose()
```

- **turn task 立即開始（`eager_start=True`）**：`start_turn` 回傳之前，`run_turn` 已經把文字放進 history 並送出 `turn.started`，直到第一次 `await` 才交還控制權。
  如果 task 只是排進佇列，在它開始前被 `turn.cancel` 取消，coroutine 根本不會執行：client 拿到了 turn 編號，卻永遠等不到 `turn.cancelled`。立即開始讓「每個 `turn.start` 都恰好有一個結束事件」成立。
  代價是 `turn.started` 可能比 `turn.start` 的回應先送出，ADR 0003 本來就不保證兩者的順序。
- **失敗不往外丟**：turn 的例外由 task 的完成回呼記進 log。client 從 `turn.failed` 得知，不會出現「Task exception was never retrieved」。
- **不認識 daemon**：`AgentRunner` 不 import `core/` 或 `protocol/`（`tests/unit/agent/test_dependencies.py` 會檢查）。概覽需要的狀態，由 `SessionRegistry` 訂閱它的 bus 自己算。

### 7.4 由 daemon 擁有 session 的結果

- **`.env` 和 API key 由 daemon 讀**：`find_env_file()` 從 daemon 啟動時的 cwd 往上找，不是從執行 `hare chat` 的目錄。hare-core 要從有 `.env` 的地方啟動，或者 key 放在它的環境變數裡。
- **session 檔由 daemon 寫**：位置看 hare-core 的 `HARE_SESSION_DIR`，檔名是 `<時間>-<session_id>.jsonl`。`--record FILE` 只能和 `hare chat --local` 一起用。
- **任何本機程式都能讓 daemon 在任意目錄工作**：`workspace` 由 client 傳入。這是沒有驗證的後果，見 [ADR 0002](../adr/0002-tcp-ndjson-transport.md) 的 S3 修訂。
