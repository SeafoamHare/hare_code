# 工具的安全鎖：每個工具先說清楚自己是什麼

狀態：第一步（聲明）已實作（S5，分支 `S5`）。根據這些聲明決定要不要問人、能不能重試，是之後的步驟（[6](#6-不涵蓋的部分)）。

前提：工具是凍結 dataclass `Tool` 的實例（`agent/tools/base.py`），由 `ToolRegistry` 統一查找、驗證、核准、限時
（`agent/tools/registry.py`）。要不要核准，目前由每個工具自己的 `needs_approval` 決定；`read_only` 寫了但還沒人用。

對應程式碼：修改 `agent/tools/base.py`（`Effect`、`Tool.params_model`、`Tool.effect`、`Tool.idempotent`）、
`agent/tools/registry.py`、`agent/tools/__init__.py`，以及每個工具的定義（`read_file.py`、`list_dir.py`、`tasks.py`、
`write_file.py`、`bash.py`）。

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
- **一件事只寫一個地方。** `read_only` 不再是欄位，而是由 `effect is Effect.READ` 推出來，兩者不可能互相矛盾。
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
| `bash` | `SYSTEM` | `False` | 任何指令都可能執行 |

這張表也寫成測試（`tests/unit/agent/tools/test_declarations.py`）：新增工具時，要嘛把它加進表裡，要嘛測試失敗，
沒有「忘了想」這個選項。

## 4. 和現有欄位的關係

| 欄位 | 之後 |
|---|---|
| `input_model` | 改名為 `params_model` |
| `read_only` | 從欄位改成 property：`effect is Effect.READ` |
| `needs_approval` | 暫時不變。由 `effect` 推出要不要問人，是安全鎖的下一步 |
| `timeout_s`、`describe` | 不變 |

## 5. 沒聲明的工具

```python
Tool("plugin_x", "...", XInput, run)  # 沒寫 effect、idempotent
# effect     -> Effect.SYSTEM
# idempotent -> False
# read_only  -> False
```

和 `bash` 受到一樣的對待。目前 `needs_approval` 還是各自設定，所以這一步只改變「工具說了什麼」；等安全鎖開始依 `effect`
決定核准，沒聲明的工具就會和 `bash` 一樣，每次都要問人。

## 6. 不涵蓋的部分

- **依 `effect` 決定核准。** 例如 `READ`、`SESSION` 不問，`WORKSPACE`、`SYSTEM` 照 session 的模式問；`needs_approval` 屆時可能拿掉。
- **依 `idempotent` 決定重試。** 例如逾時或恢復 session 時，只自動重送 `idempotent=True` 的呼叫。
- **依呼叫而不是依工具聲明。** 例如 `write_file` 的 `mode=overwrite` 其實可以重做；需要時再加一個依參數判斷的函式，預設仍用工具的聲明。
- **把聲明送給 client。** `tool.started` 事件、核准畫面暫時不顯示 `effect`。

## 7. 考慮過但沒採用

| 做法 | 沒採用的原因 |
|---|---|
| 每個工具改成 `Tool` 的子類別，用類別屬性聲明 | 保證和 dataclass 欄位相同（沒寫就繼承基底類別最危險的值），但 8 個工具和約 23 處測試都要改寫 |
| `effect` 預設 `None`，用來分辨「沒聲明」和「聲明為 `SYSTEM`」 | 每個用到它的地方都要處理 `None`；「沒聲明」由第 3 節的測試抓，比在執行時分辨更早 |
| 保留 `read_only` 欄位，和 `effect` 並存 | 兩個欄位可能說法不同，例如 `read_only=True, effect=SYSTEM` |
| 用字串（`"read"`、`"system"`）當 `effect` | 打錯字不會被發現，也不能比大小 |

## 8. 測試

- `test_base.py`：沒聲明時 `effect` 是 `SYSTEM`、`idempotent` 是 `False`、`read_only` 是 `False`；`read_only` 跟著 `effect` 走；`Effect` 的順序。
- `test_declarations.py`：第 3 節的表，對所有內建工具（`default_tools`、`task_tools`、`write_tools`、`bash_tools`）逐一比對，並確認表裡沒有多出或少掉的工具；每個工具都有 `extra="forbid"` 的 `params_model`；
  在核准改由 `effect` 決定之前，`needs_approval` 必須正好等於 `effect >= WORKSPACE`，兩者不能說法不同。

## 9. 實作步驟

1. 這份文件。
2. `base.py`：`Effect`、`params_model`、`effect`、`idempotent`，`read_only` 改成 property；`registry.py` 跟著改名。
3. 每個工具寫上聲明；測試。
