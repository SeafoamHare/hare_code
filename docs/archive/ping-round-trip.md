# `hare ping` 一次往返：JSON-RPC 信封怎麼組裝、傳遞、拆解

> 已封存（2026-12-18），不再隨程式碼更新。它是 S0 的教學圖解；現在的協定見 [S2 協定](../design/s2-protocol.md) 和 [WIRE_PROTOCOL](../WIRE_PROTOCOL.md)。

對應程式碼：`cli/commands/ping.py`、`rpc_client.py`、`core/server.py`、`core/dispatch.py`、
`core/handlers.py`、`protocol/envelope.py`、`protocol/commands.py`。

這份文件分三種圖，各管一件事：

| 圖 | 負責 |
|---|---|
| 整體流程圖（第 1 節） | 從頭到尾有哪些步驟、在哪裡分岔 |
| 循序圖 A、B、C（第 2 節） | 關鍵步驟裡，參與者之間怎麼傳訊息 |
| B-1、B-2 流程圖和 C 的檢查表（第 2 節） | 關鍵步驟內部的判斷和錯誤碼 |

## 1. 整體流程

節點是動作、判斷、起點與終點；箭頭代表控制流程的方向。`[[ ]]` 是子流程，細節見第 2 節的同名小節。

```mermaid
flowchart TD
    Start([使用者執行 hare ping]) --> Args[解析 --host、--port、--timeout]
    Args --> Conn{連線到 agent 成功？}
    Conn -- "否：AgentUnavailable / AgentTimeout" --> Fail
    Conn -- 是 --> A[["A：組裝並送出請求"]]
    A --> B[["B：agent 拆解、分派並回應"]]
    B --> Recv{timeout 內收到回應？}
    Recv -- "否：AgentTimeout / AgentUnavailable" --> Fail
    Recv -- 是 --> C[["C：拆解並驗證回應"]]
    C --> Valid{回應有效？}
    Valid -- "否：ProtocolError / RpcCallError" --> Fail
    Valid -- 是 --> Ver{CLI 與 agent 版本相同？}
    Ver -- 否 --> Warn[stderr 印出版本警告] --> Pong
    Ver -- 是 --> Pong[stdout 印出 pong]
    Pong --> EndOk([exit 0])
    Fail[stderr 印出 hare: ping failed 和原因] --> EndFail([exit 1])
```

客戶端的每一種失敗都是 `ClientError` 的子類別，最後統一由 `cli/commands/ping.py` 印出錯誤並回傳 1。

## 2. 關鍵步驟

循序圖裡，lifeline 是物件實例（`:類別`）或元件；方法呼叫畫成訊息。`«create»` 表示這則訊息建立了該物件。

連線上只傳遞 bytes，物件從來不會跨過連線。所以客戶端和 agent 各自有自己的
`:JsonRpcRequest`、`:PingCommand`、`:PongResult`、`:JsonRpcSuccess`，它們是同一個類別建出來的不同實例。

### A：組裝並送出請求

組裝順序由內往外：內層 payload → 外層信封 → 字串 → 加上 `\n` 成為一行 bytes。

```mermaid
sequenceDiagram
    autonumber
    participant CLI as hare CLI<br/>(cli.commands.ping)
    participant C as :RpcClient
    participant PC as :PingCommand
    participant Rq as :JsonRpcRequest
    participant Net as TCP 連線

    CLI->>C: «create» RpcClient.connect(host, port, timeout)
    C->>Net: asyncio.open_connection(host, port)
    Net-->>C: reader, writer
    CLI->>PC: «create» PingCommand()
    CLI->>C: call("core.ping", params, PongResult, timeout)
    Note right of CLI: params 是剛建立的 :PingCommand 實例<br/>PongResult 是類別，告訴 call() 要把 result 轉成什麼
    activate C
    C->>PC: model_dump(mode="json")
    PC-->>C: {}（dict，不是字串）
    C->>C: next(self._ids)，得到 id = 1
    C->>Rq: «create» JsonRpcRequest(id=1, method="core.ping", params={})
    C->>Rq: model_dump_json()
    Rq-->>C: {"jsonrpc":"2.0","id":1,"method":"core.ping","params":{}}（str）
    Note over C: .encode() 再加上 b"\n"，成為一行 bytes
    C->>C: «create» Future，放進 _pending[1]
    Note right of C: 先登記再送出：回應可能在 call() 開始等待之前就到
    C->>Net: writer.write(一行 bytes)，然後 drain()
    Note over C: 接著等待 _pending[1] 的 Future，自己不讀連線（見 C）
    deactivate C
```

### B：agent 拆解、分派並回應

拆解順序由外往內：一行 bytes → 外層信封 → 依 `method` 查路由 → 內層 payload。

