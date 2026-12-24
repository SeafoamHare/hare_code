# 雲原生改造計畫：把 hare-core 變成可以部署的服務

狀態：第 1 階段（[PR 16](https://github.com/SeafoamHare/hare_code/pull/16)）與第 2 階段（[PR 18](https://github.com/SeafoamHare/hare_code/pull/18)）皆已合併至 `main`，並已設定 `main` 的九個 branch protection 必要檢查；第 3 階段（[PR 19](https://github.com/SeafoamHare/hare_code/pull/19)）也已合併；第 4 階段（[計畫](cloud-native-phase4.md)，AKS）已完成並在 AKS 上驗收（2026-12-23）；第 5 階段（[計畫](cloud-native-phase5.md)，bash 沙箱）也已完成並在 AKS 上驗收（2026-12-24）。下一步是第 6 階段（可觀測與擴展），還沒有計畫。目的：求職作品集。重點不在用了多少工具，而在每一步都能說清楚「為什麼需要」。

## 0. 定位：作品集要講的故事

> hare 是一個會執行指令的 AI coding agent。把它從「自己電腦上的常駐行程」變成「雲上的多人服務」，
> 每一步都碰到真實的問題：沒有驗證的 TCP、綁在本機路徑的 workspace、沒有沙箱的 bash、存在記憶體裡的 session。

這比「CRUD 加上 K8s」有說服力，因為每個雲原生元件都對應一個 hare 本來就有的需求，不是硬湊的。

## 1. 現況架構

```text
  hare chat / hare tui  ──TCP, NDJSON JSON-RPC 2.0──▶  hare-core（單一 asyncio 行程，127.0.0.1:7437）
  （送出 workspace = client 的 cwd）                     │
                                                         ├─ SessionRegistry：session 全在記憶體裡
                                                         │    └─ AgentRunner ─▶ LLM（Echo / NVIDIA NIM, httpx）
                                                         ├─ 工具：read_file / write_file / bash / tasks / memory / skills / agent
                                                         │    └─ bash：新的 process group，BashGuard 守護行程收尾
                                                         ├─ MCP server：stdio 子行程
                                                         └─ 本機檔案：~/.hare/{sessions,tasks,memory,skills,logs}、trace
```

已經做對、上雲直接受益的地方：

| 已有 | 位置 | 上雲時的意義 |
|---|---|---|
| 設定全走環境變數（含 `.env`，優先序清楚） | `config.py`、RUNBOOK | 12-factor 的 config 已到位，K8s ConfigMap/Secret 直接對得上 |
| log 可輸出到 stderr、可選 JSON 格式 | `logs.py`、`HARE_LOG_FORMAT=json` | 容器裡關掉檔案 log 即可被收集 |
| SIGTERM 優雅關機（關 session、等進行中請求 5 秒） | `core/app.py` | 對得上 Pod 的終止流程 |
| bash 的 process group 一定收乾淨，環境變數白名單 | `agent/tools/shell.py` | 金鑰不會不小心傳給指令（刻意去讀仍然拿得到，見 [ADR 0006](../adr/0006-run-hare-core-in-a-container.md)）；容器化後只差 PID 1 收殭屍 |
| 完整測試分層（unit / integration / e2e）與 `make verify` | `Makefile` | CI 只要呼叫它 |
| ADR 與設計文件 | `docs/adr`、`docs/design` | 作品集最有價值的部分，延續下去 |

## 2. 上雲的阻礙

| # | 現況 | 到了雲上會怎樣 | 處理階段 |
|---|---|---|---|
| B1 | **沒有 CI**：`.github/` 只有 PR 範本，測試只在 macOS 跑過 | 沒人能證明映像是好的；Linux 上可能有沒發現的差異 | 1 |
| B2 | **沒有容器映像** | 無法部署 | 1 |
| B3 | **PID 1 不收殭屍**：bash 指令用 `start_new_session`，指令裡背景化（`&`、`disown`）的孫行程會被過繼給 PID 1，hare-core 當 PID 1 時不會 `wait` 它們 | 容器裡殭屍行程累積；`stop_group` 會把殭屍當成還活著，留下背景行程的指令結束時都白等 2 秒（已於 5.3 smoke 負向對照實證：拿掉 `tini` 時耗時 2017ms 且 `/proc` 殘留 `(sleep) Z`；加上 `tini` 後 34ms、0 殭屍） | 1（`tini`） |
| B4 | **沒有驗證**（ADR 0002 自己寫明），只能綁 `127.0.0.1` | 綁 `0.0.0.0` 等於把能跑 bash 的服務公開 | 1 先只對 localhost 開 port；3 補 token 驗證 |
| B5 | **傳輸是裸 TCP**，不是 HTTP | Ingress 和多數雲端負載平衡器看不懂；健康檢查只能用 TCP 或 exec | 2 用 exec probe；3 加 WebSocket |
| B6 | **workspace 是 client 機器上的路徑**（`Path.cwd()`），hare-core 要在自己的檔案系統找到它 | client 和 hare-core 不在同一台機器時，workspace 根本不存在 | 1 用 `--workspace` 指向掛載的目錄；3 改成由 hare-core 從 git clone |
| B7 | **狀態在本機磁碟**（`~/.hare/...`）和記憶體 | Pod 重啟就消失；無法多副本 | 2 用 PVC；6 外部化 |
| B8 | **session 和訂閱都在單一行程的記憶體裡** | 不能水平擴展，換 Pod 連線就斷 | 2 先誠實地單副本；6 再拆 |
| B9 | **bash 跑在 hare-core 同一個環境**（design/bash.md：「這不是沙箱」） | 多人共用時，一個 session 的指令能動到別人的檔案和服務本身 | 5 每個 session 一個 sandbox Pod |
| B10 | 沒有 HTTP 健康檢查端點 | — | 不必改碼：既有的 `core.ping` 與 `hare ping` 的結束碼可以直接當 exec probe |

## 3. 終點架構（第 6 階段後）

```text
  client ──WSS + token──▶ Gateway ──▶ hare-gateway（多副本，無狀態）
                                          │  session 路由
                                          ▼
                                   hare-core worker（StatefulSet / 依 session 分配）
                                     │            │                │
                                     ▼            ▼                ▼
                               Postgres      物件儲存          sandbox Pod（每個 session 一個）
                            （session、事件） （workspace 快照）   bash / write_file 在這裡跑，
                                                                NetworkPolicy、資源上限、逾時回收
  可觀測性：OpenTelemetry ─▶ Prometheus / Grafana / Tempo / Loki
  交付：GitHub Actions ─▶ GHCR ─▶ Argo CD（GitOps）─▶ Terraform 建的託管 K8s
```

## 4. 階段路線圖

每個階段都要能單獨展示，做完就合併。做到第 3 階段就能放進履歷，之後是加分。

| 階段 | 目標 | 主要產出 | 驗收 | 面試能講的點 |
|---|---|---|---|---|
| **1. 容器化與 CI** | 一個指令就能在容器裡跑起 hare-core，每個 PR 自動驗證 | CI workflow、Dockerfile、compose、smoke 測試、ADR 0006 | PR 上 CI 綠燈；`make up` 後 `hare ping` 回 pong | 服務能執行 bash 卻沒有驗證，安全邊界畫在哪裡；多階段建置、非 root、為什麼金鑰不能進映像 |
| **2. 本機 K8s**（[計畫](cloud-native-phase2.md)） | 在 kind 上跑單副本 hare-core | Helm chart、StatefulSet + PVC、Secret、exec probe、resources | `kubectl rollout restart` 後舊 session 能 `--resume` | 為什麼是 StatefulSet 不是 Deployment、liveness 和 readiness 的差別、terminationGracePeriod 對齊 |
| **3. 能從遠端安全使用**（[計畫](cloud-native-phase3.md)） | 不同機器的 client 能連上 | WebSocket 傳輸（同一套 JSON-RPC 行）、token 驗證、TLS、workspace 由 hare-core 從 git clone | 從另一台機器 `hare chat` 連 `wss://...` 完成一輪 | 修訂 ADR 0002 的理由、驗證放在哪一層 |
| **4. GitOps 與上雲**（[計畫](cloud-native-phase4.md)） | 合併到 main 就自動部署 | 映像推 GHCR、Trivy 掃描、Argo CD、Terraform 建託管 K8s、一鍵 destroy | 改一行設定，從 PR 到上線不用手動 `kubectl` | 回滾怎麼做、Terraform state 怎麼管、成本控制 |
| **5. bash 沙箱（作品集的亮點）**（[計畫](cloud-native-phase5.md)） | 每個 session 的指令跑在自己的 Pod，session 只有擁有者能操作 | sandbox Pod 範本、NetworkPolicy、非 root、資源上限、逾時回收、session 擁有者、兩份 ADR | 兩個 session 互相看不到檔案；fork bomb 不影響別人 | 怎麼隔離不可信的指令、為什麼一個 session 一個 Pod、啟動延遲和隔離強度怎麼取捨；多租戶隔離延續既有的「兩個 run 互不干擾」e2e 測試 |
| **6. 可觀測與擴展** | 看得見、撐得住 | OTel trace（對應既有 `core/trace.py` 的時間線）、指標、SLO、session 外部化、HPA/KEDA、k6 壓測、故障演練與事後檢討 | 一輪對話從 client 到 LLM 的完整 trace；殺掉 Pod 後的行為符合預期 | SLO 怎麼訂、擴展依據什麼指標 |

## 5. 第一階段清單：容器化與 CI

原則：**不改架構**，只讓現在的 hare-core 能在容器裡正確、安全地跑，並且每個 PR 都被驗證。
建議在新分支做（例如 `feat/C1-container`），從 main 開出。

### 5.1 CI（先做，之後每一步都靠它）

做法：**`ci.yml` 負責拆階段，指令只寫在 `Makefile`。** 每個階段是一個獨立的 job，PR 頁面直接看得到是哪一個失敗，
一個失敗也不影響其他的跑完；本機用同一個 target（例如 `make test-e2e`）就能重現。

- [x] **`Makefile`**：把 `verify` 裡的指令搬到各自的 target，`verify` 改成先 `uv sync --locked` 再依序執行它們。
      各檢查 target 全部加上 `--frozen`（現有的 `lint`、`type` 沒有），避免執行檢查時改寫 `uv.lock`；安裝步驟用 `--locked` 確保 `pyproject.toml` 與 `uv.lock` 保持同步。

      | target | 內容 |
      |---|---|
      | `lint` | `ruff check` 和 `ruff format --check` |
      | `type` | `mypy` |
      | `test-unit` | `pytest tests/unit` |
      | `test-integration` | `pytest tests/integration` |
      | `test-e2e` | `pytest tests/e2e` |
      | `docs-check` | `gen_protocol_doc.py --check` |

      - 驗收：`make verify` 檢查的項目和拆開前一樣。
- [x] **`.github/workflows/ci.yml`**：在 PR 和推到 main 時執行，`ubuntu-latest`，用 `astral-sh/setup-uv` 裝 uv。
      用 matrix 把上面六個 target 各開成一個 job，每個 job 先 `uv sync --locked`（擋掉 lockfile 漂移），再 `make <target>`。
      - 設 `fail-fast: false`，否則一個 job 失敗，其他還在跑的會被取消。
      - 用多個 job，不用同一個 job 裡的多個 step：step 在 PR 頁面上只會合成一個檢查，而且預設前面失敗，後面就不跑。
        代價是每個 job 都要重新準備環境，靠 uv 的快取縮短。
      - `live_api` 的測試本來就預設跳過，不需要金鑰。
      - 驗收：開一個 PR，頁面上列出六個檢查，全部綠燈（已在 Linux 容器完整驗證 `make verify` 通過）。
        故意弄壞一個型別，只有 `type` 變紅，其他照樣跑完。
      - 風險：測試只在 macOS 跑過。Linux 上的 process group、訊號時序可能讓 bash 或 e2e 測試失敗；
        失敗時修測試或程式，不要跳過測試。這本身就是值得寫進 ADR 的發現。
- [x] uv 的快取與 Python 版本固定（`.python-version` 是 3.12），讓 CI 和本機一致。
- [x] 在 GitHub 的 branch protection 把六個檢查都設為 main 的必要條件（已連同第 1、2 階段共九個檢查一併設定）。
      檢查是用名稱對應的，之後 target 改名或新增，這裡也要跟著改。
- [x] README 頂端加 CI badge。

### 5.2 映像

- [x] **`.dockerignore`**（最先寫）：排除 `.env`、`.venv`、`.git`、`.claude`、`.mypy_cache`、`.ruff_cache`、
      `.pytest_cache`、`experiments`、`tests`。
      - 驗收：`docker run --rm --entrypoint ls <image> -a /app` 看不到 `.env`。`.env` 裡有真的金鑰，進了映像就等於外洩。
- [x] **`Dockerfile`，多階段**：
      - builder：與 runtime 同版的 `python:3.12-slim-bookworm` 加上固定版本的 `uv`，`uv sync --frozen --no-dev --no-editable`，只裝執行需要的套件。
        先複製 `pyproject.toml`、`uv.lock` 裝相依，再複製 `src/`，讓相依那層可以被快取。
      - runtime：`python:3.12-slim-bookworm`，只複製 `.venv`；另外裝 `bash`、`git`、`tini`（模型的 bash 工具需要前兩個）。
      - 非 root 使用者（固定 UID/GID `10001`），`HOME=/data` 指到可寫的目錄。
      - `ENTRYPOINT ["tini", "--", "hare-core"]`。`tini` 當 PID 1，負責回收 bash 指令留下的孤兒行程（B3）。
- [x] **容器內的預設值用 `ENV` 設定，不改程式碼**：
      `HARE_HOST=0.0.0.0`、`HARE_LOG_DIR=`（只寫 stderr）、`HARE_LOG_FORMAT=json`、
      `HARE_SESSION_DIR=/data/sessions`、`HARE_TASK_DIR=/data/tasks`、`HARE_MEMORY_DIR=/data/memory`。
- [x] **`HEALTHCHECK`** 用既有的 `hare ping --host 127.0.0.1 --timeout 1`：結束碼 0 就是健康，不需要新增 HTTP 端點（明確指定 `127.0.0.1` 避免連線到 `HARE_HOST=0.0.0.0`）。
- [x] 量測並記下映像大小（OCI 壓縮 82.8 MB，本機展開 370 MB，其中 runtime `.venv` 27 MiB）。

### 5.3 本機一鍵啟動

- [x] **`compose.yaml`**：
      - port 只對本機開：`"127.0.0.1:${HARE_PORT:-7437}:7437"`。hare-core 沒有驗證（B4），這一行就是目前的安全邊界，已在檔案裡註解說明。
      - 金鑰用 `env_file`（`path: .env`、`required: false`）在執行時帶入，不進映像；同時用 `environment` 鎖定容器內部拓撲設定（`HARE_HOST=0.0.0.0`、`HARE_PORT=7437`、`HARE_LOG_DIR=""`、`HARE_LOG_FORMAT=json`、`/data/*`），避免 `.env.example` 的本機預設值蓋掉容器設定。
      - volume：`hare-data:/data`（session、任務、記憶），`${HARE_WORKSPACE:-./}:/workspace`（要讓模型操作的專案）。
      - `stop_grace_period: 15s` 大於 `SHUTDOWN_GRACE_S`（5 秒），讓優雅關機有時間做完。
      - `read_only: true` 加 `tmpfs: /tmp:rw,nosuid,nodev,mode=1777,size=64m`，並加上 `cap_drop: [ALL]` 與 `security_opt: [no-new-privileges:true]`，只有 `/data`、`/workspace`、`/tmp` 可寫。
- [x] 確認 client 用 `hare chat --workspace /workspace` 能連上容器裡的 hare-core。
      workspace 是 hare-core 那邊的路徑（B6），這是目前的限制，已在 `docs/RUNBOOK.md` 的 `--workspace` 說明補上（完整說明見 RUNBOOK 的「在容器裡執行」）。
- [x] **`Makefile`** 加：`image`、`up`、`down`、`smoke`。
- [x] **smoke 測試**（`scripts/smoke.sh`）：
      `make up` → 確認 healthcheck `healthy` → `hare ping` → 用假 LLM 跑一輪 `hare chat`，讀 `/workspace/README.md`（並驗證 `/data/sessions` 可寫）
      → 檢查背景行程的回收 → `docker compose stop` 驗證容器 `ExitCode == 0` → `make down`。
      - 背景行程的回收：用 `hare chat --bash allow` 送 `$ sleep 30 >/dev/null 2>&1 & echo ok`（假 LLM 會照著呼叫 bash）。
        實測有 `tini` 時耗時 34ms（< 1 秒）且 `/proc/[0-9]*/stat` 0 個 `Z` 行程；拿掉 `tini` 時耗時 2017ms 且 `/proc` 出現 `(sleep) Z` 殭屍，smoke 檢查確實失敗。

### 5.4 CI 裡的映像

- [x] CI 加 `container` job（`needs: [check, hadolint]`）：用 `docker/setup-buildx-action@v4` + `docker/build-push-action@v7`（`cache-from/to: type=gha`、`load: true`）建出 `hare-core:local`，再以 `SMOKE_NO_BUILD=1 make smoke` 直接對同一顆已掃描的映像跑 smoke 測試，避免 Compose 重建兩次。
- [x] 用 `aquasecurity/trivy-action@v0.36.0` 掃映像（`scanners: vuln,secret`、`vuln-type: os,library`、`severity: CRITICAL`、`ignore-unfixed: true`、`exit-code: "1"`）；用獨立平行的 `hadolint` job（`hadolint/hadolint-action@v3.5.0` 搭配 `.hadolint.yaml` 設 `failure-threshold: warning`，保留 `apt-get` 與 `useradd` 的 layer cache 分層）檢查 `Dockerfile`。
      - GitHub branch protection 除 5.1 的六個檢查外，也需一併將 `hadolint` 與 `container` 設為必要條件。
- [x] 這一階段**先不推**映像到 registry（`push: false`，維持 `permissions: contents: read`；第 4 階段才推 GHCR），避免還沒準備好就公開。

### 5.5 小的程式修改（唯一要動到 `src/` 的地方）

- [x] `HARE_HOST` 不是 loopback 位址時，hare-core 啟動時印出 WARNING：「沒有驗證，任何連得到這個 port 的人都能執行指令」。
      - 驗收：unit test 檢查 `0.0.0.0` 會警告、`127.0.0.1` 不會。

### 5.6 文件

- [x] **[ADR 0006](../adr/0006-run-hare-core-in-a-container.md)：容器化**。重點是安全邊界：服務能執行 bash 卻沒有驗證，所以 port 只開給 localhost、不以 root 執行、
      金鑰不進映像，並寫明這樣擋得住什麼、擋不住什麼。另外記下 base image 的選擇，
      以及刻意延後的事（驗證、多副本、沙箱）。`tini` 是標準做法，一行帶過。
- [x] RUNBOOK 加「在容器裡執行」一節：`make up`、怎麼帶金鑰、workspace 的限制、資料在哪個 volume。
- [x] README 第一屏：一張架構圖（第 1 節的現況），加上 `make up` 三步就能跑起來，並連到這份計畫。

### 5.7 第一階段完成的定義

1. 開到 main 的 PR 會自動跑八個檢查（5.1 的六個，加上 5.4 的 `hadolint` 和 `container`），都通過。
2. 乾淨的機器只要有 Docker 和 uv：`cp .env.example .env && make up && uv run hare ping` 回 pong。
3. 映像裡沒有 `.env`、不以 root 執行、bash 指令不留殭屍。
4. ADR 0006、RUNBOOK、README 都更新。

預估工作量：每天 2 到 3 小時，大約一到兩週。CI 在 Linux 上第一次跑的結果是最大的不確定因素。

## 6. 刻意不做的事

- **不在第一階段改傳輸協定或加驗證**：那會動到 ADR 0002，留到第 3 階段，用一份新的 ADR 說明為什麼改。
- **不為了微服務而拆服務**：到第 6 階段之前，hare-core 都是一個行程。拆分的理由（session 外部化、沙箱）要先出現。
- **不先上雲**：第 1 到 3 階段都在本機的 Docker 和 kind 上做，雲端帳號只在第 4 階段 demo 時開，做完就 `terraform destroy`。

## 7. 待決定

- ~~第 4 階段的雲（GKE、EKS、AKS）：依目標職缺最常列的那一個決定。~~ 已決定：AKS，見[第 4 階段計畫](cloud-native-phase4.md)。
- ~~第 3 階段的 workspace：每個 session 從 git clone，還是上傳壓縮檔。~~ 已決定：git clone，見 [ADR 0009](../adr/0009-workspace-from-git.md)。
