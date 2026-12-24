# ADR 0007：在 Kubernetes 上以單副本 StatefulSet 執行 hare-core，只聽 127.0.0.1

- 狀態：已採用
- 日期：2026-12-19

## 背景

第 1 階段讓 `hare-core` 能在容器裡安全執行（[ADR 0006](0006-run-hare-core-in-a-container.md)），第 2 階段要把它部署到 Kubernetes（[計畫](../design/cloud-native-phase2.md)）。
搬上 Kubernetes 時，Docker Compose 的兩個前提不再成立：

- **網路邊界消失**：`hare-core` 能執行 `bash`，卻沒有驗證（[ADR 0002](0002-tcp-ndjson-transport.md)）。Compose 靠主機的 `127.0.0.1:7437` 擋住外部，但 K8s 裡 Pod 預設全部互通；沿用映像的 `HARE_HOST=0.0.0.0`，等於讓同叢集每個 Pod 都能直連 Pod IP 執行指令。
- **單寫入者與持久狀態**：進行中的 session 存在單一行程的記憶體裡，`/data` 裡的任務和記憶沒有檔案鎖，同一份 `/data` 不能有兩個行程同時寫入；但 Pod 重啟或當機後，`/data` 和 `/workspace` 必須保留，才能從 session 檔恢復對話（[ADR 0005](0005-session-file-is-the-source-of-truth.md)）。

## 決定

1. **Pod 內改回只聽 `127.0.0.1`，只透過 `kubectl port-forward` 連線。**
   Helm chart 覆寫映像的 `HARE_HOST=127.0.0.1`，把存取控制交給 K8s API 的身分驗證與 RBAC（誰有權對這顆 Pod 做 `port-forward`）。同叢集其他 Pod 連 Pod IP 會被核心直接拒絕；headless Service 只滿足 StatefulSet 需求，無法從叢集內連入。
2. **用單副本 `StatefulSet` 搭配兩個 `ReadWriteOnce` PVC。**
   選 StatefulSet 是為了「同一份 `/data` 任何時候最多只有一個 `hare-core`」的保證：StatefulSet 會等舊 Pod 完全終止才建立新 Pod，接受節點失聯時停機，勝過兩個行程同時寫壞資料。`/data`（session、任務、記憶，長期保存）與 `/workspace`（模型操作的檔案，可重建）分成兩個 PVC。
3. **維持最小權限，並把設定與金鑰移出可寫目錄。**
   Namespace 強制 `pod-security.kubernetes.io/enforce: restricted`，Pod 沿用非 root（UID/GID `10001`）、唯讀根檔案系統、拿掉所有 capability，並關閉 `automountServiceAccountToken` 與 `enableServiceLinks`。規則、全域指示與 MCP 設定由 ConfigMap 唯讀掛載至 `/etc/hare`（避免模型改寫 `/data/.hare`）；API 金鑰只透過既有 Secret 名稱掛入，不進 Helm values。探針與資源細節見[第 2 階段計畫](../design/cloud-native-phase2.md)。

## 擋得住什麼、擋不住什麼

| 情況 | 擋得住嗎 | 靠什麼 |
|---|---|---|
| 同叢集的其他 Pod 連進 `hare-core` | 擋得住 | 行程只聽 `127.0.0.1`，由 Linux kernel 擋下，不依賴 CNI |
| 模型的指令讀到 K8s ServiceAccount token | 擋得住 | `automountServiceAccountToken: false` |
| 模型的指令竄改全域規則或 MCP 設定 | 擋得住 | `/etc/hare` 由 ConfigMap 唯讀掛載，且根檔案系統唯讀 |
| 少了非 root、seccomp 或去權限的 Pod 被部署 | 擋得住 | Namespace 強制 `PodSecurity` `restricted` |
| 從 Helm release 紀錄取得 API 金鑰 | 擋得住 | chart 只收 Secret 名稱，不收金鑰內容 |
| 滾動更新或重建時兩個行程同時寫 `/data` | 擋得住 | 單副本 `StatefulSet` 等舊 Pod 消失才建新的 |
| 模型的指令連到 `hare-core` 或讀到金鑰 | **擋不住** | 同 Pod、同 UID `10001`，連得到 `127.0.0.1:7437`，也讀得到 `/proc/*/environ` |
| 模型的指令對外傳送資料 | **擋不住** | 對外網路沒有限制 |
| 模型的指令用光資源拖垮服務 | **擋不住** | `bash` 與 `hare-core` 共用容器與資源上限（OOM 會一起被終止，目前只保證能 `--resume`） |
| 一個 session 的指令影響另一個 session | **擋不住** | 所有 session 共用同一個 Pod、`/data` 與 `/workspace` |
| 擁有 `port-forward` 權限的人無需額外驗證即可操作 | **擋不住** | 尚未實作應用層驗證，安全邊界等同 K8s API 權限 |

**所以上了 Kubernetes 仍然不是隔離不可信指令的沙箱。** 防止模型執行危險指令的防線仍然是使用者核准（[ADR 0004](0004-tool-permission-model.md)）；使用 `--bash allow` 等同放棄這道防線。

## 考慮過的其他做法

