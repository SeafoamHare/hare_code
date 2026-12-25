<!-- 由 scripts/gen_protocol_doc.py 從 hare_code.protocol 的模型產生。
     不要手動編輯：改模型後執行 `make docs`。`make verify` 會檢查這份文件是否過期。 -->

# Wire Protocol

client（`hare`）與 agent（`hare-core`）之間的契約。每個段落的 JSON Schema 都直接來自 pydantic 模型的 `model_json_schema()`。

## 傳輸

訊息可以走 TCP 或 WebSocket，兩者的內容、事件與 `seq` 完全相同，只差在怎麼分隔訊息和誰能連進來。

### TCP

- 預設 `127.0.0.1:7437`（`HARE_HOST` / `HARE_PORT` 或 `--host` / `--port`）。沒有驗證，所以只該聽 loopback。
- 一則訊息 = 一行單行 JSON，以 `\n` 結尾；空白行忽略；單行上限 1 MiB（含換行，`MAX_LINE_BYTES`），超過就斷線。

### WebSocket

- agent 設了 `HARE_WS_HOST` 才聽，port 預設 `7438`（`HARE_WS_PORT`）；client 用 `--url ws://…` 或 `--url wss://…`，和 `--host` / `--port` 擇一。
- 一則 WebSocket 訊息 = TCP 的一行，不含換行；agent 送出的都是 text message。上限同樣是 1 MiB，超過時對方以 close code 1009 關閉連線。
- **握手時驗證**，沒通過的連線不會升級，一則訊息都到不了 agent：
  - 帶 `Origin` 標頭而不在 `HARE_WS_ORIGINS` 裡：HTTP 403。先檢查這一項，網頁因此連 token 對不對都問不出來。命令列 client 不送 `Origin`。
  - agent 設了 `HARE_TOKENS_FILE` 時，沒有 `Authorization: Bearer <token>` 或 token 不對：HTTP 401，附 `WWW-Authenticate: Bearer`。token 只放在這個標頭，不放在 URL；client 從 `HARE_TOKEN` 或 `--token-file` 讀取。
  - `HARE_WS_HOST` 不是 loopback 卻沒有 token 雜湊時，agent 拒絕啟動。
- client 的 `ws://`（明文）只能連 loopback；`wss://` 一律驗證憑證，用系統與 `certifi` 的 CA，或 `--ca-file` 指定的 CA，沒有跳過驗證的選項。
- 雙方每 20 秒送一次 WebSocket ping，讓連線撐過代理的閒置逾時（例如 Envoy 的 300 秒）。
- 經 WebSocket 的連線是**遠端連線**，能要求的比 TCP 少：`session.create` 不接受 `workspace`，只能用 `repo`；`bash`、`write` 不超過 agent 的 `HARE_REMOTE_BASH_MAX`、`HARE_REMOTE_WRITE_MAX`；`session.resume` 一樣受限（見各方法的說明）。
- 帶 token 的連線只碰得到**同一個擁有者**的 session：雜湊檔的一行是 `<雜湊> <名字>`，名字就是擁有者。別人的 session 一律回 `SESSION_NOT_FOUND`，總覽裡也沒有；總覽的 `seq` 每個擁有者各自編號（[ADR 0014](adr/0014-sessions-have-an-owner.md)）。TCP 不受這個限制。

### 兩者共通

- 連線的第一則訊息必須是 JSON 物件（以 `{` 開頭），否則 agent 回一個錯誤就斷線，後面的內容都不執行。這是為了擋下網頁透過瀏覽器送來的 HTTP 請求。
- 同一條連線上的請求依序處理，回應順序與請求相同。例外是 `turn.start`：帶有專案的 `skill` 時可能要等沙箱啟動，後面的請求（例如 `turn.cancel`）不等它，所以要用 `id` 對應回應。
- agent 隨時可能在回應之間送出事件（見「事件」），client 要依每一則訊息的形狀分辨兩者。
- 設計理由：[ADR 0001](adr/0001-use-json-rpc-2.md)、[ADR 0002](adr/0002-tcp-ndjson-transport.md)、[ADR 0008](adr/0008-websocket-and-token-auth.md)、[ADR 0010](adr/0010-remote-connections-have-a-permission-cap.md)。

## 信封（JSON-RPC 2.0）

client 送出 `JsonRpcRequest`；agent 對每一個請求回一行 `JsonRpcSuccess` 或 `JsonRpcError`，`id` 與請求相同。

沒有 `id` 的 `JsonRpcNotification` 是通知：agent 照常執行，但依規格不回任何東西，連錯誤也不回，失敗只記在 agent 的 log。沒有 `id` 但格式不合法的訊息仍回 `INVALID_REQUEST`。

### `JsonRpcRequest`

A call that expects exactly one response carrying the same `id`.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `jsonrpc` | `"2.0"` | 是 |  |  |
| `id` | `string` \| `integer` | 是 |  |  |
| `method` | `string` | 是 |  |  |
| `params` | object[string → 任意 JSON] \| array[任意 JSON] | 否 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "JsonValue": {},
    "RequestId": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "integer"
        }
      ]
    }
  },
  "additionalProperties": false,
  "description": "A call that expects exactly one response carrying the same `id`.",
  "properties": {
    "jsonrpc": {
      "const": "2.0",
      "title": "Jsonrpc",
      "type": "string"
    },
    "id": {
      "$ref": "#/$defs/RequestId"
    },
    "method": {
      "title": "Method",
      "type": "string"
    },
    "params": {
      "anyOf": [
        {
          "additionalProperties": {
            "$ref": "#/$defs/JsonValue"
          },
          "type": "object"
        },
        {
          "items": {
            "$ref": "#/$defs/JsonValue"
          },
          "type": "array"
        }
      ],
      "title": "Params"
    }
  },
  "required": [
    "jsonrpc",
    "id",
    "method"
  ],
  "title": "JsonRpcRequest",
  "type": "object"
}
```

</details>

### `JsonRpcNotification`

A call without `id`. The agent runs it but never replies, not even with an error.

Only a well-formed notification counts: a message that has no `id` and is otherwise
invalid (say, `method` is not a string) is still answered with INVALID_REQUEST.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `jsonrpc` | `"2.0"` | 是 |  |  |
| `method` | `string` | 是 |  |  |
| `params` | object[string → 任意 JSON] \| array[任意 JSON] | 否 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "JsonValue": {}
  },
  "additionalProperties": false,
  "description": "A call without `id`. The agent runs it but never replies, not even with an error.\n\nOnly a well-formed notification counts: a message that has no `id` and is otherwise\ninvalid (say, `method` is not a string) is still answered with INVALID_REQUEST.",
  "properties": {
    "jsonrpc": {
      "const": "2.0",
      "title": "Jsonrpc",
      "type": "string"
    },
    "method": {
      "title": "Method",
      "type": "string"
    },
    "params": {
      "anyOf": [
        {
          "additionalProperties": {
            "$ref": "#/$defs/JsonValue"
          },
          "type": "object"
        },
        {
          "items": {
            "$ref": "#/$defs/JsonValue"
          },
          "type": "array"
        }
      ],
      "title": "Params"
    }
  },
  "required": [
    "jsonrpc",
    "method"
  ],
  "title": "JsonRpcNotification",
  "type": "object"
}
```

</details>

### `JsonRpcSuccess`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `jsonrpc` | `"2.0"` | 是 |  |  |
| `id` | `string` \| `integer` | 是 |  |  |
| `result` | 任意 JSON | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "JsonValue": {},
    "RequestId": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "integer"
        }
      ]
    }
  },
  "additionalProperties": false,
  "properties": {
    "jsonrpc": {
      "const": "2.0",
      "title": "Jsonrpc",
      "type": "string"
    },
    "id": {
      "$ref": "#/$defs/RequestId"
    },
    "result": {
      "$ref": "#/$defs/JsonValue"
    }
  },
  "required": [
    "jsonrpc",
    "id",
    "result"
  ],
  "title": "JsonRpcSuccess",
  "type": "object"
}
```

</details>

### `JsonRpcError`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `jsonrpc` | `"2.0"` | 是 |  |  |
| `id` | `string` \| `integer` \| `null` | 是 |  |  |
| `error` | `ErrorObject` | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "ErrorObject": {
      "additionalProperties": false,
      "properties": {
        "code": {
          "title": "Code",
          "type": "integer"
        },
        "message": {
          "title": "Message",
          "type": "string"
        },
        "data": {
          "$ref": "#/$defs/JsonValue",
          "default": null
        }
      },
      "required": [
        "code",
        "message"
      ],
      "title": "ErrorObject",
      "type": "object"
    },
    "JsonValue": {},
    "RequestId": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "integer"
        }
      ]
    }
  },
  "additionalProperties": false,
  "properties": {
    "jsonrpc": {
      "const": "2.0",
      "title": "Jsonrpc",
      "type": "string"
    },
    "id": {
      "anyOf": [
        {
          "$ref": "#/$defs/RequestId"
        },
        {
          "type": "null"
        }
      ]
    },
    "error": {
      "$ref": "#/$defs/ErrorObject"
    }
  },
  "required": [
    "jsonrpc",
    "id",
    "error"
  ],
  "title": "JsonRpcError",
  "type": "object"
}
```

</details>

### `ErrorObject`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `code` | `integer` | 是 |  |  |
| `message` | `string` | 是 |  |  |
| `data` | 任意 JSON | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "JsonValue": {}
  },
  "additionalProperties": false,
  "properties": {
    "code": {
      "title": "Code",
      "type": "integer"
    },
    "message": {
      "title": "Message",
      "type": "string"
    },
    "data": {
      "$ref": "#/$defs/JsonValue",
      "default": null
    }
  },
  "required": [
    "code",
    "message"
  ],
  "title": "ErrorObject",
  "type": "object"
}
```

</details>

## 錯誤碼

| code | 名稱 | 何時 |
|---|---|---|
| `-32700` | `PARSE_ERROR` | 這一行不是合法的 JSON；`id` 一律為 `null` |
| `-32600` | `INVALID_REQUEST` | 是 JSON，但不符合 `JsonRpcRequest` 的形狀 |
| `-32601` | `METHOD_NOT_FOUND` | `method` 沒有註冊；`data.method` 是收到的名稱 |
| `-32602` | `INVALID_PARAMS` | `params` 不符合該方法的 params 模型；`data` 列出出錯的欄位 |
| `-32603` | `INTERNAL_ERROR` | handler 內部失敗；細節只寫進 agent 的 log |
| `1001` | `SESSION_NOT_FOUND` | `session_id` 不存在、已經關閉，或是別人的 |
| `1002` | `TURN_IN_PROGRESS` | 這個 session 已經有 turn 在執行，或正在壓縮（`session.compact`） |
| `1003` | `LLM_UNAVAILABLE` | 選了 `nim`，但 agent 沒有 `NVIDIA_API_KEY` |
| `1004` | `SESSION_OPEN` | `session.resume` 的 session 還開著，或另一個 hare 行程正在寫它的 session 檔；`data.session_id` |
| `1005` | `CANNOT_COMPACT` | `session.compact`：還沒有可以摘要的 turn（最後一個 turn 一定保留），或壓縮關掉了（`HARE_CONTEXT_TOKENS=0`） |
| `1006` | `CLONE_FAILED` | `session.create` 的 `repo` clone 不下來；`data.reason` 是 `not_found`、`ref_not_found`、`unreachable`、`timeout`、`no_space` 或 `failed`，`data.repo` 是網址。什麼都不留下，沒有 clone 也沒有 session 檔。`repo` 本身不合規則（不是 `https://`、帶帳密）是 `INVALID_PARAMS` |

## 方法

`params` 放在請求信封的 `params`，`result` 放在成功回應的 `result`。

### `core.ping`

#### params: `PingCommand`

沒有欄位：送 `{}` 或省略。

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "properties": {},
  "title": "PingCommand",
  "type": "object"
}
```

</details>

#### result: `PongResult`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `server_version` | `string` | 是 |  |  |
| `uptime_ms` | `integer` | 是 |  | ≥ 0 |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "properties": {
    "server_version": {
      "title": "Server Version",
      "type": "string"
    },
    "uptime_ms": {
      "minimum": 0,
      "title": "Uptime Ms",
      "type": "integer"
    }
  },
  "required": [
    "server_version",
    "uptime_ms"
  ],
  "title": "PongResult",
  "type": "object"
}
```

</details>

### `core.subscribe`

#### params: `CoreSubscribeCommand`

Send this connection the overview: session.created, session.updated, session.closed.

沒有欄位：送 `{}` 或省略。

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "Send this connection the overview: session.created, session.updated, session.closed.",
  "properties": {},
  "title": "CoreSubscribeCommand",
  "type": "object"
}
```

</details>

#### result: `CoreSubscribedResult`

Every session at the moment of subscribing; events carry each change from here on.

There is no separate session.list: a session created between a list and a subscribe
would be in neither. A connection that showed a token gets its owner's sessions only,
with a seq of their own.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `last_seq` | `integer` | 是 |  | ≥ 0 |
| `sessions` | array[`SessionSummary`] | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    },
    "SessionState": {
      "enum": [
        "idle",
        "running",
        "waiting"
      ],
      "type": "string"
    },
    "SessionSummary": {
      "additionalProperties": false,
      "description": "One session as the overview shows it: its state, never the content of its turns.\n\nEvery field is required, null included, so a snapshot never leaves a reader guessing.\nA running session has started at least one turn, and last_outcome is null exactly\nwhen no turn has ended yet.",
      "properties": {
        "session_id": {
          "$ref": "#/$defs/SessionId"
        },
        "workspace": {
          "description": "As in session.create's result",
          "title": "Workspace",
          "type": "string"
        },
        "llm_name": {
          "description": "As in session.create's result",
          "title": "Llm Name",
          "type": "string"
        },
        "state": {
          "$ref": "#/$defs/SessionState",
          "description": "running: a turn is in progress; waiting: it is, and waits for someone to approve a command (tool.approve)"
        },
        "turns": {
          "description": "Turns started so far, the running one included",
          "minimum": 0,
          "title": "Turns",
          "type": "integer"
        },
        "last_outcome": {
          "anyOf": [
            {
              "$ref": "#/$defs/TurnOutcome"
            },
            {
              "type": "null"
            }
          ],
          "description": "How the latest ended turn ended; null until one has"
        },
        "usage": {
          "anyOf": [
            {
              "$ref": "#/$defs/TokenUsage"
            },
            {
              "type": "null"
            }
          ],
          "description": "Summed over the session's turns; null when the LLM reports none"
        }
      },
      "required": [
        "session_id",
        "workspace",
        "llm_name",
        "state",
        "turns",
        "last_outcome",
        "usage"
      ],
      "title": "SessionSummary",
      "type": "object"
    },
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.\n\nA copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.\nA unit test fails when the two drift apart.",
      "properties": {
        "input_tokens": {
          "minimum": 0,
          "title": "Input Tokens",
          "type": "integer"
        },
        "output_tokens": {
          "minimum": 0,
          "title": "Output Tokens",
          "type": "integer"
        },
        "cache_read_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Read Tokens"
        },
        "cache_write_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Write Tokens"
        },
        "reasoning_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reasoning Tokens"
        }
      },
      "required": [
        "input_tokens",
        "output_tokens"
      ],
      "title": "TokenUsage",
      "type": "object"
    },
    "TurnOutcome": {
      "enum": [
        "finished",
        "failed",
        "cancelled"
      ],
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "Every session at the moment of subscribing; events carry each change from here on.\n\nThere is no separate session.list: a session created between a list and a subscribe\nwould be in neither. A connection that showed a token gets its owner's sessions only,\nwith a seq of their own.",
  "properties": {
    "last_seq": {
      "description": "seq of the last event of this overview; 0 when none",
      "minimum": 0,
      "title": "Last Seq",
      "type": "integer"
    },
    "sessions": {
      "items": {
        "$ref": "#/$defs/SessionSummary"
      },
      "title": "Sessions",
      "type": "array"
    }
  },
  "required": [
    "last_seq",
    "sessions"
  ],
  "title": "CoreSubscribedResult",
  "type": "object"
}
```