```mermaid
sequenceDiagram
    autonumber
    participant Net as TCP 連線
    participant S as :SocketServer
    participant D as :Dispatcher
    participant Rq as :JsonRpcRequest
    participant T as :DispatchTable
    participant PC as :PingCommand
    participant H as ping handler
    participant PR as :PongResult
    participant Rs as :JsonRpcSuccess
    participant Er as :JsonRpcError
    participant F as :EventForwarder
    participant W as writer :Task

    Net->>S: reader.readline() 讀到一行 bytes
    S->>D: handle_line(line, forwarder)
    activate D
    D->>D: handle(line)
    alt 五層驗證都通過
        D->>Rq: «create» JsonRpcRequest.model_validate_json(line)
        D->>T: lookup("core.ping")
        T-->>D: Route(params_model=PingCommand, handler)
        D->>PC: «create» PingCommand.model_validate(request.params)
        D->>H: await handler(params, forwarder)
        H->>PR: «create» PongResult(server_version, uptime_ms)
        H-->>D: PongResult
        D->>PR: model_dump(mode="json")
        PR-->>D: {"server_version":"0.0.1","uptime_ms":25524}（dict）
        D->>Rs: «create» JsonRpcSuccess(id=request.id, result=dict)
    else 某一層失敗（之前已通過的步驟照常執行）
        D->>Er: «create» make_error(id, code, message, data)
    end
    Note over D: 對回應物件呼叫 model_dump_json()，再 .encode()
    D-->>S: bytes（handle_line 的回傳值）
    deactivate D
    S->>F: send_line(bytes)
    F->>W: 放進有界佇列（不等待）
    W->>Net: writer.write(bytes + b"\n")，然後 drain()
```

`SocketServer` 從頭到尾不看信封內容，只負責「切出一行、交出去、把回應交給這條連線的 `EventForwarder`」。
`EventForwarder` 每條連線一個，是唯一的寫出者：回應和推送事件排在同一個佇列，由 `writer :Task`（執行 `EventForwarder._write_lines()`）依序寫出，所以不會交錯成半行。
handler 只拿到 `PingCommand` 和這條連線（`Connection`），只回傳 `PongResult`，完全不知道 `id`。ping 用不到連線；`session.subscribe` 這類 handler 會用它來訂閱事件。

B 的分支細節分成兩張流程圖，都只畫 agent 行程內部，箭頭全部是控制流程。

**B-1：SocketServer 連線迴圈**。對應循序圖 B 的第一則和最後幾則訊息：讀到一行、交給 Dispatcher、把回應交給 forwarder。
`[[ ]]` 的 `Dispatcher.handle_line` 展開在 B-2。

```mermaid
flowchart TD
    Open([連線建立]) --> Read[讀取一行]
    Read --> TooLong{超過 1 MiB？}
    TooLong -- 是 --> Drop[關閉連線]
    Drop --> Closed([連線結束])
    TooLong -- 否 --> Eof{EOF？}
    Eof -- 是 --> Closed
    Eof -- 否 --> Blank{空白行？}
    Blank -- 是 --> Read
    Blank -- 否 --> Handle[["Dispatcher.handle_line"]]
    Handle --> Write["交給 EventForwarder 排隊寫出"]
    Write --> First{"連線的第一行，而且不是以 { 開頭？"}
    First -- 是 --> Drop
    First -- 否 --> Read
    Closed --> End["EventForwarder.aclose()：退出所有訂閱，寫完佇列後關閉"]
```

**B-2：Dispatcher 五層驗證**。也就是循序圖 B 的 `alt` 裡，「哪一層失敗、回什麼錯誤碼」的判斷順序。

```mermaid
flowchart TD
    In([收到一行 bytes]) --> Json{是合法 JSON？}
    Json -- 否 --> E1["-32700 Parse error，id 為 null"]
    Json -- 是 --> Env{信封形狀正確？}
    Env -- 否 --> E2["-32600 Invalid Request"]
    Env -- 是 --> Found{method 已註冊？}
    Found -- 否 --> E3["-32601 Method not found"]
    Found -- 是 --> Params{params 合法？}
    Params -- 否 --> E4["-32602 Invalid params"]
    Params -- 是 --> Run[執行 handler]
    Run --> RunOk{handler 的結果}
    RunOk -- 拋出 RpcError --> E5[使用 RpcError 的錯誤碼]
    RunOk -- 拋出其他例外 --> E6["-32603 Internal error"]
    RunOk -- 回傳 PongResult --> Ok[組裝 JsonRpcSuccess]
    E1 & E2 & E3 & E4 & E5 & E6 --> Err[組裝 JsonRpcError]
    Ok --> Out(["回傳 bytes（不含 \n）"])
    Err --> Out
```

只要讀到完整的一行，不論成功或失敗，agent 一定寫回一行回應。
唯一的例外是一行超過 1 MiB（`MAX_LINE_BYTES`）：這時已經無法判斷一則訊息在哪裡結束，只能直接斷線。
客戶端那邊會看到 EOF，變成 `AgentUnavailable`。

