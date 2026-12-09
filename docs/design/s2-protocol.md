# S2 協定規劃：新增的 Command 與推送事件

狀態：已決定。`protocol/` 的定義已依本文件實作，`WIRE_PROTOCOL.md` 已重新產生；daemon 端的 handler 和事件送出還沒做。

S2 的目標是把 agent loop 搬進 hare-core，讓 TUI 透過連線來對話和觀看過程。
這份文件只規劃連線上的格式。daemon 內部的 `AgentRunner` 怎麼寫，不在這裡討論。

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
| `session_id` | string | 這個事件屬於哪個 session |
| `seq` | int ≥ 1 | session 的 EventBus 編號，和 session 錄影檔的 `seq` 一樣。同一個訂閱中出現跳號，代表有事件遺失 |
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
| `session.subscribe` | `{session_id}` | `{last_seq: int, turn_running: bool}` |
| `session.unsubscribe` | `{session_id}` | `{}` |

- 建立 session 和訂閱分成兩個呼叫，各自單純。建立後還沒有 turn，所以在兩個呼叫之間不會漏掉事件。
- 連線斷開時，daemon 自動取消這條連線的所有訂閱。
- 一個 session 可以被多條連線訂閱，例如 TUI 正在看，另一個終端機同時執行 `hare chat`。
- `last_seq` 讓中途加入的 client 知道下一個事件從哪裡開始。S2 不提供補發過去的事件，見第 5 節。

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

### 新的錯誤碼

JSON-RPC 保留 `-32000` 到 `-32099` 給實作自訂的 server 錯誤。

| 常數 | 碼 | 什麼時候出現 |
|---|---|---|
| `SESSION_NOT_FOUND` | -32001 | `session_id` 不存在或已經關閉 |
| `TURN_IN_PROGRESS` | -32002 | 這個 session 已經有 turn 在執行 |
| `LLM_UNAVAILABLE` | -32003 | 選了 `nim`，但 daemon 沒有 `NVIDIA_API_KEY`。這是 daemon 端的設定問題，不是 params 寫錯 |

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

- `usage` 和 `stop_reason` 在 `protocol` 裡各定義一份（`TokenUsage`，欄位和 `agent.llm.Usage` 相同）。另外加一個單元測試，確保兩邊欄位一致，避免日後只改了一邊。
- core 新增一個轉換函式 `to_wire(record) -> EventParams`，只有它同時認得兩邊的 model。
- `core.started`：TUI 用 `core.ping` 就能確認版本，不需要這個事件。**建議在 S2 移除它**，避免協定裡留著永遠不會送出的事件。

### 64 KiB 單行上限

- `tool.finished` 改用 `preview`，解決最大的來源。
- `llm.replied.text` 和 `tool_uses[].input` 的長度受 LLM 的 `max_tokens` 限制，但使用者貼上的長文字可能讓 `turn.started.text` 和 `turn.start` 的請求超過上限。
- **建議**：S2 把 `MAX_LINE_BYTES` 提高到 1 MiB（ADR 0002 本來就預告要重新檢討這個上限），並在 daemon 端加一道防線：序列化後的事件如果還是超過上限，就把字串欄位截斷並設 `truncated: true`，絕不送出一行對方讀不了的訊息。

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
    T->>C: «create» RpcClient.connect(host, port)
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
    S->>D: handle_line(line, connection)
    D->>R: subscribe("s-1", connection)
    R->>F: «create» EventForwarder(connection)
    R->>B: subscribe(forwarder.on_record)
    R-->>D: SubscribedResult {last_seq:0}
    D-->>S: response bytes
    S-->>C: response 行 {id:2, result:{last_seq:0}}
    C-->>T: SubscribedResult
```

到這裡 session 已經存在，`:EventBus` 有兩個訂閱者：錄影檔，以及這條連線的 `:EventForwarder`。還沒有任何 turn，也還沒有送出任何 event。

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

## 5. 實作時一起要改的地方

| 位置 | 改動 |
|---|---|
| `rpc_client.py` | **已完成。** 一個 `asyncio.Task` 執行 `RpcClient._read_loop()`，是連線唯一的讀取者：回應依 `id` 交給等待中的 `Future`，事件交給 `connect(on_event=...)` 傳入的處理函式（它必須很快、不阻塞），不認得的 notification 記 log 後略過。逾時或取消只讓那個呼叫失敗，晚到的回應依 `id` 丟掉，連線照常使用。流程見 [ping 一次往返](ping-round-trip.md) 的 C |
| `core/server.py` | 每條連線只有一個寫出者（寫入佇列或 lock），回應和事件不能交錯寫成半行。daemon 推送事件時不能被 `writer.drain()` 卡住，所以每條連線有自己的有界佇列；佇列滿了就記 log 並關閉那條連線，不拖慢 agent |
| `core/dispatch.py` | 現在 handler 只收到 params。`session.subscribe` 需要知道是哪條連線發出的請求（見圖 A 第 16 步），所以 handler 要多收一個連線物件，或由 server 另外傳入 |
| `core/` 新增 `sessions.py` | `AgentRunner`：保管 history、LLM、工具、EventBus、錄影檔，並管理背景 turn task |
| `protocol/` | 新的 commands、`EventParams`、8 種推送事件、錯誤碼 |
| `docs/adr/` | ADR 0002 補充：server 隨時可以送出 notification。另寫一篇 ADR 記錄第 1 節的選擇 |
| `hare chat` | 去掉 `--local` 也能用：透過 hare-core 對話，渲染改成訂閱推送事件 |

刻意延後、S2 不做的事：

- **補發過去的事件**：中途加入的 client 看不到之前的事件。之後可以在 `session.subscribe` 加上 `since_seq`。
- **`session.list`**：用來重新連上 daemon 裡已存在的 session。
- **驗證**：ADR 0002 已經記下這個缺口。agent 能讀取 workspace 的檔案之後，風險比 S0 大，S3 加入會寫檔或執行指令的工具之前一定要補上。

## 6. 已決定

1. 事件包成 notification，method 名稱只用一個 `event`。
2. `MAX_LINE_BYTES` 提高到 1 MiB，`tool.finished` 只送最多 4096 字元的 preview。
3. 移除從來沒有送出過的 `core.started`。
4. method 名稱維持 `session.*` 與 `turn.*` 兩組（見第 2 節）。