</details>

### `core.unsubscribe`

#### params: `CoreUnsubscribeCommand`

Stop the overview. Closing the connection does the same.

沒有欄位：送 `{}` 或省略。

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "Stop the overview. Closing the connection does the same.",
  "properties": {},
  "title": "CoreUnsubscribeCommand",
  "type": "object"
}
```

</details>

#### result: `EmptyResult`

A call that succeeded and has nothing to report.

沒有欄位：送 `{}` 或省略。

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "A call that succeeded and has nothing to report.",
  "properties": {},
  "title": "EmptyResult",
  "type": "object"
}
```

</details>

### `session.close`

#### params: `SessionCloseCommand`

Cancel any running turn, close the session file, forget the session.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "Cancel any running turn, close the session file, forget the session.",
  "properties": {
    "session_id": {
      "$ref": "#/$defs/SessionId"
    }
  },
  "required": [
    "session_id"
  ],
  "title": "SessionCloseCommand",
  "type": "object"
}
```

</details>

#### result: `EmptyResult`

A call that succeeded and has nothing to report.

沒有欄位：送 `{}` 或省略。

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "A call that succeeded and has nothing to report.",
  "properties": {},
  "title": "EmptyResult",
  "type": "object"
}
```

</details>

### `session.compact`

#### params: `SessionCompactCommand`

Make room in the model's context now, between turns: clear old tool results and
summarize every turn but the last (docs/design/compaction.md 6). Answered as soon as it
has started; history.cleared and history.compacted, with no turn, say how it went.
turn.cancel stops it.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |
| `focus` | `string` \| `null` | 否 | `null` | 長度 ≤ 2000 |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "Make room in the model's context now, between turns: clear old tool results and\nsummarize every turn but the last (docs/design/compaction.md 6). Answered as soon as it\nhas started; history.cleared and history.compacted, with no turn, say how it went.\nturn.cancel stops it.",
  "properties": {
    "session_id": {
      "$ref": "#/$defs/SessionId"
    },
    "focus": {
      "anyOf": [
        {
          "maxLength": 2000,
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "What the summary should keep in particular",
      "title": "Focus"
    }
  },
  "required": [
    "session_id"
  ],
  "title": "SessionCompactCommand",
  "type": "object"
}
```

</details>

#### result: `SessionCompactResult`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turns_summarized` | `integer` | 是 |  | > 0 |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "properties": {
    "turns_summarized": {
      "description": "How many turns the summary will replace",
      "exclusiveMinimum": 0,
      "title": "Turns Summarized",
      "type": "integer"
    }
  },
  "required": [
    "turns_summarized"
  ],
  "title": "SessionCompactResult",
  "type": "object"
}
```

</details>

### `session.create`

#### params: `SessionCreateCommand`

Start a conversation: its history, LLM, tools and session file.

The workspace is either a path on hare-core's machine (`workspace`), or a repo
hare-core clones for this session alone (`repo`): exactly one of the two. With repo,
the answer comes once the clone is done (up to HARE_CLONE_TIMEOUT).

Over WebSocket, workspace is refused, and bash and write get at most
HARE_REMOTE_BASH_MAX and HARE_REMOTE_WRITE_MAX: asking for more is INVALID_PARAMS, a
default above the cap is lowered to it. The session belongs to the token's owner.

There is no API key field on purpose: keys live only in hare-core's environment.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `workspace` | `string` \| `null` | 否 | `null` | 長度 ≥ 1 |
| `repo` | `RepoSource` \| `null` | 否 | `null` |  |
| `llm` | `"echo"` \| `"nim"` | 否 | `"echo"` |  |
| `model` | `string` \| `null` | 否 | `null` | 長度 ≥ 1 |
| `max_steps` | `integer` \| `null` | 否 | `null` | > 0 |
| `record` | `boolean` | 否 | `true` |  |
| `bash` | `"ask"` \| `"allow"` \| `"off"` \| `null` | 否 | `null` |  |
| `write` | `"ask"` \| `"allow"` \| `"off"` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "RepoSource": {
      "additionalProperties": false,
      "description": "A public git repository for hare-core to clone (docs/adr/0009-workspace-from-git.md).",
      "properties": {
        "url": {
          "description": "https:// only, with no user name, password, query or fragment",
          "minLength": 1,
          "title": "Url",
          "type": "string"
        },
        "ref": {
          "anyOf": [
            {
              "minLength": 1,
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "A branch, tag or commit to check out; null: the remote's default branch",
          "title": "Ref"
        }
      },
      "required": [
        "url"
      ],
      "title": "RepoSource",
      "type": "object"
    },
    "ToolMode": {
      "enum": [
        "ask",
        "allow",
        "off"
      ],
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "Start a conversation: its history, LLM, tools and session file.\n\nThe workspace is either a path on hare-core's machine (`workspace`), or a repo\nhare-core clones for this session alone (`repo`): exactly one of the two. With repo,\nthe answer comes once the clone is done (up to HARE_CLONE_TIMEOUT).\n\nOver WebSocket, workspace is refused, and bash and write get at most\nHARE_REMOTE_BASH_MAX and HARE_REMOTE_WRITE_MAX: asking for more is INVALID_PARAMS, a\ndefault above the cap is lowered to it. The session belongs to the token's owner.\n\nThere is no API key field on purpose: keys live only in hare-core's environment.",
  "properties": {
    "workspace": {
      "anyOf": [
        {
          "minLength": 1,
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Absolute path on hare-core's machine; the client's cwd",
      "title": "Workspace"
    },
    "repo": {
      "anyOf": [
        {
          "$ref": "#/$defs/RepoSource"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Clone this into hare-core's HARE_CLONE_DIR and work there; null: use workspace"
    },
    "llm": {
      "default": "echo",
      "enum": [
        "echo",
        "nim"
      ],
      "title": "Llm",
      "type": "string"
    },
    "model": {
      "anyOf": [
        {
          "minLength": 1,
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: hare-core's configured NIM model",
      "title": "Model"
    },
    "max_steps": {
      "anyOf": [
        {
          "exclusiveMinimum": 0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: hare-core's HARE_MAX_STEPS",
      "title": "Max Steps"
    },
    "record": {
      "default": true,
      "description": "Write a session file to hare-core's session_dir",
      "title": "Record",
      "type": "boolean"
    },
    "bash": {
      "anyOf": [
        {
          "$ref": "#/$defs/ToolMode"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "ask: every command waits for tool.approve; allow: none waits; off: no bash tool. null: hare-core's HARE_BASH"
    },
    "write": {
      "anyOf": [
        {
          "$ref": "#/$defs/ToolMode"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "The same for write_file and edit_file: ask, allow, or off (neither tool). null: hare-core's HARE_WRITE"
    }
  },
  "title": "SessionCreateCommand",
  "type": "object"
}
```

</details>

