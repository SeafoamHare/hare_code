# ADR 0003：daemon 以 JSON-RPC notification 推送事件，client 依範圍訂閱

- 狀態：已採用
- 日期：2026-12-09

## 背景

S2 把 agent loop 搬進 hare-core。一個 turn 可能跑好幾分鐘，TUI 要在這段時間裡即時看到過程：LLM 的回覆、工具的執行和結果。
TUI 也可能同時顯示「所有 session 的概覽」和「單一 run 的詳細過程」，並且能從概覽點進一個已經跑到一半的 run。

ADR 0001 的背景提到需要「單向事件」，但它的決定只涵蓋 client 送給 agent 的 notification。ADR 0002 只規定一行一則訊息，以及請求依序處理。
所以還有三件事沒有決定：

1. 事件在連線上長什麼樣子，client 怎麼跟回應分開。
2. client 怎麼指定要收哪些事件。
3. 中途才訂閱的 client，怎麼補上之前發生的事。

## 決定

1. **事件是 JSON-RPC notification，和回應走同一條連線。**
   每個事件都是 `{"jsonrpc":"2.0","method":"event","params":{session_id, seq, at, event}}`，沒有 `id`，client 不回應。
   `event` 依 `type` 欄位區分種類。client 讀到一行時，有 `id` 的是回應，`method` 為 `"event"` 的是事件。
   client 必須略過讀不懂的 notification 和事件，不能因此斷線。

2. **訂閱範圍就是要掛到哪一個 `EventBus`。**
   每個 session 有自己的 bus，送出 turn 的完整過程；`session.subscribe` 掛到這裡。
   daemon 也有一個 bus，只送出 session 建立、狀態改變和關閉的摘要；`core.subscribe` 掛到這裡。
   每條連線有一個 `EventForwarder`，它就是掛在這些 bus 上的訂閱者；連線結束時，它取消自己所有的訂閱。
   不依事件類型篩選：訂閱一個範圍，就收到那個範圍的全部事件。

3. **訂閱時在同一個回應裡帶回快照。**
   `core.subscribe` 的回應包含當下所有 session 的狀態和事件流的 `seq`。快照和訂閱在同一段同步程式碼裡完成，之後的變化都以事件送出。

4. **用 `since_seq` 補發事件。**
   每個 session 在記憶體裡保留最近的事件（環狀緩衝區）。`session.subscribe` 可以帶 `since_seq`，daemon 先補發 `seq` 比它大的事件，再接著送即時事件。
   補發和掛上 bus 之間沒有 `await`，所以不會重複也不會遺漏。已經被擠出緩衝區的事件只能看 session 錄影檔，回應裡的 `replay_from` 讓 client 知道有沒有缺口。

5. **`turn.start` 在 turn 開始執行時就回應，turn 的過程和結果都以事件送出。**

規則和循序圖見 [S2 協定](../design/s2-protocol.md)；連線上的確切格式由 `hare_code.protocol` 的 model 定義，[`WIRE_PROTOCOL.md`](../WIRE_PROTOCOL.md) 從它們產生。

## 考慮過的其他做法

- **每行直接是 `{"type": ...}` 的裸物件**：client 一樣得先分辨回應和事件，而且連線上會出現兩種完全不同形狀的訊息，不再全是 JSON-RPC。
- **另開一條連線專門送事件**：client 讀取比較單純，但要管理兩條連線的建立、斷線和重連，`turn.start` 的回應和它的事件也分散在兩條連線上，難以對應。
- **`turn.start` 等 turn 結束才回應**（請求涵蓋整個 turn，過程用 notification 送出）：ADR 0002 規定同一條連線上的請求依序處理，這個請求一卡就是好幾分鐘，`turn.cancel` 會排在它後面送不進去。
- **中央廣播器加上 topic 路由表**：每個 session 的 `EventBus` 本來就會把事件送給所有訂閱者，再做一個廣播器等於把同樣的分送邏輯寫第二次。它只有在需要跨 session 或依事件類型路由時才划算，目前沒有這種需求。
- **依事件類型篩選訂閱**：概覽只需要精簡的資訊，這由 daemon 範圍的摘要事件提供，不必讓 client 自己挑事件類型。
- **先呼叫 `session.list`，再訂閱**：兩次呼叫之間建立的 session，可能既不在清單裡，也沒有送出事件。
- **提供 `session.history` 回傳整段 history**：內容沒有上限，會碰到單行 1 MiB 的限制而需要分頁；而且 client 要另外寫一套渲染 history 的程式。補發事件和即時事件格式相同，只需要一套。
- **不補發**：從概覽點進執行中的 run 時，前面的過程會是一片空白。

## 影響

- **client 必須只有一個讀取者，並依每一行的形狀分派。** `RpcClient` 的 `_read_loop` 已經這樣實作：回應依 `id` 交給等待中的呼叫，事件交給 `on_event`。`on_event` 必須很快、不阻塞，否則排在它後面的回應也會延遲。
- **回應和事件之間沒有順序保證。** 例如 `turn.start` 的回應和 `turn.started` 事件哪個先到不一定。client 用 `session_id` 加 `turn`，或用 `seq` 把它們對起來。
- **事件不是完整紀錄。** 工具結果只帶最多 4096 字元的 preview，太舊的事件會被擠出緩衝區。完整內容只存在 session 錄影檔。
- **慢的 client 會被斷線。** 每條連線的事件佇列有上限，滿了 daemon 就關閉那條連線，不讓一個慢的 client 拖慢 agent。client 重新連線後，可以用 `since_seq` 補上錯過的事件。
- **daemon 的記憶體用量隨 session 數量增加。** 每個 session 都保留一個環狀緩衝區。
- **新增事件種類不會影響舊的 client，但移除或修改欄位會。** 舊的 client 會略過讀不懂的事件。已經存在的事件如果要移除或改欄位，就必須同時更新兩端。
- **任何能連上 daemon 的本機程式，都能訂閱任何 session。** 事件裡有使用者的輸入、模型的回覆和檔案內容的 preview。ADR 0002 記下的「沒有驗證機制」這個缺口，因此變得更嚴重；S3 加入會寫檔或執行指令的工具之前一定要補上。
- **這裡只決定了 daemon 單向推送給 client 的事件。** ADR 0001 預告過 agent 會主動向 client 發出需要回答的請求，例如執行指令前先徵求同意。這種帶 `id` 的請求不在本 ADR 的範圍內；目前的 `RpcClient` 收到它會當成協定錯誤而斷線，加入這個功能時要另外決定。

## 修訂：S3（2026-12-14，2026-12-18 補記）

- **核准不是用 server 送出的請求做的。** 上面最後一點預告的「帶 `id` 的請求」沒有出現：daemon 送出 `approval.requested` 事件，
  client 用一般的請求 `tool.approve` 回答。這樣每個觀看的 client 都能回答，也不用改 `RpcClient`。細節見 [bash 4.4](../design/bash.md#44-hare-core-與協定)。
- **沒有驗證的缺口沒有在 S3 補上**，改以只聽本機和核准限制風險，見 [ADR 0002](0002-tcp-ndjson-transport.md) 的 S3 修訂。
