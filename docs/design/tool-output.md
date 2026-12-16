# 工具輸出太長時：保留開頭和結尾

狀態：設計中。

前提：工具的結果先由工具自己限制長度，再經過 `ToolRegistry` 的最後防線（`MAX_RESULT_CHARS`），完整地進 history 和 session 檔；
`core/wire.py` 從結果做出 `tool.finished` 的 `preview`，`TerminalRenderer` 再從 `preview` 印出畫面（`hare chat`、`hare tui`、`hare replay` 共用）。

對應程式碼：新增 `agent/tools/cut.py`（`head_tail`、`cut_note`）；修改 `agent/tools/registry.py`（`_cap`）、`agent/tools/shell.py`（`Output.text`）、
`agent/tools/read_file.py`（負的 `offset`）、`protocol/events.py`（`ToolFinishedEvent.tail`）、`core/wire.py`、`cli/render.py`。
實作後，[bash 3](bash.md) 和 [files](files.md) 裡關於截斷的部分改成指向這份文件。

## 0. 為什麼需要

很多輸出的重點在結尾：測試報告最後幾行才說幾個失敗、哪個失敗；Python traceback 的錯誤在最後一行；編譯錯誤、`git log`、
看 log 檔的最新幾筆，要的都是後面。現在每一層各自截斷，大多只留開頭：

| 截斷的地方 | 留下 | 丟掉 | 結果 |
|---|---|---|---|
| `bash`（`shell.Output`） | 前 10,000、後 20,000 字元 | 中間 | 模型看得到結尾。但切點按字元，頭尾可能是半行 |
| `ToolRegistry._cap` | 前 50,000 字元 | 後面 | 只有開頭。現在沒有內建工具會碰到，但之後的工具會 |
| `tool.finished` 的 `preview` | 前 4,096 字元 | 後面 | **畫面只拿得到開頭** |
| 畫面（`TerminalRenderer._output`） | `preview` 的前 20 行 | 後面 | `pytest` 失敗時，人看到的是 `collected ...`、`F.....`，看不到 `FAILED ...` 和 `1 failed` |
| `read_file` | 從 `offset` 往後一頁 | 後面（可以再讀） | 只能往後讀；要看檔案最後 50 行，得先知道總行數，或改用 `bash tail` |

最嚴重的是畫面：核准了一個指令的人，看不到它失敗在哪裡。模型看得到，但人得去翻 session 檔，或相信模型的轉述。

目標：

1. **畫面看得到結尾**：結果太長時，畫面顯示開頭幾行和結尾較多行，中間說明省略了多少。
2. **一條規則**：每一層要截斷時，都用同一個函式，保留前後、偏重結尾、切在行的邊界、中間寫出省略了什麼、怎麼看到。
3. **`read_file` 可以從結尾讀**。
4. 短的輸出完全不變。

## 1. 原則

- **偏重結尾。** 結論、錯誤、摘要、結束狀態通常在後面，開頭通常是「開始做什麼」。保留的量大約開頭 1/3、結尾 2/3，和 `bash` 現在的比例相同。
- **切在行的邊界。** 被切成半行的內容比沒有更糟：`FAILED tests/unit/test_mem` 會讓模型和人猜錯。
- **省略的地方要說清楚**：在哪裡、省略了多少（行數和字元數）、怎麼看到。模型才知道下一步該縮小輸出，而不是照著殘缺的結果下結論。
- **能補回來的，給補回來的方法；補不回來的，說明怎麼縮小。** `read_file` 能分頁，說下一個 `offset`；`bash` 的中間已經丟了，說「用 `grep`、`tail`、`-q` 再跑一次」。
- **只截一次。** 每一層的上限要讓下一層不必再截：工具自己的上限小於 registry 的，`bash` 的結果就不會被 registry 再切。

## 2. `head_tail`：一條共用的規則

```python
# agent/tools/cut.py
HEAD_SHARE = 1 / 3


def head_tail(text: str, limit: int, *, hint: str = "") -> str:
    """`text` if it is at most `limit` characters; else its start and its end, at most
    `limit` characters together, and between them a note of what was cut.

    The start is about HEAD_SHARE of `limit`, the end the rest. Both are moved to whole
    lines: the start back to its last newline, the end forward past its first one. A text
    with no newline near a cut point is cut there, mid-line.

    hint: how to see what was cut, added to the note.
    """


def cut_note(lines: int, chars: int, hint: str = "") -> str:
    """`[... 1834 lines (98412 characters) cut here; <hint> ...]`"""
```

省略的說明單獨一行，放在兩段之間：

```text
[... 1834 lines (98412 characters) cut here; run it again narrower: grep, tail, head, -q ...]
```

