# Trace：把 IPC、事件、廣播與 LLM 排在同一條時間線上

狀態：已實作（`src/hare_code/core/trace.py`）。用法見 [RUNBOOK](../RUNBOOK.md#trace)。
讀 trace 的指令見 [`hare trace`](trace-cli.md)。

對應程式碼：新增 `core/trace.py`（紀錄模型後來搬到 `protocol/trace.py`，給 `hare trace` 共用）；修改 `core/server.py`、`core/forwarder.py`、
`core/sessions.py`、`core/app.py`、`agent/openai_chat.py`、`agent_setup.py`、`config.py`。

## 0. 為什麼需要

除錯時想回答的問題橫跨好幾層：

| 問題 | 跨過的層 |
|---|---|
| `turn.start` 有沒有送到 hare-core？它回了什麼？ | IPC |
| 事件有沒有推送給這個客戶端？推給了哪幾條連線？ | 事件匯流排、廣播 |
| 這一步實際送給 LLM 的內容是什麼？LLM 回了什麼？花了多久？ | LLM API |

現有的紀錄都回答不了：

| 紀錄 | 有什麼 | 缺什麼 |
|---|---|---|
| `hare-core.log` | 啟動、關閉、連線開關、少數警告 | 沒有每個請求和每次推送；各行之間沒有共同的識別碼 |
| session 檔（`$HARE_SESSION_DIR/<時間>-<session_id>.jsonl`） | 一個 session 的領域事件 | 看不到 IPC、推給了誰，也看不到 LLM 實際收到的 JSON |

Trace 是 hare-core 範圍的一份紀錄：**一個檔案、一個寫入者、一個全域流水號 `n`**，四層都寫進來。
hare-core 是單一行程、單一 event loop，所以 `n` 的順序就是事情實際發生的順序，不需要 span 樹。

## 1. 原則

**業務程式碼只在資料必經的邊界說「發生了什麼」，由 trace 決定怎麼解讀和記錄。**

- 觀測點放在邊界：每條連線只有一個讀取者（`SocketServer`）和一個寫出者（`EventForwarder`），
  所有請求、回應和推送都經過這兩處。新增 RPC method 或事件種類，觀測點都不用增加。
- 業務程式碼只拿到中性的 callback，不 import、也不認識 trace。
- 協定和事件本身已經帶著識別碼（`conn`、`id`、`session_id`、`turn`、`step`、`seq`），trace 用它們串連，
  不另外發明 trace id，也不用 `ContextVar`：連線的寫出者是另一個 task，context 過了佇列就斷了。
- 只有邊界上看不到、log 也沒有的事，才值得在內部多加一個觀測點。

## 2. 元件

### 2.1 三層

```
 ┌─ 業務程式碼：只有中性的 callback，不認識 trace ──────────────────┐
 │  SocketServer     LineTap.opened / line("in") / closed           │
 │  EventForwarder   on_written(line)，在 write + drain 之後        │
 │  OpenAIChatLLM    observe(HttpSent | HttpReceived | HttpFailed)  │
 │  EventBus         本來就能訂閱，不用改                           │
 └──────────────────────────────┬───────────────────────────────────┘
 ┌─ 組裝：唯一認識 trace 的地方 ──┴─────────────────────────────────┐
 │  core/app.py               建立 Tracer、TraceTap、Writer         │
 │  SessionRegistry.create    每個 session 建一個 SessionTrace      │
 └──────────────────────────────┬───────────────────────────────────┘
 ┌─ Trace：core/trace.py ─────────┴─────────────────────────────────┐
 │  decode_line ─┐                                                  │
 │  SessionTrace ┴─> TraceRecord ─> Tracer.emit ─> TraceEntry       │
 │                                  （n、t、ts）   ─> TraceWriter    │
 └──────────────────────────────────────────────────────────────────┘
```

`Dispatcher`、`agent.loop`、`AgentRunner`、`EventBus` 都不用改。

### 2.2 各元件的職責

拆法和現有的事件架構一一對應：

| Trace | 對應的現有元件 | 職責 |
|---|---|---|
| `TraceRecord` | `AgentEvent` | 發生了什麼。純資料，依 `kind` 區分的 pydantic union，frozen |
| `TraceEntry` | `Record` | 蓋好章的外層：`n`、`t_ms`、`ts`、`record` |
| `Tracer` | `EventBus` | 唯一入口：蓋章、包成 `TraceEntry`、交給 Writer。只有十幾行 |
| `TraceWriter` | `JsonlRecorder` | 只管存，不管內容從哪來。`Protocol`；正式實作是 `JsonlTraceWriter`，測試用一個 list |
| `TraceTap` | — | `LineTap` 的實作：用 `decode_line` 把一行轉成 `TraceRecord`，交給 `Tracer`。不保存狀態 |
| `decode_line` | `core.wire.to_wire` 的反方向 | 純函式：`(conn, direction, line) -> TraceRecord` |
| `SessionTrace` | — | 每個 session 一個：訂閱 EventBus，接收 LLM 的 `observe`，補上 `session_id`、`turn`、`step` |

為什麼這樣分：

- **編號和時間屬於 `Tracer`，不屬於 Writer**。`n` 和 `t` 描述事情什麼時候發生，不是什麼時候寫進磁碟。
  LLM 的 body 可能有好幾 MB，之後若把 Writer 改到背景 thread，順序和時間仍然在 `emit` 的當下決定，
  產生紀錄的一方也不用改。
- **編號也不屬於 `TraceRecord`**：產生紀錄的一方不知道全域的 `n`，和 `AgentEvent` 一樣由入口蓋章。
- **`decode_line` 是純函式**：給它一行 bytes，斷言回傳的 `TraceRecord`，不用開檔案或 socket。
  這是最容易寫錯的地方（例如第 4.2 節的 `stream`）。
- **儲存的細節只在 Writer**：`TraceRecord` 只帶 `body: bytes`。要不要另存成檔案、檔名怎麼取、權限 `0600`、
  寫入失敗怎麼辦，全部由 Writer 決定。
- 不做多個 Writer 同時接收，也不做抽象基底類別：目前只有一個目的地。

### 2.3 誰認識 trace

| 程式碼 | 看到的是 |
|---|---|
| `SocketServer`、`EventForwarder` | 一個收「行」的 `LineTap` |
| `OpenAIChatLLM` | 一個收「HTTP 請求與回應」的 `observe` |
| `Dispatcher`、`agent.loop`、`AgentRunner`、`EventBus` | 什麼都沒有 |
| `core/app.py`、`SessionRegistry.create` | `Tracer`、`SessionTrace`。這兩處本來就負責組裝 |

依賴方向不變：`agent/` 仍然只 import 自己（`tests/unit/agent/test_dependencies.py`），
`HttpEvent` 的型別定義在 `agent/` 裡。`core/trace.py` 同時依賴 `protocol/` 和 `agent/`，和 `core/wire.py` 一樣。

## 3. 接點與介面

### 3.1 傳輸層：`LineTap`

介面定義在 `core/server.py`，屬於傳輸層自己。沒開 trace 時是什麼都不做的 `NULL_TAP`。

```python
class LineTap(Protocol):
    def opened(self, conn: str, peer: Peer) -> None: ...  # address, transport, principal
    def line(self, conn: str, direction: Literal["in", "out"], line: bytes) -> None: ...
    def closed(self, conn: str) -> None: ...
```

- `SocketServer` 幫每條連線編號（`c1`、`c2`…），在現在記 `connection opened` 和 `connection closed` 的地方
  呼叫 `opened` 和 `closed`。
- 讀到非空白的一行時呼叫 `line(conn, "in", line)`，在交給 `Dispatcher` 之前。
- 建立 `EventForwarder` 時，把綁好 `conn` 和 `"out"` 的 `tap.line` 當作 `on_written` 傳進去。
  `_write_lines` 在 `write` + `drain()` 之後呼叫它，所以事件和 RPC 回應都會經過，順序就是實際送出的順序。

### 3.2 LLM 層：`observe`

```python
# agent/openai_chat.py
type HttpEvent = HttpSent | HttpReceived | HttpFailed   # 都帶 attempt；body 是原始 bytes

OpenAIChatLLM(..., observe: Callable[[HttpEvent], None] = ignore)
```

- `_post` 改用 `client.build_request()` 再 `client.send()`，才拿得到實際送出的 body bytes。
- 每次嘗試都呼叫：送出前 `HttpSent`，收到回應 `HttpReceived`（含 status 和原始 body），連不上 `HttpFailed`。
  所以重試會分開記，也保留 `parse_response` 會丟掉的 `reasoning_content`。
- Authorization header 不經過 `observe`。
- `agent_setup.make_llm` 多收 `observe`，轉交給 `OpenAIChatLLM`；`EchoLLM` 沒有 HTTP，忽略它。
  `SessionRegistry` 的 `LLMFactory` 跟著多一個參數。

### 3.3 組裝：`SessionRegistry.create`

```python
session_id = self._new_id()                          # 提前到建立 LLM 之前
trace = self._tracer.session(session_id)             # 沒開 trace 時是空的 SessionTrace
llm, llm_name = self._make_llm(command.llm, command.model, trace.on_llm_http)
runner = AgentRunner(llm=llm, ...)
runner.subscribe(trace.on_record)                    # 必須在 _observe 之前
runner.subscribe(lambda record: self._observe(session, record))
```

`SessionTrace` 同時接 EventBus 和 `observe`，是因為 `OpenAIChatLLM` 不知道自己在第幾步。
`llm.requested` 事件一定比 HTTP 請求早到，`SessionTrace` 記下它的 `turn` 和 `step`，再補到 HTTP 紀錄上。
一個 session 同時只跑一個 turn，所以不會對錯。

`SessionTrace` 要比 `_observe` 早訂閱：`_observe` 會同步觸發 overview 的推送，
晚訂閱的話，trace 裡的推送會比觸發它的事件先出現。

## 4. 紀錄格式

### 4.1 一行

```json
{"n":11,"t_ms":5.1,"ts":"2026-12-12T10:15:02.123+08:00","record":{"kind":"rpc.request","conn":"c1","id":3,"method":"turn.start","params":{"session_id":"s-1a2b3c4d","text":"README 有幾行？"}}}
```

| 欄位 | 說明 |
|---|---|
| `n` | 全域流水號，從 1 開始。跳號代表有紀錄沒寫進去 |
| `t_ms` | hare-core 啟動後的毫秒數（monotonic）。耗時用它相減，不受系統時間調整影響 |
| `ts` | 牆上時間，帶時區，和 log、session 檔對照用 |
| `record` | 一筆 `TraceRecord` |

### 4.2 紀錄種類

| `kind` | 來源 | 欄位 |
|---|---|---|
| `trace.started` | `Tracer` 建立時 | pid、version（hare-core 的）、format（trace 格式版本） |
| `trace.closed` | `Tracer.close()` | last_n：它前面那一筆的 `n`。沒有這一筆，代表 run 的結尾可能遺失 |
| `conn.opened` | `LineTap.opened` | conn、peer、transport（`tcp`／`ws`）、principal（WebSocket 的 token 雜湊前 8 碼，沒有就是 null） |
| `conn.closed` | `LineTap.closed` | conn |
| `rpc.request` | 進來的行，有 `id` | conn、id、method、params |
| `rpc.notification` | 進來的行，沒有 `id` | conn、method、params |
| `rpc.response` | 出去的行，有 `id` | conn、id、result 或 error |
| `push` | 出去的行，`method` 是 `event` | conn、stream、session_id、seq、type、truncated |
| `line.unparsed` | 看不懂的行（任一方向） | conn、direction、size（長度）、head（前 200 bytes） |
| `event` | EventBus | session_id、seq、type、turn、step（事件發生時所在的 step；`turn.started` 還沒有 step，是 null），加上摘要：工具名稱與 `duration_ms`、`stop_reason`、usage、錯誤訊息 |
| `llm.http.request` | `HttpSent` | session_id、turn、step、attempt、body |
| `llm.http.response` | `HttpReceived` | session_id、turn、step、attempt、status、body |
| `llm.http.error` | `HttpFailed` | session_id、turn、step、attempt、error |

- **`stream`** 由事件種類決定：`session.created`、`session.updated`、`session.closed` 是 `overview`，其他是 `session`。
  兩者各自編 `seq`，同一個 session 的 `seq=2` 可能是兩件不同的事，所以推送要用 `stream` + `session_id` + `seq` 識別。
- **耗時不放在紀錄裡**，由讀取端相減：RPC 是同一組 `conn` + `id` 的 `rpc.request` 和 `rpc.response`；
  LLM 是同一組 `session_id` + `turn` + `step` + `attempt` 的請求和回應。
  所以 `TraceTap` 和 `SessionTrace` 都不需要記住「還沒回應的請求」。
  RPC 的耗時從讀到請求算到寫出回應，包含在佇列裡等待的時間。
- **`params`、`result` 裡的字串截到 4096 字元**，並標上 `truncated`。一行最長可達 1 MiB（`MAX_LINE_BYTES`），
  完整的使用者輸入和模型回覆已經在 session 檔裡。
- **`event` 只記摘要**，完整內容在 session 檔。
- **LLM 的 body 另存成檔案**：每一步都會重送整段歷史，總量隨步數平方成長。
  Writer 把 `body` 寫成 `llm/<n>-request.json` 或 `llm/<n>-response.json`（body 不是 JSON 時副檔名是 `.txt`，例如 503 的錯誤頁），JSONL 裡換成 `body_file` 和 `body_bytes`。

## 5. 循序圖

表示法和 [S2 協定](s2-protocol.md) 第 4.3 節相同：

- lifeline 是類別的實例（`:類別`）、角色、元件（`«module»`）或外部系統。函式和方法都畫成訊息，
  例如 `decode_line` 畫成 `:TraceTap` 對自己的訊息。
- 實線箭頭是呼叫，虛線箭頭是回傳，`--)` 是不等回應的送出。`«create»` 表示這則訊息建立了該物件。
- `:RpcClient` 和 hare-core 之間的訊息是跨越 TCP 連線的一行 JSON，其他訊息都在同一個行程裡。
- 新增的 lifeline：`:Tracer`、`:JsonlTraceWriter`、`:TraceTap`、`:SessionTrace`。其他都已存在。

### 5.1 圖 A：啟動，組裝 trace

```mermaid
sequenceDiagram
    autonumber
    actor O as 維運者
    participant P as «module» core.app
    participant W as :JsonlTraceWriter
    participant TR as :Tracer
    participant TP as :TraceTap
    participant R as :SessionRegistry
    participant S as :SocketServer

    O->>P: hare-core --trace-dir ~/.hare/traces
    P->>W: «create» JsonlTraceWriter(目錄/啟動時間-pid)
    Note right of W: 建立目錄與 trace.jsonl，權限 0600
    P->>TR: «create» Tracer(writer)
    P->>TP: «create» TraceTap(tracer)
    P->>R: «create» SessionRegistry(config, tracer)
    P->>S: «create» SocketServer(dispatcher, host, port, tap)
    P->>S: start()
```

沒開 trace 時，`core.app` 給 `SocketServer` 空實作 `NULL_TAP`，給 `SessionRegistry` 的 `tracer` 是 `None`：
不訂閱 EventBus，LLM 的 `observe` 也是 `None`。

### 5.2 圖 B：一次請求（`session.create`），完整畫出 trace 的路徑

```mermaid
sequenceDiagram
    autonumber
    participant C as :RpcClient（c1）
    participant S as :SocketServer
    participant F as :EventForwarder（c1）
    participant TP as :TraceTap
    participant TR as :Tracer
    participant W as :JsonlTraceWriter
    participant D as :Dispatcher
    participant R as :SessionRegistry
    participant ST as :SessionTrace
    participant M as :OpenAIChatLLM
    participant A as :AgentRunner

    C->>S: 建立 TCP 連線
    S->>F: «create» EventForwarder(writer, on_written=綁好 c1 與 "out" 的 tap.line)
    S->>TP: opened("c1", peer)
    TP->>TR: emit(ConnOpened)
    TR->>TR: 蓋章 n、t、ts，包成 TraceEntry
    TR->>W: write(TraceEntry)
    alt 寫入成功
        W->>W: 一行 JSON 加進 trace.jsonl
    else OSError（磁碟滿、沒有權限）
        W->>W: log.error 一次，之後的 write 全部略過
    end

    C->>S: request 行 {id:1, method:"session.create"}
    S->>TP: line("c1", "in", bytes)
    TP->>TP: decode_line("c1", "in", bytes) 得到 RpcRequest
    TP->>TR: emit(RpcRequest)
    TR->>W: write(TraceEntry)

    S->>D: handle_line(line, forwarder)
    D->>R: create(command)
    R->>R: new_id() 得到 "s-1"
    R->>TR: session("s-1")
    TR->>ST: «create» SessionTrace(tracer, "s-1")
    TR-->>R: session_trace
    R->>M: «create» 經由 make_llm(choice, model, observe=session_trace.on_llm_http)
    R->>A: «create» AgentRunner(llm, tools, recorder)
    R->>A: subscribe(session_trace.on_record)
    R->>A: subscribe(self._observe)
    R-->>D: SessionCreatedResult
    D-->>S: response bytes
    S->>F: send_line(response)
    Note over F: 進佇列，由寫出者 task 稍後寫出

    F-->>C: response 行 {id:1, result:{session_id:"s-1"}}
    F->>TP: line("c1", "out", bytes)
    TP->>TP: decode_line("c1", "out", bytes) 得到 RpcResponse
    TP->>TR: emit(RpcResponse)
    TR->>W: write(TraceEntry)
```

- 傳輸層只回報兩件事：讀到一行（第 10 步），寫出一行（第 28 步）。`:Dispatcher` 不知道 trace 存在。
- 第 22 步早於第 23 步，見第 3.3 節。
- 圖 C 到圖 E 的 `Tracer → Writer` 都和這張圖相同，以下省略。

### 5.3 圖 C：turn 中的事件與廣播

c1 在對話，c2 在看 overview。

```mermaid
sequenceDiagram
    autonumber
    participant C1 as :RpcClient（c1）
    participant C2 as :RpcClient（c2）
    participant L as «module» agent.loop
    participant B as :EventBus
    participant ST as :SessionTrace
    participant R as :SessionRegistry
    participant OB as :OverviewBus
    participant F1 as :EventForwarder（c1）
    participant F2 as :EventForwarder（c2）
    participant TP as :TraceTap
    participant TR as :Tracer

    Note over C1,TR: c1 已 session.subscribe，c2 已 core.subscribe。turn.start 的 handler 以 eager start 啟動 turn，下面這段在它回傳前就同步執行
    L->>B: emit(TurnStarted)
    B->>B: 編上 seq=1，包成 Record
    B->>ST: on_record(Record seq=1)
    ST->>TR: emit(EventRecord s-1 seq=1)
    B->>R: _observe(Record seq=1)
    R->>OB: emit("s-1", SessionUpdatedEvent)
    OB->>F2: send_event(overview seq=2)
    B->>F1: forward(Record seq=1)
    F1->>F1: to_wire 後 send_event，進佇列

    L->>B: emit(LLMRequested step=1)
    B->>ST: on_record(Record seq=2)
    ST->>ST: 記下 turn=1、step=1
    ST->>TR: emit(EventRecord s-1 seq=2)
    B->>F1: forward(Record seq=2)

    Note over L,TR: run_turn 去呼叫 LLM（圖 D）並 await，event loop 這時才輪到各連線的寫出者 task
    F2--)C2: event 行 session.updated
    F2->>TP: line("c2", "out", bytes)
    TP->>TR: emit(Push stream=overview seq=2)
    F1--)C1: event 行 turn.started
    F1->>TP: line("c1", "out", bytes)
    TP->>TR: emit(Push stream=session seq=1)
    F1--)C1: event 行 llm.requested
    F1->>TP: line("c1", "out", bytes)
    TP->>TR: emit(Push stream=session seq=2)
```

- 同一件事有兩筆紀錄：`event` 是事件發生的時候，`push` 是行真正寫給某條連線的時候。
  兩者間隔很長，代表那個客戶端讀得慢。
- 一個事件推給幾條連線，就有幾筆 `push`。
- 第 7 步 overview 的 `seq=2` 和第 14 步 session 的 `seq=2` 是不同事件，要靠 `stream` 區分。
- 圖中省略了比 `:SessionTrace` 更早訂閱的兩個訂閱者：`:AgentRunner` 的補發緩衝區和錄影檔。

### 5.4 圖 D：一個 step 呼叫 LLM，包含重試

```mermaid
sequenceDiagram
    autonumber
    participant L as «module» agent.loop
    participant B as :EventBus
    participant ST as :SessionTrace
    participant M as :OpenAIChatLLM
    participant N as NVIDIA NIM API
    participant TR as :Tracer
    participant W as :JsonlTraceWriter

    L->>B: emit(LLMRequested turn=1 step=1)
    B->>ST: on_record(Record)
    ST->>ST: 記下 turn=1、step=1
    L->>M: complete(system, messages, tools)
    M->>M: to_chat_messages、build_request 得到實際的 body bytes

    loop 每次嘗試，直到 200、不可重試的錯誤，或次數用完
        M->>ST: observe(HttpSent attempt, body)
        ST->>TR: emit(LLMHttpRequest s-1 turn=1 step=1 attempt body)
        TR->>W: write(TraceEntry)
        W->>W: body 另存成 llm/000014-request.json，JSONL 只寫檔名
        M->>N: POST /chat/completions
        alt 503 等可重試的狀態
            N-->>M: 503 Overloaded
            M->>ST: observe(HttpReceived attempt, 503, body)
            ST->>TR: emit(LLMHttpResponse)
            M->>M: asyncio.sleep(retry_delays[attempt])
        else 200
            N-->>M: 200 與 JSON（含 reasoning_content）
            M->>ST: observe(HttpReceived attempt, 200, body)
            ST->>TR: emit(LLMHttpResponse)
        else 連不上
            M->>ST: observe(HttpFailed attempt, error)
            ST->>TR: emit(LLMHttpError)
        end
    end

    M->>M: parse_response、with_unique_ids
    M-->>L: LLMReply
    L->>B: emit(LLMReplied step=1)
    B->>ST: on_record(Record)
    ST->>TR: emit(EventRecord)
```

- `:OpenAIChatLLM` 不知道自己在第幾步，`turn` 和 `step` 是 `:SessionTrace` 在第 3 步記下的。
- POST 途中被取消時，那次嘗試只會有 `llm.http.request`，緊接著是 `turn.cancelled` 事件。

### 5.5 圖 E：關閉

```mermaid
sequenceDiagram
    autonumber
    actor O as 維運者
    participant P as «module» core.app
    participant R as :SessionRegistry
    participant A as :AgentRunner
    participant ST as :SessionTrace
    participant S as :SocketServer
    participant F as :EventForwarder（每條連線）
    participant TP as :TraceTap
    participant TR as :Tracer
    participant W as :JsonlTraceWriter

    O->>P: SIGINT 或 SIGTERM
    P->>R: aclose()
    R->>A: aclose()（每個 session）
    A->>A: 取消 turn，run_turn emit TurnCancelled
    A->>ST: on_record(TurnCancelled)（經由 EventBus）
    ST->>TR: emit(EventRecord)
    R->>R: OverviewBus emit session.closed，各連線的 forwarder 進佇列
    P->>S: close(grace)
    S->>F: aclose()
    F->>TP: line(conn, "out", bytes)（佇列裡剩下的行）
    TP->>TR: emit(Push 或 RpcResponse)
    S->>TP: closed(conn)
    TP->>TR: emit(ConnClosed)
    P->>TR: close()
    TR->>W: close()
```

`:Tracer` 必須在 `server.close()` 之後才關，否則關閉時最後送出的 `turn.cancelled` 和 `session.closed` 推送不會出現在 trace 裡。

## 6. 讀 trace

### 6.1 一次 `turn.start` 的實際順序

以下是用暫時的 patch 從外部量測現有程式的結果：c1 在對話、c2 在看 overview，假的 LLM API 第一次回 503，
重試間隔設成 0.1 秒。只節錄 `turn.start` 之後，欄位已換成本文件的名稱。

```
 n   t_ms  kind                欄位
11     5   rpc.request         conn=c1 id=3 method=turn.start
12     5   event               seq=1 type=turn.started
13     5   event               seq=2 type=llm.requested step=1
14     6   llm.http.request    turn=1 step=1 attempt=1 body_bytes=902
15     7   push                conn=c2 stream=overview seq=2 type=session.updated
16     7   push                conn=c1 stream=session  seq=1 type=turn.started
17     7   push                conn=c1 stream=session  seq=2 type=llm.requested
18     7   rpc.response        conn=c1 id=3 result={turn: 1}
19    58   llm.http.response   attempt=1 status=503
20   160   llm.http.request    attempt=2
21   211   llm.http.response   attempt=2 status=200
22   212   event               seq=3 type=llm.replied step=1
23   213   event               seq=4 type=turn.finished
24   213   push                conn=c1 stream=session  seq=3 type=llm.replied
25   213   push                conn=c1 stream=session  seq=4 type=turn.finished
26   213   push                conn=c2 stream=overview seq=3 type=session.updated
```

讀法：

1. **同步的部分先出現**。`turn.start` 的 handler 以 eager start 啟動 turn，所以 `turn.started`、`llm.requested`
   和第一次 HTTP 請求都在 handler 回傳之前（n=12–14）。
2. **推送在行真正寫出時才出現**，也就是觸發它的程式碼讓出控制權之後（n=15–17）。
3. **回應排在推送之後**：c1 先收到 `turn.started`，才收到 `turn.start` 的回應，因為它們共用同一個佇列。
   [S2 協定](s2-protocol.md) 第 4.5 節說兩者到達順序不保證，client 不能依賴任何一種順序。
4. **重試看得出來**：n=19 到 n=20 的 100 毫秒是重試前的等待，不是 LLM 慢。

### 6.2 回答第 0 節的問題

| 問題 | 怎麼看 |
|---|---|
| `turn.start` 有沒有到？回了什麼？ | 有 `rpc.request` 就是到了；用同一組 `conn` + `id` 找 `rpc.response` |
| 事件推給了哪幾條連線？ | 同一組 `stream` + `session_id` + `seq` 的所有 `push`；有 `event` 卻沒有 `push`，見第 8 節 |
| LLM 收到、回了什麼？花多久？ | 用 `session_id` + `turn` + `step` 找 `llm.http.*`，打開 `body_file`；耗時是同一個 `attempt` 兩筆的 `t_ms` 相減 |

```bash
# 一個請求和它的回應
jq -c 'select(.record.conn == "c1" and .record.id == 3)' trace.jsonl

# 一個事件推給了哪些連線
jq -r 'select(.record.kind == "push" and .record.stream == "session"
              and .record.session_id == "s-1a2b3c4d" and .record.seq == 3) | .record.conn' trace.jsonl

# 某一步的 LLM 呼叫，每次嘗試各一組
jq -c 'select((.record.kind | startswith("llm.http."))
              and .record.session_id == "s-1a2b3c4d" and .record.turn == 1 and .record.step == 1)' trace.jsonl
```

## 7. 開關、檔案與失敗處理

| 項目 | 決定 |
|---|---|
| 開關 | 預設關閉。`HARE_TRACE_DIR` 或 `hare-core --trace-dir` 設成目錄就開啟，設成空字串就關閉 |
| 位置 | `<trace_dir>/<啟動時間>-<pid>/trace.jsonl`，以及 `llm/<n>-request.json`、`llm/<n>-response.json`（不是 JSON 時 `.txt`） |
| 權限 | 目錄 `0700`、檔案 `0600`：內容包含對話和 workspace 裡的檔案內容 |
| 機密 | 不記 HTTP header（Authorization 裡有 API key）；`Config` 的 `SecretStr` 不會出現在任何紀錄 |
| 寫入失敗 | `TraceWriter` 接住 `OSError`，跳過那一筆，下一筆照試。一段連續失敗只記一次 `log.error`，恢復時記一次 `log.warning`（`the trace lost n=a-b`）。跳過的紀錄在檔案裡留下 `n` 的缺號，讀的人看得到（[`hare trace`](trace-cli.md) 第 4 節）。寫到一半失敗的行，下一筆會先補換行，不會連累它。`Tracer.emit` 從不往外拋例外，trace 壞掉不能影響 agent |
| 開頭與結尾 | 第一筆一定是 `trace.started`；`Tracer.close()` 寫 `trace.closed`，之後的 emit 都略過 |
| 關閉 | 在 `server.close()` 之後（圖 E） |

預設關閉的代價是：出問題時如果沒開，就無法回頭查。但一直開著，LLM body 的總量會隨步數平方成長。

## 8. 不涵蓋的部分

- **客戶端有沒有收到**：`push` 只證明 `drain()` 回傳了，資料已經交給作業系統。
  要確認客戶端處理了，得在 `RpcClient` 也加 trace；`conn.opened` 的 peer 埠號就是客戶端那一側的本機埠號，可以對起來。
- **事件為什麼沒送出**：trace 裡會有 `event` 卻沒有 `push`。可能是沒人訂閱、事件太長（`event too long to send`），
  或客戶端讀太慢被斷線（`dropping the connection`）。後兩種已經寫在 `hare-core.log`，要對照著看。
- **純 handler 的耗時**：`rpc.response` 的耗時包含佇列等待。
- **`hare chat --local`**：沒有 IPC。之後可以讓它也用 `SessionTrace`，記錄事件和 LLM。
- **`EchoLLM`**：沒有 HTTP，只會有 `event` 紀錄。

## 9. 考慮過但沒採用

| 做法 | 為什麼不用 |
|---|---|
| 把 `Tracer` 傳進每一層的建構子，各層自己記 | 每多一個觀測點，業務程式碼就多一段和功能無關的程式碼，而且各層都得認識 trace |
| 包住 httpx transport 攔截 LLM 請求 | 實測 httpx 0.29：傳入自訂 transport 後，`AsyncClient` 不再使用 `HTTPS_PROXY`，開 trace 就改變了網路行為 |
| 用 `TracingProvider` 包住 `LLM.complete()` | 看到的是內部的 `Message`，不是實際送出的 JSON；看不到 503 重試；`reasoning_content` 已被丟掉。它看得到的步驟、耗時、usage，`llm.requested` 和 `llm.replied` 事件大多已經有 |
| 用 `ContextVar` 傳 trace id | 連線的寫出者是另一個 task，context 過了佇列就斷了；協定裡現成的識別碼已經夠用 |
| 包住 `StreamReader` 和 `StreamWriter` | 能連 `LineTap` 的幾行呼叫都省掉，但得模仿 `transport`、`drain`、`wait_closed` 等介面，比 callback 更脆弱 |
| 寫進 `hare-core.log`（DEBUG） | log 是給人讀的文字，混著所有模組；trace 需要每一行都是同一種結構、有全域順序，body 還要另存 |
| OpenTelemetry | 單一行程、單一 event loop，全域流水號已經給出完整順序；一個事件推給 N 條連線也不是樹狀結構。需要時可以把這裡的紀錄轉成 span |

## 10. 實作步驟

每一步都能單獨使用、單獨測試：

1. **IPC 與廣播**：`TraceRecord`、`TraceEntry`、`Tracer`、`JsonlTraceWriter`、`decode_line`、`TraceTap`；
   `LineTap` 接進 `SocketServer` 和 `EventForwarder`；`Config.trace_dir`、`--trace-dir`、`.env.example`。
   完成後能回答第 0 節的前兩個問題。
   測試：`decode_line` 的單元測試（含 `stream`、看不懂的行、截斷）；用 list 當 Writer 的整合測試，驗證第 6.1 節的順序；Writer 寫入失敗後停用。
2. **事件**：`SessionTrace.on_record`，在 `SessionRegistry.create` 裡比 `_observe` 早訂閱；`session_id` 提前產生。
   測試：`event` 排在它觸發的 `push` 之前。
3. **LLM**：`HttpEvent` 與 `OpenAIChatLLM` 的 `observe`（改用 `build_request`）、`make_llm` 和 `LLMFactory` 多一個參數、
   Writer 另存 body。完成後能回答第三個問題。
   測試：用 `httpx.MockTransport` 驗證 503 重試各記一組、body 是實際送出的 bytes、header 不出現。
   `tests/unit/core/test_sessions.py`、`tests/integration/test_chat_remote.py`、`tests/integration/test_tui.py`
   裡的 `make_llm` 替身要跟著改。
4. **文件**：RUNBOOK 加上 trace 的開法和第 6.2 節的查法。
