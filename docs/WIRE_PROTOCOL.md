<!-- 由 scripts/gen_protocol_doc.py 從 hare_code.protocol 的模型產生。
     不要手動編輯：改模型後執行 `make docs`。`make verify-s0` 會檢查這份文件是否過期。 -->

# Wire Protocol

client（`hare`）與 agent（`hare-core`）之間的契約。每個段落的 JSON Schema 都直接來自 pydantic 模型的 `model_json_schema()`。

## 傳輸

- TCP，預設 `127.0.0.1:7437`（`HARE_HOST` / `HARE_PORT` 或 `--host` / `--port`）。
- 一則訊息 = 一行單行 JSON，以 `\n` 結尾；空白行忽略；單行上限 64 KiB，超過就斷線。
- 同一條連線上的請求依序處理，回應順序與請求相同。
- 設計理由：[ADR 0001](adr/0001-use-json-rpc-2.md)、[ADR 0002](adr/0002-tcp-ndjson-transport.md)。

## 信封（JSON-RPC 2.0）

client 送出 `JsonRpcRequest`；agent 對每一個請求回一行 `JsonRpcSuccess` 或 `JsonRpcError`，`id` 與請求相同。

沒有 `id` 的 `JsonRpcNotification` 是通知：agent 照常執行，但依規格不回任何東西，連錯誤也不回，失敗只記在 agent 的 log。沒有 `id` 但格式不合法的訊息仍回 `INVALID_REQUEST`。

### `JsonRpcRequest`

A call that expects exactly one response carrying the same `id`.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `jsonrpc` | `"2.0"` | 否 | `"2.0"` |  |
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
      "default": "2.0",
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
| `jsonrpc` | `"2.0"` | 否 | `"2.0"` |  |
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
      "default": "2.0",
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
| `jsonrpc` | `"2.0"` | 否 | `"2.0"` |  |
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
      "default": "2.0",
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
| `jsonrpc` | `"2.0"` | 否 | `"2.0"` |  |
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
      "default": "2.0",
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

## 事件（S2 預留，目前不會送出）

agent 主動推給 client 的訊息，以 `type` 欄位區分（discriminated union）。
S2 實作串流時才會開始送出；這裡先固定格式。

### `core.started`

#### event: `CoreStartedEvent`

The agent is listening and ready for requests.

| 欄位 | 型別 | 必填 | 預設 | 限制 |
|---|---|---|---|---|
| `type` | `"core.started"` | 是 | `"core.started"` |  |
| `server_version` | `string` | 是 |  |  |
| `host` | `string` | 是 |  |  |
| `port` | `integer` | 是 |  | ≥ 0, ≤ 65535 |

<details><summary>JSON Schema</summary>

```json
{
  "additionalProperties": false,
  "description": "The agent is listening and ready for requests.",
  "properties": {
    "type": {
      "const": "core.started",
      "default": "core.started",
      "title": "Type",
      "type": "string"
    },
    "server_version": {
      "title": "Server Version",
      "type": "string"
    },
    "host": {
      "title": "Host",
      "type": "string"
    },
    "port": {
      "maximum": 65535,
      "minimum": 0,
      "title": "Port",
      "type": "integer"
    }
  },
  "required": [
    "server_version",
    "host",
    "port"
  ],
  "title": "CoreStartedEvent",
  "type": "object"
}
```

</details>

### `Event` 聯合的 JSON Schema

<details><summary>JSON Schema</summary>

```json
{
  "$defs": {
    "CoreStartedEvent": {
      "additionalProperties": false,
      "description": "The agent is listening and ready for requests.",
      "properties": {
        "type": {
          "const": "core.started",
          "default": "core.started",
          "title": "Type",
          "type": "string"
        },
        "server_version": {
          "title": "Server Version",
          "type": "string"
        },
        "host": {
          "title": "Host",
          "type": "string"
        },
        "port": {
          "maximum": 65535,
          "minimum": 0,
          "title": "Port",
          "type": "integer"
        }
      },
      "required": [
        "server_version",
        "host",
        "port"
      ],
      "title": "CoreStartedEvent",
      "type": "object"
    }
  },
  "discriminator": {
    "mapping": {
      "core.started": "#/$defs/CoreStartedEvent"
    },
    "propertyName": "type"
  },
  "oneOf": [
    {
      "$ref": "#/$defs/CoreStartedEvent"
    }
  ]
}
```

</details>