#### result: `SessionCreatedResult`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |
| `workspace` | `string` | 是 |  |  |
| `llm_name` | `string` | 是 |  |  |
| `session_file` | `string` \| `null` | 是 |  |  |
| `opened_seq` | `integer` | 是 |  | > 0 |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    }
  },
  "additionalProperties": false,
  "properties": {
    "session_id": {
      "$ref": "#/$defs/SessionId"
    },
    "workspace": {
      "description": "The workspace as hare-core resolved it",
      "title": "Workspace",
      "type": "string"
    },
    "llm_name": {
      "description": "For display, e.g. `NIM z-ai/glm-5.3-flash`",
      "title": "Llm Name",
      "type": "string"
    },
    "session_file": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "description": "null when not recording; feed to `hare replay`",
      "title": "Session File"
    },
    "opened_seq": {
      "description": "seq of the session.started or session.resumed this call wrote. Subscribe with it as since_seq to see what follows it (memory.loaded), but none of what came before",
      "exclusiveMinimum": 0,
      "title": "Opened Seq",
      "type": "integer"
    }
  },
  "required": [
    "session_id",
    "workspace",
    "llm_name",
    "session_file",
    "opened_seq"
  ],
  "title": "SessionCreatedResult",
  "type": "object"
}
```

</details>

### `session.resume`

#### params: `SessionResumeCommand`

Go on with a closed session from its session file, in hare-core's session_dir.

The session keeps its id, its workspace, its task list and its file, and the history
the model saw (docs/design/session-resume.md). A cloned workspace is not cloned again.
Over WebSocket, only a cloned workspace is resumed, and bash and write are capped as in
session.create; with a token, only its owner's sessions are.

Its other settings are the recorded ones: a null field keeps the recorded value,
unlike in session.create, where null means hare-core's default. Approvals given with
allow_session are asked again.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` \| `null` | 否 | `null` |  |
| `llm` | `"echo"` \| `"nim"` \| `null` | 否 | `null` |  |
| `model` | `string` \| `null` | 否 | `null` |  |
| `max_steps` | `integer` \| `null` | 否 | `null` | > 0 |
| `bash` | `"ask"` \| `"allow"` \| `"off"` \| `null` | 否 | `null` |  |
| `write` | `"ask"` \| `"allow"` \| `"off"` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    },
    "ToolMode": {
      "enum": [
        "ask",
        "allow",
        "off"
      ],
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "Go on with a closed session from its session file, in hare-core's session_dir.\n\nThe session keeps its id, its workspace, its task list and its file, and the history\nthe model saw (docs/design/session-resume.md). A cloned workspace is not cloned again.\nOver WebSocket, only a cloned workspace is resumed, and bash and write are capped as in\nsession.create; with a token, only its owner's sessions are.\n\nIts other settings are the recorded ones: a null field keeps the recorded value,\nunlike in session.create, where null means hare-core's default. Approvals given with\nallow_session are asked again.",
  "properties": {
    "session_id": {
      "anyOf": [
        {
          "$ref": "#/$defs/SessionId"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "The session to resume; null: the newest one that is not open"
    },
    "llm": {
      "anyOf": [
        {
          "enum": [
            "echo",
            "nim"
          ],
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: as recorded",
      "title": "Llm"
    },
    "model": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: as recorded (with the same llm); \"\": hare-core's configured model",
      "title": "Model"
    },
    "max_steps": {
      "anyOf": [
        {
          "exclusiveMinimum": 0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: as recorded",
      "title": "Max Steps"
    },
    "bash": {
      "anyOf": [
        {
          "$ref": "#/$defs/ToolMode"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: as recorded"
    },
    "write": {
      "anyOf": [
        {
          "$ref": "#/$defs/ToolMode"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: as recorded"
    }
  },
  "title": "SessionResumeCommand",
  "type": "object"
}
```

</details>

#### result: `SessionCreatedResult`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |
| `workspace` | `string` | 是 |  |  |
| `llm_name` | `string` | 是 |  |  |
| `session_file` | `string` \| `null` | 是 |  |  |
| `opened_seq` | `integer` | 是 |  | > 0 |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    }
  },
  "additionalProperties": false,
  "properties": {
    "session_id": {
      "$ref": "#/$defs/SessionId"
    },
    "workspace": {
      "description": "The workspace as hare-core resolved it",
      "title": "Workspace",
      "type": "string"
    },
    "llm_name": {
      "description": "For display, e.g. `NIM z-ai/glm-5.3-flash`",
      "title": "Llm Name",
      "type": "string"
    },
    "session_file": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "description": "null when not recording; feed to `hare replay`",
      "title": "Session File"
    },
    "opened_seq": {
      "description": "seq of the session.started or session.resumed this call wrote. Subscribe with it as since_seq to see what follows it (memory.loaded), but none of what came before",
      "exclusiveMinimum": 0,
      "title": "Opened Seq",
      "type": "integer"
    }
  },
  "required": [
    "session_id",
    "workspace",
    "llm_name",
    "session_file",
    "opened_seq"
  ],
  "title": "SessionCreatedResult",
  "type": "object"
}
```

</details>

### `session.subscribe`

#### params: `SessionSubscribeCommand`

Send this session's events to this connection.

since_seq replays the events still in hare-core's buffer before the live ones:
null replays none, 0 all of them, n those after seq n (after a reconnect, the last
seq received).

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |
| `since_seq` | `integer` \| `null` | 否 | `null` | ≥ 0 |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "Send this session's events to this connection.\n\nsince_seq replays the events still in hare-core's buffer before the live ones:\nnull replays none, 0 all of them, n those after seq n (after a reconnect, the last\nseq received).",
  "properties": {
    "session_id": {
      "$ref": "#/$defs/SessionId"
    },
    "since_seq": {
      "anyOf": [
        {
          "minimum": 0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: new events only; n: first replay those with seq > n",
      "title": "Since Seq"
    }
  },
  "required": [
    "session_id"
  ],
  "title": "SessionSubscribeCommand",
  "type": "object"
}
```

</details>

#### result: `SubscribedResult`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `last_seq` | `integer` | 是 |  | ≥ 0 |
| `turn_running` | `boolean` | 是 |  |  |
| `replay_from` | `integer` \| `null` | 是 |  | > 0 |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "properties": {
    "last_seq": {
      "description": "seq of the last event so far; 0 when none",
      "minimum": 0,
      "title": "Last Seq",
      "type": "integer"
    },
    "turn_running": {
      "title": "Turn Running",
      "type": "boolean"
    },
    "replay_from": {
      "anyOf": [
        {
          "exclusiveMinimum": 0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "description": "seq of the first replayed event; null: none replayed. Above since_seq + 1: older events left the buffer, only the session file has them",
      "title": "Replay From"
    }
  },
  "required": [
    "last_seq",
    "turn_running",
    "replay_from"
  ],
  "title": "SubscribedResult",
  "type": "object"
}
```

</details>

### `session.unsubscribe`

#### params: `SessionUnsubscribeCommand`

Stop sending this session's events here. Closing the connection does the same.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "Stop sending this session's events here. Closing the connection does the same.",
  "properties": {
    "session_id": {
      "$ref": "#/$defs/SessionId"
    }
  },
  "required": [
    "session_id"
  ],
  "title": "SessionUnsubscribeCommand",
  "type": "object"
}
```

</details>

#### result: `EmptyResult`

A call that succeeded and has nothing to report.

沒有欄位：送 `{}` 或省略。

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "A call that succeeded and has nothing to report.",
  "properties": {},
  "title": "EmptyResult",
  "type": "object"
}
```

</details>

### `tool.approve`

#### params: `ToolApproveCommand`

Answer an approval.requested. The first answer counts; any later one is not accepted.

Any client may answer, not only the one that started the turn: hare-core listens on this
machine only, and a client that can reach it can already start turns.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |
| `call_id` | `string` | 是 |  | 長度 ≥ 1 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `decision` | `"allow"` \| `"allow_session"` \| `"deny"` | 是 |  |  |
| `reason` | `string` \| `null` | 否 | `null` | 長度 ≤ 2000 |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "Decision": {
      "enum": [
        "allow",
        "allow_session",
        "deny"
      ],
      "type": "string"
    },
    "SessionId": {
      "minLength": 1,
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "Answer an approval.requested. The first answer counts; any later one is not accepted.\n\nAny client may answer, not only the one that started the turn: hare-core listens on this\nmachine only, and a client that can reach it can already start turns.",
  "properties": {
    "session_id": {
      "$ref": "#/$defs/SessionId"
    },
    "call_id": {
      "description": "As in approval.requested",
      "minLength": 1,
      "title": "Call Id",
      "type": "string"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "As in approval.requested: a subagent's call ids may repeat its parent's, so the call is the pair. null: the session's own agent",
      "title": "Agent"
    },
    "decision": {
      "$ref": "#/$defs/Decision"
    },
    "reason": {
      "anyOf": [
        {
          "maxLength": 2000,
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "For deny: what the model is told, as given (`the user denied it: use uv`); null: `the user denied it`",
      "title": "Reason"
    }
  },
  "required": [
    "session_id",
    "call_id",
    "decision"
  ],
  "title": "ToolApproveCommand",
  "type": "object"
}
```

</details>

#### result: `ToolApproveResult`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `accepted` | `boolean` | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "properties": {
    "accepted": {
      "description": "false: nothing waits for this agent's call_id any more (answered already, timed out, cancelled) or it never did",
      "title": "Accepted",
      "type": "boolean"
    }
  },
  "required": [
    "accepted"
  ],
  "title": "ToolApproveResult",
  "type": "object"
}
```

</details>

### `turn.cancel`

#### params: `TurnCancelCommand`

Ask the running turn to stop. turn.cancelled says when it has. Stops a
session.compact too: then history.compacted, with error "cancelled".

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "Ask the running turn to stop. turn.cancelled says when it has. Stops a\nsession.compact too: then history.compacted, with error \"cancelled\".",
  "properties": {
    "session_id": {
      "$ref": "#/$defs/SessionId"
    }
  },
  "required": [
    "session_id"
  ],
  "title": "TurnCancelCommand",
  "type": "object"
}
```

</details>

#### result: `TurnCancelResult`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `cancelled` | `boolean` | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "properties": {
    "cancelled": {
      "description": "false: no turn, and no compaction, was running",
      "title": "Cancelled",
      "type": "boolean"
    }
  },
  "required": [
    "cancelled"
  ],
  "title": "TurnCancelResult",
  "type": "object"
}
```

</details>

### `turn.start`

#### params: `TurnStartCommand`

Start a turn. Answered as soon as it is running; its progress arrives as events.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |
| `text` | `string` | 是 |  |  |
| `skill` | `string` \| `null` | 否 | `null` | 長度 ≥ 1 |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "Start a turn. Answered as soon as it is running; its progress arrives as events.",
  "properties": {
    "session_id": {
      "$ref": "#/$defs/SessionId"
    },
    "text": {
      "description": "Sent to the model as typed; must not be blank unless `skill` is given, and then it is the words after the skill's name, which may be none",
      "title": "Text",
      "type": "string"
    },
    "skill": {
      "anyOf": [
        {
          "minLength": 1,
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "The user asks for this skill, one of those the session's skills.loaded lists with status listed: the model is sent the skill's instructions, then `text`. An error, and no turn, when the session has no such skill",
      "title": "Skill"
    }
  },
  "required": [
    "session_id",
    "text"
  ],
  "title": "TurnStartCommand",
  "type": "object"
}
```

</details>

#### result: `TurnStartResult`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "properties": {
    "turn": {
      "description": "Equals `turn` on the events of this turn",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    }
  },
  "required": [
    "turn"
  ],
  "title": "TurnStartResult",
  "type": "object"
}
```

</details>

## 事件

agent 主動推給 client 的訊息。每個事件是一則 JSON-RPC notification：`method` 固定為 `"event"`，沒有 `id`，client 不回應。

client 讀到的每一行，有 `id` 的是回應，`method` 為 `"event"` 而沒有 `id` 的是事件（`parse_server_line`）。

### `EventNotification`

One event on the wire: a JSON-RPC notification from hare-core to a client.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `jsonrpc` | `"2.0"` | 是 |  |  |
| `method` | `"event"` | 是 | `"event"` |  |
| `params` | `EventParams` | 是 |  |  |

### `EventParams`

`params` of an event notification.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |
| `seq` | `integer` | 是 |  | > 0 |
| `at` | `string`（date-time） | 是 |  |  |
| `event` | `Event` | 是 |  |  |

`params.event` 以 `type` 欄位區分（discriminated union），來自兩種事件流：

- session 的事件流（`session.subscribe`）：`turn.*`、`llm.*`、`tool.*`，一對一對應 agent 內部的事件。
- daemon 的概覽事件流（`core.subscribe`）：`session.created`、`session.updated`、`session.closed`，只有 session 狀態的摘要，沒有 turn 的內容。

### `session.started`

#### event: `SessionStartedEvent`

The first event of every session: what it was built with.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `workspace` | `string` | 是 |  | 長度 ≥ 1 |
| `llm` | `"echo"` \| `"nim"` | 是 |  |  |
| `model` | `string` \| `null` | 是 |  |  |
| `bash` | `"ask"` \| `"allow"` \| `"off"` | 是 |  |  |
| `write` | `"ask"` \| `"allow"` \| `"off"` | 是 |  |  |
| `max_steps` | `integer` | 是 |  | > 0 |
| `task_list` | `string` \| `null` | 是 |  |  |
| `subagents` | `boolean` | 是 |  |  |
| `repo` | `ClonedRepo` \| `null` | 是 |  |  |
| `owner` | `string` \| `null` | 是 |  |  |
| `type` | `"session.started"` | 是 | `"session.started"` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "ClonedRepo": {
      "additionalProperties": false,
      "description": "Where hare-core cloned a session's workspace from (session.create's repo).\n\nA copy of hare_code.agent.events.ClonedRepo; a unit test fails when they drift apart.",
      "properties": {
        "url": {
          "minLength": 1,
          "title": "Url",
          "type": "string"
        },
        "ref": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "As asked for; null: the remote's default branch",
          "title": "Ref"
        },
        "commit": {
          "description": "The commit checked out; `git diff <commit>` in the workspace shows what changed since",
          "minLength": 1,
          "title": "Commit",
          "type": "string"
        }
      },
      "required": [
        "url",
        "ref",
        "commit"
      ],
      "title": "ClonedRepo",
      "type": "object"
    },
    "ToolMode": {
      "enum": [
        "ask",
        "allow",
        "off"
      ],
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "The first event of every session: what it was built with.",
  "properties": {
    "workspace": {
      "minLength": 1,
      "title": "Workspace",
      "type": "string"
    },
    "llm": {
      "enum": [
        "echo",
        "nim"
      ],
      "title": "Llm",
      "type": "string"
    },
    "model": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "description": "The model the LLM uses; null for echo",
      "title": "Model"
    },
    "bash": {
      "$ref": "#/$defs/ToolMode"
    },
    "write": {
      "$ref": "#/$defs/ToolMode"
    },
    "max_steps": {
      "exclusiveMinimum": 0,
      "title": "Max Steps",
      "type": "integer"
    },
    "task_list": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "description": "The session's task directory, under hare-core's task_dir; null for none",
      "title": "Task List"
    },
    "subagents": {
      "description": "It may hand work to subagents (the agent and agent_result tools)",
      "title": "Subagents",
      "type": "boolean"
    },
    "repo": {
      "anyOf": [
        {
          "$ref": "#/$defs/ClonedRepo"
        },
        {
          "type": "null"
        }
      ],
      "description": "Where hare-core cloned the workspace from; null when the client named the workspace"
    },
    "owner": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "description": "Whose session it is: the name of the token it was created with; null when it was created over TCP",
      "title": "Owner"
    },
    "type": {
      "const": "session.started",
      "default": "session.started",
      "title": "Type",
      "type": "string"
    }
  },
  "required": [
    "workspace",
    "llm",
    "model",
    "bash",
    "write",
    "max_steps",
    "task_list",
    "subagents",
    "repo",
    "owner"
  ],
  "title": "SessionStartedEvent",
  "type": "object"
}
```

</details>

### `session.resumed`

#### event: `SessionResumedEvent`

The session was resumed from its session file and goes on with these settings.

Every event before it happened before the session was last closed.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `workspace` | `string` | 是 |  | 長度 ≥ 1 |
| `llm` | `"echo"` \| `"nim"` | 是 |  |  |
| `model` | `string` \| `null` | 是 |  |  |
| `bash` | `"ask"` \| `"allow"` \| `"off"` | 是 |  |  |
| `write` | `"ask"` \| `"allow"` \| `"off"` | 是 |  |  |
| `max_steps` | `integer` | 是 |  | > 0 |
| `task_list` | `string` \| `null` | 是 |  |  |
| `subagents` | `boolean` | 是 |  |  |
| `repo` | `ClonedRepo` \| `null` | 是 |  |  |
| `owner` | `string` \| `null` | 是 |  |  |
| `type` | `"session.resumed"` | 是 | `"session.resumed"` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "ClonedRepo": {
      "additionalProperties": false,
      "description": "Where hare-core cloned a session's workspace from (session.create's repo).\n\nA copy of hare_code.agent.events.ClonedRepo; a unit test fails when they drift apart.",
      "properties": {
        "url": {
          "minLength": 1,
          "title": "Url",
          "type": "string"
        },
        "ref": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "As asked for; null: the remote's default branch",
          "title": "Ref"
        },
        "commit": {
          "description": "The commit checked out; `git diff <commit>` in the workspace shows what changed since",
          "minLength": 1,
          "title": "Commit",
          "type": "string"
        }
      },
      "required": [
        "url",
        "ref",
        "commit"
      ],
      "title": "ClonedRepo",
      "type": "object"
    },
    "ToolMode": {
      "enum": [
        "ask",
        "allow",
        "off"
      ],
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "The session was resumed from its session file and goes on with these settings.\n\nEvery event before it happened before the session was last closed.",
  "properties": {
    "workspace": {
      "minLength": 1,
      "title": "Workspace",
      "type": "string"
    },
    "llm": {
      "enum": [
        "echo",
        "nim"
      ],
      "title": "Llm",
      "type": "string"
    },
    "model": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "description": "The model the LLM uses; null for echo",
      "title": "Model"
    },
    "bash": {
      "$ref": "#/$defs/ToolMode"
    },
    "write": {
      "$ref": "#/$defs/ToolMode"
    },
    "max_steps": {
      "exclusiveMinimum": 0,
      "title": "Max Steps",
      "type": "integer"
    },
    "task_list": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "description": "The session's task directory, under hare-core's task_dir; null for none",
      "title": "Task List"
    },
    "subagents": {
      "description": "It may hand work to subagents (the agent and agent_result tools)",
      "title": "Subagents",
      "type": "boolean"
    },
    "repo": {
      "anyOf": [
        {
          "$ref": "#/$defs/ClonedRepo"
        },
        {
          "type": "null"
        }
      ],
      "description": "Where hare-core cloned the workspace from; null when the client named the workspace"
    },
    "owner": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "description": "Whose session it is: the name of the token it was created with; null when it was created over TCP",
      "title": "Owner"
    },
    "type": {
      "const": "session.resumed",
      "default": "session.resumed",
      "title": "Type",
      "type": "string"
    }
  },
  "required": [
    "workspace",
    "llm",
    "model",
    "bash",
    "write",
    "max_steps",
    "task_list",
    "subagents",
    "repo",
    "owner"
  ],
  "title": "SessionResumedEvent",
  "type": "object"
}
```

</details>

### `memory.loaded`

#### event: `MemoryLoadedEvent`

Right after session.started or session.resumed, when the session found any
instruction or memory file: which files its system prompt was made with. What they
say is not sent.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `type` | `"memory.loaded"` | 是 | `"memory.loaded"` |  |
| `sources` | array[`MemoryFile`] | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "MemoryFile": {
      "additionalProperties": false,
      "description": "An instruction or memory file the session found as it started.",
      "properties": {
        "layer": {
          "description": "global: the user's own, for every project; project: this workspace's",
          "enum": [
            "global",
            "project"
          ],
          "title": "Layer",
          "type": "string"
        },
        "kind": {
          "description": "instructions: written by people (HARE.md); memory: a MEMORY.md index the model keeps",
          "enum": [
            "instructions",
            "memory"
          ],
          "title": "Kind",
          "type": "string"
        },
        "path": {
          "description": "Where it is; the home directory as ~",
          "minLength": 1,
          "title": "Path",
          "type": "string"
        },
        "size": {
          "description": "Bytes in the whole file; 0 when not read",
          "minimum": 0,
          "title": "Size",
          "type": "integer"
        },
        "sha256": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Of the whole file; null when not read",
          "title": "Sha256"
        },
        "truncated": {
          "description": "Only its first part went into the system prompt",
          "title": "Truncated",
          "type": "boolean"
        },
        "error": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Why it was not read; null when it was",
          "title": "Error"
        }
      },
      "required": [
        "layer",
        "kind",
        "path",
        "size",
        "sha256",
        "truncated",
        "error"
      ],
      "title": "MemoryFile",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "Right after session.started or session.resumed, when the session found any\ninstruction or memory file: which files its system prompt was made with. What they\nsay is not sent.",
  "properties": {
    "type": {
      "const": "memory.loaded",
      "default": "memory.loaded",
      "title": "Type",
      "type": "string"
    },
    "sources": {
      "items": {
        "$ref": "#/$defs/MemoryFile"
      },
      "minItems": 1,
      "title": "Sources",
      "type": "array"
    }
  },
  "required": [
    "sources"
  ],
  "title": "MemoryLoadedEvent",
  "type": "object"
}
```

</details>

### `skills.loaded`

#### event: `SkillsLoadedEvent`

After memory.loaded, when the session found any skill: which, and whether each can
be used. What they say is not sent. The skills with status listed are the names a
user may ask for with turn.start's `skill`.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `type` | `"skills.loaded"` | 是 | `"skills.loaded"` |  |
| `sources` | array[`SkillFile`] | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SkillFile": {
      "additionalProperties": false,
      "description": "A skill a session found as it started: a folder with a SKILL.md.",
      "properties": {
        "layer": {
          "description": "global: the user's own, for every project; project: this workspace's",
          "enum": [
            "global",
            "project"
          ],
          "title": "Layer",
          "type": "string"
        },
        "name": {
          "description": "The skill's name, which is its folder's",
          "minLength": 1,
          "title": "Name",
          "type": "string"
        },
        "path": {
          "description": "Its SKILL.md; the home directory as ~",
          "minLength": 1,
          "title": "Path",
          "type": "string"
        },
        "status": {
          "description": "listed: the model and the user can use it; overridden: a project skill of the same name is used instead; denied: a rule refuses it; error: it is not well formed or cannot be read",
          "enum": [
            "listed",
            "overridden",
            "denied",
            "error"
          ],
          "title": "Status",
          "type": "string"
        },
        "size": {
          "description": "Bytes in the whole file; 0 when not read",
          "minimum": 0,
          "title": "Size",
          "type": "integer"
        },
        "sha256": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Of the whole file; null when not read",
          "title": "Sha256"
        },
        "error": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Why it cannot be used; null unless status is error",
          "title": "Error"
        }
      },
      "required": [
        "layer",
        "name",
        "path",
        "status",
        "size",
        "sha256",
        "error"
      ],
      "title": "SkillFile",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "After memory.loaded, when the session found any skill: which, and whether each can\nbe used. What they say is not sent. The skills with status listed are the names a\nuser may ask for with turn.start's `skill`.",
  "properties": {
    "type": {
      "const": "skills.loaded",
      "default": "skills.loaded",
      "title": "Type",
      "type": "string"
    },
    "sources": {
      "items": {
        "$ref": "#/$defs/SkillFile"
      },
      "minItems": 1,
      "title": "Sources",
      "type": "array"
    }
  },
  "required": [
    "sources"
  ],
  "title": "SkillsLoadedEvent",
  "type": "object"
}
```

</details>

### `mcp.loaded`

#### event: `McpLoadedEvent`

After skills.loaded, when any MCP server is set up: each, and the tools the session
got from it. The session keeps those tools until it ends, even if a server lists others.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `type` | `"mcp.loaded"` | 是 | `"mcp.loaded"` |  |
| `servers` | array[`McpServerInfo`] | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "McpServerInfo": {
      "additionalProperties": false,
      "description": "An MCP server set up for hare (docs/design/mcp.md 9.1): never its command, args or\nenv, any of which may hold a secret.",
      "properties": {
        "name": {
          "description": "Its name in the MCP config",
          "minLength": 1,
          "title": "Name",
          "type": "string"
        },
        "status": {
          "description": "ready: it started and listed its tools; error: it is not running",
          "enum": [
            "ready",
            "error"
          ],
          "title": "Status",
          "type": "string"
        },
        "protocol_version": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "The MCP version it speaks; null unless status is ready",
          "title": "Protocol Version"
        },
        "server": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "What it calls itself, such as \"github-mcp 1.2.0\"; null when it does not say",
          "title": "Server"
        },
        "tools": {
          "description": "The tools the session got from it, by the session's names for them: mcp__<server>__<tool>",
          "items": {
            "type": "string"
          },
          "title": "Tools",
          "type": "array"
        },
        "skipped": {
          "description": "The tools the session did not get, as \"<the server's name>: <why>\": turned off in the MCP config, denied by a rule, or a name or schema hare cannot use",
          "items": {
            "type": "string"
          },
          "title": "Skipped",
          "type": "array"
        },
        "error": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Why it is not running; null unless status is error",
          "title": "Error"
        }
      },
      "required": [
        "name",
        "status",
        "protocol_version",
        "server",
        "tools",
        "skipped",
        "error"
      ],
      "title": "McpServerInfo",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "After skills.loaded, when any MCP server is set up: each, and the tools the session\ngot from it. The session keeps those tools until it ends, even if a server lists others.",
  "properties": {
    "type": {
      "const": "mcp.loaded",
      "default": "mcp.loaded",
      "title": "Type",
      "type": "string"
    },
    "servers": {
      "items": {
        "$ref": "#/$defs/McpServerInfo"
      },
      "minItems": 1,
      "title": "Servers",
      "type": "array"
    }
  },
  "required": [
    "servers"
  ],
  "title": "McpLoadedEvent",
  "type": "object"
}
```

</details>

### `sandbox.changed`

#### event: `SandboxChangedEvent`

The session's commands and file tools run in a sandbox of its own, a Pod that is
started when it is first needed; only a hare-core with HARE_SANDBOX=k8s sends this. It
comes at any time: within a tool call, before a turn that starts with a project's skill,
or between turns, once the sandbox was idle for long. Not sent as the session closes.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `type` | `"sandbox.changed"` | 是 | `"sandbox.changed"` |  |
| `state` | `"starting"` \| `"ready"` \| `"failed"` \| `"stopped"` | 是 |  |  |
| `detail` | `string` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "The session's commands and file tools run in a sandbox of its own, a Pod that is\nstarted when it is first needed; only a hare-core with HARE_SANDBOX=k8s sends this. It\ncomes at any time: within a tool call, before a turn that starts with a project's skill,\nor between turns, once the sandbox was idle for long. Not sent as the session closes.",
  "properties": {
    "type": {
      "const": "sandbox.changed",
      "default": "sandbox.changed",
      "title": "Type",
      "type": "string"
    },
    "state": {
      "description": "starting: a call waits for it; ready: it takes calls; failed: it could not be started; stopped: it is gone, and the next call that needs one starts another. Only the workspace outlives a sandbox",
      "enum": [
        "starting",
        "ready",
        "failed",
        "stopped"
      ],
      "title": "State",
      "type": "string"
    },
    "detail": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "Why; null for starting and ready",
      "title": "Detail"
    }
  },
  "required": [
    "state"
  ],
  "title": "SandboxChangedEvent",
  "type": "object"
}
```

</details>

### `turn.started`

#### event: `TurnStartedEvent`

The user's text is in the history.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `truncated` | `boolean` | 否 | `false` |  |
| `type` | `"turn.started"` | 是 | `"turn.started"` |  |
| `text` | `string` | 是 |  |  |
| `skill` | `string` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "The user's text is in the history.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "truncated": {
      "default": false,
      "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
      "title": "Truncated",
      "type": "boolean"
    },
    "type": {
      "const": "turn.started",
      "default": "turn.started",
      "title": "Type",
      "type": "string"
    },
    "text": {
      "description": "What the user typed. For a turn that asked for a skill: the words after the skill's name, not the skill's instructions, which the model was sent as well",
      "title": "Text",
      "type": "string"
    },
    "skill": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "The skill the user asked for with turn.start's `skill`; null: none",
      "title": "Skill"
    }
  },
  "required": [
    "turn",
    "text"
  ],
  "title": "TurnStartedEvent",
  "type": "object"
}
```

</details>

### `llm.requested`

#### event: `LLMRequestedEvent`

About to call the LLM; `step` counts calls within the turn, from 1.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `type` | `"llm.requested"` | 是 | `"llm.requested"` |  |
| `step` | `integer` | 是 |  | > 0 |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "About to call the LLM; `step` counts calls within the turn, from 1.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "type": {
      "const": "llm.requested",
      "default": "llm.requested",
      "title": "Type",
      "type": "string"
    },
    "step": {
      "exclusiveMinimum": 0,
      "title": "Step",
      "type": "integer"
    }
  },
  "required": [
    "turn",
    "step"
  ],
  "title": "LLMRequestedEvent",
  "type": "object"
}
```

