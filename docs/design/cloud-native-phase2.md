# 雲原生第 2 階段：在本機 K8s 上跑 hare-core

狀態：已合併至 `main`（[PR 18](https://github.com/SeafoamHare/hare_code/pull/18)），並已於 GitHub 設定 `main` 的九個 branch protection 必要檢查。總計畫與各階段的關係見[雲原生改造計畫](cloud-native.md)。

前提：第 1 階段的映像已經能以非 root、唯讀根檔案系統執行，`tini` 當 PID 1（[ADR 0006](../adr/0006-run-hare-core-in-a-container.md)）。
hare-core 沒有驗證，卻能執行 bash（[ADR 0002](../adr/0002-tcp-ndjson-transport.md)）。
session 檔是唯一的事實來源，關閉或當機後都能從它恢復（[ADR 0005](../adr/0005-session-file-is-the-source-of-truth.md)）。

## 0. 目標與範圍

**一個指令把單副本的 hare-core 裝進 kind；Pod 重啟後，舊的 session 用 `--resume` 接得下去。**

| 做 | 不做（留到哪個階段） |
|---|---|
| Helm chart：StatefulSet、PVC、Secret、探針、資源上限 | 驗證、TLS、Ingress、從別的機器連線（3） |
| 從自己的電腦用 `kubectl port-forward` 連線 | 每個 session 各自 clone 一個 repo（3） |
| 一個 Pod 共用一個 workspace | 推映像到 registry、雲端叢集（4） |
| 在 kind 上自動驗收，並放進 CI | 限制對外網路、每個 session 一個沙箱（5） |
| | 多副本、HPA（6） |

原則和第 1 階段相同：**不改架構，預期不動 `src/`**。真的要改時，先在這份文件寫下原因。

## 1. 動手前的實測

2026-12-18 用第 1 階段的映像 `hare-core:local`，在 Docker Desktop（Apple Silicon）上模擬 Pod 的條件：
空的 volume、唯讀根檔案系統、拿掉 capability、`HARE_HOST=127.0.0.1`。

| # | 測了什麼 | 結果 | 對設計的影響 |
|---|---|---|---|
| M1 | `/data` 屬於 root，沒有設群組權限 | hare-core 正常啟動，`hare ping` 回 pong，但建立 session 失敗：`Permission denied` | 要設 `fsGroup`；**只靠 ping 的探針看不出這個問題**（3.4） |
| M2 | `/data` 的群組是 10001，而且可寫（`fsGroup` 的效果） | 正常，`sessions/` 會自己建立 | 不需要用 initContainer 建目錄 |
| M3 | 直接把 volume 的根目錄當 git repo | git 拒絕：`dubious ownership`；放在子目錄就正常 | repo 放 `/workspace/repo`（3.3） |
| M4 | 停掉容器、換新容器、掛同一個 volume，再 `--resume` | 正常停止和 `SIGKILL` 之後都接得回同一個 session | 驗收標準不改程式就做得到 |
| M5 | 正在跑忽略 SIGTERM 的指令時停止容器 | 2.2 秒結束，結束碼 0，turn 記成 `cancelled` | 30 秒的寬限時間足夠（3.5） |
| M6 | `hare ping` 的耗時（含 `docker exec`） | CPU 上限 1：約 1 秒；0.5：1.4 秒；0.25：4 到 6 秒；0.1：17 到 19 秒 | 探針預設的 1 秒逾時不夠（3.4） |
| M7 | 記憶體 | 閒置時 32 MiB；每次 `hare ping` 另外用約 44 MB（在主機上量的） | 上限要留給探針和 bash 指令（3.6） |
| M8 | 只聽 `127.0.0.1` 時從別的容器連線 | 連不到；同一個 network namespace 裡連得到 | 支持 3.1 的做法，但 `port-forward` 要在 kind 上再確認 |
| M9 | `HARE_PORT=tcp://10.96.0.12:7437`（同 namespace 有名為 `hare` 的 Service 時，K8s 會注入這種值） | hare-core 以結束碼 2 停止 | 關掉這種注入（3.2） |

**還沒驗證、而且會改變設計的是**：`kubectl port-forward` 能不能連到只聽 `127.0.0.1` 的 hare-core。所以它是第一步（5.1）。

## 2. 架構

```text
  你的電腦                             kind 叢集，namespace: hare
  hare chat / hare tui
       │ 127.0.0.1:7437                StatefulSet hare-core（replicas: 1）
       ▼                                 ├─ initContainer：有設定才 clone 一個公開的 repo
  kubectl port-forward                   └─ hare-core：聽 Pod 裡的 127.0.0.1:7437
       │                                      ├─ /data       ◀─ PVC data（session、任務、記憶）
       ▼                                      ├─ /workspace  ◀─ PVC workspace
  K8s API server ──────────────────────▶      ├─ /etc/hare   ◀─ ConfigMap，唯讀（規則、指示、MCP）
  （用 kubeconfig 驗證身分）                  ├─ /tmp        ◀─ emptyDir
                                              └─ NVIDIA_API_KEY ◀─ Secret（可以沒有）
```

## 3. 設計決定

### 3.1 安全邊界：Pod 裡只聽 `127.0.0.1`

compose 的防線是把 port 開在主機的 `127.0.0.1`。這道防線在 K8s 不存在：hare-core 聽 `0.0.0.0` 的話，
叢集裡每個 Pod 預設都連得到 Pod IP，也就能執行指令，和有沒有建 Service 無關。

決定：chart 設 `HARE_HOST=127.0.0.1`，蓋掉映像的 `0.0.0.0`，只用 `kubectl port-forward` 連線。

- 別的 Pod 連不進來。能連的人，是叢集允許他對這個 Pod 使用 `port-forward` 或 `exec` 的人；身分由 K8s API 驗證。
- 比 NetworkPolicy 可靠：NetworkPolicy 要 CNI 有支援才有作用，沒支援時不會報錯。
- 代價是探針只能用 `exec`，因為 kubelet 的 `tcpSocket` 探針連的是 Pod IP；另外，一定要開著 `port-forward` 才能用。
- 擋不住的和 ADR 0006 相同：Pod 裡的指令連得到 hare-core，讀得到金鑰，對外網路也沒有限制。
- **`port-forward` 連不到時的備案**：聽 `0.0.0.0`，加上拒絕所有連入的 NetworkPolicy，並在驗收腳本從另一個 Pod 確認連不到。

### 3.2 Pod 的安全設定

- 沿用 compose：UID/GID 10001、`runAsNonRoot`、唯讀根檔案系統、拿掉所有 capability、不能提權。另外加上 `seccompProfile: RuntimeDefault`。
- namespace 設 `pod-security.kubernetes.io/enforce: restricted`：少了非 root、capability、提權或 seccomp 的設定，K8s 就拒絕建立 Pod。
  唯讀根檔案系統不在它的檢查範圍，由驗收腳本確認。
- `automountServiceAccountToken: false`：hare-core 不呼叫 K8s API。預設會掛載的 token，模型的指令讀得到。
- `enableServiceLinks: false`，並明確設定 `HARE_PORT`（M9）。
- **`HARE_RULES`、`HARE_INSTRUCTIONS`、`HARE_MCP_CONFIG`、`HARE_SKILLS_DIR` 都指到 `/etc/hare/` 底下**，由 ConfigMap 唯讀掛載。
  預設位置是 `$HOME/.hare`，在容器裡就是可寫的 `/data/.hare`：模型的指令可以替自己加上允許規則，或加一個 MCP server，下次重啟就生效。
  這一階段 chart 不提供全域的 skill；專案自己的 `.hare/skills` 照常有效。

### 3.3 儲存

兩個 PVC，都是 `ReadWriteOnce`，由 `volumeClaimTemplates` 建立：

| PVC | 掛載位置 | 內容 | 為什麼分開 |
|---|---|---|---|
| `data` | `/data` | session、任務、記憶 | 要長期保留，以後要備份的是它 |
| `workspace` | `/workspace` | 模型操作的檔案 | 可以重建；第 3 階段會換掉它 |

- `fsGroup: 10001` 讓非 root 的行程能寫（M1、M2），加上 `fsGroupChangePolicy: OnRootMismatch`，避免每次啟動都重設所有檔案的權限。
  kind 的本機儲存可能不設也能寫，**所以少了它，可能要到雲端磁碟才會出錯**。
- workspace 也要能跨重啟保留：恢復 session 時，記錄的 workspace 路徑必須還在；而且模型記得自己改過的檔案，檔案卻不見了，對話就對不上。
- workspace 的內容有兩種來源：設定 `workspace.git.url`，由 initContainer clone 到 `/workspace/repo`；或自己用 `kubectl cp` 放進去。
  - 已經有 `/workspace/repo` 就跳過，不能蓋掉模型的修改。先 clone 到暫時的目錄再改名，中斷後重來才不會留下一半。
  - 只支援公開的 repo。私人 repo 需要憑證，和第 3 階段一起設計。
- `helm uninstall` 不會刪掉這兩個 PVC，和 `make down` 一樣，資料要自己明確刪除。
- `volumeClaimTemplates` 建立後不能改，所以磁碟大小要在第一次安裝前決定。

### 3.4 探針

全部用 `exec`。映像裡的 `HEALTHCHECK` 在 K8s 不會執行，要重新設定。

| 探針 | 檢查 | 間隔／逾時／失敗次數 | 失敗時 |
|---|---|---|---|
| startup | 同 readiness | 5 秒／5 秒／24 次（約 2 分鐘） | 重啟容器 |
| readiness | `/data`、`/workspace` 可寫，而且 `hare ping` 成功 | 15 秒／5 秒／3 次 | 標成未就緒，`rollout status` 不會通過 |
| liveness | 只有 `hare ping` | 30 秒／10 秒／6 次（約 3 分鐘） | 重啟容器 |

- **startup 留 2 分鐘**：MCP server 全部啟動（最久約 60 秒）之後，hare-core 才開始聽 port。
- **startup 和 readiness 多檢查可寫**：M1 的情況下 ping 是成功的，這樣安裝時就會發現，不用等到有人開始對話。
- **liveness 不檢查可寫**：磁碟在執行中寫不進去時，重啟通常修不好，卻會中斷所有 turn。
- **liveness 要很寬鬆**：模型的指令會和探針搶 CPU（M6）。它只用來救真的卡死的行程。
- `hare ping --timeout` 對連線和請求各算一次，所以設成探針逾時的一半以下，失敗時才看得到 `hare ping` 印出的原因。

### 3.5 為什麼用 StatefulSet，以及重啟時會發生什麼

需要的保證是「同一份 `/data` 任何時候最多只有一個 hare-core」。

- Deployment 預設的滾動更新會先建新 Pod 再停舊的，兩個可能同時使用 `/data`。session 檔有 `flock`，任務和記憶沒有這種鎖。
- Deployment 改用 `Recreate` 可以避免更新時重疊，但 Pod 被直接刪除時，新的 Pod 可能在舊的完全停止前就啟動。
- StatefulSet 會等舊 Pod 確定消失才建新的。代價是節點失聯時不會自動換節點，要人確認。對這個服務，**停機比兩個行程同時寫好**。

重啟的過程：SIGTERM → 取消正在跑的 turn、關閉 session 檔 → 等進行中的請求（最多 5 秒）→ 關閉 MCP server（通常最多 10 秒）。
加起來最久約 20 秒，所以明確設定 `terminationGracePeriodSeconds: 30`。

使用者看到的是：`port-forward` 中斷、`hare chat` 斷線。hare 不會自動重連，要重開 `port-forward`，再執行 `hare chat --resume`。

### 3.6 資源

| | requests | limits | 原因 |
|---|---|---|---|
| CPU | 250m | 1 | 上限到 0.5 時 `hare ping` 要 1.4 秒，再低就急遽變慢（M6） |
| 記憶體 | 256Mi | 1Gi | 閒置只要 32 MiB，其餘留給 bash 指令、MCP server 和探針（M7） |

這是起始值，做成 chart 的 values。bash 指令和 hare-core 共用這個上限：**指令用光記憶體時，hare-core 也可能一起被終止**。
這一階段能做到的是 `--resume` 接得回來；不讓它發生要靠第 5 階段的沙箱。

### 3.7 金鑰與設定

- chart 只收 Secret 的名字（`llm.existingSecret`），**不收金鑰本身**：寫進 values 的金鑰會留在 Helm 的 release 紀錄裡，用 `--set` 還會留在 shell 的歷史裡。
- Secret 標成可以不存在，這樣 CI 和假 LLM 不需要金鑰。
- 一般設定直接寫在 StatefulSet 的 `env`；ConfigMap 只放 `/etc/hare/` 的檔案。hare-core 只在啟動時讀規則和 MCP 設定，
  所以 Pod template 加上 ConfigMap 的 checksum annotation，改了內容，`helm upgrade` 就會重啟 Pod。

### 3.8 用 Helm

Helm 在職缺裡較常見，而且第 4 階段的 Argo CD 可以直接使用 chart。Kustomize 較簡單，`kubectl` 也內建，但不同環境的參數要用 patch 表達。
chart 只放這一階段用得到的參數，不先做 Ingress、HPA 這類開關。

## 4. 要新增的檔案

```text
deploy/
  kind/cluster.yaml                  節點映像固定版本（含 digest）
  charts/hare-core/
    Chart.yaml
    values.yaml
    templates/
      _helpers.tpl
      statefulset.yaml
      service.yaml                   headless，只給 StatefulSet 用；連不進去（3.1）
      configmap.yaml
      NOTES.txt                      安裝後顯示 port-forward 和 hare chat 的指令
scripts/smoke-k8s.sh
docs/adr/0007-run-hare-core-on-kubernetes.md
```

修改：`Makefile`、`.dockerignore`（排除 `deploy`）、`.github/workflows/ci.yml`、`docs/RUNBOOK.md`、`README.md`、
`docs/design/cloud-native.md`、ADR 0002（補一段修訂）。

## 5. 工作清單

依序做，每一步各自一個 commit。

### 5.1 先驗證 `port-forward`

- [x] 安裝 `helm`（本機已有 `kind` 0.32、`kubectl` 1.36；已安裝 `helm` 4.3.3）。寫 `deploy/kind/cluster.yaml`，建立叢集。
- [x] 用一個最小的 Pod 跑 `HARE_HOST=127.0.0.1` 的 hare-core。
      - 驗收：主機經過 `port-forward` 執行 `hare ping` 回 pong；另一個 Pod 用 Pod IP 連不到（已於 `kind-hare` 實證通過：主機 `hare ping` 回 `pong` 且 Pod log 顯示連線來自 `127.0.0.1`，另一個 Pod 連 Pod IP 被拒，沿用 3.1 原設計）。
      - 不成立就改用 3.1 的備案，並先更新這份文件。

### 5.2 Chart

- [x] StatefulSet、headless Service、兩個 PVC、安全設定（3.1 到 3.3、3.5）。
      - 驗收：在 `restricted` 的 namespace 裡裝得起來，用假 LLM 聊得完一輪（已於 `kind-hare` 的 `restricted` namespace `hare` 實證：`helm lint --strict`、`helm upgrade --install --wait` 通過，驗證非 root `10001`、唯讀根檔案系統、無 SA token、雙 PVC Bound，經 `port-forward` 執行 `hare ping` 與假 LLM `hare chat` 並寫入 `/data/sessions/*.jsonl`）。
- [x] 探針與資源（3.4、3.6）。
      - 驗收：`/data` 掛上 root 擁有、非 root 不能寫的 volume 時，Pod 不會變成 Ready（已以獨立 `restricted` namespace + `root:root 0755` 的 hostPath PV 實證：容器內 `hare ping` 回 `pong`，但 `startupProbe` 回報 `/data is not writable`，Pod 維持 `0/1 Running`）。
      - 驗收：模型的指令把 CPU 用滿 5 分鐘，Pod 的重啟次數仍然是 0（已透過 `hare chat --bash allow` 連續跑 3 輪共 315 秒雙行程滿載，cgroup `nr_throttled=3066/3369`，Pod 維持 `1/1 Running`、`RESTARTS=0` 且無任何 `Unhealthy` 事件）。
- [x] Secret 與 ConfigMap（3.7）。
      - 驗收：改一條規則後 `helm upgrade`，Pod 自動重啟並套用新規則；模型的指令改不了 `/etc/hare`（已於 `kind-hare` 實證：`--set-string 'config.rules=deny = ["bash(echo blocked*)"]'` 觸發 `checksum/config` 變更與 Pod 自動重啟，規則立即生效攔截 `echo blocked-test`，且 `touch /etc/hare/tamper` 回報 `Read-only file system`）。
      - 驗收：`helm get values` 和 `helm get manifest` 都看不到金鑰（已實證建 `hare-llm` Secret 後 `hare-core` 讀得進金鑰並於 log 遮蔽為 `**********`，`helm get values --all` 與 `helm get manifest` 皆無金鑰內容，且 Secret 不存在時 Pod 仍可正常啟動）。
- [x] 用 initContainer clone workspace（3.3）。
      - 驗收：模型能在 `/workspace/repo` 執行 `git status`；重啟後未提交的修改還在（已於 `kind-hare` 以公開 repo `https://github.com/octocat/Hello-World.git` 實證：`clone-workspace` 先 clone 至 `/workspace/.repo.tmp` 再搬移至 `/workspace/repo`，模型執行 `git status` 正常無 `dubious ownership`，`kubectl rollout restart` 後 initContainer 跳過已存在的 `/workspace/repo` 且未提交修改 `M README` 與 `dirty.txt` 皆保留）。

### 5.3 一鍵啟動

- [x] `Makefile` 加 `k8s-up`（建叢集、建映像、`kind load`、`helm upgrade --install --wait`）、`k8s-forward`、`k8s-down`、`k8s-smoke`。
      - 所有 `kubectl` 和 `helm` 指令都明確指定 kind 的 context，**不能用目前的 context**，否則可能裝到別的叢集。
      - 映像的 tag 帶映像 ID 的前幾碼。一直用 `hare-core:local` 的話，重建映像後 Pod template 沒變，`helm upgrade` 不會換新 Pod。
      - `k8s-down` 刪掉整個 kind 叢集，**PVC 也會一起消失**，這和 `make down` 不同，執行前要提示。

### 5.4 驗收腳本 `scripts/smoke-k8s.sh`

使用自己的 kind 叢集（例如 `hare-smoke`），不碰開發用的那個；失敗時印出 Pod 的 log 和 events。

- [x] 1. 安裝 chart，等到 Ready；確認根檔案系統唯讀，而且 Pod 裡沒有 ServiceAccount token。
- [x] 2. 經過 `port-forward` 執行 `hare ping` 和一輪 `hare chat`，記下 session id。
- [x] 3. 從另一個 Pod 用 Pod IP 連線，必須失敗。
- [x] 4. `kubectl rollout restart`，等新的 Pod 就緒，再用 `hare chat --resume <session id>` 聊一輪。
         確認是同一個 session，而且記錄檔裡兩輪都在（假 LLM 的回覆看不出有沒有歷史，所以要看記錄檔）。
- [x] 5. 模擬當機：在容器裡對 hare-core 送 `SIGKILL`，等容器自動重啟，再 `--resume` 一次。
- [x] 6. 指令正在跑的時候重啟 Pod：30 秒內結束，恢復後那一輪記成 `cancelled`。
- [x] 7. 背景行程的回收：沿用 `scripts/smoke.sh` 的檢查，確認 `tini` 在 Pod 裡仍然是 PID 1。

### 5.5 CI

- [x] 加 `k8s` job（`needs: [check, hadolint]`）：`helm lint`，用 buildx 的快取建映像，再跑 `make k8s-smoke`。
      第三方 action 照既有規則固定到 commit。
- [x] 把 `k8s` 加進 main 的 branch protection。第 1 階段的八個檢查也還沒設定，一起完成（已於 GitHub 設定九個必要檢查）。

### 5.6 文件

- [x] **ADR 0007**：為什麼在 Pod 裡只聽 `127.0.0.1`、為什麼是 StatefulSet、擋得住什麼和擋不住什麼。
- [x] ADR 0002 補一段修訂：在 K8s 裡回到只聽 `127.0.0.1`。
- [x] RUNBOOK 加「在 K8s 裡執行」：安裝、連線、金鑰、workspace、重啟後接著聊、刪除資料，以及 Pod 不會 Ready 時怎麼查。
- [x] README 加 `make k8s-up`，並更新[總計畫](cloud-native.md)的狀態。

建立 Secret 時，從 `.env` 只取需要的那一行，金鑰不會出現在 shell 的歷史裡：

```bash
grep '^NVIDIA_API_KEY=' .env | kubectl --context kind-hare -n hare create secret generic hare-llm --from-env-file=/dev/stdin
```

## 6. 完成的定義

1. 乾淨的機器有 Docker、uv、kind、kubectl、helm：`make k8s-up`、`make k8s-forward`，然後 `uv run hare ping` 回 pong。
2. `kubectl rollout restart` 和 hare-core 當機之後，舊的 session 都能用 `--resume` 接下去。
3. 叢集裡別的 Pod 連不到 hare-core。
4. Pod 在 `restricted` 的 namespace 裡執行，裡面沒有 ServiceAccount token，Helm 的紀錄裡沒有金鑰。
5. PR 上的 `k8s` 檢查通過，而且是 main 的必要條件。
6. ADR 0007、RUNBOOK、README 都更新。

## 7. 風險

| 風險 | 怎麼處理 |
|---|---|
| `port-forward` 連不到只聽 `127.0.0.1` 的 hare-core | 5.1 先驗證；備案在 3.1 |
| kind 的儲存比雲端寬鬆，權限問題測不出來 | 5.2 用 root 擁有的 volume 另外測一次 |
| CI 的機器較慢，探針或時間檢查不穩定 | 探針已經放寬；腳本等待狀態，不用固定的 `sleep` |
| 模型的指令用光資源，拖垮整個 Pod | 這一階段只保證能恢復；隔離在第 5 階段 |

## 8. 面試能講的點

- 服務沒有驗證時，K8s 的網路預設全部互通，所以把邊界縮回 Pod 裡，借用 K8s API 的身分驗證。
- 「可以連線」不等於「可以工作」：磁碟寫不進去時 ping 仍然成功，所以 readiness 和 liveness 檢查不同的東西。
- 探針也有成本：CPU 上限從 1 降到 0.25，同一個檢查從約 1 秒變成 4 秒以上，預設值會誤殺健康的 Pod。
- StatefulSet 不是因為「有狀態就用它」，而是需要「最多一個」的保證，並且接受它在節點失聯時停機。
