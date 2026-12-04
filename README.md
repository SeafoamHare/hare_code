# hare_code

以學習為目的的 AI coding agent：client → agent → LLM → 結果。

目前在 **S0**：`hare` CLI 透過 TCP 上的 JSON-RPC 2.0 呼叫 `hare-core`，完成一次 `ping` 往返。
還沒有接上 LLM。

## 快速開始

需要 Python 3.12 以上和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync
```

在一個終端機啟動 agent：

```bash
uv run hare-core
```

```text
2026-12-04 18:08:54,114 INFO hare_code.core.app: hare-core 0.0.1 listening on 127.0.0.1:7437
```

在另一個終端機送出 ping：

```bash
uv run hare ping
```

```text
pong
```

不透過 CLI，直接用 nc 送一行 JSON-RPC 也可以：

```bash
printf '{"jsonrpc":"2.0","id":1,"method":"core.ping"}\n' | nc -w 1 127.0.0.1 7437
```

```text
{"jsonrpc":"2.0","id":1,"result":{"server_version":"0.0.1","uptime_ms":388}}
```

位址、port、`.env` 的設定方式，以及常見錯誤的處理，見 [RUNBOOK](docs/RUNBOOK.md)。

## 開發

| 指令 | 做什麼 |
|---|---|
| `make check` | ruff、mypy、全部測試（日常用） |
| `make fmt` | 自動修正 lint 並排版 |
| `make docs` | 從協議模型重新產生 [`docs/WIRE_PROTOCOL.md`](docs/WIRE_PROTOCOL.md) |
| `make verify-s0` | S0 驗收：`uv sync --frozen` → ruff → mypy strict → 單元測試 → 整合測試 → 文件檢查 |

改了 `src/hare_code/protocol/` 裡的模型之後要執行 `make docs` 並一起 commit，
否則 `make verify-s0` 的文件檢查會失敗。

測試依資料夾分層，標記由 `tests/conftest.py` 自動加上：

| 資料夾 | 範圍 | 只跑這層 |
|---|---|---|
| `tests/unit/` | 純邏輯，不開 socket、不起子行程 | `uv run pytest -m unit` |
| `tests/integration/` | 同一個行程內的真實 TCP | `uv run pytest -m integration` |
| `tests/e2e/` | 真的啟動 `hare-core` 和 `hare` 子行程 | `uv run pytest -m e2e` |

## 專案結構

```text
src/hare_code/
  protocol/     client 和 agent 共用的線上格式；不依賴 hare_code 的其他部分
    envelope.py   JSON-RPC 2.0 信封與錯誤碼
    commands.py   每個方法的 params / result 模型，以及 METHODS 註冊表
    events.py     agent 主動推送的事件（S2 預留）
    transport.py  預設位址
  core/         agent（hare-core）：TCP server、分派、handler
  cli/          hare 指令
  rpc_client.py 所有 client 共用的連線與呼叫
  config.py     環境變數與 .env
scripts/
  gen_protocol_doc.py  產生 docs/WIRE_PROTOCOL.md
```

## 文件

- [Wire Protocol](docs/WIRE_PROTOCOL.md)：client 與 agent 之間的契約（自動產生）
- [RUNBOOK](docs/RUNBOOK.md)：設定與故障排查
- [`hare ping` 一次往返](docs/design/ping-round-trip.md)：訊息怎麼組裝、傳遞、拆解
- ADR：[0001 採用 JSON-RPC 2.0](docs/adr/0001-use-json-rpc-2.md)、[0002 TCP + NDJSON](docs/adr/0002-tcp-ndjson-transport.md)
