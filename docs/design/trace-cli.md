# `hare trace`：讀 trace，能過濾、能即時追蹤，而且不會默默漏掉任何一筆

狀態：已實作。用法見 [RUNBOOK](../RUNBOOK.md#trace)。

前提：[Trace](trace.md) 已經讓 hare-core 把連線、請求與回應、事件、推送和 LLM 的 HTTP 請求寫在
`<trace_dir>/<時間>-<pid>/trace.jsonl`。這份文件設計讀它的指令。

對應程式碼：新增 `cli/commands/trace.py`、`cli/trace_reader.py`、`protocol/trace.py`；修改 `core/trace.py`
（紀錄模型搬到 `protocol/trace.py`、writer 的失敗處理、`trace.started` 與 `trace.closed`）、`cli/main.py`。

## 0. 為什麼需要

現在讀 trace 只能用 jq（[RUNBOOK](../RUNBOOK.md#trace)），有三個問題：

| 問題 | 說明 |
|---|---|
| 查詢難寫 | 「s-1a2b3c4d 推給 c2 的事件」得寫一長串 `select(...)`，請求和回應的耗時更要自己配對相減 |
| 不能即時看 | `tail -f trace.jsonl \| jq` 可以，但 hare-core 一重啟就換了目錄，追的人不會知道 |
| 漏了不知道 | 寫入失敗的紀錄、寫到一半的行、被截短的檔案，jq 全都不會說。trace 是拿來查「為什麼少了一筆」的，它自己少了卻沒人知道，就失去意義 |

目標：

1. 用參數表達常見的查詢，請求和回應自動配對並算出耗時。
2. `-f` 即時追蹤，跨過 hare-core 重啟。
3. **每一個 `n` 都有交代**：不是印出來，就是明確報告缺了哪幾號、為什麼。

## 1. 用法

```text
hare trace [-s SESSION]... [-c CONN]... [-r CONN:ID]...
           [-l LAYER[,LAYER...]]... [-d in|out]
           [--raw] [-f] [--from N|now] [--run PATH]
```

| 參數 | 意思 |
|---|---|
| `-s`, `--session` | 只看這個 session，見第 2 節 |
| `-c`, `--conn` | 只看這條連線 |
| `-r`, `--request` | 只看這個請求和它的回應 |
| `-l`, `--layer` | `ipc`、`event`、`push`、`llm` |
| `-d`, `--direction` | `in` 或 `out`，以 hare-core 為準 |
| `--raw` | stdout 照原樣輸出 JSON 行，給 jq 用 |
| `-f`, `--follow` | 讀到結尾後繼續等新的紀錄 |
| `--from` | 從第 N 筆開始印；`now` 表示只印之後新寫的 |
| `--run` | 讀這個 run 目錄或 `trace.jsonl`，不用 `HARE_TRACE_DIR` 裡最新的那個 |

範例：

```bash
hare trace -s s-1a2b3c4d
```

```bash
hare trace -s s-1a2b3c4d -c c2 -l push
```

```bash
hare trace -f -l llm
```

```bash
hare trace -f -s s-1a2b3c4d -l llm --raw | jq -c '[.record.attempt, .record.status]'
```

```bash
hare trace --run ~/.hare/traces/20261212-101502-49718 -r c1:3
```

## 2. 過濾

### 2.1 規則

**同一個參數重複是「或」，不同參數之間是「且」。**

- `-s s-1 -s s-2`：s-1 或 s-2 的紀錄。
- `-s s-1 -c c2`：s-1 的紀錄，而且在 c2 上。也就是 s-1 推給 c2 的事件，以及 c2 送來的、帶著 s-1 的請求。
- `-l ipc,push` 和 `-l ipc -l push` 一樣，都是「或」。
- 一筆紀錄沒有某個參數要看的欄位，就不符合那個參數。例如 `event` 沒有 `conn`，給了 `-c` 就看不到 `event`。

這和 journalctl 的過濾規則相同（`_PID=1 _PID=2` 是或，`_PID=1 _COMM=foo` 是且）。

### 2.2 每個參數選出什麼

| 參數 | 值的格式 | 符合的紀錄 |
|---|---|---|
| `-s` | `s-` 加 8 個十六進位字元 | `session_id` 相同的 `event`、`push`（兩個 stream 都算）、`llm.http.*`；`params.session_id` 相同的 `rpc.request`，以及和它配對的 `rpc.response`；`result.session_id` 相同的 `rpc.response`（`session.create` 的回應） |
| `-c` | `c` 加數字 | `conn` 相同的 `conn.*`、`rpc.*`、`push`、`line.unparsed` |
| `-r` | `c3:7` | 連線 c3 上 id 為 7 的 `rpc.request` 和它的 `rpc.response`。id 比對它的文字，所以 `7` 和 `"7"` 都算 |
| `-l` | 見下表 | |
| `-d` | `in`、`out` | 見下表；`conn.*` 和 `event` 沒有方向，給了 `-d` 就看不到 |

| layer | kind | 方向 |
|---|---|---|
| `ipc` | `conn.opened`、`conn.closed` | 無 |
| | `rpc.request`、`rpc.notification` | in |
| | `rpc.response` | out |
| | `line.unparsed` | 看它的 `direction` |
| `event` | `event` | 無 |
| `push` | `push` | out |
| `llm` | `llm.http.request` | out |
| | `llm.http.response`、`llm.http.error` | in |

`session.create` 的請求不帶 session_id，所以 `-s` 選不到它，只選得到它的回應。回應那一行會印出 `c3:7`，
需要請求的話用 `-r c3:7` 查。

格式不對時直接報錯，結束碼 2，並說出錯在哪一個參數：

```text
hare trace: --conn: 'x3' is not a connection id (like c3)
```

為什麼不把 ID 放在位置參數、靠前綴判斷種類：見第 9 節。

## 3. 輸出

### 3.1 給人看（預設）

一筆一行，依 `n` 的順序：

```text
── 20261213-205509-6455 ──
    245.6      7  ipc   in  c1    rpc.request turn.start c1:3 {"session_id": "s-1a2b3c4d", "text": "README 有幾行"}
    245.7      8  event           s-1a2b3c4d#1 turn.started t1 {"text_chars": 8}
    246.0      9  event           s-1a2b3c4d#2 llm.requested t1 s1
    246.1     10  llm   out       s-1a2b3c4d t1 s1 a1 902B llm/000010-request.json
    248.2     11  push  out c1    s-1a2b3c4d#1 turn.started
    248.3     12  push  out c2    overview#4 session.updated s-1a2b3c4d
    248.5     13  ipc   out c1    rpc.response c1:3 {"turn": 1} +2.9ms
    372.7     14  llm   in        s-1a2b3c4d t1 s1 a1 503 +126.6ms llm/000014-response.txt
```

欄位依序是 `t_ms`、`n`、layer、方向、連線、摘要。run 的分隔線（`── <run> ──`）寫在 stderr。

- **耗時**：回應那一行帶 `+ms`，等於和請求的 `t_ms` 相減。
  - RPC 用 `conn` + `id` 配對：回應配給同一條連線上、同一個 id、還沒有回應的那個請求。
  - LLM 用 `session_id` + `turn` + `step` + `attempt` 配對。
  - 配對不受過濾影響：請求被濾掉沒有印，回應照樣算得出耗時。
- **body**：印出 `body_file` 的路徑，相對於 run 目錄。不印內容。
- **長字串**：摘要裡的字串最多印 60 個字元，多的用 `…` 表示。
- **不認得的 kind**：較新版 hare-core 寫的。照樣印一行 `? <kind>`，不丟。

### 3.2 `--raw`

stdout 照原樣輸出每一行符合的原始位元組，不解析後重新序列化，可以直接接 `jq`。

### 3.3 stderr

警告、缺漏和 run 的交接一律寫到 stderr，開頭是 `hare trace: `。所以不論有沒有 `--raw`，stdout 都只有紀錄。

## 4. 不會默默漏掉

### 4.1 規則

`Tracer` 在紀錄發生時就替它編號，`n` 從 1 起連續。**讀的人依 `n` 對帳**，不依時間，也不依位元組數。
每一個 `n`，`hare trace` 一定做到下面其中一件：

1. 印出來（符合過濾）。
2. 不印（不符合過濾）。
3. 在 stderr 報告它缺了，並說明原因。

### 4.2 讀的一方

| 狀況 | 怎麼處理 |
|---|---|
| 讀到沒有換行的尾巴 | 先留著等。一長行可能分好幾次 `write()` 寫完，讀的人可能剛好讀到一半 |
| `n` 跳號 | stderr 報 `n=15-230 are not in the trace (hare-core could not write them; see hare-core.log)` |
| 一行不是 JSON，或格式不對 | stderr 報行號和前 80 個字元。它前後的 `n` 會出現跳號，照上一列報告 |
| 檔案變小，或 inode 變了 | 報錯結束，結束碼 1。不從頭重讀，假裝沒事 |
| run 結束 | 對帳，見 4.4 |

**先對帳，再過濾。** 連續性檢查在過濾之前做，過濾掉的紀錄不會連缺口也一起藏起來。給了 `--from` 也一樣，從第 1 行讀起，只是不印。

### 4.3 寫的一方：`JsonlTraceWriter` 要改的三處

現況：第一次寫入失敗就永久關掉 trace。`Tracer` 照樣替後面的紀錄編號，但它們都不會寫進檔案。
讀的人只看得到檔案不再長大，分不出「出事了」還是「沒人在用」，這正是「默默漏掉」。

1. **失敗不再永久關閉。** 每一筆都照試，失敗的跳過。同一段連續失敗只記一次 `log.error`，恢復時再記一次
   `log.warning("the trace lost n=15-230")`。恢復後下一筆的 `n` 會跳號，讀的人自然看得到。
2. **失敗後從新的一行開始。** 失敗的那次寫入可能留下半行。恢復後的第一次寫入先補一個 `\n`，
   不讓那半行和下一筆黏成一行，否則下一筆也會跟著讀不懂。
3. **開頭寫 `trace.started`，結尾寫 `trace.closed`。**

   | kind | 欄位 |
   |---|---|
   | `trace.started` | `pid`、`version`（hare-core 的版本）、`format`（trace 格式版本，從 1 起） |
   | `trace.closed` | `last_n`：最後一筆的 `n`，也就是 `trace.closed` 自己前面那一筆 |

   有了 `last_n`，最後幾筆沒寫成也查得出來。

LLM body 檔在寫那一行之前就存好了。body 存不了時，整筆一起失敗，一樣變成缺號，不會出現指向不存在檔案的紀錄。

### 4.4 一個 run 怎麼結束

| 狀況 | `hare trace` 怎麼做 |
|---|---|
| 讀到 `trace.closed`，`last_n` 對得上 | 正常結束 |
| 讀到 `trace.closed`，但前面有缺號 | 已經在發現時報過，結束碼 1 |
| 沒有 `trace.closed`，hare-core 的 pid 已經不在 | 報 `hare-core ended without closing the trace; records after n=523 may be lost`，結束碼 1 |
| 沒有 `trace.closed`，pid 還在 | 有 `-f`：繼續等。沒有 `-f`：讀到目前的結尾就停，stderr 說 `the run is still going; read up to n=523`，這不算錯誤 |
| 沒有 `trace.started` | 舊格式，或開頭遺失。報 `this trace has no trace.started record; cannot tell whether it is whole`，結束碼 1 |

pid 從 `trace.started` 取，取不到時用目錄名稱。用 `os.kill(pid, 0)` 檢查：`PermissionError` 也代表還在。
pid 被別的程式重用時，`hare trace -f` 會多等，直到 Ctrl+C。這只是多等，不會漏。

### 4.5 做不到的

寫入一直失敗、而 hare-core 還活著的期間，`hare trace -f` 只會看到一片安靜。這段缺口要等恢復後第一筆的跳號，
或者 `trace.closed` 的 `last_n`，才會被報出來。所以是晚一點報，但不會不報。

## 5. `-f`

- **偵測新內容**：每 200 ms `stat` 一次檔案，從上次的位置接著讀。不用檔案監看的套件，各平台行為一致。
- **檢查 hare-core 是否還在**：每次讀到結尾而沒有 `trace.closed` 時檢查 pid（`os.kill` 很便宜）。
  發現它不在了，先再讀一次，收下它結束前剛寫的幾行，才判定沒有正常結束。
- **從哪裡開始印**：
  - 預設從 n=1 開始。「不漏」也包括開始追蹤之前已經寫下的部分。
  - `--from N` 從第 N 筆開始印。
  - `--from now` 只印開始追蹤之後新寫的。
- **run 結束之後**：
  - 沒有給 `--run`：等下一個 run 目錄出現（hare-core 重新啟動），接著追，stderr 印
    `── run 20261213-101502-51200 ──`。每個 run 的 `n` 各自從 1 算，對帳也各自做。
  - 有給 `--run`：那個 run 結束就退出。
- **還沒有任何 run**：等第一個出現。

## 6. 讀哪一個 run

| 情況 | 讀哪裡 |
|---|---|
| 有 `--run` | 它指的目錄，或它指的 `trace.jsonl` |
| 沒有 `--run` | `HARE_TRACE_DIR` 裡名稱最大的 run 目錄。目錄名稱開頭是啟動時間，所以名稱最大就是最新 |
| `HARE_TRACE_DIR` 沒設定 | 報 `trace is off: set HARE_TRACE_DIR, or give --run`，結束碼 2 |
| 目錄裡沒有任何 run，也沒有 `-f` | 報 `no trace in <dir>`，結束碼 2 |

hare-core 用 `--trace-dir` 啟動時，`hare` 不會知道目錄在哪。這時用 `--run` 指定，或者把 `HARE_TRACE_DIR` 寫進 `.env`，讓兩邊讀到同一個設定。

## 7. 結束碼

| 結束碼 | 意思 |
|---|---|
| 0 | 讀到的每一號都有交代 |
| 1 | 有缺號、截斷、讀不懂的行，或 run 沒有正常結束 |
| 2 | 用法或設定錯誤：參數格式不對、trace 沒開、找不到 run |
| 130 | Ctrl+C，和其他 `hare` 指令一樣。之前有缺漏的話，結束前在 stderr 再印一次總結：`read up to n=523; missing n=15-230` |

## 8. 程式碼結構

| 位置 | 內容 |
|---|---|
| `protocol/trace.py` | 從 `core/trace.py` 搬過來的紀錄模型：`TraceRecord`、`TraceEntry`，加上 `TraceStarted`、`TraceClosed`。和 wire 格式一樣，是 hare-core 和 hare 共用的格式 |
| `core/trace.py` | 只留寫入：`Tracer`、`TraceTap`、`SessionTrace`、`JsonlTraceWriter`、`decode_line` |
| `cli/trace_reader.py` | 讀取與對帳：`read_run`、`follow_runs`、`latest_run`。不知道過濾和輸出 |
| `cli/commands/trace.py` | 參數、過濾、配對、兩種輸出、stderr 的報告、結束碼 |
| `cli/main.py` | 註冊 `trace` 子指令 |

讀取和指令分成兩個模組，各自可以單獨測：

```text
read_run(path, *, follow, sleep, is_alive) -> Iterator[Item]
    Item = Entry(n, raw, data) | Missing(first, last) | Unreadable(line_no, why, head, n)
         | CaughtUp() | RunEnded(how, last_n, started, pid, unfinished)
    只管讀檔、留住半行、對帳、偵測截斷與換檔、檢查 pid。sleep 和 is_alive 可以換掉，
    測試用它們一步一步寫檔、決定 hare-core 在不在
follow_runs(trace_dir, ...) -> Iterator[Item]
    一個 run 接一個，每個前面加 RunStarted(directory)

Pairs.see(entry) -> Seen(session, elapsed_ms)
    請求與回應的配對狀態；所有紀錄都要經過它，不只符合過濾的
Filter.matches(entry, seen) -> bool
format_human(entry, seen) -> str
    純函式。--raw 直接輸出 entry.raw
```

`Entry` 保留解析後的 dict，而不是 `TraceEntry`：不認得的 kind 也要能過濾和顯示。讀的時候仍用
`TraceEntry` 驗證認得的 kind，格式不對就報 `Unreadable`。

## 9. 考慮過但沒採用

| 做法 | 為什麼不用 |
|---|---|
| ID 全放在位置參數，靠前綴（`s-`、`c3`、`c3:7`）判斷種類 | ID 之間只能是「或」，寫不出「s-1 推給 c2 的事件」這種交集；靠格式推斷種類，以後新增 ID 種類或 session id 換格式就可能撞在一起；打錯時只能報「不認得的 ID」，不知道使用者想查哪一種 |
| 位置參數當捷徑，同時保留 `-s`、`-c`、`-r` | 同一件事兩種寫法，還得解釋兩者混用時的關係，測試也加倍。`-s` 已經夠短 |
| 只給 `-r` 一個數字 id | 每條連線的 id 都從 1 開始，只有 `7` 分不出是哪條連線的 7 |
| 依時間或位元組數判斷有沒有漏 | 時間不會告訴你少了什麼；位元組數看不出寫入失敗被跳過的紀錄。只有連續的 `n` 做得到 |
| `-f` 用 inotify、FSEvents 或 watchdog | 多一個依賴，各平台行為不同；trace 不需要比 200 ms 更即時 |
| 寫入失敗後在檔案裡寫一筆 `trace.failed` | 寫入失敗多半是磁碟滿了，那一筆也寫不進去。改用恢復後的跳號和 `last_n` 來發現 |
| 讀 trace 時連線問 hare-core 還有沒有在寫 | 讀檔就要能運作，hare-core 停了也一樣；連線會讓讀 trace 這件事本身出現在 trace 裡 |

## 10. 測試

| 層 | 測什麼 |
|---|---|
| 單元：`read_run` | 用暫存檔，分好幾次寫入：長行寫到一半；跳號；壞掉的 JSON 行；檔案被截短、被換掉；有 `trace.closed` 且 `last_n` 對得上或對不上；沒有 `trace.closed` 而 pid 已不在（用一個已結束的子程序的 pid）；`-f` 跨 run 交接 |
| 單元：過濾 | 第 2 節每一列的表；同參數「或」、不同參數「且」；`-d` 排除沒有方向的紀錄；**過濾後缺號照樣報** |
| 單元：格式化 | RPC 與 LLM 配對的耗時；請求被濾掉時回應仍有耗時；不認得的 kind；`--raw` 位元組完全相同 |
| 單元：writer | 寫入失敗後恢復：`n` 跳號、先補換行、log 只記一次；`trace.started`、`trace.closed` 的內容 |
| e2e | `hare trace -f` 追一個真的 hare-core，跑一輪對話，關掉 hare-core。檢查從 n=1 到 `last_n` 每一號都印出來，結束碼 0；再用 `kill -9` 的情況檢查結束碼 1 和訊息 |

## 11. 實作步驟

1. 紀錄模型搬到 `protocol/trace.py`，`core/trace.py` 改成匯入它。行為不變，現有測試全過。
2. `JsonlTraceWriter`：失敗不再永久關閉、失敗後補換行、`trace.started` 與 `trace.closed`。更新 [trace.md](trace.md) 第 7 節。
3. `read_run`：讀檔與對帳，先不做 `-f`。
4. 過濾與兩種輸出格式，接上 `cli/main.py`。
5. `-f`：輪詢、pid 檢查、跨 run 交接。
6. e2e 測試；RUNBOOK 的 trace 一節改用 `hare trace`，jq 的寫法留作 `--raw` 的範例。
