# 工具的安全鎖：每個工具先說清楚自己是什麼

狀態：已實作（S5，分支 `S5`）：第一步，每個工具聲明三件事（[2](#2-三個聲明)–[5](#5-沒聲明的工具)）；第二步，依 `effect` 決定要不要核准
（[6](#6-依-effect-決定要不要核准)）；第三步，依 `idempotent` 告訴模型能不能安全重做（[7](#7-依-idempotent-告訴模型能不能重做)）。
之後補上：把工作交給子 agent 的工具怎麼聲明（[6.3](#63-委派effect-只算工具自己做的事)，S8）。

前提：工具是凍結 dataclass `Tool` 的實例（`agent/tools/base.py`），由 `ToolRegistry` 統一查找、驗證、核准、限時
（`agent/tools/registry.py`）。實作這份設計之前，要不要核准由每個工具自己的 `needs_approval` 決定；`read_only` 寫了但沒人用。

對應程式碼：修改 `agent/tools/base.py`（`Effect`、`ASK_FROM`、`Tool.params_model`、`Tool.effect`、`Tool.idempotent`，
`Tool.needs_approval` 改成由 `effect` 推出）、`agent/tools/registry.py`（逾時訊息、`rerun_note`）、`agent/tools/__init__.py`
（`built_in_tools`、`is_idempotent`）、`agent/loop.py`（被中斷的呼叫）、`agent/resume.py`（當機後補上的結果）、`agent_setup.py`（`approver`），
以及每個工具的定義（`read_file.py`、`list_dir.py`、`tasks.py`、`write_file.py`、`bash.py`）。

## 0. 為什麼需要

| 現況 | 問題 |
|---|---|
| 要不要核准，是每個工具各自寫一個布林值 | 說的是「該怎麼處理」，不是「它會做什麼」。之後要依 session 的模式、重試、平行執行做判斷，手上沒有可以比較的資訊 |
| `read_only` 預設 `False`，`needs_approval` 預設也是 `False` | 新工具忘了寫，就變成「會改東西、但不必問人」：最危險的組合正好是預設值 |
| 沒有地方說「這個呼叫重做一次安不安全」 | 逾時、斷線、恢復 session 之後要不要重送，只能猜 |

目標：每個工具都能從定義上回答三件事，安全鎖只看這三件事，不看工具名稱：

1. **參數長什麼樣子**：`params_model`。
2. **會影響什麼**：`effect`。
3. **重做一次安不安全**：`idempotent`。

## 1. 原則

- **沒說的，就當最危險。** `effect` 的預設是 `Effect.SYSTEM`，`idempotent` 的預設是 `False`。忘了聲明的工具只會被管得太嚴，不會太鬆。
- **聲明的是工具最壞的情況，不是某一次呼叫。** `write_file` 的 `mode=overwrite` 重做一次沒事，但 `mode=append` 會多接一段，所以整個工具是 `idempotent=False`。
- **一件事只寫一個地方。** `read_only` 和 `needs_approval` 不再是欄位，而是由 `effect` 推出來，不可能和它互相矛盾。
- **聲明不是沙箱。** `effect` 是工具作者的承諾，不是執行時的限制；`bash` 宣告 `SYSTEM`，正是因為它什麼都可能做。

## 2. 三個聲明

```python
READ_FILE = Tool(
    name="read_file",
    description="...",
    params_model=ReadFileInput,  # 1. 參數：模型看到的 schema，也是驗證輸入用的 model
    func=read_file,
    effect=Effect.READ,  # 2. 影響：只讀
    idempotent=True,  # 3. 重做：安全
)
```

### 2.1 `params_model`

原本叫 `input_model`，只是改名，意思不變：它既是送給模型的 JSON Schema，也是 `ToolRegistry` 驗證輸入的 model。
它仍然是必填：沒有它就無法驗證輸入，所以不設預設值，交給型別檢查和建構時的錯誤擋下。

### 2.2 `effect`：會影響什麼

由輕到重排序（`Effect` 是 `IntEnum`，可以直接比大小，例如 `tool.effect >= Effect.WORKSPACE`）：

| `Effect` | 意思 | 重做或做錯的代價 |
|---|---|---|
| `READ` | 只讀，不改任何東西 | 無 |
| `SESSION` | 只改這個 session 自己的狀態（任務清單） | 只影響這次對話，看得到、改得回來 |
| `WORKSPACE` | 改 workspace 裡的檔案 | 使用者的檔案變了；有 git 時通常改得回來 |
| `SYSTEM` | 可能影響 workspace 以外的任何東西：別的檔案、行程、網路 | 不一定看得到，也不一定改得回來 |

### 2.3 `idempotent`：重做一次安不安全

同一個呼叫、同樣的參數，做兩次和做一次的結果狀態相同，就是 `True`。回覆的文字可以不同（例如 `task_update` 第二次不會再說
`Now unblocked`），只看狀態。

## 3. 每個工具的聲明

| 工具 | `effect` | `idempotent` | 依據 |
|---|---|---|---|
| `read_file` | `READ` | `True` | 只讀檔 |
| `list_dir` | `READ` | `True` | 只讀目錄 |
| `task_get` | `READ` | `True` | 只讀任務清單 |
| `task_list` | `READ` | `True` | 只讀任務清單 |
| `task_create` | `SESSION` | `False` | 每做一次就多一個任務 |
| `task_update` | `SESSION` | `True` | 設定的是值；`add_blocked_by` / `remove_blocked_by` 重複時維持原樣（[tasks 3.2](tasks.md#32-由不變量推出的決定)） |
| `write_file` | `WORKSPACE` | `False` | `mode=append` 重做會多接一段；`create` 第二次會失敗 |
| `edit_file` | `WORKSPACE` | `False` | `new_string` 包含 `old_string` 時，重做會再改一次（[files 11](files.md#11-edit_file)） |
| `bash` | `SYSTEM` | `False` | 任何指令都可能執行 |
| `memory_read` | `READ` | `True` | 只讀記憶檔（[memory](memory.md)） |
| `memory_write` | `SYSTEM` | `False` | 改的是 workspace 以外、之後每個 session 都會讀的檔案 |
| `agent` | `SESSION` | `False` | 自己不改任何東西，子 agent 的呼叫各自被判定、核准（[6.3](#63-委派effect-只算工具自己做的事)）；重做會再派一個 |
| `agent_result` | `READ` | `True` | 讀子 agent 已經說過的話，每次答案相同 |

這張表也寫成測試（`tests/unit/agent/tools/test_declarations.py`）：新增工具時，要嘛把它加進表裡，要嘛測試失敗，
沒有「忘了想」這個選項。

## 4. 和現有欄位的關係

| 欄位 | 之後 |
|---|---|
| `input_model` | 改名為 `params_model` |
| `read_only` | 從欄位改成 property：`effect is Effect.READ` |
| `needs_approval` | 從欄位改成 property：`effect >= ASK_FROM`（第 6 節） |
| `timeout_s`、`describe` | 不變 |

## 5. 沒聲明的工具

```python
Tool("plugin_x", "...", XInput, run)  # 沒寫 effect、idempotent
# effect     -> Effect.SYSTEM
# idempotent -> False
# read_only  -> False
# needs_approval -> True
```

和 `bash` 受到一樣的對待：每次執行前都要問人，而且不會被任何 `allow` 模式放行（第 6.2 節）。

## 6. 依 `effect` 決定要不要核准

### 6.1 門檻

```python
ASK_FROM = Effect.WORKSPACE


class Tool:
    @property
    def needs_approval(self) -> bool:
        return self.effect >= ASK_FROM
```

| `effect` | 要不要核准 | 工具 |
|---|---|---|
| `READ` | 不問 | `read_file`、`list_dir`、`task_get`、`task_list`、`memory_read`、`agent_result` |
| `SESSION` | 不問：只改這次對話自己的狀態，看得到、改得回來 | `task_create`、`task_update`、`agent`（[6.3](#63-委派effect-只算工具自己做的事)） |
| `WORKSPACE` | 問，照 session 的模式 | `write_file`、`edit_file`（用 `write_file` 的模式） |
| `SYSTEM` | 問，照 session 的模式 | `bash`、`memory_write`（沒有自己的模式，見 6.2），以及所有沒聲明的工具 |

`ToolRegistry.run` 的步驟不變，仍然是「驗證輸入之後、執行之前，`needs_approval` 的工具先問」，只是答案改由 `effect` 決定。
工具不能再自己說「我要問」或「我不用問」：想被問，就聲明更高的 `effect`。結果和改之前完全相同：原本 `needs_approval=True`
的正好是 `write_file` 和 `bash`。

### 6.2 沒有自己模式的工具：一律問人

> 這一節的判斷已經移到 `Policy`（[tool-policy 2](tool-policy.md#2-判定順序)）：`agent_setup.approver` 拿掉了，規則不變。

session 的模式（`--bash`、`--write`，[files 5.1](files.md#51-每個工具各自的模式)）是依工具名稱設定的。`agent_setup.approver` 原本在
「開著的工具都是 `allow`」時直接回傳 `allow_all`，在「全部 `off`」時回傳 `None`。現在 `effect` 達到門檻的工具不只
`bash` 和 `write_file`（例如沒聲明的工具），這兩個捷徑就有漏洞：

| 情況 | 改之前 | 改之後 |
|---|---|---|
| `--bash allow --write allow`，再加一個沒聲明的工具 | `allow_all` 連它一起放行 | 它沒有自己的模式，所以問人 |
| `--bash off --write off`，再加一個沒聲明的工具 | 沒有 approver，一律拒絕，有人在也不能核准 | 問人 |
| 只有 `bash`、`write_file` | 照各自的模式 | 不變 |

規則只有一條：**只有使用者明確設成 `allow` 的工具才不問，其他需要核准的都交給 `ask`。** 所以 `approver` 一定回傳一個
approver，不再回傳 `None`；`allow_all` 只留給測試。`ToolContext.approver` 是 `None`（例如測試裡沒給）時，
仍然一律拒絕，這是 registry 原本的行為。

### 6.3 委派：effect 只算工具自己做的事

> S8 加上的（[subagents 4.2](subagents.md#42-effect-為什麼是-session)）。

`agent` 工具派出一個子 agent。照 2.2 的字面讀，派出 executor 最後會改到 workspace，`agent` 應該是 `WORKSPACE` 以上，每派一次都要問。
這裡定一條例外：

**工具的 `effect` 只算它自己做的事；它交給別的工具做的事，由那些工具自己聲明、自己被核准。**

所以 `agent` 是 `SESSION`：它自己只在這個 session 裡多開一個 agent，其他什麼都不改。子 agent 真正會做的事，
每一件都是它的工具呼叫，經過和父 agent 一樣的檢查：

| 檢查 | 子 agent 的呼叫 |
|---|---|
| 有哪些工具 | 父 agent 的工具裡、角色允許的那些（`Role.allowed_tools`）。session 關掉的工具（例如 `--bash off`），子 agent 也拿不到 |
| `Policy` 的規則 | 同一份，`deny` 照樣生效 |
| 核准 | 同一個 approver，同樣依 `effect` 和 session 的模式；畫面上標出是哪個子 agent 在問（`[1 reviewer]`） |
| 逾時、截斷、`idempotent` 的訊息 | 照第 7 節，和根 agent 相同 |

派出時不問，理由有兩個：

- **同一件事不問兩次。** 派出時核准「派一個 executor」，接著還要核准它的每次寫檔。
- **派出時看不到會做什麼。** 能看到的只有 prompt，具體會改哪個檔、跑哪個指令，要等子 agent 提出呼叫時才知道，那時才是該問的時候。

使用者還是管得到派不派：

- `agent` 的 `subject` 是角色，規則 `deny = ["agent(executor)"]` 讓模型不能派 executor（[tool-policy](tool-policy.md)）。
- `HARE_SUBAGENTS=false` 讓新的 session 根本沒有 `agent` 和 `agent_result`。

**這條例外成立的條件**：交出去的工作必須回到同一個 `ToolRegistry`、同一份 `Policy`、同一個 approver。之後如果有工具把工作交給這些檢查之外的東西
（例如另一台機器上的 agent、一個外部服務），它就不適用這條例外，要照 2.2 聲明那個東西最多能做什麼。

`agent` 的 `idempotent` 是 `False`：重做會再派一個子 agent，executor 可能已經改了一半的檔案。被中斷、逾時（`SUBAGENT_TIMEOUT_S`，1800 秒）
或當機後補上的結果，照第 7 節附上請模型先檢查的話。

## 7. 依 `idempotent` 告訴模型能不能重做

### 7.1 為什麼是告訴模型，而不是自動重送

會重做一個呼叫的一直是模型自己，harness 沒有任何自動重送。可能遇到「要不要再做一次」的地方只有：

| 情況 | 實際會發生在哪些工具 |
|---|---|
| turn 在工具執行中被取消，或行程當掉後恢復 session | 任何工具，最常見的是跑很久的 `bash` |
| registry 的逾時（`timeout_s`） | 幾乎只有 `bash`；`read_file`、`list_dir` 很少，task 工具不會 |

自動重送只能用在 idempotent 的工具，偏偏它們幾乎不會逾時，所以這段程式很少會跑到；恢復時自動補跑，又會多出一個沒有人送出的 turn，
還會打破「歷史等於從 session 檔重建的結果」（[session-resume 1](session-resume.md#1-原則)）。所以不自動重送，
改成把 `idempotent` 寫進模型看到的結果：模型本來就會決定要不要重做，現在它知道重做安不安全。

### 7.2 訊息

兩句話，依工具的 `idempotent` 選一句，接在原本的錯誤後面（`registry.rerun_note`）：

| `idempotent` | 加上的話 |
|---|---|
| `True` | `It is idempotent: running it again is safe.` |
| `False` | `It may have partly completed: check what it did before you run it again.` |

| 情況 | 模型看到的結果 |
|---|---|
| 被取消時正在執行，`read_file` | `cancelled while running. It is idempotent: running it again is safe.` |
| 被取消時正在執行，`bash` | `cancelled while running. It may have partly completed: check what it did before you run it again.` |
| 逾時，`list_dir` | `list_dir timed out after 30s. It is idempotent: running it again is safe.` |
| 逾時，`bash`（registry 的備援逾時） | `bash timed out after 630s. It may have partly completed: check what it did before you run it again.` |
| 被取消時還沒開始（`NOT_STARTED`） | 不變：沒執行過，重做一定安全 |
| 工具本身的 bug（`NO_RETRY_HINT`） | 不變：重做也不會好 |

`INTERRUPTED` 原本是 `cancelled while running; it may have partly completed`，現在是不是 idempotent 的那一句；
idempotent 的另有 `INTERRUPTED_IDEMPOTENT`。所以沒聲明的工具拿到的是保守的那一句。

### 7.3 誰知道 `idempotent`

- **loop**（`agent/loop.py`）：被取消時，用這個 session 的 `ToolRegistry.idempotent(name)` 選訊息；registry 沒有的工具是 `False`。
- **registry 的逾時**：工具就在手上，直接用 `tool.idempotent`。
- **恢復時補上的結果**（`agent/resume.py`）：當機留下「開始了卻沒有 `tool.finished`」的呼叫，重建和 `closing_events` 都要替它補結果，
  但這時還沒有 registry。session 檔裡只會有內建工具的呼叫（`agent_setup.session_tools`），所以用內建工具的表：
  `tools.is_idempotent(name)`，不認得的名稱是 `False`。正常取消的呼叫不受影響：loop 已經把結果寫進 `tool.finished`，重建照抄。

## 8. 不涵蓋的部分

- **依 `effect` 而不是依工具名稱設定模式。** 例如 `--workspace-writes allow` 放行所有 `WORKSPACE` 的工具。目前只有兩個需要核准的工具，依名稱已經夠用。
- **自動重送。** 見 7.1；需要時只對 `idempotent=True` 的呼叫做。
- **等核准時被取消。** 工具其實還沒執行，結果卻是 `cancelled while running`；對不是 idempotent 的工具，模型會被要求去檢查一件沒發生的事。
  要分辨，loop 得知道 registry 停在哪一步，另外處理。
- **bash 自己的逾時。** `timed out after 120s` 是 bash 正常結果的第一行，不是 registry 的錯誤；模型已經知道指令被停掉，不另外加話。
- **依呼叫而不是依工具聲明。** 例如 `write_file` 的 `mode=overwrite` 其實可以重做；需要時再加一個依參數判斷的函式，預設仍用工具的聲明。
- **把聲明送給 client。** `tool.started` 事件、核准畫面暫時不顯示 `effect`。

## 9. 考慮過但沒採用

| 做法 | 沒採用的原因 |
|---|---|
| 每個工具改成 `Tool` 的子類別，用類別屬性聲明 | 保證和 dataclass 欄位相同（沒寫就繼承基底類別最危險的值），但 8 個工具和約 23 處測試都要改寫 |
| `effect` 預設 `None`，用來分辨「沒聲明」和「聲明為 `SYSTEM`」 | 每個用到它的地方都要處理 `None`；「沒聲明」由第 3 節的測試抓，比在執行時分辨更早 |
| 保留 `read_only` 欄位，和 `effect` 並存 | 兩個欄位可能說法不同，例如 `read_only=True, effect=SYSTEM` |
| 用字串（`"read"`、`"system"`）當 `effect` | 打錯字不會被發現，也不能比大小 |
| 保留 `needs_approval` 欄位，讓工具可以覆寫門檻 | 又回到「說怎麼處理」而不是「說會做什麼」；`read_file` 寫上 `needs_approval=False, effect=SYSTEM` 也不會被發現 |
| 在 `tool.started` 事件裡記下 `idempotent`，讓恢復時不必查表 | 要改協定和 `WIRE_PROTOCOL.md`；而 session 檔裡只有內建工具，查表就夠了 |
| 自動重送 idempotent 的呼叫 | 見 7.1 |
| `SESSION` 也要問 | 每建一個任務都要按 y，被問煩了就會改成全部 `allow`，核准形同虛設（[files 0](files.md#0-為什麼需要)） |

## 10. 測試

- `test_base.py`：沒聲明時 `effect` 是 `SYSTEM`、`idempotent` 是 `False`、`read_only` 是 `False`；`read_only` 跟著 `effect` 走；`Effect` 的順序。
- `test_declarations.py`：第 3 節的表，對所有內建工具（`default_tools`、`task_tools`、`write_tools`、`bash_tools`）逐一比對，並確認表裡沒有多出或少掉的工具；每個工具都有 `extra="forbid"` 的 `params_model`；
  只有 `write_file` 和 `bash` 需要核准。
- `test_approval.py`：沒聲明的工具會被問；`READ`、`SESSION` 的工具不問也不發核准事件；`WORKSPACE`、`SYSTEM` 的工具會問。
- `test_agent_setup.py`：沒有自己模式的工具，在全部 `allow`、全部 `off` 時都交給 `ask`；有模式的工具照舊。
- `test_registry.py`：逾時的訊息依 `idempotent` 加上不同的話。
- `test_loop.py`：被取消時正在執行的呼叫，idempotent 與否拿到不同的結果；沒開始的照舊是 `NOT_STARTED`。
- `test_resume.py`：當機留下的呼叫，重建和 `closing_events` 依內建工具的表選訊息，兩者一致。

## 11. 實作步驟

1. 這份文件。
2. `base.py`：`Effect`、`params_model`、`effect`、`idempotent`，`read_only` 改成 property；`registry.py` 跟著改名。
3. 每個工具寫上聲明；測試。
4. `needs_approval` 改成由 `effect` 推出；`agent_setup.approver` 只放行設成 `allow` 的工具；測試裡的工具寫上各自的 `effect`。
5. `rerun_note`；逾時、被取消、當機後補上的結果依 `idempotent` 選訊息；RUNBOOK 的範例跟著改。
