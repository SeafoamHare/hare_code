# ADR 0002：傳輸層採用 TCP 加上換行分隔的 JSON（NDJSON）

- 狀態：已採用
- 日期：2026-12-03

## 背景

ADR 0001 決定了訊息格式用 JSON-RPC 2.0，但 JSON-RPC 只規範訊息本身，沒有規定訊息怎麼在連線上傳送，也沒有規定一則訊息在哪裡結束。TCP 只是一串連續的 bytes，所以需要一個切分訊息的規則（framing）。

## 決定

- **傳輸方式**：agent 在 `127.0.0.1:7437` 用 TCP 監聽。host 和 port 可以用 `hare-core --host --port` 修改。
- **切分規則**：一則 JSON-RPC 訊息等於一行。訊息必須是單行 JSON，並以 `\n` 結尾。空白行一律忽略。
- **處理順序**：同一條連線上的請求依序處理，回應的順序跟請求一樣。

## 考慮過的其他做法

- **`Content-Length` 標頭**（LSP，即 Language Server Protocol 的做法）：訊息內容可以包含換行，但用 nc 手動輸入時得自己算位元組數，不方便除錯。
- **stdio**（MCP 本機模式的做法）：client 必須負責啟動 agent 行程，而且同一時間只能有一個 client。S0 想要的是能用 nc 隨時連上去測試。
- **WebSocket / HTTP**：需要額外的相依套件，而且多了一層協議。

## 影響

- 用 nc 就能除錯：`printf '{"jsonrpc":"2.0","id":1,"method":"core.ping"}\n' | nc 127.0.0.1 7437`。
- 送出的 JSON 不能是排版過的多行格式。`model_dump_json()` 預設輸出就是單行，符合要求。
- 一行的長度受 asyncio `StreamReader` 的上限限制（預設 64 KiB）。超過時 agent 會直接關閉連線。之後如果要傳送檔案內容，需要重新檢討這個上限。
- 目前沒有任何驗證機制，本機的任何行程都能連上來。等 agent 能執行指令之後，這是一定要補上的安全缺口。
- 依序處理代表一個很慢的請求會擋住同一條連線上後面的請求。等加入 LLM 呼叫時，要改成每個請求各自執行，再靠 `id` 對回應答。

## 修訂：S2（2026-12-09）

- **單行上限改為 1 MiB**。S2 起事件會帶著模型的回覆和使用者輸入的文字，可能超過 64 KiB。工具結果不會整份傳送，只送最多 4096 字元的 preview。
- **server 會主動送出 notification**。事件以 `method: "event"`、沒有 `id` 的 JSON-RPC notification 推送，隨時可能夾在回應之間。client 依每一行有沒有 `id` 分辨回應和事件。
- **請求仍然依序處理**。會跑很久的 `turn.start` 改成一開始執行就回應，turn 在背景執行，所以不會擋住後面的 `turn.cancel`。

事件推送和訂閱的決定見 [ADR 0003](0003-push-events-as-notifications.md)，細節見 [S2 協定規劃](../design/s2-protocol.md)。