連線的第一行如果不是 JSON 物件，agent 回一行錯誤後就斷線，不再讀後面的內容：網頁可以讓瀏覽器對本機的 port 送出 HTTP POST，
不擋的話，標頭只是幾行壞掉的訊息，body 裡的 JSON 會被當成請求執行（[ADR 0002](../adr/0002-tcp-ndjson-transport.md)）。

### C：拆解並驗證回應

同一條連線上，回應和 agent 主動推送的事件可能交錯送來，所以 `call()` 自己不讀連線。
`RpcClient` 建立時會啟動一個 `asyncio.Task`（下圖的 `reader :Task`），由它執行 `RpcClient._read_loop()`。
它是整條連線唯一的讀取者，依每一行的形狀分派：回應依 `id` 交給等待中的 `Future`，事件交給建立 client 時傳入的 `on_event`。

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant CLI as hare CLI<br/>(cli.commands.ping)
    participant C as :RpcClient
    participant F as :Future
    participant R as reader :Task
    participant Rs as :JsonRpcSuccess
    participant PR as :PongResult
    participant Net as TCP 連線

    Note over R,Net: connect() 起就一直在 readline()
    Net-->>R: readline() 回傳一行 bytes
    R->>Rs: «create» parse_server_line(line)
    Note right of R: TypeAdapter 依欄位判斷是 Success、Error 還是事件
    R->>F: _pending.pop(1).set_result(response)
    F-->>C: response（call() 從等待中醒來）
    activate C
    C->>PR: «create» PongResult.model_validate(response.result)
    C-->>CLI: PongResult
    deactivate C
    CLI->>C: close()（async with 結束）
    C->>R: cancel()
    C->>Net: writer.close()
    CLI->>CLI: 比對 pong.server_version 和 __version__
    CLI-->>U: 印出 pong
```

**C 的檢查**：整體流程圖裡的「回應有效？」分成兩段。前兩項由讀取 task 檢查，後兩項由 `RpcClient.call()` 檢查：

| 順序 | 誰檢查 | 檢查 | 失敗時 |
|---|---|---|---|
| 1 | 讀取 task | 這一行是合法的 JSON-RPC 回應或事件 | 所有等待中的呼叫拋出 `ProtocolError`，連線關閉 |
| 2 | 讀取 task | `response.id` 是某個送出過的 id | 從沒送出過的 id：同上。已經逾時或取消的呼叫的 id：丟掉這一行，連線照常使用 |
| 3 | `call()` | 回應不是 `JsonRpcError` | `RpcCallError`（附上 agent 回傳的 `ErrorObject`） |
| 4 | `call()` | `result` 符合呼叫者提供的 `PongResult` | `ProtocolError`，連線照常使用 |

JSON-RPC 的回應裡沒有 `method`，只有 `id`。客戶端靠 `id` 確認「這是我剛才那個請求的回應」，
但 `result` 該轉成哪個類別，只有呼叫者知道，所以 `call()` 要由呼叫者傳入 `PongResult`。

## 3. 資料在每一步的型別

| 層次 | 組裝（送出方） | 拆解（接收方） |
|---|---|---|
| 內層 payload | `PingCommand()` / `PongResult(...)` | `PingCommand.model_validate(dict)` / `PongResult.model_validate(dict)` |
| ↕ | `.model_dump(mode="json")` → `dict` | 從信封取出 `params` / `result` → `dict` |
| 外層信封 | `JsonRpcRequest(...)` / `JsonRpcSuccess(...)` | `JsonRpcRequest.model_validate_json(bytes)` / `parse_response(bytes)` |
| ↕ | `.model_dump_json()` → `str` | 一次完成 JSON 解析和驗證 |
| 切分（framing） | `.encode() + b"\n"` → `bytes` | `reader.readline()` → `bytes`（client 端在讀取 task 裡） |
| 傳輸 | `writer.write()` + `drain()`（agent 端在 `EventForwarder` 的寫出 task 裡） | TCP |

內層用 `model_dump` 轉成 **dict**，不是字串。如果內層先轉成字串，外層 JSON 裡就會出現
「字串裡包著 JSON」，接收方得解析兩次。

## 4. 誰負責哪一層

| 元件 | 看得到什麼 | 看不到什麼 |
|---|---|---|
| `SocketServer` | 一行一行的 bytes | 信封的內容 |
| `EventForwarder` | 要寫出的一行行 bytes、這條連線的訂閱 | 信封的內容（回應），事件只經過 `to_wire()` 轉換 |
| `Dispatcher` | 信封（`id`、`method`、`params`）和錯誤碼 | 各個 method 的業務邏輯 |
| ping handler | `PingCommand`、`PongResult`、這條連線（用不到） | 信封、`id` |
| `RpcClient` | 信封、`id` 對應、連線 | 指令的意義（由呼叫者提供 `result_model`） |