- 行數是被省略的部分裡有幾個換行；字元數是 `len(text) - len(start) - len(end)`。
- `hint` 由呼叫的一方給：registry、`bash` 各自說自己的補救方法（第 3、4 節）。
- 純函式，不做 I/O。`bash` 是邊讀邊丟的串流，不能用 `head_tail`（第 4 節），但說明由同一個 `cut_note` 產生，格式相同。

## 3. 最後防線：`ToolRegistry._cap`

```python
def _cap(self, output: str) -> str:
    return head_tail(
        output,
        self._max_result_chars,
        hint="the tool's result was too long; ask it for less",
    )
```

- 改之前只留前 50,000 字元，說明在最後：`...[output truncated: N more characters not shown]`。
- 現在沒有內建工具會碰到它：`read_file` 的一頁停在 `MAX_PAGE_CHARS`，`bash` 最多 30,000 字元加說明，`memory_read` 的檔案最多 16 KiB；
  `list_dir` 500 筆都是很長的路徑時才可能。它保護的是之後的工具。

## 4. `bash`：切在行的邊界

`shell.Output` 邊讀邊留前 `HEAD_CHARS`、後 `TAIL_CHARS` 字元，比例不變（10,000 / 20,000）。改的只有 `text()`：

- 開頭退回最後一個換行之前，結尾前進到第一個換行之後；被移出去的半行算進省略的部分。
- `Output` 另外數讀到的換行總數，省略的行數 = 總數 − 留下的兩段裡的換行數。
- 說明改用 `cut_note`，`hint` 是 `run it again narrower: grep, tail, head, -q`：

```text
exit code 1
============================= test session starts ==============================
...
[... 1834 lines (98412 characters) cut here; run it again narrower: grep, tail, head, -q ...]
...
========================= 1 failed, 1394 passed in 8.17s =========================
```

`bash` 的第一行是結束狀態（`exit code 1`），由 `bash.py` 接在輸出前面，不在 `Output` 裡，一定留著。

## 5. 畫面：`tool.finished` 也帶結尾

### 5.1 協定

`ToolFinishedEvent` 新增：

```python
tail: str | None = Field(
    max_length=PREVIEW_MAX_CHARS,
    description="The end of the result, after the preview; null when the preview is all of it",
)
```

- `preview` 的意思不變：結果的前 `PREVIEW_MAX_CHARS` 字元。
- `tail` 是結果最後最多 `PREVIEW_MAX_CHARS` 字元，**從 `preview` 結束之後開始取**，兩者不重疊；
  起點在一行的中間時，前進到下一個換行之後，所以 `tail` 一定從完整的一行開始。
- `truncated` 的意思不變（`preview` 不是全部）。驗證：`truncated` 為假時 `tail` 必須是 `null`；
  `len(preview) + len(tail) <= content_chars`。
- 一行放得下：`preview` 和 `tail` 各 4,096 字元，JSON 最壞每字元 6 位元組，合計約 49 KB，遠小於 `MAX_LINE_BYTES`（1 MiB）。
- 舊版的 client 不認得 `tail`（`extra="forbid"`），和之前加 `opened_seq` 一樣：`hare` 和 `hare-core` 的版本不同時本來就會警告。

### 5.2 顯示

`TerminalRenderer._output`（目前只用在 `bash`，`OUTPUT_SHOWN`）：

| 結果 | 畫面 |
|---|---|
| 狀態行之後不超過 20 行，而且 `preview` 是全部 | 全部，和現在相同 |
| 更長 | 開頭 `MAX_HEAD_LINES = 5` 行、一行省略說明、結尾 `MAX_TAIL_LINES = 15` 行 |

```text
  error bash  8213ms  exit code 1
    ============================= test session starts ==============================
    platform darwin -- Python 3.12.8, pytest-9.2.0
    collected 1395 items

    tests/unit/agent/test_memory.py .....F
    ... 98412 characters not shown ...
    FAILED tests/unit/agent/test_memory.py::test_a_cut_never_splits_a_character - assert ...
    ========================= 1 failed, 1394 passed in 8.17s =========================
```

- 開頭取自 `preview`，結尾取自 `tail`（沒有 `tail` 時取自 `preview` 的最後幾行）；說明裡的字元數 = `content_chars` 減去畫面上顯示的字元。
- 每行最多 `MAX_OUTPUT_LINE_CHARS`（200）字元，和現在相同。
- `hare tui`、`hare replay` 用同一個 renderer，一起改好。

## 6. `read_file`：可以從結尾讀

`offset` 可以是負數：`offset=-N` 從倒數第 N 行開始，往後照常讀 `limit` 行。

```text
read_file path=app.log offset=-50
  2951	...
  ...
  3000	...
[lines 2951-3000 of 3000]
```