</details>

### `llm.replied`

#### event: `LLMRepliedEvent`

The LLM answered. `text` joins the reply's text blocks; `tool_uses` are its calls.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `truncated` | `boolean` | 否 | `false` |  |
| `type` | `"llm.replied"` | 是 | `"llm.replied"` |  |
| `step` | `integer` | 是 |  | > 0 |
| `stop_reason` | `"end_turn"` \| `"tool_use"` \| `"max_tokens"` | 是 |  |  |
| `text` | `string` | 是 |  |  |
| `tool_uses` | array[`ToolCall`] | 否 | `[]` |  |
| `usage` | `TokenUsage` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "JsonValue": {},
    "StopReason": {
      "enum": [
        "end_turn",
        "tool_use",
        "max_tokens"
      ],
      "type": "string"
    },
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.\n\nA copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.\nA unit test fails when the two drift apart.",
      "properties": {
        "input_tokens": {
          "minimum": 0,
          "title": "Input Tokens",
          "type": "integer"
        },
        "output_tokens": {
          "minimum": 0,
          "title": "Output Tokens",
          "type": "integer"
        },
        "cache_read_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Read Tokens"
        },
        "cache_write_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Write Tokens"
        },
        "reasoning_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reasoning Tokens"
        }
      },
      "required": [
        "input_tokens",
        "output_tokens"
      ],
      "title": "TokenUsage",
      "type": "object"
    },
    "ToolCall": {
      "additionalProperties": false,
      "properties": {
        "id": {
          "minLength": 1,
          "title": "Id",
          "type": "string"
        },
        "name": {
          "minLength": 1,
          "title": "Name",
          "type": "string"
        },
        "input": {
          "additionalProperties": {
            "$ref": "#/$defs/JsonValue"
          },
          "title": "Input",
          "type": "object"
        }
      },
      "required": [
        "id",
        "name",
        "input"
      ],
      "title": "ToolCall",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "The LLM answered. `text` joins the reply's text blocks; `tool_uses` are its calls.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "truncated": {
      "default": false,
      "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
      "title": "Truncated",
      "type": "boolean"
    },
    "type": {
      "const": "llm.replied",
      "default": "llm.replied",
      "title": "Type",
      "type": "string"
    },
    "step": {
      "exclusiveMinimum": 0,
      "title": "Step",
      "type": "integer"
    },
    "stop_reason": {
      "$ref": "#/$defs/StopReason"
    },
    "text": {
      "title": "Text",
      "type": "string"
    },
    "tool_uses": {
      "default": [],
      "items": {
        "$ref": "#/$defs/ToolCall"
      },
      "title": "Tool Uses",
      "type": "array"
    },
    "usage": {
      "anyOf": [
        {
          "$ref": "#/$defs/TokenUsage"
        },
        {
          "type": "null"
        }
      ],
      "default": null
    }
  },
  "required": [
    "turn",
    "step",
    "stop_reason",
    "text"
  ],
  "title": "LLMRepliedEvent",
  "type": "object"
}
```

</details>

### `tool.started`

#### event: `ToolStartedEvent`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `truncated` | `boolean` | 否 | `false` |  |
| `type` | `"tool.started"` | 是 | `"tool.started"` |  |
| `call` | `ToolCall` | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "JsonValue": {},
    "ToolCall": {
      "additionalProperties": false,
      "properties": {
        "id": {
          "minLength": 1,
          "title": "Id",
          "type": "string"
        },
        "name": {
          "minLength": 1,
          "title": "Name",
          "type": "string"
        },
        "input": {
          "additionalProperties": {
            "$ref": "#/$defs/JsonValue"
          },
          "title": "Input",
          "type": "object"
        }
      },
      "required": [
        "id",
        "name",
        "input"
      ],
      "title": "ToolCall",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "truncated": {
      "default": false,
      "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
      "title": "Truncated",
      "type": "boolean"
    },
    "type": {
      "const": "tool.started",
      "default": "tool.started",
      "title": "Type",
      "type": "string"
    },
    "call": {
      "$ref": "#/$defs/ToolCall"
    }
  },
  "required": [
    "turn",
    "call"
  ],
  "title": "ToolStartedEvent",
  "type": "object"
}
```

</details>

### `approval.requested`

#### event: `ApprovalRequestedEvent`

A tool call waits for someone to approve it: answer with tool.approve.

Follows the call's tool.started. `command` is what is approved, whole: show all of it
(bash: the command; write_file: `write <path>`; edit_file: `edit <path>`). `warnings`
are for the person, such as a command that may leave processes running, or a write that
replaces a file.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `truncated` | `boolean` | 否 | `false` |  |
| `type` | `"approval.requested"` | 是 | `"approval.requested"` |  |
| `call_id` | `string` | 是 |  | 長度 ≥ 1 |
| `tool` | `string` | 是 |  | 長度 ≥ 1 |
| `command` | `string` | 是 |  |  |
| `description` | `string` | 是 |  |  |
| `warnings` | array[`string`] | 否 | `[]` |  |
| `diff` | `string` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "A tool call waits for someone to approve it: answer with tool.approve.\n\nFollows the call's tool.started. `command` is what is approved, whole: show all of it\n(bash: the command; write_file: `write <path>`; edit_file: `edit <path>`). `warnings`\nare for the person, such as a command that may leave processes running, or a write that\nreplaces a file.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "truncated": {
      "default": false,
      "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
      "title": "Truncated",
      "type": "boolean"
    },
    "type": {
      "const": "approval.requested",
      "default": "approval.requested",
      "title": "Type",
      "type": "string"
    },
    "call_id": {
      "description": "As in tool.approve",
      "minLength": 1,
      "title": "Call Id",
      "type": "string"
    },
    "tool": {
      "minLength": 1,
      "title": "Tool",
      "type": "string"
    },
    "command": {
      "title": "Command",
      "type": "string"
    },
    "description": {
      "description": "What it does and why, in the model's words",
      "title": "Description",
      "type": "string"
    },
    "warnings": {
      "default": [],
      "items": {
        "type": "string"
      },
      "title": "Warnings",
      "type": "array"
    },
    "diff": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "write_file and edit_file: the change as a unified diff (3 lines of context), to show whole under the command. null for a tool that changes no file",
      "title": "Diff"
    }
  },
  "required": [
    "turn",
    "call_id",
    "tool",
    "command",
    "description"
  ],
  "title": "ApprovalRequestedEvent",
  "type": "object"
}
```

</details>

### `approval.resolved`

#### event: `ApprovalResolvedEvent`

How the approval.requested with this call_id was answered.

by: a connection ("c3"), "terminal", "timeout" (nobody answered in time), "mode" (the
session runs bash without asking), "session" (allowed earlier for the session), "rule"
(an allow rule of the user's; reason names it), "error".

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `type` | `"approval.resolved"` | 是 | `"approval.resolved"` |  |
| `call_id` | `string` | 是 |  | 長度 ≥ 1 |
| `decision` | `"allow"` \| `"allow_session"` \| `"deny"` | 是 |  |  |
| `by` | `string` | 是 |  |  |
| `reason` | `string` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "Decision": {
      "enum": [
        "allow",
        "allow_session",
        "deny"
      ],
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "How the approval.requested with this call_id was answered.\n\nby: a connection (\"c3\"), \"terminal\", \"timeout\" (nobody answered in time), \"mode\" (the\nsession runs bash without asking), \"session\" (allowed earlier for the session), \"rule\"\n(an allow rule of the user's; reason names it), \"error\".",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "type": {
      "const": "approval.resolved",
      "default": "approval.resolved",
      "title": "Type",
      "type": "string"
    },
    "call_id": {
      "minLength": 1,
      "title": "Call Id",
      "type": "string"
    },
    "decision": {
      "$ref": "#/$defs/Decision"
    },
    "by": {
      "title": "By",
      "type": "string"
    },
    "reason": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "For deny: what the model was told. For an allow by rule: the rule",
      "title": "Reason"
    }
  },
  "required": [
    "turn",
    "call_id",
    "decision",
    "by"
  ],
  "title": "ApprovalResolvedEvent",
  "type": "object"
}
```

