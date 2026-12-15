# 任務清單：AI 自己列任務，一邊做一邊更新

狀態：已實作。用法與故障排查見 [RUNBOOK](../RUNBOOK.md#任務清單)。

S3 的目標：遇到多步驟的工作，AI 先把它拆成任務，做的過程中自己標出進度。任務可以互相依賴，依賴規則有明確的決定，並且有測試保護。

對應程式碼：新增 `agent/tasks/`（`model.py`、`rules.py`、`store.py`）和 `agent/tools/tasks.py`；修改 `agent/tools/base.py`（`ToolContext.tasks`）、`agent/tools/__init__.py`（`task_tools()`）、`agent_setup.py`（`task_store`、`session_tools`、`system_prompt`）、`config.py`（`task_dir`）、`core/sessions.py`、`cli/commands/chat.py`。

## 0. 為什麼需要

| 現況 | 問題 |
|---|---|
| 工具只有 `read_file` | 模型的計畫只存在它自己的回覆裡，步驟一多就會忘掉、重複做，或者沒做完就宣布完成 |
| 進度只能從對話裡推測 | 使用者和 TUI 都看不出「做到第幾步、還剩什麼」 |
| 沒有「先做 A 才能做 B」的概念 | 模型可能先做了依賴別人的步驟，事後才發現前提沒有完成 |

目標：

1. 四個工具：建立、讀取、更新、列出任務。
2. 一個任務一個 JSON 檔，可以直接用 `cat` 和 `jq` 查看。
3. 依賴規則由第 3 節的四條不變量決定，所有細節都從這四條推出。
4. 每條規則都有測試，另外用隨機操作序列驗證不變量不會被破壞。

## 1. 原則

- **清單屬於 session，不屬於 workspace。** 這是 AI 自己的工作筆記，不應該寫進使用者的 repo，也不應該被 git 追蹤。
- **`agent/` 不認識 `Config`。** 存放位置由 `core/` 或 `cli/` 決定，建好 `TaskStore` 之後注入。`tests/unit/agent/test_dependencies.py` 會繼續守住這條邊界。
- **一個事實只存一份。** 依賴只存 `blocked_by`；`blocks` 在讀取時推導。每次修改只寫一個檔。
- **規則是純函式。** 不碰檔案也不碰時間，只看「改之前的所有任務」和「改之後的這一個任務」，所以可以獨立測試。
- **錯誤訊息是寫給模型看的。** 訊息要說出違反了什麼、牽涉哪些任務，讓模型能自己修正後重試。這和 `ToolError` 原本的約定相同。
- **不默默跳過。** 讀不懂的檔案會直接報錯並寫出檔名，不會當作不存在。

## 2. 存放與資料模型

### 2.1 位置

```text
<task_dir>/<YYYYmmdd-HHMMSS>-<session_id>/   hare-core 的 session
<task_dir>/<YYYYmmdd-HHMMSS>-<pid>/          hare chat --local
    1.json
    2.json
    ...
```

- `task_dir` 由 `Config.task_dir`（環境變數 `HARE_TASK_DIR`）決定，預設是 `~/.hare/tasks`。設成空值時關閉任務功能：任務工具不會出現在工具清單裡。
- 目錄名稱加上時間前綴，和 session 錄影檔的命名一致。hare-core 重啟後 session id 可能重複，加上時間就不會讓兩個 session 共用一份清單。
- 目錄在第一次建立任務時才產生，沒用到任務的 session 不會留下空目錄。
- session 關閉後檔案保留，它就是這段工作的紀錄。

### 2.2 一個檔

`<id>.json`：

```json
{
  "version": 1,
  "id": "3",
  "subject": "Add TaskStore",
  "description": "Atomic writes, id allocation, refuse unreadable files.",
  "active_form": "Adding TaskStore",
  "status": "pending",
  "blocked_by": ["1", "2"],
  "created_at": "2026-12-14T10:00:00.000+08:00",
  "updated_at": "2026-12-14T10:00:00.000+08:00"
}
```

| 欄位 | 型別 | 說明 |
|---|---|---|
| `version` | `1` | 格式版本。讀到不認識的版本時報錯 |
| `id` | 正整數的字串 | 和檔名相同；不同就是壞檔 |
| `subject` | 1–200 字元 | 一句話說明要做什麼，用祈使句 |
| `description` | 0–10000 字元 | 細節、完成條件 |
| `active_form` | 1–200 字元 | 進行中時顯示的現在進行式，例如 "Adding TaskStore"。建立時沒給就用 `subject` |
| `status` | `pending` \| `in_progress` \| `completed` | 見第 3 節 |
| `blocked_by` | id 的陣列 | 排序、不重複。要先完成這些任務才能開始這個 |
| `created_at`, `updated_at` | 帶時區的 datetime | |

在 `agent/tasks/model.py` 定義成 pydantic model，設定 `strict`、`frozen`、`extra="forbid"`，風格和 `agent/events.py` 一樣。

### 2.3 `TaskStore`（`agent/tasks/store.py`）

```python
class TaskStore:
    def __init__(self, directory: Path, *, clock=..., max_tasks: int = 200) -> None: ...

    async def create(self, *, subject, description="", active_form=None, blocked_by=()) -> Task: ...
    async def get(self, task_id: str) -> Task: ...
    async def update(self, task_id: str, change: TaskChange) -> UpdateResult: ...
    async def list_tasks(self) -> tuple[Task, ...]: ...  # 依 id 的數值排序
    async def snapshot(self) -> dict[str, Task]: ...  # 一次讀出全部，task_get 推導 blocks 用
```

`UpdateResult` 是更新後的任務，加上因為這次修改而變成可以開始的任務（`newly_unblocked`）。

| 決定 | 做法 |
|---|---|
| 配號 | 目錄中最大的 id 加 1。因為不提供刪除，編號不會被重複使用 |
| 寫入 | 先寫 `.<id>.json.tmp`。新任務用 `os.link` 接上，已經有同名檔就失敗，絕不覆蓋；修改用 `os.replace` 換上去。不論成功或失敗，暫存檔都會刪掉，也不會留下寫到一半的檔 |
| 讀取 | 每次操作都重新讀整個目錄，不在記憶體裡留快取。檔案才是唯一的事實，有人手動改了也看得到 |
| 並行 | 每個 store 一把 `asyncio.Lock`。目前一個 session 同時只跑一個 turn，工具也是依序執行；等到 `read_only` 工具可以並行時，這把鎖讓寫入仍然依序進行 |
| 阻塞 IO | 用 `asyncio.to_thread`，和 `read_file` 一樣，不卡住 hare-core 共用的 event loop |
| 壞檔 | JSON 解析失敗、欄位不合、`id` 和檔名不符、目錄裡有 `<id>.json` 以外的檔案：丟 `TaskFileError`，訊息寫出檔名。工具把它轉成 `ToolError`，所以模型看得到 |
| 手動改壞規則 | 每次讀取都用 `validate_all` 檢查整份清單，違反 I1～I3 就丟 `TaskFileError`。這樣 `check` 的前提（修改前 I1～I3 成立）永遠成立 |
| 暫存檔 | 讀取時略過以 `.` 開頭的檔案，例如 `.DS_Store` |
| 讀寫失敗 | `OSError` 轉成 `TaskFileError`，例如 `cannot write <檔>: disk full`；舊檔不受影響 |
| 上限 | 一份清單最多 200 個任務，超過就拒絕建立 |

## 3. 依賴規則

### 3.1 四條不變量

每次修改之後，以下四條都必須成立，否則這次修改就不生效：

| | 不變量 |
|---|---|
| **I1 引用有效** | `blocked_by` 裡的每個 id 都是存在的任務，不重複，也不包含自己 |
| **I2 無環** | 依賴圖沒有環 |
| **I3 先完成前提** | 狀態是 `in_progress` 或 `completed` 的任務，它的所有 blocker 都是 `completed` |
| **I4 全有或全無** | 一次 update 被拒絕時，所有檔案保持原樣，一個 byte 都不變 |

I3 是最關鍵的一條：只要某個任務已經開始，就保證它的前提都已經完成。

### 3.2 由不變量推出的決定

| 情境 | 決定 | 依據 | 錯誤訊息 |
|---|---|---|---|
| 加入不存在的 blocker | 拒絕 | I1 | `task #9 does not exist` |
| 依賴自己 | 拒絕 | I1 | `task #3 cannot be blocked by itself` |
| 加入後形成環 | 拒絕，列出整條環 | I2 | `#1 cannot be blocked by #3: that would make a cycle #1 → #3 → #2 → #1` |
| blocker 還沒完成，就改成 `in_progress` 或 `completed` | 拒絕，列出還沒完成的 blocker | I3 | `#3 cannot be started: it is blocked by #1 (pending), #2 (in_progress)`；改成 `completed` 時是 `cannot be completed` |
| 替已經開始的任務加上還沒完成的 blocker | 拒絕 | I3 | `#3 has started, so its new blockers must be completed first: #5 (pending)` |
| 把已完成的任務改回未完成，但有依賴它的任務已經開始 | 拒絕，列出那些任務 | I3 | `#2 cannot be reopened: #4 (in_progress), #5 (completed) depend on it` |
| 依賴一個已完成的任務 | 允許 | 這條依賴已經滿足 | |
| 移除依賴 | 一律允許 | 移除不可能破壞 I1～I3 | |
| `add_blocked_by` 裡的 id 已經在清單中 | 不報錯，維持原樣 | 讓重試變得安全 | |
| `remove_blocked_by` 裡的 id 本來就不在清單中 | 不報錯，維持原樣 | 同上 | |
| 同一個 id 同時出現在 add 和 remove | 拒絕 | 意圖矛盾 | `#4 is in both add_blocked_by and remove_blocked_by` |
| 同時有多個 `in_progress` | **允許**；工具描述建議一次只做一個 | 這不是依賴問題，強制反而容易讓模型卡住 | |
| 建立時的狀態 | 一律是 `pending` | 新任務一定還沒開始，建立時不必檢查 I3 | |
| 刪除任務 | S3 不提供 | 不能刪，I1 就永遠不會因為刪除而被破壞 | |

### 3.3 檢查怎麼做（`agent/tasks/rules.py`）

```python
def check(before: Mapping[str, Task], after: Task) -> list[Violation]: ...
```

每次操作只改一個任務，所以只要對 `after` 檢查這些：

1. I1：`after.blocked_by` 的每個 id 都在 `before` 裡，而且不是 `after.id`。
2. I2：從 `after.blocked_by` 沿著 `before` 的依賴往下走，如果回到 `after.id` 就是有環。回報找到的第一條環，路徑取 id 最小的分支，讓訊息固定不變。
3. I3（自己）：如果 `after` 已經開始，它的每個 blocker 在 `before` 裡都必須是 `completed`。
4. I3（依賴它的任務）：如果 `after` 不是 `completed`，`before` 裡依賴它的任務都不能已經開始。

這四項就足以涵蓋所有情況。原因是：在修改之前 I1～I3 都成立；能改變其他任務是否違規的，只有這一個任務的狀態和它的 `blocked_by`。

update 的檢查對象是**最終狀態**，而不是逐項套用。也就是先把 `remove_blocked_by`、`add_blocked_by`、欄位和狀態全部套進去，得到 `after`，再檢查一次。例如「移除 #1 這個 blocker 並同時標成 `in_progress`」，只要結果符合規則就會被接受。

`check` 回傳所有違規，不只第一項，讓模型一次就能看到需要改什麼。TaskStore 把它們接成一則錯誤，一條一行。
指向自己只算 I1，不另外算成環，也不算進 I3。

另外有 `validate_all(tasks)`，從定義直接檢查整份清單，給 TaskStore 讀檔時使用（第 2.3 節）。它的訊息用另一套措辭，
因為違規的原因不是模型做了什麼修改，例如 `task #2 is blocked by #7, which does not exist`、
`the blockers form a cycle: #1 → #2 → #1`。

找環用迭代的深度優先搜尋，不用遞迴：200 個任務串成一條鏈時，遞迴會逼近 Python 的遞迴上限。

### 3.4 狀態轉換

| 從 \ 到 | `pending` | `in_progress` | `completed` |
|---|---|---|---|
| `pending` | — | blocker 全部完成時允許 | blocker 全部完成時允許（沒有逐步更新也可以直接完成） |
| `in_progress` | 允許（放棄或暫停） | — | 允許（blocker 在它開始時已經完成，之後也不能被改回去） |
| `completed` | 沒有已開始的依賴者時允許 | 沒有已開始的依賴者時允許 | — |

狀態沒變的 update，例如只改 `description`，仍然要通過 `check`。不過在 I1～I3 原本就成立的情況下，這種修改一定會通過。

## 4. 工具（`agent/tools/tasks.py`）

| 工具 | 輸入 | `read_only` |
|---|---|---|
| `task_create` | `subject`, `description`, `active_form?`, `blocked_by?` | 否 |
| `task_get` | `id` | 是 |
| `task_update` | `id`, `status?`, `subject?`, `description?`, `active_form?`, `add_blocked_by?`, `remove_blocked_by?` | 否 |
| `task_list` | `status?` | 是 |

- id 的輸入可以是 `3`、`"3"` 或 `"#3"`。模型常送數字或加 `#`，輸入 model 用 `BeforeValidator` 統一轉成 `"3"`，和 `Tool` 文件裡「保持非 strict」的精神一致。
- `task_update` 至少要改一項，否則回 `nothing to update: give status, subject, description, active_form, add_blocked_by or remove_blocked_by`。
- 狀態的 enum 直接展開在 schema 裡，不用 `$defs`／`$ref`，因為有些相容 OpenAI 的端點處理不好 `$ref`。
- `ToolContext.tasks` 是 `None` 時不會提供這四個工具（第 5 節）。工具函式裡仍然檢查一次，萬一遇到就丟 `ToolError`。

### 4.1 回傳給模型的文字

`task_create`：

```text
Created task #4: Wire TaskStore into sessions (blocked by #2, #3)
```

`task_update`：更新後的任務，加上因為這次修改而變成可以開始的任務：

```text
Updated task #2: [completed] Write dependency rules
Now unblocked: #4 Wire TaskStore into sessions
```

每個變成可以開始的任務各佔一行 `Now unblocked:`。

`task_get`：

```text
#3 Add TaskStore
status: in_progress
blocked by: #1 (completed)
blocks: #4 (pending), #5 (pending)

Atomic writes, id allocation, refuse unreadable files.
```

`task_list`：一行一個任務，依 id 排序；`blocked by` 只列出還沒完成的 blocker：

```text
#1 [completed]   Define Task model
#2 [completed]   Write dependency rules
#3 [in_progress] Add TaskStore
#4 [pending]     Wire TaskStore into sessions (blocked by #3)
#5 [pending]     Update README
```

清單是空的時候回 `(no tasks)`。

### 4.2 一邊做一邊更新：system prompt

`agent_setup.system_prompt(tasks=True)` 在 `SYSTEM_PROMPT` 後面加上 `TASKS_PROMPT`（只在有任務工具時加入）：

```text
For work with three or more steps, first break it into tasks with task_create, and
record their order with blocked_by. Mark a task in_progress just before you start it
and completed as soon as it is done; do not batch updates. If you find new work, add a
task. Before you say you are done, call task_list and check nothing is left.
```

工具描述裡再寫一次重點，例如 `task_update` 的描述寫明「完成後立刻呼叫」。

### 4.3 一個 turn 的樣子

```text
user: 幫 README 加上任務清單的說明，並同步 RUNBOOK

task_create  subject="Read README"                          → #1
task_create  subject="Read RUNBOOK"                         → #2
task_create  subject="Draft the section"  blocked_by=[1,2]  → #3
task_update  id=3 status=in_progress
             → error: #3 cannot be started: it is blocked by #1 (pending), #2 (pending)
task_update  id=1 status=in_progress
read_file    README.md
task_update  id=1 status=completed
...
```

### 4.4 重試與偷跑

規則能保證的，是狀態在模型宣告的依賴圖上前後一致；模型有沒有照這張圖做事，規則看不到。
所以這一節的方針是：**做得到的就拒絕，拒絕不了的就讓它看得見，並且不讓重試把整個 turn 耗盡。**

| 情況 | 處理 |
|---|---|
| 直接把被擋住的任務改成 `in_progress` 或 `completed` | I3 拒絕。錯誤後面附上下一步（第 1 點） |
| 不斷重送同一個被拒絕的呼叫 | 第 2 次在錯誤後面加提示，第 3 次結束 turn（第 2 點） |
| 先 `remove_blocked_by` 拿掉 blocker 再開始 | 允許，因為計畫本來就可能改變；但回覆和 log 都會記下來（第 3 點） |
| 另外建一個沒有 blocker 的重複任務 | 允許；任務清單看得到 |
| 不標任務，直接用其他工具做被擋住的工作 | 不限制：很多工作（例如規劃前先讀檔）本來就不屬於任何任務 |
| 沒做事就標 `completed`，或還有任務沒做完就宣布完成 | 程式無法驗證；靠 system prompt 要求收工前先跑 `task_list`。收工前的自動檢查見第 6 節 |

**1. 被 I3 拒絕時，告訴模型下一步。** 如果是因為自己的 blocker 還沒完成，而無法開始或完成任務，錯誤訊息會在違規說明之後，
多加最多兩行，內容依據的是這次修改之前的清單：

```text
#3 cannot be started: it is blocked by #1 (pending), #2 (in_progress)
Ready to start: #1 Read README
In progress: #2 Read RUNBOOK
```

- `Ready to start`：`pending`，而且 blocker 全部完成的任務。
- `In progress`：`in_progress` 的任務。
- 因為依賴圖無環，只要有未完成的 blocker，這兩行至少會出現一行，所以模型一定有可以走的下一步。
- 其他違規（I1、I2、改回未完成）不附這兩行：它們的訊息本身已經說明要改什麼。

由 `rules.next_steps(tasks)` 產生，`TaskStore` 在拒絕時接上。

**2. 同一個失敗重複出現：第 2 次提示，第 3 次結束 turn。** 這是 `agent/loop.py` 的通用機制，不只適用於任務工具。
loop 在每個 turn 記住（工具名稱、錯誤內容）出現的次數：

- 用錯誤內容判斷，而不是用輸入判斷。`id=2` 和 `"#2"` 是同一個呼叫，錯誤內容也相同；反過來，換了檔名的
  `read_file` 會得到不同的錯誤，不算重複。錯誤內容相同，代表相關的狀態沒有改變，再試一次結果也一樣。
- 第 2 次：錯誤後面加上 `REPEATED_HINT`，說明同一個失敗這個 turn 已經出現過，重試不會改變結果，再失敗一次 turn 就會結束。
- 第 3 次：這則回覆裡的所有呼叫照常回答並寫進 history，然後以 `RepeatedToolFailureError` 結束 turn（`turn.failed`），例如
  `task_update failed 3 times in this turn with the same error: #2 cannot be started: it is blocked by #1 (pending)`。
  history 仍然合法，下一個 turn 可以接著用。
- 只計算工具真的執行後回傳的錯誤。取消（`INTERRUPTED`、`NOT_STARTED`）和輸出被截斷（`CUT_OFF`）不算。
- 計數只在同一個 turn 內有效。下一個 turn 有使用者的新訊息，情況可能已經不同。

原本最多 20 步的上限（`DEFAULT_MAX_STEPS`，可以用 `HARE_MAX_STEPS` 或 `--max-steps` 調整）仍然保留，擋的是「每次都失敗得不一樣」的情況。
規劃本身也會用掉步數（每個 `task_create`、`task_update` 都是一次工具呼叫），多步驟的工作常常需要調高上限；RUNBOOK 的故障排查有說明。

**3. 拿掉 blocker 要看得見。** `task_update` 每移除一個原本存在的 blocker，回覆就多一行，寫出那個 blocker 當時的狀態：

```text
Updated task #3: [in_progress] Draft the section
Removed blocker #1 (pending) from #3
```

同時 hare-core 的 log 會記一筆 `task blocker removed`（task、blocker、blocker 當時的狀態）。
回覆內容本來就會出現在 `tool.finished` 事件和 trace 裡，所以事後用 `hare trace` 或錄影檔都查得到。
`UpdateResult` 因此多一個欄位 `removed`，放移除前的那些 blocker。

## 5. 組裝

```python
# agent/tools/__init__.py
def default_tools() -> tuple[Tool[Any], ...]: ...      # 不變：read_file
def task_tools() -> tuple[Tool[Any], ...]: ...         # 新增：四個任務工具

# agent_setup.py：hare-core 和 --local 共用
def task_store(config: Config, name: str) -> TaskStore | None: ...   # config.task_dir / name
def session_tools(context: ToolContext) -> tuple[Tool[Any], ...]: ... # 有 tasks 才加上任務工具
def system_prompt(*, tasks: bool) -> str: ...

# core/sessions.py（name 是 <時間>-<session_id>）與 cli/commands/chat.py（<時間>-<pid>）
tasks = task_store(config, name)
context = ToolContext(workspace, tasks=tasks)
runner = AgentRunner(
    tools=ToolRegistry(session_tools(context), context),
    system=system_prompt(tasks=tasks is not None),
    ...
)
```

`ToolContext` 新增 `tasks: TaskStore | None = None`，既有的呼叫端不必修改。

## 6. 不涵蓋的部分

| 項目 | 何時做 |
|---|---|
| 推送 `task.changed` 事件，讓 TUI 顯示清單 | S3 之後。目前 TUI 已經看得到 `tool.started` 和 `tool.finished` |
| `hare tasks` 指令 | S3 之後；目前可以用 `jq . ~/.hare/tasks/<dir>/*.json` |
| 刪除、取消任務 | 需要時再決定 I1 怎麼處理（例如改用 `cancelled` 狀態，不真的刪除） |
| 多個 session 共用一份清單、跨 session 指派任務 | 需要多 agent 時再設計 |
| 模型宣布完成時，如果還有 `pending` 或 `in_progress` 的任務，loop 自動提醒一次並再跑一輪 | 還沒決定。能抓到「沒做完就收工」，但 loop 必須知道任務清單，會多一次 LLM 呼叫，也會改變現有 turn 的行為 |

## 7. 考慮過但沒採用

| 做法 | 為什麼不採用 |
|---|---|
| 存在 workspace 的 `.hare/tasks/` | 會出現在使用者的 repo 和 `git status` 裡；清單是 AI 的工作筆記，不是專案的一部分 |
| 一份 `tasks.json` 裝整份清單 | 需求是一個任務一個檔；分開的檔也讓每次修改只動一個檔，diff 和 `cat` 都比較清楚 |
| 同時存 `blocks` 和 `blocked_by` | 加一條依賴要寫兩個檔，中途失敗會讓兩邊不一致；推導只需要掃一次目錄 |
| 像 TodoWrite 一樣每次重寫整份清單 | 模型要把每個任務都重抄一遍，容易抄錯，也無法對單一修改做依賴檢查 |
| blocker 未完成時只警告、不拒絕 | 規則就變得可有可無，I3 也無法成為保證 |
| 強制只能有一個 `in_progress` | 這和依賴無關；模型忘了把上一個標成完成時就會卡住，用提示引導就夠了 |
| 逐項套用 update 並逐項檢查 | 結果會受欄位順序影響；只檢查最終狀態，規則比較好說明 |
| 讀到壞檔時略過 | 任務會默默消失，模型還會以為清單是完整的 |
| 用 hypothesis 寫性質測試 | 需要新增 dev dependency；用固定 seed 的 `random.Random` 就能覆蓋第 8 節要的情況，失敗時也能重現 |
| 依任務狀態鎖住其他工具（沒有 `in_progress` 的任務就不准 `read_file`） | 很多工作不屬於任何任務，模型會處處卡住 |
| 規定一定要先 `in_progress` 才能 `completed` | 只多一次呼叫，並不能證明工作真的做了 |
| 禁止 `remove_blocked_by`，或要求附上理由 | 計畫改變是正常的；改成讓它看得見（4.4 第 3 點） |
| 用輸入判斷重複的呼叫 | 同一個意思有很多種寫法（`2`、`"#2"`）；錯誤內容相同才真的代表「結果不會變」 |
| 第一次重複就結束 turn | 模型可能只是沒看清楚錯誤；先給一次明確的提示 |
| 新任務用 `open(path, "x")` 直接寫 | 寫到一半當掉會留下殘缺的任務檔；先寫暫存檔再 `os.link`，同樣不會覆蓋，又是原子的 |

## 8. 測試

| 層級 | 檔案 | 驗證什麼 |
|---|---|---|
| 規則 | `tests/unit/agent/tasks/test_rules.py` | 第 3.2 節表格的每一列、第 3.4 節的每個狀態轉換，各一個參數化案例，錯誤訊息逐字比對；另外還有 `validate_all`、`apply_change`、`newly_unblocked` |
| 不變量 | `tests/unit/agent/tasks/test_invariants.py` | 測試裡另外寫一個 oracle，直接照定義檢查 I1～I3。5 個固定 seed，各跑 2000 個隨機操作（建立、改狀態、改文字、加或移除 blocker，包括不存在的 id），每一步都要求「`check` 拒絕」和「oracle 判定違規」完全一致，所以規則既不會太鬆也不會太嚴，而且每條規則都要真的被觸發過。另外 2 個 seed 各跑 200 步，直接操作 TaskStore，每次被拒後逐 byte 比對所有檔案，驗證 I4 |
| Store | `tests/unit/agent/tasks/test_store.py` | 寫入再讀回內容相同、配號連續不撞號、`os.replace` 之前失敗時舊檔不變、壞檔與 id 不符時報錯並寫出檔名、略過暫存檔、200 個的上限 |
| 工具 | `tests/unit/agent/tools/test_tasks.py` | 透過 `ToolRegistry.run` 執行：id 的三種寫法、`nothing to update`、`ToolError` 轉成 `is_error`、第 4.1 節的輸出格式 |
| 組裝 | `tests/unit/test_agent_setup.py`、`tests/unit/core/test_sessions.py`、`tests/unit/cli/test_chat.py` | 有 `task_dir` 時提供四個工具並在 prompt 加上提示，沒有時兩者都沒有；目錄名稱是 `<時間>-<session_id>` 或 `<時間>-<pid>` |
| 整合 | `tests/integration/core/test_tasks.py` | 透過真的 TCP，兩個 session 同時讓 scripted LLM 跑完一份計畫，其中一次被規則拒絕。檢查兩份清單各自獨立、檔案的最終狀態，以及 client 收到的 `tool.finished`（被拒的那次 `is_error`） |
| 重試與偷跑 | `tests/unit/agent/test_loop_repeats.py`、`test_rules.py`、`test_store.py`、`tools/test_tasks.py` | 第 2 次相同失敗加上提示、第 3 次以 `RepeatedToolFailureError` 結束且 history 仍合法、同一則回覆的其他呼叫仍有結果、不同錯誤不算重複、中間有成功的呼叫也不歸零、下一個 turn 重新計數；I3 拒絕附上 `Ready to start` 與 `In progress`，其他違規不附；隨機不變量測試另外確認「因 blocker 被擋時，一定至少有一個下一步」；移除 blocker 的回覆與 log |
| 隔離 | `tests/conftest.py`、`tests/integration/conftest.py`、`tests/e2e/conftest.py` | 測試的 `HARE_TASK_DIR` 都指到暫存目錄，不會寫進 `~/.hare/tasks` |
| 邊界 | 現有的 `tests/unit/agent/test_dependencies.py` | 自動涵蓋 `agent/tasks/` 不 import `core` 和 `config` |

## 9. 實作步驟

每一步都先寫測試，跑起來是紅的，再寫實作。

1. `agent/tasks/model.py`、`rules.py`，加上規則測試和不變量測試。這一步不碰 IO，是整份設計的核心。
2. `agent/tasks/store.py` 和 Store 測試。
3. `agent/tools/tasks.py`、`ToolContext.tasks`、`task_tools()`，加上工具測試。
4. `Config.task_dir`、`HARE_TASK_DIR`，接到 `core/sessions.py` 和 `chat --local`，再加上組裝和整合測試。
5. 在 system prompt 加上任務提示；更新 README（目前階段、工具清單、文件連結）和 RUNBOOK（`task_dir`、怎麼查看任務檔）。
6. 重試與偷跑（4.4）：`rules.next_steps` 接在 I3 的拒絕後面；`agent/loop.py` 偵測重複的失敗；`UpdateResult.removed`、回覆與 log 記下被移除的 blocker。
