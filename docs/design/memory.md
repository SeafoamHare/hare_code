# 記憶的分層：global、project、session

狀態：已實作（S6，分支 `S6`）。實作時改變或補充的決定，記在 [12. 實作時的決定](#12-實作時的決定)。用法見 [RUNBOOK](../RUNBOOK.md#指示檔)。

前提：一個 session 的 system prompt 由 `agent_setup.system_prompt` 每次重新組出來，不寫進 session 檔
（`SessionSettings` 的說明：「made again from these, by the code of the day」）；工具都聲明 `effect`、`idempotent`、`subject`
（[tool-safety](tool-safety.md)），由 `Policy` 判定放行、拒絕或問人（[tool-policy](tool-policy.md)）。

對應程式碼：新增 `agent/memory.py`（`Source`、`Memory`、`render`）、`agent/tools/memory.py`（`memory_read`、`memory_write`）；
修改 `config.py`（`instructions`、`memory_dir`）、`agent_setup.py`（`load_memory`、`system_prompt`）、`agent/policy.py`
（`SubjectKind` 多了 `memory`）、`agent/events.py`（`MemoryLoaded`）、`core/sessions.py`、`cli/commands/chat.py`、`core/wire.py`、
`protocol/events.py`。

## 0. 為什麼需要

| 現況 | 問題 |
|---|---|
| 每個 session 都從零開始，system prompt 只有固定的幾段 | 「這個專案用 `uv run pytest`、不要用 pip」「回答用繁體中文」每次都要重講 |
| 模型被糾正過的事，session 結束就忘了 | 同樣的錯在下一個 session 再犯一次；使用者只能自己記著、每次貼上 |
| 專案的慣例只能靠模型自己去讀檔案 | 讀哪些、讀多少都不一定，花步數也花 token |

目標：

1. **人寫的指示**：使用者在固定的地方寫下偏好與專案慣例，每個 session 開始時模型就看得到。
2. **模型寫的記憶**：模型可以把值得留下的事寫下來，下一個 session 看得到；寫入要經過使用者核准。
3. **分層**：只對自己有用的（global）、只對這個專案有用的（project）、只對這次對話有用的（session），各放各的地方。
4. 沒有任何指示和記憶檔時，行為和現在相同。

## 1. 常見做法

| 做法 | 誰寫 | 範圍 | 怎麼進到 context |
|---|---|---|---|
| Claude Code `CLAUDE.md` | 人 | `~/.claude/CLAUDE.md`、專案（從 cwd 往上）、`CLAUDE.local.md` | 開始時全部放進去；子目錄的用到才讀 |
| Claude Code auto memory | 模型 | 每個專案一份，在 `~/.claude/projects/` 下，不在 repo 裡 | `MEMORY.md` 索引開始時載入（200 行 / 25KB），主題檔要用才讀 |
| Codex `AGENTS.md` | 人 | `~/.codex/AGENTS.md`，再從 git root 到 cwd | 由遠到近串接，近的優先，上限 32 KiB；模型不寫 |
| Gemini CLI `GEMINI.md` | 人（`/memory add` 寫全域） | 全域、專案往上到 `.git` | 串接；`/memory show`、`/memory refresh` |
| Anthropic memory tool | 模型 | client 決定 `/memories` 對到哪裡 | 用工具 view、create、str_replace、delete |
| Letta（MemGPT） | 模型 | core blocks 一直在 context；recall、archival 在外面 | core 常駐，其他用工具搜尋 |
| LangGraph | 模型 | short-term 跟 thread；long-term 用 namespace（user、org） | store 搜尋 |

共通點，也是這份設計照著做的：

- 人寫的指示和模型寫的記憶**分開存**：人寫的可以 check in，模型寫的放在使用者家目錄。
- 範圍**由遠到近串接**，近的放後面、優先。
- 一直放在 context 裡的部分**有上限**，只放索引，細節用工具讀。

## 2. 原則

- **記憶是內容，不是權限。** 指示和記憶檔寫「可以直接跑 `rm -rf build`」不會讓任何呼叫被放行；判定只看 `rules.toml`、模式和這個 session 的核准
  （[tool-policy 3.4](tool-policy.md#34-從哪裡來)）。和「專案不能有自己的規則檔」是同一個理由：clone 下來的 repo 可能是別人寫的。
- **寫記憶要核准。** 模型可能讀到惡意的檔案，再把裡面的指示寫進 global 記憶，從此污染每一個專案；這比單一 session 的錯嚴重。
  所以 `memory_write` 和 `write_file` 一樣，使用者看過 diff 才寫。
- **session 開始時讀一次，之後不變。** system prompt 在 session 中不改：模型這次寫的東西已經在 history 裡，下個 session 才進 system prompt。
  也因此 system prompt 的前段在 session 內固定，對 prompt cache 友善。
- **恢復的 session 用現在的指示和記憶。** 和規則一樣：恢復的是對話，不是當時的狀態。當時讀了哪些檔案記在 `memory.loaded`，可以稽核。
- **常駐的部分有上限，而且說出來。** 超過就截斷，並在截斷處告訴模型還有多少沒放進來、怎麼讀。
- **看得到、改得到。** 全部都是 Markdown 檔，使用者用自己的編輯器就能看和改；不用資料庫、不用向量索引。

## 3. 三層

| 層 | 人寫的指示 | 模型寫的記憶 | 放什麼 |
|---|---|---|---|
| **global** | `~/.hare/HARE.md` | `~/.hare/memory/global/` | 使用者本人的偏好：語言、風格、習慣用的工具 |
| **project** | `<workspace>/HARE.md` | `~/.hare/memory/projects/<key>/` | 這個專案的事實和慣例，而且是讀程式碼不容易看出來的 |
| **session** | —— | —— | 不新增儲存：history、session 檔、任務清單就是這一層 |

### 3.1 session 層

這一層已經有了，S6 只是把它講清楚：

| 東西 | 是什麼 | 在哪裡 |
|---|---|---|
| history | 模型看到的對話，只會變長（`agent/messages.py`） | 記憶體；session 檔可以重建（[session-resume](session-resume.md)） |
| 任務清單 | 這次工作的進度（[tasks](tasks.md)） | `task_dir/<session>` |
| `allow_session` | 這次 session 記住的放行 | `Policy`，不恢復 |

「這次做到哪裡」屬於任務清單，不屬於記憶；模型被告知不要把進度寫進記憶（[5.3](#53-給模型的說明)）。
history 太長時的壓縮不在這份文件裡（[8](#8-不涵蓋的部分)）。

### 3.2 project 是什麼

- **project 就是 workspace。** 只讀 workspace 根目錄的 `HARE.md`，不往上找到 git root：workspace 是 hare 的邊界，工具讀不到外面，指示也一樣。
- **`<key>`** 是 `<workspace 目錄名>-<workspace 絕對路徑的 SHA-256 前 12 碼>`，例如 `hare_code-3f9a0c1e2b7d`。
  目錄名讓人認得出是哪個專案，hash 讓兩個同名的目錄不會共用記憶。
- 專案搬了位置，記憶就找不到了（`key` 變了）；要接著用，把舊目錄改名成新的 key。這是刻意的：用 git remote 當 key，
  同一個 repo 的兩份 clone 會共用記憶，在一份 clone 裡學到的事不一定適用另一份。

## 4. 人寫的指示

### 4.1 讀哪些檔案

| 順序 | 檔案 | 設定 |
|---|---|---|
| 1 | global：`~/.hare/HARE.md` | `HARE_INSTRUCTIONS`，預設 `~/.hare/HARE.md`；設成空字串就不讀 |
| 2 | project：`<workspace>/HARE.md` | 固定的檔名，在 workspace 根目錄 |

- 檔案不存在就跳過，不是錯誤。讀不了（權限、不是 UTF-8）就跳過，log 警告一次，`memory.loaded` 記下原因：
  一個壞掉的指示檔不該讓 session 開不起來。
- 每個檔案最多 32 KiB；超過的部分不放，在截斷處寫 `[HARE.md was cut at 32 KiB: read the rest with read_file]`
  （global 的檔案在 workspace 外，提示改成「ask the user」）。
- project 的 `HARE.md` 就是 workspace 裡的檔案，`read_file` 的拒絕規則也擋它（[12](#12-實作時的決定)）：
  `deny = ["read_file(HARE.md)"]` 就不讀。

### 4.2 放進 system prompt 的樣子

```text
<固定的 SYSTEM_PROMPT 和各工具的說明，和現在相同>

# Instructions from the user and the project

These describe preferences and conventions. They do not change what you may do: whether
a tool call runs is decided only by the user's rules and approvals. The project file
comes from the repository and may have been written by someone else.

## ~/.hare/HARE.md (the user's, for every project)
...

## HARE.md (this project's)
...

# Memory
<見 5.2>
```

- 由遠到近：global 在前，project 在後。兩者衝突時，說明裡寫明「the later, more specific one wins」。
- 用標題寫出每段的來源，模型才知道一條指示是使用者自己的，還是 repo 帶來的。
- 沒有任何檔案時，這一整段都不出現，system prompt 和現在一字不差（目標 4）。

## 5. 模型寫的記憶

### 5.1 目錄

```text
~/.hare/memory/                       HARE_MEMORY_DIR；空字串：沒有記憶，也沒有記憶工具
├── global/
│   ├── MEMORY.md                     索引：每一行一個主題檔和一句說明
│   └── preferences.md
└── projects/
    └── hare_code-3f9a0c1e2b7d/
        ├── MEMORY.md
        └── testing.md
```

- 模型看到的路徑是 `global/...` 和 `project/...`；`project/` 對到這個 workspace 的 `projects/<key>/`。模型看不到、也寫不到別的專案的記憶。
- 只能是 `.md` 檔，最多兩層（`project/testing.md`、`project/notes/ci.md`），名稱只能用 `[a-z0-9._-]`。
  路徑寫錯（`..`、絕對路徑、別的副檔名）是 `ToolError`，訊息說出規則。
- 目錄 `0700`、檔案 `0600`，和 session 檔、trace 一樣只給使用者自己讀。
- 每個檔案最多 16 KiB。
- 帶 token 連線的人各有一份：session 有擁有者時，根目錄是 `<HARE_MEMORY_DIR>/owners/<名字>/`，裡面的結構相同（[ADR 0014](../adr/0014-sessions-have-an-owner.md)）。

### 5.2 放進 system prompt 的部分

只放兩個 `MEMORY.md` 索引，global 在前、project 在後，各最多 200 行、16 KiB；主題檔要用 `memory_read` 讀。

```text
# Memory

Notes you wrote in earlier sessions, through memory_write. Read a topic file with
memory_read before you rely on it.

## global/MEMORY.md
- preferences.md: answers in Traditional Chinese; prefers small commits
...

## project/MEMORY.md
- testing.md: run tests with `make verify`, not pytest directly
...
```

索引不存在時，那一段寫 `(empty)`，模型才知道可以建立它。記憶工具不在這個 session 時（`HARE_MEMORY_DIR=""`），整段 `# Memory` 都不出現。

### 5.3 給模型的說明

有記憶工具時加進 system prompt，和 `BASH_PROMPT`、`WRITE_PROMPT` 同一種寫法：

```text
You have a memory that lasts between sessions: memory_read and memory_write. Save a note
when the user corrects you or tells you something that will still be true next time:
global/ for the user's own preferences, project/ for facts about this project that the
code does not show. Do not save what this session is doing (that is the task list),
what you can read from the code, or any secret. Keep MEMORY.md as a short index, one
line per topic file. Every write is shown to the user, who may refuse it.
```

### 5.4 工具

分成兩個工具，因為 `effect` 是整個工具的承諾（[tool-safety 2.2](tool-safety.md#22-effect會影響什麼)）：讀不該被問，寫一定要問。

| 工具 | 輸入 | `effect` | `idempotent` | `subject` |
|---|---|---|---|---|
| `memory_read` | `path`：檔案或目錄（`global`、`project/`、`project/testing.md`） | `READ` | `True` | `memory` 種類的路徑 |
| `memory_write` | `path`、`command`：`create`（整個檔案，`content`）、`str_replace`（`old`、`new`，`old` 要剛好出現一次）、`delete` | `SYSTEM` | `False` | 同上 |

- `memory_read` 讀目錄時列出檔案和大小；讀檔時回傳整個檔案，原樣，不加行號（[12](#12-實作時的決定)）。
- `memory_write` 宣告 `SYSTEM`：它改的是 workspace 外、會留到之後每個 session 的檔案，表上最接近的就是 `SYSTEM`。
  不新增 `Effect` 等級：`WORKSPACE` 和 `SYSTEM` 的處理相同（都要問），多一級只是多一個名字。
- 不是 idempotent：`str_replace` 做第二次會失敗，`create` 在兩次之間可能被別人改過；沒把握就當不是（[tool-safety 2.3](tool-safety.md#23-idempotent重做一次安不安全)）。
- `describe` 和 `write_file` 相同：顯示 diff，並記下檔案原本的 SHA-256；核准期間檔案被改過（例如另一個 session 也寫了同一個檔）就不寫，
  訊息和 `write_file` 一樣。寫入是原子的（暫存檔再 rename）。
- `delete` 只刪檔案，不刪目錄；空了的目錄留著。刪掉一個主題檔時，模型應該一起更新索引，工具本身不檢查。

### 5.5 判定

沿用 [tool-policy 第 2 節](tool-policy.md#2-判定順序)，不加新的步驟：

- `memory_read` 是 `READ`，放行，不發核准事件。
- `memory_write` 沒有自己的模式，所以一律問人，除非有放行規則。
- `Subject` 新增種類 `memory`，比對方式和 `path` 相同（glob，`*` 不跨 `/`），但路徑是相對於記憶的根：

```toml
# ~/.hare/rules.toml
allow = ["memory_write(project/**)"]   # 專案的記憶不問
deny  = ["memory_write(global/**)"]    # 不讓模型改全域的記憶
```

- 沒有新的內建規則：記憶目錄裡沒有 `.env`，也沒有不能寫的東西。
- `allow_session` 記住的是 `(memory_write, project/testing.md)`，和 `write_file` 一樣以檔案為單位。

## 6. 記下載入了什麼：`memory.loaded`

在 `session.started` 或 `session.resumed` 之後、第一個 turn 之前，有找到任何檔案時寫一筆：

```python
class MemorySource(_Model):
    layer: Literal["global", "project"]
    kind: Literal["instructions", "memory"]
    path: str  # 實際的路徑；家目錄寫成 ~，session 檔裡不留使用者名稱
    size: NonNegativeInt  # 整個檔案的位元組數
    sha256: str | None  # None：不存在或讀不了
    truncated: bool
    error: str | None  # 讀不了的原因


class MemoryLoaded(_Model):
    type: Literal["memory.loaded"] = "memory.loaded"
    sources: tuple[MemorySource, ...]  # 至少一個
```

- 只記來源和 hash，不記內容：內容可能很長，也可能有使用者不想留在 session 檔裡的東西；要看當時的內容，對照 hash 找版本。
- 不放進 `SessionSettings`：settings 是「重建這個 session 需要的東西」，指示和記憶是每次重新讀的。
- 恢復 session 時，舊的 `memory.loaded` 照常讀過、不使用（`resume.py` 只需要認得這個 type）。
- 透過 `core/wire.py` 轉成 wire event `memory.loaded`；`hare chat` 開始時印一行，`hare tui` 和 `hare replay` 照同樣的方式顯示：

```text
memory: ~/.hare/HARE.md, HARE.md (cut), project/MEMORY.md
! memory: ~/.hare/other.md not read: not UTF-8 text
```

- trace 照常記下這個事件，只記路徑、大小、是否截斷和錯誤。

## 7. 程式結構

```python
# agent/memory.py：純函式，不讀環境變數，不知道 Config
@dataclass(frozen=True, slots=True)
class Source:
    layer: Literal["global", "project"]
    kind: Literal["instructions", "memory"]
    path: Path
    text: str | None  # 已截到上限；None：不存在或讀不了
    size: int = 0  # 整個檔案的，給 memory.loaded
    sha256: str | None = None
    truncated: bool = False
    error: str | None = None  # 讀不了的原因；不存在不算錯


@dataclass(frozen=True, slots=True)
class Memory:
    """一個 session 開始時讀到的指示和記憶索引。"""

    sources: tuple[Source, ...]
    root: Path | None  # 模型的記憶目錄；None：沒有記憶工具
    project_key: str

    @property
    def project_dir(self) -> Path | None: ...  # root / "projects" / project_key

    @classmethod
    def load(
        cls, *, instructions: Path | None, memory_dir: Path | None, workspace: Path
    ) -> "Memory": ...

    def render(self) -> str: ...  # 4.2 和 5.2 的文字；什麼都沒有時是 ""
    def event(self) -> MemoryLoaded: ...  # 第 4 步


def project_key(workspace: Path) -> str: ...
```

- `config.py`：`instructions: Path | None`（`HARE_INSTRUCTIONS`）、`memory_dir: Path | None`（`HARE_MEMORY_DIR`，第 5 步），預設和空字串的意思同 `rules`。
- `agent_setup.load_memory(instructions, workspace, rules) -> Memory`；`system_prompt(..., memory: Memory | None)` 把 `memory.render()`
  接在固定段落後面，有記憶工具時再加 5.3 的說明。
- `ToolContext` 新增 `memory: Memory | None`；`memory_read`、`memory_write` 只在 `memory.root` 不是 `None` 時註冊，和任務工具相同。
- hare-core 在 `session.create` 和 `session.resume` 時呼叫 `load_memory`，讀的是 hare-core 那個使用者的 `~/.hare`：
  `serve` 把 `config.instructions` 交給 `SessionRegistry(instructions=...)`，和 `rules` 一樣；
  `hare chat --local` 在開始時呼叫。和規則不同，記憶是每個 session 讀一次，不是啟動時讀一次：每個 session 的 workspace 不同，
  而且模型會在兩個 session 之間寫記憶。
- `session.create` 不能指定指示檔或記憶目錄：和規則一樣，client 不能替 session 換掉使用者的設定。

## 8. 不涵蓋的部分

- **history 的壓縮（compaction）。** history 接近 context 上限時摘要舊的部分。這是 session 層的另一件事，留到下一個階段：見 [compaction](compaction.md)。
- **子目錄的 `HARE.md`**，以及從 workspace 往上找。等真的有 monorepo 的需要再做。
- **讀 `AGENTS.md`、`CLAUDE.md`。** 只認 `HARE.md`；要沿用，`HARE.md` 裡寫一行「see AGENTS.md」讓模型自己去讀。
- **關掉 project 的 `HARE.md` 的開關。** 有需要再加 `HARE_PROJECT_INSTRUCTIONS=off`。
- **`hare memory` 指令或 TUI 的 `/memory`。** 檔案都在固定的地方，用編輯器看和改。
- **在 session 中重讀。** 使用者改了 `HARE.md`，下一個 session 才生效。
- **自動整理記憶**（合併重複、刪掉過時的）。由模型在寫的時候自己維護索引。

## 9. 考慮過但沒採用

| 做法 | 沒採用的原因 |
|---|---|
| 一個 `memory` 工具，用 `command` 分讀寫（Anthropic memory tool 的形狀） | `effect` 是整個工具的承諾，讀也會被問；分兩個工具，讀不問、寫一定問 |
| 模型的 project 記憶放在 repo 裡（`.hare/memory/`） | 會被 commit、被別人 clone 下來；別人的 repo 可以用它把指示塞給模型 |
| 指示檔從 workspace 往上找到 git root | 讀到 workspace 以外的檔案；workspace 是 hare 唯一的邊界 |
| 用 git remote 當 project 的 key | 同一個 repo 的兩份 clone、不同分支共用記憶；沒有 remote 的目錄也要另外處理 |
| 向量資料庫、語意搜尋（Letta archival、LangGraph store） | 現在的量用不到；檔案加索引人看得懂、改得動，也比較適合學習 |
| 記憶寫入不必核准，事後才給使用者看 | 污染的 global 記憶會影響之後每個 session；寫進去之前攔下來成本最低 |
| `memory_write` 有自己的模式（`--memory ask\|allow\|off`） | 規則已經能做到「專案的不問、全域的問」，模式只能整個工具一起放；`off` 用 `HARE_MEMORY_DIR=""` |
| 新增 `Effect.MEMORY` | 處理方式和 `WORKSPACE`、`SYSTEM` 相同，多一級沒有改變任何判定 |
| 記憶內容寫進 session 檔 | 可能很長、可能有敏感內容；記 hash 就能稽核 |
| session 中寫了記憶就更新 system prompt | prompt cache 失效；寫的內容已經在 history 裡 |

## 10. 測試

- `test_memory.py`：
  - 載入順序 global → project；不存在的檔案跳過；讀不了的檔案記下 `error`、session 照常開始。
  - 32 KiB、200 行、16 KiB 的截斷與提示文字；剛好在上限時不截斷。
  - 什麼都沒有時 `render()` 是 `""`，`system_prompt` 和現在相同。
  - `project_key`：同名不同路徑的 key 不同；同一個路徑每次相同。
  - `HARE_MEMORY_DIR=""` 時沒有 `# Memory` 段落。
- `test_memory_tools.py`：
  - 路徑規則：`..`、絕對路徑、非 `.md`、超過兩層、大寫或空白都是 `ToolError`；`project/` 對到這個 workspace 的 key。
  - `create`、`str_replace`（零次、兩次以上出現都失敗）、`delete`；檔案大小上限；檔案權限 `0600`。
  - 核准期間檔案被改過就不寫。
  - `memory_read` 不發核准事件；`memory_write` 會問；`memory_write(project/**)` 的放行規則和 `global/**` 的拒絕規則。
- `test_policy.py`：`memory` 種類的 subject 用路徑 glob 比對。
- `test_config.py`：`HARE_INSTRUCTIONS`、`HARE_MEMORY_DIR` 的預設、空字串、`~` 展開。
- `test_resume.py`：有 `memory.loaded` 的 session 檔可以恢復；恢復時讀的是現在的檔案，並寫一筆新的 `memory.loaded`。
- `test_sessions.py`（hare-core）：兩個不同 workspace 的 session 各自看到自己的 project 記憶。
- 測試和 e2e 都設 `HARE_INSTRUCTIONS=""`、`HARE_MEMORY_DIR=""`，不讀跑測試那個人的 `~/.hare`；需要時指到暫存目錄。

## 11. 實作步驟

1. 這份文件。
2. `agent/memory.py`：`Source`、`Memory.load`、`render`、`project_key`；`test_memory.py`。
3. `config.py` 的 `instructions`；`agent_setup.load_memory` 和 `system_prompt(memory=...)`；接上 hare-core 和 `hare chat --local`。
   到這一步，人寫的指示就會出現在 system prompt 裡；RUNBOOK 加「指示檔」一節。
4. `MemoryLoaded` 事件、`resume.py` 認得它、`core/wire.py` 和 `protocol/events.py`；三個 client 顯示一行。
5. `config.py` 的 `memory_dir`；`SubjectKind` 加 `memory`；`memory_read`、`memory_write` 和 5.3 的說明；`test_memory_tools.py`。
6. RUNBOOK 的「指示檔」之後加「模型的記憶」，README 加「指示與記憶」；`make docs` 重新產生 `WIRE_PROTOCOL.md`。

## 12. 實作時的決定

- **連到 workspace 外面的 project `HARE.md` 不讀。** `HARE.md` 是符號連結、指到 workspace 以外時，記成 `error="it links outside the workspace"`：
  否則一個 repo 可以用 `HARE.md -> ~/.ssh/id_rsa` 把那個檔案放進 system prompt，送給 LLM 供應商。連到 workspace 裡面的照讀，
  所以 `ln -s AGENTS.md HARE.md` 就能沿用別的工具的指示檔。
- **不是一般檔案就不讀**（目錄、FIFO），`error="not a regular file"`：FIFO 會讓讀取卡住，session 就開不起來。
- **`Source` 帶著整個檔案的 `size` 和 `sha256`。** 讀的時候一次算好，第 4 步的 `memory.loaded` 直接用，不用再讀一次；
  檔案再大也只留前面上限內的位元組在記憶體裡。第 6 節的欄位也從 `bytes` 改名成 `size`，兩邊同名。
- **截斷停在完整的一行，也不切斷字元。** 先取上限內的位元組，被切到一半的 UTF-8 字元丟掉；有換行時再退回最後一個換行。
  索引先看位元組、再看行數，提示寫的是實際碰到的那個上限（`200 lines` 或 `16 KiB`）。
- **空白的指示檔等於沒有**：不出現標題，`render()` 仍然可以是 `""`。空白的索引寫 `(empty)`，和不存在相同。
- **讀不了的索引寫 `(could not be read: <原因>)`**，不寫 `(empty)`：模型不該以為那裡是空的，然後建立一個新的蓋掉它。
- **路徑的 `~`** 用 `Path.home()` 判斷，只用在顯示；`Source.path` 留著原本的路徑。
- **`read_file` 的拒絕規則也擋 project 的 `HARE.md`。** 它就是 workspace 裡的檔案；若不檢查，`HARE.md -> .env` 會讓內建的
  `read_file(**/.env)` 形同虛設。`Memory.load(rules=...)` 用解析後的路徑比對 `read_file` 的拒絕規則，擋下的記成
  `error="denied by rule read_file(**/.env)"`。使用者想不讀某個 repo 的指示，也可以寫 `deny = ["read_file(HARE.md)"]`，
  第 8 節的開關因此暫時不需要。只看拒絕規則：放行規則和模式只決定要不要問，和讀不讀無關。這修改了 4.1「規則不影響它」的說法。
- **`memory_dir` 延到第 5 步**（已完成）。 有記憶目錄就會出現 `# Memory` 段落，說明裡提到 `memory_write`；工具第 5 步才有，
  先放進去會讓模型呼叫不存在的工具。所以第 3 步的 `load_memory` 一律傳 `memory_dir=None`，`HARE_MEMORY_DIR` 和工具一起加。
- **`SessionRegistry` 收 `instructions`，不從 `config` 讀。** 和 `rules` 相同：hare-core 的 `serve` 交給它，
  直接 `SessionRegistry(Config(...))` 的測試就不會讀到跑測試那個人的 `~/.hare/HARE.md`（`Config()` 的預設指向它）。
  `hare chat --local` 照常從 `config.instructions` 讀，測試的 `home` fixture 把 `HARE_INSTRUCTIONS` 設成空字串。
- **`load_memory` 收 `instructions` 這個路徑，不收整個 `Config`**：`SessionRegistry` 手上的是路徑，`hare chat --local` 傳
  `config.instructions`，兩邊不必各自造一份 `Config`。

- **什麼都沒找到時不寫 `memory.loaded`。** 「找到」是讀到了或讀不了；不存在的檔案不算。這樣沒有指示檔的 session，
  session 檔和每個 client 的輸出都和以前一字不差，既有的測試和使用者看到的東西都不變。稽核時，沒有這一筆就表示什麼都沒讀。
- **`sources` 只放找到的檔案**，不放不存在的：「沒有 `~/.hare/HARE.md`」不是值得記下的事。
- **`session.create` / `session.resume` 的回覆多了 `opened_seq`**：這次寫下的 `session.started` 或 `session.resumed` 的 seq。
  `memory.loaded` 在 session 建好時就發出了，比 client 訂閱還早；原本 `hare chat` 訂閱時不 replay，看不到它。
  現在 `hare chat` 用 `since_seq=opened_seq` 訂閱：看得到開場之後的事件（`memory.loaded`），看不到之前的（恢復的 session 的舊對話）。
  `hare chat --local` 用 `AgentRunner.opening_seq` 做同一件事。`hare tui` 本來就用 `since_seq=0`，不用改。
- **`AgentRunner` 多了 `memory=`**，在 `opening` 之後立刻發出，和 `opening` 一樣在任何 turn 之前。
- **畫面上的名稱**：全域的指示檔顯示路徑，專案的顯示 `HARE.md`，記憶索引顯示 `global/MEMORY.md`、`project/MEMORY.md`；
  截斷的加 `(cut)`。原本設計的 `(12 lines)` 沒做：事件不帶行數，為了顯示多加一個欄位不划算。

- **RUNBOOK 分成「指示檔」和「模型的記憶」兩節**，不合成一節「指示與記憶」：兩者的設定、誰寫、要不要核准都不同，
  分開寫，`HARE_INSTRUCTIONS` 和 `HARE_MEMORY_DIR` 各自連到自己的一節。README 用一節「指示與記憶」把兩者一起介紹。
- **`memory_read` 回傳原文，不加行號。** 和 `read_file` 不同：記憶檔最多 16 KiB，整個回傳就好；`str_replace` 要的 `old`
  是檔案裡的原文，加了行號，模型容易把行號一起抄進 `old`。
- **`MEMORY.md` 是唯一不必小寫的名稱**，而且只能直接放在 `global/`、`project/` 底下；`project/notes/MEMORY.md` 不行。
- **`create` 也能取代既有的檔案**，回覆是 `replaced project/testing.md: 3 lines -> 4 lines`。記憶檔不像 workspace 的檔案，
  沒有「先讀過才能覆寫」的理由：核准時的 diff 已經把舊內容給人看了。
- **寫完提醒索引。** 新建或刪除主題檔時，回覆加一句 `List it in project/MEMORY.md if it is not there` /
  `Take it out of project/MEMORY.md if it is listed there`；寫的是 `MEMORY.md` 本身時不加。工具本身仍然不檢查索引。
- **寫 `global/` 時多一個警告**：`global memory: every later session of every project starts with it`，核准畫面上看得到。
- **連到記憶目錄外面的路徑一律拒絕**（`... links outside the memory directory`），讀寫都一樣；和 project `HARE.md` 的理由相同。
- **目錄從記憶的根往下逐層建立，都是 `0700`。** `Path.mkdir(parents=True)` 只給最後一層 `mode`，中間的用預設權限，
  所以自己一層一層建；根的上一層（`~/.hare`）不是記憶的，照預設建立。檔案用 `write_file` 的原子寫入（改名為 `replace_file` 公開）。
- **沒人能核准時，訊息讓模型停手，也不建議放行 `global/`。** `memory_write` 沒有模式，所以不能像 `--write allow` 那樣整個打開。
  第一版的訊息只說「用規則放行，例如 `memory_write(project/**)`」；用真模型（NIM）試時，模型把範例改成它需要的路徑，
  建議使用者加 `allow = ["memory_write(global/**)"]`：正是這份設計最要擋的一條。（它還寫了第二個檔 `global/MEMORY.md`，
  但那是和第一個寫入在同一個回覆裡一起送出的，它還沒看到拒絕；這種情況訊息管不到，第二個寫入一樣被拒絕。）
  訊息同時給模型和人看，所以現在說清楚三件事：這個 session 的每一次記憶寫入都會被拒絕，之後的回覆不要再試，改成告訴使用者想記什麼；
  要核准就在終端機用 `hare chat` 或 `hare tui`；規則可以放行 `project/**`，全域的筆記會影響每個專案，一次一次核准。
  核准提示的 `[a]` 寫成 `writes to this memory file for the session`；`hare tui` 改用同一個 `prompt_for`，不再自己判斷是哪個工具。
- **避開循環 import。** `agent/llm.py` 匯入工具套件，而 `agent/memory.py` 要用 `agent/events.py`（它匯入 `llm`）；
  記憶工具又要匯入 `agent/memory.py`。所以 `ToolContext.memory` 的型別只在 `TYPE_CHECKING` 時匯入，
  `Memory.event()` 在函式裡才匯入 `agent.events`。

## 參考

- [Claude Code: memory](https://code.claude.com/docs/en/memory)
- [Codex: Custom instructions with AGENTS.md](https://developers.openai.com/codex/guides/agents-md)
- [Claude: memory tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool)、[Anthropic: context management](https://www.anthropic.com/news/context-management)
- [Letta: agent memory & architecture](https://docs.letta.com/guides/agents/architectures/memgpt)
- [LangGraph: memory](https://docs.langchain.com/oss/python/concepts/memory)
