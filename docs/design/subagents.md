# Subagents：父 agent 派子 agent，像呼叫函式一樣

狀態：已實作（S8，分支 `feat/S8-subagents`）：第 13 節的步驟 1 到 9 都已完成。實作時改變或補充的決定，記在 [14. 實作時的決定](#14-實作時的決定)。

前提：一個 turn 由 `run_turn` 跑完（`agent/loop.py`）。呼叫的人擁有 `history`，`run_turn` 往裡面 append，最後回傳最後一則
assistant message。`AgentRunner` 是 session 裡擁有 history 的那一個（`agent/runner.py`）。工具由 `ToolRegistry` 統一查找、
驗證、判定、核准、限時（`agent/tools/registry.py`），每個工具都聲明 `effect` 和 `idempotent`（[tool-safety](tool-safety.md)）。
進度以事件送到 `EventSink`，session 檔記下每個事件，恢復時由 `agent/resume.py` 用 `llm.replied` 和 `tool.finished` 重建 history
（[session-resume](session-resume.md)）。hare-core 的核准用 `call_id` 對應等待中的呼叫（`core/approvals.py`）。

對應程式碼：新增 `agent/subagents/`（`roles.py`、`spawner.py`）、`agent/tools/agent.py`（`agent`、`agent_result`）；
修改 `agent/tools/base.py`（`ToolContext.subagents`）、`agent/tools/__init__.py`（`agent_tools()`、`built_in_tools`）、
`agent/approval.py`（`ApprovalRequest.agent`）、`agent/events.py`（每個 turn 事件的 `agent`、`subagent.started`、`subagent.finished`）、
`agent/policy.py`（`SubjectKind` 多了 `role`）、`agent/resume.py`（只重建根的事件）、`agent/runner.py`（接受外面建好的 `EventBus`；
`aclose` 取消背景子 agent）、`agent_setup.py`（建根 `Spawner`、`AGENT_PROMPT`）、`config.py`（`subagents`）、
`core/approvals.py`（key 改成 `(agent, call_id)`）、`core/sessions.py`、`core/wire.py`、`protocol/events.py`、
`protocol/commands.py`（`tool.approve` 的 `agent`）、`cli/render.py`、`cli/approval_prompt.py`、`cli/commands/chat.py`。

## 0. 為什麼需要

| 現況 | 問題 |
|---|---|
| 一個 session 只有一份 history | 為了回答一個小問題讀了十個檔，這十個檔的內容會一直留在 context 裡，直到被壓縮（[compaction](compaction.md)） |
| 同一個模型同時規劃、動手、檢查 | 檢查自己剛寫的東西時，看到的是自己寫的理由，容易放過問題 |
| 所有工具都給同一個 agent | 只需要「看」的工作也拿得到 `write_file` 和 `bash` |

目標：

1. 父 agent 用一個工具派出子 agent。子 agent 是一次全新的 `run_turn`：空的 history，只拿到 `prompt`，不繼承父對話。
2. 運作方式像函式呼叫：`prompt` 是參數，子 agent 最後一則回覆的文字是回傳值。子 agent 中間讀過的檔案、做過的呼叫，都不會進父 agent 的 context。
3. 三個內建角色：planner、executor、reviewer。每個角色有自己的 system prompt 和 `allowed_tools`。
4. 前景模式（等子 agent 跑完）和背景模式（先回來，之後再拿結果）。
5. 最多三層：根、子、孫。

## 1. 原則

- **`run_turn` 不改。** 子 agent 用的是同一個 `run_turn`，它不知道自己是不是子 agent。子 agent 的身分（路徑、角色、深度）全部放在外面：`Spawner`、包住事件的 `TaggedSink`、包住核准的 approver。
- **唯一的輸入是 `prompt`，唯一的輸出是最後一段文字。** 父 agent 想讓子 agent 知道的事，必須寫進 `prompt`。子 agent 想讓父 agent 知道的事，必須寫進最後一則回覆。
- **工具只會越來越少。** 子 agent 的工具 = 角色允許的 ∩ 父 agent 實際有的。孫 agent 再從子 agent 有的裡面篩。沒有任何方式能讓下一層拿到上一層沒有的工具。
- **安全規則不因為委派而放鬆。** 子 agent 的每個工具呼叫都經過同一個 `Policy`、同一個 approver。派出子 agent 本身不需要核准，因為它真正會做的事都會各自被核准（第 4.2 節）。
- **事件全部記下來，但 history 只屬於根。** 子 agent 的事件和根的事件寫在同一個 session 檔，帶著 `agent` 欄位區分。恢復時只重建根的 history。
- **誰派出的誰負責收。** 一個 agent 結束時，它還沒跑完的背景子 agent 一律取消（第 6.3 節）。

## 2. 一次呼叫的樣子

```text
父 run_turn
  │  llm.replied: tool_use agent(role="reviewer", description="Review the diff", prompt="…")
  ▼
ToolRegistry.run ── 驗證、Policy、（不需核准）──► AGENT.func(args, ctx)
                                                    │
                                     ctx.subagents.run(role, prompt)       Spawner, depth=0
                                                    │   path    = "1"
                                                    │   history = []                ← 不繼承父對話
                                                    │   system  = 角色 prompt + 專案指示
                                                    │   tools   = ToolRegistry(篩過的工具, 子 context)
                                                    │   events  = TaggedSink(根的 bus, "1")
                                                    ▼
                                               run_turn(history, prompt, turn=1, …)
                                                    │   子 agent 讀檔、跑測試……（事件帶 agent="1"）
                                                    ▼
                                               最後一則 assistant message 的文字
                                                    │
父 history ◄── tool_result: 只有那段文字 ───────────┘
```

父 agent 的 history 只多了一組 `tool_use` 和 `tool_result`。子 agent 的 `history` 在 `run_turn` 回來後就丟掉。

## 3. 角色（`agent/subagents/roles.py`）

```python
type RoleName = Literal["planner", "executor", "reviewer"]


@dataclass(frozen=True, slots=True)
class Role:
    name: RoleName
    description: str  # 給父 agent 看：什麼時候派這個角色
    system: str  # 角色的 system prompt
    allowed_tools: frozenset[str]  # 上限；實際還要和父 agent 的工具取交集
    max_steps: int
    background: bool  # 能不能用背景模式


ROLES: Mapping[RoleName, Role]
```

| 角色 | `allowed_tools` | `max_steps` | 背景 | 用途 |
|---|---|---|---|---|
| planner | `read_file`, `list_dir` | 15 | 可 | 讀程式、寫出計畫，什麼都不改 |
| executor | `read_file`, `list_dir`, `write_file`, `edit_file`, `bash`, `agent`, `agent_result` | 30 | 不可 | 照指示動手做 |
| reviewer | `read_file`, `list_dir`, `bash` | 15 | 可 | 檢查改動、跑測試、回報問題 |

- 只有 executor 能再派子 agent。常見的用法是做完之後派一個 reviewer 檢查自己的改動，或先派一個 planner 規劃其中一塊。planner 和 reviewer 都不改檔，沒有需要再委派的工作。
- reviewer 有 `bash` 是為了跑測試和 `git diff`。`bash` 的 effect 仍是 SYSTEM，每個指令照樣經過 `Policy` 和核准，和根 agent 用 `bash` 時一模一樣。
- 子 agent 都不給任務工具和 `memory_write`。任務清單屬於 session（[tasks 1](tasks.md#1-原則)），記憶要等使用者說了才記（[memory](memory.md)），兩者都不該由子 agent 改。`memory_read` 是 READ，角色要的話可以加進 `allowed_tools`；第一版不加。
- executor 不能用背景模式，理由見第 6.4 節。

### 3.1 system prompt

子 agent 的 system prompt 由三段組成：共用的一段、角色的一段，最後是 `memory.render()`，也就是 `HARE.md` 和記憶索引。
專案的規則是設定，不是父對話，子 agent 也要遵守。這段和根 agent 的完全相同，所以快取命中的機會也一樣好。

```python
SUBAGENT_PROMPT = (
    "You are a subagent of hare, a coding agent. Another agent started you with one prompt; "
    "you have not seen its conversation, so everything you know is in that prompt or in the "
    "workspace. Your last message is all it will see: make it complete on its own, and do "
    "not refer to anything you did or read earlier without saying what it was."
)

PLANNER_PROMPT = (
    "You are a planner. Read the workspace and work out how to do the task; you cannot "
    "change anything. End with the plan only: numbered steps, the files each one touches, "
    "and how to tell it is done. Say what you are unsure of."
)

EXECUTOR_PROMPT = (
    "You are an executor. Do the task you were given, and only that. Read a file before "
    "you change it. End with what you changed (each file, in one line), what you checked "
    "and how, and anything you left undone or could not verify."
)

REVIEWER_PROMPT = (
    "You are a reviewer. Check the work you were pointed at for bugs, broken behaviour and "
    "missing tests; you may run the tests, but do not change any file. End with your "
    "findings, most severe first, each with file:line and why it is wrong, or say plainly "
    "that you found none."
)
```

根 agent 有 `agent` 工具時，system prompt 多一段 `AGENT_PROMPT`，跟 `TASKS_PROMPT` 一樣放在 `agent_setup.py`：

```python
AGENT_PROMPT = (
    "You can hand work to a subagent with the agent tool: planner to plan, executor to do, "
    "reviewer to check. A subagent sees only the prompt you write, not this conversation, "
    "so put in it everything it needs: the goal, the files, what you already know, and what "
    "to report back. Use one for work that needs much reading but little of it matters "
    "afterwards; do small things yourself."
)
```

## 4. 工具（`agent/tools/agent.py`）

### 4.1 `agent`

```python
class AgentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: RoleName = Field(description="planner, executor or reviewer")
    description: str = Field(
        min_length=1,
        max_length=80,
        description="What the subagent will do, in a few words; shown to the user",
    )
    prompt: str = Field(
        min_length=1, description="The subagent's whole input: it does not see this conversation"
    )
    background: bool = Field(
        False, description="Return at once with an id; get the answer later with agent_result"
    )


AGENT = Tool(
    "agent",
    "Start a subagent ...",
    AgentInput,
    run_agent,
    effect=Effect.SESSION,
    idempotent=False,
    timeout_s=SUBAGENT_TIMEOUT_S,
    subject=lambda args, ctx: Subject(args.role, "role"),
)
```

- **前景**：`run_agent` 直接 `await ctx.subagents.run(...)`，回傳子 agent 最後的文字。
- **背景**：`ctx.subagents.start(...)` 用 `asyncio.Task` 啟動，馬上回傳 `started agent 1.2 (reviewer). Get its answer with agent_result(id="1.2").`
- **`subject`** 是角色名稱，所以使用者可以寫 `deny = ["agent(executor)"]` 這樣的規則（[tool-policy](tool-policy.md)）。`policy.py` 的 `SubjectKind` 多一個 `role`。
- **`timeout_s`**：預設的 30 秒對子 agent 絕對不夠。`SUBAGENT_TIMEOUT_S = 1800`。真正限制長度的是角色的 `max_steps`，逾時只是最後一道防線。逾時的訊息照舊附上 `RERUN_CHECK`，因為子 agent 可能已經做了一半。
- 回傳的文字照舊經過 `MAX_RESULT_CHARS` 截斷。角色的 prompt 已經要求只回報結論，截斷應該很少發生。

### 4.2 `effect` 為什麼是 SESSION

照 [tool-safety 2.2](tool-safety.md#22-effect會影響什麼)，`effect` 是「這個工具在所有輸入下最多會改到什麼」。
派出 executor 最後會改到 workspace 的檔案，所以照字面讀，`agent` 應該是 WORKSPACE 以上，每派一次都要核准。

這裡選 SESSION，理由是：`agent` 本身不改任何東西，它真正的影響全都透過子 agent 的工具呼叫發生，而那些呼叫每一個都經過同一個 `Policy`
和同一個 approver。如果派出時也要核准，使用者會先核准「派一個 executor」，接著又核准它的每個寫檔，等於同一件事問兩次。
而且第一次核准時，使用者還看不到具體會改什麼。

tool-safety.md 補了一節「委派」（[6.3](tool-safety.md#63-委派effect-只算工具自己做的事)），寫下這條例外：**工具的 effect 只算它自己做的事；它交給別的工具做的事，由那些工具自己聲明、自己被核准。**

### 4.3 `agent_result`

```python
class AgentResultInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="As agent returned it, e.g. 1.2")
    wait: bool = Field(False, description="Wait until it ends; false answers at once")


AGENT_RESULT = Tool(
    "agent_result",
    "Get a background subagent's answer",
    AgentResultInput,
    agent_result,
    effect=Effect.READ,
    idempotent=True,
    timeout_s=SUBAGENT_TIMEOUT_S,
)
```

| 子 agent 的狀態 | `wait=false` | `wait=true` |
|---|---|---|
| 還在跑 | `agent 1.2 (reviewer) is still running, 4 steps so far.` | 等它結束，再照下面幾列回答 |
| 結束了 | 它最後的文字 | 同左 |
| 失敗了 | `ToolError`：失敗的原因（第 4.4 節） | 同左 |
| 被取消了 | `ToolError`：`agent 1.2 was cancelled.` | 同左 |
| 不認識這個 id | `ToolError`：不認識，並列出目前有的 id | 同左 |
| hare-core 重啟後 | `ToolError`：`agent 1.2 was lost when hare-core restarted; start it again if you still need it.` | 同左 |

結果可以重複拿，所以 `idempotent=True`。只要 session 還在，已結束的子 agent 的結果就一直保留。
`wait=true` 被取消時（父 turn 被取消），只取消「等待」，不取消子 agent。

### 4.4 失敗時父 agent 看到什麼

| 子 agent 怎麼結束 | 父 agent 的 `tool_result` |
|---|---|
| 正常給出最後回覆 | 那段文字 |
| 最後回覆沒有文字 | `ToolError`：`the planner finished without an answer.` |
| 最後回覆被 `max_tokens` 截斷 | 那段文字，後面加一行 `[the subagent's answer was cut off by the output limit]` |
| `MaxStepsExceededError` | `ToolError`：`the executor stopped after 30 steps without an answer. It may have changed files: check before you start another.` |
| `RepeatedToolFailureError` | `ToolError`：子 agent 的那段說明，前面加上角色 |
| LLM 的錯誤 | `ToolError`：`the reviewer failed: <錯誤>` |
| 父 turn 被取消（前景） | 不攔 `CancelledError`：子 agent 跟著取消，發出 `turn.cancelled`；父 agent 那一呼叫照舊得到 `INTERRUPTED` |

`max_tokens` 截斷要靠 `TaggedSink` 記住子 agent 最後一個 `llm.replied` 的 `stop_reason`，因為 `run_turn` 只回傳 message。

## 5. 深度與工具收窄（`agent/subagents/spawner.py`）

```python
MAX_DEPTH = 2  # 0 根、1 子、2 孫


class Spawner:
    """一個 agent 派子 agent 的地方。根的 Spawner 由 agent_setup 建；子的由父的在派出時建。"""

    def __init__(
        self,
        *,
        path: str,  # 根是 ""；子是 "1"、"2"；孫是 "1.1"
        depth: int,
        llm: LLM,
        tools: Sequence[Tool[Any]],  # 這一層實際有的工具
        context: ToolContext,  # 這一層的 context
        events: EventSink,  # 根的 bus
        system_tail: str,  # memory.render()
        compactor: Callable[[], Compactor | None],
        max_background: int = 4,
    ) -> None: ...

    async def run(self, role: RoleName, description: str, prompt: str) -> str: ...
    def start(self, role: RoleName, description: str, prompt: str) -> str: ...  # 回傳 id
    async def result(self, id: str, *, wait: bool) -> str: ...
    async def aclose(self) -> None: ...  # 取消這一層所有還在跑的背景子 agent
```

`run` 和 `start` 共用同一段建子 agent 的程式：

1. `depth >= MAX_DEPTH` 時丟 `ToolError`。正常情況下不會發生，因為第 3 步不會把 `agent` 給到最深一層；這是第二道防線。
2. 取下一個編號：`path = f"{self.path}.{n}"`（根的子 agent 是 `"1"`，不是 `".1"`）。編號每個 Spawner 各自從 1 開始。
3. 子 agent 的工具 = `[t for t in self.tools if t.name in role.allowed_tools]`。如果 `depth + 1 == MAX_DEPTH`，再拿掉 `agent` 和 `agent_result`。
4. 子 context = `dataclasses.replace(self.context, subagents=子 Spawner, approver=帶上 path 的 approver, tasks=None)`。`workspace`、`shell`、`policy`、`memory` 都沿用父的。
5. 子 Spawner 的 `tools` 是第 3 步篩出來的工具，所以孫 agent 只能從這裡再篩。
6. 發出 `subagent.started`，然後跑 `run_turn(history=[], prompt, turn=1, max_steps=role.max_steps, events=TaggedSink(events, path), compactor=compactor())`。
7. 不管怎麼結束，先 `await 子 Spawner.aclose()`，再發出 `subagent.finished`。

`Policy` 是同一個物件，所以使用者在某個子 agent 的核准裡選了 `allow_session`，整個 session 的其他 agent 也算數。這和「同一個 session 裡記住的允許」一致。

每個子 agent 都從 factory 拿一個新的 `Compactor`，不和父 agent 共用，因為 `Compactor` 會記住上一次回覆的 usage（`Compactor.replied`）。

`agent/` 仍然不讀 `Config`（[tasks 1](tasks.md#1-原則)）：`max_background` 和 compactor factory 都由 `agent_setup` 傳進來。

## 6. 背景模式

### 6.1 流程

```text
父：agent(role="reviewer", background=true, …)  ──► "started agent 1 (reviewer) …"
父：繼續做自己的事……                               子 agent 1 在自己的 asyncio.Task 裡跑
父：agent_result(id="1", wait=true)             ──► 等到它結束，拿到文字
```

### 6.2 上限

- 每個 Spawner 同時最多 `max_background` 個（預設 4）。超過時 `ToolError`：`4 background agents are already running (1, 2, 3, 4); wait for one with agent_result first.`
- 前景子 agent 不算在內：前景執行時父 agent 正在等，不會同時派出別的。

### 6.3 誰派出的誰負責收

- **子 agent 結束時**：它自己還在跑的背景孫 agent 一律取消。它的結果已經回給父 agent，不會再有人來拿孫 agent 的結果。
- **根的背景子 agent** 可以比派出它的 turn 活得久：turn 結束了，session 還在，下一個 turn 還能用 `agent_result` 拿結果。
- **session 關閉時**：`AgentRunner.aclose()` 呼叫根 Spawner 的 `aclose()`，取消所有背景子 agent，等它們發出 `turn.cancelled` 和 `subagent.finished` 之後，才結束訂閱、關閉 session 檔。
- **`/compact`、`session.cancel`**：不影響背景子 agent。`cancel` 只取消正在跑的 turn，和現在一樣。

### 6.4 為什麼 executor 不能用背景模式

背景的 executor 會和父 agent，或另一個 executor，同時改同一個 workspace。`write_file` 的核准是拿「讀到的內容」比對
（`Shown.base`，[files](files.md)），可以擋住核准之後檔案被改的情況，但擋不住兩個 agent 互相蓋掉對方的修改，也擋不住
一個 agent 讀到另一個 agent 改到一半的狀態。要開放，得先讓每個背景 executor 在自己的 worktree 裡工作，這不在這份設計的範圍（第 10 節）。

`role.background=False` 時，`background=true` 會得到 `ToolError`：`the executor cannot run in the background; run it in the foreground.`

### 6.5 hare-core 重啟

背景 task 只在記憶體裡，重啟後就沒了。恢復 session 時，session 檔裡有 `subagent.started` 卻沒有 `subagent.finished` 的子 agent，
由 `resume.py` 補上 `subagent.finished(outcome="lost")`，就像它替沒結束的 turn 補上 `turn.failed` 一樣（[session-resume 5.3](session-resume.md#53-沒結束的-turn)）。
之後 `agent_result` 回答第 4.3 節表上的「重啟後」那一列。

## 7. 事件、session 檔與恢復

### 7.1 每個 turn 事件多一個 `agent`

```python
class _Event(_Model):
    turn: PositiveInt
    agent: str | None = None  # None：根；"1"、"1.2"：子孫的路徑
```

子 agent 的 sink 是一層薄包裝，`run_turn` 和 `ToolRegistry` 都不用改：

```python
class TaggedSink:
    def __init__(self, parent: EventSink, path: str) -> None: ...

    def emit(self, event: AgentEvent) -> None:
        if isinstance(event, _Event) and event.agent is None:  # 已經有 agent 的原樣傳下去
            if isinstance(event, LLMReplied):
                self.last_stop_reason = event.stop_reason  # 第 4.4 節
            event = event.model_copy(update={"agent": self.path})
        self._parent.emit(event)
```

- 子 agent 的 `turn` 是它自己的編號，一律是 1。要知道它屬於父 agent 的哪個 turn，看 `subagent.started`。
- 舊的 session 檔沒有這個欄位，讀進來就是 `None`，也就是根，和以前的意思一樣。
- `session.started`、`session.resumed`、`memory.loaded` 屬於 session，不屬於任何 agent，所以沒有這個欄位。

### 7.2 新事件

```python
class SubagentStarted(_Event):
    """父 agent 的 agent 呼叫派出了子 agent。turn 和 agent 是父 agent 的。"""

    type: Literal["subagent.started"] = "subagent.started"
    id: str  # 子 agent 的路徑
    call_id: str  # 父 agent 那一個 agent 呼叫（CURRENT_CALL_ID）
    role: RoleName
    description: str
    prompt: str
    background: bool
    tools: tuple[str, ...]  # 篩過之後實際給它的工具


class SubagentFinished(_Event):
    """子 agent 結束了，不論怎麼結束。turn 和 agent 是父 agent 的。"""

    type: Literal["subagent.finished"] = "subagent.finished"
    id: str
    outcome: Literal["finished", "failed", "cancelled", "lost"]
    result: str | None  # finished：最後的文字
    error: str | None  # failed、lost：原因
    steps: NonNegativeInt
    usage: Usage | None  # 子 agent 自己的用量，不含它的子 agent
```

父 agent 的 `turn.finished.usage` 不包含子 agent 的用量，保持「這個 turn 的 `llm.replied` 加總」的定義（`TurnFinished` 的說明）。
要算整個 turn 花了多少，就把這個 turn 裡所有 `subagent.finished.usage` 加上去；`hare trace` 和 `/cost` 這類顯示負責加總。

背景子 agent 的 `subagent.finished` 可能在父 agent 的 turn 結束之後才發出，那時它的 `turn` 仍是派出它的那個 turn。

### 7.3 恢復

`resume.py` 重建 history 時只看 `agent is None` 的事件。子 agent 的 `llm.replied`、`tool.finished`、`history.cleared`、`history.compacted`
都跳過，所以恢復後的 history 和「從沒派過子 agent，只拿到那個 tool_result」完全一樣。

父 agent 的 `agent` 呼叫如果在當機時沒結束，照現有規則補上結果（[tool-safety 7.3](tool-safety.md#73-誰知道-idempotent)）。
`agent` 不是 idempotent，所以補上的訊息會提醒模型先檢查子 agent 做了什麼。`built_in_tools()` 要加上 `agent` 和 `agent_result`，`is_idempotent` 才認得它們。

### 7.4 連線格式與顯示

- `protocol/events.py` 的每個 turn 事件加上 `agent: str | None`，新增 `subagent.started` 和 `subagent.finished`，`core/wire.py` 照樣轉換，重新產生 `WIRE_PROTOCOL.md`。
- `cli/render.py`：子 agent 的 `tool.started`、`tool.finished` 和核准依深度縮排，前面標上 `[1 reviewer]`；子 agent 的 `llm.replied` 文字不顯示，那是它工作過程中的話，最後的結果由 `subagent.finished` 顯示一次。

```text
  -> agent reviewer: Review the diff
    [1 reviewer] -> read_file path=src/hare_code/agent/loop.py
    [1 reviewer] ok read_file  2ms
    [1 reviewer] -> bash command=uv run pytest tests/unit/agent description=Run the tests
    [1 reviewer] ? bash wants to: Run the tests      ← 需要核准，和平常一樣問
    [1 reviewer]   $ uv run pytest tests/unit/agent
    [1 reviewer] approved (terminal)
    [1 reviewer] ok bash  840ms  exit code 0
    [1 reviewer] done in 6 steps
    [1 reviewer]   No findings.
    [1 reviewer]   subagent total  in 9000  out 400  cache read 0  cache write n/a
  ok agent  15210ms
```

實際的格式見 14.10。

## 8. 核准

### 8.1 key 會撞

`PendingApprovals` 用 `call_id` 當 key。子 agent 的 call id 是 LLM 給的，可能和根 agent 或另一個背景子 agent 的 id 重複，
尤其是 `EchoLLM` 這種會產生固定 id 的實作。前景子 agent 跑的時候父 agent 在等，所以不會撞；背景子 agent 和根 agent 同時要核准時就會撞。

做法：

- `ApprovalRequest` 多一個 `agent: str | None = None`。
- 子 context 的 approver 是一層包裝：`lambda request: parent_approver(replace(request, agent=path))`。`ToolRegistry` 不用改。
- `PendingApprovals` 的 key 改成 `(agent, call_id)`。
- `approval.requested` 已經透過 `TaggedSink` 帶上 `agent`；`tool.approve` 多一個 `agent: str | None = None`，client 照著事件回答。

### 8.2 `hare chat --local`

終端機的核准提示（`cli/approval_prompt.py`）標出是哪個 agent，用和它的輸出一樣的標籤：`[1 reviewer] allow? [y] once …`。
同一時間只有一個提示：背景子 agent 和根 agent 同時要核准時，第二個排隊等第一個答完。

## 9. 組裝

```python
# agent/tools/__init__.py
def agent_tools() -> tuple[Tool[Any], ...]:
    """agent 和 agent_result，給 ToolContext 有 subagents 的 session。"""
    return (AGENT, AGENT_RESULT)


# agent_setup.py：hare-core 和 --local 共用
def session_tools(context: ToolContext, *, write: bool = False) -> tuple[Tool[Any], ...]:
    ...
    if context.subagents is not None:
        tools += agent_tools()
    return tools


def spawner(
    config: Config,
    *,
    llm: LLM,
    tools: Sequence[Tool[Any]],
    context: ToolContext,
    events: EventSink,
    memory: Memory | None,
) -> Spawner | None:
    """根的 Spawner；config.subagents 關掉時是 None。"""
```

`Spawner` 需要 session 的 bus，而 bus 現在建在 `AgentRunner` 裡。做法是讓 `AgentRunner` 接受外面建好的 `EventBus`：
`agent_setup` 先建 bus，再建 `Spawner` 和 context，最後把三者交給 `AgentRunner`。
另一個做法是先建 `AgentRunner` 再把 `Spawner` 放進 context，但 context 是 frozen 的，建好之後不該再換。

`config.py` 加上 `subagents: bool`（`HARE_SUBAGENTS`，預設開）。`SessionSettings` 加上 `subagents: bool = False`：
舊的 session 檔恢復時，沒有這個欄位，就當作當時沒有子 agent，工具清單和當時一樣。

## 10. 不涵蓋的部分

- 使用者自訂角色（例如從 `~/.hare/agents/*.toml` 讀）。`Role` 已經是資料，之後加一個載入器就好。
- 子 agent 用別的模型。`Role` 之後可以加 `model`，交給 `make_llm`。
- 背景 executor 和 worktree 隔離（第 6.4 節）。
- 父 agent 和子 agent 之間來回傳話。子 agent 是函式，不是對話對象；要追問就再派一個，並把上次的結果寫進 prompt。
- 子 agent 有自己的任務清單。
- 在 TUI 裡單獨觀看或取消某個子 agent。

## 11. 考慮過但沒採用

| 做法 | 為什麼不用 |
|---|---|
| 子 agent 也是一個 `AgentRunner` | `AgentRunner` 管的是 session：recorder、replay buffer、訂閱、一次一個 turn。子 agent 只跑一個 turn，不需要這些；用 `run_turn` 加一份空 history 就夠了 |
| 每個子 agent 一個 session 檔 | 要看一次完整的工作，得把好幾個檔對起來；`hare replay` 和 `hare trace` 也都要改成讀多個檔。帶 `agent` 欄位寫在同一個檔裡，時間順序自然就對 |
| 子 agent 的事件包成一個 `subagent.event` | 每個觀察者都要先拆開才能用，`cli/render.py` 的每個分支都要重寫一次。加一個欄位，原本的處理照樣能用 |
| 子 agent 繼承父對話的一部分（例如最後幾則） | 那就不是函式呼叫了：結果會依父對話的內容而不同，也會把父 agent 的 context 帶進來。父 agent 該把需要的寫進 `prompt` |
| 子 agent 的完整 history 回給父 agent | 失去委派最主要的好處：讓讀過的東西留在外面 |
| 背景子 agent 結束時，自動在下一個 turn 插入通知 | 要改 `AgentRunner` 和 `add_user_text`，而且模型可能根本不需要那個結果。先用 `agent_result` 拉；真的常常忘記拿，再加通知 |
| 派出子 agent 也要核准 | 見第 4.2 節 |
| 用 `allowed_tools` 以外的設定擋住孫 agent | 只要最深一層沒有 `agent` 工具，模型就看不到也叫不到。不提供，比提供了再拒絕更清楚 |

## 12. 測試

用會照劇本回覆的假 LLM（同一個實例，依 system prompt 分辨是哪個 agent），不打真的 API。

- **隔離**：子 agent 讀了一個檔，父 agent 的 history 只多一組 `tool_use` / `tool_result`，裡面只有子 agent 最後的文字。
- **輸入只有 prompt**：子 agent 收到的第一次 LLM 呼叫，`messages` 只有一則 user message，就是 `prompt`。
- **工具收窄**：每個角色的子 registry 的 `specs()` 等於「角色允許的 ∩ 父 agent 有的」；`--write off` 時 executor 沒有 `write_file`；用隨機的工具集合和角色組合驗證，下一層永遠是上一層的子集。
- **深度**：孫 agent 沒有 `agent` 和 `agent_result`；直接呼叫 `depth=2` 的 `Spawner.run` 得到 `ToolError`。
- **失敗**：第 4.4 節表上的每一列各一個測試。
- **取消**：取消父 turn，子 agent 發出 `turn.cancelled`，父 agent 那一呼叫得到 `INTERRUPTED`。
- **背景**：`wait=false` 回答還在跑，`wait=true` 拿到文字；超過 `max_background` 被拒絕；executor 不能用背景；子 agent 結束時，它的背景孫 agent 被取消；`AgentRunner.aclose()` 取消所有背景子 agent，而且它們的 `subagent.finished` 都寫進了 session 檔。
- **事件**：子 agent 的每個事件都帶著正確的 `agent`；`subagent.started` 和 `subagent.finished` 成對出現。
- **恢復**：派過子 agent 的 session 檔，恢復後的 history 和只有那個 tool_result 時相同；沒結束的背景子 agent 被補上 `outcome="lost"`；沒有 `agent` 欄位的舊檔照樣讀得進來。
- **核准**：兩個 agent 用同一個 `call_id` 同時等核准，各自的答案只送到自己；子 agent 裡選的 `allow_session` 對根 agent 也有效。
- **整合**：hare-core 上跑一次「executor 改檔，再派 reviewer 檢查」，TUI client 收到帶 `agent` 的事件並回答子 agent 的核准。
- `tests/unit/agent/tools/test_declarations.py` 的表格加上 `agent` 和 `agent_result`。

## 13. 實作步驟

1. ✅ `agent/subagents/roles.py`：`Role`、三個角色、prompt。
2. ✅ `agent/events.py`：`_Event.agent`、`SubagentStarted`、`SubagentFinished`；`TaggedSink`。舊檔讀取的測試。
   連同步驟 5 的「只重建根的事件」、步驟 8 的連線格式（`protocol/events.py`、`core/wire.py`、`WIRE_PROTOCOL.md`）
   和 `core/trace.py` 一起做了，見 14.2。
3. ✅ `agent/subagents/spawner.py`：前景的 `run`、工具收窄、深度。`agent/tools/agent.py` 的 `agent`（只有前景）。見 14.5。
4. ✅ `agent/approval.py` 和 `core/approvals.py`：`agent` 和新的 key；`protocol/commands.py` 的 `tool.approve`。
   連同三個 client 的 key、session 摘要和 turn 數，以及步驟 8 的本機提示標籤一起做了，見 14.6。
5. ✅ `agent/resume.py`：補上 `lost`（只重建根的事件已在步驟 2 完成）。見 14.7。
6. ✅ 背景模式：`start`、`result`、`aclose`、`agent_result`；`AgentRunner.aclose()` 接上。見 14.8。
7. ✅ `agent_setup.py`、`config.py`、`core/sessions.py`、`cli/commands/chat.py`：組裝、`AGENT_PROMPT`、`HARE_SUBAGENTS`。見 14.9。
8. ✅ `cli/render.py`、`cli/approval_prompt.py`、TUI：子 agent 的顯示（連線格式已在步驟 2 完成，本機提示的標籤已在步驟 4 完成）。見 14.10。
9. ✅ tool-safety.md 補「委派」一節（[6.3](tool-safety.md#63-委派effect-只算工具自己做的事)）；README 和 RUNBOOK 補用法（[RUNBOOK](../RUNBOOK.md#子-agent)）。

## 14. 實作時的決定

### 14.1 `TaggedSink` 不改已經有 `agent` 的事件

第 5 節原本讓每一層的 `Spawner` 都拿著根的 bus，孫 agent 的 `TaggedSink` 直接接在根的 bus 上。實作時改成：`TaggedSink`
只替還沒有 `agent` 的事件加上自己的路徑，已經有的原樣傳下去。這樣孫 agent 的 sink 可以接在子 agent 的 sink 上，
`Spawner` 只要拿著自己這一層的 sink，不必知道根的 bus 在哪裡。`last_stop_reason` 也只記自己的回覆，不會被孫 agent 的蓋掉。

`subagent.started` 和 `subagent.finished` 由派出的那一層自己建，建的時候就帶上自己的 `agent`（根是 `None`），
所以經過 `TaggedSink` 時不會被改。`SubagentStarted` 檢查 `id` 是 `agent` 自己的子 agent（`parent_path(id) == agent`），
寫錯的事件建不起來。

### 14.2 事件和讀事件的地方一起改

第 13 節原本把恢復（步驟 5）和連線格式（步驟 8）排在後面。實作步驟 2 時發現不能分開：

- `core/wire.py` 和 `core/trace.py` 用 `assert_never` 窮舉每一種事件，加了 `subagent.*` 不處理，mypy 就不過。
- `resume.py` 碰到不認識的事件會先 `settle()`，把上一則回覆還沒有結果的呼叫補成 INTERRUPTED。`subagent.started`
  出現在 `agent` 呼叫的 `tool.started` 和 `tool.finished` 之間，不先處理，恢復時那個呼叫的結果就會錯。
  背景子 agent 的 `subagent.finished` 可能出現在任何地方，同樣不能觸發 `settle()`。
- `resume.py` 不過濾子 agent 的事件，子 agent 的 `turn.started` 會把 session 的 turn 數改成 1，`llm.replied` 會混進 history。

所以步驟 2 一起做了：`is_root` 過濾、`subagent.*` 不觸發 `settle()`、連線格式的 `agent` 和兩個新事件、trace 的 `detail.agent`。
步驟 5 剩下補 `lost`，步驟 8 剩下顯示。在 spawner 接上之前沒有任何地方會發出帶 `agent` 的事件，所以這些改動不會改變現在的行為。

### 14.3 連線上每個 turn 事件都帶 `"agent": null`

`agent` 欄位的預設值是 `null`，但照樣寫出來，和 `truncated` 一樣，不靠「沒寫就是根」。client 和 hare-core 是同一個套件，
不用顧慮舊版 client 讀到多出來的欄位。

### 14.4 trace 裡子 agent 的 LLM 呼叫算在根的 step

`SessionTrace` 用最近的 `turn.started` 和 `llm.requested` 決定 LLM HTTP 紀錄屬於哪個 turn、哪個 step。子 agent 的這兩個事件不更新它，
否則根的下一次 LLM 呼叫會記到錯的 turn 上。代價是子 agent 的 HTTP 紀錄會算在派出它的那個 step。要分開，得讓 `on_llm_http`
知道是哪個 agent 呼叫的，等 spawner 接上時再看需不需要。

### 14.5 Spawner 和 `agent` 工具（步驟 3）

- **根的路徑是 `None`，不是 `""`。** 和事件的 `agent` 一致：根就是沒有路徑。深度從路徑算出來（`depth_of`），不另外存；
  建一個比 `MAX_DEPTH` 更深的 `Spawner` 直接 `ValueError`。
- **`Spawner` 拿的是自己這一層的 sink**，根是 session 的 bus，子 agent 是它的 `TaggedSink`（見 14.1），不是第 5 節寫的「根的 bus」。
- **父 agent 的 turn 從 `CURRENT_TURN` 來。** `subagent.started` 要寫父 agent 的 turn，但工具只拿得到 `ctx`。
  `ToolRegistry.run` 本來就知道 turn，所以和 `CURRENT_CALL_ID` 一樣，在執行工具時設一個 context variable。`run_turn` 不用改。
- **`TaggedSink` 也記 `steps` 和 `usage`**，`subagent.finished` 要用，而 `run_turn` 只回傳 message。兩個都只算子 agent 自己的事件，不含孫 agent 的。
- **`agent_setup` 還沒把 `agent` 給 session。** 工具已經在 `built_in_tools()` 裡（`is_idempotent` 和恢復會用到），
  但 `session_tools` 要等步驟 7 才加。在那之前沒有 session 拿得到它。
- **`agent` 還沒有 `background` 參數。** 步驟 6 才加，免得模型看到一個用了只會失敗的參數。
- **「可能已經改了東西」看實際拿到的工具。** 用完步數時，只有子 agent 真的拿到 `write_file` 或 `bash`，訊息才加上
  `CHECK_CHANGES`。`--write off` 而且沒有 bash 的 executor 什麼都改不了，不該這樣提醒。
- **`agent(...)` 規則比對整個角色名稱**，不支援萬用字元：`agent(exec*)` 不會擋 executor。角色只有三個，寫錯的規則應該什麼都不擋，而不是擋到沒想到的角色。
- **`Spawner` 不從 `agent/subagents/__init__.py` 匯出。** `spawner.py` 匯入 loop，loop 匯入工具，工具又經過這個 package 匯入角色，從 `__init__` 匯出會形成循環匯入。
- **核准標出是哪個 agent，是步驟 4 做的**，見 14.6。

### 14.6 核准（步驟 4）

- **包裝 approver 的是 `approval.tagged(approver, path)`**，不是 8.1 寫的 `lambda`。它和 `TaggedSink`（14.1）一樣，
  只替還沒有 `agent` 的請求補上路徑：孫 agent 的 approver 包著子 agent 的，請求先帶上 `1.1`，經過子 agent 那層時原樣傳上去。
  父 agent 沒有 approver 時，子 agent 也沒有，需要核准的呼叫照樣直接被拒絕。
- **「哪些呼叫在等」改成一組 `(agent, call_id)`，到處都一樣**：`PendingApprovals`、session 摘要、`cli/remote.py`、TUI、
  `cli/render.py` 記工具名稱的表。三個 client 共用 `protocol/events.py` 的 `CallKey` 和 `call_key(event)`。
  `AGENT_PATH` 搬到 `protocol/common.py`，因為 `tool.approve` 也要檢查它；`protocol/events.py` 再匯出一次，原本的匯入不用改。
- **一個 agent 的 turn 結束，只清掉它自己在等的呼叫。** 取消時不會有 `approval.resolved`，所以本來是 turn 一結束就全部清掉。
  前景子 agent 被取消時會先發出自己的 `turn.cancelled`，所以照 agent 清就夠了；背景子 agent（步驟 6）可能比派它的 turn 活得久，
  根的 turn 結束時不能把它的等待一起清掉。
- **session 的 turn 數只算根的 `turn.started`。** 子 agent 的 `turn.started` 都是 `turn=1`，`AgentRunner` 和 `cli/remote.py`
  原本看到就照單全收：下一個 turn 的編號會錯，`hare chat` 也會把子 agent 的 `turn.finished` 當成自己的 turn 結束，提早回來。
  現在還沒有 session 會派子 agent（步驟 7），所以這個問題還沒出現過；session 摘要也一起改了。
- **本機提示標在問題那一行**：`[agent 1.2] allow? [y] once …`，不是 8.2 寫的 `[1 reviewer] bash wants to run: …`。
  `cli/approval_prompt.py` 只讀答案，前面那幾行是 `cli/render.py` 印的，而 `ApprovalRequest` 也沒有角色。
  在描述那一行標出角色，等步驟 8 由 renderer 從 `subagent.started` 記下路徑對應的角色。
- **`TerminalApprover` 一次只問一個**，用一把 `asyncio.Lock`：兩個提示同時讀同一行，答案會給錯人。
  `hare chat` 透過 hare-core 時本來就一次問一個（`RemoteSession._until_ended`），不用改。

### 14.7 恢復時補上 `lost`（步驟 5）

- **沒結束的子 agent，它自己的 turn 也補上 `turn.failed`**，不只 6.5 寫的 `subagent.finished(outcome="lost")`。
  這樣 session 檔裡每個 `turn.started` 都有結尾，不論是哪個 agent 的。session 摘要、`cli/remote.py` 和 TUI 都靠
  turn 結束來清掉那個 agent 還在等的核准（14.6）。它沒結束的呼叫也照根的規則補上 `tool.finished`。
- **順序和取消時一樣，由深到淺。** 孫 agent 先結束，再來是子 agent 的 `agent` 呼叫和 turn，然後是子 agent 的
  `subagent.finished`，最後才是根等它的那個呼叫和根的 turn。讀 session 檔的人不會先看到呼叫有結果，之後才看到它等的子 agent 結束。
- **`closing_events` 改收整個 `Restored`**，不再只收一個 `OpenTurn`：要結束的不只一個 turn。`Restored.lost` 照開始的順序列出
  沒結束的子 agent（`LostSubagent`：它的 `subagent.started`、步數、用量、還開著的 turn）。`OpenTurn` 多一個 `agent`。
  根和子 agent 都用 `_Run` 記「最後一個 turn 開著沒、花了多少、有哪些呼叫沒結束」。
- **`lost` 的 `error` 是 `the process ended before this subagent did`**，和 turn 的 `PROCESS_ENDED` 同一種說法。
  `hare chat --local` 也能恢復 session，所以不寫「hare-core 重啟」。4.3 表上 `agent_result` 的那句話在步驟 6 另外決定，
  也要避開「hare-core」。
- **`steps` 和 `usage` 算到當機前為止**：它自己的 `llm.replied` 次數，和 `turn.failed` 一樣的用量加總。
  還沒開始 turn 就當掉的子 agent，`steps=0`、`usage` 是 `None`。
- **父 agent 已經結束、自己卻沒結束的子 agent，跟著根一起結束。** `Spawner` 不會寫出這種檔（子 agent 結束前會先收掉自己的背景孫 agent），
  但讀到了還是要補上，不然它永遠沒有 `subagent.finished`。
- **`events.agent_of(event)`** 給出事件屬於哪個 agent，沒有 `agent` 欄位的事件（`session.started`）是 `None`。`is_root` 改用它。

### 14.8 背景模式（步驟 6）

- **`run` 和 `start` 共用 `_prepare`（編號、建子 agent、發出 `subagent.started`）和 `_execute`（跑到結束、發出 `subagent.finished`）。**
  第 5 節第 7 步的「先收掉它自己的背景孫 agent，再發出 `subagent.finished`」在 `_end` 裡，前景和背景都一樣。
- **`result` 從 `subagent.finished` 回答。** Spawner 記下每個子 agent 的 `subagent.finished`，前景的也記，所以 `agent_result`
  對前景子 agent 也給出它當時的答案；這比回答「不認識」更有用，也不會出錯。不認識的 id 回答
  `you started no agent 7; you started: 1, 2.`（或 `you have started none.`），用模型的角度說「你」。
- **恢復後的 session 用 `earlier` 接上。** `Spawner(earlier=...)` 收這個 agent 在恢復之前派過的子 agent 的 `subagent.finished`
  （包括 `closing_events` 補上的 `lost`）：編號從它們之後接著算，session 檔裡的路徑不會重複；`agent_result` 也照樣回答它們。
  從 session 檔取出這些事件、交給根的 Spawner，是步驟 7 的組裝。
- **`lost` 的回答是 `agent 1 was lost when the session's process ended; start it again if you still need it.`**，
  不是 4.3 表上的「hare-core 重啟」（見 14.7）。
- **還沒開始跑就被取消的背景子 agent**（`start` 之後、它的 task 第一次執行之前就 `aclose`）沒有機會進到自己的 `try`。
  task 的 done callback 補上 `subagent.finished(outcome="cancelled")`，`steps=0`，也沒有 `turn.started`。
  這樣「每個 `subagent.started` 都有一個 `subagent.finished`」仍然成立。
- **`wait=true` 用 `asyncio.wait` 等，不用 `shield`**：`asyncio.wait` 被取消時只結束等待，不碰被等的 task，也不會把子 agent 的錯誤丟出來；
  答案一律從 `subagent.finished` 拿。
- **超過上限而被拒絕的 `start` 不佔編號**：檢查在 `_prepare` 之前。`max_background` 傳給子 Spawner，executor 派背景孫 agent 也有同樣的上限。
- **`AgentRunner.aclose()` 從 `tools.context.subagents` 找到根的 Spawner**，不必多一個參數。第 9 節「由外面建好 bus 交給 `AgentRunner`」仍是步驟 7。
- **步驟 7 要處理 `hare chat --local`**：它每個 turn 各跑一次 `asyncio.run`（`AgentRunner.wait` 的註解），`asyncio.run` 結束時會取消剩下的 task，
  背景子 agent 會在派出它的 turn 一結束就被取消。要嘛整個 chat 用同一個 event loop，要嘛 `--local` 不給背景模式。
- **背景子 agent 在 turn 之間發出的事件**：session 摘要的 `running` 只看根的 turn（14.6），所以背景子 agent 在跑時 overview 顯示 `idle`；
  trace 裡它的 LLM 呼叫算在根當時的 step（14.4）。顯示上怎麼標出「還有背景子 agent 在跑」，留給步驟 8（14.10）。

### 14.9 組裝（步驟 7）

- **`agent_setup.tool_registry(...)` 一次做完**：`session_tools`、有子 agent 時建根的 Spawner 放進 context、包成 `ToolRegistry`。
  hare-core 和 `hare chat --local` 都改用它，不必各自寫一次。第 9 節的 `spawner(...)` 沒有單獨出現。
- **`session_tools` 用參數 `subagents=True` 決定要不要給 `agent` 和 `agent_result`**，不看 `context.subagents`：
  Spawner 要先拿到這份工具清單才建得出來，那時 context 裡還沒有它。
- **bus 照第 9 節由外面建**：`AgentRunner(bus=...)`。runner 檢查它的 `last_seq` 和 `restored` 對得上，對不上就 `ValueError`，
  否則恢復的 session 的 seq 會重複。
- **恢復時接上之前的子 agent**：`Restored.subagents` 是 session 檔裡根的子 agent 的 `subagent.finished`；
  `resume.root_subagents(restored)` 再加上 `closing_events` 補上的 `lost`，交給根的 Spawner 當 `earlier`（14.8）。
  所以恢復後新派的子 agent 從下一個編號開始，session 檔裡的路徑不會重複，之前的結果也還拿得到。
- **`hare chat --local` 的根 Spawner 不能派背景子 agent**（`max_background=0`）：它每個 turn 各跑一次 `asyncio.run`，
  turn 結束時背景子 agent 會被取消（14.8）。改成整個 chat 用同一個 event loop 要重寫輸入和 Ctrl+C 的處理，不值得在這一步做。
  模型照樣看得到 `background` 參數，用了會得到 `this session cannot keep subagents running in the background; run the reviewer in the foreground.`。
  上限也傳給子 Spawner，所以 executor 在 `--local` 裡也不能派背景孫 agent。
- **`HARE_SUBAGENTS` 預設開**，新 session 的 `SessionSettings.subagents` 從它來；恢復的 session 照檔案記的值，
  舊檔沒有這個欄位就是 `false`（第 9 節）。連線上的 `session.started` 和 `session.resumed` 多一個 `subagents`。
  `session.create` 沒有對應的參數，由 hare-core 的 `HARE_SUBAGENTS` 決定；要讓 client 每個 session 自己選，之後再加。
- **`AGENT_PROMPT` 放在記憶內容之前**，和其他固定的工具說明放在一起，整個 session 不變，快取照樣有效。
- **子 agent 的 system prompt 結尾是 `memory.render()`**：使用者和專案的 HARE.md、記憶索引。工具的說明（`BASH_PROMPT` 等）不給子 agent，
  角色的 prompt 已經說了該怎麼用它的工具。
- **`Spawner.start` 先取得 event loop，才發出 `subagent.started`**：沒有 loop 時直接失敗，不會留下一個沒有結尾的 `subagent.started`。

### 14.10 顯示（步驟 8）

- **標籤是 `[路徑 角色]`**，例如 `[1.2 reviewer]`，縮排兩格乘上深度加一，所以子 agent 的行在派它的 `-> agent` 那行下面，孫 agent 再往右兩格。
  背景子 agent 的行會夾在別的 agent 的行之間，所以每一行都標，不只第一行。
- **子 agent 的 `turn.started`、`llm.replied`、`turn.finished/failed/cancelled` 不顯示**：它說的話和它每一步的 token 是它自己的事（7.4）。
  `subagent.finished` 顯示一次怎麼結束：`done in 3 steps` 加上它的答案（最多 `MAX_OUTPUT_LINES` 行），或 `failed after …`、`cancelled after …`、`lost: …`，
  再加一行 `subagent total`。失敗的原因只出現在這裡，不重複 `turn failed`。
- **`agent` 呼叫那一行寫角色和用途**：`-> agent reviewer: Review the diff`，背景的是 `-> agent reviewer (in the background): …`，不列出整段 prompt。
- **`TerminalRenderer.label(path)` 是標籤的唯一來源**：它從 `subagent.started` 記下角色（重播時 `remember` 也記）。
  `hare chat`（兩種模式）的核准提示和 TUI 都用它，所以提示上的標籤和輸出的一樣。還沒看過 `subagent.started` 時（例如那段事件已經離開 hare-core 的緩衝），標籤是 `[1.2]`。
  `TerminalApprover` 改成收 `label` 函式，`prompt_for` 收標籤而不是路徑；步驟 4 的 `[agent 1.2]` 不再用。
- **還有背景子 agent 在跑時，根的 turn 結束前多一行** `... still running in the background: [1 reviewer]`，只列根自己的子 agent。
  它們之後的行照樣出現，可能在下一個 turn 之前或之中。session 摘要的狀態不變（14.8 的 `idle`）：要在 overview 顯示，得改連線格式，現在不做。
- **TUI**：提示和狀態列說是誰要核准（`A tool call of [1 reviewer] waits for approval`）。
  順便修好一個步驟 4 留下的問題：以前只在「有沒有呼叫在等」改變時才更新提示，兩個呼叫在等、答完第一個時，提示還是第一個的工具。
  現在看最舊的那個呼叫有沒有換。
