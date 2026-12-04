# RUNBOOK：設定與故障排查

## 設定

| 環境變數 | 預設 | 用途 |
|---|---|---|
| `HARE_HOST` | `127.0.0.1` | `hare-core` 監聽、`hare` 連線的位址 |
| `HARE_PORT` | `7437` | 同上的 port，0–65535 |

優先順序，高的先：

1. 命令列參數：`--host`、`--port`（`hare ping` 另有 `--timeout`，預設 5 秒）
2. 真正的環境變數
3. `.env`：從目前目錄往上找到的第一個
4. 內建預設（`src/hare_code/protocol/transport.py`）

`.env` 不會蓋掉已經存在的環境變數。範本在 `.env.example`：

```bash
cp .env.example .env
```

`.env` 已經在 `.gitignore` 裡。agent 目前沒有任何驗證機制，`HARE_HOST` 請保持 `127.0.0.1`
（[ADR 0002](adr/0002-tcp-ndjson-transport.md)）。

### 結束碼

| 結束碼 | `hare ping` | `hare-core` |
|---|---|---|
| 0 | 收到 pong | 正常結束（含 Ctrl-C） |
| 1 | ping 失敗（見下方各種錯誤） | 無法監聽 |
| 2 | 設定無效，或命令列參數錯誤 | 同左 |

### log

`hare-core` 的 log 寫到 stderr，等級 INFO，每條連線的開啟與關閉都會記一筆。
handler 失敗時，完整 traceback 只會出現在這裡；client 只會收到 `-32603 Internal error`。

## 故障排查

先確認 agent 有沒有在聽：

```bash
lsof -nP -iTCP:7437 -sTCP:LISTEN
```

再繞過 CLI，直接送一行看看：

```bash
printf '{"jsonrpc":"2.0","id":1,"method":"core.ping"}\n' | nc -w 1 127.0.0.1 7437
```

有回一行 `{"jsonrpc":"2.0","id":1,"result":...}`，代表 agent 正常，問題在 client 這一端。
錯誤碼的意義見 [Wire Protocol](WIRE_PROTOCOL.md#錯誤碼)。

### `hare: ping failed: cannot reach the agent at 127.0.0.1:7437 (is hare-core running?)`

連線被拒絕，那個位址沒有東西在聽。

- 還沒啟動：`uv run hare-core`。
- 兩邊的 port 不一樣：檢查 `HARE_PORT`、`.env`、`--port`。兩個指令是在不同目錄執行的話，可能各自讀到不同的 `.env`。

### `hare-core` 印出 `cannot listen on 127.0.0.1:7437: ... address already in use`

port 已經被占用，通常是另一個 `hare-core` 還在跑。

- 用上面的 `lsof` 找出 PID。如果是舊的 agent，結束它。
- 或者換一個 port，client 那邊也要一起改：`HARE_PORT=7438`。

### `hare: invalid config: HARE_PORT='abc': Input should be a valid integer, ...`

環境變數有值但不能用，結束碼 2。訊息會指出是哪個變數、值是什麼。

- 先看真正的環境：`env | grep HARE_`。
- 再看 `.env`：從目前目錄往上找。真正的環境變數優先，所以只改 `.env` 可能沒有效果。

### `hare: ping failed: core.ping: no reply within 5.0s`

連上了，但時限內沒收到回應。

- 那個 port 上跑的可能不是 `hare-core`。用 `lsof` 看行程名稱。
- agent 卡住了：看它的 stderr log。
- 機器很慢的話，可以先用 `--timeout 30` 確認是不是單純太慢。

### `hare: ping failed: core.ping: reply is not a JSON-RPC response`

收到的那一行不是 JSON-RPC 回應。那個 port 上幾乎可以確定是別的服務。

### `hare: ping failed: core.ping: result does not match PongResult`

回應是合法的 JSON-RPC，但 `result` 的形狀跟這個 client 預期的不同，通常是 client 和 agent 的版本不同。
兩邊都在同一個專案裡執行 `uv sync`，然後重新啟動 `hare-core`。

### `hare: warning: agent is X, this client is Y`

ping 成功了，只是版本不同。目前不會擋下來，但協議一改就會變成上面那個錯誤。處理方式相同。

### `hare: ping failed: core.ping: agent closed the connection`

agent 沒有回應就斷線了。

- 送出的那一行超過 64 KiB：agent 已經無法判斷訊息在哪裡結束，只能斷線。
- agent 當掉或被結束了：看它的 stderr。

## `make verify-s0` 失敗

各步驟依序執行，遇到第一個失敗就停下來。

| 失敗的步驟 | 原因與處理 |
|---|---|
| `uv sync --frozen` | `uv.lock` 跟 `pyproject.toml` 對不上。執行 `uv lock`，然後連同 `uv.lock` 一起 commit。 |
| `ruff check` / `ruff format --check` | 執行 `make fmt`。剩下修不掉的照訊息手動改。 |
| `mypy` | 型別錯誤。strict 模式，`src`、`tests`、`scripts` 全都會檢查。 |
| `pytest tests/unit` / `tests/integration` | 看失敗的測試。改了協議模型時，wire format 測試通常會先抓到。 |
| `gen_protocol_doc.py --check` | 協議模型改了，但 `docs/WIRE_PROTOCOL.md` 沒有更新。印出的 diff 就是差異。執行 `make docs`，然後連同模型一起 commit。 |

新增 JSON-RPC 方法時，要在 `protocol/commands.py` 的 `METHODS` 登記。
沒有登記的話，`tests/unit/core/test_app.py` 會失敗，因為這個方法也不會出現在 `WIRE_PROTOCOL.md` 裡。
