# ADR 0001：client 與 agent 之間採用 JSON-RPC 2.0

- 狀態：已採用
- 日期：2026-12-02

## 背景

hare_code 的 client（CLI、TUI）和 agent（core）會跑在不同行程，需要一個訊息格式來溝通。這個格式要能做到：

- 把回應對回原本的請求，因為同時可能有好幾個請求在跑，回應的順序也不一定跟送出的順序一樣。
- 雙向溝通。agent 也會主動問 client，例如「可以執行這個指令嗎？」，所以不能只有 client 發問、agent 回答。
- 單向事件，不需要回應，例如串流 token、進度通知。
- 結構化的錯誤，讓程式能判斷是哪一類錯誤，而不是只能比對錯誤字串。

## 決定

訊息外框採用 [JSON-RPC 2.0](https://www.jsonrpc.org/specification)。實作放在 `hare_code.protocol.envelope`，用 pydantic 定義模型並做驗證。

method 名稱以模組為前綴，例如 `core.ping`。

## 考慮過的其他做法

- **自訂 JSON 格式**（像 `experiments/step1_echo.py` 的 `{"cmd": "ping"}`）：最簡單，但 id 對應、錯誤格式、通知這些問題都得自己重新設計一次。
- **HTTP REST**：天生是一問一答，agent 很難主動向 client 發請求，串流也得另外接 SSE 或 WebSocket。
- **gRPC / protobuf**：有型別、效能好，但需要 schema 編譯步驟，除錯時也不能直接看懂傳輸內容，對學習專案太重。

## 影響

- LSP 和 MCP 都用 JSON-RPC，在這裡學到的東西可以直接套用到那兩個協議。
- JSON-RPC 只規範訊息本身，不規範傳輸方式。訊息之間怎麼切開（換行分隔，或 `Content-Length` 標頭）屬於 transport 層，要另外寫一篇 ADR 決定。
- 錯誤碼 -32768 到 -32000 是規格保留的範圍。我們自己的應用錯誤碼不能用這個範圍。
- 目前不支援 batch（一次送出一個陣列的請求），需要時再加。
- 通知（沒有 `id` 的請求）：agent 照常執行，但依規格不回任何東西，連錯誤也不回；失敗只記在 agent 的 log。沒有 `id` 但格式不合法的訊息仍回 `INVALID_REQUEST`。
