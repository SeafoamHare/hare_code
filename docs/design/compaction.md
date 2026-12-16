# 對話紀錄的壓縮：context 接近上限時

狀態：已實作（S7，分支 `S7`）。實作時改變或補充的決定，記在 [13. 實作時的決定](#13-實作時的決定)。用法見 [RUNBOOK](../RUNBOOK.md#context-快滿時)。

前提：history 是只會變長的 `list[Message]`，每次呼叫 LLM 都整份送出（`agent/messages.py`、`agent/loop.py`）；
`AgentRunner` 擁有它（`agent/runner.py`）。session 檔記下每個事件，恢復時由 `agent/resume.py` 從事件重建 history。
system prompt（含 `HARE.md` 和記憶索引）不在 history 裡，每次另外送（[memory](memory.md)）。
每次回覆帶著 `Usage.input_tokens`：這次 LLM 讀了多少 token，快取的也算在內（`agent/llm.py`）。

對應程式碼：新增 `agent/compact.py`（`Budget`、`estimate`、`clear_old_results`、`cut_point`、`compacted`、`Compactor`）；
修改 `agent/loop.py`（每次呼叫 LLM 前交給 `Compactor`；turn 的編號改由呼叫的人給）、`agent/runner.py`（擁有 `Compactor`、`compact()`）、
`agent/events.py`（`HistoryCleared`、`HistoryCompacted`）、`agent/resume.py`、`config.py`（`context_tokens`）、`agent_setup.py`、
`protocol/commands.py`（`session.compact`）、`protocol/events.py`、`core/wire.py`、`core/sessions.py`、`core/trace.py`、
`cli/render.py`、`tui/controller.py`（`/compact`）。

這份文件實現 [session-resume 8](session-resume.md#8-不涵蓋的部分) 和 [memory 8](memory.md#8-不涵蓋的部分) 留下的「之後做壓縮」。

## 0. 為什麼需要

| 現況 | 問題 |
|---|---|
| history 只會變長，每次呼叫 LLM 都整份送出 | 一個長的 session 遲早超過模型的 context window |
| 超過時供應商回錯誤，這一輪 `turn.failed` | 下一輪的 history 更長，一樣失敗：**這個 session 從此不能用**。恢復也沒用，重建出來的是同一份 history |
| 大的工具結果（一頁 `read_file`、`bash` 的輸出）留在 history 裡 | 讀過一次的 5 萬字元，之後每一次呼叫都再送一次：貴、慢，也擠掉後面的空間 |
| 不知道還剩多少 | 使用者看不到快滿了，模型也不知道 |

目標：

1. **session 不會因為 context 滿了而死掉**：接近上限時自動騰出空間，必要時把舊的對話摘要起來。
2. **先便宜的，再貴的**：先把舊的大型工具結果清掉（不用呼叫 LLM）；不夠，才摘要（多一次 LLM 呼叫）。
3. **只動 context，不動紀錄**：session 檔照常保有每一筆原文；壓縮本身也是一筆事件，恢復時重建出壓縮後的 history。
4. **看得到**：清了什麼、摘要了什麼，三個 client 都顯示一行；使用者也可以手動 `/compact`。
5. 沒接近上限時，行為和現在完全相同。

## 1. 常見做法

| 做法 | 怎麼量 | 先做什麼 | 摘要 | 摘要之後 |
|---|---|---|---|---|
| Claude Code | 每次回覆的 token 數；剩約 13k 時觸發（第三方分析） | microcompact：清掉舊的工具結果 | 另一次呼叫，固定大綱；`/compact <重點>` 可指定保留什麼 | 重新載入 `CLAUDE.md`、記憶，重讀最近的檔案；連續失敗三次就停 |
| Anthropic API | 伺服器端，達到設定的 token 數 | context editing：清掉舊的工具結果、thinking | `compact_20260112`：回覆裡多一個 compaction block，之後的請求帶著它，它之前的內容不再送 | client 只需要把 block 傳回去 |
| Codex CLI | 預設約 context window 的 90% | — | 本地呼叫模型，或供應商的遠端 API；摘要前加上 `summary_prefix` 標記 | 有人回報在工作途中壓縮造成品質下降（openai/codex#4106） |
| LangChain `SummarizationMiddleware` | 訊息數、token 數或比例 | — | 保留最近的訊息，其餘摘要 | 移動切點，不把 AI 呼叫和它的工具結果拆開 |

共通點，也是這份設計照著做的：先清工具結果、再摘要；保留最近的原文；切點不拆開呼叫和結果；摘要要標記清楚；完整的紀錄留在別處。

## 2. 原則

- **先清，再摘要。** 清工具結果是確定的、免費的、可以預測的；摘要要多一次 LLM 呼叫，而且會遺失細節。
- **只動 context，不動紀錄。** 壓縮是一筆事件，不是改寫 session 檔。`hare replay` 照樣看得到完整的對話。
- **切在 turn 的開頭。** 不把 `tool_use` 和它的 `tool_result` 拆開；正在跑的這一輪永遠保留原文。
- **模型要知道細節沒了。** 被清掉的工具結果說出是哪個工具、原本多長、要的話再呼叫一次；摘要開頭標明它是摘要。
- **失敗不比不壓縮更糟。** 摘要失敗時，history 保持原樣，這一輪照常繼續（可能還是撞到上限），不重試。
- **不自動寫記憶。** 記憶寫入要使用者核准（[memory](memory.md)），壓縮前不自動要模型「先記下來」；摘要本身會保留使用者的糾正。

## 3. 多大算滿

### 3.1 設定

| 設定 | 預設 | 意思 |
|---|---|---|
| `HARE_CONTEXT_TOKENS` | `128000` | 模型的 context window。hare 不知道每個 NIM 模型有多大，所以由使用者說；`0`：不壓縮 |

預算從它扣掉回覆要用的空間（`HARE_NIM_MAX_TOKENS`）：

```text
usable      = context_tokens - nim_max_tokens
clear_at    = 60% of usable     先清舊的工具結果
compact_at  = 80% of usable     清了還超過，就摘要
```

`compact_at` 之上留下的 20% 給摘要呼叫本身，和這一輪接下來的工具結果。

### 3.2 估算下一次呼叫有多大

每次呼叫 LLM 之前估一次：

```text
estimate = 上一次回覆的 input_tokens + output_tokens        （供應商算的，最準）
         + 之後加進 history 的字元數 / CHARS_PER_TOKEN       （工具結果、使用者的新訊息）
```

- 沒有上一次回覆（session 的第一次呼叫、剛恢復、剛壓縮過）或供應商沒回報用量（假 LLM）時，整份 history 都用字元數估，
  再加上 system prompt 和工具規格的字元數（`base_chars`）：供應商算的數字本來就含它們。
- `CHARS_PER_TOKEN = 2`：刻意保守。英文大約 4 個字元一個 token，中文大約 1 到 1.5 個；寧可早一點清，不要撞到上限。
- 不用 tokenizer：每個模型不同，而且只是為了決定要不要清，估得保守就夠。

## 4. 第一層：清掉舊的工具結果

在呼叫 LLM 之前，`estimate >= clear_at` 時：

- 由新到舊數工具結果，**最近 `KEEP_RESULTS = 6` 個不動**；更舊、而且超過 `CLEAR_MIN_CHARS = 500` 字元的，內容換成一句話：

```text
[cleared to save context: read_file path=src/app.py returned 48213 characters. Call it again if you need it.]
```

- 說出工具和輸入（和 `hare chat` 畫面上 `-> read_file path=...` 一樣的寫法，輸入太長就截短）、原本多長，以及要的話怎麼拿回來。
- `is_error` 不變；`tool_use` 那一邊完全不動：模型知道自己呼叫過什麼。
- 不用呼叫 LLM，可以在一輪的任何一次呼叫之前做，包括只有一輪的 session。
- 清過的不再清。**模型還沒看過的結果不清**：最後一則訊息裡的結果回答的是最新的回覆，模型還沒讀到；`KEEP_RESULTS` 再小也一樣。
- 清過之後，上一次呼叫的用量扣掉它算過、現在被清掉的部分，以 `SAVED_CHARS_PER_TOKEN = 4` 個字元一個 token 扣：
  這是清掉的內容最少可能占的 token 數，估算只會偏高不會偏低。不改用字元數重估：英文的內容用 2 個字元一個 token 算，
  會高估一倍，清完之後明明夠了，還是會去摘要。

發一個 `history.cleared` 事件（[7](#7-事件與恢復)），畫面上一行：

```text
── cleared 9 old tool results (182000 characters) to save context ──
```

## 5. 第二層：摘要

清完之後 `estimate` 仍然 `>= compact_at`，而且 history 裡至少有一個**已經結束的 turn** 可以摘要時，在呼叫 LLM 之前摘要。

### 5.1 切在哪裡

```text
history:  [turn 1 ...][turn 2 ...] ... [turn k ...][turn k+1 ...][這一輪 ...]
           \______________ 摘要 _______________/  \_____ 原文保留 _____/
```

- 保留最近 `KEEP_TURNS = 2` 個 turn 的原文（包括正在跑的這一輪）；之前的全部摘要。只有兩個 turn 時，只保留正在跑的這一輪。
- 切點一定在某個 turn 的使用者文字之前。上一輪沒有正常結束時（失敗、取消），新的文字會和它的工具結果併在同一則 user 訊息裡
  （`add_user_text`）；切在那裡時，那些 `tool_result` 的 `tool_use` 在被摘要的那一邊，所以**從保留的那則訊息裡拿掉**，
  否則 history 不合法。它們的內容反正已經是摘要的一部分。
- 只有一輪（這一輪本身就很大）時沒有可以摘要的：只能靠第一層，而且這時第一層更積極（`KEEP_RESULTS_ALONE = 2`）。還是不夠，
  就照現在一樣讓供應商回錯誤、這一輪失敗；log 一筆 warning：「this turn alone nearly fills the context」。

### 5.2 摘要的呼叫

另一次 LLM 呼叫，用同一個 LLM，不帶工具：

- system：`SUMMARY_PROMPT`（下面）。
- 一則 user 訊息：被摘要的部分寫成文字稿。工具結果已經被第一層清過的就是那一句話，沒清過的最多留 2000 字元。
  文字稿超過 `usable` 的一半時，從**最舊的**開始丟，前面標明「更早的部分已省略」：最近的事比較重要。
- 前一次的摘要（如果有）就在被摘要的部分最前面，所以摘要會**累積**：第二次摘要包含第一次的內容。
- 手動 `/compact <重點>` 給的重點，加在 user 訊息最後：`Keep in particular: <重點>`。

```text
Summarize the conversation below for yourself, so you can go on with the work without it.
Write in the language the user writes in. Use these headings, and leave out one with nothing under it:

## Goal          what the user wants, in their words where possible
## Decisions     what was decided, and why
## Corrections   what the user corrected or asked you to do differently
## Files         files read, written or discussed, and what matters about each
## State         where the work is now; what was last done
## Next          what is left to do, in order

Keep names, paths, commands and numbers exact. Do not invent anything that is not below.
The task list, if there is one, is kept apart: say "see task_list" instead of copying it.
```

### 5.3 換上摘要

```text
新的 history = [user: SUMMARY_MARK + 摘要 + 保留的第一則 user 訊息的內容]
             + 保留的其餘訊息
```

- 摘要和保留的第一則 user 訊息**併成一則**：history 必須以 user 開頭、角色交替，兩則 user 不能相鄰。
- `SUMMARY_MARK`：`[Summary of the earlier conversation, written by you when the context grew too long. Details not in it are gone; read files again if you need them.]`
- 摘要之後，下一次呼叫的 `estimate` 用字元數重算（[3.2](#32-估算下一次呼叫有多大)）。
- 摘要呼叫的用量計入這一輪的 `usage`（使用者付了這筆錢），也記在 `history.compacted` 裡。

### 5.4 摘要失敗時

- LLM 回錯誤、逾時、回覆是空的：history 不變，log 一筆 `compaction failed`，發 `history.compacted` 的失敗版（`summary=None`、`error=...`），
  這一輪照常呼叫 LLM。同一個 session 連續失敗 2 次，就不再自動摘要，直到手動 `/compact` 成功。
- 摘要時取消（Ctrl+C、`turn.cancel`）：和取消一個工具一樣，這一輪 `turn.cancelled`，history 不變。

### 5.5 摘要不划算時

摘要要換上 `SUMMARY_MARK`（約 150 字元）加上摘要本身，被換掉的部分比這還短時，摘要只會讓 context 變大。
最常見的情況是 `HARE_CONTEXT_TOKENS` 比模型實際的小很多：光是 system prompt 和工具說明就超過 `compact_at`，
每一輪都摘要一次、每一次都沒變小（實測 3000 時 `~2622 -> ~2699`）。兩道檢查：

- **事前：可以摘要的太少就不摘要。** 切點之前的部分不到每次呼叫內容（system prompt、工具說明、整份 history，都用字元數）
  的 `MIN_SUMMARIZED_PERCENT = 10`% 時，不呼叫摘要，這一輪照常呼叫 LLM。第一次時發 `history.compacted`，
  `summary=None`、`error` 以 `skipped: ` 開頭，說出那兩個比例；system prompt 和工具說明本身就超過 `compact_at` 時，
  再問 context 是不是模型的大小。畫面印 `── not compacted: ... ──`。**每個 session 只說一次**：
  之後每次呼叫前都還是一樣，再說只是洗版。對話變長、可以摘要的部分超過 10% 時，就照常摘要。
- **事後：沒變小就不採用。** 換上摘要之後，用字元數估的大小不比換之前小，就丟掉這個摘要，history 不變，
  發失敗版的 `history.compacted`（`the summary came out no smaller (~before -> ~after tokens)`）。自動的這時直接停：
  失敗次數設成 `MAX_FAILURES`，error 後面加 `; no more automatic summaries`，因為下一次多半也一樣；
  手動 `/compact` 成功一次就恢復。手動的只算一次失敗，不停掉自動摘要。
- 兩邊都用字元數估。`tokens_before` 可能是供應商算的數字，英文大約 4 個字元一個 token，而估計用 2 個；
  拿供應商的數字和估計比，明明省了一半的字元，也會被當成沒變小。

## 6. 手動壓縮：`/compact`

- `hare tui` 的 `/compact [重點]`，送新的 RPC `session.compact`（`session_id`、`focus`）。
- 只在沒有 turn 在跑時可以：在跑時回 `TURN_IN_PROGRESS`，和 `turn.start` 相同。壓縮在跑時，`turn.start` 和另一個 `session.compact`
  也回 `TURN_IN_PROGRESS`；`session.subscribe` 的 `turn_running` 是 `true`。
- 不看門檻：直接做第一層（`KEEP_RESULTS = 6`），再摘要到只剩最近 1 個 turn 的原文。沒有可以摘要的 turn 時回 `CANNOT_COMPACT`（1005）
  `nothing to compact yet: the last turn is always kept`；`HARE_CONTEXT_TOKENS=0` 時也回 `CANNOT_COMPACT`。
- 和 `turn.start` 一樣**一開始就回覆** `{"turns_summarized": N}`，壓縮在 `AgentRunner` 的 task 裡跑（`AgentRunner.start_compaction`）。
  原本設想等做完再回 `tokens_before`、`tokens_after`；但摘要是一次 LLM 呼叫，可能比 RPC 的逾時還久，而且使用者要能停下它。
  結果看事件：`history.cleared`、`history.compacted`，`turn` 是 `null`。
- `turn.cancel` 停止它（`hare tui` 的 Esc）：history 不變，發 `history.compacted`，`error` 是 `cancelled`。
  turn 裡的摘要被取消時不發這筆，因為 `turn.cancelled` 已經說了。
- 摘要失敗和自動時一樣：發一筆帶 `error` 的 `history.compacted`，也算進連續失敗的次數。成功時把那個次數歸零，
  所以自動摘要因為連續失敗停下來之後，手動壓縮成功一次就會再開始。
- 摘要沒變小時也不採用（[5.5](#55-摘要不划算時)），只算一次失敗；不做「可以摘要的太少」的事前檢查，使用者要的就試。
- 摘要的用量不屬於任何 turn：hare-core 直接加進 session 的 `usage`，恢復時也一樣算。

## 7. 事件與恢復

| 事件 | 欄位 | 什麼時候 |
|---|---|---|
| `history.cleared` | `turn`（手動時是 `null`）、`call_ids`（被清掉的 `tool_use` id）、`chars_saved` | 第一層做了事 |
| `history.compacted` | `turn`（手動時是 `null`）、`summary`（失敗時 `null`）、`error`、`kept_from`、`turns_summarized`、`tokens_before`、`tokens_after`、`usage`、`focus` | 第二層做了、失敗了，或不划算而跳過（`error` 以 `skipped: ` 開頭，[5.5](#55-摘要不划算時)） |

- `kept_from`：保留的第一則訊息在**壓縮前** history 裡的位置。恢復時，`_Rebuild` 到這筆事件時先 `settle()`（把還沒補的工具結果補上，
  和執行時一樣），再用同一個 `compacted(history, summary, kept_from)` 換掉 history，所以重建出來的和執行時相同。
  [session-resume 8](session-resume.md#8-不涵蓋的部分) 原本設想事件帶著整份壓縮後的 history；只帶摘要和位置就夠了，session 檔不會每次壓縮都多一份完整的 history。
- `history.cleared` 只記 id，不記換上去的文字：恢復時用同一個函式，從 history 裡的 `tool_use` 和 `tool_result` 重新算出來。
  wire 上的 `history.cleared` 也不帶 id，只帶清了幾個（`results`）和 `chars_saved`：畫面只需要這兩個數字。
  和 system prompt 一樣，是「當天的程式」做的。
- 摘要全文記在 session 檔裡（它就是模型之後看到的東西），但**不推給 client**：wire 上的 `history.compacted` 只帶長度和數字，
  畫面顯示一行；要看摘要，讀 session 檔。

```text
── compacted: 14 earlier turns summarized, ~96k -> ~9k tokens ──
── compaction failed: the LLM returned an error; going on without it ──
```

- `turn` 的編號不再從 history 數：`_turn_number` 數的是 user 訊息裡的文字區塊，摘要會多一塊、被摘要的 turn 又少了。
  `run_turn` 改成由呼叫它的人給 `turn`（`AgentRunner` 本來就記著 `_turns`；`resume` 從 `turn.started` 事件數）。

## 8. 程式結構

```python
# agent/compact.py
CHARS_PER_TOKEN = 2
KEEP_RESULTS = 6
CLEAR_MIN_CHARS = 500
KEEP_TURNS = 2


@dataclass(frozen=True, slots=True)
class Budget:
    context_tokens: int
    reply_tokens: int

    @property
    def clear_at(self) -> int: ...
    @property
    def compact_at(self) -> int: ...


def estimate(history: Sequence[Message], last: LastCall | None, *, base_chars: int = 0) -> int: ...


def clear_old_results(
    history: Sequence[Message], keep: int
) -> tuple[list[Message], tuple[str, ...], int]: ...  # 新的 history、清掉的 call id、省下的字元數


def clear_results(
    history: Sequence[Message], ids: Sequence[str]
) -> tuple[list[Message], int]: ...  # 恢復時用 history.cleared 記下的 id 重做


def cut_point(
    history: Sequence[Message], keep_turns: int
) -> int | None: ...  # None：沒有可以摘要的


def compacted(history: Sequence[Message], summary: str, kept_from: int) -> list[Message]: ...


def transcript(
    messages: Sequence[Message], *, max_chars: int, focus: str | None = None
) -> str: ...  # 摘要呼叫的文字稿（5.2）


class Compactor:
    """一個 session 的壓縮：預算、上一次呼叫的用量、連續失敗的次數。"""

    async def before_call(
        self, history: list[Message], *, turn: int, llm: LLM, events: EventSink, base_chars: int = 0
    ) -> list[Usage]: ...  # 就地換掉 history 的內容；回傳摘要呼叫的用量，loop 把它算進這一輪

    def turns_to_summarize(self, history: Sequence[Message]) -> int: ...  # 沒有時 CompactionError

    async def compact(
        self,
        history: list[Message],
        *,
        llm: LLM,
        events: EventSink,
        base_chars: int = 0,
        focus: str | None = None,
    ) -> None: ...  # 手動，在 turn 之間；事件的 turn 是 None
```

- `run_turn(..., turn: int, compactor: Compactor | None = None)`：每次 `llm.complete` 之前 `await compactor.before_call(...)`；
  回覆後把 `usage` 交給 `compactor`。沒有 `compactor`（測試、`HARE_CONTEXT_TOKENS=0`）時和現在相同。
- `AgentRunner` 建立並擁有 `Compactor`；`AgentRunner.start_compaction(focus)` 在沒有 turn 在跑時呼叫 `compactor.compact`，
  和 `start_turn` 一樣用一個 task，`cancel` 可以停下；回傳要摘要的 turn 數。
- `agent_setup.compactor(config)`：`context_tokens` 是 0 時回 `None`。
- `config.py`：`context_tokens: int = Field(default=128000, ge=0)`（`HARE_CONTEXT_TOKENS`）；比 `nim_max_tokens` 小又不是 0 時，啟動失敗。

## 9. 不涵蓋的部分

- **供應商的伺服器端壓縮**（Anthropic 的 `compact_20260112`、OpenAI 的遠端壓縮）。現在只接 NIM 的 OpenAI 相容 API；
  之後接 Anthropic 時，`Compactor` 可以換成用它的。
- **撞到上限後才壓縮**：從供應商的錯誤訊息判斷「是 context 太長」再壓縮重試。各家的錯誤格式不同，判斷不可靠；先用估算提早做。
- **`hare chat` 的 `/compact`**：`hare chat` 現在沒有任何斜線指令，加上去要先決定怎麼送出以 `/` 開頭的一般訊息。只做 `hare tui`。
- **壓縮後重讀檔案**（Claude Code 會重讀最近的檔案）：模型知道細節沒了（`SUMMARY_MARK`），需要時自己讀。
- **精確的 token 數**（tokenizer）。
- **顯示剩多少 context**（例如狀態列上的百分比）：估算已經有了，顯示留到之後。

## 10. 考慮過但沒採用

| 做法 | 沒採用的原因 |
|---|---|
| 只摘要，不先清工具結果 | 多數的量來自少數幾個大的工具結果；清掉它們免費、不失真，常常就夠了 |
| 改寫 session 檔，把舊的部分換成摘要 | 失去原文；`hare replay` 和稽核都需要完整的紀錄。壓縮應該只是 context 的事 |
| 摘要放在 system prompt | system prompt 在 session 開始時就固定，放在裡面會讓它在 session 中改變，prompt cache 全部失效；也讓「指示」和「摘要」混在一起 |
| 摘要是一則獨立的 user 訊息，後面接保留的部分 | 保留的部分以 user 訊息開頭，兩則 user 相鄰，`validate_history` 不接受；併成一則就好 |
| 切在任何一則訊息，不限 turn 的開頭 | 容易拆開 `tool_use` 和 `tool_result`；在一輪中間切，模型會看不到自己這一輪剛做了什麼 |
| 壓縮前先讓模型把重要的事寫進記憶 | 記憶寫入要使用者核准，自動觸發會在使用者沒預期時跳出核准；摘要的 `Corrections` 已經保留使用者的糾正 |
| 摘要失敗就重試到成功 | 每次都要錢，而且常常是同一個原因（例如被摘要的部分本身太大）；照常繼續，下一次再試，連續失敗就停 |
| `history.compacted` 帶整份壓縮後的 history（[session-resume 8](session-resume.md#8-不涵蓋的部分) 的設想） | 摘要加上 `kept_from` 就能重建出同一份；帶整份會讓 session 檔每次壓縮都多一份 history |
| `CHARS_PER_TOKEN = 4` | 英文大約如此，但這個專案的使用者常用中文，中文一個字元常常就是一個 token；估太少會撞到上限 |

## 11. 測試

- `test_compact.py`：
  - `Budget`：門檻的計算；`context_tokens` 比 `reply_tokens` 小時的錯誤。
  - `estimate`：有上一次用量時只估新加的部分；沒有時整份估。
  - `clear_old_results`：最近 6 個不動；小於 500 字元的不動；清掉的文字說出工具、輸入和原本的長度；`is_error` 不變；清過的不再清；history 仍然合法。
  - `cut_point`：切在 turn 開頭；保留 2 個 turn；只有一輪時是 `None`；保留的第一則訊息裡有前一輪留下的 `tool_result` 時拿掉。
  - `compacted`：摘要和保留的第一則 user 訊息併成一則，開頭是 `SUMMARY_MARK`；結果通過 `validate_history`。
  - 文字稿：超過上限時從最舊的丟；前一次的摘要在最前面；`focus` 在最後。
- `test_loop.py`：沒到門檻時 LLM 收到的 history 和現在完全相同；到 `clear_at` 時先清；到 `compact_at` 時多一次摘要呼叫，
  之後的呼叫收到摘要；摘要失敗時照常呼叫、history 不變；連續失敗兩次就不再自動摘要；摘要時取消，這一輪 `turn.cancelled`；
  turn 編號由呼叫的人給，壓縮之後仍然正確。
- `test_resume.py`：有 `history.cleared` 和 `history.compacted` 的 session 檔，重建出來的 history 和執行時相同；之後可以照常繼續。
- `test_sessions.py`：`session.compact` 在 turn 跑的時候被拒絕；沒有可以摘要的時候回錯誤；成功時三個數字合理。
- `test_render.py`、`test_wire.py`、`test_events.py`：兩個新事件的顯示和轉換；wire 上沒有摘要全文。
- `test_config.py`：`HARE_CONTEXT_TOKENS` 的預設、`0`、比 `HARE_NIM_MAX_TOKENS` 小的錯誤。
- e2e：`HARE_CONTEXT_TOKENS` 設得很小、用假 LLM 讀幾個大檔案，看到 `── cleared ...` 和 `── compacted ...`，之後的對話照常；`hare replay` 顯示相同的行。
- 不划算時（[5.5](#55-摘要不划算時)）：`test_compact.py` 測摘要沒變小時不採用、自動的停下、手動的不停；
  兩邊用字元數比（供應商的數字比估計小時，省了空間的摘要照樣採用）；可以摘要的太少時不呼叫、只說一次、
  只有 system prompt 和工具說明本身超過門檻時才問 context 大小。e2e：`HARE_CONTEXT_TOKENS=3000` 聊四輪，
  只印一行 `── not compacted: ... ──`、沒有 `── compacted`，每一輪都照常回答。

## 12. 實作步驟

1. 這份文件。
2. `run_turn` 的 `turn` 由呼叫的人給（先做，獨立的重構，行為不變）。
3. `agent/compact.py` 的純函式：`Budget`、`estimate`、`clear_old_results`、`cut_point`、`compacted`、文字稿；`test_compact.py`。
4. 第一層接進 loop：`Compactor.before_call` 只清工具結果；`history.cleared` 事件、恢復、wire、畫面；`HARE_CONTEXT_TOKENS`（第一層就需要它）。
5. 第二層：摘要的呼叫、`history.compacted`、失敗與取消；只有一輪時第一層更積極（`KEEP_RESULTS` 降到 2）。
6. 手動：`AgentRunner.compact`、`session.compact`、`hare tui` 的 `/compact`。
7. RUNBOOK 加一節「context 快滿時」，README 更新；`make docs`。

## 13. 實作時的決定

- **清完之後不改用字元數重估。** 原本清過就忘掉上一次呼叫的用量；但英文用 2 個字元一個 token 算會高估一倍，
  清完明明夠了還是去摘要。改成從供應商的數字扣掉清掉的部分，以 4 個字元一個 token 扣（[4](#4-第一層清掉舊的工具結果)）。
- **模型還沒讀過的結果不清。** 實際跑時，更積極的第一層（只留 2 個）把最後一則訊息裡、剛執行完的結果也清了，
  模型回答「0 lines」。最後一則訊息裡的結果一律保留（[4](#4-第一層清掉舊的工具結果)）。
- **只有兩輪時，只保留正在跑的這一輪。** `KEEP_TURNS = 2` 切不出東西時，先試只保留這一輪，都不行才把結果清到剩 2 個
  （[5.1](#51-切在哪裡)）。
- **摘要的用量算進這一輪。** `before_call` 回傳摘要呼叫的 `Usage`，loop 把它加進 `turn.finished` 的 `usage`；
  畫面在 `── compacted ──` 下面多一行 `summary  in … out …`。
- **`session.compact` 一開始就回覆。** 原本設想做完才回 `tokens_before`、`tokens_after`。摘要可能比 RPC 的逾時還久，
  也要能用 `turn.cancel` 停下，所以和 `turn.start` 一樣在 task 裡跑，回 `{"turns_summarized": N}`，結果看事件
  （[6](#6-手動壓縮compact)）。不能做時回新的錯誤碼 `CANNOT_COMPACT`（1005），不和 `TURN_IN_PROGRESS` 混在一起。
- **手動壓縮的事件沒有 turn。** `history.cleared`、`history.compacted` 的 `turn` 是 `null`；摘要的用量直接加進 session 的 `usage`
  （hare-core 的摘要、`resume`）。被取消時發 `history.compacted`，`error` 是 `cancelled`，畫面印
  `── compaction cancelled; the history is as it was ──`。
- **假 LLM 會摘要。** system prompt 是 `SUMMARY_PROMPT` 時回一行 `(fake LLM) summary of N characters`；讀使用者的話時跳過摘要。
  `toolu_NNN` 的編號改從 history 裡最大的那個往上數：原本用呼叫的個數，摘要之後個數變少，會重複用到還在 history 裡的 id。

- **摘要不划算時不做（[5.5](#55-摘要不划算時)）。** 實作完才發現 `HARE_CONTEXT_TOKENS` 太小時每一輪都摘要一次、
  而且摘要後反而變大。照其他工具的做法補上：事後檢查沒變小就不採用，並停掉自動摘要，來自 Gemini CLI
  （`COMPRESSION_FAILED_INFLATED_TOKEN_COUNT`、`hasFailedCompressionAttempt`）；事前檢查可以摘要的比例，
  來自 OpenHands 的 `minimum_progress`。Aider 只用對話歷史的大小觸發摘要，從設計上就不會遇到，但那會讓門檻不再代表
  整個 context，沒有採用。提示寫在畫面上而不只是 log，像 Gemini CLI 的 `ContextWindowWillOverflow`
  和 Aider 的 `check_tokens`；不在啟動時拒絕，因為那時還不知道對話會多長。
- 測 `/compact` 的測試原本壓縮很短的對話（`a`、`first`），摘要加上標記比原文長，加上事後檢查之後改用比摘要長的第一輪。

## 參考

- [Anthropic: Compaction](https://platform.claude.com/docs/en/build-with-claude/compaction-threshold.md)、[Context editing](https://platform.claude.com/docs/en/build-with-claude/context-editing)
- [Claude Code 的五層壓縮（第三方分析）](https://finisky.github.io/en/claude-code-context-compaction)
- [Gemini CLI `chatCompressionService.ts`](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/context/chatCompressionService.ts)、
  [OpenHands `llm_summarizing_condenser.py`](https://github.com/OpenHands/software-agent-sdk/blob/main/openhands-sdk/openhands/sdk/context/condenser/llm_summarizing_condenser.py)、
  [Aider `history.py`](https://github.com/Aider-AI/aider/blob/main/aider/history.py)
- [Codex CLI Context Compaction: Architecture](https://codex.danielvaughan.com/2026/03/31/codex-cli-context-compaction-architecture/)、[openai/codex#4106](https://github.com/openai/codex/issues/4106)
- [LangChain: SummarizationMiddleware](https://reference.langchain.com/python/langchain/agents/middleware/summarization/SummarizationMiddleware)