</details>

### `tool.finished`

#### event: `ToolFinishedEvent`

Pairs with the tool.started whose call.id is tool_use_id.

`preview` is the start of the result, at most PREVIEW_MAX_CHARS characters;
`truncated` says whether that is all of it.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `type` | `"tool.finished"` | 是 | `"tool.finished"` |  |
| `tool_use_id` | `string` | 是 |  | 長度 ≥ 1 |
| `name` | `string` | 是 |  | 長度 ≥ 1 |
| `is_error` | `boolean` | 是 |  |  |
| `preview` | `string` | 是 |  | 長度 ≤ 4096 |
| `content_chars` | `integer` | 是 |  | ≥ 0 |
| `truncated` | `boolean` | 是 |  |  |
| `duration_ms` | `integer` | 是 |  | ≥ 0 |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "Pairs with the tool.started whose call.id is tool_use_id.\n\n`preview` is the start of the result, at most PREVIEW_MAX_CHARS characters;\n`truncated` says whether that is all of it.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "type": {
      "const": "tool.finished",
      "default": "tool.finished",
      "title": "Type",
      "type": "string"
    },
    "tool_use_id": {
      "minLength": 1,
      "title": "Tool Use Id",
      "type": "string"
    },
    "name": {
      "minLength": 1,
      "title": "Name",
      "type": "string"
    },
    "is_error": {
      "title": "Is Error",
      "type": "boolean"
    },
    "preview": {
      "maxLength": 4096,
      "title": "Preview",
      "type": "string"
    },
    "content_chars": {
      "description": "Length of the whole result",
      "minimum": 0,
      "title": "Content Chars",
      "type": "integer"
    },
    "truncated": {
      "title": "Truncated",
      "type": "boolean"
    },
    "duration_ms": {
      "minimum": 0,
      "title": "Duration Ms",
      "type": "integer"
    }
  },
  "required": [
    "turn",
    "tool_use_id",
    "name",
    "is_error",
    "preview",
    "content_chars",
    "truncated",
    "duration_ms"
  ],
  "title": "ToolFinishedEvent",
  "type": "object"
}
```

</details>

### `history.cleared`

#### event: `HistoryClearedEvent`

Before the next LLM call, old tool results were cleared from what the model sees,
to make room in its context. The session file keeps them whole.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` \| `null` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `type` | `"history.cleared"` | 是 | `"history.cleared"` |  |
| `results` | `integer` | 是 |  | > 0 |
| `chars_saved` | `integer` | 是 |  | ≥ 0 |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "Before the next LLM call, old tool results were cleared from what the model sees,\nto make room in its context. The session file keeps them whole.",
  "properties": {
    "turn": {
      "anyOf": [
        {
          "exclusiveMinimum": 0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "description": "null: asked for with session.compact, between turns",
      "title": "Turn"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "type": {
      "const": "history.cleared",
      "default": "history.cleared",
      "title": "Type",
      "type": "string"
    },
    "results": {
      "description": "How many tool results were cleared",
      "exclusiveMinimum": 0,
      "title": "Results",
      "type": "integer"
    },
    "chars_saved": {
      "minimum": 0,
      "title": "Chars Saved",
      "type": "integer"
    }
  },
  "required": [
    "turn",
    "results",
    "chars_saved"
  ],
  "title": "HistoryClearedEvent",
  "type": "object"
}
```

</details>

### `history.compacted`

#### event: `HistoryCompactedEvent`

Before the next LLM call, the earlier turns were summarized, to make room in the
model's context; or the summary failed, and `error` says why. An `error` starting
"skipped: " is a summary not asked for: too little to summarize, said once a session.
The summary itself is not sent: it is in the session file. Token counts are estimates.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` \| `null` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `truncated` | `boolean` | 否 | `false` |  |
| `type` | `"history.compacted"` | 是 | `"history.compacted"` |  |
| `summary_chars` | `integer` \| `null` | 是 |  | ≥ 0 |
| `error` | `string` \| `null` | 否 | `null` |  |
| `turns_summarized` | `integer` | 是 |  | > 0 |
| `tokens_before` | `integer` | 是 |  | ≥ 0 |
| `tokens_after` | `integer` \| `null` | 否 | `null` | ≥ 0 |
| `usage` | `TokenUsage` \| `null` | 否 | `null` |  |
| `focus` | `string` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.\n\nA copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.\nA unit test fails when the two drift apart.",
      "properties": {
        "input_tokens": {
          "minimum": 0,
          "title": "Input Tokens",
          "type": "integer"
        },
        "output_tokens": {
          "minimum": 0,
          "title": "Output Tokens",
          "type": "integer"
        },
        "cache_read_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Read Tokens"
        },
        "cache_write_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Write Tokens"
        },
        "reasoning_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reasoning Tokens"
        }
      },
      "required": [
        "input_tokens",
        "output_tokens"
      ],
      "title": "TokenUsage",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "Before the next LLM call, the earlier turns were summarized, to make room in the\nmodel's context; or the summary failed, and `error` says why. An `error` starting\n\"skipped: \" is a summary not asked for: too little to summarize, said once a session.\nThe summary itself is not sent: it is in the session file. Token counts are estimates.",
  "properties": {
    "turn": {
      "anyOf": [
        {
          "exclusiveMinimum": 0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "description": "null: asked for with session.compact, between turns",
      "title": "Turn"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "truncated": {
      "default": false,
      "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
      "title": "Truncated",
      "type": "boolean"
    },
    "type": {
      "const": "history.compacted",
      "default": "history.compacted",
      "title": "Type",
      "type": "string"
    },
    "summary_chars": {
      "anyOf": [
        {
          "minimum": 0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "description": "Length of the summary; null when it failed",
      "title": "Summary Chars"
    },
    "error": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "title": "Error"
    },
    "turns_summarized": {
      "exclusiveMinimum": 0,
      "title": "Turns Summarized",
      "type": "integer"
    },
    "tokens_before": {
      "minimum": 0,
      "title": "Tokens Before",
      "type": "integer"
    },
    "tokens_after": {
      "anyOf": [
        {
          "minimum": 0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null when it failed",
      "title": "Tokens After"
    },
    "usage": {
      "anyOf": [
        {
          "$ref": "#/$defs/TokenUsage"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "What the summary call cost"
    },
    "focus": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "What the user asked it to keep",
      "title": "Focus"
    }
  },
  "required": [
    "turn",
    "summary_chars",
    "turns_summarized",
    "tokens_before"
  ],
  "title": "HistoryCompactedEvent",
  "type": "object"
}
```

</details>

### `turn.finished`

#### event: `TurnFinishedEvent`

The LLM gave its final answer after `steps` calls. usage sums the turn's replies.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `type` | `"turn.finished"` | 是 | `"turn.finished"` |  |
| `steps` | `integer` | 是 |  | > 0 |
| `usage` | `TokenUsage` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.\n\nA copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.\nA unit test fails when the two drift apart.",
      "properties": {
        "input_tokens": {
          "minimum": 0,
          "title": "Input Tokens",
          "type": "integer"
        },
        "output_tokens": {
          "minimum": 0,
          "title": "Output Tokens",
          "type": "integer"
        },
        "cache_read_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Read Tokens"
        },
        "cache_write_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Write Tokens"
        },
        "reasoning_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reasoning Tokens"
        }
      },
      "required": [
        "input_tokens",
        "output_tokens"
      ],
      "title": "TokenUsage",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "The LLM gave its final answer after `steps` calls. usage sums the turn's replies.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "type": {
      "const": "turn.finished",
      "default": "turn.finished",
      "title": "Type",
      "type": "string"
    },
    "steps": {
      "exclusiveMinimum": 0,
      "title": "Steps",
      "type": "integer"
    },
    "usage": {
      "anyOf": [
        {
          "$ref": "#/$defs/TokenUsage"
        },
        {
          "type": "null"
        }
      ],
      "default": null
    }
  },
  "required": [
    "turn",
    "steps"
  ],
  "title": "TurnFinishedEvent",
  "type": "object"
}
```

</details>

### `turn.failed`

#### event: `TurnFailedEvent`

The step limit or an error ended the turn.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `truncated` | `boolean` | 否 | `false` |  |
| `type` | `"turn.failed"` | 是 | `"turn.failed"` |  |
| `error` | `string` | 是 |  |  |
| `usage` | `TokenUsage` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.\n\nA copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.\nA unit test fails when the two drift apart.",
      "properties": {
        "input_tokens": {
          "minimum": 0,
          "title": "Input Tokens",
          "type": "integer"
        },
        "output_tokens": {
          "minimum": 0,
          "title": "Output Tokens",
          "type": "integer"
        },
        "cache_read_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Read Tokens"
        },
        "cache_write_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Write Tokens"
        },
        "reasoning_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reasoning Tokens"
        }
      },
      "required": [
        "input_tokens",
        "output_tokens"
      ],
      "title": "TokenUsage",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "The step limit or an error ended the turn.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "truncated": {
      "default": false,
      "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
      "title": "Truncated",
      "type": "boolean"
    },
    "type": {
      "const": "turn.failed",
      "default": "turn.failed",
      "title": "Type",
      "type": "string"
    },
    "error": {
      "title": "Error",
      "type": "string"
    },
    "usage": {
      "anyOf": [
        {
          "$ref": "#/$defs/TokenUsage"
        },
        {
          "type": "null"
        }
      ],
      "default": null
    }
  },
  "required": [
    "turn",
    "error"
  ],
  "title": "TurnFailedEvent",
  "type": "object"
}
```

</details>

### `turn.cancelled`

#### event: `TurnCancelledEvent`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `type` | `"turn.cancelled"` | 是 | `"turn.cancelled"` |  |
| `usage` | `TokenUsage` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.\n\nA copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.\nA unit test fails when the two drift apart.",
      "properties": {
        "input_tokens": {
          "minimum": 0,
          "title": "Input Tokens",
          "type": "integer"
        },
        "output_tokens": {
          "minimum": 0,
          "title": "Output Tokens",
          "type": "integer"
        },
        "cache_read_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Read Tokens"
        },
        "cache_write_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Write Tokens"
        },
        "reasoning_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reasoning Tokens"
        }
      },
      "required": [
        "input_tokens",
        "output_tokens"
      ],
      "title": "TokenUsage",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "type": {
      "const": "turn.cancelled",
      "default": "turn.cancelled",
      "title": "Type",
      "type": "string"
    },
    "usage": {
      "anyOf": [
        {
          "$ref": "#/$defs/TokenUsage"
        },
        {
          "type": "null"
        }
      ],
      "default": null
    }
  },
  "required": [
    "turn"
  ],
  "title": "TurnCancelledEvent",
  "type": "object"
}
```

</details>

### `subagent.started`

#### event: `SubagentStartedEvent`

The agent's call call_id started subagent `id`, a new agent that sees only `prompt`.
Its own events follow with agent=id, from turn 1. turn and agent are the starting
agent's.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `truncated` | `boolean` | 否 | `false` |  |
| `type` | `"subagent.started"` | 是 | `"subagent.started"` |  |
| `id` | `string` | 是 |  |  |
| `call_id` | `string` | 是 |  | 長度 ≥ 1 |
| `role` | `"planner"` \| `"executor"` \| `"reviewer"` | 是 |  |  |
| `description` | `string` | 是 |  |  |
| `prompt` | `string` | 是 |  |  |
| `background` | `boolean` | 是 |  |  |
| `tools` | array[`string`] | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "RoleName": {
      "enum": [
        "planner",
        "executor",
        "reviewer"
      ],
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "The agent's call call_id started subagent `id`, a new agent that sees only `prompt`.\nIts own events follow with agent=id, from turn 1. turn and agent are the starting\nagent's.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "truncated": {
      "default": false,
      "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
      "title": "Truncated",
      "type": "boolean"
    },
    "type": {
      "const": "subagent.started",
      "default": "subagent.started",
      "title": "Type",
      "type": "string"
    },
    "id": {
      "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
      "title": "Id",
      "type": "string"
    },
    "call_id": {
      "minLength": 1,
      "title": "Call Id",
      "type": "string"
    },
    "role": {
      "$ref": "#/$defs/RoleName"
    },
    "description": {
      "title": "Description",
      "type": "string"
    },
    "prompt": {
      "title": "Prompt",
      "type": "string"
    },
    "background": {
      "title": "Background",
      "type": "boolean"
    },
    "tools": {
      "description": "The tools it was given",
      "items": {
        "type": "string"
      },
      "title": "Tools",
      "type": "array"
    }
  },
  "required": [
    "turn",
    "id",
    "call_id",
    "role",
    "description",
    "prompt",
    "background",
    "tools"
  ],
  "title": "SubagentStartedEvent",
  "type": "object"
}
```

</details>

### `subagent.finished`

#### event: `SubagentFinishedEvent`

Subagent `id` ended. finished: `result` is what the agent that started it got back;
failed and lost (hare-core stopped while it ran): `error` says why. usage is its own,
in no turn's usage.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `agent` | `string` \| `null` | 否 | `null` |  |
| `truncated` | `boolean` | 否 | `false` |  |
| `type` | `"subagent.finished"` | 是 | `"subagent.finished"` |  |
| `id` | `string` | 是 |  |  |
| `outcome` | `"finished"` \| `"failed"` \| `"cancelled"` \| `"lost"` | 是 |  |  |
| `result` | `string` \| `null` | 否 | `null` |  |
| `error` | `string` \| `null` | 否 | `null` |  |
| `steps` | `integer` | 是 |  | ≥ 0 |
| `usage` | `TokenUsage` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SubagentOutcome": {
      "enum": [
        "finished",
        "failed",
        "cancelled",
        "lost"
      ],
      "type": "string"
    },
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.\n\nA copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.\nA unit test fails when the two drift apart.",
      "properties": {
        "input_tokens": {
          "minimum": 0,
          "title": "Input Tokens",
          "type": "integer"
        },
        "output_tokens": {
          "minimum": 0,
          "title": "Output Tokens",
          "type": "integer"
        },
        "cache_read_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Read Tokens"
        },
        "cache_write_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Write Tokens"
        },
        "reasoning_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reasoning Tokens"
        }
      },
      "required": [
        "input_tokens",
        "output_tokens"
      ],
      "title": "TokenUsage",
      "type": "object"
    }
  },
  "additionalProperties": false,
  "description": "Subagent `id` ended. finished: `result` is what the agent that started it got back;\nfailed and lost (hare-core stopped while it ran): `error` says why. usage is its own,\nin no turn's usage.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session, or of a subagent",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "agent": {
      "anyOf": [
        {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
      "title": "Agent"
    },
    "truncated": {
      "default": false,
      "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
      "title": "Truncated",
      "type": "boolean"
    },
    "type": {
      "const": "subagent.finished",
      "default": "subagent.finished",
      "title": "Type",
      "type": "string"
    },
    "id": {
      "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
      "title": "Id",
      "type": "string"
    },
    "outcome": {
      "$ref": "#/$defs/SubagentOutcome"
    },
    "result": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "title": "Result"
    },
    "error": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "default": null,
      "title": "Error"
    },
    "steps": {
      "minimum": 0,
      "title": "Steps",
      "type": "integer"
    },
    "usage": {
      "anyOf": [
        {
          "$ref": "#/$defs/TokenUsage"
        },
        {
          "type": "null"
        }
      ],
      "default": null
    }
  },
  "required": [
    "turn",
    "id",
    "outcome",
    "steps"
  ],
  "title": "SubagentFinishedEvent",
  "type": "object"
}
```