- **聽 `0.0.0.0` 加上拒絕所有連入的 `NetworkPolicy`**：`NetworkPolicy` 依賴叢集的 CNI 執行；在不支援的環境（如 `kind` 預設的 `kindnet` 或未啟用的雲端叢集），套用不會報錯但完全不生效（fail-open）。在沒有應用層驗證之前，不能把唯一防線押在 CNI 上。
- **`Deployment`（滾動更新或 `Recreate`）**：預設滾動更新會先建新 Pod 再停舊的，兩個行程會同時掛載 `/data`；改用 `Recreate` 在 Pod 被直接刪除時仍可能重疊，無法保證最多一個寫入者。
- **`tcpSocket` 探針或新增 HTTP 健康檢查端點**：kubelet 的 `tcpSocket` 探針連的是 Pod IP，不適用 `127.0.0.1`，而且只測得出 port 有開、測不出磁碟寫不進去；改用 `exec` 執行既有的 `hare ping` 並檢查 `/data`、`/workspace` 可寫，不必改動程式碼。

## 影響

- **只能透過 `kubectl port-forward` 連線**，且 Pod 重啟時 `port-forward` 會中斷，需要重開再執行 `hare chat --resume`。
- **探針必須全部改用 `exec`**，每次檢查會起子行程並與 `bash` 共用 CPU／記憶體，因此探針逾時與失敗次數必須放寬，避免誤殺健康 Pod。
- **節點失聯時 StatefulSet 不會自動換節點**，需要人工確認舊節點已停止再介入。
- **PVC 大小建立後不可直接修改**，`helm uninstall` 不會自動刪除 PVC；刪掉整個本機 kind 叢集（`make k8s-down`）則會連同 PVC 一起清除。

刻意延後，等需要時各自寫一篇 ADR：

| 延後的事 | 什麼時候需要 |
|---|---|
| 應用層驗證、TLS、WebSocket、每個 session 獨立 clone | 要從遠端機器不經 `port-forward` 連線時（第 3 階段） |
| 映像推送與 GitOps 上雲 | 要自動部署到託管 K8s 時（第 4 階段） |
| 每個 session 獨立沙箱 Pod、限制對外網路 | 已在第 5 階段加入，見最後的「修訂：沙箱」 |
| 多副本與 session 狀態外部化 | 需要水平擴展與無縫重啟時（第 6 階段） |

操作方式見 [RUNBOOK](../RUNBOOK.md#在-k8s-裡執行)。

## 修訂：遠端連線與上雲（2026-12-23）

第 3、4 階段之後，這份 ADR 有幾點不再是全貌。StatefulSet、兩個 PVC 和最小權限的決定不變。

| 原本 | 現在 | 依據 |
|---|---|---|
| 只能透過 `port-forward` 連線 | 沒有驗證的 TCP 仍然只聽 `127.0.0.1:7437`，給探針和 `port-forward` 用；另外開了要 token 的 WebSocket（`7438`），經 Envoy Gateway 對外 | [ADR 0008](0008-websocket-and-token-auth.md) |
| 映像在本機建置，用 `kind load` 放進節點 | kind 不變；AKS 從 GHCR 拉映像，用 digest 指定 | [ADR 0011](0011-gitops-with-argo-cd.md) |
| 用 `helm upgrade` 部署 | kind 不變；AKS 上 hare-core 和平台元件（cert-manager、Envoy Gateway、External Secrets）都由 Argo CD 從 Git 同步，手動修改會被改回來 | [ADR 0011](0011-gitops-with-argo-cd.md) |
| 對外網路沒有限制 | egress NetworkPolicy 擋掉雲端的 IMDS 與 WireServer，其他對外連線仍然開放，所以「對外傳送資料」依舊**擋不住** | [ADR 0012](0012-hare-core-on-the-public-internet.md) |

模型的指令仍然和 hare-core 在同一個 Pod、同一個 UID，連得到 `127.0.0.1:7437`，也讀得到金鑰。這一點由第 5 階段的沙箱處理。

## 修訂：沙箱（2026-12-24）

第 5 階段加入每個 session 一個沙箱 Pod（[ADR 0013](0013-run-commands-in-a-sandbox-pod.md)），由 chart 的 `sandbox.enabled` 開關。AKS 已經打開；chart 的預設是關閉，這時上面的內容不變。打開之後：

| 情況 | 原本 | 打開沙箱後 |
|---|---|---|
| 模型的指令連到 `hare-core` 或讀到金鑰 | 擋不住 | 擋得住：指令在別的 Pod 執行，那裡沒有金鑰，NetworkPolicy 也不讓它連到 hare-core |
| 模型的指令用光資源拖垮服務 | 擋不住 | 擋得住：沙箱有自己的 CPU 與記憶體上限，節點限制每個 Pod 的行程數 |
| 一個 session 的指令影響另一個 session | 擋不住 | 檔案與網路擋得住；共用的 workspace 磁碟仍然可能被一個 session 寫滿 |
| 模型的指令對外傳送資料 | 擋不住 | 仍然**擋不住** |

最小權限的決定多了一個例外：hare-core 要建立沙箱，所以它的 Pod 有 ServiceAccount token，只能操作這個 namespace 的 Pod。沙箱沒有 token；關閉沙箱時，chart 也收回 hare-core 的。
