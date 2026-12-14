# `list_dir` 與 `write_file`：看目錄、寫檔案

狀態：已實作（實作時的決定見 [10](#10-實作時的決定)）。

前提：工具由 `ToolRegistry` 統一查找、驗證、核准、限時（`agent/tools/registry.py`）；需要核准的工具會發出
`approval.requested` / `approval.resolved`，任何觀看 session 的 client 都能回答（[bash 4](bash.md#4-核准)）；
回覆因為 `max_tokens` 被截斷時，裡面的工具呼叫一個都不執行（`agent/loop.py` 的 `CUT_OFF`）。

對應程式碼：新增 `agent/tools/list_dir.py`、`agent/tools/write_file.py`；修改 `agent/approval.py`（`Shown.diff`、`Shown.base`）、
`agent/tools/base.py`（`describe` 改成可以讀檔、可以拒絕）、`agent/tools/registry.py`、`agent/openai_chat.py`（`max_tokens` 可設定）、
`agent_setup.py`（每個工具各自的模式）、`config.py`（`write`、`nim_max_tokens`）、`protocol/common.py`（`ToolMode`）、
`protocol/commands.py`（`session.create` 的 `write`）、`protocol/events.py`（`approval.requested` 的 `diff`）、`core/sessions.py`、
`cli/approval_prompt.py`、`cli/render.py`、`cli/main.py`、`tui/app.py`。

## 0. 為什麼需要

| 現況 | 問題 |
|---|---|
| 看目錄只能靠 bash 的 `ls` | 預設 `--bash ask` 時每個 `ls` 都要人按 y；被問煩了就會改成 `--bash allow`，核准形同虛設。`--bash off` 時模型完全看不到目錄，只能猜檔名 |
| 寫檔只能靠 bash 的 heredoc | 寫到 workspace 以外也不會被擋；內容裡有 `EOF` 或沒加引號的 `$` 就會寫錯；核准時看到的是一大段指令，不是「哪個檔、改了什麼」；寫到一半被取消會留下半個檔案 |
| NIM 的 `max_tokens` 固定 4096 | 一次只能輸出約 12KB 的內容。寫一個大檔，回覆一定被截斷；截斷的呼叫不會執行，所以模型被要求「分成幾次」，但沒有工具能分次寫 |

目標：

1. 模型不必經過核准就能看 workspace 的目錄結構，而且結果的路徑可以直接交給 `read_file`。
2. 模型可以在 workspace 裡建立、覆寫、接續一個文字檔；預設每次都要核准，核准時看到的是 diff。
3. 寫檔和執行指令可以分開設定：例如「寫檔自動允許、指令要問」，或「可以寫檔、不能執行指令」。
4. 被截斷的工具呼叫不會弄壞對話、不會留下半個檔案，模型也有辦法把大檔分次寫完。

## 1. 原則

- **讀不用問，寫一定要問。** `list_dir` 和 `read_file` 一樣唯讀；`write_file` 和 `bash` 一樣走 registry 的核准步驟，不另外發明一套。
- **核准的就是會寫進去的。** 核准時顯示完整的 diff，不截短；寫入時檔案如果已經和顯示時不同，就不寫。
- **只在 workspace 裡。** 兩個工具都用 `ToolContext.resolve`，路徑跑出 workspace（包括透過 symlink）就拒絕。
  這是工具自己的限制，不是沙箱：bash 仍然可以寫任何地方，那由 bash 的核准把關。
- **寫入是原子的。** 先寫暫存檔再 `os.replace`，讀的人只會看到舊的或新的，不會看到一半。
- **不會成功的事，先別問人。** 檔案已經存在、路徑是目錄這類錯誤，在核准之前就回報給模型，不浪費使用者的注意力。
- **失敗要對重複偵測有效。** 回覆內容不放時間、暫存檔名這類每次都不同的東西。

## 2. `list_dir`

```text
list_dir  path="src/hare_code"  depth=2
```

| 輸入 | 型別 | 說明 |
|---|---|---|
| `path` | 字串，預設 `"."` | 相對於 workspace 根目錄 |
| `depth` | 1–5，預設 1 | 1 是只列這一層 |

回傳給模型的內容（路徑相對於 workspace，排序固定）：

```text
src/hare_code/__init__.py  52
src/hare_code/__pycache__/  (not listed)
src/hare_code/agent/
src/hare_code/agent/echo_llm.py  6213
src/hare_code/agent/link.py -> ../../docs/x.md
src/hare_code/agent/out.py -> /etc/hosts (outside the workspace)
[500 entries shown; 37 more not shown. List a subdirectory to see them.]
```

| 決定 | 理由 |
|---|---|
| 每行是完整的相對路徑，不是縮排的樹 | 模型可以原樣交給 `read_file`、`write_file`，不必自己拼路徑；多花的 token 由筆數上限控制 |
| 目錄以 `/` 結尾，檔案後面是位元組數 | 一眼分得出目錄和檔案；大小讓模型決定要不要用 `offset` 分頁讀。用位元組，不用 `4.2K`，結果才固定 |
| 依路徑排序 | 同樣的目錄每次結果相同，重複偵測才有效 |
| `.git`、`node_modules`、`.venv`、`venv`、`__pycache__`、`.mypy_cache`、`.pytest_cache`、`.ruff_cache`、`.tox` 只列名稱，加上 `(not listed)` | 這些目錄很大又很少需要看；列出名稱讓模型知道它存在，真的需要時可以用 `path` 直接列它 |
| 不讀 `.gitignore` | 規則很多（否定、巢狀、全域設定），做一半比不做更容易誤導；固定清單已經擋掉大部分的雜訊。見 6 |
| 隱藏檔照常列出 | `.env.example`、`.github/` 這類檔案常常就是要找的東西；列出名稱不會洩漏內容 |
| symlink 不追進去，寫成 `name -> target`；指到 workspace 外面的加上 `(outside the workspace)` | 避免繞圈和跑出 workspace；`read_file` 本來就會拒絕外面的路徑，事先標出來省一次失敗 |
| 最多 500 筆，超過時最後一行說還有幾筆 | 一次約 5k token；說明要列子目錄，模型才知道下一步 |
| 空目錄回傳 `(empty directory)` | 和 `read_file` 的 `(empty file)` 一致 |
| `read_only=True`，不需要核准，不論 `--bash`、`--write` 是什麼都有 | 讀目錄的風險和 `read_file` 相同 |

錯誤：`directory not found: x`、`x is a file, not a directory`（並建議用 `read_file`）、`path is outside the workspace: x`。

## 3. `write_file`

```text
write_file  path="src/a.py"  mode="overwrite"  description="Fix the off-by-one in count_lines"  content="..."
```

| 輸入 | 型別 | 說明 |
|---|---|---|
| `path` | 1–1000 字元 | 相對於 workspace 根目錄 |
| `content` | 0–64,000 字元 | 要寫入的文字，原樣寫入，不補換行 |
| `mode` | `create`（預設）、`overwrite`、`append` | 見下表 |
| `description` | 1–200 字元，必填 | 這次修改的目的，顯示在核准提示上 |

| `mode` | 檔案不存在 | 檔案已存在 |
|---|---|---|
| `create` | 建立，必要時建立上層目錄 | 拒絕：`src/a.py already exists: read it, then write it with mode=overwrite` |
| `overwrite` | 拒絕：`file not found: src/a.py (use mode=create)` | 整個換成 `content` |
| `append` | 拒絕：`file not found: src/a.py (use mode=create)` | 把 `content` 接在最後 |

回傳給模型的內容：

```text
created src/a.py: 42 lines, 1234 bytes
overwrote src/a.py: 40 lines -> 42 lines
appended 10 lines to src/a.py: now 52 lines
```

| 決定 | 理由 |
|---|---|
| 預設 `create`，覆寫要明說 `overwrite` | 模型以為檔案不存在、其實存在時，不會默默蓋掉；錯誤訊息要它先讀 |
| 有 `append` | 大檔分次寫的唯一方法：第一段 `create`，其餘 `append`。見 4 |
| 不做「改其中一段」 | 那是 `edit_file`（舊字串換新字串）的工作，見 6。這一版先讓模型能寫新檔、能整檔改小檔 |
| `content` 最多 64,000 字元 | 約一次回覆的上限的 5 倍，夠大；也讓核准時的 diff 一定放得進一行事件（5） |
| 覆寫時，原本的檔案最多 128 KB | diff 要包含舊內容；更大的檔案應該用 `edit_file` 或 bash。錯誤訊息照實說 |
| 原本的檔案是二進位（前 8 KiB 有 NUL，或不是 UTF-8）就拒絕 | 和 `read_file` 判斷二進位的方式相同；覆蓋圖片這類檔案很少是本意 |
| 拒絕寫進 `.git/` | 改壞 git 內部檔案的代價太高；真的需要時用 bash，由 bash 的核准把關 |
| 先寫同一目錄的暫存檔 `.<name>.hare-<隨機>`，再 `os.replace` | 原子替換；同一目錄才在同一個檔案系統。`finally` 刪掉沒用到的暫存檔，取消時也一樣 |
| 覆寫時保留原本的權限位元 | 否則可執行的 script 會變得不可執行 |
| 路徑是 symlink 時，寫到它指向的檔案 | `os.replace` 直接對 symlink 會把連結本身換成檔案；所以對 `resolve` 之後的路徑操作，而那個路徑一定在 workspace 裡 |
| 編碼一律 UTF-8，換行原樣 | 不猜原檔的編碼；非 UTF-8 的檔案在上一條就被拒絕了 |
| 回覆內容只有行數和位元組數 | 固定，重複偵測有效；完整的內容已經在模型自己的呼叫裡 |
| 每次寫入記一筆 log `file write`：session、`call_id`、路徑、模式、位元組數 | 和 `bash run` 一樣，事後查得到改過什麼 |

### 3.1 核准前先準備：`describe` 可以讀檔、可以拒絕

現在 `Tool.describe` 是 `(args) -> Shown`，只能把輸入轉成要顯示的內容。`write_file` 要顯示 diff，就得先讀原本的檔案；
「已經存在」「是二進位」這類錯誤也應該在問人之前就回報。所以改成：

```python
describe: Callable[[I, ToolContext], Awaitable[Shown]] | None
```

- `describe` 可以丟 `ToolError`：registry 直接把它當成這次呼叫的錯誤結果，**不發核准事件、不問人**。
- bash 的 `describe` 只是改成 async，行為不變。

### 3.2 寫入時檔案已經變了

使用者可能花幾分鐘才回答，這段時間裡，那個檔可能已經在編輯器裡被改過了。照著舊的 diff 寫下去，會蓋掉他看不到的修改。

- `Shown` 新增 `base: str | None`：`describe` 讀檔時記下內容的 SHA-256（檔案不存在時是 `None`）。
- registry 執行工具時，把這次的 `Shown` 放進 `CURRENT_SHOWN`（ContextVar，和 `CURRENT_CALL_ID` 同一種做法）。
- `write_file` 寫入前再算一次；和 `base` 不同就不寫：
  `src/a.py changed while waiting for approval; nothing was written. Read it again before writing.`

## 4. 被截斷的工具呼叫

| 情況 | 現在怎麼處理 | 這份設計補什麼 |
|---|---|---|
| 回覆在 `max_tokens` 被截斷，裡面有工具呼叫 | 一個都不執行，每個都回 `CUT_OFF`，對話繼續（`agent/loop.py`） | 不變。所以一個被截斷的 `write_file` 永遠不會寫出半個檔案 |
| 截斷讓參數變成不完整的 JSON（`{"path": "a.py", "content": "x`） | `parse_arguments` 把原文放進 `invalid_json_arguments`；下一次請求用 `json.dumps` 送回，是合法的 JSON | **補測試**：從「NIM 回了半截 JSON」到「下一次請求的 `arguments` 是合法 JSON、`tool_call_id` 配得上」整條路徑，目前只有 `parse_arguments` 的單元測試 |
| 參數不是 JSON，但 `finish_reason` 不是 `length`（有些伺服器會這樣） | registry 驗證失敗，模型收到 `path: Field required; invalid_json_arguments: Extra inputs are not permitted`，看不懂發生什麼事 | registry 認得 `invalid_json_arguments`，改回 `the arguments of write_file are not a JSON object (cut off?): {"path": "a.py", "content": "x...`（原文最多 200 字元） |
| 要寫的內容超過一次回覆能輸出的量 | `CUT_OFF` 叫模型「分成幾次」，但沒有工具做得到 | `write_file` 的 `append`；system prompt 和 `CUT_OFF` 都說明「先 `create` 第一段，再 `append` 其餘」 |
| `max_tokens` 固定 4096 | 無法調整 | 新增 `HARE_NIM_MAX_TOKENS`（預設 4096，256–65536），模型支援更長的輸出時可以調大 |

**分次寫被打斷**：`create` 之後、`append` 完成之前 turn 被取消，檔案會只有前幾段。這不算「半個檔案」：每一次寫入本身都是完整的，
而且模型的對話紀錄裡記得寫到哪一段。結果是 `INTERRUPTED` 或 `NOT_STARTED`，模型下一輪看得到。

**被截斷的內容仍然留在對話紀錄裡**：被截斷的 `write_file` 會連同那段不完整的 `content`（最多約 4096 token）一起送回給模型。
這會多花 token，但不能拿掉：`tool_use` 和 `tool_result` 要一一配對，改寫歷史正是「弄壞對話」的來源；而且模型需要看到自己在哪裡被截斷。

## 5. 核准

### 5.1 每個工具各自的模式

現在核准和 bash 綁在一起：`agent_setup.approver(mode)` 在 `--bash off` 時回傳 `None`，`write_file` 會變成「沒人能核准」而一律被拒。所以拆開：

| 設定 | 值 | 預設 |
|---|---|---|
| `HARE_BASH` / `--bash` | `ask`、`allow`、`off` | `ask`（不變） |
| `HARE_WRITE` / `--write` | `ask`、`allow`、`off` | `ask` |

- `BashMode` 改名為 `ToolMode`（`config.py` 和 `protocol/common.py` 各一份，drift 測試跟著改）。
- `session.create` 新增 `write: ToolMode | null`，`null` 表示用 hare-core 的設定，和 `bash` 相同。
- `off` 的工具不註冊，模型看不到它，system prompt 也不提它。
- `ToolContext.approver` 仍然只有一個：`agent_setup.approver(modes, ask)` 依 `request.tool` 查模式，`allow` 就回
  `Approval("allow", by="mode")`，`ask` 就交給 `ask`。registry 不需要知道有幾種模式。

### 5.2 `allow_session` 記住什麼

registry 用 `(工具, Shown.command)` 記住「這個 session 都允許」。`write_file` 的 `command` 是 `write src/a.py`，不含模式和內容，
所以按 `a` 的意思是：**這個 session 裡，寫入這個路徑都不再問**。

| 選項 | 為什麼沒選 |
|---|---|
| 記住完全相同的內容 | 同樣的內容幾乎不會再寫一次，等於沒有 `a` |
| `a` 等於「所有寫入都允許」 | 範圍太大；需要這樣的人可以用 `--write allow` |

提示文字照實寫出範圍：`[a] writes to this file for the session`。

### 5.3 顯示

```text
  -> write_file path=src/a.py mode=overwrite description=Fix the off-by-one in count_lines content=def count_lines...
  ? write_file wants to: Fix the off-by-one in count_lines
    write src/a.py
    --- src/a.py
    +++ src/a.py
    @@ -10,3 +10,3 @@
     def count_lines(text):
    -    return text.count("\n")
    +    return text.count("\n") + 1
    ! overwrites an existing file
  allow? [y] once  [a] writes to this file for the session  [n] no >
```

- `Shown` 新增 `diff: str | None`；`approval.requested` 新增同名欄位（可以被截斷的欄位，和 `command` 一樣）。
- diff 是 3 行上下文的 unified diff：`create` 是 `--- /dev/null` 加上全部內容；`append` 自然只顯示最後幾行和新加的部分。
- **diff 整段顯示，不截短**，理由和 bash 的指令相同：核准的必須是完整的內容。3 的大小限制保證它放得進一行事件；
  萬一仍然被截斷（`truncated`），提示會多一行 `! shown in part: ...`，使用者可以拒絕。
- renderer 只在 bash 的指令前面加 `$`；其他工具的 `command` 原樣顯示，後面接 diff。
- `warnings`：覆寫時 `overwrites an existing file`；建立上層目錄時 `creates directories: src/new/`。
- `approved (--bash allow)` 要知道是哪個工具：renderer 從同一個 `call_id` 的 `approval.requested` 記下工具名稱，
  印出 `approved (--write allow)`。
- 管線輸入時的拒絕理由改成依工具說明要加哪個參數（`--bash allow` 或 `--write allow`）。
- TUI 等待核准時的提示改成不限於指令：`Allow the request above? y: once  a: for this session  n [why]: no`。

## 6. 不涵蓋的部分

- **`edit_file`（把一段舊文字換成新文字）**：改大檔的一小段時，`overwrite` 要重寫整個檔案，超過輸出上限就做不到。
  這是下一步，核准方式和 `write_file` 相同（`describe` 算出 diff），所以這次的 3.1、3.2、5 都是為它鋪路。
- **刪除、搬移檔案**：用 bash。
- **讀 `.gitignore`**：見 2。如果之後發現固定清單不夠，再考慮用 `git ls-files` 而不是自己解析規則。
- **搜尋（glob、grep）**：用 bash，或之後另外設計。
- **限制 bash 只能寫 workspace**：這需要沙箱，不在這個階段。

## 7. 考慮過但沒採用

| 做法 | 為什麼沒採用 |
|---|---|
| 不加工具，全部用 bash | 見 0：唯讀的操作也要核准，使用者會關掉核准；寫檔沒有範圍限制、沒有 diff、不是原子的；`--bash off` 時什麼都做不了 |
| `list_dir` 輸出縮排的樹 | 省 token，但模型要自己拼出路徑，常常拼錯；用筆數上限控制長度比較直接 |
| `write_file` 不需要核准 | 寫檔會改動使用者的程式碼，和執行指令一樣需要同意；不想被問的人可以用 `--write allow` |
| 寫檔沿用 `--bash` 的模式 | 「寫檔自動、指令要問」是很常見的需求，綁在一起就做不到；`--bash off` 時也會連寫檔一起關掉 |
| 核准時只顯示 diff 的前幾十行 | 核准沒看到的內容沒有意義；改成在 3 限制大小 |
| 截斷時把不完整的 `content` 從歷史裡拿掉 | 改寫歷史容易讓 `tool_use` 和 `tool_result` 對不上；模型也需要知道在哪裡被截斷 |
| 用 `fcntl` 鎖住檔案，防止核准期間被改 | 使用者的編輯器不會理會這種鎖；寫入前比對 SHA-256（3.2）就夠了 |

## 8. 測試

| 層級 | 檔案 | 驗證什麼 |
|---|---|---|
| `list_dir` | `tests/unit/agent/tools/test_list_dir.py` | 排序固定；`depth`；略過清單中的目錄只列名稱；隱藏檔；symlink 不追進去、指到外面的有標示；500 筆上限與說明；空目錄；不是目錄、不存在、跑出 workspace 的錯誤 |
| `write_file` | `tests/unit/agent/tools/test_write_file.py` | 三種 `mode` 在檔案存在、不存在時的結果；上層目錄；內容和舊檔的大小限制；二進位與非 UTF-8 拒絕；`.git/` 拒絕；保留權限；寫 symlink 指向的檔案；寫入時檔案已改變就不寫；取消時沒有暫存檔留下；回覆內容固定 |
| 核准前準備 | `tests/unit/agent/tools/test_approval.py` | `describe` 丟 `ToolError` 時不發核准事件、不問人；diff 出現在 `approval.requested`；`a` 只放行同一個路徑 |
| 模式 | `tests/unit/core/test_approvals.py`、`tests/unit/test_config.py` | `HARE_WRITE`、`--write`、`session.create` 的 `write`；`--bash off --write ask` 時寫檔仍然會問；`off` 時沒有那個工具 |
| 截斷 | `tests/unit/agent/test_openai_chat.py`、`tests/unit/agent/test_loop.py` | NIM 回 `finish_reason: length` 和半截 JSON：不執行，下一次請求的 `arguments` 是合法 JSON、id 配得上；非 `length` 的壞 JSON 得到看得懂的錯誤；`HARE_NIM_MAX_TOKENS` 進到請求裡 |
| client | `tests/unit/cli/test_render.py`、`tests/integration/test_tui.py` | diff 整段顯示、bash 以外不加 `$`、`approved (--write allow)`；TUI 回答寫檔的核准 |
| e2e | `tests/e2e/test_files.py` | `hare chat --local --write allow` 用 EchoLLM 的 `> path` 寫一個檔，再 `list_dir` 看到它 |

EchoLLM 新增：`ls PATH` 呼叫 `list_dir`；`> PATH: 內容` 呼叫 `write_file`（`mode=create`）。e2e 和示範都不需要真的模型。

## 9. 實作步驟

每一步都先寫測試，跑起來是紅的，再寫實作。

1. `list_dir`：工具、註冊到預設工具、EchoLLM 的 `ls`。不碰核准，可以單獨合併。
2. 截斷：NIM 半截 JSON 的整條路徑測試、`invalid_json_arguments` 的錯誤訊息、`HARE_NIM_MAX_TOKENS`。也可以單獨合併。
3. 核准的準備工作：`describe` 改成 async 並可以丟 `ToolError`、`Shown.diff`、`Shown.base`、`CURRENT_SHOWN`；bash 改用新的簽名。
4. 模式拆開：`ToolMode`、`HARE_WRITE`、`--write`、`session.create` 的 `write`、`agent_setup.approver(modes, ask)`。
5. `write_file`：工具、原子寫入、寫入前比對、log；system prompt 和 `CUT_OFF` 說明分次寫。
6. 協定與 client：`approval.requested` 的 `diff`、renderer、終端機提示、TUI 的文字；`make docs`。
7. EchoLLM 的 `>`；e2e；README、RUNBOOK（設定、核准、故障排查）。

## 10. 實作時的決定

- **`describe` 拿到 `ToolContext`**：簽名是 `async (args, ctx) -> Shown`，`write_file` 才能解析路徑、讀現有的檔案。
  它在 thread 裡讀檔，和真正的寫入一樣，不擋住 event loop。`describe` 自己當掉（不是 `ToolError`）時，
  當成工具內部錯誤，不問人也不執行。
- **寫入前重新算一次**：`write_file` 執行時不沿用 `describe` 的結果，而是重新讀檔、重新檢查一次所有規則，
  再和 `CURRENT_SHOWN` 的 `base` 比對。所以核准期間檔案被建立（`create` 時）或被刪掉，也一樣會被擋下。
- **`approver(modes, ask)` 的回傳值**：所有開著的工具都是 `ask` 時直接回傳 `ask`，都是 `allow` 時回傳 `allow_all`，
  兩者混用時才包一層依 `request.tool` 分派的函式；全部 `off` 時回傳 `None`。
- **renderer 預設工具是 bash**：`approval.resolved` 之前沒看到對應的 `approval.requested`（例如從中途開始看）時，
  `by: "mode"` 照舊印成 `approved (--bash allow)`。
- **新檔案的權限**：`0o666` 扣掉 umask，和 shell 的 `>` 一樣；`mkstemp` 給的 `0o600` 會被換掉。
- **`.git` 的判斷**：路徑裡任何一段是 `.git` 就拒絕，包括子模組的 `.git`。
- **測試預設關掉寫檔**：和 `HARE_BASH=off` 一樣，測試的環境和 `Config` 預設 `HARE_WRITE=off`，需要的測試自己打開，
  原有的工具清單測試不受影響。