- 範圍：`-MAX_LINES` 到 `-1`，以及 1 以上；`0` 是錯誤。超過檔案的行數（`offset=-50`，檔案只有 20 行）就從第 1 行開始。
- 實作：串流讀過整個檔案，用 `deque(maxlen=N)` 只留最後 N 行（每行已經截到 `MAX_LINE_CHARS`），所以大檔案也不會整個讀進記憶體；
  讀完才知道總行數和起點的行號。
- 負的 `offset` 時，結尾一律加一行 `[lines A-B of T]`，模型才知道自己在檔案的哪裡、往前要讀哪裡；
  一頁超過 `limit` 或 `MAX_PAGE_CHARS` 時，照常是 `... more follow. Call read_file with offset=B+1 to continue.]`。
- 工具說明加一句：`offset=-50 reads the last 50 lines`。

## 7. 不涵蓋的部分

- **`list_dir`。** 目錄沒有「結論在後面」，保留前 500 筆、提示列子目錄就好。
- **`bash` 的比例。** 10,000 / 20,000 已經偏重結尾。
- **history 裡舊的工具結果。** 很長的結果一直留在 history，每次呼叫 LLM 都再送一次；那是 history 的壓縮，另一件事。
- **依工具調整的比例**（例如 `git log` 要開頭）。`git log` 本身是新的在前，但它的輸出由使用者用 `-n` 控制，比在截斷時猜意圖可靠。
- **畫面上顯示 `bash` 以外工具的輸出。** 其他工具成功時仍然只顯示 `ok`，失敗時只顯示第一行。

## 8. 考慮過但沒採用

| 做法 | 沒採用的原因 |
|---|---|
| 只留結尾 | 開頭也有用：指令印的第一行常常說明它在做什麼、用了哪個設定 |
| 開頭、結尾各一半 | 結論多半在結尾；1/3 對 2/3 和 `bash` 現在的經驗一致 |
| `preview` 改成「頭＋說明＋尾」的一個字串 | 改變了 `preview` 的意思，舊 client 會把說明當成輸出顯示；分成兩個欄位，舊的意思不變 |
| `tail` 和 `preview` 可以重疊 | 畫面要自己去掉重複的部分；從 `preview` 結束之後取，兩段一定接得起來或中間有缺口，缺口多大一看就知道 |
| 在 registry 依工具名稱決定留哪一段 | 又回到「registry 知道每個工具」；工具自己最清楚，registry 只做通用的最後防線 |
| `read_file` 加一個 `tail=true` 參數 | 和 `offset`、`limit` 的組合多一種意思要解釋；負的 `offset` 是常見的寫法（Python 的索引），而且和往後分頁接得起來 |
| 截斷時把完整輸出存成檔案，讓模型之後讀 | 多一種要清理的暫存檔，而且 `bash` 的中間是邊讀邊丟的，存下來就得留整段；先用「縮小輸出再跑一次」 |

## 9. 測試

- `test_cut.py`：
  - 不超過 `limit` 時原樣；超過時頭約 1/3、尾約 2/3，兩段合計不超過 `limit`。
  - 切點退到行的邊界；沒有換行的長字串照字元切。
  - 說明裡的行數、字元數正確；`hint` 出現在說明裡。
- `test_registry.py`：超過 `max_result_chars` 的結果保留頭尾，說明在中間。
- `test_shell.py` / `test_bash.py`：`Output` 的頭尾都是完整的行；省略的行數正確；結束狀態一定在第一行；短輸出不變。
- `test_wire.py`：短結果沒有 `tail`；長結果的 `tail` 從 `preview` 之後、從完整的一行開始；兩者合計不超過 `content_chars`；放得進一行。
- `test_events.py`（protocol）：`tail` 的驗證規則，以及每種事件都有例子。
- `test_render.py`：短輸出和現在一字不差；長輸出顯示頭 5 行、說明、尾 15 行；沒有 `tail` 時從 `preview` 取結尾。
- `test_read_file.py`：`offset=-N` 讀最後 N 行；N 大於行數從第 1 行開始；`0` 是錯誤；結尾的 `[lines A-B of T]`；
  負 `offset` 加上頁面上限時的續讀提示。
- e2e：`hare chat` 跑一個輸出很長而且失敗的指令（`HARE_BASH=allow`，例如印 2,000 行再 `exit 1`），畫面上看得到最後一行。

## 10. 實作步驟

1. 這份文件。
2. 畫面：`ToolFinishedEvent.tail`、`core/wire.py`、`TerminalRenderer._output`；`make docs`。對使用者影響最大，先做。
3. `agent/tools/cut.py` 的 `head_tail`、`cut_note`；`ToolRegistry._cap` 改用它。
4. `shell.Output.text` 切在行的邊界，說明改用 `cut_note`。
5. `read_file` 的負 `offset`。
6. RUNBOOK：畫面怎麼顯示長的輸出、模型看到的截斷說明；README 的文件清單加上這份。
