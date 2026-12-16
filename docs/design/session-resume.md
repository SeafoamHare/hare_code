# 從 session 檔恢復 session

狀態：已實作（S4，分支 `S4`）。實作時改變或補充的決定，記在 [12. 實作時的決定](#12-實作時的決定)。用法見 [RUNBOOK](../RUNBOOK.md#接著上次的對話)。

前提：一個 session 的對話歷史是 `AgentRunner` 裡的 `list[Message]`（`agent/runner.py`），只在記憶體裡。
每一輪 `run_turn` 把使用者的文字、模型的回覆、工具的結果 append 進去，下一次呼叫 LLM 時整份送出（`agent/loop.py`）。
同時 `JsonlRecorder` 把每個事件寫進 session 檔（`$HARE_SESSION_DIR/<時間>-<session_id>.jsonl`），給 `hare replay` 用（`agent/recorder.py`）。

對應程式碼：新增 `agent/resume.py`（從紀錄重建歷史）；修改 `agent/events.py`（`session.started`、`session.resumed`）、
`agent/runner.py`（從重建的狀態開始）、`agent/recorder.py`（檔案鎖）、`agent_setup.py`、`core/sessions.py`（`session.resume`）、
`core/wire.py`、`core/trace.py`、`protocol/commands.py`、`protocol/events.py`、`protocol/envelope.py`、`protocol/trace.py`、
`cli/commands/chat.py`、`cli/remote.py`、`cli/render.py`、`cli/main.py`、`tui/controller.py`。

## 0. 為什麼需要

| 情況 | 現在的結果 |
|---|---|
| hare-core 重啟（更新程式、機器重開） | 所有 session 的歷史都不見了，只剩 session 檔可以 `hare replay` |
| session 沒人用超過 `session_idle_hours` 被自動關閉 | 同上 |
| `hare chat --local` 結束後想接著問 | 只能開新的 session，從頭說明 |
| hare-core 當掉（`kill -9`、OOM） | 同上，而且最後一個 turn 在 session 檔裡沒有結尾 |

目標：

1. 已關閉的 session 可以接著對話：模型看到的歷史和關閉前完全一樣。
2. 當機留下來的 session 檔也能恢復；沒結束的 turn 以「被中斷」收尾，歷史仍然可以送給 LLM。
3. `hare chat --local` 和 hare-core 都能恢復，做法相同。
4. 恢復後，session 檔仍然是這個 session 從頭到尾的完整紀錄，`hare replay` 照樣能看。

## 1. 原則

- **session 檔是唯一的事實來源。** 不另外記錄歷史；歷史是 session 檔事件的累積結果。
- **重建規則和 loop 的規則是同一套。** 補上的工具結果用 loop 的常數（`INTERRUPTED`、`NOT_STARTED`、`CUT_OFF`），
  並且由測試保證：同一次執行，`rebuild_history(錄下的紀錄) == runner.history`。
- **恢復的是對話，不是授權。** `allow_session` 那種「這個 session 不再問」的同意，恢復後要重新問（見 5.6）。
- **hare-core 只從自己的 `session_dir` 恢復。** client 指定 session id，不能指定路徑。

## 2. 選擇：從 session 檔重建，不另開歷史檔

| | 從 session 檔重建 | 另開一個歷史檔（每次歷史改變寫一行） |
|---|---|---|
| 事實來源 | 一個 | 兩個，當機時可能一個寫進去、另一個沒有，恢復時要先決定信哪個 |
| 寫入保護（逐行 flush、只追加、0600、略過寫到一半的最後一行） | 已經有 | 要再做一次 |
| 敏感資料（`cat .env` 的輸出） | 存一份 | 存兩份，權限、清理、設定（`HARE_SESSION_DIR`）都多一份 |
| `_add_user_text` 把文字併進上一則 user 訊息 | `turn.started` 套同一條規則 | 歷史檔要能表示「改寫最後一則」，不只是追加 |
| 當機時沒結尾的 turn | 照取消的規則補上結果 | 同樣要補，規則一樣 |
| 代價 | 重建邏輯可能和 loop 不一致 → 用對照測試擋（見 10） | 歷史檔的格式也要維持相容，問題沒有少 |

session 檔已經幾乎包含歷史的全部內容。recorder 記的是完整的 `Record`，不是送給 client 時截短的 wire 事件：

| 歷史的變化 | session 檔裡的來源 |
|---|---|
| 使用者文字 | `turn.started.text` |
| assistant 回覆 | `llm.replied.message`（完整的 `Message`，tool_use id 已經過 `with_unique_ids`） |
| 工具結果 | `tool.finished.result`（包含 `REPEATED_HINT`、`REPEATED_STOP` 附註，和進歷史的內容相同） |
| 被拒絕的回覆（重複的 tool_use id） | 沒有 `llm.replied`，也不在歷史裡，兩邊一致 |

只有兩種結果是 loop 自己補上、沒有對應事件的，但都能從紀錄推出來：

| 結果 | loop 何時補 | 怎麼推出來 |
|---|---|---|
| `CUT_OFF` | `llm.replied` 的 `stop_reason` 是 `max_tokens`，而且有 tool_use | 同一個條件，每個 tool_use 都回 `CUT_OFF` |
| `NOT_STARTED` | 取消時，正在跑的工具後面那些 | 沒有 `tool.started` 的呼叫 |

## 3. 重建規則

`agent/resume.py` 的 `rebuild_history(records) -> list[Message]` 依序處理每一筆紀錄：

| 紀錄 | 對歷史做什麼 |
|---|---|
| `turn.started` | 先結算待回覆的工具（下面）；最後一則是 user 訊息就把文字併進去，否則 append 一則新的 user 訊息 |
| `llm.requested` | 先結算待回覆的工具 |
| `llm.replied` | append 回覆。`stop_reason` 是 `max_tokens` 而且有 tool_use 時，緊接著 append 一則全部是 `CUT_OFF` 的 user 訊息 |
| `tool.started` | 記下這個呼叫開始過 |
| `tool.finished` | 記下這個呼叫的結果 |
| `approval.*` | 不影響歷史 |
| `turn.finished`、`turn.failed`、`turn.cancelled` | 先結算待回覆的工具 |
| 檔案結尾 | 先結算待回覆的工具 |

**結算待回覆的工具**：最後一則是有 tool_use、而且還沒被回覆的 assistant 訊息時，append 一則 user 訊息，
依 tool_use 的順序放結果：有 `tool.finished` 的用它的結果；沒有的，開始過（有 `tool.started`）的回 `INTERRUPTED`，沒開始過的回 `NOT_STARTED`。

這和 loop 的行為一致：取消只會發生在 `tools.run` 的 await 裡，也就是 `tool.started` 之後，所以 loop 補上 `INTERRUPTED` 的
正是唯一開始過卻沒結果的那個呼叫（loop 也會替它發 `tool.finished`）；之後的呼叫都沒開始過，loop 補 `NOT_STARTED`。
當機時同樣的規則也適用：跑到一半的工具有 `tool.started`、沒有 `tool.finished`，回 `INTERRUPTED`（「可能做了一部分」，這正是實情）。

turn 編號不用另外記：恢復時從 `turn.started` 事件數出來，`AgentRunner` 由它往下編，交給 `run_turn`（原本由 loop 數歷史裡的 text block，壓縮後就不準了，見 [compaction 7](compaction.md#7-事件與恢復)）。

## 4. session 檔要補的紀錄

### 4.1 `session.started`

現在的 session 檔裡沒有 session 的設定，恢復時不知道該用哪個 workspace、哪些工具。每個新的 session 檔第一筆紀錄改成：

```json
{"seq":1,"at":"...","event":{"type":"session.started","session_id":"s-1a2b3c4d","workspace":"/work",
 "llm":"nim","model":"z-ai/glm-5.3-flash","bash":"ask","write":"ask","max_steps":20,"task_list":"20261216-101530-s-1a2b3c4d"}}
```

- `session_id`：hare-core 的 id；`hare chat --local` 是 `local-<pid>`，和 bash 的 label 相同。
- `model`：實際用的模型（`config.nim_model` 已經代入），不是 null；`echo` 時是 null。
- `task_list`：task 目錄的名字；沒有 task 列表（`HARE_TASK_DIR` 關閉）時是 null。直接記下來，不從檔名推。
- **不記 system prompt 的全文**：它由 `system_prompt(tasks=, bash=, write=)` 產生，恢復時用當時的程式重新產生。
  程式更新後恢復的 session 會拿到新版的 prompt，這是想要的結果。
- 不屬於任何 turn，所以不繼承 `_Event` 的 `turn` 欄位；另外一個 base。

### 4.2 `session.resumed`

每次恢復時寫一筆，欄位和 `session.started` 相同，是這次恢復後實際用的設定（見 5.5 的覆寫）。
`hare replay` 看到它會印一條分隔線 `── resumed 2026-12-16 10:02 ──`，看得出中間停過。

### 4.3 兩筆都送到 client

`core/wire.py` 對每種 agent 事件都要有對應（`assert_never`），所以 `protocol/events.py` 也加上 `session.started`、`session.resumed`。
`TerminalRenderer` 對 `session.started` 不印東西，對 `session.resumed` 印上面的分隔線。只新增事件種類，不改既有欄位。

### 4.4 檔名和 task 目錄用同一個名字

現在 hare-core 的 `_recorder` 和 `task_store` 各自呼叫一次 `datetime.now()`（`core/sessions.py`），`hare chat --local` 也一樣
（`cli/commands/chat.py`），跨過整秒時兩個名字會差一秒。改成先算一次 `<時間>-<id>`，session 檔和 task 目錄都用它。
有了 `task_list` 欄位，恢復不依賴這一點，但兩者對得上比較好找。

## 5. 恢復流程

### 5.1 步驟

1. **鎖住檔案**：開檔後立刻 `fcntl.flock(LOCK_EX | LOCK_NB)`，拿不到就失敗（見 5.2）。
2. **讀紀錄**：`read_records`。第一筆不是 `session.started`（這個功能之前的檔案）就拒絕恢復；這種檔案仍然可以 `hare replay`。
3. **重建**：`restore(records)` 回傳 `Restored(history, settings, last_seq, turns, open_turn, tail)`：
   重建的歷史、最後一筆 `session.started` 或 `session.resumed` 的設定、最後的 `seq`、turn 數、
   沒有結尾的 turn（如果有）、最後 `REPLAY_BUFFER_EVENTS` 筆紀錄。
4. **建 session**：和新建時相同（`agent_setup`），只是設定來自 `Restored`，再套用使用者這次明確給的覆寫。
   `AgentRunner` 接收 `Restored`：歷史從它開始、`EventBus` 的 `seq` 從 `last_seq` 接下去、回放緩衝區先放進 `tail`。
5. **收尾沒結束的 turn**（見 5.3），然後發 `session.resumed`。
6. 之後和一般的 session 一樣。recorder 本來就是追加模式，新紀錄接在同一個檔案後面。

### 5.2 檔案鎖

recorder 對每個 session 檔都持有獨占鎖，直到 `close()`，新建的 session 也一樣。這樣可以擋住：

- 兩個 hare-core（不同 port）恢復同一個 session；
- `hare chat --local --resume` 恢復 hare-core 還開著的 session；
- 同一個 hare-core 裡恢復一個還開著的 session（registry 會先查 id，鎖是第二道防線）。

拿不到鎖時，hare-core 回 `SESSION_OPEN`（新的錯誤碼，`data` 帶 `session_id`），`hare chat --local` 印
`hare: <file> is in use by another hare process` 並以 2 結束。`flock` 是 advisory 的，只管得住 hare 自己的程式，這樣就夠了。

### 5.3 沒結束的 turn

正常關閉（`aclose`、SIGTERM、`session.close`、閒置關閉）都會先取消 turn，所以檔案裡每個 `turn.started` 都有結尾。
只有當機會留下沒結尾的 turn。恢復時替它補上**取消時會發的事件**，再加上結尾：

1. 開始過卻沒有 `tool.finished` 的呼叫：發 `tool.finished`，結果是 `INTERRUPTED`，`duration_ms` 是 0。
2. 發 `turn.failed`，`error` 是 `the process ended before this turn did`，`usage` 是這個 turn 所有 `llm.replied` 的 usage 加總。

這樣「每個 `turn.started` 都恰好有一個結尾」這個事實對 `hare replay`、TUI、hare-core 的摘要都繼續成立。
補上的事件不改變重建的結果：`rebuild_history(補之前) == rebuild_history(補之後)`，測試會驗證這一點。
用 `turn.failed` 而不用 `turn.cancelled`，因為沒有人按停止。

### 5.4 hare-core 的摘要

`_Session.observe` 用全部的紀錄跑一遍，恢復 `turns`、`last_outcome`、`usage`，過程中不發 overview 事件；
最後發一次 `session.created`。從 overview 的角度看，這是一個新出現的 session。

### 5.5 設定與覆寫

| 設定 | 恢復時 | 可以覆寫嗎 |
|---|---|---|
| workspace | 用紀錄的 | 不行：歷史裡的路徑都相對於它。client 的 cwd 不影響 |
| `session_id` | 用紀錄的 | 不行：session 檔名、task 目錄、trace 都靠它對應 |
| llm、model | 用紀錄的 | 可以（`--llm`、`--model`）：換模型繼續同一段對話是合理的用法 |
| bash、write | 用紀錄的，**不是** `HARE_BASH`、`HARE_WRITE` 的目前值 | 可以（`--bash`、`--write`） |
| max_steps | 用紀錄的 | 可以（`--max-steps`） |
| 錄不錄 | 一定錄（寫進原本的檔案） | `--resume` 加 `--no-record` 或 `--record` 是錯誤 |

所以 client 送 `session.resume` 時，**只有使用者明確給了旗標才帶那個欄位**，其他留 null。
這和 `session.create` 的「null 表示 hare-core 的預設」不同，`protocol/commands.py` 的欄位說明要寫清楚。

### 5.6 不恢復的東西

| 東西 | 為什麼 |
|---|---|
| `allow_session` 的同意（`ToolRegistry._allowed`） | 同意是當時、在當時的 workspace 狀態下給的；恢復可能是幾天後。重新問一次的代價很小。它不在歷史裡，模型看到的內容不受影響 |
| 等待中的核准 | 程式結束時等待就已經結束了；那個呼叫依 5.3 收成 `INTERRUPTED` |
| shell 的狀態 | bash 每次呼叫本來就是新的 shell（`BASH_PROMPT`），沒有東西要恢復 |
| task 列表 | 不用恢復：它本來就在磁碟上（`task_list`），恢復後工具直接讀同一個目錄 |

## 6. 入口

| 指令 | 做法 |
|---|---|
| `hare chat --local --resume [FILE]` | 恢復 FILE；沒給就用 `HARE_SESSION_DIR` 裡最新、而且沒被別的 hare 行程鎖住的檔案 |
| `hare chat --resume [SESSION_ID]` | 送 `session.resume`；沒給 id 就由 hare-core 選它 `session_dir` 裡最新、而且沒開著的 session（自己開著的，或被別的 hare 行程鎖住的，都跳過） |
| `hare tui` 的 `/resume [SESSION_ID]` | 同上，恢復後自動 `/watch` 過去 |

`session.resume` 的參數：`session_id`（可以是 null）和 5.5 的覆寫欄位；回傳和 `session.create` 相同的 `SessionCreatedResult`。
hare-core 在 `session_dir` 找 `*-<session_id>.jsonl`，要剛好一個。**不接受路徑**：否則任何能連上 hare-core 的 client
都能讓它讀任意檔案，或塞一個偽造的歷史給模型。

恢復後 `hare chat` 印 `hare: resumed s-1a2b3c4d (12 turns, workspace /work)`，不重印舊的對話（要看就 `hare replay`）。
TUI 因為回放緩衝區已經放了 `tail`，`/watch` 的 `since_seq=0` 會自然地顯示最近的對話。

## 7. 錯誤

| 情況 | hare-core | `hare chat --local` |
|---|---|---|
| 找不到這個 session | `SESSION_NOT_FOUND` | `no such session file`，結束碼 2 |
| 這個 session 正開著、或檔案被鎖住 | `SESSION_OPEN`，`data.session_id` | `in use by another hare process`，結束碼 2 |
| 第一筆不是 `session.started` | `INVALID_PARAMS`，`recorded before resume existed` | 同樣的訊息，結束碼 2 |
| 檔案中間壞掉（`RecordFileError`） | `INVALID_PARAMS`，帶行號 | 同樣的訊息，結束碼 2 |
| 最後一行寫到一半 | 照 `read_records` 略過，恢復繼續 | 同左 |
| workspace 已經不存在 | `INVALID_PARAMS`（和 `session.create` 相同） | 結束碼 2 |
| 紀錄的 llm 需要 API key 但現在沒設 | `LLM_UNAVAILABLE` | 結束碼 2 |
| 重建出來的歷史不合法（`validate_history` 失敗） | `INVALID_PARAMS`，帶原因 | 同樣的訊息，結束碼 2 |

最後一項理論上不會發生：它代表重建規則和 loop 不一致，或檔案被手動改過。檢查方式是在重建的歷史後面接一個假的 user 文字再 `validate_history`
（歷史可能以 assistant 結尾，而 `validate_history` 要求以 user 結尾）。

## 8. 不涵蓋的部分

- **上下文長度**：恢復讓長對話更常見，但歷史仍然只增不減。之後做壓縮或摘要時，在 session 檔加一個 `history.compacted` 事件，
  內容是壓縮後的歷史；重建規則遇到它就整個換掉。仍然是同一個檔案。設計見 [compaction](compaction.md)：事件只帶摘要和保留的起點，不帶整份歷史。
- **workspace 在關閉期間被改過**：模型記得的檔案內容可能過時。`write_file` 寫之前本來就會比對檔案內容，不會蓋掉別人的修改；
  其他情況由模型自己重新讀。之後如果需要，可以在恢復後的第一輪附一段說明，但它必須也是一筆事件，否則重建會對不上。
- **列出可恢復的 session**：先用 `ls $HARE_SESSION_DIR` 或 `hare replay`；之後可以加 `hare sessions`。
- **`hare chat` 在 hare-core 恢復一個由別人開著的 session**：回 `SESSION_OPEN`，請使用者用 `hare tui` 的 `/watch`。
- **舊的 session 檔**：沒有 `session.started` 就不能恢復，見 5.1。

## 9. 考慮過但沒採用

| 做法 | 為什麼沒採用 |
|---|---|
| 另開一個歷史檔 | 見 2 |
| 讓 loop 替 `CUT_OFF`、`NOT_STARTED` 也發 `tool.finished` | 重建就不用推了，但 `tool.finished` 的意思是「配對某個 `tool.started`」（`events.py`），沒開始的呼叫沒有 `tool.started`；顯示端和 TUI 都得改。推導只有兩條規則，用常數和對照測試就能保證一致 |
| 讓 loop 自己用重建規則維護歷史（歷史 = 事件的累積） | loop 的每個分支都要改寫，風險比這個功能本身大 |
| 在 `session.started` 存 system prompt 全文 | 程式更新後還用舊的 prompt；而且 prompt 本來就能從設定重新產生 |
| 恢復時給新的 `session_id` | session 檔名、task 目錄、trace 會對不起來；同一個 id 也讓「它是不是正開著」可以直接查 |
| `session.resume` 接受檔案路徑 | 見 6 |
| 恢復 `allow_session` | 見 5.6 |
| 舊檔案用目前的旗標和 cwd 當設定來恢復 | 猜錯 workspace 時，歷史裡的路徑全部指錯地方；專案還早，舊檔案用 `hare replay` 看就夠了 |

## 10. 測試

| 層級 | 檔案 | 驗證什麼 |
|---|---|---|
| 重建 | `tests/unit/agent/test_resume.py`（新） | 3 的每一條規則：文字併進上一則 user 訊息、`CUT_OFF`、`INTERRUPTED` 和 `NOT_STARTED`、拒絕的回覆不進歷史、檔案結尾的結算 |
| 對照 | 同上 | 用假的 LLM 和工具實際跑 `AgentRunner`，錄下紀錄，檢查 `rebuild_history(紀錄) == runner.history`。情境：正常結束、多步工具、取消（工具執行中、等待核准中）、`max_tokens` 有工具和沒工具、同一個錯誤重複三次、超過 `max_steps`、LLM 出錯、重複的 tool_use id、上一輪停在 user 訊息後的下一輪 |
| 收尾 | 同上 | 把對照情境的紀錄從每一筆的位置截斷（模擬當機），重建結果都通過 `validate_history`（接一個 user 文字後）；補上 5.3 的事件前後重建結果相同；補上後每個 `turn.started` 都有一個結尾 |
| runner | `tests/unit/agent/test_resume.py` | 從 `Restored` 開始：`seq` 接續、回放緩衝區有 `tail`、下一輪的 turn 編號接續、LLM 收到的歷史就是重建的歷史 |
| recorder | `tests/unit/agent/test_recorder.py` | 第二個 recorder 打不開同一個檔案；`close()` 後可以 |
| hare-core | `tests/unit/core/test_sessions.py`、`tests/integration/core/test_bash.py` | `session.resume`：設定和覆寫、摘要的 turns、usage 和當機留下的那一輪、`SESSION_OPEN`、找不到、舊檔案、不接受路徑；`allow_session` 恢復後要再問 |
| CLI | `tests/unit/cli/test_chat.py`、`tests/unit/cli/test_render.py`、`tests/integration/test_chat_remote.py` | `--resume` 和 `--record`、`--no-record` 互斥；沒給值時選最新的；`session.resumed` 的分隔線；經過 hare-core 的恢復和它拒絕時的訊息 |
| TUI | `tests/integration/test_tui_controller.py` | `/resume ID`、不給 ID、ID 是開著的 session、hare-core 拒絕 |
| e2e | `tests/e2e/test_resume.py`（新） | 在 turn 跑到一半時 `kill -9` hare-core，重新啟動後 `hare chat --resume`，下一輪正常；`hare replay` 看得到完整的檔案和分隔線 |

## 11. 實作步驟

每一步一個 commit，每一步結束時所有測試都是綠的。

1. **檔名和檔案鎖。** session 檔和 task 目錄共用一個名字（4.4）；recorder 持有獨占鎖（5.2）。
2. **`session.started`。** agent、wire 兩邊的事件和 renderer；hare-core 和 `hare chat --local` 建 session 時寫第一筆。
   從這一步起錄下的檔案都可以恢復。
3. **重建（純函式）。** `agent/resume.py` 的 `rebuild_history` 和 `restore`，加上 10 的重建、對照、收尾測試。這一步還沒有任何入口。
4. **runner 從 `Restored` 開始。** `seq` 接續、預載回放緩衝區、收尾沒結束的 turn、`session.resumed` 和它的分隔線。
5. **`hare chat --local --resume`。**
6. **hare-core 的 `session.resume` 和 `hare chat --resume`。** 新的錯誤碼 `SESSION_OPEN`；更新 `docs/WIRE_PROTOCOL.md`、RUNBOOK、README。
7. **`hare tui` 的 `/resume`。** 這份文件的狀態改成已實作，補上「實作時的決定」。

## 12. 實作時的決定

| 決定 | 原因 |
|---|---|
| 分隔線是 `── resumed ──`，不帶時間 | 時間在紀錄的 `at` 裡；印出來會讓同一個檔案每次 replay 的輸出跟著時區變，測試也得把它遮掉 |
| `open_to_resume` 先鎖檔再讀，檔尾不完整的一行：不是合法紀錄就截掉（記 warning），是合法紀錄只差換行就補上換行 | 當機時最後一行可能只寫了一半；不處理的話，接著寫的紀錄會黏在半行後面，整個檔案從那裡起讀不了。先鎖再讀，讀的內容才不會被另一個行程改掉 |
| `--llm` 沒有預設值，`hare chat` 自己補 `echo` | 有預設值就分不出「沒給」和「給了 echo」，恢復時就不知道要不要覆寫紀錄的 LLM |
| `chat._make_llm(choice, model, config)` 收設定值而不是 `args` | 恢復時 LLM 和模型來自 `resumed_settings`，不是命令列；測試也照舊 monkeypatch 這一個函式 |
| trace 從 `since_seq=0`（新建）或 `restored.last_seq`（恢復）訂閱 | 第一筆 `session.started`（或收尾事件和 `session.resumed`）在建 runner 時就發出，晚一步訂閱就漏掉；從檔案最後一筆之後開始，trace 才不會重記前一次執行的事件 |
| `latest_session_file` 從 `replay` 搬到 `agent/recorder.py` | `hare replay` 和 `hare chat --local --resume` 都用它選最新的檔案 |
| hare-core 的摘要：`Restored` 帶著 `usage`（已結束的 turn 的加總）和 `last_outcome`；收尾事件和 `session.resumed` 由 `_Session.observe` 照常計入，送 `session.created` 之前做完 | 和新建的 session 用同一套計算；當機留下的那一輪算成 `failed`，它已回覆的用量也算進去 |
| hare-core 沒給 `session_id` 時，只從檔名是 `<日期>-<時間>-s-<id>.jsonl` 的檔案挑 | `hare chat --local` 的檔案（`-local-<pid>`）在同一個目錄，但不是 hare-core 的 session，用 `--local --resume` 接。id 必須符合 `s-` 加英數字，不會變成 glob 或路徑 |
| `hare tui` 的 `/resume` 恢復的 session 算這個 TUI 建立的 | 和 `/new` 一樣，離開時關閉；ID 是開著的 session 時不呼叫 hare-core，直接 `/watch` 它 |
| 不給 id（`--local` 不給 FILE）時，被別的 hare 行程鎖住的檔案跳過，改試下一個；全部都被鎖住時，hare-core 回 `SESSION_NOT_FOUND`，`hare chat --local` 印 `every session in ... is in use by another hare process` | 「開著」不只是這個 hare-core 自己的 session：共用 `session_dir` 的另一個 hare-core、或 `hare chat --local` 也可能正在寫。只看自己的 `_sessions` 時，最新的檔案被別人鎖住，就再也恢復不了較舊的 session。指定 id 時仍然回 `SESSION_OPEN`，因為使用者要的正是那一個 |
| TUI 顯示 hare-core 的拒絕時，附上 `data.error` | `INVALID_PARAMS` 的 message 只有 `Invalid params`，原因（例如檔案太舊）在 `data` 裡 |