</details>

### `session.created`

#### event: `SessionCreatedEvent`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `type` | `"session.created"` | 是 | `"session.created"` |  |
| `summary` | `SessionSummary` | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    },
    "SessionState": {
      "enum": [
        "idle",
        "running",
        "waiting"
      ],
      "type": "string"
    },
    "SessionSummary": {
      "additionalProperties": false,
      "description": "One session as the overview shows it: its state, never the content of its turns.\n\nEvery field is required, null included, so a snapshot never leaves a reader guessing.\nA running session has started at least one turn, and last_outcome is null exactly\nwhen no turn has ended yet.",
      "properties": {
        "session_id": {
          "$ref": "#/$defs/SessionId"
        },
        "workspace": {
          "description": "As in session.create's result",
          "title": "Workspace",
          "type": "string"
        },
        "llm_name": {
          "description": "As in session.create's result",
          "title": "Llm Name",
          "type": "string"
        },
        "state": {
          "$ref": "#/$defs/SessionState",
          "description": "running: a turn is in progress; waiting: it is, and waits for someone to approve a command (tool.approve)"
        },
        "turns": {
          "description": "Turns started so far, the running one included",
          "minimum": 0,
          "title": "Turns",
          "type": "integer"
        },
        "last_outcome": {
          "anyOf": [
            {
              "$ref": "#/$defs/TurnOutcome"
            },
            {
              "type": "null"
            }
          ],
          "description": "How the latest ended turn ended; null until one has"
        },
        "usage": {
          "anyOf": [
            {
              "$ref": "#/$defs/TokenUsage"
            },
            {
              "type": "null"
            }
          ],
          "description": "Summed over the session's turns; null when the LLM reports none"
        }
      },
      "required": [
        "session_id",
        "workspace",
        "llm_name",
        "state",
        "turns",
        "last_outcome",
        "usage"
      ],
      "title": "SessionSummary",
      "type": "object"
    },
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.\n\nA copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.\nA unit test fails when the two drift apart.",
      "properties": {
        "input_tokens": {
          "minimum": 0,
          "title": "Input Tokens",
          "type": "integer"
        },
        "output_tokens": {
          "minimum": 0,
          "title": "Output Tokens",
          "type": "integer"
        },
        "cache_read_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Read Tokens"
        },
        "cache_write_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Write Tokens"
        },
        "reasoning_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reasoning Tokens"
        }
      },
      "required": [
        "input_tokens",
        "output_tokens"
      ],
      "title": "TokenUsage",
      "type": "object"
    },
    "TurnOutcome": {
      "enum": [
        "finished",
        "failed",
        "cancelled"
      ],
      "type": "string"
    }
  },
  "additionalProperties": false,
  "properties": {
    "type": {
      "const": "session.created",
      "default": "session.created",
      "title": "Type",
      "type": "string"
    },
    "summary": {
      "$ref": "#/$defs/SessionSummary"
    }
  },
  "required": [
    "summary"
  ],
  "title": "SessionCreatedEvent",
  "type": "object"
}
```

</details>

### `session.updated`

#### event: `SessionUpdatedEvent`

A turn started (running, turns + 1) or ended (idle, last_outcome and usage updated).

Sent as the turn's own turn.* event is, on another stream: a client on both must not
rely on which of the two arrives first.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `type` | `"session.updated"` | 是 | `"session.updated"` |  |
| `summary` | `SessionSummary` | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "SessionId": {
      "minLength": 1,
      "type": "string"
    },
    "SessionState": {
      "enum": [
        "idle",
        "running",
        "waiting"
      ],
      "type": "string"
    },
    "SessionSummary": {
      "additionalProperties": false,
      "description": "One session as the overview shows it: its state, never the content of its turns.\n\nEvery field is required, null included, so a snapshot never leaves a reader guessing.\nA running session has started at least one turn, and last_outcome is null exactly\nwhen no turn has ended yet.",
      "properties": {
        "session_id": {
          "$ref": "#/$defs/SessionId"
        },
        "workspace": {
          "description": "As in session.create's result",
          "title": "Workspace",
          "type": "string"
        },
        "llm_name": {
          "description": "As in session.create's result",
          "title": "Llm Name",
          "type": "string"
        },
        "state": {
          "$ref": "#/$defs/SessionState",
          "description": "running: a turn is in progress; waiting: it is, and waits for someone to approve a command (tool.approve)"
        },
        "turns": {
          "description": "Turns started so far, the running one included",
          "minimum": 0,
          "title": "Turns",
          "type": "integer"
        },
        "last_outcome": {
          "anyOf": [
            {
              "$ref": "#/$defs/TurnOutcome"
            },
            {
              "type": "null"
            }
          ],
          "description": "How the latest ended turn ended; null until one has"
        },
        "usage": {
          "anyOf": [
            {
              "$ref": "#/$defs/TokenUsage"
            },
            {
              "type": "null"
            }
          ],
          "description": "Summed over the session's turns; null when the LLM reports none"
        }
      },
      "required": [
        "session_id",
        "workspace",
        "llm_name",
        "state",
        "turns",
        "last_outcome",
        "usage"
      ],
      "title": "SessionSummary",
      "type": "object"
    },
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.\n\nA copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.\nA unit test fails when the two drift apart.",
      "properties": {
        "input_tokens": {
          "minimum": 0,
          "title": "Input Tokens",
          "type": "integer"
        },
        "output_tokens": {
          "minimum": 0,
          "title": "Output Tokens",
          "type": "integer"
        },
        "cache_read_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Read Tokens"
        },
        "cache_write_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Write Tokens"
        },
        "reasoning_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reasoning Tokens"
        }
      },
      "required": [
        "input_tokens",
        "output_tokens"
      ],
      "title": "TokenUsage",
      "type": "object"
    },
    "TurnOutcome": {
      "enum": [
        "finished",
        "failed",
        "cancelled"
      ],
      "type": "string"
    }
  },
  "additionalProperties": false,
  "description": "A turn started (running, turns + 1) or ended (idle, last_outcome and usage updated).\n\nSent as the turn's own turn.* event is, on another stream: a client on both must not\nrely on which of the two arrives first.",
  "properties": {
    "type": {
      "const": "session.updated",
      "default": "session.updated",
      "title": "Type",
      "type": "string"
    },
    "summary": {
      "$ref": "#/$defs/SessionSummary"
    }
  },
  "required": [
    "summary"
  ],
  "title": "SessionUpdatedEvent",
  "type": "object"
}
```

</details>

### `session.closed`

#### event: `SessionClosedEvent`

