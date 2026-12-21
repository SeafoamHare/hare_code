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
- **連線的第一行必須是 JSON 物件**，否則回一個錯誤就斷線（2026-12-11）。任何網頁都能讓瀏覽器對本機的 port 送出 `text/plain` 的 POST：HTTP 標頭只會被當成一行行壞掉的訊息，接著 body 裡的 JSON 就會被執行。HTTP 請求的第一行不可能以 `{` 開頭，所以看第一行就能擋下。這不是驗證身分：本機的任何行程仍然能連上來，上面「影響」提到的安全缺口還在。

事件推送和訂閱的決定見 [ADR 0003](0003-push-events-as-notifications.md)，細節見 [S2 協定](../design/s2-protocol.md)。

## 修訂：S3（2026-12-14，2026-12-18 補記）

- **加入 `bash` 和 `write_file` 時，沒有補上驗證。** 上面「影響」說 agent 能執行指令之後一定要補；實際上改用兩道防線：hare-core 預設只聽 `127.0.0.1`，
  而且會改動東西的工具預設要使用者核准（[ADR 0004](0004-tool-permission-model.md)）。
- **核准防的是模型，不是其他程式。** 能連上的本機程式可以建立 bash 設成 `allow` 的 session，也可以用 `tool.approve` 代替使用者回答，
  等於能以你的身分執行指令。在單人使用的電腦上接受這個風險，理由見 [bash 4.4](../design/bash.md#44-hare-core-與協定) 和 [bash 7](../design/bash.md#7-考慮過但沒採用)。
- **所以缺口還在，只是範圍限定在本機。** `HARE_HOST` 不能設成其他位址；要讓別的機器連進來，必須先加上驗證，並另外寫一篇 ADR。

## 修訂：容器（2026-12-18）

- **容器裡是唯一的例外：`HARE_HOST` 是 `0.0.0.0`。** 不這樣就收不到從主機轉進來的連線。「只限本機」改由 compose 把 port 開在主機的 `127.0.0.1` 來保證，
  缺口的範圍不變，見 [ADR 0006](0006-run-hare-core-in-a-container.md)。
- hare-core 聽非本機位址時會印出 WARNING，提醒沒有驗證。

## 修訂：Kubernetes（2026-12-19）

- **在 Kubernetes 裡回到只聽 `127.0.0.1`。** K8s 裡 Pod 預設互通，且 `NetworkPolicy` 在不支援的 CNI 上會靜默失效；因此 Helm chart 覆寫映像的 `HARE_HOST=0.0.0.0`，只透過 `kubectl port-forward` 經 K8s API 驗證連入，見 [ADR 0007](0007-run-hare-core-on-kubernetes.md)。

## 修訂：遠端連線（2026-12-21）

- **對外的入口是另一個傳輸：必須驗證的 WebSocket。** 上面 S3 修訂說「要讓別的機器連進來，必須先加上驗證，並另外寫一篇 ADR」，那一篇是 [ADR 0008](0008-websocket-and-token-auth.md)。
  切分規則不變：一則 WebSocket text message 就是這裡的一行，JSON-RPC、事件與 1 MiB 上限都沿用。
- **S0 不選 WebSocket 的理由，在需要對外時不再成立。** 多一個相依套件，換來 TLS、Gateway 轉送與握手時的驗證，比在 TCP 上自己做划算。
- **這裡的 TCP 不變**：仍然沒有驗證、只聽 `127.0.0.1`（容器裡的例外與 Kubernetes 的做法照上面兩段），留給本機、Pod 裡的探針、`kubectl exec` 和 `port-forward`。
- **缺口的範圍又縮小一次，但還在。** 從別的機器連進來要 token；能連上本機 TCP 的程式，包括同一個 Pod 裡模型執行的指令，仍然能以使用者的身分做任何事。
  經 WebSocket 的連線能做的事比 TCP 少，見 [ADR 0010](0010-remote-connections-have-a-permission-cap.md)。
