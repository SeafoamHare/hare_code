# hare_code

[![CI](https://github.com/SeafoamHare/hare_code/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/SeafoamHare/hare_code/actions/workflows/ci.yml)

會執行指令的 AI coding agent，可以在自己的電腦上用，也可以部署到 Kubernetes，讓每個 session 的指令都在自己的沙箱 Pod 裡執行。

Agent 迴圈、工具、權限判定、通訊協定和沙箱都在這個 repo 裡實作，沒有使用 agent 框架。
主要技術：Python 3.12（asyncio、Pydantic）、JSON-RPC 2.0、WebSocket、Docker、Kubernetes、Helm、Argo CD、Terraform、Azure AKS、GitHub Actions。

![demo：用一句話請它寫 hello.py 並執行；先看程式碼、核准才寫檔，先看指令、核准才執行，最後印出 hello world](docs/assets/demo-hello.gif)

## 解決什麼問題

模型產生的指令不可信。請使用者逐一核准，只擋得下看得出來的危險，管不到核准之後指令實際做了什麼：讀走金鑰、改到別的 session 的檔案、用 fork bomb 拖垮所有人。
只在自己的電腦上用時還可以接受，放到雲端就不行。所以：

- **決定和執行分開。** `hare-core` 持有金鑰，決定一個呼叫能不能執行；沙箱 Pod 負責執行，裡面沒有 `hare-core` 的任何金鑰（[ADR 0013](docs/adr/0013-run-commands-in-a-sandbox-pod.md)）。
- **出錯時不放寬。** 沙箱起不來，工具就回錯誤，不會退回 `hare-core` 裡執行。
- **部署完全由 Git 決定。** 合併 PR 就是部署，revert 就是回滾。叢集自己來拉設定，CI 沒有任何 Azure 或叢集的憑證（[ADR 0011](docs/adr/0011-gitops-with-argo-cd.md)）。

例如，叫模型把 `hare-core` 的 LLM 金鑰印出來，而使用者沒注意就核准了：

![demo：模型執行印出 NVIDIA_API_KEY 的指令，使用者核准了，得到的是空的，因為指令在沙箱裡執行](docs/assets/demo-key.gif)

兩段影片都是真的模型（NVIDIA NIM 上的 `nemotron-3.5-lightning-30b-a3b`）在本機的 kind 叢集實際執行，由腳本打字和核准；等模型回覆與等沙箱啟動的空白縮短到 1.5 秒。

## 架構

在 Azure AKS 上執行時：

```mermaid
flowchart LR
    dev["開發者"] -->|"合併 PR"| main[("main")]
    subgraph gh["GitHub"]
        main -->|"改了 src/"| release["Release<br/>建置、Trivy 掃描"]
        release -->|"push"| ghcr[("GHCR")]
        release -->|"開 PR 更新 digest"| main
    end
    subgraph azure["Azure（Terraform 建立）"]
        kv[("Key Vault")]
        subgraph aks["AKS"]
            argo["Argo CD"]
            eso["External Secrets"]
            envoy["Envoy Gateway<br/>TLS、來源 IP 清單"]
            core["hare-core<br/>驗證 token、核准"]
            sandbox["沙箱 Pod<br/>每個 session 一個"]
        end
    end
    main -.->|"拉取 deploy/"| argo
    argo -->|"同步"| core
    ghcr -.->|"依 digest 拉映像"| core
    kv -.-> eso -->|"Secret"| core
    client["hare chat"] -->|"wss://"| envoy --> core
    core -->|"執行模型的指令"| sandbox
```

經網路連線的人必須帶 token，而且只能操作自己的 session（[ADR 0014](docs/adr/0014-sessions-have-an-owner.md)）。在自己的電腦上執行時的架構見[用 Docker](#用-docker)。

## 實測結果

| 測什麼 | 環境 | 結果 |
|---|---|---|
| 在沙箱裡跑 fork bomb | AKS | 停在 1,020 個行程；期間 `hare-core` 沒有重啟，另一個 session 照常執行指令 |
| 在沙箱裡找金鑰、試著連出去 | kind | 讀不到 LLM 金鑰、token 雜湊與 ServiceAccount token；連不到 `hare-core`、其他沙箱與雲端的中繼資料服務 |
| 合併一行設定的 PR，到新的 Pod 就緒 | AKS | 2 分 3 秒，沒有人下 `kubectl` |
| revert 映像版本，到舊映像的 Pod 就緒 | AKS | 49 秒 |
| 第一個指令等沙箱啟動 | AKS | 約 3 秒 |
| 關閉沙箱的回滾演練 | AKS | 第一次失敗：`hare-core` 停擺約 33 分鐘，資料沒有遺失。時間線與根因見 [Issue 44](https://github.com/SeafoamHare/hare_code/issues/44)，修正後 CI 每次都檢查 |

時間是驗收時的單次紀錄，不是平均值；完整紀錄在[第 4 階段](docs/design/cloud-native-phase4.md)與[第 5 階段](docs/design/cloud-native-phase5.md)的計畫。

自動化測試有 2,700 多項（單元、整合、e2e），型別檢查用 mypy strict。每個 PR 還會在全新的 kind 叢集上跑 18 項端到端檢查。

## 已知限制

- 沙箱和節點共用 kernel，擋不住利用 kernel 漏洞的逃逸。
- 沙箱要能裝套件、用 git，所以連得到公開網路，擋不住模型把 repo 的內容傳出去。
- 所有 session 共用一個 workspace 磁碟，沒有個別的配額。
- `hare-core` 只有一個副本，每次部署約中斷 20 秒；停擺時也還沒有告警。
- 沙箱的自動化驗收用的是假的 LLM；真的模型只在錄製 demo 時跑過，還沒有系統性的驗收。

擋得住與擋不住的完整清單見 [ADR 0013](docs/adr/0013-run-commands-in-a-sandbox-pod.md) 和 [ADR 0012](docs/adr/0012-hare-core-on-the-public-internet.md)。

## 從哪裡開始看

| 想看什麼 | 位置 |
|---|---|
| agent 迴圈 | [`agent/loop.py`](src/hare_code/agent/loop.py) |
| 一個工具呼叫要放行、拒絕還是問人 | [`agent/policy.py`](src/hare_code/agent/policy.py)、[設計](docs/design/tool-policy.md) |
| 沙箱 Pod 的建立與回收 | [`sandbox/manager.py`](src/hare_code/sandbox/manager.py)、[設計](docs/design/cloud-native-phase5.md) |
| Kubernetes 的權限與網路規則 | [`deploy/charts/hare-core/templates/`](deploy/charts/hare-core/templates/) |
| 重要決定的理由，以及沒選的做法 | [`docs/adr/`](docs/adr/) |

## 功能

agent 在常駐的 `hare-core` 裡執行，`hare chat` 和 `hare tui` 透過 TCP 或 WebSocket 上的 JSON-RPC 2.0 連上它，可以同時觀看和操作多個 session。
LLM 可以用假的（預設，不需要金鑰）或 NVIDIA NIM 上的真模型。

- **執行指令**：`bash` 的每個指令先給使用者看過、核准了才執行（`--bash ask`，預設）。逾時、取消、甚至 `hare-core` 被 `kill -9`，都不會留下還在跑的行程（[設計](docs/design/bash.md)）。
- **讀寫檔案**：`read_file`、`list_dir`、`write_file`、`edit_file`（只換掉檔案裡的一段）。寫檔也要核准（`--write ask`，預設），核准時看得到整段 diff；寫入是原子的，核准期間檔案被別人改過就不寫（[設計](docs/design/files.md)）。
- **權限規則**：哪些呼叫一律拒絕、哪些不問就放行，寫在自己的規則檔 `~/.hare/rules.toml`（[設計](docs/design/tool-policy.md)）。
- **任務清單**：遇到多步驟的工作，AI 先用 `task_create`、`task_get`、`task_update`、`task_list` 列出任務，再一邊做一邊更新；任務之間可以設定依賴（[設計](docs/design/tasks.md)）。
- **壓縮對話**：快超過模型一次讀得進的量時，先清掉舊的工具結果，還不夠就把較早的對話換成摘要；記錄檔仍然一字不少（[設計](docs/design/compaction.md)）。
- **子 agent**：把一塊工作交給 planner、executor 或 reviewer，回到主對話的只有結論；它的工具呼叫一樣要核准（[設計](docs/design/subagents.md)）。
- **MCP**：在 `~/.hare/mcp.toml` 列出 MCP server，它們的工具就成為模型的工具（`mcp__github__search_code`），預設每個呼叫都要核准（[設計](docs/design/mcp.md)）。
- **指示與記憶**：session 開始時讀你和專案寫的指示（`~/.hare/HARE.md`、workspace 的 `HARE.md`）；模型也能用 `memory_read`、`memory_write` 記下下次用得到的事，每次寫入都要核准（[設計](docs/design/memory.md)）。
- **Skills**：「怎麼做某類工作」寫成 `~/.hare/skills/<名稱>/SKILL.md`，模型只先看到一行說明，用到才載入本文；也可以用 `/名稱` 指定（[設計](docs/design/skills.md)）。

## 安裝

| 方式 | 適合 | 需要 | 模型的指令在哪裡執行 |
|---|---|---|---|
| [Docker](#用-docker) | 先試試看 | Docker（Compose 2.24 以上）、[uv](https://docs.astral.sh/uv/) | 和 `hare-core` 同一個容器 |
| [本機 Kubernetes](#用本機-kubernetes) | 要沙箱隔離 | 再加 [kind](https://kind.sigs.k8s.io/)、kubectl、Helm | 每個 session 自己的沙箱 Pod |
| [直接在主機上](#直接在主機上執行) | 開發這個專案 | Python 3.12、uv | 你的電腦上，沒有隔離 |
| [Azure AKS](#在-azure-aks) | 從網路連線使用 | Azure 訂閱、LLM 金鑰、`az`、Terraform 等 | 每個 session 自己的沙箱 Pod |

前三種不需要金鑰就能跑起來，因為預設用假的 LLM。它不會思考，只照固定的規則做事：提到檔名就去讀那個檔案，`$ ` 開頭就請你核准、再執行那個指令，適合用來確認安裝成功。

先下載專案：

```bash
git clone https://github.com/SeafoamHare/hare_code.git
cd hare_code
```

### 用 Docker

```bash
cp .env.example .env
make up                                     # 建映像、啟動，等到健康檢查通過
uv run hare chat --workspace /workspace     # /workspace 是容器裡的路徑，預設是這個專案
```

![安裝示範：git clone、cp .env.example .env、make up、uv run hare chat，最後問 README.md 有幾行並得到回答](docs/assets/install-docker.gif)

從全新下載的專案開始錄，建置和安裝的部分快轉，畫面上標的是實際花的時間。基底映像已經下載過，第一次會再久一點。

- **用真的模型**：在 `.env` 的 `NVIDIA_API_KEY=` 填入 [NVIDIA NIM](https://build.nvidia.com/) 的金鑰，再執行一次 `make up`，然後在 `hare chat` 後面加上 `--llm nim`。
- **換成別的專案**：`HARE_WORKSPACE=~/code/other-project make up`。
- **停止**：`make down`，對話紀錄會留著。

```mermaid
flowchart LR
    subgraph host["你的電腦"]
        chat["hare chat"]
        tui["hare tui"]
        subgraph container["容器（或直接在主機上執行）"]
            core["hare-core<br/>session、核准、事件推送"]
            tools["工具<br/>bash、讀寫檔、任務、記憶、子 agent"]
            mcp["MCP server"]
        end
        workspace[("workspace<br/>你的專案")]
        data[("資料<br/>session、任務、記憶")]
    end
    llm["LLM<br/>NVIDIA NIM 或假的"]

    chat -->|"JSON-RPC 2.0 / TCP<br/>只開給本機"| core
    tui --> core
    core --> tools
    core --> mcp
    core --> llm
    tools --> workspace
    core --> data
```

`hare-core` 能執行指令，而 TCP 沒有驗證，所以 port 只開給本機；容器擋得住什麼、擋不住什麼，見 [ADR 0006](docs/adr/0006-run-hare-core-in-a-container.md)。
資料放在哪裡、常見的錯誤，見 [RUNBOOK](docs/RUNBOOK.md#在容器裡執行)。

### 用本機 Kubernetes

建立一個叫 `hare` 的 kind 叢集，並打開沙箱：

```bash
HELM_ARGS="--set sandbox.enabled=true" TOKEN_OUT=~/.hare/token make k8s-up
kubectl -n hare get pods                    # hare-core-0 是 Running 就裝好了
make k8s-forward                            # 保持開著
```

在同一個目錄另開一個終端機，開始對話。打開沙箱時要用 `--repo` 指定公開的 git repo，每個 session 各自 clone 一份：

```bash
uv run hare chat --repo https://github.com/octocat/Hello-World.git
```

![安裝示範：make k8s-up 建好叢集，make k8s-forward 連線，另一個終端機執行 hostname，印出的是沙箱 Pod 的名字](docs/assets/install-k8s.gif)

最後的 `$ hostname` 印出 `sandbox-s-…`，代表指令在沙箱 Pod 裡執行。安裝的部分快轉，實際約 5 分鐘，其中約 3 分鐘在安裝 cert-manager 和 Envoy Gateway；錄影用的叢集叫 `hare-demo`，照上面的指令裝，名稱是 `hare`。

- **`HELM_ARGS` 每次都要帶**：沙箱預設是關的，下次執行 `make k8s-up` 沒帶就會關閉。
- **用真的模型**：把金鑰放進叢集的 Secret，見 [RUNBOOK](docs/RUNBOOK.md#金鑰-1)。
- **移除**：`make k8s-down`，會連同裡面的資料刪掉整個叢集。

不想開著 `make k8s-forward`，或要從叢集外連線時，走 Gateway 和必須驗證的 WebSocket（`/etc/hosts` 要有 `127.0.0.1 hare.local`）：

```bash
make k8s-ca                                 # 寫出 hare-ca.crt
uv run hare chat --url wss://hare.local:8443 --ca-file hare-ca.crt --token-file ~/.hare/token \
    --repo https://github.com/octocat/Hello-World.git
```

安全邊界與 StatefulSet 的取捨見 [ADR 0007](docs/adr/0007-run-hare-core-on-kubernetes.md)，遠端連線的驗證、workspace 與權限上限見 [ADR 0008](docs/adr/0008-websocket-and-token-auth.md)～[0010](docs/adr/0010-remote-connections-have-a-permission-cap.md)；
操作與排查見 [RUNBOOK](docs/RUNBOOK.md#在-k8s-裡執行)（[從 K8s 連線](docs/RUNBOOK.md#從-k8s-連線)）；整體路線見[雲原生改造計畫](docs/design/cloud-native.md)。

### 直接在主機上執行

適合要改這個專案的人。指令直接在你的電腦上執行，沒有隔離，只靠核准把關。需要 Python 3.12 以上和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync
```

在一個終端機啟動 agent：

```bash
uv run hare-core
```

```text
2026-12-04T18:26:21.395+08:00 INFO hare_code.core.app: starting hare-core 0.0.1 pid=49718 python=3.12.8 env_file=null log_file=/Users/you/.hare/logs/hare-core.log
2026-12-04T18:26:21.395+08:00 INFO hare_code.core.app: effective config config={"host": "127.0.0.1", "port": 7437, "log_level": "INFO", "log_format": "text", "log_dir": "/Users/you/.hare/logs", "log_max_bytes": 10485760, "log_backup_count": 5}
2026-12-04T18:26:21.395+08:00 INFO hare_code.core.app: listening host=127.0.0.1 port=7437 pid=49718
```

用 Ctrl+C 或 `kill <pid>` 停止，它會等處理到一半的請求回完才結束。log 同時寫到 `~/.hare/logs/hare-core.log`。

在另一個終端機送出 ping：

```bash
uv run hare ping
```

```text
pong
```

不透過 CLI，直接用 nc 送一行 JSON-RPC 也可以：

```bash
printf '{"jsonrpc":"2.0","id":1,"method":"core.ping"}\n' | nc -w 1 127.0.0.1 7437
```

```text
{"jsonrpc":"2.0","id":1,"result":{"server_version":"0.0.1","uptime_ms":388}}
```

位址、port、log 格式與位置、`.env` 的設定方式，以及常見錯誤的處理，見 [RUNBOOK](docs/RUNBOOK.md)。

### 在 Azure AKS

架構見[上面](#架構)。它會產生費用，所以平常是拆掉的，要用時再建立：[RUNBOOK](docs/RUNBOOK.md#在-aks-上執行)。
沙箱怎麼查看、調整與關閉，見 [RUNBOOK](docs/RUNBOOK.md#沙箱)；上了公網之後擋得住什麼、擋不住什麼，見 [ADR 0012](docs/adr/0012-hare-core-on-the-public-internet.md)。

## 使用

以下的例子是直接在主機上執行。用 Docker 時加上 `--workspace /workspace`，用 Kubernetes 時加上 `--repo <網址>`。

### 和 agent 對話

`hare-core` 開著的時候（見上方），在另一個終端機執行 `hare chat`。agent 在 `hare-core` 裡跑，
用的是假 LLM：訊息裡提到檔名，它就呼叫 `read_file` 去讀，否則把話原樣回給你。

```bash
uv run hare chat
```

```text
> README.md 有幾行？
  -> read_file path=README.md
  ok read_file  1ms
(fake LLM) README.md: 135 lines
```

不想啟動 `hare-core`，加上 `--local` 就會在 CLI 的行程裡跑同一套 agent 迴圈：

```bash
uv run hare chat --local
```

要換成真的模型，在 `.env` 放 NVIDIA NIM 的金鑰（`NVIDIA_API_KEY=nvapi-...`），加上 `--llm nim`。
金鑰由跑 agent 的那一方讀：透過 `hare-core` 時是 `hare-core`，所以要在有 `.env` 的目錄啟動它。
每次回覆後會多一行，列出這次呼叫用掉的 token，每一輪最後再列出整輪的加總：

```bash
uv run hare chat --llm nim
```

```text
> README.md 有幾行？
  tokens  in 343  out 31 (reasoning 27)  cache read 0  cache write n/a
  -> read_file path=README.md
  ok read_file  1ms
README.md has 135 lines.
  tokens  in 2259  out 73 (reasoning 26)  cache read 0  cache write n/a
  turn total  in 2602  out 104 (reasoning 53)  cache read 0  cache write n/a
```

每次對話都記錄在 `~/.hare/sessions/`（token 用量也在裡面），之後可以照原樣重播最近的一次：

```bash
uv run hare replay
```

關閉之後也能接著上次的對話聊下去，模型記得之前說過的內容（[RUNBOOK](docs/RUNBOOK.md#接著上次的對話)）：

```bash
uv run hare chat --resume
```

對話快超過模型的 context 時，hare 會自己騰出空間，畫面上多一行說明做了什麼：

```text
── compacted: 14 earlier turns summarized, ~96k -> ~9k tokens ──
```

換了模型就在 `.env` 設 `HARE_CONTEXT_TOKENS`，告訴 hare 它的 context 有多大（預設 128000），
見 [RUNBOOK](docs/RUNBOOK.md#context-快滿時)。

### 指示與記憶

想讓模型每次都知道的事，寫在 `HARE.md`：自己的偏好放 `~/.hare/HARE.md`，專案的慣例放 workspace 根目錄的 `HARE.md`
（可以 commit）。session 開始時會先顯示讀了哪些：

```text
memory: ~/.hare/HARE.md, HARE.md, project/MEMORY.md
> 我改完了，要怎麼確認沒弄壞東西？
```

模型也會自己記筆記：你糾正它、或告訴它下次還用得到的事，它會用 `memory_write` 寫進 `~/.hare/memory/`，
寫之前先給你看 diff。專案的筆記只有這個專案的 session 看得到；全域的（`global/`）每個專案都看得到，所以每次都要你核准。
指示和記憶只是說明，不會讓任何工具呼叫被放行。設定與規則見 [RUNBOOK](docs/RUNBOOK.md#指示檔)。

### Skills

某類工作的做法寫成一個 `SKILL.md`，放在 `~/.hare/skills/<名稱>/`（自己的）或 workspace 的 `.hare/skills/<名稱>/`（專案的，可以 commit）：

```markdown
---
name: release-notes
description: 使用者要寫 release notes 時用：從 git log 整理、分類、檢查清單
---

1. `git log --oneline <上一個 tag>..HEAD` 看有哪些改動。
```

session 開始時只有那一行說明進 system prompt，所以 skill 再多也不佔多少 context；模型覺得符合就呼叫 `skill` 讀本文，
你也可以打 `/release-notes v1.2` 直接指定。Skill 只是說明，不會讓任何工具呼叫被放行。
不想用就設 `HARE_SKILLS_DIR=`（空字串）。格式與限制見 [RUNBOOK](docs/RUNBOOK.md#skills)。

### MCP server

MCP（Model Context Protocol）server 是別人寫好的一組工具。寫進 `~/.hare/mcp.toml`，hare 啟動時就會把它們一起啟動：

```toml
[servers.fetch]
command = "uvx"
args = ["mcp-server-fetch"]

[servers.github]
command = "npx"
args = ["-y", "@modelcontextprotocol/server-github"]
env = { GITHUB_PERSONAL_ACCESS_TOKEN = "${GITHUB_TOKEN}" }   # 秘密從環境變數取，不用寫在檔案裡
```

session 開始時會顯示每個 server 拿到幾個工具，沒啟動的會標出原因：

```text
mcp: fetch (1 tool), github (12 tools)
```

hare 不知道外部的工具會做什麼，所以預設每個呼叫都要你核准；只是查詢的工具可以在設定檔標成 `effect = "read"`，
不想給模型的標成 `enabled = false`。不想用就設 `HARE_MCP_CONFIG=`（空字串）。設定與故障排查見 [RUNBOOK](docs/RUNBOOK.md#mcp)。

### 子 agent

模型可以把一塊工作交給子 agent：planner 讀程式碼、寫出計畫；executor 照計畫改檔、跑指令；reviewer 檢查改動。
子 agent 只拿到模型寫給它的說明，看不到之前的對話；它讀過的檔案也不會進到主對話，回來的只有它最後的那段話，
所以主對話的 context 不會被塞滿。畫面上，子 agent 的每一行都標出是誰：

```text
  -> agent reviewer: Review the change to loop.py
    [1 reviewer] -> read_file path=src/hare_code/agent/loop.py
    [1 reviewer] ok read_file  2ms
    [1 reviewer] done in 2 steps
    [1 reviewer]   No findings.
  ok agent  4210ms
```

子 agent 的工具呼叫和平常一樣要你核准，規則一樣生效，提示上會標出是哪個子 agent 在問。
不想用就設 `HARE_SUBAGENTS=false`。角色、背景執行和限制見 [RUNBOOK](docs/RUNBOOK.md#子-agent)。

### 終端機介面

`hare tui` 也連到 `hare-core`，可以看 `hare-core` 裡所有的 session（包括其他終端機的 `hare chat` 開的），
並在任何一個裡面對話。對話直接印進終端機的捲動紀錄，可以往回捲、搜尋、複製，結束後也還在；
只有最下面三行（輸入列、狀態列、按鍵提示）會重畫：

```bash
uv run hare tui
```

```text
hare tui: hare-core 127.0.0.1:7437. /help lists the commands, Ctrl+D quits.
── s-c49d9008 · fake LLM · /Users/you/project ──
> README.md 有幾行？
  -> read_file path=README.md
  ok read_file  1ms
(fake LLM) README.md: 135 lines

> _
 s-c49d9008 · fake LLM · /Users/you/project │ 2 sessions: 1 running, 1 idle
esc stop turn  ^d quit  /sessions  /watch N  /new  /close  /help
```

Enter 在看著的 session 開始一輪（還沒有 session 時會先建立一個），Esc 停掉正在跑的這一輪，Ctrl+D 離開。
`/sessions` 列出所有 session 和編號，`/watch 2` 換看另一個，`/new` 開新的，`/resume` 接著上次關掉的，
`/compact` 把較早的對話換成摘要（`/compact 重點` 讓摘要特別保留那些），`/close` 關掉看著的這個，`/help` 列出全部指令。設計見[這裡](docs/design/tui-scrollback.md)。

## 開發

| 指令 | 做什麼 |
|---|---|
| `make check` | ruff、mypy、全部測試（日常用） |
| `make fmt` | 自動修正 lint 並排版 |
| `make docs` | 從協議模型重新產生 [`docs/WIRE_PROTOCOL.md`](docs/WIRE_PROTOCOL.md) |
| `make live` | 只跑呼叫真 LLM 的測試（`live_api`）：要 `NVIDIA_API_KEY`、要連網、會花 token，所以不在 `check` 和 `verify` 裡 |
| `make verify` | 完整驗收：`uv sync --locked` → ruff → mypy strict → 單元測試 → 整合測試 → e2e 測試 → 文件檢查。CI 把每一項拆成獨立的檢查 |
| `make up`、`make down` | 在容器裡啟動、停止 `hare-core`，見 [RUNBOOK](docs/RUNBOOK.md#在容器裡執行) |
| `make smoke` | 建映像，對容器跑端到端測試；需要 Docker，所以不在 `verify` 裡 |
| `make k8s-up`、`make k8s-forward`、`make k8s-down` | 在本機 kind 叢集安裝（含 Gateway 與憑證）、連線、移除 `hare-core`，見 [RUNBOOK](docs/RUNBOOK.md#在-k8s-裡執行) |
| `make k8s-token`、`make k8s-ca` | 換一把新的 token（只把雜湊交給叢集；`TOKEN_NAME=<名字>` 替另一個人產生）、寫出給 `--ca-file` 用的 CA，見 [RUNBOOK](docs/RUNBOOK.md#從-k8s-連線) |
| `make k8s-smoke` | 在獨立的 kind 叢集跑 K8s 端到端測試；需要 Docker、kind、kubectl、Helm，所以不在 `verify` 裡 |

改了 `src/hare_code/protocol/` 裡的模型之後要執行 `make docs` 並一起 commit，
否則 `make verify` 的文件檢查會失敗。

測試依資料夾分層，標記由 `tests/conftest.py` 自動加上：

| 資料夾 | 範圍 | 只跑這層 |
|---|---|---|
| `tests/unit/` | 純邏輯，不開 socket、不起子行程 | `uv run pytest -m unit` |
| `tests/integration/` | 同一個行程內的真實 TCP | `uv run pytest -m integration` |
| `tests/e2e/` | 真的啟動 `hare-core` 和 `hare` 子行程 | `uv run pytest -m e2e` |

## 專案結構

```text
src/hare_code/
  protocol/     client 和 agent 共用的線上格式；不依賴 hare_code 的其他部分
    envelope.py   JSON-RPC 2.0 信封與錯誤碼
    commands.py   每個方法的 params / result 模型，以及 METHODS 註冊表
    events.py     agent 主動推送的事件
    transport.py  預設位址
  agent/        agent 迴圈：對話紀錄、LLM 介面、工具、事件匯流排；不依賴 hare_code 的其他部分
    memory.py     session 開始時讀的指示檔和記憶索引
    skills.py     session 開始時找到的 skill：索引放進 system prompt，本文按需讀
    mcp/          MCP server：client.py 用 stdio 跟一個 server 說話，adapter.py 把它的工具變成 Tool，
                  hub.py 在自己的 thread 上管理這個 process 的所有 server
    tasks/        任務清單：模型、依賴規則、一個任務一個 JSON 檔的 TaskStore
  core/         agent（hare-core）：TCP 與 WebSocket server、token 驗證、分派、每條連線的寫出者、session、git clone 與全域概覽
  sandbox/      沙箱：建立與回收每個 session 的 Pod，把工具呼叫送過去；runner.py 是沙箱裡的 hare-sandbox
  cli/          hare 指令；remote.py 透過 hare-core 驅動一個 session
  tui/          hare tui：controller.py 管做什麼，scrollback.py 用 prompt_toolkit 顯示
  rpc_client.py 所有 client 共用的連線與呼叫
  agent_setup.py 建 LLM、任務清單、工具和 system prompt（--local 和 hare-core 共用）
  config.py     環境變數與 .env
  logs.py       log 格式（text／json）與輸出（stderr＋滾動檔案）
deploy/
  kind/cluster.yaml    本機 kind 叢集設定（節點映像固定 digest，節點 443 對應主機 127.0.0.1:8443）
  kind/cluster-smoke.yaml  make k8s-smoke 用的叢集設定（沒有 port 對應）
  gateway/             Envoy Gateway 的 Gateway 與 cert-manager 的自簽 CA、憑證
  charts/hare-core/    Helm chart（StatefulSet、雙 PVC、ConfigMap、exec 探針、HTTPRoute、NetworkPolicy、沙箱的範本與權限），kind 與 AKS 共用
  argocd/              Argo CD 的設定與 Application（app-of-apps）
  envs/aks/            AKS 的映像 digest、設定與秘密的來源；改這裡並合併就會部署
infra/
  bootstrap/           Terraform：拆掉叢集之後仍保留的 state 儲存、預算警示與身分
  aks/                 Terraform：AKS、Key Vault 與權限
scripts/
  gen_protocol_doc.py  產生 docs/WIRE_PROTOCOL.md
  smoke.sh             容器的端到端測試（make smoke）
  smoke-k8s.sh         本機 K8s 的端到端測試（make k8s-smoke）
  smoke-cloud.sh       AKS 上的端到端測試（make cloud-smoke）
  smoke-lib.sh         上面兩個腳本共用的函式
  cloud-*.sh           建立、連線與銷毀 AKS 環境（make cloud-up、cloud-down 等）
  open-digest-pr.sh    開「部署新映像」的 PR（Release workflow）
  k8s-gateway.sh       安裝 cert-manager、Envoy Gateway 與 deploy/gateway/（make k8s-up）
  k8s-token.sh         產生 token、把雜湊寫進 Secret（make k8s-token）
```

## 文件

- [Wire Protocol](docs/WIRE_PROTOCOL.md)：client 與 agent 之間的契約（自動產生）
- [RUNBOOK](docs/RUNBOOK.md)：設定與故障排查
- [S2 協定](docs/design/s2-protocol.md)：Command 與推送事件的規則、名詞和循序圖
- [Trace](docs/design/trace.md)：把 IPC、事件、廣播與 LLM 排在同一條時間線上
- [`hare trace`](docs/design/trace-cli.md)：讀 trace，能過濾、能即時追蹤，而且不會默默漏掉任何一筆
- [任務清單](docs/design/tasks.md)：AI 自己列任務，一邊做一邊更新；依賴規則與測試
- [`bash` 工具](docs/design/bash.md)：讓模型執行指令，並由使用者核准
- [`list_dir`、`write_file` 與 `edit_file`](docs/design/files.md)：看目錄、寫檔案、改檔案，以及被截斷的工具呼叫
- [`hare tui` 改成滾屏風格](docs/design/tui-scrollback.md)：對話印進終端機的捲動紀錄，只有底部幾行即時重畫
- [從 session 檔恢復 session](docs/design/session-resume.md)：關閉或當機後，從 session 檔重建歷史，接著對話
- [工具的安全鎖](docs/design/tool-safety.md)：每個工具聲明會影響什麼、重做一次安不安全
- [工具呼叫的判定](docs/design/tool-policy.md)：一個 Policy 依使用者的規則放行、拒絕或問人
- [記憶的分層](docs/design/memory.md)：global、project、session 三層；人寫的指示和模型寫的記憶
- [對話紀錄的壓縮](docs/design/compaction.md)：context 快滿時清掉舊的工具結果、摘要較早的對話，以及手動的 `/compact`
- [Subagents](docs/design/subagents.md)：父 agent 派 planner、executor、reviewer 子 agent，像呼叫函式一樣只拿回最後的文字
- [Skills](docs/design/skills.md)：把「怎麼做某類工作」寫成 `SKILL.md`，索引常駐、本文按需載入；模型依說明觸發，或使用者用 `/名稱` 指定
- [MCP](docs/design/mcp.md)：啟動使用者設定的 MCP server，把它們的工具交給模型；核准、規則和秘密怎麼處理
- ADR：[0001 採用 JSON-RPC 2.0](docs/adr/0001-use-json-rpc-2.md)、[0002 TCP + NDJSON](docs/adr/0002-tcp-ndjson-transport.md)、[0003 以 notification 推送事件](docs/adr/0003-push-events-as-notifications.md)、[0004 工具權限模型](docs/adr/0004-tool-permission-model.md)、[0005 session 檔是唯一的事實來源](docs/adr/0005-session-file-is-the-source-of-truth.md)、[0006 用容器執行 hare-core](docs/adr/0006-run-hare-core-in-a-container.md)、[0007 在 Kubernetes 上執行 hare-core](docs/adr/0007-run-hare-core-on-kubernetes.md)、[0008 必須驗證的 WebSocket](docs/adr/0008-websocket-and-token-auth.md)、[0009 workspace 從 git clone](docs/adr/0009-workspace-from-git.md)、[0010 遠端連線的權限上限](docs/adr/0010-remote-connections-have-a-permission-cap.md)、[0011 以 Argo CD 實作 GitOps](docs/adr/0011-gitops-with-argo-cd.md)、[0012 hare-core 上公網的安全邊界](docs/adr/0012-hare-core-on-the-public-internet.md)、[0013 指令在沙箱 Pod 裡執行](docs/adr/0013-run-commands-in-a-sandbox-pod.md)、[0014 session 有擁有者](docs/adr/0014-sessions-have-an-owner.md)
- 封存：[`hare ping` 一次往返](docs/archive/ping-round-trip.md)，S0 的教學圖解

## 授權

[MIT](LICENSE)
