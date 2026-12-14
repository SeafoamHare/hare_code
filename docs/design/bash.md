# `bash` 工具：讓模型執行指令，並由使用者核准

狀態：已實作（S3，分支 `feat/S3-tasks`）。實作時改變或補充的決定，記在 [10. 實作時的決定](#10-實作時的決定)。

前提：工具由 `ToolRegistry` 統一查找、驗證、限時，並把失敗轉成錯誤結果（`agent/tools/registry.py`）；
同一個失敗在一個 turn 裡出現 3 次就會結束 turn（[任務清單 4.4](tasks.md#44-重試與偷跑)）；
hare-core 會把 session 的事件推送給每個觀看的 client（[S2 協定](s2-protocol.md)）。

對應程式碼：新增 `agent/tools/bash.py`（工具）、`agent/tools/shell.py`（執行、輸出、行程群組、`BashGuard`）、
`agent/tools/bash_guard.py`（守護行程）、`agent/approval.py`、`core/approvals.py`（hare-core 等待核准）、
`cli/approval_prompt.py`（終端機詢問）；修改 `agent/tools/base.py`（`Tool.needs_approval`、
`ToolContext.approver`）、`agent/tools/registry.py`（核准步驟）、`agent/events.py`（核准事件）、`agent/echo_llm.py`、
`agent_setup.py`、`config.py`（`bash`、`approval_timeout_s`、`bash_env`）、`protocol/commands.py`（`session.create` 的 `bash`、
`tool.approve`）、`protocol/events.py`、`protocol/common.py`（`state: waiting`）、`core/sessions.py`、`core/wire.py`、
`cli/commands/chat.py`、`cli/remote.py`、`cli/render.py`、`tui/app.py`。

## 0. 為什麼需要

| 現況 | 問題 |
|---|---|
| 工具只有 `read_file` 和任務工具 | 模型只能讀，不能跑測試、查 git、執行建置，只能請使用者代為執行再貼結果 |
| agent 對使用者的機器是唯讀的 | 一旦能執行指令，它就能改動任何檔案、存取網路、讀到 hare-core 的環境變數 |

目標：

1. 模型可以在 workspace 裡執行一個 shell 指令，拿到結束碼和輸出。
2. 預設每次執行前都要使用者核准；不論核准的人在 `hare chat`、`hare chat --local` 還是 `hare tui`，流程都一樣。
3. 指令不會讓 hare-core 卡住、看不到 hare-core 的祕密，而且不論是超時、取消、關機，還是 hare-core 被強制終止，
   都不會留下孤兒程序。唯一的例外是指令主動脫離行程群組（3.4），這一點要明確告訴使用者。
4. 模型不能靠重試繞過拒絕，也不能讓 turn 無限期地等待核准。

## 1. 原則

- **難的是核准，不是執行。** bash 會真的改動使用者的機器，所以先決定「誰同意、在哪裡同意」。
- **`agent/` 不認識連線。** 工具和 registry 只呼叫一個 `Approver` 函式；由終端機詢問，還是透過 hare-core 交給 client 詢問，
  由組裝 session 的人決定。這和 `TaskStore` 由外部注入是同一種做法。
- **核准放在 registry，不放在工具裡。** 「這個工具執行前要先問」是共用的規則，之後的 `write_file` 這類工具也直接適用。
- **這不是沙箱。** workspace 只是工作目錄的起點，指令仍然可以讀寫任何地方。真正的防線是核准，文件和提示都要誠實說明這一點。
- **清理一定要做到最後一步。** 結束指令的最後一個 SIGKILL 不能被任何取消打斷；hare-core 自己被強制終止時，由另一個行程接手。
- **失敗要對重複偵測有效。** 同一個失敗的指令重跑，內容必須完全相同，`RepeatedToolFailureError` 才會成立。

## 2. 工具介面

```text
bash  command="uv run pytest tests/unit -q"  description="Run the unit tests"
```

| 輸入 | 型別 | 說明 |
|---|---|---|
| `command` | 1–10000 字元 | 交給 `bash -c` 執行 |
| `description` | 1–200 字元，必填 | 一句話說明要做什麼，顯示在核准提示上，讓使用者不必讀懂指令也能判斷 |
| `timeout_s` | 1–600，預設 120 | 超過就結束整個行程群組 |

回傳給模型的內容：

```text
exit code 1
....F..
FAILED tests/unit/test_x.py::test_y - assert 1 == 2
[... 48213 characters cut ...]
```

| 決定 | 理由 |
|---|---|
| 第一行是 `exit code N`；逾時是 `timed out after 120s`；被訊號結束是 `killed by SIGKILL` | 模型最先需要知道的是成功與否 |
| stdout 和 stderr 合併成同一條 pipe | 保留兩者交錯的順序，錯誤才看得出是發生在哪一段輸出之後；分開輸出很少用得到 |
| 輸出保留開頭 10,000 和結尾 20,000 字元，中間換成 `[... N characters cut ...]` | 錯誤通常在最後面；開頭則說明指令做了什麼 |
| 沒有輸出時寫 `(no output)` | 和 `read_file` 的 `(empty file)` 一致 |
| 結束碼不是 0、逾時或被結束時，`is_error=True` | 同一個失敗的指令重跑 3 次而且輸出相同，就會觸發 `RepeatedToolFailureError`。`grep` 沒找到東西時也是 1，但它被當成錯誤的代價很小 |
| **回覆內容不放執行時間** | 時間已經在 `tool.finished.duration_ms` 裡；放進內容的話，每次都不同，重複偵測永遠不會成立 |

工具描述要寫明：每次呼叫都是新的 shell，從 workspace 根目錄開始；`cd`、`export` 不會延續；
沒有 stdin；背景程序會在指令結束時一起被結束；指令可能需要使用者核准。

## 3. 執行（`agent/tools/bash.py`、`agent/tools/shell.py`）

| 項目 | 決定 |
|---|---|
| 怎麼跑 | `asyncio.create_subprocess_exec("/bin/bash", "--noprofile", "--norc", "-c", command)`，不卡住 hare-core 共用的 event loop。不用 `shell=True`，明確指定 bash，而且不載入使用者的 rc 檔，讓行為可以重現 |
| 工作目錄 | `ToolContext.workspace` |
| 狀態 | 每次呼叫都是新的行程，`cd`、`export`、shell 變數都不會延續到下一次 |
| stdin | `DEVNULL`：互動式指令會立刻讀到 EOF，不會卡住等輸入 |
| 環境變數 | 用白名單，見 3.1 |
| 行程群組 | `start_new_session=True`，讓指令和它的子程序在同一個群組，可以一起結束 |
| 結束群組 | 先對整個群組送 SIGTERM，2 秒後還在就送 SIGKILL；最後的 SIGKILL 不會被打斷，見 3.2 |
| 背景程序 | bash 結束時，群組裡剩下的程序也一起結束，而且不等 EOF。否則 `server &` 會一直佔著 pipe，讀取永遠等不到 EOF。所以一次呼叫結束後，群組裡不會有任何程序留下來 |
| 逾時 | 工具自己計時，逾時就結束群組，回傳已經收到的輸出加上 `timed out after 120s`。工具的 `Tool.timeout_s` 設成 630 秒，只當 registry 的最後一道防線 |
| 取消 | `turn.cancel` 讓 `CancelledError` 進到工具時，先結束群組，再重新拋出；loop 本來就會把它標成 `INTERRUPTED`（可能已經做了一部分）。各種結束方式見 3.2 |
| hare-core 被強制終止 | 由守護行程結束所有還在執行的群組，見 3.3 |
| 記憶體 | 一邊讀一邊只保留開頭 10k 和結尾 20k 字元（結尾用環狀緩衝），所以 `yes` 這類無窮輸出也不會撐爆記憶體 |
| 解碼 | UTF-8，無法解碼的位元組換成替代字元，不會因此失敗 |

### 3.1 環境變數：白名單

子程序只拿到這些：

| 來源 | 變數 |
|---|---|
| 從 hare-core 的環境沿用 | `PATH`、`HOME`、`USER`、`LOGNAME`、`LANG`、`LC_*`、`TMPDIR` |
| 固定設定 | `TERM=dumb`、`NO_COLOR=1`、`PAGER=cat`、`GIT_PAGER=cat`、`GIT_TERMINAL_PROMPT=0`、`HARE_BASH_RUN=<session_id>/<call_id>`（事後追查用，見 3.4） |

用白名單而不是黑名單，是因為 hare-core 的環境裡除了 `NVIDIA_API_KEY`，還可能有名稱猜不到的祕密，例如 `AWS_*`、`GITHUB_TOKEN`。
需要額外變數的使用者，可以用 `HARE_BASH_ENV`（逗號分隔的變數名稱）加進白名單，不能用萬用字元。

`TERM=dumb` 和 `NO_COLOR=1` 讓大多數工具不輸出顏色碼；`PAGER=cat` 讓 `git log` 這類指令不會停下來等翻頁。

### 3.2 結束指令與孤兒行程

不論指令是正常結束、超時、被取消，還是 hare-core 正常關機，都走同一條清理路徑；hare-core 被強制終止時，改由守護行程（3.3）接手。

**清理路徑**（`shell.stop_group`）：

```python
try:
    os.killpg(pgid, signal.SIGTERM)
    await _wait_group_gone(pgid, timeout=2.0)  # 給 pytest 這類程式收尾的時間
finally:
    _kill_group(pgid)  # 同步的 SIGKILL，不經過任何 await
    guard.forget(pgid)
```

- 最後的 SIGKILL 寫在 `finally` 裡，而且是同步呼叫。即使等待的期間又被取消（第二次取消、外層超時、hare-core 第二次收到 Ctrl+C），
  它仍然會執行。
- `ProcessLookupError` 代表群組已經沒有程序，一律視為「已經結束」，不是錯誤。
- 結束群組後**不等 EOF**：最多再讀 1 秒就關掉 pipe。逃出群組的程序（3.4）可能繼承了 stdout，等 EOF 會一路卡到外層超時。
- 指令正常結束時也會呼叫 `stop_group`，清掉留在群組裡的背景程序（例如 `server &`）。

| 情況 | 由誰觸發 | 模型和事件看到什麼 | 會不會留下孤兒 |
|---|---|---|---|
| 指令正常結束，但留下背景程序 | bash 結束 | 照常的結果 | 不會：同一個群組的背景程序一起結束 |
| 指令自己超時（`timeout_s`，最多 600 秒） | 工具自己的計時器 | `is_error`：已收到的輸出加上 `timed out after 120s` | 不會 |
| 外層超時（registry 的 630 秒） | `asyncio.timeout` 對工具丟 `CancelledError` | `bash timed out after 630s`，已收到的輸出遺失 | 不會。只有清理本身卡住時才會走到這一步，而「不等 EOF」讓這種情況不該發生 |
| 取消 turn（`turn.cancel`、Ctrl+C、client 斷線觸發 `session.close`、閒置關閉） | `runner.cancel()` | `INTERRUPTED`（可能已經做了一部分），接著 `turn.cancelled` | 不會 |
| hare-core 正常關機（第一次 SIGINT 或 SIGTERM） | `sessions.aclose()` 取消所有 turn，並等它們結束 | 每個 session 都是 `turn.cancelled`，session 檔正常關閉 | 不會：2 秒的寬限在 `aclose` 的等待之內 |
| 正常關機途中第二次 Ctrl+C | `asyncio.run` 取消剩下的 task | 同上，可能來不及寫完事件 | 不會：`finally` 的同步 SIGKILL 仍然執行 |
| hare-core 被強制終止（`kill -9`、第二次 SIGTERM、崩潰、OOM） | 沒有任何程式碼會執行 | 不會有事件；session 檔停在 `tool.started` | 不會：由守護行程處理（3.3） |
| 指令主動脫離群組（`setsid`、daemon、`docker run -d`） | — | — | **會**，見 3.4 |

指令在自己的 session 裡（`start_new_session=True`），所以在終端機按 Ctrl+C 時，SIGINT 不會直接送到指令，一律由 hare 決定怎麼結束它。

### 3.3 守護行程：hare-core 被強制終止時

hare-core 被強制終止時，指令會被 launchd 或 init 收養，繼續執行。pipe 斷掉只會讓「還在寫輸出」的程序收到 SIGPIPE，
`sleep` 或 server 這類不寫輸出的程序會一直活著。所以另外用一個守護行程（`agent/tools/bash_guard.py`）：

1. 第一次執行 bash 時，`BashGuard` 在建立指令之前，啟動 `python -I <bash_guard.py 的路徑> <log 檔>`，放在它自己的 session 裡，
   所以終端機的 Ctrl+C 不會打到它。它的 stdin 是一條 pipe，另一端由 hare-core（或 `hare chat --local`）持有。
2. 每次啟動指令後，透過 pipe 寫一行 `+<pgid>` 登記；`stop_group` 確認群組結束後，寫一行 `-<pgid>` 取消登記。
3. hare-core 不論怎麼結束，kernel 都會關掉 pipe。守護行程讀到 EOF，就對所有還登記著的群組送 SIGKILL，然後自己結束。
4. hare-core 正常關機時，所有群組都已經取消登記，守護行程讀到 EOF 就直接結束。

| 決定 | 理由 |
|---|---|
| 放在 `agent/`，由 bash 工具在第一次使用時啟動 | hare-core 和 `hare chat --local` 都會執行 bash，兩者都需要守護行程；`agent/` 也不必依賴 `core/` |
| 守護行程結束或啟動失敗時，下一次呼叫會重新啟動；重新啟動也失敗，就拒絕執行 | `ToolError`：`cannot start the process guard: ...`。沒有守護的指令，可能在 hare-core 崩潰後變成孤兒 |
| 守護行程只送 SIGKILL，不先送 SIGTERM | hare-core 已經不在，沒有人等輸出，也沒有人能等寬限期 |
| macOS 和 Linux 用同一套做法 | Linux 的 `PR_SET_PDEATHSIG` 只對直接的子程序有效，macOS 也沒有這個機制 |

**已知的極短時間窗**：從建立子程序到寫出 `+<pgid>` 之間，如果 hare-core 剛好被強制終止，這個群組沒有登記到。
這段時間只有一次 pipe 寫入，文件中明確記下，不另外處理。

**pgid 被重複使用**：群組裡的程序都結束並被回收後，同一個數字可能被新的群組使用，這時再 `killpg` 就可能誤殺無關的程序。
所以只對確定還在的群組送訊號：`stop_group` 送出 SIGKILL 後立刻取消登記，守護行程也只處理還登記著的群組。
剩下的風險只在 hare-core 剛被強制終止、守護行程還沒送出 SIGKILL 的極短時間內。

### 3.4 指令主動脫離群組

`setsid`、double fork 成 daemon、`tmux new -d`（tmux server 會另開 session）會讓程序離開群組；
`docker run -d` 的容器根本不是子程序，而是 docker daemon 啟動的。對群組發訊號打不到它們，守護行程也一樣。

- **macOS 上沒有可靠的方法攔住。** Linux 可以用 cgroup（`systemd-run --user --scope`）把整棵行程樹裝進去，這留到沙箱一起做（第 6 節）。
- **核准時提醒**：指令裡出現 `setsid`、`nohup`、`disown`、`daemon`、`tmux`、`screen`、`docker run -d`，或以 `&` 結尾時，
  核准提示多一行 `this command may leave processes running after it ends`。這只是提醒使用者，不是保證。
  模式是 `allow` 時沒有人看提示，所以同一行也寫進 `bash run` 的 log。
- **事後追查**：子程序的環境變數多一個 `HARE_BASH_RUN=<session_id>/<call_id>`，會被它啟動的程序繼承。
  真的留下孤兒時，可以用 `ps eww`（macOS）或 `/proc/*/environ`（Linux）找出是哪個 session 的哪次呼叫留下的。
  這只用來追查，不用來自動清除：各平台對讀取其他程序環境變數的限制不同，用它來決定要結束哪些程序並不可靠。

## 4. 核准

### 4.1 每個 session 的模式

| `bash` 模式 | 行為 |
|---|---|
| `ask`（預設） | 每次執行前都要某個 client 核准 |
| `allow` | 不問直接執行。必須明確指定：`hare chat --bash allow` 或 `HARE_BASH=allow` |
| `off` | 不提供 bash 工具，模型看不到它，也不會出現在 system prompt 裡 |

由 `session.create` 的新欄位 `bash` 指定；沒指定時用 hare-core 的 `HARE_BASH`，預設是 `ask`。`hare chat --local` 看 `hare` 這邊的設定。

### 4.2 agent 端（`agent/approval.py`、`agent/tools/registry.py`）

```python
@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    turn: int
    call_id: str
    tool: str
    command: str  # 顯示給使用者的內容；bash 是 command
    description: str
    warnings: tuple[str, ...] = ()  # 例如可能留下背景程序（3.4）


type Decision = Literal["allow", "allow_session", "deny"]


@dataclass(frozen=True, slots=True)
class Approval:
    decision: Decision
    by: str  # 誰決定的：terminal、c3（連線）、timeout、session、mode
    reason: str | None = None  # deny 時交給模型


type Approver = Callable[[ApprovalRequest], Awaitable[Approval]]
```

- `Tool` 新增 `needs_approval: bool = False`，bash 設成 `True`。
- `Tool` 新增 `describe: Callable[[I], Shown] | None`，把驗證過的輸入轉成要顯示的 `Shown(command, description, warnings)`。
  沒有 `describe` 的工具，顯示的是輸入的 JSON。
- `ToolContext` 新增 `approver: Approver | None = None`。
- `ToolRegistry.run` 原本的步驟之間，多一步「2.5 核准」：

```text
1. look the tool up by name
2. validate the input
2.5 ask for approval             needs_approval only
3. run it under the tool's timeout
...
```

| 情況 | 結果 |
|---|---|
| `allow` | 執行 |
| `allow_session` | 執行，並記住**完全相同的指令字串**；同一個 session 之後遇到就不再詢問，`approval.resolved` 的 `by` 是 `session` |
| `deny` | 不執行，`is_error`，內容是 `bash was not run: <reason>`；沒有理由時是 `bash was not run: the user denied it`。同樣的拒絕出現 3 次，turn 就會結束 |
| approver 自己丟出例外 | 當作拒絕，`by` 是 `error`，理由是 `asking for approval failed: <例外類型>` |
| 需要核准、但 `approver` 是 `None` | 不執行，`is_error`：`bash needs approval, and no one can approve it in this session` |
| 等待時被取消 | `CancelledError` 照常往外傳；指令沒有執行 |

模式 `allow` 時，approver 直接回傳 `Approval("allow", by="mode")`，所以只有一條執行路徑，核准事件也照常記錄。

`allow_session` 的記憶放在 `ToolRegistry` 裡，因為 registry 是每個 session 一份。session 關閉時就跟著消失，不寫進任何檔案。

### 4.3 事件

`agent/events.py` 新增兩個事件，`core/wire.py` 轉成同名的線上事件：

| 事件 | 欄位 |
|---|---|
| `approval.requested` | `turn`、`call_id`、`tool`、`command`、`description`、`warnings`（給使用者的提醒，例如 3.4 的背景程序） |
| `approval.resolved` | `turn`、`call_id`、`decision`、`reason`、`by` |

一次需要核准的工具呼叫，事件順序是：

```text
tool.started → approval.requested → approval.resolved → tool.finished
```

`tool.started` 先發出，所以畫面上看得到模型想做什麼。session 檔和 trace 都會記下核准的過程，
事後可以用 `hare replay` 或 `hare trace` 查出每個指令是誰、在什麼時候、用什麼方式核准的。

### 4.4 hare-core 與協定

| 新增 | 內容 |
|---|---|
| `session.create` 的 `bash` | `"ask"`、`"allow"`、`"off"` 或 `null`（用 hare-core 的設定） |
| method `tool.approve` | params `{session_id, call_id, decision, reason?}`，result `{accepted: bool}` |
| `SessionSummary.state` | 新增 `waiting`：turn 正在等待核准。和 `running` 一樣算作 turn 進行中 |

hare-core 的 approver（`core/sessions.py`）：

1. 發出 `approval.requested`，透過 session 的 EventBus 推送給每個觀看者，並把 overview 的狀態改成 `waiting`。
2. 用一個以 `call_id` 為鍵的 `asyncio.Future` 等待結果。
3. `tool.approve` 到達時，如果這個 `call_id` 還在等待，就完成那個 Future，回傳 `accepted: true`；
   否則（已經有人決定、不存在、已經逾時）回傳 `accepted: false`。**先到先贏**：同一個 session 可能有好幾個 client 在看。
4. 超過 `approval_timeout_s`（`HARE_APPROVAL_TIMEOUT`，預設 600 秒）就以 `deny` 結束，理由是 `no one approved it within 10m`，
   `by` 是 `timeout`。這樣沒有任何 client 在看時，turn 不會永遠卡住。
5. turn 被取消或 session 被關閉時，取消所有還在等待的 Future。

晚到的觀看者透過 `session.subscribe` 的 `since_seq` 重播時，如果看到 `approval.requested` 之後還沒有對應的
`approval.resolved`，就知道它仍在等待，可以接著核准。

**誰都能核准**：連得上 hare-core 的 client 本來就能 `turn.start`，而 hare-core 只聽 127.0.0.1。
這和現有的信任範圍相同，不另外加認證；RUNBOOK 會寫明這一點。

錯誤碼：`session_id` 不存在時是 `SESSION_NOT_FOUND`，和其他 `session.*` method 相同。

### 4.5 循序圖：透過 hare-core 核准一個指令

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant C as hare chat（c1）
    participant H as hare-core
    participant R as :ToolRegistry
    participant B as bash 子行程

    H->>R: run(tool_use bash)
    R-->>C: tool.started（推送）
    R->>H: approver(ApprovalRequest)
    H-->>C: approval.requested（推送），state: waiting
    C->>U: 顯示指令與說明，[y] [a] [n]
    U->>C: y
    C->>H: tool.approve {call_id, decision: allow}
    H-->>C: {accepted: true}
    H-->>C: approval.resolved（推送），state: running
    H->>R: Approval(allow)
    R->>B: bash --noprofile --norc -c command
    B-->>R: 結束碼與輸出
    R-->>C: tool.finished（推送）
```

### 4.6 Client 端

| Client | 怎麼問 |
|---|---|
| `hare chat`（透過 hare-core） | 收到自己 session 的 `approval.requested` 時，顯示指令和說明，提示 `[y] 允許一次  [a] 這個 session 都允許這個指令  [n] 拒絕`，送出 `tool.approve`。拒絕時可以再輸入一行理由，交給模型 |
| `hare chat --local` | approver 直接在終端機詢問，畫面和上面相同，不經過協定 |
| stdin 不是 tty（管線輸入） | 沒辦法問，所以除非指定 `--bash allow`，否則一律拒絕，理由是 `no one can approve commands: hare chat reads from a pipe, not a terminal. Start it with --bash allow to run commands without asking` |
| `hare tui` | 對話區顯示待核准的指令；等待時輸入框的提示改成 `y: once  a: for this session  n [why]: no`，在輸入框打 `y`、`a`、`n` 或 `n 理由` 按 Enter 回答最早的那一個。表格的狀態欄顯示 `waiting`，所以在看別的 session 時也知道有人在等 |
| 收到 `accepted: false` | `hare chat` 不另外顯示，隨後的 `approval.resolved` 會寫出是誰決定的；`hare tui` 跳出提示「已經在別處回答」 |
| 別的 client 先回答 | `hare chat` 收到 `approval.resolved` 就撤回自己的提問，結束提示那一行，繼續顯示事件 |

`hare chat` 在 turn 執行中也要能讀輸入，所以不用 `input()`：在 thread 裡用 `select` 每 0.1 秒檢查一次 stdin，
一次讀一個位元組到換行為止。被撤回（取消 turn、別人先回答）時 thread 會自己結束，不會留下來吃掉下一行輸入。
Ctrl+C 仍然取消 turn，和 `cli/signals.py` 現有的處理方式相同。

顯示時，指令原樣呈現，不截短，因為使用者核准的必須是完整的指令。很長的指令可以換行顯示，但不能省略。

指令印出的東西也要顯示（`cli/render.py`，三個 client 共用）：使用者核准了指令，就該看得到它做了什麼，而不是只看得到模型怎麼說。
狀態行之後接著輸出，最多 20 行、每行 200 字元，有省略時最後一行寫出 `... first N lines shown, of M characters`。
只能顯示 `tool.finished` 的 `preview`，也就是結果的前 4096 字元；其他工具（例如 `read_file` 的整個檔案）維持只顯示一行摘要。
指令可能留下背景程序時（3.4），提示多一行 `this command may leave processes running after it ends`。
這行提醒由 agent 端產生，放在 `approval.requested` 的 `warnings` 欄位，所以每個 client 顯示的內容都一樣。

## 5. 其他

- **log**：每次執行，工具記一筆 `bash run`，內容是 session、`call_id`、指令、結果（`exit code N`、`timed out after Ns`、`cancelled`）、
  耗時，以及 3.4 的提醒；每次核准，registry 記一筆 `tool approval`，內容是工具、`call_id`、決定和 `by`。守護行程啟動、重新啟動、在 hare-core 消失後結束了幾個群組，也各記一筆；後者由守護行程直接附加到 log 檔
  （hare-core 啟動守護行程時把路徑傳給它），因為那時 hare-core 已經不在，無法自己寫。輸出不寫進 log，
  因為可能很大，也可能含有敏感內容；需要時去看 session 檔或 trace。
- **system prompt**：有 bash 時加一段提示，說明每次呼叫都是新的 shell、要在 `description` 寫清楚目的、被拒絕時不要換個寫法重試。
- **EchoLLM**：收到以 `$ ` 開頭的訊息時，呼叫 bash（`$ echo hi` 就是 `command="echo hi"`）。這樣 e2e 測試和示範都不需要真的模型。
- **WIRE_PROTOCOL.md**：協定改動後執行 `make docs` 重新產生。

## 6. 不涵蓋的部分

| 項目 | 何時做 |
|---|---|
| 沙箱（macOS `sandbox-exec`、Linux bubblewrap、cgroup） | 依平台而異，工程量大；之後再做。cgroup 也會解決 3.4 脫離群組的程序 |
| 背景程序、長時間執行的 server | 需要另外設計管理介面：列出、停止、讀取輸出 |
| 執行中即時推送輸出（`tool.output` 事件） | 有用，但要新增事件和顯示方式 |
| 用 pattern 放行（例如 `git *`）或跨 session 記住核准 | 等累積了實際使用經驗再決定規則 |
| 寫檔工具（`write_file`、`edit_file`） | 另外設計；直接套用第 4.2 節的 `needs_approval` |

## 7. 考慮過但沒採用

| 做法 | 為什麼不採用 |
|---|---|
| 持續存在的 shell（`cd` 會延續） | 狀態看不見，同一個指令在不同時間會有不同結果，重播和除錯都更難 |
| 用黑名單過濾環境變數 | 名稱猜不到的祕密一樣會外洩 |
| 核准寫在 bash 工具裡 | 之後每個會改動東西的工具都要重寫一次；registry 本來就負責工具之間共用的步驟 |
| stdout、stderr 分開回傳 | 失去兩者交錯的順序；模型很少需要分開 |
| 結束碼不是 0 時仍當成成功 | 失敗的指令重跑多少次都不會被重複偵測擋下 |
| 回覆裡放執行時間 | 每次內容都不同，重複偵測失效；時間已經在事件裡 |
| `allow_session` 放行同一個程式的所有指令（例如所有 `git`） | `git push --force` 和 `git status` 風險差很多；先只放行完全相同的指令 |
| 沒有 client 在看時立刻拒絕 | `hare tui` 可能晚一點才接上並看到等待中的請求；用逾時就夠了 |
| 等待核准沒有期限 | 沒人在看時 turn 會永遠卡住，session 也永遠不會因為閒置而被關閉 |
| 結束群組時 `await` 完寬限期才送 SIGKILL | 等待期間再次被取消，SIGKILL 就不會送出；改成寫在 `finally` 裡的同步呼叫 |
| 結束群組後等到 EOF 才停止讀取 | 逃出群組的程序繼承了 stdout 時，EOF 永遠不會來 |
| Linux 的 `PR_SET_PDEATHSIG` | 只對直接的子程序有效，macOS 也沒有 |
| 依 `HARE_BASH_RUN` 自動找出並結束孤兒 | 各平台對讀取其他程序環境變數的限制不同；用不可靠的資訊決定要結束哪些程序，可能誤殺。只用來追查 |
| hare-core 下次啟動時，依紀錄檔清掉上次留下的群組 | 中間可能隔了很久，pgid 早已被別的程序使用；守護行程在 hare-core 消失時立刻處理，風險小得多 |
| 核准需要另外的權限或 token | hare-core 只聽本機，連得上的 client 本來就能 `turn.start`；加認證不會讓 bash 更安全 |

## 8. 測試

| 層級 | 檔案 | 驗證什麼 |
|---|---|---|
| 純邏輯 | `tests/unit/agent/tools/test_bash.py` | 工具的旗標與輸入驗證；結果的狀態行；3.4 的 `warnings`（該有的有、`&&`、`2>&1` 這類不會誤判）；`describe`；環境變數白名單與 `HARE_BASH_RUN`；輸出的頭尾截斷與解碼；守護行程解析 `+pgid`、`-pgid` |
| 執行 | `tests/integration/agent/test_bash.py` | 真的啟動 bash：結束碼；stdout、stderr 依序合併；截斷寫出被截掉的字數；非 UTF-8 輸出；工作目錄；每次都是新的 shell；看不到不在白名單的變數、`HARE_BASH_ENV` 加的看得到；stdin 是空的；同一個失敗指令兩次的內容完全相同 |
| 結束與孤兒 | `tests/integration/agent/test_bash.py`、`test_bash_guard.py` | 3.2 表格的每一列：背景程序不留下、逾時連子程序一起結束、忽略 SIGTERM 的程序被 SIGKILL、取消會結束群組、寬限期間再次取消仍然 SIGKILL、逃出群組的程序持有輸出時工具仍會返回；守護行程結束登記的群組並寫 log、不碰取消登記的群組、死掉後重新啟動、啟動失敗就不執行指令 |
| 強制終止 | `tests/e2e/test_bash.py` | 真的啟動 `hare-core`，讓 bash 執行 `sleep`，對 hare-core 送 `kill -9`，確認 `sleep` 在幾秒內消失，且 `bash-guard.log` 有記錄 |
| 核准 | `tests/unit/agent/tools/test_approval.py` | 需要核准的工具一定先問、不需要的不問；`deny` 變成錯誤並附上理由；`allow_session` 只放行完全相同的指令；沒有 approver 就拒絕且不發事件；approver 丟例外就拒絕；事件順序；同一個拒絕 3 次結束 turn |
| core | `tests/unit/core/test_approvals.py` | `tool.approve` 先到先贏；不存在或已決定的 `call_id` 回 `accepted: false`；逾時拒絕；取消 turn 或關閉 session 會結束等待；`state` 依序是 `idle`、`running`、`waiting`、`running`、`idle`；`bash: off` 時沒有 bash 工具；`session.create` 的 `bash` 取代設定 |
| 協定 | `tests/unit/protocol/`、`tests/unit/core/test_wire.py` | 新事件和 `tool.approve` 的模型；`METHODS` 和實際註冊的一致；`Decision`、`BashMode` 和 agent 端的定義一致；線上事件逐欄對應 |
| client | `tests/unit/cli/test_chat.py`、`tests/integration/test_chat_remote.py`、`tests/integration/test_tui.py` | 管線輸入時拒絕且說明怎麼辦；`--bash off` 沒有 bash；透過 hare-core 的 `--bash allow`；TUI 輸入框的 `y`、`n 理由`、無效的回答；別的 client 先回答時 TUI 結束等待 |
| 整合 | `tests/integration/core/test_bash.py` | 透過真的 TCP，一個 client 跑 turn，另一個 client 核准；兩個 client 同時回答時只有一個生效；`allow_session` 之後同一個指令不再問 |
| e2e | `tests/e2e/test_bash.py` | `hare chat --local` 管線輸入，搭配 `--bash allow` 和 EchoLLM 的 `$ echo hi`，`hare replay` 顯示得一樣；`--bash ask` 時被拒絕 |
| 隔離 | 各層的 conftest | 測試時的 `HARE_BASH` 預設是 `off`，只有需要的測試才打開 |

## 9. 實作步驟

每一步都先寫測試，跑起來是紅的，再寫實作。

1. `agent/tools/bash.py`：執行、輸出、行程群組、環境變數白名單、3.2 的清理路徑，搭配執行測試。這一步先不註冊到任何 session。
2. `agent/tools/bash_guard.py`：守護行程與 `BashGuard`，搭配守護行程測試，以及對 hare-core 送 `kill -9` 的 e2e 測試。
3. agent 端核准：`agent/approval.py`、`Tool.needs_approval` 和 `describe`、`ToolContext.approver`、registry 的步驟 2.5、核准事件。
4. `Config.bash`、`approval_timeout_s`、`bash_env`（`HARE_BASH_ENV`）；`agent_setup` 依模式組裝工具和 prompt；`hare chat --local` 的終端機 approver 和 `--bash` 參數。
5. 協定：`session.create` 的 `bash`、`tool.approve`、兩個事件、`state: waiting`；hare-core 的 approver 與逾時；`make docs`。
6. `hare chat` 透過 hare-core 時的核准提示；`hare tui` 的顯示與按鍵。
7. EchoLLM 的 `$`；整合測試與 e2e；README、RUNBOOK（設定、核准方式、故障排查）。

## 10. 實作時的決定

設計沒寫到、或實作時改變的地方：

| 決定 | 理由 |
|---|---|
| 執行與行程群組放在 `agent/tools/shell.py`，`bash.py` 只有工具本身 | 執行的部分（輸出、群組、守護行程）和「模型看到的工具」分開測試；`shell.py` 不知道核准和事件 |
| 會啟動行程的測試放在 `tests/integration/agent/`，`tests/unit/` 只放不碰行程的部分 | 和既有的分層一致：unit 不開 socket、不開子行程 |
| 守護行程在每次建立指令**之前**確認還活著 | 如果在建立之後才發現守護行程起不來，就已經有一個沒人看守的指令在跑；先確認，起不來就不執行 |
| 守護行程的 log 是 `$HARE_LOG_DIR/bash-guard.log`，`HARE_LOG_DIR` 是空的時候不寫 | 它在 hare-core 死掉之後才寫，不能和 hare-core 的滾動 log 共用一個 handler |
| `tool.approve` 的 `reason` 原樣交給模型；「the user denied it: 」由 client 加上（`agent/approval.py` 的 `denied()`） | 管線輸入時 client 要交給模型的是完整的說明（要用 `--bash allow`），不是使用者說的話 |
| `by` 的值：連線名稱（`c3`）、`terminal`（`--local`）、`timeout`、`session`（`allow_session` 記住的）、`mode`（`--bash allow`）、`error` | 每一次執行都查得到是怎麼被允許的；`render.py` 把它們轉成人看得懂的字 |
| `--bash allow` 時仍然發出核准事件 | 只有一條執行路徑；session 檔和畫面上都看得到指令是因為模式而執行的 |
| TUI 用輸入框回答（`y`、`a`、`n 理由`），不用單鍵 | 單鍵容易在打字時誤觸；輸入框本來就有焦點，理由也能一起打 |
| EchoLLM 只在有提供 bash 時才把 `$ ` 開頭的訊息當成指令 | `--bash off` 時照常回話，看得出模型沒有 bash |
| client 顯示 bash 的輸出（前 20 行），其他工具只顯示摘要 | 第一版只印 `ok bash 12ms`，使用者看不到核准的指令做了什麼；協定已經有 `preview`，只改 renderer，不改協定 |
