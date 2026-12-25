# RUNBOOK：設定與故障排查

## 設定

| 環境變數 | 預設 | 用途 |
|---|---|---|
| `HARE_HOST` | `127.0.0.1` | `hare-core` 監聽、`hare` 連線的位址 |
| `HARE_PORT` | `7437` | 同上的 port，0–65535 |
| `HARE_WS_HOST` | 空白（不聽） | `hare-core` 另外用 WebSocket 監聽的位址，`hare --url ws://...`／`wss://...` 連它。loopback 以外的位址一定要有 `HARE_TOKENS_FILE`，而且檔案裡至少有一個雜湊，否則拒絕啟動（結束碼 2）。見 [ADR 0008](adr/0008-websocket-and-token-auth.md) |
| `HARE_WS_PORT` | `7438` | 同上的 port，0–65535 |
| `HARE_TOKENS_FILE` | 空白（不要 token） | `hare-core` 允許的 token 的 SHA-256 雜湊，一行一個 `<雜湊> <名字>`，空行和 `#` 開頭的行略過；名字是 session 的擁有者（[ADR 0014](adr/0014-sessions-have-an-owner.md)），同一個名字可以有多個 token，方便輪替；沒寫名字時用雜湊的前 8 碼；**放雜湊，不放 token 本身**。只在啟動時讀，換了要重啟。設了之後每個 WebSocket 握手都要帶對的 token，否則 HTTP 401；檔案讀不到或格式錯誤就拒絕啟動（結束碼 2）。產生方法見[從遠端連線](#從遠端連線) |
| `HARE_WS_ORIGINS` | 空白 | WebSocket 握手允許的 `Origin`，逗號分隔，例如 `https://hare.example`。瀏覽器一定會送 `Origin`，`hare` 不送；空白代表帶 `Origin` 的握手一律 HTTP 403，用來擋網頁冒用瀏覽器連進來 |
| `HARE_TOKEN` | 空白 | `hare --url` 連 WebSocket 時出示的 token（放在 `Authorization` header）；`--token-file` 優先。沒有 `--token` 參數，因為命令列參數會出現在 `ps` 和 shell 歷史裡 |
| `HARE_LOG_LEVEL` | `INFO` | `DEBUG`、`INFO`、`WARNING`、`ERROR`，大小寫不拘 |
| `HARE_LOG_FORMAT` | `text` | `text` 給人看，`json` 一行一個物件給機器讀；stderr 和檔案用同一種 |
| `HARE_LOG_DIR` | `~/.hare/logs` | 滾動 log 檔放這裡（`hare-core.log`）；設成空字串就只寫 stderr |
| `HARE_LOG_MAX_BYTES` | `10485760` | 單一 log 檔的上限（bytes，至少 1024），超過就滾動 |
| `HARE_LOG_BACKUP_COUNT` | `5` | 保留幾個舊檔（`hare-core.log.1` … `.5`），0 表示不保留 |
| `HARE_SESSION_DIR` | `~/.hare/sessions` | 每次對話記錄成一個 JSONL 檔放這裡，給 `hare replay` 用；設成空字串就不記錄。透過 `hare-core` 對話時由 `hare-core` 寫，看的是 `hare-core` 的設定；`hare chat --local` 才看 `hare` 這邊的 |
| `HARE_SESSION_IDLE_HOURS` | `24` | `hare-core` 自動關閉連續這麼多小時沒人用的 session（[規則](#沒人用的-session)）；可以有小數，0 表示不自動關閉 |
| `HARE_TRACE_DIR` | （空：關閉） | `hare-core` 的 trace：每次啟動在這裡開一個 `<時間>-<pid>/` 目錄，把連線、請求與回應、事件、推送和 LLM 的 HTTP 請求寫在同一條時間線上，見下面的 [trace](#trace)。內容包含對話和 LLM 的完整 body，只在查問題時打開 |
| `HARE_TASK_DIR` | `~/.hare/tasks` | 每個 session 的任務清單：一個 session 一個 `<時間>-<session_id>/` 目錄（`--local` 是 `<時間>-<pid>/`），一個任務一個 JSON 檔，見下面的[任務清單](#任務清單)。設成空字串就關閉：模型看不到任務工具。和 `HARE_SESSION_DIR` 一樣，透過 `hare-core` 時看 `hare-core` 的設定 |
| `HARE_BASH` | `ask` | 模型的 `bash` 工具：`ask` 每個指令都先問人，`allow` 不問就執行，`off` 不給模型 `bash`。`hare chat`、`hare tui` 的 `--bash` 優先；透過 `hare-core` 時，沒給 `--bash` 就看 `hare-core` 的設定。見下面的 [bash 與核准](#bash-與核准) |
| `HARE_WRITE` | `ask` | 模型的 `write_file` 和 `edit_file` 工具，三種值和 `HARE_BASH` 相同，兩者各自設定，例如 `HARE_BASH=ask HARE_WRITE=allow` 是寫檔不問、指令要問。`--write` 優先；透過 `hare-core` 時，沒給 `--write` 就看 `hare-core` 的設定。見下面的 [寫檔與核准](#寫檔與核准) |
| `HARE_RULES` | `~/.hare/rules.toml` | 你自己的工具呼叫規則：哪些一律拒絕、哪些不問就放行。設成空字串就只用內建的規則；檔案不存在也一樣。`hare-core` 啟動時、`hare chat --local` 開始時讀一次。見下面的 [規則檔](#規則檔) |
| `HARE_INSTRUCTIONS` | `~/.hare/HARE.md` | 你自己寫給模型的指示，每個 session 都看得到。設成空字串就不讀；檔案不存在也一樣。每個 session 開始或恢復時讀一次，所以改了不用重啟 `hare-core`。透過 `hare-core` 時讀的是 `hare-core` 那邊的檔案。見下面的 [指示檔](#指示檔) |
| `HARE_MEMORY_DIR` | `~/.hare/memory` | 模型自己記下的筆記：`global/` 給每個專案，`projects/<目錄名>-<hash>/` 給各個專案。帶 token 的連線建立的 session 用 `owners/<名字>/` 底下自己的一份。設成空字串就關閉：模型沒有記憶，也看不到記憶工具。和 `HARE_INSTRUCTIONS` 一樣，每個 session 開始時讀，透過 `hare-core` 時看 `hare-core` 的設定。見下面的 [模型的記憶](#模型的記憶) |
| `HARE_SKILLS_DIR` | `~/.hare/skills` | 你自己的 skill：每個 `<名稱>/SKILL.md` 是一份「怎麼做某類工作」的說明，session 開始時只把一行說明放進 system prompt，用到才載入本文。workspace 的 `.hare/skills/` 也一起讀，同名時 workspace 的優先。設成空字串就關閉：兩個地方都不讀，模型沒有 `skill` 工具。和 `HARE_MEMORY_DIR` 一樣每個 session 開始時讀，透過 `hare-core` 時看 `hare-core` 的設定。見下面的 [Skills](#skills) |
| `HARE_MCP_CONFIG` | `~/.hare/mcp.toml` | 要啟動哪些 MCP server，模型就能用它們的工具。設成空字串就關閉；檔案不存在也一樣。和 `HARE_RULES` 一樣，`hare-core` 啟動時、`hare chat --local` 開始時讀一次，改了要重啟。透過 `hare-core` 時，server 在 `hare-core` 那邊執行。見下面的 [MCP](#mcp) |
| `HARE_BASH_ENV` | （空） | 除了固定的 `PATH`、`HOME`、`USER`、`LOGNAME`、`LANG`、`LC_*`、`TMPDIR` 以外，還要傳給指令的環境變數，逗號分隔，例如 `JAVA_HOME,GOPATH`。只接受完整的名字，不接受萬用字元。其他變數（包括 `NVIDIA_API_KEY`）不會傳給指令。這只防止不小心洩漏：指令和 `hare-core` 是同一個使用者，刻意去讀仍然拿得到（例如 Linux 的 `/proc/<pid>/environ`，或 `.env` 檔） |
| `HARE_REMOTE_BASH_MAX`、`HARE_REMOTE_WRITE_MAX` | `ask` | 經 WebSocket 建立或恢復的 session，`bash`、寫檔（`write_file`、`edit_file`）最多能拿到什麼（`off` < `ask` < `allow`）。`--bash allow` 超過就拒絕（`hare: --bash allow: ...`）；`HARE_BASH` 或 session 檔記下的值超過時降為這個值。TCP 不受限。見[從遠端連線](#從遠端連線)與 [ADR 0010](adr/0010-remote-connections-have-a-permission-cap.md) |
| `HARE_CLONE_DIR` | （空） | `hare chat --repo` 的 repo clone 到哪裡：每個 session 一個 `<這裡>/<session id>/repo`。設成空字串（預設）就不接受 `--repo`。K8s 裡是 `/workspace`。見下面的 [從 git repo 開始](#從-git-repo-開始) |
| `HARE_CLONE_TIMEOUT` | `120` | 一次 clone 最多幾秒，超過就停下來、刪掉。`hare chat --repo` 等 session 的時間是這個值加上 `--timeout`，所以 client 那邊的值也要跟著調 |
| `HARE_SANDBOX` | `off` | `k8s`：每個 session 的指令和檔案工具都在它自己的沙箱 Pod 裡執行（[ADR 0013](adr/0013-run-commands-in-a-sandbox-pod.md)），第一次用到才建立。這時只接受 `--repo`，不接受 workspace 路徑；恢復的 session 也必須是 `hare-core` 自己 clone 的。要同時設 `HARE_CLONE_DIR` 和下面兩個變數，而且 `hare-core` 要跑在 Pod 裡，否則不啟動。`hare chat --local` 不受影響。部署用的範本、RBAC 與網路規則還沒加進 chart |
| `HARE_SANDBOX_TEMPLATE` | （無） | 沙箱 Pod 的範本，一個 JSON 檔：要有名為 `sandbox` 的 container 和名為 `workspace` 的 volume。啟動時讀一次 |
| `HARE_SANDBOX_NETWORK_PROBE` | （無） | 一個只有網路規則才擋得住的 `host:port`。沙箱確認連不到它，才開始接受呼叫 |
| `HARE_SANDBOX_MAX` | `3` | 最多同時幾個沙箱。滿了就回收閒置最久的；全都在忙，工具就回錯誤 `no sandbox is free` |
| `HARE_SANDBOX_START_TIMEOUT` | `60` | 建立一個沙箱最多幾秒，超過就刪掉，工具回錯誤 `the sandbox did not start within ...`，後面是 Pod 在等什麼。不算進工具自己的時間 |
| `HARE_SANDBOX_IDLE_MINUTES` | `15` | 沙箱閒置幾分鐘後刪除，下一次呼叫會再建立。只有 workspace 留著，家目錄和 `/tmp` 都不見 |
| `HARE_APPROVAL_TIMEOUT` | `600` | `hare-core` 等核准最多幾秒，超過就當作拒絕（`denied (timeout)`），這一輪繼續 |
| `HARE_MAX_STEPS` | `20` | 一輪最多呼叫幾次 LLM；`--max-steps` 優先。規劃也要花步數，多步驟的工作常常需要調高，見[故障排查](#turn-failed-maxstepsexceedederror-no-final-answer-after-n-llm-calls)。和 `HARE_BASH` 一樣，透過 `hare-core` 時看 `hare-core` 的設定 |
| `HARE_SUBAGENTS` | `true` | 新的 session 能不能把工作交給子 agent（`agent` 和 `agent_result` 工具，角色有 planner、executor、reviewer）。`false` 就關閉。恢復的 session 照它開始時的設定，所以這之前的 session 檔恢復後也沒有子 agent。`hare chat --local` 的子 agent 不能在背景跑。透過 `hare-core` 時看 `hare-core` 的設定。見 [子 agent](#子-agent) |
| `NVIDIA_API_KEY` | （無） | `hare chat --llm nim` 用的 NVIDIA NIM 金鑰（`nvapi-...`）。沿用 NVIDIA 自己的變數名；不會出現在 log 和錯誤訊息裡。透過 `hare-core` 對話時，金鑰要設在 `hare-core` 那邊：`hare` 從不傳送金鑰 |
| `HARE_NIM_MODEL` | `z-ai/glm-5.3-flash` | `--llm nim` 用哪個模型；`--model` 優先 |
| `HARE_NIM_BASE_URL` | `https://integrate.api.nvidia.com/v1` | OpenAI 相容 Chat Completions API 的位址 |
| `HARE_NIM_MAX_TOKENS` | `4096` | 模型一次回覆最多幾個 token（256 到 65536）。回覆被這個上限截斷時，裡面的工具呼叫都不執行，見[故障排查](#模型收到-not-run-your-reply-hit-the-output-token-limit)；常常發生就調高 |
| `HARE_CONTEXT_TOKENS` | `128000` | 模型的 context window 有多少 token：hare 不知道每個模型的大小，由這裡說。必須大於 `HARE_NIM_MAX_TOKENS`。估計下一次呼叫超過可用空間的 60% 時，較舊的大型工具結果在模型看到的內容裡換成一行說明（session 檔照樣保有原文），清完還超過 80%，就把最近兩輪之前的對話換成摘要，見 [context 快滿時](#context-快滿時)。`0`：都不做 |

優先順序，高的先：

1. 命令列參數：`--host`、`--port`（`hare ping`、`hare chat` 另有 `--timeout`，每次請求等幾秒，預設 5；
   `hare-core` 另有 `--log-level`、`--log-format`、`--log-dir`、`--trace-dir`）
2. 真正的環境變數
3. `.env`：從目前目錄往上找到的第一個
4. 內建預設（`src/hare_code/protocol/transport.py`）

`.env` 不會蓋掉已經存在的環境變數。`hare` 和 `hare-core` 各自從自己的目前目錄往上找 `.env`，
所以 `NVIDIA_API_KEY` 這類只有 `hare-core` 用得到的設定，要放在啟動 `hare-core` 的目錄找得到的 `.env`，
或是它的環境變數裡。範本在 `.env.example`：

```bash
cp .env.example .env
```

`.env` 已經在 `.gitignore` 裡。agent 目前沒有任何驗證機制，`HARE_HOST` 請保持 `127.0.0.1`
（[ADR 0002](adr/0002-tcp-ndjson-transport.md)）。

### 結束碼

| 結束碼 | `hare ping` | `hare-core` | `hare chat` | `hare tui` | `hare replay` |
|---|---|---|---|---|---|
| 0 | 收到 pong | 收到 Ctrl+C 或 `kill`（SIGTERM）後正常關閉 | Ctrl+D 或輸入結束 | Ctrl+D 或 `/quit` | 整個檔案都顯示完 |
| 1 | ping 失敗（見下方各種錯誤） | 無法監聽，包括已經有一個 `hare-core` 在跑 | 連不到 `hare-core`、對話途中和它斷線，或 session 被別的 client 關掉 | 連不到 `hare-core`，或途中和它斷線；原因在底部三行清掉後印到 stderr | 沒有可回放的檔案，或檔案讀不到、已損壞 |
| 2 | 設定無效，或命令列參數錯誤 | 同左，或 log 目錄無法建立 | 同左，或 log、session 檔無法寫入，或 `hare-core` 不肯建立 session（缺金鑰、workspace 不對），或 `--resume` 接不了（找不到、正開著、記錄檔太舊或損壞） | 設定無效、命令列參數錯誤，或 log 無法寫入 | 設定無效，或命令列參數錯誤 |
| 129 | — | — | 終端機被關掉（SIGHUP），已關閉自己的 session | 同左 | — |
| 130 | — | 關閉途中又按了一次 Ctrl+C，沒等進行中的請求就結束 | 在提示字元按 Ctrl+C | — | — |
| 143 | — | — | 收到 `kill`（SIGTERM），已關閉自己的 session | 同左 | — |

### hare chat 與 hare replay

`hare chat` 預設透過 `hare-core` 對話：先啟動 `uv run hare-core`，`hare chat` 再連過去，
在 `hare-core` 裡建立一個 session，每輸入一句就開始一輪，把推回來的事件顯示出來。
離開時（Ctrl+D、輸入結束、在提示字元按 Ctrl+C、關掉終端機、`kill`）會關閉這個 session。
`--local` 則不經過 `hare-core`，直接在 `hare` 的行程裡跑同一套 agent 迴圈。

預設用假 LLM（`EchoLLM`）：訊息裡提到檔名就呼叫 `read_file` 讀它，否則把話原樣回給你。
`--llm nim` 改用 NVIDIA NIM 上的真模型（`agent/openai_chat.py`）。

| 參數 | 用途 |
|---|---|
| `--host`、`--port`、`--timeout` | 連哪一個 `hare-core`，每次請求最多等幾秒（等一輪結束不受這個限制）。`--local` 時不用 |
| `--local` | 不經過 `hare-core`，在這個行程裡跑 agent 迴圈 |
| `--llm echo\|nim` | `echo`（預設）是假 LLM，不連網；`nim` 需要 `NVIDIA_API_KEY`（透過 `hare-core` 時是它那邊的），沒有就結束碼 2 |
| `--model NAME` | `--llm nim` 用的模型，取代 `HARE_NIM_MODEL`；可用的模型見 `GET $HARE_NIM_BASE_URL/models` |
| `--workspace DIR` | 工具能讀的目錄，預設是目前目錄；路徑跑出這個目錄會被拒絕。送給 `hare-core` 前會先轉成絕對路徑。注意：`DIR` 是 **`hare-core` 那邊看到的路徑**，不是 client 這邊的——透過 Docker Compose 執行容器內的 `hare-core` 時，要傳入容器內的掛載路徑（預設 `--workspace /workspace`） |
| `--max-steps N` | 一輪最多呼叫幾次 LLM。沒給時用 session 所在處的 `HARE_MAX_STEPS`（透過 `hare-core` 看它的，`--local` 看自己的），再沒有就是 20 |
| `--record FILE` | 只能和 `--local` 一起用：記錄到指定檔案，取代預設的 `$HARE_SESSION_DIR/<時間>-<pid>.jsonl`。透過 `hare-core` 時檔案由它決定（`<時間>-<session_id>.jsonl`），開始時會印出路徑 |
| `--no-record` | 這次不記錄 |
| `--bash ask\|allow\|off` | 這個 session 的 `bash` 模式，取代 `HARE_BASH`，見 [bash 與核准](#bash-與核准) |
| `--write ask\|allow\|off` | 這個 session 的 `write_file` 和 `edit_file` 模式，取代 `HARE_WRITE`，見 [寫檔與核准](#寫檔與核准) |

- 按 Ctrl+C 會停掉正在跑的這一輪，對話繼續；在提示字元按 Ctrl+C 才會結束（結束碼 130）。
  透過 `hare-core` 時，Ctrl+C 會送出 `turn.cancel`，等 `hare-core` 回報這一輪已取消才回到提示字元。
- log 只寫到 `$HARE_LOG_DIR/hare-chat.log`，不寫 stderr，免得混進對話裡。
- 從管線輸入（`hare chat < questions.txt`）時不顯示提示字元，每一句顯示成 `> 內容`，
  輸出和 `hare replay` 一模一樣。

#### context 快滿時

模型一次讀得進的 token 有上限（context window），而每一輪都把整段對話重新送一次，聊久了、讀了很多檔案就會超過，
供應商會回錯誤，這一輪失敗。hare 在每次呼叫模型之前估計這次要送多少 token，快滿時先替它騰出空間
（[設計](design/compaction.md)）：

1. **超過可用空間的 60%：清掉舊的工具結果。** 最新的 6 個結果、模型還沒讀過的結果、不到 500 字元的結果都不動；
   其餘的在模型看到的內容裡換成一行，說它是哪個呼叫、原本多長、需要時再呼叫一次。畫面上一行：

   ```text
   ── cleared 4 old tool results (38211 characters) to save context ──
   ```

2. **清完還超過 80%：摘要較早的對話。** 多呼叫一次同一個模型，把最近兩輪之前的對話寫成摘要（目標、決定和理由、
   使用者的糾正、讀過或改過的檔案、做到哪裡、接下來要做什麼），換掉那些輪；最近兩輪保留原文。摘要也要花 token，算進這一輪的 `turn total`：

   ```text
   ── compacted: 14 earlier turns summarized, ~96k -> ~9k tokens ──
     summary  in 41022  out 1210  cache read 0  cache write n/a
   ```

   摘要失敗（模型回錯誤、或一個字都沒寫）時印 `── compaction failed: ...; going on without it ──`，這一輪照常繼續，
   下一次呼叫前再試；連續失敗兩次就不再自動摘要，直到有一次成功（例如手動的 `/compact`）。
   摘要寫出來反而沒變小時也不用它（`the summary came out no smaller`），而且不再自動摘要，因為下一次多半也一樣。

   可以摘要的部分太少（不到每次送出內容的 10%）時不摘要，因為摘要加上它的標記會比原文還長。第一次時印一行，說明 context 被什麼佔滿：

   ```text
   ── not compacted: the earlier turns are 1% of each call, too little to summarize; the system prompt and tool specs are 97%: is the context (3000 tokens) the model's? ──
   ```

- **可用空間**是 `HARE_CONTEXT_TOKENS` 減掉留給回覆的 `HARE_NIM_MAX_TOKENS`。hare 不知道每個模型的 context 有多大，
  換模型時把 `HARE_CONTEXT_TOKENS` 設成它的大小；設得比實際大，還沒壓縮就會被供應商拒絕。
- **估計**：有上一次回覆時，用供應商算的 `input_tokens` 加上之後新增的內容（2 個字元算 1 個 token）；還沒有時，
  連同 system prompt 和工具說明一起用字元數估。估計寧可偏高：英文多半 4 個字元一個 token，所以可能比需要的早一點壓縮。
- **手動**：在 `hare tui` 打 `/compact`，不管有沒有快滿，都把最後一輪之前的對話換成摘要；`/compact 重點` 讓摘要特別保留那些內容
  （`/compact 資料庫 schema 的決定`）。只能在兩輪之間做；按 Esc 停下，對話不變：
  `── compaction cancelled; the history is as it was ──`。程式可以用 RPC `session.compact`（[Wire Protocol](WIRE_PROTOCOL.md)）。
- **session 檔一字不少**：清掉的結果和被摘要的對話都還在記錄檔裡，只是模型看不到了。`hare replay` 印出原本的對話，
  在壓縮的地方印同樣的那一行；`--resume` 接著聊時，模型看到的是壓縮後的對話，和關閉前一樣。摘要的全文在記錄檔的
  `history.compacted` 事件裡，不會送給 `hare tui` 和 `hare chat`。
- 被摘要的內容就不在模型眼前了：摘要沒寫到的細節，它得重新讀檔或重新問。長的工作在一個段落結束時自己 `/compact`，
  並說明要保留什麼，通常比等它自動摘要好。

### hare tui

`hare tui` 連到 `hare-core`（`core.subscribe`），把看著的那個 session 的過程印進終端機的捲動紀錄，
最下面三行是輸入列、狀態列（看著的 session、LLM、workspace，以及各狀態的 session 數）、按鍵提示（[設計](design/tui-scrollback.md)）。
它接受和 `hare chat` 一樣的 `--host`、`--port`、`--timeout`，
以及 `--llm`、`--model`、`--workspace`、`--repo`、`--ref`、`--max-steps`、`--no-record`、`--bash`、`--write`，後面這幾個用在它自己建立的 session。
有 `--repo` 時，Enter 或 `/new` 建立的每個 session 都各自 clone 一份（見[從 git repo 開始](#從-git-repo-開始)）；經 `--url` 連線時，要建立 session 一定要給 `--repo`。

| 按鍵或指令 | 作用 |
|---|---|
| Enter | 在看著的 session 開始一輪；沒有看著的 session 時先建立一個。`hare-core` 不接受時，文字留在輸入列 |
| Esc | 停掉看著的 session 正在跑的這一輪（`turn.cancel`） |
| Ctrl+C | 有一輪在跑時同 Esc；沒有時清空輸入列 |
| Ctrl+D（輸入列是空的） | 離開，並關閉這個 TUI 自己建立的 session；別人的 session 不動 |
| Tab | 補完指令，以及 `/watch` 後面的 session；有好幾個時列在上面 |
| `/sessions` | 把所有 session 的表格（編號、狀態、輪數、token……）印出來，`*` 是看著的那個 |
| `/watch N` | 換看第 N 個 session，`N` 也可以是 session id 的開頭。退訂原本的，訂閱新的 |
| `/new` | 建立新的 session 並看它 |
| `/resume [ID]` | 從記錄檔接著一個關掉的 session（`session.resume`，不給 ID 時是最新的那個）並看它，見[接著上次的對話](#接著上次的對話)。和 `/new` 一樣算這個 TUI 建立的，離開時關閉。ID 是開著的 session 時直接改看它 |
| `/compact [重點]` | 把看著的 session 最後一輪之前的對話換成摘要（`session.compact`），見 [context 快滿時](#context-快滿時)。Esc 停下 |
| `/close` | 關閉看著的 session（`session.close`），不論是誰建立的 |
| `/quit` | 同 Ctrl+D |
| `/help` | 列出這些指令 |
| `//文字` | 把以 `/` 開頭的文字送給模型（去掉一個 `/`） |

- 其他按鍵和 readline 一樣：Ctrl+W 刪一個字、Ctrl+A／Ctrl+E 到行首行尾、方向鍵和 Ctrl+P／Ctrl+N 翻之前送過的文字。
- session 是共用的：別的終端機的 `hare chat` 開的 session 也看得到，也可以在 TUI 裡對它下指令。
- 編號是 session 在這個 TUI 出現的順序，關掉的 session 不會讓編號重排。
- 開始看一個 session 時先印一行 `── s-… · LLM · workspace ──`。第一次看它時從頭重播；回到看過的 session 只印之後的新事件，
  沒有新的就印 `(nothing new)`。重播只到 `hare-core` 緩衝區保留的最近 1000 個事件，更早的會註明「只在 session 檔裡」。
- 看著的 session 在等核准時，輸入列換成 `allow? [y] once [a] ... [n] no >`：`y` 執行一次、`a` 這個 session 裡同樣的指令
  （或寫同一個檔）都允許、`n` 拒絕，`n` 後面可以接理由（`n 用 uv 不要用 pip`），模型會讀到。有好幾個在等時，回答最早的那個。
  等待時 `/` 開頭的指令照常可以用。別的 session 在等核准時，狀態列的 `waiting` 數字會增加，用 `/watch` 過去回答。
- 看著的 session 關閉之後，不會自動改看別的 session，免得打到一半的字送進別人的 session；用 `/watch` 選一個，或直接輸入來開新的。
- 印出來的內容裡的控制字元（例如指令輸出裡的 `\x1b[2J`）會原樣以文字顯示，不會控制終端機。`hare chat` 和 `hare replay` 也一樣。
- 錯誤和提示印成 `hare: ` 開頭的一行。log 只寫到 `$HARE_LOG_DIR/hare-tui.log`，不寫 stderr，免得弄亂畫面。

#### 關掉終端機或 `kill` 時

`hare chat` 和 `hare tui` 收到 SIGHUP（終端機被關掉）或 SIGTERM（`kill <pid>`）時，會先關閉自己建立的 session 再結束，
正在跑的一輪也會停掉；別人的 session 不動。

- 只有第一個訊號算數。關一次視窗可能送來好幾個 SIGHUP（系統、shell、`uv run` 各送一次），後來的會被忽略，免得清理到一半被打斷。
- `hare-core` 沒有回應時，最多等 `--timeout` 就放棄並結束（還在連線、建立 session 時，是每個請求各等一次）。等不及就用 `kill -9`。
- 用 `nohup` 啟動的不理會 SIGHUP，終端機關掉後繼續跑。
- 終端機已經消失時，結束碼可能是 120（Python 無法把剩下的輸出寫出去），不影響清理。
- `hare chat --local` 在 `hare-core` 裡沒有 session，收到訊號就直接結束。
- `kill -9` 和當機沒有機會清理，由 `hare-core` 之後自動關閉，見下一節。

#### 沒人用的 session

client 被 `kill -9`、當掉，或結束時 `hare-core` 沒有回應，它的 session 就會留下來。session 是共用的，別人可能接手，
原本的 client 也可能回來，所以 `hare-core` 不會在斷線時就關閉它，而是等下面三點連續成立 `HARE_SESSION_IDLE_HOURS`（預設 24 小時）：

- 沒有 turn 在跑。
- 沒有連線訂閱它，也就是沒有 `hare chat` 在用、沒有 `hare tui` 在看它。只出現在 `/sessions` 裡不算。
- 建立它的那條連線已經斷了。所以 `hare tui` 開著時，它建立的 session 就算沒在看也不會被關。

有人訂閱或開始一輪，就重新計時。電腦睡眠的時間不算。大約每分鐘檢查一次，關閉時 log 會有一筆
`closing a session nobody uses`，`hare tui` 的 `/sessions` 也不再列出它。

關閉後可以用 `hare chat --resume` 接著聊（見[接著上次的對話](#接著上次的對話)），記錄檔也還在，可以用 `hare replay` 看。
用 `--no-record` 建立的沒有記錄檔，內容會完全消失。

#### token 用量

真模型的每次回覆後面多一行 `tokens  in 343  out 31 (reasoning 27)  cache read 0  cache write n/a`，
記錄檔的 `llm.replied` 事件也帶著同樣的 `usage`。每一輪最後還有一行 `turn total ...`，是這一輪所有回覆的加總，
記錄在 `turn.finished`（或 `turn.failed`、`turn.cancelled`）的 `usage`：

- 失敗或取消的一輪也有加總，但只算已經回覆的呼叫；被中斷的那次呼叫花了多少，API 沒告訴我們。
- 某個欄位只要有一次呼叫沒回報，加總就是 `n/a`，免得少算一次卻看起來像完整的數字。

各欄位：

| 欄位 | 意思 | NIM 回應裡的來源 |
|---|---|---|
| `input_tokens` | 這次送進模型的全部 token，含快取讀到的部分 | `usage.prompt_tokens` |
| `output_tokens` | 模型產生的全部 token，含推理 | `usage.completion_tokens` |
| `cache_read_tokens` | `input_tokens` 中有幾個是快取讀到的 | `usage.prompt_tokens_details.cached_tokens` |
| `cache_write_tokens` | `input_tokens` 中有幾個寫進快取 | 沒有：Chat Completions 不回報，永遠是 `null`（顯示 `n/a`） |
| `reasoning_tokens` | `output_tokens` 中有幾個是推理 | `usage.completion_tokens_details.reasoning_tokens` |

`null`／`n/a` 表示供應商沒說，不是 0。NIM 會自動快取送過的前綴，但只以整塊計算：
前綴太短（幾百個 token）時 `cache read` 一直是 0，長的系統提示或讀過的檔案重送時才會看到命中。

完整的原始回應（含 `reasoning_content`）只在 `HARE_LOG_LEVEL=DEBUG` 時寫進 `hare-chat.log`，
訊息是 `llm response`。推理內容不放進對話歷史，模型下一輪看不到。

遇到 429 或 5xx（NIM 忙時回 `503 Overloaded`）或連不上，會等 1 秒、2 秒各重試一次；
還是失敗，這一輪就以 `! turn failed: LLMError: HTTP 503 from integrate.api.nvidia.com: ...` 結束，對話繼續。
401 是金鑰錯，404 多半是模型名稱錯，這兩種不重試。

`hare replay FILE` 照原樣重播一個記錄檔；不給檔案時，重播 `HARE_SESSION_DIR` 裡最近寫入的那一個。

#### 接著上次的對話

session 關閉之後（`hare chat` 結束、`hare-core` 重啟、閒置太久被關），可以從它的記錄檔接著聊，模型看到的對話和關閉前一樣
（[設計](design/session-resume.md)）：

```bash
uv run hare chat --resume              # hare-core 裡最新、而且沒開著的 session（別的 hare 行程開著的也跳過）
uv run hare chat --resume s-1a2b3c4d   # 指定 session id（記錄檔名的最後一段）
uv run hare chat --local --resume      # --local：HARE_SESSION_DIR 裡最新、沒被別的 hare 行程使用的記錄檔
uv run hare chat --local --resume ~/.hare/sessions/20261216-101530-4242.jsonl
```

- 新的紀錄接在同一個記錄檔後面；`hare replay` 在接續的地方印一行 `── resumed ──`。
- session 沿用自己的 workspace（不能加 `--workspace`）、task 列表，以及當時的 `--llm`、`--model`、`--bash`、`--write`、`--max-steps`，
  不看 `HARE_BASH` 這些設定的目前值；這次有給的旗標才會改掉。
- 用 `a`（這個 session 都允許）同意過的指令，接著聊時會再問一次。
- 經過 `hare-core` 只能接 `hare-core` 的 session（記錄檔名是 `<時間>-s-<id>.jsonl`）；`hare chat --local` 的記錄檔用 `--local --resume` 接。
- 中途當機（`kill -9`）留下的那一輪，接著聊時先以 `! turn failed: the process ended before this turn did` 收尾；
  跑到一半的工具結果是 `cancelled while running.`，後面依工具是否 idempotent 接一句能不能放心重做（[tool-safety 7](design/tool-safety.md#7-依-idempotent-告訴模型能不能重做)）。
- 這個功能之前錄的記錄檔不能接（`recorded before sessions could be resumed`），仍然可以 `hare replay`。

記錄檔裡有工具回傳的完整內容，模型 `cat .env` 的結果也在裡面，所以新的記錄檔是 `0600`，需要新建的目錄是 `0700`，和 trace 一樣。
已經存在的目錄和檔案不改權限（可能是你特意設定的）；在這個規則之前建立的，可以自己收緊：

```bash
chmod 700 ~/.hare/sessions && chmod 600 ~/.hare/sessions/*.jsonl
```

#### 從 git repo 開始

`hare-core` 不在你的機器上時，它看不到你的目錄。這時改用 `--repo`，讓 `hare-core` 為這個 session 自己 clone 一份公開的 repo，模型在那份 clone 裡工作（[ADR 0009](adr/0009-workspace-from-git.md)）：

```bash
uv run hare chat --repo https://github.com/octocat/Hello-World.git
uv run hare chat --repo https://github.com/octocat/Hello-World.git --ref v1.0   # 分支、tag 或 commit
```

- `hare-core` 要設 `HARE_CLONE_DIR`，否則回 `hare: --repo: hare-core clones no repos`。每個 session clone 到 `<HARE_CLONE_DIR>/<session id>/repo`，第一行的 `workspace` 就是這個路徑。
- 只接受 `https://` 的公開 repo，網址不能帶帳號密碼、`?` 或 `#`；`--ref` 不能以 `-` 開頭。私人 repo 還不支援。
- clone 完才開始對話，最多等 `HARE_CLONE_TIMEOUT` 秒。失敗時（`hare: --repo: ...` 說明是 repo 不存在、`--ref` 不存在、連不上、逾時還是磁碟滿了）什麼都不留下，結束碼 2。
- `--resume` 接回同一份 clone，不重新 clone，模型沒提交的修改都還在；clone 被刪掉的 session 接不回來。session 檔記下 clone 的網址、ref 和 commit，`git diff <commit>` 看得出模型改了什麼。
- git 的環境變數和 bash 一樣只有白名單（加上 `HARE_BASH_ENV`），拿不到 `NVIDIA_API_KEY`；不讀任何 git 設定檔，不 clone submodule。自己架的 git server 用自簽憑證時，把 CA 交給 git：`HARE_BASH_ENV=GIT_SSL_CAINFO` 加上 `GIT_SSL_CAINFO=/path/ca.pem`。
- repo 裡的 `HARE.md`、`.hare/skills` 會讀，但規則只來自 `HARE_RULES`，repo 改不了。`hare tui --repo` 也一樣，每個新 session 各自 clone 一份。
- 不會自動清理：session 結束後 clone 還在，`--resume` 才接得回來。磁碟快滿時，刪掉不再需要的 session 目錄：

```bash
du -sh "$HARE_CLONE_DIR"/*                     # 每個 session 佔多少
rm -rf "$HARE_CLONE_DIR"/s-1a2b3c4d            # 這個 session 就不能再 --resume
```

### 生命週期

| 階段 | 做什麼 |
|---|---|
| 啟動 | 讀設定、設定 log，先印出版本、PID、用到的 `.env`、log 檔路徑，再印出**完整的生效設定**（命令列參數已套用） |
| 監聽 | 位址被占用時，先對那個 port 送一次 `core.ping`，判斷占用者是不是另一個 `hare-core`，再印出對應的訊息，結束碼 1 |
| 執行 | 直到收到 SIGINT（Ctrl+C）或 SIGTERM（`kill <pid>`） |
| 關閉 | 停止接受新連線，閒置的連線立刻關閉，處理到一半的請求最多等 5 秒讓它回完，結束碼 0 |

關閉途中再送一次訊號就不等了：Ctrl+C 結束碼 130，SIGTERM 則由系統直接結束。
PID 印在 `listening` 那一行，`kill` 時用得到。

### log

每一筆 log 同時寫到 stderr 和 `$HARE_LOG_DIR/hare-core.log`，格式相同。檔案超過 `HARE_LOG_MAX_BYTES` 就滾動成
`hare-core.log.1`，最多保留 `HARE_LOG_BACKUP_COUNT` 個舊檔。

text 格式：

```text
2026-12-04T18:26:21.395+08:00 INFO hare_code.core.app: listening host=127.0.0.1 port=7437 pid=49718
```

json 格式（`HARE_LOG_FORMAT=json`），固定欄位是 `ts`、`level`、`logger`、`msg`，其他欄位直接放在最上層，
例外時多一個 `exc`：

```json
{"host": "127.0.0.1", "port": 7437, "pid": 49718, "ts": "2026-12-04T18:26:21.395+08:00", "level": "INFO", "logger": "hare_code.core.app", "msg": "listening"}
```

用 jq 找出啟動時的完整設定：

```bash
jq -c 'select(.msg == "effective config") | .config' ~/.hare/logs/hare-core.log
```

每條連線的開啟與關閉都會記一筆。handler 失敗時，完整 traceback 只會出現在 log 裡；client 只會收到 `-32603 Internal error`。
日後加入 API key 這類祕密時，要宣告成 `SecretStr`，啟動時印出設定才會顯示成 `**********`。

### trace

log 只說 `hare-core` 起來了、哪裡出錯了。要知道「請求到了沒、回了什麼、事件推給了誰、LLM 收到什麼、花了多久」，
就開 trace：

```bash
hare-core --trace-dir ~/.hare/traces
```

啟動那行 log 多一個 `trace=` 欄位，就是這次的目錄：

```text
~/.hare/traces/20261212-101502-49718/
  trace.jsonl                 # 一行一筆，依發生順序
  llm/000014-request.json     # 送給 LLM 的完整 body
  llm/000016-response.json    # LLM 回的完整 body；不是 JSON 時（例如錯誤頁）副檔名是 .txt
```

目錄是 `0700`、檔案是 `0600`。HTTP header 不記，API key 不會出現在 trace 裡；但對話和 workspace 的檔案內容會。

用 `hare trace` 讀（[設計](design/trace-cli.md)）。不給 `--run` 就讀 `HARE_TRACE_DIR` 裡最新的那一次：

```text
$ hare trace -s s-1e568c55 -l ipc
── 20261213-205509-6455 ──
    244.6      4  ipc   out c1    rpc.response c1:1 {"session_id": "s-1e568c55", "workspace": "/w"} +0.8ms
    245.6      7  ipc   in  c1    rpc.request turn.start c1:3 {"session_id": "s-1e568c55", "text": "README 有幾行"}
    248.5     16  ipc   out c1    rpc.response c1:3 {"turn": 1} +2.9ms
```

欄位依序是 `t_ms`（啟動後的毫秒數）、`n`、layer、方向（以 hare-core 為準）、連線、摘要。回應那一行的 `+ms`
是離它的請求多久。

| 參數 | 只看 |
|---|---|
| `-s s-1a2b3c4d` | 這個 session：它的事件、推送、LLM 呼叫，以及帶著它的請求和那些請求的回應 |
| `-c c3` | 這條連線 |
| `-r c3:7` | 這個請求和它的回應 |
| `-l ipc,event,push,llm` | 這些 layer |
| `-d in`、`-d out` | 進 hare-core 的，或它送出的；`conn.*` 和 `event` 沒有方向，會被排除 |

同一個參數重複是「或」，不同參數之間是「且」：`-s s-1a2b3c4d -c c2 -l push` 是這個 session 推給 c2 的事件。

- `-f` 持續追蹤，hare-core 重新啟動後接著追下一次。`--from now` 只看之後寫的；`--from N` 從第 N 筆開始印。
- `--raw` 照原樣輸出 JSON 行，給 jq 用。
- `--run DIR` 讀指定的那一次，例如 hare-core 用 `--trace-dir` 啟動、`hare` 這邊沒有設定 `HARE_TRACE_DIR` 時。

**不會默默漏掉。** 每一筆都有連續的 `n`。`hare trace` 一定把每一號印出來、依過濾不印，或者在 stderr 說它缺了；
過濾不會連缺口一起藏起來。結束碼：0 每一號都有交代；1 有缺號、讀不懂的行，或 hare-core 沒有正常關閉 trace；
2 參數或設定錯誤；130 Ctrl+C。

| stderr | 意思 |
|---|---|
| `n=15-230 are not in the trace` | 這幾筆沒寫進去，多半是磁碟滿了；`hare-core.log` 有對應的 `cannot write the trace` |
| `line 42: not JSON: ...` | 這一行不是紀錄 |
| `hare-core (pid N) ended without closing the trace; records after n=523 may be lost` | hare-core 被強制結束（`kill -9`、當掉），最後幾筆可能沒寫進去 |
| `the run is still going; read up to n=523` | 不是錯誤：hare-core 還在跑，這是到目前為止的部分。要接著看就加 `-f` |

每一行是 `{"n", "t_ms", "ts", "record"}`。`record.kind` 有這幾種：

| kind | 什麼時候 | 用來串連的欄位 |
|---|---|---|
| `trace.started`、`trace.closed` | 一次 run 的開頭與結尾 | `pid`、`last_n` |
| `conn.opened`、`conn.closed` | 連線開、關 | `conn`（`c1`、`c2`…，和 log 的 `conn` 欄位相同）；`conn.opened` 另有 `transport`（`tcp` 或 `ws`）與 `principal`（帶 token 的 WebSocket 連線，token 雜湊的前 8 碼） |
| `rpc.request`、`rpc.notification` | 收到一行請求 | `conn` + `id` |
| `rpc.response` | 寫出一行回應 | `conn` + `id` |
| `event` | session 的 EventBus 發出事件 | `session_id` + `seq`，另有 `turn`、`step` |
| `push` | 一個事件寫到一條連線 | `conn`，以及 `stream`（`session` 或 `overview`）+ `session_id` + `seq` |
| `llm.http.request`、`llm.http.response`、`llm.http.error` | 每一次 HTTP 嘗試 | `session_id` + `turn` + `step` + `attempt` |
| `line.unparsed` | 看不懂的一行 | `conn`、`direction`、前 200 bytes |

要更細的欄位，`--raw` 接 jq：

```bash
hare trace -l llm --raw | jq -c '[.t_ms, .record.turn, .record.step, .record.attempt, .record.status, .record.body_file]'
```

```bash
hare trace -f -s s-1a2b3c4d -l push --raw | jq -c '[.record.conn, .record.seq, .record.type]'
```

寫入 trace 失敗時（例如磁碟滿了），`hare-core.log` 記一筆 `cannot write the trace; skipping records until it works again`，
恢復後再記一筆 `the trace lost n=a-b`。agent 照常運作，`hare trace` 會報出缺的那幾號。

### 任務清單

模型遇到多步驟的工作時，會用 `task_create` 列出任務，並用 `task_update` 標出進度。
任務檔放在 `HARE_TASK_DIR` 底下，每個 session 一個目錄，目錄在第一個任務建立時才出現：

```bash
ls -t ~/.hare/tasks | head -3                         # 最近的 session
jq -c '[.id, .status, .subject, .blocked_by]' ~/.hare/tasks/20261214-100000-s-1a2b3c4d/*.json
```

```text
["1","completed","Read README",[]]
["2","in_progress","Summarise it",["1"]]
```

依賴規則（[設計](design/tasks.md#3-依賴規則)）：

- `blocked_by` 只能列出存在的任務，不能列自己，也不能形成環。
- 任務要等 `blocked_by` 全部 `completed`，才能改成 `in_progress` 或 `completed`。
- 有依賴者已經開始時，不能把它依賴的任務改回未完成。

違反規則的修改不會寫入任何檔案，模型會收到一行一條的錯誤，例如
`#2 cannot be started: it is blocked by #1 (pending)`，然後自己修正。在 `hare chat` 裡看起來是：

```text
  -> task_update id=2 status=in_progress
  error task_update  1ms  #2 cannot be started: it is blocked by #1 (pending)
```

因為 blocker 還沒完成而被擋下時，錯誤後面還會附上可以先做的事：

```text
#3 cannot be started: it is blocked by #1 (pending), #2 (in_progress)
Ready to start: #1 Read README
In progress: #2 Read RUNBOOK
```

模型可以用 `remove_blocked_by` 拿掉 blocker，因為計畫本來就可能改變。但每拿掉一個，回覆就會多一行
`Removed blocker #1 (pending) from #3`，`hare-core.log` 也會記一筆 `task blocker removed`，
所以事後查得到它是不是用這種方式跳過了順序：

```bash
grep 'task blocker removed' ~/.hare/logs/hare-core.log
```

同一個 turn 裡，同一個工具回傳完全相同的錯誤時：第 2 次錯誤後面會加上提示，告訴模型重試沒有用；
第 3 次就結束這個 turn，不會一直重試到步數上限。這套機制適用於所有工具，不只任務工具，見[故障排查](#turn-failed-repeatedtoolfailureerror-)。

任務檔可以手動修改，下一次工具呼叫就會看到改動。不過讀不懂的檔案、檔名和內容的 `id` 不符、多出來的檔案，
或者改完之後違反規則（例如形成環），都會讓任務工具報錯，而不是被默默略過，見[故障排查](#模型收到-cannot-read--或-the-task-files--break-the-rules)。

### bash 與核准

模型想執行指令時，`hare chat` 會先把整個指令、它說的用途、還有警告顯示出來，再問你：

```text
  -> bash command=npm run dev & description=Start the dev server
  ? bash wants to: Start the dev server
    $ npm run dev &
    ! this command may leave processes running after it ends
  allow? [y] once  [a] this command for the session  [n] no > n
  why not? (the model reads this; Enter to skip) > 不要開 dev server，跑測試就好
  denied (terminal): the user denied it: 不要開 dev server，跑測試就好
  error bash  0ms  bash was not run: the user denied it: 不要開 dev server，跑測試就好
```

- `y` 只執行這一次；`a` 之後這個 session 裡完全相同的指令不再問（`approved (allowed earlier in this session)`）；
  `n` 拒絕，理由會原封不動交給模型，所以可以直接告訴它該怎麼做。
- 透過 `hare-core` 時，核准由 `tool.approve` 送回，**任何連到這個 session 的 client 都能回答**，先到的算數，
  例如在 `hare tui` 裡回答 `hare chat` 那邊的指令。括號裡是誰回答的：`c3` 這種是連線，`terminal` 是 `--local`，
  `timeout` 是 `HARE_APPROVAL_TIMEOUT` 到了，`--bash allow` 是模式本身。
- 從管線輸入（`hare chat < questions.txt`）時沒人能回答，所以每個指令都會被拒絕，
  理由告訴模型要用 `--bash allow`。確定要讓它不問就執行時才用 `--bash allow`。
- 每個指令都在 workspace 裡用一個全新的 `bash` 執行，沒有 stdin，輸出（stdout 和 stderr 合在一起）超過 30000 字元時
  保留頭 10000、尾 20000。預設 120 秒逾時，模型最多能要求 600 秒。
- 指令印出的東西會顯示在狀態行底下，所以看得到核准的指令實際做了什麼，不必靠模型轉述：

  ```text
    ok bash  840ms  exit code 0
      ..........                                                     [100%]
      10 passed in 0.84s
  ```

  最多顯示 20 行、每行 200 字元，超過時最後一行寫 `... first 20 lines shown, of 12034 characters`。
  client 只收得到結果的前 4096 字元（`tool.finished` 的 `preview`），完整的輸出在模型的對話紀錄和 session 檔裡：

  ```bash
  jq -r 'select(.event.type == "tool.finished" and .event.name == "bash") | .event.result.content' <session 檔>
  ```

指令結束、逾時、這一輪被取消時，整個行程群組都會被停掉（先 `SIGTERM`，2 秒後 `SIGKILL`），
所以 `sleep 100 &` 這種背景行程不會留下來。`hare-core` 本身被 `kill -9` 時，另外有一個看守行程
（`bash_guard.py`，和 `hare-core` 一起開始、跟著它的 stdin 管線）負責收拾，並在 `$HARE_LOG_DIR/bash-guard.log` 留一行：

```bash
grep 'killed process groups' ~/.hare/logs/bash-guard.log
```

用 `setsid`、`nohup`、`disown`、`tmux`、`docker run -d` 這類方式刻意離開群組的指令，停不到，
所以核准時會多一行 `! this command may leave processes running after it ends`。
每個指令都帶著 `HARE_BASH_RUN=<session>/<call_id>` 這個環境變數，需要時可以用它找出這種漏網的行程：

```bash
ps eww -A | grep HARE_BASH_RUN=     # macOS；Linux 可以 grep /proc/*/environ
```

`hare-core.log`（`--local` 是 `hare-chat.log`）會記下每一次核准（`tool approval`）和每一次執行（`bash run`：
指令、結果、花了多久、警告）。

### 看目錄與寫檔

`list_dir` 不需要核准：列出一個目錄（`depth` 1 到 5 層），一行一個項目，路徑都相對於 workspace，
目錄以 `/` 結尾、檔案後面是位元組數。`.git`、`node_modules`、`.venv`、`__pycache__` 這類目錄只列名稱、不往下列；
symlink 不追進去；最多 500 筆，超過時最後一行說還有幾筆沒列。

### 寫檔與核准

`write_file` 有三種 `mode`：`create`（預設，檔案已存在就失敗）、`overwrite`（取代已存在的檔案）、
`append`（加在檔案最後）。`edit_file` 只換掉檔案裡的一段文字（`replace_all` 時換掉每一處），改長檔案時模型不必重寫整個檔。
核准時看到的是要寫的路徑和整段 diff，`edit_file` 的第一行是 `edit src/a.py`：

```text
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

- `a` 的範圍是**這個路徑**：之後這個 session 寫同一個檔案不再問（兩個工具都算），寫別的檔案還是會問。全部都不想問就用 `--write allow`。
- 不會寫的情況，模型會直接收到錯誤，不會來問你：workspace 外面、`.git/` 裡面和 `.env`（[規則檔](#規則檔)的內建規則）、二進位或不是 UTF-8 的檔案、
  超過 64000 字元的內容、太大的檔案（`write_file` 改現有檔案最多 128 KB，`edit_file` 最多 1 MiB）、超過 256 KiB 的 `edit_file` diff；
  `edit_file` 要換的文字找不到，或不只一處又沒有 `replace_all`，也是。
- 寫入是原子的：先寫到同一個目錄裡的 `.<檔名>.hare-<亂數>`，再一次換掉原檔，所以不會出現寫到一半的檔案；
  原檔的權限保留，寫 symlink 時寫的是它指向的檔案。
- 問你之前會記下檔案的 SHA-256，你核准後、真正寫入前再比一次；這段時間檔案被改過（例如你在編輯器裡存檔），
  就不寫，模型會收到 `changed while waiting for approval`。
- 每一次寫入在 log 裡是一行 `file write`（路徑、`mode`、位元組數；`edit_file` 的 `mode` 是 `edit`）。

### 規則檔

每個工具呼叫依序這樣決定（[tool-policy](design/tool-policy.md)）：符合**拒絕**規則就不執行；`read_file`、`list_dir`、
任務工具不必問；這個 session 按過 `a` 的不再問；符合**放行**規則就不問；`--bash allow` / `--write allow` 的工具不問；其他都問你。

```toml
# ~/.hare/rules.toml（或 HARE_RULES 指定的檔案）
deny = ["bash(git push --force*)", "read_file(**/*.pem)"]
allow = ["bash(git status)", "bash(git diff *)", "bash(uv run pytest*)"]
```

- 寫法是 `工具名稱` 或 `工具名稱(樣式)`。檔案工具比對的是解析後、相對於 workspace 的路徑：`*` 不跨 `/`，`**` 是任意層目錄，
  所以 `src/../.env` 和指到 `.env` 的 symlink 都算 `.env`。`bash` 比對整個指令，`*` 什麼都符合。
- **拒絕永遠優先**，連 `--bash allow` 也擋得住；`--bash allow` 時，拒絕規則是唯一的護欄。
- bash 的放行規則只認「單純」的指令：有 `;`、`&&`、`|`、`` ` ``、`$(`、`>`、`<`、換行的指令一律照常問，
  所以 `git status && rm -rf build` 不會因為 `bash(git status)` 就放行。拒絕規則則會把指令切段，逐段比對。
- 這是護欄，不是沙箱：`eval`、`sh -c`、變數都能讓 bash 指令躲過文字比對。真正的把關仍然是核准。
- `write_file` 的規則也管 `edit_file`：拒絕了 `write_file(docs/**)`，兩個工具都改不了 `docs/`。`edit_file(...)` 的規則只管它自己。
- 內建的規則一直都在，放行規則蓋不過：不讀、不寫 `.env`（API key 會原樣送給 LLM 供應商），不寫 `.git/` 裡的檔案。
- 改了規則檔要重新啟動 `hare-core`；`hare chat --local` 下一次開始就會讀到。
- 依規則放行時，`hare chat` 顯示 `approved (rule bash(git status))`；依規則拒絕時沒有核准提示，模型直接收到
  `bash was not run: denied by rule bash(git push --force*). ...`，log 裡有一行 `tool policy`。

### 指示檔

每個 session 開始時，模型除了固定的說明，還會看到兩個指示檔（[memory](design/memory.md)），先全域、後專案：

| 檔案 | 寫什麼 |
|---|---|
| `~/.hare/HARE.md`（`HARE_INSTRUCTIONS`） | 你自己的偏好，每個專案都適用，例如「回答用繁體中文」 |
| workspace 根目錄的 `HARE.md` | 這個專案的慣例，例如「測試用 `make verify`」；可以 commit 進 repo |

- 指示只是說明，不是權限：寫「可以直接執行 `rm`」不會讓任何呼叫被放行，判定仍然只看[規則檔](#規則檔)和你的核准。
  模型也會被告知，專案的 `HARE.md` 可能是別人寫的。
- 每個檔案最多 32 KiB，超過的部分不放進去，模型會看到被截斷的提示。
- session 開始或恢復時讀，之後不再讀：改了 `HARE.md`，下一個 session 才看得到。恢復的 session 讀的是現在的檔案，不是當時的。
- 專案的 `HARE.md` 可以是 symlink，例如 `ln -s AGENTS.md HARE.md` 沿用其他工具的指示檔；但指到 workspace 以外的不讀。
  `read_file` 的拒絕規則也適用：指到 `.env` 的不讀；不想讀某個 repo 的 `HARE.md`，加 `deny = ["read_file(HARE.md)"]`。
- 讀不了的檔案（不是 UTF-8、是目錄）跳過，session 照常開始，log 裡有一行 `cannot read ...`。
- 有讀到檔案時，`hare chat`、`hare tui` 和 `hare replay` 在 session 一開始顯示讀了哪些；讀不了的另起一行說明原因：

  ```text
  memory: ~/.hare/HARE.md, HARE.md
  ! memory: ~/.hare/HARE.md not read: not UTF-8 text
  ```

  session 檔裡的 `memory.loaded` 記下每個檔案的路徑、大小和 SHA-256，不記內容；之後想知道某次對話用的是哪一版，對照 hash。

### 模型的記憶

模型可以用 `memory_write` 把下次還用得到的事寫下來，例如你糾正過它的做法、這個專案讀程式碼看不出來的慣例；
下一個 session 開始時，它會看到兩個索引 `global/MEMORY.md`、`project/MEMORY.md`，細節再用 `memory_read` 讀（[memory](design/memory.md#5-模型寫的記憶)）。

```text
~/.hare/memory/
├── global/                      你的偏好，每個專案的 session 都看得到
│   ├── MEMORY.md
│   └── preferences.md
└── projects/
    └── hare_code-3f9a0c1e2b7d/  這個 workspace 的；目錄名加上路徑的 hash
        ├── MEMORY.md
        └── testing.md
```

- **每次寫入都要你核准**，核准時看得到 diff；寫 `global/` 時另有警告，因為之後每個專案都會讀到它：

  ```text
    ? memory_write wants to: remember how to run the tests
      create memory project/testing.md
      --- /dev/null
      +++ project/testing.md
      @@ -0,0 +1 @@
      +run tests with make verify, not pytest directly
    allow? [y] once  [a] writes to this memory file for the session  [n] no >
  ```

- 不想每次都問，用[規則檔](#規則檔)：`allow = ["memory_write(project/**)"]` 讓專案的筆記不問；
  `deny = ["memory_write(global/**)"]` 讓模型不能改全域的。`memory_write` 沒有 `--write` 那樣的模式，只有規則。
- 讀不必核准。模型只碰得到 `global/` 和這個 workspace 的目錄，看不到別的專案的記憶。
- 檔案都是 Markdown，可以直接用編輯器看、改、刪；目錄是 `0700`、檔案是 `0600`。
- 帶 token 連線的人各有一份，在 `owners/<名字>/` 底下，裡面同樣是 `global/` 與 `projects/`；一個人存的不會出現在別人的 session（[ADR 0014](adr/0014-sessions-have-an-owner.md)）。
  每個檔案最多 16 KiB；索引放進 system prompt 時最多 200 行。
- 記憶和指示檔一樣只是內容，不是權限，也會隨每個 session 送給 LLM 供應商：不要讓它記任何秘密。
- 專案搬到別的路徑，目錄名的 hash 會變，記憶就找不到了；要沿用，把舊目錄改名成新的。

### Skills

Skill 是一個資料夾裡的 `SKILL.md`：寫著某類工作該怎麼做（用什麼指令、檢查清單、要注意的事）。
session 開始時，模型只看到每個 skill 的一行說明；覺得用得上，才呼叫 `skill` 工具讀本文。你也可以自己指定（[設計](design/skills.md)）。

```text
~/.hare/skills/                  你自己的，每個專案都能用
└── pdf-report/
    └── SKILL.md
<workspace>/.hare/skills/        這個專案的，可以 commit，團隊共用
└── release-notes/
    └── SKILL.md
```

```markdown
---
name: release-notes
description: 使用者要寫 release notes 時用：從 git log 整理、分類、檢查清單
---

# 寫 release notes

1. `git log --oneline <上一個 tag>..HEAD` 看有哪些改動。
2. ...
```

- **名稱**：小寫字母、數字和 `-`，最長 64 字，而且要和資料夾名稱一樣。**說明**：一行，1 到 200 字，寫成「什麼時候用」，模型就靠這一行決定要不要用。
  `>`、`|` 這種多行寫法和過長的說明都算錯誤，不會被截斷。其他欄位（例如 `allowed-tools`）一律忽略：skill 只是說明，不會讓任何工具呼叫被放行。
- **兩個地方都有同名的 skill 時**，workspace 的優先，global 的不放進索引。
- **誰來觸發**：模型依說明自己呼叫 `skill`；你在 `hare chat` 或 `hare tui` 打 `/名稱 後面的話` 也行，例如 `/release-notes v1.2`。
  只有這個 session 列出的 skill 名稱才算，其他以 `/` 開頭的字（`/tmp/x 是什麼`）照打送給模型；`hare tui` 的內建指令（`/new`、`/quit` 等）優先於同名的 skill。
  畫面上顯示成 `> /release-notes v1.2`，不會把整份本文印出來。
- **session 開始時會顯示讀到哪些**：`skills: pdf-report, release-notes (project)`；讀不了的另外標出，例如
  `! skills: broken not loaded: description is missing`。同名被蓋過的、被規則擋掉的不顯示。
- **只在 session 開始時讀**：session 中新增或改的 skill 要下一個 session 才生效；恢復的 session 讀的是當下的檔案，不是上次的。
- **想擋掉某個 skill**：用[規則檔](#規則檔)，`deny = ["skill(db-migration)"]`；名稱要完全一樣，不支援萬用字元。被擋的 skill 不在索引裡，也不能指定。
- 本文最多 32 KiB（超過的部分在整行處截掉），索引最多 8 KiB；每個 `SKILL.md` 開頭的 `---` 區塊要在 4 KiB 內結束。
  workspace 的 skill 必須真的在 workspace 裡（連到外面的不讀），global 的資料夾可以是連結。
- skill 的內容會隨 session 送給 LLM 供應商：不要在裡面放秘密。子 agent 也看得到同一份索引、也能呼叫 `skill`。

### MCP

MCP（Model Context Protocol）server 是別人寫好的一組工具，例如操作 GitHub、抓網頁。把它寫進 `~/.hare/mcp.toml`，
hare 就會啟動它，把它的工具交給模型（[設計](design/mcp.md)）。目前只支援在本機執行、用 stdin／stdout 溝通的 server。

```toml
# ~/.hare/mcp.toml（或 HARE_MCP_CONFIG 指定的檔案）
[servers.github]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]
env = { GITHUB_PERSONAL_ACCESS_TOKEN = "${GITHUB_TOKEN}" }   # 從 hare 的環境變數取值

[servers.github.tools.search_code]
effect = "read"        # 只是查詢：不用問我
idempotent = true

[servers.github.tools.delete_repository]
enabled = false        # 不交給模型

[servers.fetch]
command = "uvx"
args = ["mcp-server-fetch"]
```

| 鍵 | 預設 | 說明 |
|---|---|---|
| `servers.<名稱>` | | 小寫字母、數字和 `-`，最長 24 字，例如 `github`。模型看到的工具名稱是 `mcp__<名稱>__<工具>` |
| `command` | （必填） | 要執行的程式，從 `PATH` 找；`args` 是字串的陣列，不經過 shell |
| `env` | `{}` | 給 server 的環境變數。server 從 hare 的環境只拿到 `PATH`、`HOME`、`USER`、`LOGNAME`、`LANG`、`LC_*`、`TMPDIR`（`HARE_BASH_ENV` 不算），其他都要寫在這裡。值裡的 `${VAR}` 從 hare 的環境取，所以秘密可以不寫在檔案裡 |
| `cwd` | hare 啟動時的目錄 | 絕對路徑，或以 `~` 開頭 |
| `timeout_s` | `60` | 一次工具呼叫最多等幾秒 |
| `trust_annotations` | `false` | `true`：相信 server 自己說的「只讀」「重做安全」 |
| `tools.<工具>.effect` | | `"read"`：不用問；`"system"`：要問。`<工具>` 寫 server 原本的名稱，不是 `mcp__...` |
| `tools.<工具>.idempotent` | | `true`：重做一次安全 |
| `tools.<工具>.enabled` | `true` | `false`：不交給模型 |

- **預設每個呼叫都要你核准**，因為 hare 不知道外部的工具會做什麼。核准時看得到它要用的參數：

  ```text
    ? mcp__github__create_issue wants to: MCP server github: create_issue
      {"body": "Steps to reproduce", "repo": "me/app", "title": "Crash on start"}
    allow? [y] once  [a] this command for the session  [n] no >
  ```

  `a` 只放行參數完全一樣的呼叫。想讓某個工具一律不問，寫 `effect = "read"`，或在[規則檔](#規則檔)寫
  `allow = ["mcp__github__search_code"]`；想完全不給，寫 `enabled = false`，或 `deny = ["mcp__github__delete_repository"]`。
  MCP 工具的規則只能寫整個工具名稱，不能加 `(...)`。`--bash`、`--write` 不影響 MCP 工具。
- **session 開始時會顯示每個 server 的狀態**；沒啟動的會另外標出原因：

  ```text
  mcp: github (12 tools), fetch (1 tool)
  ! mcp: slack not started: command not found: slack-mcp
  ```

  沒交給模型的工具（`enabled = false`、被規則擋掉、名稱太長、跟別的工具撞名、參數格式 hare 不支援）不顯示，記在 session 檔和 trace 的 `mcp.loaded` 裡。
- **啟動**：`hare-core` 啟動時、`hare chat --local` 開始時，所有 server 同時啟動，每個最多等 30 秒。
  沒啟動的不影響其他 server。所有 session 共用同一組 server；改了設定檔要重啟 `hare-core` 才生效。
- **server 中途結束**：下一次呼叫時 hare 會再啟動它，最多 3 次。正在進行的呼叫會失敗，模型會被告知它可能做到一半。
- **server 換了工具清單**：之後新開的 session 拿到新的，已經開始的不變。
- **log**：每個 server 寫到 stderr 的東西在 `HARE_LOG_DIR` 的 `mcp-<名稱>.log`；server 啟動不了時先看這裡。
- **秘密**：`env` 的值只交給 server，不會出現在 log、session 檔、trace 或畫面上。
  但 server 本身是你自己選的程式，跟在 shell 裡執行它一樣，hare 不會限制它能做什麼。
- 工具回傳的內容會隨 session 送給 LLM 供應商。子 agent 拿不到 MCP 工具。

### 子 agent

模型可以用 `agent` 工具把一塊工作交給一個新的 agent，像呼叫函式一樣：它寫的 prompt 是參數，子 agent 最後一段話是回傳值
（[subagents](design/subagents.md)）。子 agent 看不到之前的對話，它讀過的檔案、中間說的話也不會回到主對話，
所以適合「要讀很多檔案、但只需要結論」的工作。小事模型會自己做，不必派。

| 角色 | 做什麼 | 工具 | 最多幾步 | 背景 |
|---|---|---|---|---|
| `planner` | 讀程式碼，寫出計畫 | `read_file`、`list_dir` | 15 | 可以 |
| `executor` | 照計畫改檔、跑指令，可以再派子 agent | 再加 `write_file`、`edit_file`、`bash`、`agent`、`agent_result` | 30 | 不行 |
| `reviewer` | 檢查改動，回報問題 | `read_file`、`list_dir`、`bash` | 15 | 可以 |

- **工具只會更少，不會更多。** 子 agent 拿到的是 session 的工具裡、角色允許的那些：`--bash off` 的 session，reviewer 也沒有 `bash`。
- **核准和規則照舊。** 子 agent 的每個呼叫都經過同一份規則、同一個核准，提示上標出是誰在問：

  ```text
      [1 reviewer] -> bash command=uv run pytest tests/unit description=Run the tests
      [1 reviewer] ? bash wants to: Run the tests
      [1 reviewer]   $ uv run pytest tests/unit
    [1 reviewer] allow? [y] once  [a] this command for the session  [n] no >
  ```

  派子 agent 本身不問：它真正會做的事都會各自問你（[tool-safety 6.3](design/tool-safety.md#63-委派effect-只算工具自己做的事)）。
  不想讓模型派某個角色，用[規則檔](#規則檔)：`deny = ["agent(executor)"]`。
- **畫面上**，子 agent 的行標上 `[編號 角色]`，依深度縮排，孫 agent 的編號是 `1.1`、`1.2`。它中途說的話不顯示，
  結束時顯示一次：`done in 3 steps` 加上它的答案，或 `failed after …`、`cancelled after …`、`lost: …`。
- **token**：子 agent 用的 token 列在它自己的 `subagent total`，不算進 `turn total`。
- **最多三層**：主 agent、子 agent、孫 agent。只有 executor 能再派，孫 agent 不能再派。
- **背景**：模型可以加上 `background: true` 讓 planner 或 reviewer 在背景跑，自己先做別的，之後用 `agent_result` 拿結果。
  一個 agent 同時最多 4 個背景子 agent。主 agent 的 turn 結束時還有背景子 agent 在跑，會多一行：

  ```text
    ... still running in the background: [1 reviewer]
  ```

  它之後的行照樣出現，可能夾在下一輪之間。這時 `hare tui` 的 session 列表顯示 `idle`，因為狀態只看主 agent 的 turn。
  `hare chat --local` 每一輪各自跑，不能保留背景子 agent，所以那裡只有前景。
- **取消**：Ctrl+C 取消這一輪時，前景子 agent 跟著取消；背景子 agent 會繼續跑，直到 session 關閉。
- **恢復**：`hare-core` 在子 agent 跑到一半時停掉，恢復 session 時它會被記成 `lost`，模型要結果時會被告知要重新派。
  恢復後新派的子 agent 接著之前的編號。
- **開關**：`HARE_SUBAGENTS=false` 讓新的 session 沒有 `agent` 和 `agent_result`。恢復的 session 照它開始時的設定，
  所以加上子 agent 之前錄下的 session 恢復後也沒有。

## 在容器裡執行

`hare-core` 在容器裡跑，`hare` 照常在主機上跑。需要 Docker 和 Docker Compose 2.24 以上。

```bash
cp .env.example .env                        # 已經有 .env 就跳過
make up                                     # 建映像、在背景啟動，等到健康檢查通過
uv run hare ping                            # pong
uv run hare chat --workspace /workspace     # 一定要加 --workspace，見下方
```

主機上沒有 uv 的話，用容器裡的 `hare`：

```bash
docker compose exec hare-core hare chat --workspace /workspace
```

| 指令 | 做什麼 |
|---|---|
| `make up` | 啟動。改了 `.env` 或程式碼之後再執行一次，就會用新的設定重建容器 |
| `make down` | 停止並移除容器，資料還在 |
| `make image` | 只建映像 |
| `make smoke` | 用另一個專案名稱跑一次端到端測試，不會碰到你的資料。會用到同一個 port，所以先 `make down` |
| `docker compose logs -f` | 看 log（JSON 格式；容器裡不寫 log 檔） |

**port 只開給本機，不要改。** `hare-core` 沒有驗證，連得進來的人就能執行指令。也不要自己用 `docker run -p 7437:7437` 啟動，
那會開給整個區域網路。容器擋得住什麼、擋不住什麼，見 [ADR 0006](adr/0006-run-hare-core-in-a-container.md)。

### workspace

`--workspace` 是**容器裡**的路徑。compose 把目前目錄掛載到 `/workspace`，要換成別的專案就設 `HARE_WORKSPACE`：

```bash
HARE_WORKSPACE=~/code/other-project make up
```

- 那是主機上真正的檔案，模型改了就是改了。容器看不到這個目錄以外的檔案。
- 目錄裡有 `.env` 的話，模型的 `bash` 讀得到它。`read_file` 會被內建規則擋下，`bash` 只靠你核准時看清楚。
- Linux 主機上通常只能讀不能寫，見[下方](#linux-上-workspace-不能寫或-git-說-dubious-ownership)。

### 金鑰

要用真的模型，在 `.env` 填 `NVIDIA_API_KEY`，再執行一次 `make up`，然後：

```bash
uv run hare chat --workspace /workspace --llm nim
```

金鑰在啟動時才帶進容器，不會寫進映像。但模型的指令讀得到它（`/proc/*/environ`），所以這種時候不要用 `--bash allow`。

`.env` 裡的 `HARE_HOST`、`HARE_LOG_DIR`、`HARE_LOG_FORMAT`、`HARE_SESSION_DIR`、`HARE_TASK_DIR`、`HARE_MEMORY_DIR`
在容器裡不生效，`compose.yaml` 會蓋掉它們。`HARE_PORT` 只改主機這一側的 port。

### 資料

session、任務和記憶存在 `hare-data` 這個 volume，`make down` 和重建容器都不會刪掉，之後可以用 `--resume` 接著聊。
主機上的 `hare replay` 讀的是主機的 session，要看容器裡的：

```bash
docker compose exec hare-core hare replay
```

要連資料一起刪掉，用 `docker compose down -v`。刪掉之後無法復原。

### 自己的規則、指示和 skill

容器看不到主機的 `~/.hare`，所以你的 `rules.toml`（**包括拒絕規則**）、`HARE.md`、skill 和 `mcp.toml` 預設都不生效，也不會有提示；
內建的規則仍然有效。要帶進去，在 repo 根目錄寫一個 `compose.override.yaml`（compose 會自動合併，git 會忽略它），只列你有的檔案：

```yaml
services:
  hare-core:
    volumes:
      - ~/.hare/rules.toml:/data/.hare/rules.toml:ro
      - ~/.hare/HARE.md:/data/.hare/HARE.md:ro
      - ~/.hare/skills:/data/.hare/skills:ro
```

- 保留 `:ro`，模型的指令才改不了你的規則。
- 不要掛載整個 `~/.hare`：裡面有你在主機上的所有對話。
- MCP server 會在容器裡啟動，映像裡沒有 `npx`、`uvx` 這類指令，所以多半跑不起來。

### `hare: --workspace: workspace is not a directory: /Users/...`

`hare` 預設把主機的目前目錄當成 workspace，容器裡沒有這個路徑。加上 `--workspace /workspace`。

### `make up` 說 `port is already allocated` 或 `address already in use`

主機上已經有東西在用 7437，通常是你直接啟動的 `hare-core`，或另一個 compose 專案。停掉它，或換一個 port：

```bash
HARE_PORT=7438 make up
uv run hare chat --port 7438 --workspace /workspace
```

### log 有 `listening on non-loopback address without authentication; ...`

`HARE_HOST` 不是本機位址。在容器裡每次啟動都會看到，這是正常的，因為對外的 port 由 `compose.yaml` 限制在本機。
直接在主機上執行 `hare-core` 時看到它，就把 `HARE_HOST` 改回 `127.0.0.1`：現在連得到這個 port 的人都能執行指令。

### Linux 上 `/workspace` 不能寫，或 git 說 `dubious ownership`

檔案屬於你的 UID，容器裡的使用者是 10001，所以寫檔會得到 `Permission denied`，git 也會拒絕在別人的 repo 裡執行。
這是目前的限制，macOS 的 Docker Desktop 不會遇到。要讓模型改檔案，先直接在主機上跑 `uv run hare-core`。

## 在 K8s 裡執行

在本機的 [kind](https://kind.sigs.k8s.io/) 叢集上以單副本 StatefulSet 跑 `hare-core`，`hare` 照常在主機上跑。
需要 Docker、uv、kind、kubectl 和 Helm（實測版本：`kind 0.32`、`kubectl 1.36`、`helm 4.3`）。

```bash
make k8s-up                                 # 建 kind 叢集、建映像並載入、裝 Helm chart 等到 Ready
make k8s-forward                            # 在這個終端機保持 port-forward（127.0.0.1:7437 -> Pod:7437）
```

另開一個終端機驗證與對話：

```bash
uv run hare ping                            # pong
uv run hare chat --workspace /workspace     # --workspace 是 Pod 裡的路徑
```

| 指令 | 做什麼 |
|---|---|
| `make k8s-up` | 建立 `hare` kind 叢集（若不存在）；裝 cert-manager、Envoy Gateway 與 `deploy/gateway/`；建立 `restricted` namespace；token 的 Secret 不存在時先執行 `make k8s-token`；建映像並以映像 ID 標 tag 載入；`helm upgrade --install --wait`。改了程式碼或 chart 再跑一次即可更新 |
| `make k8s-token` | 產生新的 token（只印這一次，或設 `TOKEN_OUT=<檔案>` 寫進檔案），把它的雜湊寫進 Secret `hare-auth`、重啟 Pod。`TOKEN_NAME=<名字>` 指定給誰，預設 `default`；這個名字的舊 token 隨即失效，其他名字的不變。見[從 K8s 連線](#從-k8s-連線) |
| `make k8s-ca` | 把 Gateway 憑證的 CA 寫成 `hare-ca.crt`，給 `--ca-file` 用（公開資訊，不是密鑰） |
| `make k8s-forward` | 對 `pod/hare-core-0` 建立本機 `port-forward`（預設 `K8S_PORT=7437`） |
| `make k8s-down` | **刪掉整個 `hare` kind 叢集**（含所有 PVC，執行前會詢問確認） |
| `make k8s-smoke` | 建立獨立的 `hare-smoke` kind 叢集跑 18 項端到端驗收（含從叢集外經 `wss` 連線、沙箱的隔離，以及關閉沙箱），約 4 分鐘，不碰開發用的 `hare` 叢集與 `~/.kube/config` |

所有 `Makefile` 裡的 `kubectl` 和 `helm` 指令都固定指定 `--context kind-hare`（或 `K8S_CLUSTER` 對應的 context），不會誤用你目前的 `kubectl` context。

沒有驗證的 TCP 在 Pod 裡只聽 `127.0.0.1:7437`，同叢集其他 Pod 連不到，必須透過 `kubectl port-forward` 連線（[ADR 0007](adr/0007-run-hare-core-on-kubernetes.md)）。要從叢集外、不經 `kubectl` 連線，走 Gateway 和必須驗證的 WebSocket，見[從 K8s 連線](#從-k8s-連線)。

### 金鑰

chart 只收 Secret 名稱（預設 `hare-llm`，標成可選），**不要把金鑰寫進 `values.yaml` 或 `--set`**，否則會留在 Helm release 紀錄和 shell 歷史裡。
從 `.env` 只取出需要的這一行建立 Secret：

```bash
grep '^NVIDIA_API_KEY=' .env | kubectl --context kind-hare -n hare create secret generic hare-llm --from-env-file=/dev/stdin
kubectl --context kind-hare -n hare rollout restart statefulset/hare-core
```

等新 Pod Ready、重開 `make k8s-forward` 後，就能用真模型：

```bash
uv run hare chat --workspace /workspace --llm nim
```

和容器版一樣，模型的 `bash` 指令與 `hare-core` 同屬 UID `10001`，讀得到 `/proc/*/environ` 裡的金鑰，所以帶金鑰時不要用 `--bash allow`。

### workspace 與規則設定

`/workspace` 是一個獨立的 PVC，有兩種方式放進專案檔案：

- **每個 session 各自 clone 公開 repo**（[ADR 0009](adr/0009-workspace-from-git.md)，clone 到 `/workspace/<session_id>/repo`）：

  ```bash
  uv run hare chat --repo https://github.com/<org>/<repo>.git --ref main
  ```

  `--resume` 沿用原本的 clone，不重新 clone，模型還沒提交的修改都還在。私人 repo 還不支援。
- **手動複製進去**：

  ```bash
  kubectl --context kind-hare -n hare cp ./my-project hare-core-0:/workspace/my-project
  uv run hare chat --workspace /workspace/my-project
  ```

全域的 `rules.toml`、`HARE.md`、`mcp.toml` 由 ConfigMap 唯讀掛載在 `/etc/hare/`（防止模型自行修改規則），可透過 `HELM_ARGS` 設定；改完執行 `make k8s-up` 會因為 `checksum/config` 變動自動重啟 Pod：

```bash
HELM_ARGS="--set-string 'config.rules=deny = [\"bash(rm -rf *)\"]'" make k8s-up
```

### 重啟後接著聊

StatefulSet 重啟（`rollout restart`、升級、或容器當機重啟）時，原本的 `make k8s-forward` 和 `hare chat` 會斷線；`hare` 不會自動重連。
等新 Pod Ready 後，重開 `make k8s-forward`，再把舊 session 接回來（不要加 `--workspace`，會沿用原本記錄的路徑）：

```bash
kubectl --context kind-hare -n hare rollout status statefulset/hare-core
make k8s-forward                            # 在另一個終端機
uv run hare chat --resume                   # 或指定 session id：--resume s-1a2b3c4d
```

要看 Pod 裡的 session 記錄檔：

```bash
kubectl --context kind-hare -n hare exec hare-core-0 -- hare replay
```

### 刪除資料

- **只卸載服務、保留資料**：`helm --kube-context kind-hare -n hare uninstall hare-core` 不會刪掉 `data-hare-core-0` 和 `workspace-hare-core-0` 兩個 PVC；重新 `make k8s-up` 會掛回同一份資料。
- **單獨清除 PVC**（無法復原）：

  ```bash
  kubectl --context kind-hare -n hare delete pvc data-hare-core-0 workspace-hare-core-0
  ```

- **整個本機叢集一起刪掉**：`make k8s-down` 會刪除 `hare` kind 叢集，**PVC 也會一併消失**（和 `make down` 保留 volume 不同）。

### Pod 不會 Ready 時怎麼查

先看狀態、事件和 log：

```bash
kubectl --context kind-hare -n hare get pods,pvc,sts
kubectl --context kind-hare -n hare describe pod hare-core-0
kubectl --context kind-hare -n hare get events --sort-by=.lastTimestamp
kubectl --context kind-hare -n hare logs hare-core-0 --all-containers
kubectl --context kind-hare -n hare logs hare-core-0 --previous   # 容器剛重啟過時看前一次的 log
```

常見原因：

- **探針印出 `/data is not writable` 或 `/workspace is not writable`**：PVC 權限或 `fsGroup` 異常；就算 `hare ping` 成功，startup/readiness 探針也會擋住 Ready。確認 PVC 已 `Bound`，且沒有把 chart 的 `fsGroup: 10001` 改掉。
- **一直停在 `ContainerCreating`，events 說 `secret "hare-auth" not found`**：token 的 Secret 還沒建立。執行 `make k8s-token`（`make k8s-up` 在 Secret 不存在時會自動執行）。
- **StatefulSet 建不出 Pod（`get pods` 是空的）**：用 `kubectl --context kind-hare -n hare describe statefulset hare-core` 查 events，常見是改動了安全設定而被 namespace 的 `PodSecurity` `restricted` 拒絕。
- **`ImagePullBackOff` / `ErrImagePull`**：映像沒有載入到 kind 節點；改用 `make k8s-up`（會自動執行 `kind load docker-image`）。
- **`make k8s-forward` 說 port 已被占用**：7437 正被本機 `hare-core` 或 Compose 使用；改用別的本機 port：

  ```bash
  K8S_PORT=7438 make k8s-forward
  uv run hare chat --port 7438 --workspace /workspace
  ```

## 在 AKS 上執行

叢集、平台元件和 hare-core 由 Terraform 與 Argo CD 建立（[設計](design/cloud-native-phase4.md)）。**`make cloud-up` 之後就開始計費，直到 `make cloud-down`。**

### 前置條件

工具：`az`、`terraform`（1.12 以上）、`kubelogin`、`kubectl`、`helm`、`uv`，以及 `az login` 登入的訂閱，帳號要是它的 Owner（要能指派角色）。

這幾個檔案都不提交，缺少任何一個，`make cloud-up` 會在建立資源之前停下來：

| 檔案 | 內容 |
|---|---|
| `infra/bootstrap/terraform.tfvars` | 每月預算與警示信箱，從 `terraform.tfvars.example` 複製。預算用訂閱的計費幣別 |
| `infra/bootstrap/argocd-deploy-key` | Argo CD 讀 repo 的唯讀金鑰。缺少時 `make cloud-up` 會印出產生與登記的指令 |
| `infra/bootstrap/allowed-ips` | 可以連到 hare-core 的公開 IP，一行一個 IP 或 CIDR |
| `.env` 的 `NVIDIA_API_KEY` | LLM 金鑰，會上傳到 Key Vault |

`infra/bootstrap/terraform.tfstate` 也只在本機，不要刪：`make cloud-down` 需要它。

### 建立與連線

```bash
TOKEN_OUT=~/.hare/token make cloud-up
```

Terraform 會先列出要建立的東西，輸入 `yes` 才繼續。叢集約 6 分鐘建好，之後 Argo CD 約 5 分鐘把其他東西部署完。Key Vault 是新的，所以 token 也是新的；設了 `TOKEN_OUT` 就寫進檔案，不印在畫面上。

`make cloud-up` 不會改你的 `~/.kube/config`，**每次重建之後都要更新一次**：

```bash
make cloud-kubeconfig
```

確認全部部署完成（六個都是 `Synced`、`Healthy`），再驗收：

```bash
kubectl --context hare-aks -n argocd get applications
```

```bash
make cloud-smoke
```

連線不用 `--ca-file`，憑證是 Let's Encrypt 簽的。`--llm nim` 用真的模型，不加就是假的：

```bash
uv run hare chat --url wss://hare-ncnv7khy.eastasia.cloudapp.azure.com --token-file ~/.hare/token --llm nim --repo https://github.com/octocat/Hello-World.git
```

Argo CD 的畫面不對外，用 `make cloud-argocd` 開在 `https://localhost:8080`。只拿來看：在上面手動修改會被改回來，也不要按 Rollback。

### 暫停、銷毀與成本

| 狀態 | 每天約 | 怎麼做 |
|---|---|---|
| 執行中 | 3.58 美元 | |
| 節點停機（只適合隔夜） | 1.06 美元 | `az aks stop --resource-group rg-hare --name aks-hare`，恢復時把 `stop` 換成 `start` |
| 拆掉 | 0 | `make cloud-down` |

金額依 `eastasia` 的牌價和實際的資源清單計算（[設計](design/cloud-native-phase4.md)的 M25），不含流量。停機時 Load Balancer、公開 IP 和磁碟仍然計費。

**`make cloud-down` 會刪掉所有 session、記憶和 workspace**，Key Vault 也一起刪除。Terraform 會先列出要刪的東西並要求確認。結束時應該印出 `Only rg-hare-tfstate (Terraform state) is left.`；有殘留的資源會逐一列出，並以失敗結束。
留下的 `rg-hare-tfstate`（Terraform state 與一個不收費的身分）和 `NetworkWatcherRG` 是下次重建要用的，或 Azure 自動建立的。

再次 `make cloud-up` 不用改 Git，網域也不變。同一個網域每週最多簽 5 張相同的憑證，一週內重建超過 5 次會卡在憑證，`hare-core` 也不會部署。

### 連不上時

- **`no such host`，然後 `Cannot reach the cluster 'hare-aks'`**：kubeconfig 還指向上一個已經刪掉的叢集。執行 `make cloud-kubeconfig`。
- **HTTP 403**：你的公開 IP 不在清單裡，家用網路的 IP 會自己換。先執行一次 `hare ping`，再從 Envoy 的 log 找出那次連線的 IP：

  ```bash
  kubectl --context hare-aks -n envoy-gateway-system logs -l gateway.envoyproxy.io/owning-gateway-name=hare -c envoy --tail=200 | grep websockets/ | tail -1 | grep -o '"x-forwarded-for":"[^"]*"'
  ```

  把 `infra/bootstrap/allowed-ips` 換成這個 IP（舊的要移除，它可能已經分給別人），再執行 `make cloud-allow-ip`。
  log 裡其他的 IP 是網際網路上的掃描，不要加進清單。
- **HTTP 401**：`~/.hare/token` 是重建之前的。執行 `TOKEN_OUT=~/.hare/token make cloud-token` 換一個新的，會重啟一次 hare-core。
- **`make cloud-up` 最後說 `Envoy Gateway or the namespace hare is not in the cluster`**：等了 15 分鐘，前面的 sync wave 還沒完成，來源 IP 也還沒放行。用上面的 `get applications` 找出第一個不是 `Synced`／`Healthy` 的，再看原因：`kubectl --context hare-aks -n argocd describe application <名稱>`。解決之後執行 `make cloud-allow-ip`。

## AKS 上的秘密

token 雜湊與 LLM 金鑰放在 Azure Key Vault，由 External Secrets 同步成 Secret `hare-auth`、`hare-llm`（[ADR 0012](adr/0012-hare-core-on-the-public-internet.md)、[設計](design/cloud-native-phase4.md) 3.7）。
**不要用 `kubectl` 改這兩個 Secret**：下一次同步（最多 1 分鐘）就會被改回 Key Vault 的值。

| 指令 | 做什麼 |
|---|---|
| `make cloud-token` | 產生新的 token，寫進 `~/.hare/token`（蓋掉舊的，不印出來；用 `TOKEN_OUT=<檔案>` 換位置，`TOKEN_OUT=` 留空則只印一次），上傳雜湊、等它同步、重啟 hare-core。舊的 token 隨即失效，client 換上新 token 後用 `--resume` 接回。`TOKEN_NAME=<名字>` 替另一個人產生，寫進 `~/.hare/token-<名字>`，見[多個人使用](#多個人使用) |
| `make cloud-llm-key` | 上傳 `.env` 的 `NVIDIA_API_KEY`，同樣等它同步再重啟 |

兩者都需要 `az login` 和 `make cloud-kubeconfig`。`make cloud-up` 發現 Key Vault 缺少哪一個，就自動執行對應的指令；
`make cloud-down` 會連 Key Vault 一起刪掉，所以重建後 token 一定是新的，同樣寫進 `~/.hare/token`。
kind 的 token 若也存在這個檔案（`TOKEN_OUT=~/.hare/token make k8s-up`），會被蓋掉；要兩邊並用，就替其中一邊指定別的檔案。

- **`make cloud-up` 說 `deploy/ does not match infra/bootstrap`**：照它印出的值修改那兩個檔案、合併到 `main`，再執行一次。第一次建立，或 `infra/bootstrap` 重建過才會發生。
- **一直印 `Waiting for access to the Key Vault`**：剛指派的角色要幾分鐘才生效，最多等 5 分鐘。
- **`Secret ... does not have the new value after 2 minutes`**：值已經在 Key Vault，但沒有同步進叢集，hare-core 也沒有重啟，還在用舊的值。看 External Secrets 的錯誤：

  ```bash
  kubectl --context hare-aks -n hare describe externalsecret hare-auth
  kubectl --context hare-aks describe clustersecretstore key-vault
  ```

## AKS 上的版本推進與回滾

`main` 上的 `deploy/envs/aks/hare-core.yaml` 就是線上的版本與設定，Argo CD 最多約 3 分鐘同步一次（[設計](design/cloud-native-phase4.md) 3.3）。

| 要做什麼 | 怎麼做 |
|---|---|
| 換設定 | 開 PR 改 `deploy/envs/aks/hare-core.yaml`，例如加上 `log: {level: DEBUG}`，合併 |
| 上新版本 | 改到映像輸入的 PR 合併後，Release workflow 會開（或更新）一個 `chore: deploy hare-core sha-... on AKS` 的 PR。確認它只改一行 digest，按 **Approve workflows to run**，檢查通過後合併 |
| 回滾 | revert 那個 PR 並合併。不要用 Argo CD UI 的 Rollback：它會關掉自動同步 |
| 關閉或重新打開沙箱 | 見[關閉沙箱](#關閉沙箱) |
| 驗收 | `make cloud-smoke`，約 2 分鐘。**會重啟一次線上的 hare-core**，連線中的 client 會斷線。也檢查沙箱的隔離，會同時用掉兩個沙箱；沙箱關閉時，這一項顯示 `SKIPPED` |

`make cloud-smoke` 只能在允許清單裡的機器上跑，token 讀 `~/.hare/token`（或 `TOKEN_FILE=<檔案>`）。它說 Pod 跑的不是 `main` 的 digest 時，多半是 Argo CD 還沒同步，等幾分鐘再試。

### 允許 Release 開 PR

只做一次。Release 用內建的 `GITHUB_TOKEN` 開 PR，不需要另外的金鑰，但 repo 預設不允許 Actions 開 PR。
到 Settings → Actions → General → Workflow permissions，勾選 Allow GitHub Actions to create and approve pull requests，或執行：

```bash
gh api -X PUT repos/SeafoamHare/hare_code/actions/permissions/workflow -f default_workflow_permissions=read -F can_approve_pull_request_reviews=true
```

上面那個預設權限維持 `read`：需要寫入的只有 `digest-pr` job，它自己在 `release.yml` 裡宣告。
這個設定也讓 Actions 能核准 PR，所以不要把「`main` 要求一次核准」當成擋住 workflow 的防線。

再執行一次 Release，確認它開出 PR，而且按下 Approve workflows to run 之後，必要檢查都有跑：

```bash
gh workflow run release.yml
```

- **`digest-pr` 失敗，說 `GitHub Actions is not permitted to create or approve pull requests`**：上面的設定沒有打開。映像已經推上去了，打開後重跑失敗的 job 就好。
- **PR 的必要檢查一直沒有開始**：還沒有人按 Approve workflows to run。PR 每次換成新的版本，都要再按一次。

## 沙箱

打開沙箱時，每個 session 的 `bash` 與檔案工具都在它自己的 Pod 裡執行（[ADR 0013](adr/0013-run-commands-in-a-sandbox-pod.md)、[設計](design/cloud-native-phase5.md)）。第一次用到才建立，約 3 秒；session 關閉，或閒置 15 分鐘後刪除。

AKS 已經打開。kind 預設關閉，要試用時：

```bash
HELM_ARGS="--set sandbox.enabled=true" make k8s-up
```

- 之後每次 `make k8s-up` 都要帶著它，否則沙箱會關閉。
- 只能用 `--repo` 開始 session，不接受 workspace 路徑。
- `hare` 叢集若在第 5 階段之前建立，要重建才有行程數上限。`make k8s-down` 會刪掉裡面所有的資料。

以下的指令以 AKS 為例，kind 把 `hare-aks` 換成 `kind-hare`。

### 查看與刪除沙箱

最後一欄是 session id。只聊天的 session 沒有沙箱，所以印出 `No resources found` 是正常的：

```bash
kubectl --context hare-aks -n hare get pods -l hare-code/session -L hare-code/session
```

沙箱失敗之後，它的 Pod 會立刻刪除，所以原因要看 hare-core 的 log：

```bash
kubectl --context hare-aks -n hare logs hare-core-0 | grep '"hare_code.sandbox.manager"'
```

平常不必手動清理。要強制結束一個沙箱時，直接刪掉它的 Pod：

```bash
kubectl --context hare-aks -n hare delete pod sandbox-s-1a2b3c4d-5e6f70
```

那個 session 的下一個呼叫會失敗，並說明 `its Pod was deleted`；再下一個呼叫就在新的沙箱執行。workspace 裡沒提交的修改還在，家目錄和 `/tmp` 的內容會消失。

### 調整沙箱的上限

AKS 開 PR 改 `deploy/envs/aks/hare-core.yaml`，kind 用 `HELM_ARGS`。兩者都會重啟一次 hare-core。

| 要調整什麼 | 設定 | 預設 |
|---|---|---|
| 同時幾個沙箱 | `sandbox.max` | 3 |
| 閒置幾分鐘後刪除 | `sandbox.idleMinutes` | 15 |
| 啟動最多等幾秒 | `sandbox.startTimeoutSeconds` | 60 |
| 每個沙箱的 CPU 與記憶體 | `sandbox.resources` | 保留 50m、256 MiB，最多 1 CPU、1 GiB |
| 家目錄與 `/tmp` 的大小 | `sandbox.storage` | 各 1 GiB |
| 每個 Pod 的行程數 | 節點的設定：AKS 是 `infra/aks/main.tf` 的 `pod_max_pid`，kind 是 `deploy/kind/cluster.yaml` 的 `podPidsLimit` | 1024 |

- **調高 `sandbox.max` 之前，先看節點剩多少 CPU。** 目前的 AKS 節點可分配 1900m，已經保留 1622m，每個沙箱再保留 50m，所以最多約 5 個：

  ```bash
  kubectl --context hare-aks describe nodes | grep -A 6 'Allocated resources'
  ```

- **改行程數上限會動到節點。** AKS 會換掉節點，約 9 分鐘，期間 hare-core 會重啟；kind 要重建叢集。

### 沙箱起不來時

`hare` 會印出 `! sandbox: ...` 或 `── sandbox stopped: ... ──`，模型的工具結果也有同樣的原因。指令不會退回 hare-core 裡執行。

| 訊息 | 原因 | 怎麼處理 |
|---|---|---|
| `no sandbox is free: all 3 are busy` | 每個沙箱都有指令在跑 | 等其他 session 的指令結束，或調高 `sandbox.max`。閒置的沙箱會自動讓出位置 |
| `did not start within 60s: Unschedulable: ...` | 節點的 CPU 或記憶體不夠 | 調低 `sandbox.max`，或換更大的節點 |
| `did not start within 60s: ImagePullBackOff` | 節點拉不到映像 | 沙箱和 hare-core 用同一個映像。kind 重跑 `make k8s-up`；AKS 確認 GHCR 上有這個 digest |
| `did not start within 60s: its runner does not listen yet` | 多半是網路規則沒有生效，沙箱因此不接受指令 | 見下方 |
| `the Kubernetes API refused (HTTP 403): ...` | 被配額、PodSecurity 或權限擋下，後面寫了是哪一個 | 沙箱的配額是 `sandbox.max` 的兩倍；其他兩種多半是 chart 改壞了 |
| `it ran out of memory` | 指令用超過記憶體上限 | 再送一次指令就會換新的沙箱。常發生時調高 `sandbox.resources` |
| `Evicted: ...` | 家目錄或 `/tmp` 寫超過上限，或節點記憶體不足 | 同上，家目錄與 `/tmp` 的上限是 `sandbox.storage` |

網路規則沒有生效時，確認這三條都在：`hare-core`、`hare-core-default-deny`、`hare-core-sandbox`。

```bash
kubectl --context hare-aks -n hare get networkpolicy
```

都在的話，檢查 `sandbox.networkProbe`：它要是只有網路規則才擋得住的位址。AKS 用 IMDS（`169.254.169.254:80`），不能用 K8s API，因為沙箱在 AKS 上一直連得到它。

### 關閉沙箱

**關閉之後，模型的指令會回到 hare-core 的 Pod 裡執行，讀得到 LLM 金鑰和其他 session 的檔案。** 只在沙箱本身出問題時這樣做，修好就重新打開。

開 PR 把 `deploy/envs/aks/hare-core.yaml` 的 `sandbox.enabled` 改成 `false` 並合併；改回 `true` 就重新打開。兩者都會重啟一次 hare-core。合併後約 3 分鐘，確認它有回來：

```bash
kubectl --context hare-aks -n hare get pods
```

**Pod 沒有回來時**，不要只看 Argo CD：它可能仍然顯示 `Synced`，健康狀態停在 `Progressing`。先比對 StatefulSet 指定的 ServiceAccount 是否存在：

```bash
kubectl --context hare-aks -n hare get statefulset hare-core -o jsonpath='{.spec.template.spec.serviceAccountName}{"\n"}'
```

```bash
kubectl --context hare-aks -n hare get serviceaccount
```

第一個指令印出的名稱不在第二個的清單裡，就是 [Issue 44](https://github.com/SeafoamHare/hare_code/issues/44) 的問題：

- 看 `deploy/charts/hare-core/templates/statefulset.yaml`，沙箱關閉時要有 `serviceAccountName: default`。不見了就加回去，合併後 Argo CD 會讓 hare-core 恢復。
- 退路是重新打開沙箱，chart 就會重新建立那個 ServiceAccount。這條路還沒有在停擺的狀態下測過。
- 不要單獨 revert [PR 43](https://github.com/SeafoamHare/hare_code/pull/43)：那一行就是它加的，沙箱關閉時會再次停擺。

## 從遠端連線

`hare-core` 對外只開 WebSocket，而且要 token（[ADR 0008](adr/0008-websocket-and-token-auth.md)）；沒有驗證的 TCP 仍然只聽 `127.0.0.1`。
先在本機試，再看 K8s 上怎麼經 Gateway 連。

### 本機試用

產生 token，`hare-core` 只拿到它的雜湊：

```bash
uv run python -c "from hare_code.core.auth import new_token, hash_token; t = new_token(); print(t); print(hash_token(t), 'default', file=open('tokens', 'a'))" > ~/.hare/token
chmod 600 ~/.hare/token
```

啟動 `hare-core`，再從 client 連過去：

```bash
HARE_WS_HOST=127.0.0.1 HARE_TOKENS_FILE=tokens uv run hare-core
```

```bash
uv run hare ping --url ws://127.0.0.1:7438 --token-file ~/.hare/token
```

- 雜湊後面的 `default` 是名字，也就是 session 的擁有者（見[多個人使用](#多個人使用)）。
- 輪替：把新 token 的雜湊加到檔案，用同一個名字；重啟、換掉 client 的 token，再刪掉舊的雜湊、重啟。名字相同，所以原來的 session 都接得回來。
- log 記名字和 `principal`（雜湊的前 8 碼，用它對照是哪一把 token）：`connection opened: ws 127.0.0.1:52144 as default (3b1f09ac)`。trace 只記 `principal`。
- `ws://` 只准連 loopback；連其他機器一定要 `wss://`（`--ca-file` 指定自簽的 CA）。

### 遠端連線能做的事

經 WebSocket 能做的事比 TCP 少（[ADR 0010](adr/0010-remote-connections-have-a-permission-cap.md)），和連線的位址、token 無關，只看是哪一個監聽器接的：

- 不能指定 workspace 路徑，要用 `--repo`（`hare-core` 要設 `HARE_CLONE_DIR`，見[從 git repo 開始](#從-git-repo-開始)）：

  ```bash
  uv run hare chat --url ws://127.0.0.1:7438 --token-file ~/.hare/token --repo https://github.com/octocat/Hello-World.git
  ```

  沒給 `--repo` 時 `hare chat` 會送出目前的目錄，得到 `hare: --workspace: over WebSocket hare-core picks the workspace: give repo, not a path`。
- `bash`、寫檔（`write_file`、`edit_file`）最多是 `HARE_REMOTE_BASH_MAX`、`HARE_REMOTE_WRITE_MAX`（預設 `ask`）：`--bash allow` 得到 `hare: --bash allow: over WebSocket bash may be ask at most (hare-core's HARE_REMOTE_BASH_MAX)`。
  `hare-core` 的 `HARE_BASH=allow` 對遠端的 session 也只算 `ask`。要讓遠端不經核准執行指令，只能由伺服器調高上限，這是刻意的。
- `--resume` 只接得回 workspace 是 `hare-core` clone 的 session；在本機用路徑建立的 session 要經 TCP 接（`cannot resume ...: resume this one over TCP`）。接回時記下的 `allow` 一樣降為上限。

### 多個人使用

每個 session 屬於建立它的 token 的名字（[ADR 0014](adr/0014-sessions-have-an-owner.md)）。帶 token 的連線只看得到、也只能操作自己名字的 session，核准也一樣；記憶各自一份。
別人的 session 一律當作不存在。本機 TCP 不受限制，看得到全部，留給管理使用。

替另一個人產生 token（名字只能用小寫英數和 `.`、`_`、`-`，最長 63 字）：

```bash
TOKEN_NAME=amy TOKEN_OUT=~/.hare/token-amy make k8s-token
```

```bash
TOKEN_NAME=amy make cloud-token
```

- 只換掉這個名字的 token，其他人的不變；hare-core 會重啟，所有人的連線都會斷一次。
- 要停用某個人的 token：替他的名字再產生一次，不把新的交給他。
- **沒有設定沙箱（`HARE_SANDBOX=off`）時，不要給互相不信任的人用。** 所有 session 的指令都在同一個 Pod 裡，讀得到彼此的檔案。

從沒有名字的版本升級時：

1. **先升級 hare-core，再產生 token。** 舊版讀不懂名字，會拒絕啟動。要退回舊版時，先把雜湊檔裡的名字拿掉。
2. 沒有名字的舊 token 仍然可用，名字是它的 `principal`。執行一次不帶 `TOKEN_NAME` 的 `make k8s-token`（或 `cloud-token`），就換成 `default`，沒有名字的舊 token 同時失效。在升級之後、換 token 之前建立的 session 屬於那個 `principal`，換了之後要經 TCP 接。
3. 升級之前建立的 session 沒有記錄擁有者，只能經 TCP 恢復（`make k8s-forward`，再用 `hare chat --port`）。
4. 以前存的記憶不會自動搬。要給 `default` 繼續用，把 `global/`、`projects/` 移到 `owners/default/` 底下。

### 從 K8s 連線

`make k8s-up` 會在叢集裡架好入口：Envoy Gateway 在節點的 443 終止 TLS（憑證由 cert-manager 用叢集自己的 CA 簽給 `hare.local`），
再把連線轉給 Pod 的 WebSocket（7438）。kind 把節點的 443 對應到主機的 `127.0.0.1:8443`。設計見[第 3 階段計畫](design/cloud-native-phase3.md) 3.5。

第 3 階段之前建立的 `hare` 叢集沒有這個 port 對應，port 對應只在建立叢集時設定，所以要重建一次。
`make k8s-down` 會連 PVC（session、記憶、workspace）一起刪掉，要留的先用 `kubectl cp` 複製出來。

```bash
TOKEN_OUT=~/.hare/token make k8s-up        # 第一次會產生 token，寫進這個檔案（mode 600），不印出來
make k8s-ca                                 # 寫出 hare-ca.crt
echo '127.0.0.1 hare.local' | sudo tee -a /etc/hosts
```

不設 `TOKEN_OUT` 時 token 直接印在輸出裡，只印這一次，自己存起來（例如 `~/.hare/token`，`chmod 600`）。
`hare-core` 只拿到 token 的雜湊，存在 Secret `hare-auth`；這個 Secret 不歸 Helm 管，`helm get values`、`helm get manifest` 裡都沒有它。

連線（`--token-file` 也可以換成 `export HARE_TOKEN=...`）：

```bash
uv run hare chat --url wss://hare.local:8443 --ca-file hare-ca.crt --token-file ~/.hare/token \
    --repo https://github.com/octocat/Hello-World.git
uv run hare chat --url wss://hare.local:8443 --ca-file hare-ca.crt --token-file ~/.hare/token --resume <session id>
uv run hare tui --url wss://hare.local:8443 --ca-file hare-ca.crt --token-file ~/.hare/token \
    --repo https://github.com/octocat/Hello-World.git
```

- 經 WebSocket 一定要 `--repo`：每個新 session 由 `hare-core` clone 到 `/workspace/<session id>/repo`。
- Pod 重啟後連線會斷，`hare` 不會自動重連；Pod Ready 之後用 `--resume` 接回，clone 和沒提交的修改都還在。
- 連不上時先分清楚卡在哪一層：`hare.local` 解析不到是 `/etc/hosts`；`certificate verify failed` 是沒給 `--ca-file`，
  或 `hare-ca.crt` 不是這個叢集的（重建叢集後 CA 會換，要再執行一次 `make k8s-ca`）；HTTP 401 是 token（見[故障排查](#-refused-the-connection-http-401-it-needs-a-token-或-it-does-not-know-this-token)）。
  Gateway 本身的狀態：`kubectl --context kind-hare -n gateway get gateway,certificate`，兩者都要是 `Programmed`／`Ready`。

#### 輪替 token

`make k8s-token` 產生新的 token、取代 Secret 裡同一個名字的雜湊、重啟 Pod。舊的 token 立刻失效，連著的 client 會斷線，換上新 token 後用 `--resume` 接回。

需要新舊並存一陣子（例如有好幾台機器要換）時，把新的雜湊加在舊的後面（一行一個，用同一個名字，這裡是 `default`），重啟，等每個 client 都換好，再執行一次 `make k8s-token` 或刪掉舊的那一行：

```bash
uv run python -c "from hare_code.core.auth import new_token, hash_token; t = new_token(); print(t); print(hash_token(t), 'default', file=open('new.hash', 'w'))" > ~/.hare/token.new
chmod 600 ~/.hare/token.new
kubectl --context kind-hare -n hare get secret hare-auth -o jsonpath='{.data.tokens}' | base64 -d > tokens
cat new.hash >> tokens
kubectl --context kind-hare -n hare create secret generic hare-auth --from-file=tokens=tokens --dry-run=client -o yaml \
    | kubectl --context kind-hare -n hare apply -f -
kubectl --context kind-hare -n hare rollout restart statefulset/hare-core
rm tokens new.hash
```

`hare-core` 的 log 記名字和 `principal`（雜湊的前 8 碼），用後者看還有誰在用舊的 token。

#### 讓區網的其他機器連進來

預設只開在主機的 `127.0.0.1:8443`。要讓區網連進來，把 `deploy/kind/cluster.yaml` 的 `listenAddress` 改成 `0.0.0.0`（或這台機器的區網 IP），
然後重建叢集（`make k8s-down`、`make k8s-up`，PVC 會刪掉）。另一台機器：

- `/etc/hosts` 加上 `<這台機器的區網 IP> hare.local`；
- 拿到 `hare-ca.crt` 和 token（用安全的方式傳，token 不要貼在聊天室）；
- `hare chat --url wss://hare.local:8443 --ca-file hare-ca.crt ...`，和本機相同。

這代表區網上任何人都能試著連進來，擋住他們的只有 token：NetworkPolicy 管不到，因為連線都經過 Envoy。
持有 token 的人可以在 Pod 裡要求執行指令（每次仍要核准，除非伺服器調高 `remote.bashMax`）。只在信任的網路這樣做，不要在公共 Wi-Fi 上開。

#### 清理 workspace

`hare-core` 不會自動清理：session 關閉後 clone 還留著，`--resume` 才接得回來。所有 session 共用這個磁碟，打開沙箱也一樣，所以一個 session 寫滿時，其他人也寫不進去。看用了多少（AKS 把 `kind-hare` 換成 `hare-aks`）：

```bash
kubectl --context kind-hare -n hare exec hare-core-0 -- df -h /workspace
kubectl --context kind-hare -n hare exec hare-core-0 -- sh -c 'du -sh /workspace/*'
```

刪掉不要的 session 的 clone（目錄名稱就是 session id）。刪了之後那個 session 不能再 `--resume`，記錄檔還在，可以用 `hare replay` 看：

```bash
kubectl --context kind-hare -n hare exec hare-core-0 -- rm -rf /workspace/s-1a2b3c4d
```

PVC 滿了時，新的 clone 會失敗，`hare` 印出 `hare: --repo: hare-core's disk is full: ...`，不會留下一半的 repo。

## 故障排查

先確認 agent 有沒有在聽：

```bash
lsof -nP -iTCP:7437 -sTCP:LISTEN
```

再繞過 CLI，直接送一行看看：

```bash
printf '{"jsonrpc":"2.0","id":1,"method":"core.ping"}\n' | nc -w 1 127.0.0.1 7437
```

有回一行 `{"jsonrpc":"2.0","id":1,"result":...}`，代表 agent 正常，問題在 client 這一端。
錯誤碼的意義見 [Wire Protocol](WIRE_PROTOCOL.md#錯誤碼)。

### `... refused the connection (HTTP 401): it needs a token` 或 `it does not know this token`

`hare-core` 設了 `HARE_TOKENS_FILE`，但這次沒帶 token，或帶的 token 的雜湊不在檔案裡。

- 沒帶：`export HARE_TOKEN=...`，或 `--token-file <檔案>`（檔案裡只放 token 一行）。
- 帶錯：用下面的方法確認雜湊是否在 `hare-core` 的 `HARE_TOKENS_FILE` 裡；改了檔案要重啟 `hare-core`。
- `hare-core` 的 log 會有一行 `refused a WebSocket handshake from ...: unknown token`，不會記 token 本身。

### `... refused the connection (HTTP 403): this machine's IP address may not be on its allow list`

在 AKS 上，這是 Gateway 擋下的：你的對外 IP 不在允許清單裡，請求沒有到 `hare-core`。把 IP 加進 `infra/bootstrap/allowed-ips`，再執行 `make cloud-allow-ip`。

其他環境，或是用別的 client 時，403 可能來自 `hare-core`（log 會有 `refused a WebSocket handshake`）：握手帶了 `Origin` 而不在 `HARE_WS_ORIGINS` 上。`hare` 本身不送 `Origin`，所以這通常是瀏覽器或經過會加 `Origin` 的代理；確實需要時把那個 origin 加進 `HARE_WS_ORIGINS`。

### `hare: ping failed: cannot trust the agent at wss://...: certificate verify failed ...`

`hare-core` 前面那層（Gateway）的憑證不是系統或 `certifi` 信任的 CA 簽的；設了 `SSL_CERT_FILE` 或 `SSL_CERT_DIR` 時，只看它們指定的 CA。kind 上是叢集自己的自簽 CA：用 `--ca-file <CA 憑證>` 指定。沒有跳過驗證的選項。

### `hare: ping failed: cannot reach the agent at 127.0.0.1:7437 (is hare-core running?)`

連線被拒絕，那個位址沒有東西在聽。

- 還沒啟動：`uv run hare-core`。
- 兩邊的 port 不一樣：檢查 `HARE_PORT`、`.env`、`--port`。兩個指令是在不同目錄執行的話，可能各自讀到不同的 `.env`。

### `hare: cannot reach the agent at 127.0.0.1:7437 (is hare-core running?); or chat without it: hare chat --local`

`hare chat` 預設要連到 `hare-core`。原因同上；不想啟動 `hare-core` 的話，改用 `hare chat --local`。

### `hare: --llm nim needs an API key: set NVIDIA_API_KEY where hare-core runs`

金鑰由 `hare-core` 讀，`hare` 這邊的環境變數和 `.env` 不會送過去。把 `NVIDIA_API_KEY` 設在
`hare-core` 的環境變數，或放進啟動 `hare-core` 的目錄找得到的 `.env`，再重新啟動 `hare-core`。

### `hare: lost the connection to hare-core: ...`

對話途中 `hare-core` 斷線了（結束碼 1），通常是它被停掉或當掉：看它的 stderr 或 `hare-core.log`。
那個 session 隨著 `hare-core` 一起消失，記錄檔停在斷線前；重新啟動 `hare-core` 後再開一次 `hare chat`。

### `hare: hare-core refused the turn: turn N is still running`

session 是共用的，另一個 client（例如 `hare tui`）正在這個 session 裡跑一輪。對話沒有結束，等那一輪跑完再送一次。

### `hare: another client closed this session in hare-core`

別的 client 關掉了這個 session（例如在 `hare tui` 用 `/close`），結束碼 1。重新執行 `hare chat` 會開一個新的。

### `hare: session s-... is open in hare-core: watch it with hare tui (/watch)`

`--resume` 的 session 還開著，可能是另一個 `hare chat`，或 `hare tui` 建立的。開著的 session 不用接，直接用 `hare tui` 的 `/watch` 看、在裡面對話。
`--local` 時對應的訊息是 `... is in use by another hare process`：另一個 `hare` 行程正在寫這個記錄檔。

### `hare: every session in ... is in use by another hare process`

`hare chat --local --resume` 沒給檔案，而 `HARE_SESSION_DIR` 裡每個記錄檔都有別的 `hare` 行程正在寫（`hare-core` 或另一個 `hare chat --local`），結束碼 2。關掉那些 session 再試，或用 `hare tui` 的 `/watch` 看 `hare-core` 裡開著的 session。

### `hare: cannot resume ...: the session file was recorded before sessions could be resumed`

記錄檔沒有 `session.started`（第一筆紀錄），不知道當時的 workspace 和工具，所以不能接著聊。用 `hare replay` 看內容。

### `── compaction failed: ...; going on without it ──`

摘要較早對話的那次模型呼叫失敗了（[context 快滿時](#context-快滿時)），對話沒有變，這一輪繼續。後面接的是原因：
`LLMError: HTTP 503 ...` 是供應商忙，下一次呼叫前會再試；`the LLM wrote no summary` 是模型回了空白；
`the summary came out no smaller (~a -> ~b tokens)` 是摘要比被換掉的對話還長，不會再自動摘要
（多半是 `HARE_CONTEXT_TOKENS` 太小，或被摘要的對話很短）。
連續兩次之後不再自動摘要，`hare tui` 的 `/compact` 成功一次就恢復。一直失敗而 context 又滿了，這一輪會被供應商拒絕：
用 `/new` 開新的 session，把要延續的事寫在第一句話裡。

### log 有 `this turn alone nearly fills the context; nothing earlier to summarize`

這一輪自己就快把 context 填滿了（例如一次讀了好幾個大檔），前面沒有可以摘要的對話，只能把這一輪較舊的工具結果清得更多
（只留最新 2 個）。還是太大時，供應商會拒絕，這一輪失敗。請模型一次讀少一點（指定行數、先用 `list_dir` 看），
或把工作拆成幾輪。

### `── not compacted: the earlier turns are N% of each call, too little to summarize; ... ──`

context 快滿了，但能摘要的對話太少，摘要只會讓它更大，所以沒做（[context 快滿時](#context-快滿時)）。每個 session 只印一次。
後面說 system prompt 和工具說明佔多少：

- 結尾有 `is the context (N tokens) the model's?`：只是 system prompt 和工具說明就超過可用空間的 80%，
  `HARE_CONTEXT_TOKENS` 設得太小。把它設成模型真正的 context 大小（預設 `128000`）。
- 沒有那句：佔滿的是最近兩輪的原文，例如剛讀了很大的檔案。這一輪結束後對話往前走，就又可以摘要；
  需要時用 `hare tui` 的 `/compact`。

### 每次呼叫模型前都印 `── cleared ...`

`HARE_CONTEXT_TOKENS` 設得太小，或每一輪都讀很大的檔案。前者把它設成模型真正的 context 大小（預設 `128000`）。

### `hare: Cannot compact: nothing to compact yet: the last turn is always kept`

`/compact` 只摘要最後一輪之前的對話，這個 session 還不到兩輪。設了 `HARE_CONTEXT_TOKENS=0`（不壓縮）的 `hare-core`
回的是 `Cannot compact: compaction is off (HARE_CONTEXT_TOKENS=0)`。

### `hare tui` 的 `/sessions` 裡有沒人在用的 session

建立它的 client 沒有機會清理就結束了：被 `kill -9`、當掉，或當時 `hare-core` 沒有回應。24 小時沒人用，`hare-core` 就會自動關閉它
（[規則](#沒人用的-session)）。不想等的話，在 `hare tui` 裡 `/watch` 它，再 `/close`；記錄檔不受影響。

### session 自己不見了，`hare-core.log` 有 `closing a session nobody uses`

它超過 `HARE_SESSION_IDLE_HOURS` 沒人用，被自動關閉了。內容用 `hare replay` 看記錄檔。想留久一點就調大這個設定，
或設成 0 不自動關閉，再重新啟動 `hare-core`。

### `hare: turn.start: the message is too long to send (...)`

一句話編碼後超過單行上限 1 MiB（`MAX_LINE_BYTES`），所以沒有送出，對話繼續。把內容存成檔案，讓 agent 用 `read_file` 讀。

### `hare-core` 印出 `cannot start: hare-core 0.0.1 is already running on 127.0.0.1:7437 (up 3m 12s) ...`

已經有一個 `hare-core` 在那個位址上，而且有回 ping。結束碼 1。

- 直接用正在跑的那一個就好。
- 要換掉它：用上面的 `lsof` 找出 PID（它啟動時的 `listening` 那一行也有），`kill <pid>`，等它印出 `stopped` 再重新啟動。
- 要兩個同時跑：換一個 port，client 那邊也要一起改：`HARE_PORT=7438`。

### `hare-core` 印出 `cannot start: 127.0.0.1:7437 is already in use by another program ...`

port 被別的程式占用，而且它不回 `core.ping`。訊息裡附了查詢指令：

```bash
lsof -nP -iTCP:7437 -sTCP:LISTEN
```

結束那個程式，或者讓 `hare-core` 和 client 一起換 port。

### `hare-core` 印出 `cannot open the trace in ...`

`HARE_TRACE_DIR` 或 `--trace-dir` 的目錄無法建立，結束碼 2。改成可以寫的目錄，或者設成空字串關掉 trace。

### `! mcp: github not started: command not found: npx`

`command` 在 `PATH` 裡找不到。透過 `hare-core` 時，找的是 `hare-core` 的 `PATH`，不是你終端機的。
改成絕對路徑（`which npx` 查得到），或從有這個 `PATH` 的 shell 啟動 `hare-core`。

### `! mcp: github not started: did not answer initialize within 30s`

server 啟動了，但 30 秒內沒回應。`npx`、`uvx` 第一次執行要先下載套件，常常超過 30 秒：先在終端機自己跑一次同樣的指令，
等它下載完再重啟。還是不行就看 `HARE_LOG_DIR` 的 `mcp-github.log`，那裡有 server 自己印的錯誤。

### `! mcp: github not started: exited (code 1)`

server 啟動後馬上結束了，原因多半在 `mcp-github.log`，常見的是少了金鑰或參數不對。

### `! mcp: github not started: env GITHUB_PERSONAL_ACCESS_TOKEN uses ${GITHUB_TOKEN}, which is not set`

`env` 裡用到的環境變數沒有設定。透過 `hare-core` 時，要設在 `hare-core` 的環境（或它讀的 `.env`）裡，然後重啟它。

### `hare: invalid config: HARE_MCP_CONFIG=~/.hare/mcp.toml: servers.github: unknown keys ['comand']`

設定檔寫錯了，訊息會指出是哪個 server、哪個鍵（`hare-core` 印成 `hare-core: invalid config: ...`）。
設定檔有錯時 `hare-core` 和 `hare chat --local` 都不會啟動，結束碼是 2。可用的鍵見 [MCP](#mcp)。

### 模型收到 `MCP server github is not running: it stopped 4 times, and hare starts it again at most 3 times`

server 一再結束，hare 不再重新啟動它。看 `mcp-github.log` 找原因，修好後重啟 `hare-core`（或重開 `hare chat --local`）。

### 模型收到 `MCP server github exited (code 1) during the call. It may have partly completed: ...`

server 在呼叫進行中結束了，hare 不知道它做了多少，所以讓模型先確認再決定要不要重做。
下一次呼叫時 hare 會再啟動它。設了 `idempotent = true` 的工具，訊息會改成重做是安全的。

### `hare-core: cannot open the log file in ...`

`HARE_LOG_DIR` 無法建立或沒有寫入權限，結束碼 2。改成可以寫的目錄，或者設成空字串，只寫 stderr。

### `hare: invalid config: HARE_PORT='abc': Input should be a valid integer, ...`

環境變數有值但不能用，結束碼 2。訊息會指出是哪個變數、值是什麼。

- 先看真正的環境：`env | grep HARE_`。
- 再看 `.env`：從目前目錄往上找。真正的環境變數優先，所以只改 `.env` 可能沒有效果。

### `hare: ping failed: core.ping: no reply within 5.0s`

連上了，但時限內沒收到回應。

- 那個 port 上跑的可能不是 `hare-core`。用 `lsof` 看行程名稱。
- agent 卡住了：看它的 stderr log。
- 機器很慢的話，可以先用 `--timeout 30` 確認是不是單純太慢。

### `hare: ping failed: core.ping: reply is not a JSON-RPC response`

收到的那一行不是 JSON-RPC 回應。那個 port 上幾乎可以確定是別的服務。

### `hare: ping failed: core.ping: result does not match PongResult`

回應是合法的 JSON-RPC，但 `result` 的形狀跟這個 client 預期的不同，通常是 client 和 agent 的版本不同。
兩邊都在同一個專案裡執行 `uv sync`，然後重新啟動 `hare-core`。

### `hare: hare-core has no session s-... to resume`

`hare-core` 的 `HARE_SESSION_DIR` 裡沒有這個 session，或者它不是你的：帶 token 的連線只找得到自己名字的 session（[多個人使用](#多個人使用)），別人的也是這個訊息。

- 沒有記錄擁有者的 session 只能經 TCP 恢復：加上擁有者之前的版本建立的，或是經 TCP 建立的。
- 查它屬於誰，看 session 檔第一行 `session.started` 的 `owner`。
- 換過 token 的名字：session 跟著名字走，不跟著 token。用原來的名字再產生一個 token 就接得回來。

### `hare: warning: agent is X, this client is Y`

ping 成功了，只是版本不同。目前不會擋下來，但協議一改就會變成上面那個錯誤。處理方式相同。

### `hare: ping failed: core.ping: agent closed the connection`

agent 沒有回應就斷線了。

- 用別的工具（例如 `nc`）送出超過 1 MiB（`MAX_LINE_BYTES`）的一行：agent 已經無法判斷訊息在哪裡結束，只能斷線。`hare` 自己送出前會先檢查。
- agent 當掉或被結束了：看它的 stderr。

### `turn failed: MaxStepsExceededError: no final answer after N LLM calls`

模型在一輪裡呼叫了 N 次 LLM，還沒給出最後的回答。常見原因是工作本身步驟多：任務清單也要花步數，
每個 `task_create`、`task_update` 都是一次工具呼叫，模型沒有在同一則回覆裡一次送出好幾個的話，每個就是一步。
例如 5 個任務，建立 5 步、開始和完成各 5 步，光是規劃就用掉 15 步，20 步的預設很快就用完。

- 對話可以直接繼續：送一則「繼續」，模型會接著做，任務清單也還在。
- 經常遇到就調高：這次用 `--max-steps 60`；要改預設就設 `HARE_MAX_STEPS`，透過 `hare-core` 時要設在 `hare-core` 那邊，改完重啟它。
- 同一個錯誤一直重複的話，不會走到這裡：第 3 次就以 `RepeatedToolFailureError` 結束，見下一節。

### `turn failed: RepeatedToolFailureError: ...`

例如 `task_update failed 3 times in this turn with the same error: #2 cannot be started: it is blocked by #1 (pending)`。
模型在同一個 turn 裡，第 3 次碰到同一個工具回傳一模一樣的錯誤，所以 turn 提早結束，不必等到步數上限（`HARE_MAX_STEPS`，預設 20）。
冒號後面就是那個錯誤，它會說明卡在哪裡。

對話可以直接繼續：下一則訊息會接在同一份 history 後面，計數也會重新開始。
可以在下一則訊息告訴模型怎麼解決，例如「先完成 #1」。如果是任務清單本身的問題，見下一節。

### 模型收到 `cannot read ...` 或 `the task files ... break the rules`

任務目錄裡的檔案被改壞了，通常是手動編輯造成的。錯誤訊息會寫出是哪個檔案、哪一條規則。修正方式：

- `cannot read <檔>: ...`：修好那個 JSON，或刪掉那個檔。
- `<檔> holds task #1, not #5`：檔名必須和內容的 `id` 相同。
- `unexpected file in the task list: <檔>`：任務目錄只能放 `<id>.json`，把其他檔案移走（以 `.` 開頭的檔案會被略過）。
- `break the rules: ...`：照訊息修正 `blocked_by` 或 `status`。

不想修的話，把整個 session 目錄移走，模型會從空的清單重新開始。

### `bash was not run: no one can approve commands: hare chat reads from a pipe, ...`

`hare chat` 的輸入是管線或檔案，沒有終端機可以問，而 `bash` 是 `ask` 模式。
要讓指令不問就執行，加上 `--bash allow`；不想讓模型執行指令，用 `--bash off`。

### `write_file was not run: no one can approve writes: hare chat reads from a pipe, ...`

（`edit_file` 也是同一段。）和上面相同，只是對象是寫檔：要讓它不問就寫，加上 `--write allow`；不想讓模型寫檔，用 `--write off`。

### `memory_write was not run: no one can approve memory writes: hare chat reads from a pipe, ...`

`hare chat` 的輸入來自管道，沒有人能核准，所以這個 session 的記憶寫入一律被拒絕，模型會改成告訴你它想記什麼。
要核准，在終端機直接執行 `hare chat` 或用 `hare tui`。想讓專案的筆記不問就寫，在[規則檔](#規則檔)加
`allow = ["memory_write(project/**)"]`；全域的筆記（`global/`）會被之後每個專案讀到，建議保持一次一次核准，
不要放行 `memory_write(global/**)`，見[模型的記憶](#模型的記憶)。

### 模型收到 `... changed while waiting for approval; nothing was written`

等你核准的期間，那個檔案被改過了（你自己的編輯器、另一個指令），所以模型核准時給你看的 diff 已經不是真正會發生的改動。
沒有寫入任何東西；模型會重新讀檔再寫，你會再被問一次。

### 模型收到 `the executor stopped after 30 steps without an answer. It may have changed files or run commands: ...`

子 agent 用完了角色的步數（planner、reviewer 15 步，executor 30 步）還沒有答案。executor 和 reviewer 可能已經改了檔案或跑了指令，
所以訊息要模型先檢查再派下一個。步數是角色固定的，不受 `--max-steps` 影響；常遇到的話，表示交給它的工作太大，請模型拆小一點。

### 模型收到 `this session cannot keep subagents running in the background; run the reviewer in the foreground.`

`hare chat --local` 不能在背景跑子 agent（見[子 agent](#子-agent)）。模型會改用前景；要用背景，透過 `hare-core` 對話。

### 模型收到 `4 background agents are already running (1, 2, 3, 4); wait for one with agent_result first.`

一個 agent 同時最多 4 個背景子 agent。模型等其中一個結束（`agent_result` 加上 `wait: true`）再派下一個。

### 畫面上 `[1 reviewer] lost: the process ended before this subagent did`

`hare-core` 在這個子 agent 跑完之前停掉了（當機或被 `kill`），恢復 session 時補上這一行。
它做到一半的事沒有結果；模型之後用 `agent_result` 問它，會被告知要重新派。

### 模型收到 `not run: your reply hit the output token limit`

模型的回覆超過 `HARE_NIM_MAX_TOKENS`，被截斷了，裡面的工具呼叫可能不完整，所以一個都沒執行；
畫面上會有 `! reply cut off at max_tokens; its tool calls were not run`。最常見的是一次寫很大的檔案。
模型通常會改成先 `create` 一段、再 `append` 剩下的；常常發生就調高 `HARE_NIM_MAX_TOKENS`。

### 模型收到 `the arguments of X are not a JSON object (cut off?)`

模型給的工具參數不是合法的 JSON。通常也是被截斷，只是 API 沒有說；處理方式同上。

### 啟動時印 `! skills: X not loaded: ...`

那個 skill 沒讀進來，其他 skill 不受影響，session 照常開始。`:` 後面說了原因，常見的是 `description is missing`、名稱和資料夾名稱不一樣、
說明超過 200 字或寫成多行、`---` 區塊沒有在 4 KiB 內結束。改好檔案，下一個 session 就會讀到。

### `bash was not run: no one approved it within 10m`

透過 `hare-core` 的 session 在等核准，但 `HARE_APPROVAL_TIMEOUT` 秒內沒有任何 client 回答，例如 `hare chat`
被斷線後沒人在看。`hare tui` 的狀態列和 `/sessions` 裡，`waiting` 的 session 就是在等核准。

### 模型收到 `... was not run: denied by rule ...`

你的規則檔或內建規則擋下了這個呼叫，括號裡就是哪一條。不是 bug：模型被告知不要換個方式做。
真的需要，就改規則檔（內建的 `.env`、`.git/` 規則不能改，讓模型用 `bash` 並經過你核准）。

### `hare: invalid config: HARE_RULES=...: allow[1]: 'bash(git diff *': missing ")"`

規則檔寫錯了，`hare chat --local` 和 `hare-core` 都不會啟動。訊息指出是 `allow` 或 `deny` 的第幾條（從 0 開始）、錯在哪裡；
只認 `allow` 和 `deny` 兩個字串陣列。

### `bash needs approval, and no one can approve it in this session`

只會出現在自己組裝 agent 的程式碼裡：工具需要核准，但 `ToolContext` 沒有給 `approver`。

### `bash-guard.log` 裡有 `killed process groups ...`

`hare-core`（或 `hare chat --local`）在指令還在跑的時候突然結束了（`kill -9`、當掉），看守行程替它停掉了那些指令。
指令本身可能只做了一半，例如寫到一半的檔案。看同一個時間的 `hare-core.log` 最後幾行，找出它為什麼結束。

### log 有 `cannot read .../HARE.md: ...; the session starts without it`

指示檔讀不了，這個 session 沒有它。訊息說明原因：`not UTF-8 text` 要把檔案存成 UTF-8；`not a regular file` 表示那是目錄；
`it links outside the workspace`、`denied by rule read_file(...)` 是刻意不讀，見[指示檔](#指示檔)。

## `make verify` 失敗

各步驟依序執行，遇到第一個失敗就停下來。

| 失敗的步驟 | 原因與處理 |
|---|---|
| `uv sync --locked` | `uv.lock` 跟 `pyproject.toml` 對不上。執行 `uv lock`，然後連同 `uv.lock` 一起 commit。 |
| `ruff check` / `ruff format --check` | 執行 `make fmt`。剩下修不掉的照訊息手動改。 |
| `mypy` | 型別錯誤。strict 模式，`src`、`tests`、`scripts` 全都會檢查。 |
| `pytest tests/unit` / `tests/integration` | 看失敗的測試。改了協議模型時，wire format 測試通常會先抓到。 |
| `pytest tests/e2e` | 真的啟動 `hare-core` 和 `hare` 子行程。子行程不會繼承你 shell 裡的 `HARE_*` 變數，也不會讀 repo 的 `.env`（`tests/e2e/conftest.py` 的 `isolated_env`），所以失敗不會是你本機設定造成的；看 stderr 裡的訊息。 |
| `gen_protocol_doc.py --check` | 協議模型改了，但 `docs/WIRE_PROTOCOL.md` 沒有更新。印出的 diff 就是差異。執行 `make docs`，然後連同模型一起 commit。 |

新增 JSON-RPC 方法時，要在 `protocol/commands.py` 的 `METHODS` 登記。
沒有登記的話，`tests/unit/core/test_app.py` 會失敗，因為這個方法也不會出現在 `WIRE_PROTOCOL.md` 裡。
