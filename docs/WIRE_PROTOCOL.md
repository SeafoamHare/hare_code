<!-- 由 scripts/gen_protocol_doc.py 從 hare_code.protocol 的模型產生。
     不要手動編輯：改模型後執行 `make docs`。`make verify-s0` 會檢查這份文件是否過期。 -->

# Wire Protocol

client（`hare`）與 agent（`hare-core`）之間的契約。每個段落的 JSON Schema 都直接來自 pydantic 模型的 `model_json_schema()`。

## 傳輸

- TCP，預設 `127.0.0.1:7437`（`HARE_HOST` / `HARE_PORT` 或 `--host` / `--port`）。
- 一則訊息 = 一行單行 JSON，以 `\n` 結尾；空白行忽略；單行上限 1 MiB（含換行，`MAX_LINE_BYTES`），超過就斷線。
- 同一條連線上的請求依序處理，回應順序與請求相同。
- agent 隨時可能在回應之間送出事件（見「事件」），client 要依每一行的形狀分辨兩者。
- 設計理由：[ADR 0001](adr/0001-use-json-rpc-2.md)、[ADR 0002](adr/0002-tcp-ndjson-transport.md)。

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
| `-32001` | `SESSION_NOT_FOUND` | `session_id` 不存在或已經關閉 |
| `-32002` | `TURN_IN_PROGRESS` | 這個 session 已經有 turn 在執行 |
| `-32003` | `LLM_UNAVAILABLE` | 選了 `nim`，但 agent 沒有 `NVIDIA_API_KEY` |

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

## 預留方法（S2，尚未提供）

格式已經固定，但 agent 還沒有提供：呼叫會得到 `METHOD_NOT_FOUND`。設計見 [S2 協定規劃](design/s2-protocol.md)。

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

### `session.create`

#### params: `SessionCreateCommand`

Start a conversation: its history, LLM, tools and session file.

There is no API key field on purpose: keys live only in hare-core's environment.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `workspace` | `string` | 是 |  | 長度 ≥ 1 |
| `llm` | `"echo"` \| `"nim"` | 否 | `"echo"` |  |
| `model` | `string` \| `null` | 否 | `null` | 長度 ≥ 1 |
| `max_steps` | `integer` \| `null` | 否 | `null` | > 0 |
| `record` | `boolean` | 否 | `true` |  |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "Start a conversation: its history, LLM, tools and session file.\n\nThere is no API key field on purpose: keys live only in hare-core's environment.",
  "properties": {
    "workspace": {
      "description": "Absolute path; the client's cwd",
      "minLength": 1,
      "title": "Workspace",
      "type": "string"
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
      "description": "null: the agent loop's default",
      "title": "Max Steps"
    },
    "record": {
      "default": true,
      "description": "Write a session file to hare-core's session_dir",
      "title": "Record",
      "type": "boolean"
    }
  },
  "required": [
    "workspace"
  ],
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
    }
  },
  "required": [
    "session_id",
    "workspace",
    "llm_name",
    "session_file"
  ],
  "title": "SessionCreatedResult",
  "type": "object"
}
```

</details>

### `session.subscribe`

#### params: `SessionSubscribeCommand`

Send this session's events to this connection, from the next one on.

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
  "description": "Send this session's events to this connection, from the next one on.",
  "properties": {
    "session_id": {
      "$ref": "#/$defs/SessionId"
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
    }
  },
  "required": [
    "last_seq",
    "turn_running"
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

### `turn.cancel`

#### params: `TurnCancelCommand`

Ask the running turn to stop. turn.cancelled says when it has.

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
  "description": "Ask the running turn to stop. turn.cancelled says when it has.",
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
      "description": "false: no turn was running",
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
      "description": "Sent to the model as typed; must not be blank",
      "title": "Text",
      "type": "string"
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

## 事件（S2 預留，目前不會送出）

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

`params.event` 以 `type` 欄位區分（discriminated union），對應 agent 內部的 8 種事件。

### `turn.started`

#### event: `TurnStartedEvent`

The user's text is in the history.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `type` | `"turn.started"` | 是 | `"turn.started"` |  |
| `text` | `string` | 是 |  |  |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "The user's text is in the history.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
    },
    "type": {
      "const": "turn.started",
      "default": "turn.started",
      "title": "Type",
      "type": "string"
    },
    "text": {
      "title": "Text",
      "type": "string"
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
| `type` | `"llm.requested"` | 是 | `"llm.requested"` |  |
| `step` | `integer` | 是 |  | > 0 |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "About to call the LLM; `step` counts calls within the turn, from 1.",
  "properties": {
    "turn": {
      "description": "1 for the first turn of a session",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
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
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.",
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
      "description": "1 for the first turn of a session",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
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
      "description": "1 for the first turn of a session",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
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

### `tool.finished`

#### event: `ToolFinishedEvent`

Pairs with the tool.started whose call.id is tool_use_id.

`preview` is the start of the result, at most PREVIEW_MAX_CHARS characters;
`truncated` says whether that is all of it.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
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
      "description": "1 for the first turn of a session",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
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

### `turn.finished`

#### event: `TurnFinishedEvent`

The LLM gave its final answer after `steps` calls. usage sums the turn's replies.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `turn` | `integer` | 是 |  | > 0 |
| `type` | `"turn.finished"` | 是 | `"turn.finished"` |  |
| `steps` | `integer` | 是 |  | > 0 |
| `usage` | `TokenUsage` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.",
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
      "description": "1 for the first turn of a session",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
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
| `type` | `"turn.failed"` | 是 | `"turn.failed"` |  |
| `error` | `string` | 是 |  |  |
| `usage` | `TokenUsage` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.",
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
      "description": "1 for the first turn of a session",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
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
| `type` | `"turn.cancelled"` | 是 | `"turn.cancelled"` |  |
| `usage` | `TokenUsage` \| `null` | 否 | `null` |  |

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "TokenUsage": {
      "additionalProperties": false,
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.",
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
      "description": "1 for the first turn of a session",
      "exclusiveMinimum": 0,
      "title": "Turn",
      "type": "integer"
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

### `Event` 聯合的 JSON Schema

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "JsonValue": {},
    "LLMRepliedEvent": {
      "additionalProperties": false,
      "description": "The LLM answered. `text` joins the reply's text blocks; `tool_uses` are its calls.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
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
          "description": "1 for the first turn of a session",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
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
      "description": "Tokens a completion cost, as the provider reported them. null: not reported, not 0.",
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
          "description": "1 for the first turn of a session",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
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
    "ToolStartedEvent": {
      "additionalProperties": false,
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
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
          "description": "1 for the first turn of a session",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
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
          "description": "1 for the first turn of a session",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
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
          "description": "1 for the first turn of a session",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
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
    "TurnStartedEvent": {
      "additionalProperties": false,
      "description": "The user's text is in the history.",
      "properties": {
        "turn": {
          "description": "1 for the first turn of a session",
          "exclusiveMinimum": 0,
          "title": "Turn",
          "type": "integer"
        },
        "type": {
          "const": "turn.started",
          "default": "turn.started",
          "title": "Type",
          "type": "string"
        },
        "text": {
          "title": "Text",
          "type": "string"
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
      "llm.replied": "#/$defs/LLMRepliedEvent",
      "llm.requested": "#/$defs/LLMRequestedEvent",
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
      "$ref": "#/$defs/ToolFinishedEvent"
    },
    {
      "$ref": "#/$defs/TurnFinishedEvent"
    },
    {
      "$ref": "#/$defs/TurnFailedEvent"
    },
    {
      "$ref": "#/$defs/TurnCancelledEvent"
    }
  ]
}
```

</details>
