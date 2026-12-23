"""Generate docs/WIRE_PROTOCOL.md from the protocol models' JSON Schema.

    uv run python scripts/gen_protocol_doc.py           # rewrite the file
    uv run python scripts/gen_protocol_doc.py --check   # exit 1 if the file is stale

The models in hare_code.protocol are the source of truth; the document is a rendering of
them. `--check` runs in `make verify`, so changing a model without regenerating fails.
"""

import argparse
import difflib
import json
import sys
import typing
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from hare_code.protocol import envelope
from hare_code.protocol.commands import METHODS, PLANNED_METHODS
from hare_code.protocol.common import SessionSummary, TokenUsage
from hare_code.protocol.envelope import (
    ErrorObject,
    JsonRpcError,
    JsonRpcNotification,
    JsonRpcRequest,
    JsonRpcSuccess,
)
from hare_code.protocol.events import (
    EVENT_METHOD,
    Event,
    EventNotification,
    EventParams,
    ToolCall,
    event_adapter,
)
from hare_code.protocol.transport import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_WS_PORT,
    MAX_LINE_BYTES,
)

ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = ROOT / "docs" / "WIRE_PROTOCOL.md"

type Schema = dict[str, Any]

# (constant name in envelope.py, when the agent answers with it)
ERROR_CODES = [
    ("PARSE_ERROR", "這一行不是合法的 JSON；`id` 一律為 `null`"),
    ("INVALID_REQUEST", "是 JSON，但不符合 `JsonRpcRequest` 的形狀"),
    ("METHOD_NOT_FOUND", "`method` 沒有註冊；`data.method` 是收到的名稱"),
    ("INVALID_PARAMS", "`params` 不符合該方法的 params 模型；`data` 列出出錯的欄位"),
    ("INTERNAL_ERROR", "handler 內部失敗；細節只寫進 agent 的 log"),
    ("SESSION_NOT_FOUND", "`session_id` 不存在、已經關閉，或是別人的"),
    ("TURN_IN_PROGRESS", "這個 session 已經有 turn 在執行，或正在壓縮（`session.compact`）"),
    ("LLM_UNAVAILABLE", "選了 `nim`，但 agent 沒有 `NVIDIA_API_KEY`"),
    (
        "SESSION_OPEN",
        "`session.resume` 的 session 還開著，或另一個 hare 行程正在寫它的 session 檔；`data.session_id`",
    ),
    (
        "CANNOT_COMPACT",
        "`session.compact`：還沒有可以摘要的 turn（最後一個 turn 一定保留），或壓縮關掉了"
        "（`HARE_CONTEXT_TOKENS=0`）",
    ),
    (
        "CLONE_FAILED",
        "`session.create` 的 `repo` clone 不下來；`data.reason` 是 `not_found`、`ref_not_found`、"
        "`unreachable`、`timeout`、`no_space` 或 `failed`，`data.repo` 是網址。什麼都不留下，"
        "沒有 clone 也沒有 session 檔。`repo` 本身不合規則（不是 `https://`、帶帳密）是 "
        "`INVALID_PARAMS`",
    ),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate docs/WIRE_PROTOCOL.md.")
    parser.add_argument(
        "--check", action="store_true", help="fail instead of writing when the file is stale"
    )
    args = parser.parse_args()

    expected = render()
    rel = DOC_PATH.relative_to(ROOT)
    if not args.check:
        DOC_PATH.write_text(expected, encoding="utf-8", newline="\n")
        print(f"wrote {rel}")
        return 0

    actual = DOC_PATH.read_text(encoding="utf-8") if DOC_PATH.exists() else ""
    if actual == expected:
        print(f"{rel} is up to date")
        return 0
    diff = difflib.unified_diff(
        actual.splitlines(keepends=True),
        expected.splitlines(keepends=True),
        fromfile=f"{rel} (on disk)",
        tofile=f"{rel} (from models)",
    )
    sys.stderr.writelines(diff)
    print(
        f"\n{rel} does not match the protocol models. Run `make docs` and commit the result.",
        file=sys.stderr,
    )
    return 1


def render() -> str:
    out: list[str] = [
        "<!-- 由 scripts/gen_protocol_doc.py 從 hare_code.protocol 的模型產生。",
        "     不要手動編輯：改模型後執行 `make docs`。`make verify` 會檢查這份文件是否過期。 -->",
        "",
        "# Wire Protocol",
        "",
        "client（`hare`）與 agent（`hare-core`）之間的契約。"
        "每個段落的 JSON Schema 都直接來自 pydantic 模型的 `model_json_schema()`。",
        "",
        "## 傳輸",
        "",
        "訊息可以走 TCP 或 WebSocket，兩者的內容、事件與 `seq` 完全相同，只差在怎麼分隔訊息和誰能連進來。",
        "",
        "### TCP",
        "",
        f"- 預設 `{DEFAULT_HOST}:{DEFAULT_PORT}`（`HARE_HOST` / `HARE_PORT` 或 `--host` / `--port`）。"
        "沒有驗證，所以只該聽 loopback。",
        "- 一則訊息 = 一行單行 JSON，以 `\\n` 結尾；空白行忽略；"
        f"單行上限 {_size(MAX_LINE_BYTES)}（含換行，`MAX_LINE_BYTES`），超過就斷線。",
        "",
        "### WebSocket",
        "",
        f"- agent 設了 `HARE_WS_HOST` 才聽，port 預設 `{DEFAULT_WS_PORT}`（`HARE_WS_PORT`）；"
        "client 用 `--url ws://…` 或 `--url wss://…`，和 `--host` / `--port` 擇一。",
        "- 一則 WebSocket 訊息 = TCP 的一行，不含換行；agent 送出的都是 text message。"
        f"上限同樣是 {_size(MAX_LINE_BYTES)}，超過時對方以 close code 1009 關閉連線。",
        "- **握手時驗證**，沒通過的連線不會升級，一則訊息都到不了 agent：",
        "  - 帶 `Origin` 標頭而不在 `HARE_WS_ORIGINS` 裡：HTTP 403。先檢查這一項，"
        "網頁因此連 token 對不對都問不出來。命令列 client 不送 `Origin`。",
        "  - agent 設了 `HARE_TOKENS_FILE` 時，沒有 `Authorization: Bearer <token>` 或 token 不對："
        "HTTP 401，附 `WWW-Authenticate: Bearer`。token 只放在這個標頭，不放在 URL；"
        "client 從 `HARE_TOKEN` 或 `--token-file` 讀取。",
        "  - `HARE_WS_HOST` 不是 loopback 卻沒有 token 雜湊時，agent 拒絕啟動。",
        "- client 的 `ws://`（明文）只能連 loopback；`wss://` 一律驗證憑證，"
        "用系統與 `certifi` 的 CA，或 `--ca-file` 指定的 CA，沒有跳過驗證的選項。",
        "- 雙方每 20 秒送一次 WebSocket ping，讓連線撐過代理的閒置逾時（例如 Envoy 的 300 秒）。",
        "- 經 WebSocket 的連線是**遠端連線**，能要求的比 TCP 少：`session.create` 不接受 `workspace`，"
        "只能用 `repo`；`bash`、`write` 不超過 agent 的 `HARE_REMOTE_BASH_MAX`、`HARE_REMOTE_WRITE_MAX`；"
        "`session.resume` 一樣受限（見各方法的說明）。",
        "- 帶 token 的連線只碰得到**同一個擁有者**的 session：雜湊檔的一行是 `<雜湊> <名字>`，"
        "名字就是擁有者。別人的 session 一律回 `SESSION_NOT_FOUND`，總覽裡也沒有；總覽的 `seq` "
        "每個擁有者各自編號（[ADR 0014](adr/0014-sessions-have-an-owner.md)）。TCP 不受這個限制。",
        "",
        "### 兩者共通",
        "",
        "- 連線的第一則訊息必須是 JSON 物件（以 `{` 開頭），否則 agent 回一個錯誤就斷線，"
        "後面的內容都不執行。這是為了擋下網頁透過瀏覽器送來的 HTTP 請求。",
        "- 同一條連線上的請求依序處理，回應順序與請求相同。例外是 `turn.start`：帶有專案的 `skill` "
        "時可能要等沙箱啟動，後面的請求（例如 `turn.cancel`）不等它，所以要用 `id` 對應回應。",
        "- agent 隨時可能在回應之間送出事件（見「事件」），client 要依每一則訊息的形狀分辨兩者。",
        "- 設計理由：[ADR 0001](adr/0001-use-json-rpc-2.md)、[ADR 0002](adr/0002-tcp-ndjson-transport.md)、"
        "[ADR 0008](adr/0008-websocket-and-token-auth.md)、"
        "[ADR 0010](adr/0010-remote-connections-have-a-permission-cap.md)。",
        "",
        "## 信封（JSON-RPC 2.0）",
        "",
        "client 送出 `JsonRpcRequest`；agent 對每一個請求回一行 `JsonRpcSuccess` 或 `JsonRpcError`，"
        "`id` 與請求相同。",
        "",
        "沒有 `id` 的 `JsonRpcNotification` 是通知：agent 照常執行，但依規格不回任何東西，"
        "連錯誤也不回，失敗只記在 agent 的 log。沒有 `id` 但格式不合法的訊息仍回 `INVALID_REQUEST`。",
        "",
    ]
    for model in (JsonRpcRequest, JsonRpcNotification, JsonRpcSuccess, JsonRpcError, ErrorObject):
        out += _model_section(model, level=3)

    out += [
        "## 錯誤碼",
        "",
        "| code | 名稱 | 何時 |",
        "|---|---|---|",
    ]
    for name, when in ERROR_CODES:
        out.append(f"| `{getattr(envelope, name)}` | `{name}` | {when} |")
    out.append("")

    out += [
        "## 方法",
        "",
        "`params` 放在請求信封的 `params`，`result` 放在成功回應的 `result`。",
        "",
    ]
    out += _method_sections(METHODS)

    if PLANNED_METHODS:
        out += [
            "## 預留方法（尚未提供）",
            "",
            "格式已經固定，但 agent 還沒有提供：呼叫會得到 `METHOD_NOT_FOUND`。",
            "",
        ]
        out += _method_sections(PLANNED_METHODS)

    out += [
        "## 事件",
        "",
        "agent 主動推給 client 的訊息。每個事件是一則 JSON-RPC notification："
        f'`method` 固定為 `"{EVENT_METHOD}"`，沒有 `id`，client 不回應。',
        "",
        "client 讀到的每一行，有 `id` 的是回應，`method` 為 "
        f'`"{EVENT_METHOD}"` 而沒有 `id` 的是事件（`parse_server_line`）。',
        "",
    ]
    # Their schemas would each repeat the whole Event union, which is listed once below.
    out += _model_section(EventNotification, level=3, required_extra={"method"}, with_schema=False)
    out += _model_section(EventParams, level=3, with_schema=False)
    out += [
        "`params.event` 以 `type` 欄位區分（discriminated union），來自兩種事件流：",
        "",
        "- session 的事件流（`session.subscribe`）：`turn.*`、`llm.*`、`tool.*`，"
        "一對一對應 agent 內部的事件。",
        "- daemon 的概覽事件流（`core.subscribe`）：`session.created`、`session.updated`、"
        "`session.closed`，只有 session 狀態的摘要，沒有 turn 的內容。",
        "",
    ]
    for event_model in _event_models():
        out += [f"### `{event_model.model_fields['type'].default}`", ""]
        # `type` has a default for convenience in Python, but the union cannot route without it.
        out += _model_section(event_model, level=4, label="event", required_extra={"type"})
    out += ["### `Event` 聯合的 JSON Schema", "", *_json_block(event_adapter.json_schema())]

    out += [
        "## 共用型別",
        "",
        "上面的欄位表引用到的巢狀型別。它們的 JSON Schema 已經包含在引用它們的段落裡。",
        "",
    ]
    for shared in (SessionSummary, TokenUsage, ToolCall):
        out += _model_section(shared, level=3, with_schema=False)

    return "\n".join(out).rstrip("\n") + "\n"


def _method_sections(registry: dict[str, tuple[type[BaseModel], type[BaseModel]]]) -> list[str]:
    out: list[str] = []
    for method, (params_model, result_model) in sorted(registry.items()):
        out += [f"### `{method}`", ""]
        out += _model_section(params_model, level=4, label="params")
        out += _model_section(result_model, level=4, label="result")
    return out


def _size(n: int) -> str:
    """A byte count as people read it: 65536 -> '64 KiB'."""
    for unit, factor in (("MiB", 1024 * 1024), ("KiB", 1024)):
        if n >= factor and n % factor == 0:
            return f"{n // factor} {unit}"
    return f"{n} bytes"


def _event_models() -> list[type[BaseModel]]:
    target = typing.get_args(Event.__value__)[0]  # strip Annotated[..., Field(discriminator)]
    members = typing.get_args(target) or (target,)  # a one-member union is just the class
    return list(members)


def _model_section(
    model: type[BaseModel],
    *,
    level: int,
    label: str | None = None,
    required_extra: set[str] | None = None,
    with_schema: bool = True,
) -> list[str]:
    schema = model.model_json_schema()
    heading = f"{label}: `{model.__name__}`" if label else f"`{model.__name__}`"
    out = ["#" * level + " " + heading, ""]
    if description := schema.get("description"):
        out += [description, ""]
    out += _field_table(schema, required_extra or set(), schema.get("$defs", {}))
    if with_schema:
        out += _json_block(schema)
    return out


def _field_table(schema: Schema, required_extra: set[str], defs: dict[str, Schema]) -> list[str]:
    properties: dict[str, Schema] = schema.get("properties", {})
    if not properties:
        return ["沒有欄位：送 `{}` 或省略。", ""]
    required = set(schema.get("required", [])) | required_extra
    rows = ["| 欄位 | 型別 | 必填 | 預設 | 限制 |", "|---|---|---|---|---|"]
    for name, prop in properties.items():
        default = f"`{json.dumps(prop['default'])}`" if "default" in prop else ""
        rows.append(
            f"| `{name}` | {_type_of(prop, defs)} | {'是' if name in required else '否'} "
            f"| {default} | {_constraints(prop, defs)} |"
        )
    return [*rows, ""]


def _type_of(prop: Schema, defs: dict[str, Schema]) -> str:
    if "const" in prop:
        return f"`{json.dumps(prop['const'])}`"
    if "enum" in prop:
        return " \\| ".join(f"`{json.dumps(v)}`" for v in prop["enum"])
    if "$ref" in prop:
        name = str(prop["$ref"]).rsplit("/", 1)[-1]
        target = defs.get(name, {})
        # Models and unions get their own section and are named; aliases are inlined.
        named = "properties" in target or "oneOf" in target
        return f"`{name}`" if named else _type_of(target, defs)
    if "anyOf" in prop:
        return " \\| ".join(_type_of(p, defs) for p in prop["anyOf"])
    kind = prop.get("type")
    if kind == "array":
        return f"array[{_type_of(prop['items'], defs)}]" if "items" in prop else "array"
    if kind == "object" and isinstance(prop.get("additionalProperties"), dict):
        return f"object[string → {_type_of(prop['additionalProperties'], defs)}]"
    if kind and "format" in prop:
        return f"`{kind}`（{prop['format']}）"
    return f"`{kind}`" if kind else "任意 JSON"


def _constraints(prop: Schema, defs: dict[str, Schema]) -> str:
    symbols = {
        "minimum": "≥",
        "maximum": "≤",
        "exclusiveMinimum": ">",
        "exclusiveMaximum": "<",
        "minLength": "長度 ≥",
        "maxLength": "長度 ≤",
    }
    if "$ref" in prop:  # an alias such as SessionId keeps its limits in $defs
        prop = defs.get(str(prop["$ref"]).rsplit("/", 1)[-1], {})
    # `X | None` puts the limits on the X member of anyOf.
    parts = [prop, *prop.get("anyOf", [])]
    return ", ".join(
        f"{sym} {part[key]}" for part in parts for key, sym in symbols.items() if key in part
    )


def _json_block(schema: Schema) -> list[str]:
    return [
        "<details><summary>JSON Schema</summary>",
        "",
        "```json",
        json.dumps(schema, indent=2, ensure_ascii=False),
        "```",
        "",
        "</details>",
        "",
    ]


if __name__ == "__main__":
    sys.exit(main())