session.close, or hare-core shutting down, ended the session.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `type` | `"session.closed"` | 是 | `"session.closed"` |  |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "session.close, or hare-core shutting down, ended the session.",
  "properties": {
    "type": {
      "const": "session.closed",
      "default": "session.closed",
      "title": "Type",
      "type": "string"
    }
  },
  "title": "SessionClosedEvent",
  "type": "object"
}
```

</details>

### `Event` 聯合的 JSON Schema

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "ApprovalRequestedEvent": {
      "additionalProperties": false,
      "description": "A tool call waits for someone to approve it: answer with tool.approve.\n\nFollows the call's tool.started. `command` is what is approved, whole: show all of it\n(bash: the command; write_file: `write <path>`; edit_file: `edit <path>`). `warnings`\nare for the person, such as a command that may leave processes running, or a write that\nreplaces a file.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "truncated": {
          "default": false,
          "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
          "title": "Truncated",
          "type": "boolean"
        },
        "type": {
          "const": "approval.requested",
          "default": "approval.requested",
          "title": "Type",
          "type": "string"
        },
        "call_id": {
          "description": "As in tool.approve",
          "minLength": 1,
          "title": "Call Id",
          "type": "string"
        },
        "tool": {
          "minLength": 1,
          "title": "Tool",
          "type": "string"
        },
        "command": {
          "title": "Command",
          "type": "string"
        },
        "description": {
          "description": "What it does and why, in the model's words",
          "title": "Description",
          "type": "string"
        },
        "warnings": {
          "default": [],
          "items": {
            "type": "string"
          },
          "title": "Warnings",
          "type": "array"
        },
        "diff": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "write_file and edit_file: the change as a unified diff (3 lines of context), to show whole under the command. null for a tool that changes no file",
          "title": "Diff"
        }
      },
      "required": [
        "turn",
        "call_id",
        "tool",
        "command",
        "description"
      ],
      "title": "ApprovalRequestedEvent",
      "type": "object"
    },
    "ApprovalResolvedEvent": {
      "additionalProperties": false,
      "description": "How the approval.requested with this call_id was answered.\n\nby: a connection (\"c3\"), \"terminal\", \"timeout\" (nobody answered in time), \"mode\" (the\nsession runs bash without asking), \"session\" (allowed earlier for the session), \"rule\"\n(an allow rule of the user's; reason names it), \"error\".",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "type": {
          "const": "approval.resolved",
          "default": "approval.resolved",
          "title": "Type",
          "type": "string"
        },
        "call_id": {
          "minLength": 1,
          "title": "Call Id",
          "type": "string"
        },
        "decision": {
          "$ref": "#/$defs/Decision"
        },
        "by": {
          "title": "By",
          "type": "string"
        },
        "reason": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "For deny: what the model was told. For an allow by rule: the rule",
          "title": "Reason"
        }
      },
      "required": [
        "turn",
        "call_id",
        "decision",
        "by"
      ],
      "title": "ApprovalResolvedEvent",
      "type": "object"
    },
    "ClonedRepo": {
      "additionalProperties": false,
      "description": "Where hare-core cloned a session's workspace from (session.create's repo).\n\nA copy of hare_code.agent.events.ClonedRepo; a unit test fails when they drift apart.",
      "properties": {
        "url": {
          "minLength": 1,
          "title": "Url",
          "type": "string"
        },
        "ref": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "As asked for; null: the remote's default branch",
          "title": "Ref"
        },
        "commit": {
          "description": "The commit checked out; `git diff <commit>` in the workspace shows what changed since",
          "minLength": 1,
          "title": "Commit",
          "type": "string"
        }
      },
      "required": [
        "url",
        "ref",
        "commit"
      ],
      "title": "ClonedRepo",
      "type": "object"
    },
    "Decision": {
      "enum": [
        "allow",
        "allow_session",
        "deny"
      ],
      "type": "string"
    },
    "HistoryClearedEvent": {
      "additionalProperties": false,
      "description": "Before the next LLM call, old tool results were cleared from what the model sees,\nto make room in its context. The session file keeps them whole.",
      "properties": {
        "turn": {
          "anyOf": [
            {
              "exclusiveMinimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "description": "null: asked for with session.compact, between turns",
          "title": "Turn"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "type": {
          "const": "history.cleared",
          "default": "history.cleared",
          "title": "Type",
          "type": "string"
        },
        "results": {
          "description": "How many tool results were cleared",
          "exclusiveMinimum": 0,
          "title": "Results",
          "type": "integer"
        },
        "chars_saved": {
          "minimum": 0,
          "title": "Chars Saved",
          "type": "integer"
        }
      },
      "required": [
        "turn",
        "results",
        "chars_saved"
      ],
      "title": "HistoryClearedEvent",
      "type": "object"
    },
    "HistoryCompactedEvent": {
      "additionalProperties": false,
      "description": "Before the next LLM call, the earlier turns were summarized, to make room in the\nmodel's context; or the summary failed, and `error` says why. An `error` starting\n\"skipped: \" is a summary not asked for: too little to summarize, said once a session.\nThe summary itself is not sent: it is in the session file. Token counts are estimates.",
      "properties": {
        "turn": {
          "anyOf": [
            {
              "exclusiveMinimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "description": "null: asked for with session.compact, between turns",
          "title": "Turn"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "truncated": {
          "default": false,
          "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
          "title": "Truncated",
          "type": "boolean"
        },
        "type": {
          "const": "history.compacted",
          "default": "history.compacted",
          "title": "Type",
          "type": "string"
        },
        "summary_chars": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "description": "Length of the summary; null when it failed",
          "title": "Summary Chars"
        },
        "error": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Error"
        },
        "turns_summarized": {
          "exclusiveMinimum": 0,
          "title": "Turns Summarized",
          "type": "integer"
        },
        "tokens_before": {
          "minimum": 0,
          "title": "Tokens Before",
          "type": "integer"
        },
        "tokens_after": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null when it failed",
          "title": "Tokens After"
        },
        "usage": {
          "anyOf": [
            {
              "$ref": "#/$defs/TokenUsage"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "What the summary call cost"
        },
        "focus": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "What the user asked it to keep",
          "title": "Focus"
        }
      },
      "required": [
        "turn",
        "summary_chars",
        "turns_summarized",
        "tokens_before"
      ],
      "title": "HistoryCompactedEvent",
      "type": "object"
    },
    "JsonValue": {},
    "LLMRepliedEvent": {
      "additionalProperties": false,
      "description": "The LLM answered. `text` joins the reply's text blocks; `tool_uses` are its calls.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "truncated": {
          "default": false,
          "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
          "title": "Truncated",
          "type": "boolean"
        },
        "type": {
          "const": "llm.replied",
          "default": "llm.replied",
          "title": "Type",
          "type": "string"
        },
        "step": {
          "exclusiveMinimum": 0,
          "title": "Step",
          "type": "integer"
        },
        "stop_reason": {
          "$ref": "#/$defs/StopReason"
        },
        "text": {
          "title": "Text",
          "type": "string"
        },
        "tool_uses": {
          "default": [],
          "items": {
            "$ref": "#/$defs/ToolCall"
          },
          "title": "Tool Uses",
          "type": "array"
        },
        "usage": {
          "anyOf": [
            {
              "$ref": "#/$defs/TokenUsage"
            },
            {
              "type": "null"
            }
          ],
          "default": null
        }
      },
      "required": [
        "turn",
        "step",
        "stop_reason",
        "text"
      ],
      "title": "LLMRepliedEvent",
      "type": "object"
    },
    "LLMRequestedEvent": {
      "additionalProperties": false,
      "description": "About to call the LLM; `step` counts calls within the turn, from 1.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "type": {
          "const": "llm.requested",
          "default": "llm.requested",
          "title": "Type",
          "type": "string"
        },
        "step": {
          "exclusiveMinimum": 0,
          "title": "Step",
          "type": "integer"
        }
      },
      "required": [
        "turn",
        "step"
      ],
      "title": "LLMRequestedEvent",
      "type": "object"
    },
    "McpLoadedEvent": {
      "additionalProperties": false,
      "description": "After skills.loaded, when any MCP server is set up: each, and the tools the session\ngot from it. The session keeps those tools until it ends, even if a server lists others.",
      "properties": {
        "type": {
          "const": "mcp.loaded",
          "default": "mcp.loaded",
          "title": "Type",
          "type": "string"
        },
        "servers": {
          "items": {
            "$ref": "#/$defs/McpServerInfo"
          },
          "minItems": 1,
          "title": "Servers",
          "type": "array"
        }
      },
      "required": [
        "servers"
      ],
      "title": "McpLoadedEvent",
      "type": "object"
    },
    "McpServerInfo": {
      "additionalProperties": false,
      "description": "An MCP server set up for hare (docs/design/mcp.md 9.1): never its command, args or\nenv, any of which may hold a secret.",
      "properties": {
        "name": {
          "description": "Its name in the MCP config",
          "minLength": 1,
          "title": "Name",
          "type": "string"
        },
        "status": {
          "description": "ready: it started and listed its tools; error: it is not running",
          "enum": [
            "ready",
            "error"
          ],
          "title": "Status",
          "type": "string"
        },
        "protocol_version": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "The MCP version it speaks; null unless status is ready",
          "title": "Protocol Version"
        },
        "server": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "What it calls itself, such as \"github-mcp 1.2.0\"; null when it does not say",
          "title": "Server"
        },
        "tools": {
          "description": "The tools the session got from it, by the session's names for them: mcp__<server>__<tool>",
          "items": {
            "type": "string"
          },
          "title": "Tools",
          "type": "array"
        },
        "skipped": {
          "description": "The tools the session did not get, as \"<the server's name>: <why>\": turned off in the MCP config, denied by a rule, or a name or schema hare cannot use",
          "items": {
            "type": "string"
          },
          "title": "Skipped",
          "type": "array"
        },
        "error": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Why it is not running; null unless status is error",
          "title": "Error"
        }
      },
      "required": [
        "name",
        "status",
        "protocol_version",
        "server",
        "tools",
        "skipped",
        "error"
      ],
      "title": "McpServerInfo",
      "type": "object"
    },
    "MemoryFile": {
      "additionalProperties": false,
      "description": "An instruction or memory file the session found as it started.",
      "properties": {
        "layer": {
          "description": "global: the user's own, for every project; project: this workspace's",
          "enum": [
            "global",
            "project"
          ],
          "title": "Layer",
          "type": "string"
        },
        "kind": {
          "description": "instructions: written by people (HARE.md); memory: a MEMORY.md index the model keeps",
          "enum": [
            "instructions",
            "memory"
          ],
          "title": "Kind",
          "type": "string"
        },
        "path": {
          "description": "Where it is; the home directory as ~",
          "minLength": 1,
          "title": "Path",
          "type": "string"
        },
        "size": {
          "description": "Bytes in the whole file; 0 when not read",
          "minimum": 0,
          "title": "Size",
          "type": "integer"
        },
        "sha256": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Of the whole file; null when not read",
          "title": "Sha256"
        },
        "truncated": {
          "description": "Only its first part went into the system prompt",
          "title": "Truncated",
          "type": "boolean"
        },
        "error": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Why it was not read; null when it was",
          "title": "Error"
        }
      },
      "required": [
        "layer",
        "kind",
        "path",
        "size",
        "sha256",
        "truncated",
        "error"
      ],
      "title": "MemoryFile",
      "type": "object"
    },
    "MemoryLoadedEvent": {
      "additionalProperties": false,
      "description": "Right after session.started or session.resumed, when the session found any\ninstruction or memory file: which files its system prompt was made with. What they\nsay is not sent.",
      "properties": {
        "type": {
          "const": "memory.loaded",
          "default": "memory.loaded",
          "title": "Type",
          "type": "string"
        },
        "sources": {
          "items": {
            "$ref": "#/$defs/MemoryFile"
          },
          "minItems": 1,
          "title": "Sources",
          "type": "array"
        }
      },
      "required": [
        "sources"
      ],
      "title": "MemoryLoadedEvent",
      "type": "object"
    },
    "RoleName": {
      "enum": [
        "planner",
        "executor",
        "reviewer"
      ],
      "type": "string"
    },
    "SandboxChangedEvent": {
      "additionalProperties": false,
      "description": "The session's commands and file tools run in a sandbox of its own, a Pod that is\nstarted when it is first needed; only a hare-core with HARE_SANDBOX=k8s sends this. It\ncomes at any time: within a tool call, before a turn that starts with a project's skill,\nor between turns, once the sandbox was idle for long. Not sent as the session closes.",
      "properties": {
        "type": {
          "const": "sandbox.changed",
          "default": "sandbox.changed",
          "title": "Type",
          "type": "string"
        },
        "state": {
          "description": "starting: a call waits for it; ready: it takes calls; failed: it could not be started; stopped: it is gone, and the next call that needs one starts another. Only the workspace outlives a sandbox",
          "enum": [
            "starting",
            "ready",
            "failed",
            "stopped"
          ],
          "title": "State",
          "type": "string"
        },
        "detail": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "Why; null for starting and ready",
          "title": "Detail"
        }
      },
      "required": [
        "state"
      ],
      "title": "SandboxChangedEvent",
      "type": "object"
    },
    "SessionClosedEvent": {
      "additionalProperties": false,
      "description": "session.close, or hare-core shutting down, ended the session.",
      "properties": {
        "type": {
          "const": "session.closed",
          "default": "session.closed",
          "title": "Type",
          "type": "string"
        }
      },
      "title": "SessionClosedEvent",
      "type": "object"
    },
    "SessionCreatedEvent": {
      "additionalProperties": false,
      "properties": {
        "type": {
          "const": "session.created",
          "default": "session.created",
          "title": "Type",
          "type": "string"
        },
        "summary": {
          "$ref": "#/$defs/SessionSummary"
        }
      },
      "required": [
        "summary"
      ],
      "title": "SessionCreatedEvent",
      "type": "object"
    },
    "SessionId": {
      "minLength": 1,
      "type": "string"
    },
    "SessionResumedEvent": {
      "additionalProperties": false,
      "description": "The session was resumed from its session file and goes on with these settings.\n\nEvery event before it happened before the session was last closed.",
      "properties": {
        "workspace": {
          "minLength": 1,
          "title": "Workspace",
          "type": "string"
        },
        "llm": {
          "enum": [
            "echo",
            "nim"
          ],
          "title": "Llm",
          "type": "string"
        },
        "model": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "The model the LLM uses; null for echo",
          "title": "Model"
        },
        "bash": {
          "$ref": "#/$defs/ToolMode"
        },
        "write": {
          "$ref": "#/$defs/ToolMode"
        },
        "max_steps": {
          "exclusiveMinimum": 0,
          "title": "Max Steps",
          "type": "integer"
        },
        "task_list": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "The session's task directory, under hare-core's task_dir; null for none",
          "title": "Task List"
        },
        "subagents": {
          "description": "It may hand work to subagents (the agent and agent_result tools)",
          "title": "Subagents",
          "type": "boolean"
        },
        "repo": {
          "anyOf": [
            {
              "$ref": "#/$defs/ClonedRepo"
            },
            {
              "type": "null"
            }
          ],
          "description": "Where hare-core cloned the workspace from; null when the client named the workspace"
        },
        "owner": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Whose session it is: the name of the token it was created with; null when it was created over TCP",
          "title": "Owner"
        },
        "type": {
          "const": "session.resumed",
          "default": "session.resumed",
          "title": "Type",
          "type": "string"
        }
      },
      "required": [
        "workspace",
        "llm",
        "model",
        "bash",
        "write",
        "max_steps",
        "task_list",
        "subagents",
        "repo",
        "owner"
      ],
      "title": "SessionResumedEvent",
      "type": "object"
    },
    "SessionStartedEvent": {
      "additionalProperties": false,
      "description": "The first event of every session: what it was built with.",
      "properties": {
        "workspace": {
          "minLength": 1,
          "title": "Workspace",
          "type": "string"
        },
        "llm": {
          "enum": [
            "echo",
            "nim"
          ],
          "title": "Llm",
          "type": "string"
        },
        "model": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "The model the LLM uses; null for echo",
          "title": "Model"
        },
        "bash": {
          "$ref": "#/$defs/ToolMode"
        },
        "write": {
          "$ref": "#/$defs/ToolMode"
        },
        "max_steps": {
          "exclusiveMinimum": 0,
          "title": "Max Steps",
          "type": "integer"
        },
        "task_list": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "The session's task directory, under hare-core's task_dir; null for none",
          "title": "Task List"
        },
        "subagents": {
          "description": "It may hand work to subagents (the agent and agent_result tools)",
          "title": "Subagents",
          "type": "boolean"
        },
        "repo": {
          "anyOf": [
            {
              "$ref": "#/$defs/ClonedRepo"
            },
            {
              "type": "null"
            }
          ],
          "description": "Where hare-core cloned the workspace from; null when the client named the workspace"
        },
        "owner": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Whose session it is: the name of the token it was created with; null when it was created over TCP",
          "title": "Owner"
        },
        "type": {
          "const": "session.started",
          "default": "session.started",
          "title": "Type",
          "type": "string"
        }
      },
      "required": [
        "workspace",
        "llm",
        "model",
        "bash",
        "write",
        "max_steps",
        "task_list",
        "subagents",
        "repo",
        "owner"
      ],
      "title": "SessionStartedEvent",
      "type": "object"
    },
    "SessionState": {
      "enum": [
        "idle",
        "running",
        "waiting"
      ],
      "type": "string"
    },
    "SessionSummary": {
      "additionalProperties": false,
      "description": "One session as the overview shows it: its state, never the content of its turns.\n\nEvery field is required, null included, so a snapshot never leaves a reader guessing.\nA running session has started at least one turn, and last_outcome is null exactly\nwhen no turn has ended yet.",
      "properties": {
        "session_id": {
          "$ref": "#/$defs/SessionId"
        },
        "workspace": {
          "description": "As in session.create's result",
          "title": "Workspace",
          "type": "string"
        },
        "llm_name": {
          "description": "As in session.create's result",
          "title": "Llm Name",
          "type": "string"
        },
        "state": {
          "$ref": "#/$defs/SessionState",
          "description": "running: a turn is in progress; waiting: it is, and waits for someone to approve a command (tool.approve)"
        },
        "turns": {
          "description": "Turns started so far, the running one included",
          "minimum": 0,
          "title": "Turns",
          "type": "integer"
        },
        "last_outcome": {
          "anyOf": [
            {
              "$ref": "#/$defs/TurnOutcome"
            },
            {
              "type": "null"
            }
          ],
          "description": "How the latest ended turn ended; null until one has"
        },
        "usage": {
          "anyOf": [
            {
              "$ref": "#/$defs/TokenUsage"
            },
            {
              "type": "null"
            }
          ],
          "description": "Summed over the session's turns; null when the LLM reports none"
        }
      },
      "required": [
        "session_id",
        "workspace",
        "llm_name",
        "state",
        "turns",
        "last_outcome",
        "usage"
      ],
      "title": "SessionSummary",
      "type": "object"
    },
    "SessionUpdatedEvent": {
      "additionalProperties": false,
      "description": "A turn started (running, turns + 1) or ended (idle, last_outcome and usage updated).\n\nSent as the turn's own turn.* event is, on another stream: a client on both must not\nrely on which of the two arrives first.",
      "properties": {
        "type": {
          "const": "session.updated",
          "default": "session.updated",
          "title": "Type",
          "type": "string"
        },
        "summary": {
          "$ref": "#/$defs/SessionSummary"
        }
      },
      "required": [
        "summary"
      ],
      "title": "SessionUpdatedEvent",
      "type": "object"
    },
    "SkillFile": {
      "additionalProperties": false,
      "description": "A skill a session found as it started: a folder with a SKILL.md.",
      "properties": {
        "layer": {
          "description": "global: the user's own, for every project; project: this workspace's",
          "enum": [
            "global",
            "project"
          ],
          "title": "Layer",
          "type": "string"
        },
        "name": {
          "description": "The skill's name, which is its folder's",
          "minLength": 1,
          "title": "Name",
          "type": "string"
        },
        "path": {
          "description": "Its SKILL.md; the home directory as ~",
          "minLength": 1,
          "title": "Path",
          "type": "string"
        },
        "status": {
          "description": "listed: the model and the user can use it; overridden: a project skill of the same name is used instead; denied: a rule refuses it; error: it is not well formed or cannot be read",
          "enum": [
            "listed",
            "overridden",
            "denied",
            "error"
          ],
          "title": "Status",
          "type": "string"
        },
        "size": {
          "description": "Bytes in the whole file; 0 when not read",
          "minimum": 0,
          "title": "Size",
          "type": "integer"
        },
        "sha256": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Of the whole file; null when not read",
          "title": "Sha256"
        },
        "error": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "description": "Why it cannot be used; null unless status is error",
          "title": "Error"
        }
      },
      "required": [
        "layer",
        "name",
        "path",
        "status",
        "size",
        "sha256",
        "error"
      ],
      "title": "SkillFile",
      "type": "object"
    },
    "SkillsLoadedEvent": {
      "additionalProperties": false,
      "description": "After memory.loaded, when the session found any skill: which, and whether each can\nbe used. What they say is not sent. The skills with status listed are the names a\nuser may ask for with turn.start's `skill`.",
      "properties": {
        "type": {
          "const": "skills.loaded",
          "default": "skills.loaded",
          "title": "Type",
          "type": "string"
        },
        "sources": {
          "items": {
            "$ref": "#/$defs/SkillFile"
          },
          "minItems": 1,
          "title": "Sources",
          "type": "array"
        }
      },
      "required": [
        "sources"
      ],
      "title": "SkillsLoadedEvent",
      "type": "object"
    },
    "StopReason": {
      "enum": [
        "end_turn",
        "tool_use",
        "max_tokens"
      ],
      "type": "string"
    },
    "SubagentFinishedEvent": {
      "additionalProperties": false,
      "description": "Subagent `id` ended. finished: `result` is what the agent that started it got back;\nfailed and lost (hare-core stopped while it ran): `error` says why. usage is its own,\nin no turn's usage.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "truncated": {
          "default": false,
          "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
          "title": "Truncated",
          "type": "boolean"
        },
        "type": {
          "const": "subagent.finished",
          "default": "subagent.finished",
          "title": "Type",
          "type": "string"
        },
        "id": {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "title": "Id",
          "type": "string"
        },
        "outcome": {
          "$ref": "#/$defs/SubagentOutcome"
        },
        "result": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Result"
        },
        "error": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Error"
        },
        "steps": {
          "minimum": 0,
          "title": "Steps",
          "type": "integer"
        },
        "usage": {
          "anyOf": [
            {
              "$ref": "#/$defs/TokenUsage"
            },
            {
              "type": "null"
            }
          ],
          "default": null
        }
      },
      "required": [
        "turn",
        "id",
        "outcome",
        "steps"
      ],
      "title": "SubagentFinishedEvent",
      "type": "object"
    },
    "SubagentOutcome": {
      "enum": [
        "finished",
        "failed",
        "cancelled",
        "lost"
      ],
      "type": "string"
    },
    "SubagentStartedEvent": {
      "additionalProperties": false,
      "description": "The agent's call call_id started subagent `id`, a new agent that sees only `prompt`.\nIts own events follow with agent=id, from turn 1. turn and agent are the starting\nagent's.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "truncated": {
          "default": false,
          "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
          "title": "Truncated",
          "type": "boolean"
        },
        "type": {
          "const": "subagent.started",
          "default": "subagent.started",
          "title": "Type",
          "type": "string"
        },
        "id": {
          "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
          "title": "Id",
          "type": "string"
        },
        "call_id": {
          "minLength": 1,
          "title": "Call Id",
          "type": "string"
        },
        "role": {
          "$ref": "#/$defs/RoleName"
        },
        "description": {
          "title": "Description",
          "type": "string"
        },
        "prompt": {
          "title": "Prompt",
          "type": "string"
        },
        "background": {
          "title": "Background",
          "type": "boolean"
        },
        "tools": {
          "description": "The tools it was given",
          "items": {
            "type": "string"
          },
          "title": "Tools",
          "type": "array"
        }
      },
      "required": [
        "turn",
        "id",
        "call_id",
        "role",
        "description",
        "prompt",
        "background",
        "tools"
      ],
      "title": "SubagentStartedEvent",
      "type": "object"
    },
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.\n\nA copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.\nA unit test fails when the two drift apart.",
      "properties": {
        "input_tokens": {
          "minimum": 0,
          "title": "Input Tokens",
          "type": "integer"
        },
        "output_tokens": {
          "minimum": 0,
          "title": "Output Tokens",
          "type": "integer"
        },
        "cache_read_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Read Tokens"
        },
        "cache_write_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Cache Write Tokens"
        },
        "reasoning_tokens": {
          "anyOf": [
            {
              "minimum": 0,
              "type": "integer"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "title": "Reasoning Tokens"
        }
      },
      "required": [
        "input_tokens",
        "output_tokens"
      ],
      "title": "TokenUsage",
      "type": "object"
    },
    "ToolCall": {
      "additionalProperties": false,
      "properties": {
        "id": {
          "minLength": 1,
          "title": "Id",
          "type": "string"
        },
        "name": {
          "minLength": 1,
          "title": "Name",
          "type": "string"
        },
        "input": {
          "additionalProperties": {
            "$ref": "#/$defs/JsonValue"
          },
          "title": "Input",
          "type": "object"
        }
      },
      "required": [
        "id",
        "name",
        "input"
      ],
      "title": "ToolCall",
      "type": "object"
    },
    "ToolFinishedEvent": {
      "additionalProperties": false,
      "description": "Pairs with the tool.started whose call.id is tool_use_id.\n\n`preview` is the start of the result, at most PREVIEW_MAX_CHARS characters;\n`truncated` says whether that is all of it.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "type": {
          "const": "tool.finished",
          "default": "tool.finished",
          "title": "Type",
          "type": "string"
        },
        "tool_use_id": {
          "minLength": 1,
          "title": "Tool Use Id",
          "type": "string"
        },
        "name": {
          "minLength": 1,
          "title": "Name",
          "type": "string"
        },
        "is_error": {
          "title": "Is Error",
          "type": "boolean"
        },
        "preview": {
          "maxLength": 4096,
          "title": "Preview",
          "type": "string"
        },
        "content_chars": {
          "description": "Length of the whole result",
          "minimum": 0,
          "title": "Content Chars",
          "type": "integer"
        },
        "truncated": {
          "title": "Truncated",
          "type": "boolean"
        },
        "duration_ms": {
          "minimum": 0,
          "title": "Duration Ms",
          "type": "integer"
        }
      },
      "required": [
        "turn",
        "tool_use_id",
        "name",
        "is_error",
        "preview",
        "content_chars",
        "truncated",
        "duration_ms"
      ],
      "title": "ToolFinishedEvent",
      "type": "object"
    },
    "ToolMode": {
      "enum": [
        "ask",
        "allow",
        "off"
      ],
      "type": "string"
    },
    "ToolStartedEvent": {
      "additionalProperties": false,
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "truncated": {
          "default": false,
          "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
          "title": "Truncated",
          "type": "boolean"
        },
        "type": {
          "const": "tool.started",
          "default": "tool.started",
          "title": "Type",
          "type": "string"
        },
        "call": {
          "$ref": "#/$defs/ToolCall"
        }
      },
      "required": [
        "turn",
        "call"
      ],
      "title": "ToolStartedEvent",
      "type": "object"
    },
    "TurnCancelledEvent": {
      "additionalProperties": false,
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "type": {
          "const": "turn.cancelled",
          "default": "turn.cancelled",
          "title": "Type",
          "type": "string"
        },
        "usage": {
          "anyOf": [
            {
              "$ref": "#/$defs/TokenUsage"
            },
            {
              "type": "null"
            }
          ],
          "default": null
        }
      },
      "required": [
        "turn"
      ],
      "title": "TurnCancelledEvent",
      "type": "object"
    },
    "TurnFailedEvent": {
      "additionalProperties": false,
      "description": "The step limit or an error ended the turn.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "truncated": {
          "default": false,
          "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
          "title": "Truncated",
          "type": "boolean"
        },
        "type": {
          "const": "turn.failed",
          "default": "turn.failed",
          "title": "Type",
          "type": "string"
        },
        "error": {
          "title": "Error",
          "type": "string"
        },
        "usage": {
          "anyOf": [
            {
              "$ref": "#/$defs/TokenUsage"
            },
            {
              "type": "null"
            }
          ],
          "default": null
        }
      },
      "required": [
        "turn",
        "error"
      ],
      "title": "TurnFailedEvent",
      "type": "object"
    },
    "TurnFinishedEvent": {
      "additionalProperties": false,
      "description": "The LLM gave its final answer after `steps` calls. usage sums the turn's replies.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "type": {
          "const": "turn.finished",
          "default": "turn.finished",
          "title": "Type",
          "type": "string"
        },
        "steps": {
          "exclusiveMinimum": 0,
          "title": "Steps",
          "type": "integer"
        },
        "usage": {
          "anyOf": [
            {
              "$ref": "#/$defs/TokenUsage"
            },
            {
              "type": "null"
            }
          ],
          "default": null
        }
      },
      "required": [
        "turn",
        "steps"
      ],
      "title": "TurnFinishedEvent",
      "type": "object"
    },
    "TurnOutcome": {
      "enum": [
        "finished",
        "failed",
        "cancelled"
      ],
      "type": "string"
    },
    "TurnStartedEvent": {
      "additionalProperties": false,
      "description": "The user's text is in the history.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session, or of a subagent",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "agent": {
          "anyOf": [
            {
              "pattern": "^[1-9][0-9]*(\\.[1-9][0-9]*)*$",
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "null: the session's own agent; else the subagent whose event it is, by its path (\"1\", \"1.2\"), as subagent.started named it",
          "title": "Agent"
        },
        "truncated": {
          "default": false,
          "description": "true: the event was too long for one line (MAX_LINE_BYTES), so its long strings keep only their start, or a tool call's input is left empty. The session file has it whole",
          "title": "Truncated",
          "type": "boolean"
        },
        "type": {
          "const": "turn.started",
          "default": "turn.started",
          "title": "Type",
          "type": "string"
        },
        "text": {
          "description": "What the user typed. For a turn that asked for a skill: the words after the skill's name, not the skill's instructions, which the model was sent as well",
          "title": "Text",
          "type": "string"
        },
        "skill": {
          "anyOf": [
            {
              "type": "string"
            },
            {
              "type": "null"
            }
          ],
          "default": null,
          "description": "The skill the user asked for with turn.start's `skill`; null: none",
          "title": "Skill"
        }
      },
      "required": [
        "turn",
        "text"
      ],
      "title": "TurnStartedEvent",
      "type": "object"
    }
  },
  "discriminator": {
    "mapping": {
      "approval.requested": "#/$defs/ApprovalRequestedEvent",
      "approval.resolved": "#/$defs/ApprovalResolvedEvent",
      "history.cleared": "#/$defs/HistoryClearedEvent",
      "history.compacted": "#/$defs/HistoryCompactedEvent",
      "llm.replied": "#/$defs/LLMRepliedEvent",
      "llm.requested": "#/$defs/LLMRequestedEvent",
      "mcp.loaded": "#/$defs/McpLoadedEvent",
      "memory.loaded": "#/$defs/MemoryLoadedEvent",
      "sandbox.changed": "#/$defs/SandboxChangedEvent",
      "session.closed": "#/$defs/SessionClosedEvent",
      "session.created": "#/$defs/SessionCreatedEvent",
      "session.resumed": "#/$defs/SessionResumedEvent",
      "session.started": "#/$defs/SessionStartedEvent",
      "session.updated": "#/$defs/SessionUpdatedEvent",
      "skills.loaded": "#/$defs/SkillsLoadedEvent",
      "subagent.finished": "#/$defs/SubagentFinishedEvent",
      "subagent.started": "#/$defs/SubagentStartedEvent",
      "tool.finished": "#/$defs/ToolFinishedEvent",
      "tool.started": "#/$defs/ToolStartedEvent",
      "turn.cancelled": "#/$defs/TurnCancelledEvent",
      "turn.failed": "#/$defs/TurnFailedEvent",
      "turn.finished": "#/$defs/TurnFinishedEvent",
      "turn.started": "#/$defs/TurnStartedEvent"
    },
    "propertyName": "type"
  },
  "oneOf": [
    {
      "$ref": "#/$defs/SessionStartedEvent"
    },
    {
      "$ref": "#/$defs/SessionResumedEvent"
    },
    {
      "$ref": "#/$defs/MemoryLoadedEvent"
    },
    {
      "$ref": "#/$defs/SkillsLoadedEvent"
    },
    {
      "$ref": "#/$defs/McpLoadedEvent"
    },
    {
      "$ref": "#/$defs/SandboxChangedEvent"
    },
    {
      "$ref": "#/$defs/TurnStartedEvent"
    },
    {
      "$ref": "#/$defs/LLMRequestedEvent"
    },
    {
      "$ref": "#/$defs/LLMRepliedEvent"
    },
    {
      "$ref": "#/$defs/ToolStartedEvent"
    },
    {
      "$ref": "#/$defs/ApprovalRequestedEvent"
    },
    {
      "$ref": "#/$defs/ApprovalResolvedEvent"
    },
    {
      "$ref": "#/$defs/ToolFinishedEvent"
    },
    {
      "$ref": "#/$defs/HistoryClearedEvent"
    },
    {
      "$ref": "#/$defs/HistoryCompactedEvent"
    },
    {
      "$ref": "#/$defs/TurnFinishedEvent"
    },
    {
      "$ref": "#/$defs/TurnFailedEvent"
    },
    {
      "$ref": "#/$defs/TurnCancelledEvent"
    },
    {
      "$ref": "#/$defs/SubagentStartedEvent"
    },
    {
      "$ref": "#/$defs/SubagentFinishedEvent"
    },
    {
      "$ref": "#/$defs/SessionCreatedEvent"
    },
    {
      "$ref": "#/$defs/SessionUpdatedEvent"
    },
    {
      "$ref": "#/$defs/SessionClosedEvent"
    }
  ]
}
```

