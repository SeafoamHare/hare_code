# `hare tui` 改成滾屏風格

狀態：已實作（實作時的決定見 [12](#12-實作時的決定)）。

前提：`hare tui` 是 Textual 的全螢幕應用（`tui/app.py`）：一條連線同時訂閱全域概覽（`core.subscribe`）和正在看的 session
（`session.subscribe`，`since_seq=0`），事件交給和 `hare chat` 相同的 `TerminalRenderer` 寫成一行行文字（[s2-protocol 圖 D](s2-protocol.md)）。
核准、切換 session、結束時只關掉自己建立的 session，這些行為都已經有整合測試（`tests/integration/test_tui.py`）。

對應程式碼：新增 `tui/controller.py`（從 `tui/app.py` 抽出來的狀態與邏輯）、`tui/scrollback.py`（新的畫面）；
修改 `tui/table.py`（`/sessions` 的表格）、`cli/render.py`（`remember`）、`cli/commands/tui.py`、`cli/main.py`、
`pyproject.toml`（加 `prompt-toolkit`，拿掉 `textual`）；刪除 Textual 畫面 `tui/app.py` 和 `tui/driver.py`。
`hare-core` 和 `protocol/` 都沒有改。

## 0. 為什麼需要

| 現況 | 問題 |
|---|---|
| 對話內容在 Textual 的 `Log` 小工具裡 | 進不了終端機自己的捲動紀錄：不能用終端機往回捲、搜尋（Cmd+F）、選取複製多段 |
| 全螢幕（alternate screen） | 結束 TUI 後畫面整個消失，剛才的對話一行都不留；和 `hare chat`、shell 的使用習慣不同 |
| 上方固定一張 session 表格 | 大部分時間只看一個 session，表格卻一直占掉最多 12 行，對話區反而變小 |
| 切換 session 就清空 `Log`，再從 `since_seq=0` 重播 | 滾屏模式下捲動紀錄清不掉；照做的話每切換一次，看過的內容就重複印一次 |

目標：

1. 對話內容直接印進終端機的捲動紀錄，可以往回捲、搜尋、複製；結束 TUI 後仍然留著。
2. 只有最下面幾行（輸入列、狀態列、按鍵提示）由程式即時重畫；輸出不會打斷正在輸入的字。
3. 現有的功能全部保留：看任何一個 session、在裡面開始 turn、停止 turn、回答核准、建立和關閉 session、看所有 session 的狀態。
4. 換畫面不碰協定：`hare-core` 和其他 client 感覺不到差別。

## 1. 原則

- **捲動紀錄只增不改。** 印出去的就不再改動、不再重印。需要「更新」的東西（session 狀態、等待核准）放在底部的即時區。
- **捲動紀錄和重播一致。** 捲動紀錄裡的對話都來自 `TerminalRenderer`，所以和 `hare chat`、`hare replay` 看到的一樣。
  使用者送出的文字由 `user.message` 事件印成 `> text`，輸入列本身不留在捲動紀錄裡，不會重複。
- **邏輯和畫面分開。** 訂閱、切換、核准、關閉這些規則只寫一次（controller），畫面只負責顯示和收鍵盤（view）。
  這也讓大部分的測試不需要畫面。
- **輸入列的習慣和 readline 一樣。** Ctrl+W 刪一個字、Ctrl+N/P 翻歷史、Ctrl+D 在空的一行結束。不常用的動作改用斜線指令，不搶這些鍵。
- **印到終端機的東西不能控制終端機。** 模型的文字、bash 的輸出、檔案內容裡的控制字元，一律轉成看得見的形式再印。

## 2. 畫面

```text
$ hare tui
hare tui: hare-core 127.0.0.1:7437. /help lists the commands, Ctrl+D quits.
── s-1a2b3c4d · fake LLM · /work ──                     ← 捲動紀錄（終端機自己的）
> How long is README.md?
  -> read_file path=README.md
  ok read_file  1ms
(fake LLM) README.md: 120 lines
── s-5e6f7a8b · fake LLM · /other ──
> Run the tests
  -> bash command=pytest -q description=Run the tests
  ? bash wants to: Run the tests
    $ pytest -q
────────────────────────────────────────────────────    ← 底部即時區（程式重畫）
  allow? [y] once  [a] this command for the session  [n] no > _
s-5e6f7a8b waiting · fake LLM · /other │ 3 sessions: 1 running, 1 waiting, 1 idle
esc stop turn  /sessions  /watch N  /new  /close  ^d quit
```

| 區域 | 內容 | 來源 |
|---|---|---|
| 捲動紀錄 | 開始看一個 session 時的分隔線、`TerminalRenderer` 的輸出、`hare:` 開頭的錯誤與提示 | `session.subscribe` 的事件、controller |
| 輸入列 | 平常是 `> `；正在看的 session 等待核准時，換成 `cli/approval_prompt.py` 的 `PROMPT` 或 `WRITE_PROMPT` | controller 的 `_approvals` |
| 狀態列 | 正在看的 session（id、狀態、LLM、workspace），加上所有 session 依狀態（`idle`、`running`、`waiting`）的數量 | `core.subscribe` 的概覽 |
| 按鍵提示 | 固定一行 | — |

- 分隔線在**開始看一個 session 時**印一次，之後這個 session 的事件都印在它下面，直到切換到別的 session。
- 其他 session 開始等待核准時，狀態列的數字看得出來（`1 waiting`）；但不在捲動紀錄裡印提示，避免看不到的 session 一直洗版。
- 底部即時區固定 3 行。Tab 補全和 readline 一樣：只有一個候選就直接補上，有好幾個就把清單印在上方（見 12）。

## 3. 操作

| 操作 | 現在（Textual） | 滾屏 | 理由 |
|---|---|---|---|
| 開始一個 turn | 輸入框按 Enter | 同 | — |
| 停止正在跑的 turn | Esc | Esc；Ctrl+C 也可以 | Ctrl+C 和 `hare chat` 一致。沒有 turn 在跑時，Ctrl+C 清空輸入列 |
| 回答核准 | 輸入框打 `y`、`a`、`n [why]` | 同 | 規則照搬 `_answer` |
| 看另一個 session | 表格移動游標 | `/watch N` 或 `/watch s-5e6f`（id 開頭幾個字即可），Tab 補全 | 表格已經不在畫面上 |
| 看所有 session | 一直在畫面上 | `/sessions` 把當下的表格（`tui/table.py` 的 `COLUMNS`、`row`，加上編號）印進捲動紀錄 | 只在需要時占空間 |
| 建立 session | Ctrl+N；沒選 session 時按 Enter | `/new`；沒選 session 時按 Enter | Ctrl+N 是翻歷史 |
| 壓縮正在看的 session | — | `/compact [重點]`：最後一輪之前的都換成摘要；Esc 停止 | [compaction 6](compaction.md#6-手動壓縮compact) |
| 關閉正在看的 session | Ctrl+W | `/close` | Ctrl+W 是刪一個字 |
| 結束 | Ctrl+Q | Ctrl+D（空的一行時）或 `/quit` | 和 `hare chat` 一致 |
| 說明 | 底部的 Footer | `/help` 印出上表 | — |

- 斜線指令只在輸入列以 `/` 開頭時才算；要送一段以 `/` 開頭的文字給模型，打兩個斜線（`//etc/hosts 是什麼`），送出時去掉一個。
- 不認得的指令印 `hare: unknown command /foo; /help lists them`，輸入列保留原文，可以修改後再送。
- 等待核准時斜線指令照常可用（例如先 `/sessions` 看一下），其他文字才當成答案。
- 送出被拒絕時（另一個 client 的 turn 正在跑、訊息太長），輸入列保留原文，和現在一樣。
- 編號是 session 出現在這個 TUI 的順序，從 1 開始。session 關閉後編號不重排，避免 `/watch 2` 突然指到別的 session；
  不存在的編號印 `hare: no session 2; /sessions lists them`。
- Esc 在終端機裡也是 Alt 組合鍵的開頭，prompt_toolkit 預設等 0.5 秒才確定是單獨的 Esc。把 `ttimeoutlen` 調短（暫定 0.05 秒），
  按 Esc 才不會感覺延遲；Alt 組合鍵的兩個位元組會一起到，不受影響。

## 4. 切換 session 與重播

捲動紀錄清不掉，所以「切換時清空再全部重播」要改成「每個 session 記得印到哪裡，只印新的」。

| 情況 | 做法 |
|---|---|
| 第一次看這個 session | 印分隔線，`since_seq=0`，全部印出 |
| 回到看過的 session | 印分隔線，仍然 `since_seq=0`，但只印 `seq` 大於上次印到的事件；補發完一筆新的都沒有就印 `(nothing new)` |
| 中間有事件已經被擠出緩衝區（`replay_from` 大於上次印到的 `seq` + 1） | 印 `(events N-M left hare-core's buffer; the session file has them)`，和原本的提示同一個意思 |
| 看著的 session 被關掉 | 印 `(session closed)`，狀態列改成 `No session chosen: Enter starts a new one` |

- controller 的 `_shown_seq: int` 改成 `_shown: dict[str, int]`（session id → 已經印到的 `seq`）。session 關閉時拿掉那一筆。
- **為什麼回到看過的 session 仍然用 `since_seq=0`，而不是 `since_seq=上次的 seq`**：核准的狀態要從事件重建。
  沒在看的時候已經退訂了，收不到那段期間的 `approval.resolved`；而要求核准的 `approval.requested` 可能在上次印到的位置之前。
  用 `since_seq=0` 時，每一筆補發的事件都會經過 `_track_approval`，只有「要不要印」看 `_shown`。這不需要改協定，
  傳輸量也和現在每次切換都 `since_seq=0` 一樣（最多 `REPLAY_BUFFER_EVENTS` 筆）。
- `TerminalRenderer` 整個 TUI 只用一個：它記住的只有 `call_id → 工具名稱`，不同 session 的 `call_id` 不會重複。
  不印出來的事件也要讓 renderer 記下 `approval.requested` 的工具名稱，否則之後的 `approval.resolved` 會被當成 bash
  （`approved (--bash allow)`）。所以 renderer 新增 `remember(event)`：只更新這份狀態，不輸出。
- `(nothing new)` 要等補發結束才知道：`session.subscribe` 的回應和補發的事件哪個先到不保證（[s2-protocol](s2-protocol.md)），
  所以用回應裡的 `last_seq` 判斷：`last_seq` 不大於上次印到的 `seq` 就是沒有新的。

## 5. 輸出

- 用 prompt_toolkit 的 `Application(full_screen=False)`，整個 TUI 期間只跑一個：佈局是輸入列、狀態列、按鍵提示三個 `Window`。
  不用 `PromptSession` 每次呼叫 `prompt_async()`：兩次呼叫之間沒有輸入列，被拒絕的文字也得重新塞回去。
- 捲動紀錄的輸出透過 prompt_toolkit 的 `StdoutProxy`：它把文字印在即時區上方，再把即時區畫回來，正在輸入的字不受影響。
  只把 `TerminalRenderer` 和 controller 的訊息接到它，不用 `patch_stdout()` 換掉整個 `sys.stdout`；log 本來就只寫到檔案（`to_stream=False`）。
- **控制字元**：寫進 `StdoutProxy` 之前，除了 `\n`、`\t`，其他 C0 控制字元、DEL 和 C1 控制字元都換成 `\x1b` 這種看得見的寫法。
  過濾函式是 `cli/render.py` 的 `visible()`，`TerminalRenderer` 每一行都會先經過它，所以 `hare chat`、`hare replay` 也一樣（見 8）。
  Textual 的 `Log` 不會解讀它們；但印到真正的終端機時，bash 的輸出或檔案內容裡的 escape 序列可以改視窗標題、清畫面，
  甚至讓終端機回送字元。自己過濾，不依賴 `StdoutProxy` 的 `raw` 參數，才測得到。
- 錯誤和提示（現在的 `notify`）改成捲動紀錄裡 `hare: ` 開頭的一行，和 `hare chat` 印到 stderr 的訊息同一種格式，事後也找得到。
- 長的行交給終端機自己折行，不截斷；`TerminalRenderer` 已經限制了工具輸出的行數和每行長度。

## 6. 架構：controller 與 view

```python
class View(Protocol):
    def show_line(self, text: str) -> None: ...  # 印進捲動紀錄
    def start_transcript(self, summary: SessionSummary) -> None: ...  # 開始看一個 session：分隔線
    def session_changed(self, summary: SessionSummary) -> None: ...  # 出現了，或狀態變了
    def session_removed(self, session_id: str) -> None: ...
    def set_status(self, text: str) -> None: ...
    def set_waiting(self, tool: str | None) -> None: ...  # 等待核准的工具名稱，或 None
    def inform(self, message: str, *, error: bool = False) -> None: ...
    def fail(self, message: str) -> None: ...  # 結束碼 1
    def quit(self) -> None: ...  # 結束碼 0（/quit）
```

- **`TuiController`**（`tui/controller.py`）：現在 `HareTui` 裡和畫面無關的部分全部搬過來，包括 `_watching`、`_shown`、
  `_approvals`、`_mine`、`_switching`、`_early`、`_quitting`，以及 `_watch`、`_answer`、`_create`、`_on_event`、`_on_overview`、
  `_track_approval`、`_close`、`_ask`。它不 import 任何畫面套件。
- 使用者的動作是 controller 的 async 方法：`submit(text)`、`cancel_turn()`、`new_session()`、`close_session()`、`watch(ref)`、`quit()`。
  斜線指令也由 `submit` 解析，兩種 view 不必各寫一次。
- view 只做三件事：把鍵盤轉成上面的方法呼叫；實作 `View`；結束時等 controller 的 `aclose()` 關掉自己建立的 session。
- 過渡期 Textual 的 `HareTui` 也實作 `View`：`show_sessions` 更新表格（`_quietly` 那些游標規則留在它自己身上），
  `start_transcript` 清空 `Log`。所以第 1 步抽出 controller 時，現有的整合測試可以原封不動地驗證沒有抽壞。

## 7. 結束與訊號

| 情況 | 結束碼 | 做法 |
|---|---|---|
| Ctrl+D、`/quit` | 0 | `Application.exit()`，再關掉自己建立的 session |
| 連不到 hare-core、失去連線 | 1 | 和現在相同；原因在即時區消失之後才印到 stderr |
| 終端機被關掉（SIGHUP） | 129 | `loop.add_signal_handler`，和現在相同 |
| `kill`（SIGTERM） | 143 | 同上 |

- 關 session 放在 `run()` 的 `try/finally`，不放在 Application 的 callback 裡，所以任何結束方式都會經過，包括 view 自己出錯。
- 終端機不在了以後，寫入會丟 `OSError`。controller 在 `_quitting` 之後不再要求輸出；view 的寫入把 `OSError` 吞掉，
  和 `tui/driver.py` 的 `Screen` 同一個想法。`driver.py` 本身是 Textual 寫入執行緒專用的補救，換掉後刪除。
  `tests/e2e/test_end_signals.py` 的 `test_closing_the_terminal_of_a_busy_tui_closes_its_session` 會驗證這一點。
- 結束後即時區被清掉，捲動紀錄留下來，shell 的提示接在最後一行下面。

## 8. 不涵蓋的部分

- **`hare chat` 改用同一個 view**：`hare chat` 在 `input()` 等待時不讀事件（`cli/commands/chat.py`：loop 在 `input()` 等待時閒置），
  所以另一個 client 的事件要等下一次 Enter 才看得到。換成這裡的 view 就能即時顯示，但管線輸入、`--local` 都要一起考慮，另外處理。
- **`hare chat` 的控制字元**：原本直接寫到 stdout，有 5 的同一個問題，而且更嚴重：核准提示裡的 `\x1b[2K\x1b[1G` 會清掉同一行前面的字，
  使用者看到的指令和要核准的指令不一樣。之後已經修正：過濾移到 `TerminalRenderer`，三個 client 共用。
- **多行輸入**：Enter 就送出，和現在一樣。
- **滑鼠**：滑鼠交給終端機（捲動、選取），程式不處理。
- **顏色**：`TerminalRenderer` 只輸出純文字，這一步不加顏色。
- **串流的部分回覆**：協定目前沒有逐字的事件。之後加了，部分回覆應該放在底部即時區，完整後才印進捲動紀錄（原則 1）。

## 9. 考慮過但沒採用

| 做法 | 為什麼沒採用 |
|---|---|
| Textual 的 inline 模式（`app.run(inline=True)`） | 只改一行，也不占滿螢幕；但對話仍然在 `Log` 裡自己捲動，進不了終端機的捲動紀錄，0 的問題只解決「結束後畫面消失」這一項 |
| Rich 的 `Live` 加上另一個執行緒讀輸入 | `Live` 重畫時會和正在輸入的字打架；歷史、補全、游標移動都得自己寫 |
| 自己用 ANSI 的捲動區域（DECSTBM）固定底部幾行 | 視窗大小改變、各家終端機的差異都要自己處理；prompt_toolkit 已經把這些做好了 |
| 在 `hare chat` 上加多 session 的功能 | `hare chat` 的輸入迴圈在等待時不讀事件（見 8），而 TUI 的重點正是一邊打字一邊看到所有 session 的變化 |
| 回到看過的 session 時用 `since_seq=上次的 seq` | 核准狀態重建不出來，見 4 |
| 保留 Ctrl+N、Ctrl+W 原本的意義 | 在 readline 式的輸入列裡它們是翻歷史、刪一個字，這個習慣不該被搶走；Esc、Ctrl+C、Ctrl+D 已經涵蓋最常用的動作 |
| Textual 和滾屏兩種畫面長期並存（`--view full`） | 每個功能都要做兩次、測兩次；只在遷移期間用旗標並存 |
| 在捲動紀錄裡提示「另一個 session 在等核准」 | 看不到的 session 會一直洗版，打斷正在看的對話；狀態列的數字就夠了，要回答時 `/watch` 過去 |

## 10. 測試

| 層級 | 檔案 | 驗證什麼 |
|---|---|---|
| controller | `tests/integration/test_tui_controller.py`（新） | 用假的 `View` 和真的 hare-core（`agent_server`）：現在 `tests/integration/test_tui.py` 裡和畫面無關的情境（建立、切換、關閉、核准、另一個 client 回答、失敗的訂閱可以重試、快照之後的事件不被蓋掉、只關自己建立的 session）搬到這裡，不需要畫面 |
| 重播 | 同上 | 回到看過的 session 只印新的事件；沒有新的印 `(nothing new)`；不印的 `approval.requested` 仍然讓 `_approvals` 和 renderer 記住；緩衝區缺口的提示；session 關閉後 `_shown` 拿掉那一筆 |
| 斜線指令 | 同上 | `/watch` 用編號和 id 開頭；不存在的編號；`//` 送出一個斜線；未知指令保留原文；等待核准時指令照常可用 |
| renderer | `tests/unit/cli/test_render.py` | `remember` 不輸出，但之後的 `approval.resolved` 印出正確的旗標 |
| 控制字元 | `tests/unit/cli/test_render.py` | `\x1b[2J`、`\x07`、`\r`、`\x9b` 都被換成看得見的寫法；`\n`、`\t`、中文不變；再過濾一次不變；每一種事件、核准提示的指令、說明和 diff 都不會把控制字元送到終端機 |
| view | `tests/integration/test_tui_scrollback.py`（新） | 用 prompt_toolkit 的 `create_pipe_input()` 加 `DummyOutput` 驅動：Enter 送出、Esc 和 Ctrl+C 停止 turn、Ctrl+D 結束、等待核准時輸入列換成核准提示、狀態列的數量；捲動紀錄寫到注入的 `StringIO`，不經過真的終端機 |
| CLI | `tests/unit/cli/test_tui.py` | 旗標照舊傳到 app；失敗訊息在即時區消失之後才印 |
| 啟動 | `tests/e2e/test_startup.py` | 其他指令不載入 `prompt_toolkit`（取代現在檢查 `textual` 的那一個） |
| e2e | `tests/e2e/test_end_signals.py` | SIGHUP、SIGTERM、終端機被關掉時仍然關掉自己建立的 session；`READY` 改成新的啟動訊息 |

## 11. 實作步驟

每一步一個 commit，每一步結束時所有測試都是綠的。

1. **抽出 controller（純重構）。** 新增 `tui/controller.py` 和 `View`；`HareTui` 改成實作 `View`，把動作轉給 controller。
   行為完全不變：`tests/integration/test_tui.py` 一個字都不改，必須全部通過。就算最後不換畫面，這一步也值得：S4 加功能時，邏輯比較好測。
2. **controller 的測試。** 用假的 `View` 寫 10 的 controller 測試；和畫面無關的整合測試搬過來，`test_tui.py` 只留和 Textual 有關的。
3. **重播只印新的。** `_shown` 改成每個 session 一筆、renderer 的 `remember`、`(nothing new)`。Textual 畫面仍然清空再印，
   所以它的 `start_transcript` 要讓 controller 把那個 session 的 `_shown` 歸零；滾屏畫面不歸零。
4. **斜線指令。** `/sessions`、`/watch`、`/new`、`/close`、`/quit`、`/help`、`//`。Textual 畫面也能用，可以先在它上面測。
5. **滾屏畫面。** 加 `prompt-toolkit` 相依；`tui/scrollback.py`（Application、狀態列、按鍵、控制字元過濾）；
   `hare tui --scrollback` 選用它。e2e 的訊號測試對兩種畫面都跑。
6. **換成預設並移除 Textual。** 拿掉旗標、`HareTui`、`tui/driver.py`、`textual` 相依；`test_startup.py` 改查 `prompt_toolkit`；
   更新 `tui/`、`cli/commands/tui.py` 開頭的說明、README、RUNBOOK；這份文件的狀態改成已實作，補上「實作時的決定」。

## 12. 實作時的決定

- **`View` 的方法**：`show_sessions(全部)` 改成 `session_changed` / `session_removed` 逐筆通知，Textual 的表格才能逐格更新；
  `warn` 改名 `inform`（加 `error`），因為 Textual 的 `App` 自己就有 `notify`；另外加了 `fail` 和 `quit`。
- **過渡期的 `keeps_transcript`**：第 3 步時 `View` 有一個 `keeps_transcript` 屬性，Textual 是 `False`（切換時清空 `Log`，
  所以要全部重印）。拿掉 Textual 之後只剩滾屏一種，就一起刪掉了。
- **`test_tui.py` 沒有先拆再刪**：第 2 步原本要把畫面無關的整合測試搬走，但第 6 步會整個刪掉 Textual 畫面，
  所以改成另寫一份完整的 controller 測試（`test_tui_controller.py`），`test_tui.py` 原封不動地留到第 6 步，最後和 Textual 一起刪除。
- **建立到一半的 session**：Textual 會等處理中的訊息跑完才 unmount，滾屏版沒有這個保證。所以 controller 記住還沒回覆的
  `session.create`，`aclose()` 先等它們（最多 `--timeout` 的兩倍），拿到 id 再一起關掉。
- **Tab 補全用 readline 的樣式**（`display_completions_like_readline`）：非全螢幕的 prompt_toolkit 要浮出選單，得在畫面上預留空行；
  readline 樣式把候選清單印進捲動紀錄，和原則 1 一致。
- **終端機不見了**：prompt_toolkit 寫入失敗會丟 `OSError`，所以輸出包一層 `_Terminal`，寫入失敗之後什麼都不做
  （和刪掉的 `driver.py` 同一個想法）。輸入端讀到 EOF 時 prompt_toolkit 丟 `EOFError`，當成 SIGHUP，結束碼 129。
- **`Application` 自己拿 input、output**：prompt_toolkit 在建立 `Application` 時就決定用哪個 input、output，
  所以兩者直接傳給它，`create_app_session` 只給 `StdoutProxy` 用。
- **狀態列的訊息**：「choose it again」這類指向表格的文字改成 `/watch N to retry`。
- **`--write`**：`hare tui` 本來就接受 `--write`，RUNBOOK 一併補上。