</details>

## 共用型別

上面的欄位表引用到的巢狀型別。它們的 JSON Schema 已經包含在引用它們的段落裡。

### `SessionSummary`

One session as the overview shows it: its state, never the content of its turns.

Every field is required, null included, so a snapshot never leaves a reader guessing.
A running session has started at least one turn, and last_outcome is null exactly
when no turn has ended yet.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `session_id` | `string` | 是 |  | 長度 ≥ 1 |
| `workspace` | `string` | 是 |  |  |
| `llm_name` | `string` | 是 |  |  |
| `state` | `"idle"` \| `"running"` \| `"waiting"` | 是 |  |  |
| `turns` | `integer` | 是 |  | ≥ 0 |
| `last_outcome` | `"finished"` \| `"failed"` \| `"cancelled"` \| `null` | 是 |  |  |
| `usage` | `TokenUsage` \| `null` | 是 |  |  |

### `TokenUsage`

Tokens a completion cost, as the provider reported them. null: not reported, not 0.

A copy of hare_code.agent.llm.Usage: protocol depends on nothing else in hare_code.
A unit test fails when the two drift apart.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `input_tokens` | `integer` | 是 |  | ≥ 0 |
| `output_tokens` | `integer` | 是 |  | ≥ 0 |
| `cache_read_tokens` | `integer` \| `null` | 否 | `null` | ≥ 0 |
| `cache_write_tokens` | `integer` \| `null` | 否 | `null` | ≥ 0 |
| `reasoning_tokens` | `integer` \| `null` | 否 | `null` | ≥ 0 |

### `ToolCall`

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `id` | `string` | 是 |  | 長度 ≥ 1 |
| `name` | `string` | 是 |  | 長度 ≥ 1 |
| `input` | object[string → 任意 JSON] | 是 |  |  |
