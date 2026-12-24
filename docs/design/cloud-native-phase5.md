# 雲原生第 5 階段：bash 沙箱

狀態：已完成（2026-12-24，從 PR 34 開始），沙箱已在 AKS 打開，還沒驗證的幾項列在[第 6 節](#6-完成的定義)。動手前的實測已在 kind 與 AKS 上做完（2026-12-23，第 1 節）。前提是第 4 階段（[計畫](cloud-native-phase4.md)）已合併到 `main`（[PR 32](https://github.com/SeafoamHare/hare_code/pull/32)）。總計畫與各階段的關係見[雲原生改造計畫](cloud-native.md)。

前提：
- hare-core 以單副本 StatefulSet 跑在 kind 與 AKS 上，AKS 由 Argo CD 從 `main` 部署（[ADR 0011](../adr/0011-gitops-with-argo-cd.md)）。
- 所有 session 的指令都跑在 hare-core 自己的 Pod 裡，用同一個 UID `10001`（[ADR 0007](../adr/0007-run-hare-core-on-kubernetes.md)）。
- 每個 session 的 repo 由 hare-core clone 到 `/workspace/<session_id>/repo`，全部放在同一個 PVC（[ADR 0009](../adr/0009-workspace-from-git.md)）。
- 任何持有 token 的人都能操作所有 session（[ADR 0010](../adr/0010-remote-connections-have-a-permission-cap.md)）。

## 0. 目標與範圍

**模型的指令不再跑在 hare-core 的 Pod 裡。每個 session 有自己的沙箱 Pod：看不到別的 session 的檔案，讀不到 hare-core 的任何金鑰，連不到 hare-core；一個沙箱跑 fork bomb 或用光記憶體時，其他 session 照常運作。**

| 做 | 不做（留到哪個階段） |
|---|---|
| `bash` 與讀寫 workspace 的工具都移到沙箱 Pod 執行 | MCP server 移出 hare-core 的 Pod（6；預設沒有設定任何 server） |
| 沙箱的建立、閒置回收、孤兒清理 | 預熱池：啟動約 2 秒，不需要（M27） |
| CPU、記憶體、行程數、暫存空間的上限 | workspace PVC 的個別磁碟配額（6，理由見 3.3） |
| 沙箱連不到 hare-core、其他沙箱、K8s API、IMDS | 網域白名單：列為加分（3.7） |
| session 只有擁有者能操作 | OIDC／SSO、依角色給不同上限（6，理由見 3.8） |
| `hare chat --local`、本機的 hare-core、compose 的行為不變 | 本機沙箱（bubblewrap、`sandbox-exec`） |
| 保留 `runtimeClassName` 設定 | 用 VM 隔離（Kata）：目前的節點型號不支援（3.6） |

和第 4 階段相反，這一階段主要改 `src/`。它也是 hare-core 第一次需要 K8s API 的權限，所以沙箱與權限的設計要先有 ADR 才動手。

## 1. 動手前要實測

編號接續第 4 階段。kind 的部分於 2026-12-23 在拋棄式叢集 `hare-p5-exp` 測完（`kind 0.32.0`、`kindest/node:v1.36.1`、kindnet、Docker Desktop 8 核／8 GB、cgroup v2），測完即刪除。AKS 的部分同一天用 `make cloud-up` 建立環境測完（`v1.36.6`、`Standard_B2as_v2` 一個節點、Cilium），測完即 `make cloud-down`。runner 還沒寫，兩邊都用同一個映像裡的 hare-core 代替。

| # | 測什麼 | kind 的結果 | AKS 的結果 | 對設計的影響 |
|---|---|---|---|---|
| M27 | 從送出建立 Pod 到 runner 能回應要多久（映像已在節點上） | 5 次：**1.3～1.7 秒**（含約 0.2 秒 `kubectl exec` 的時間）；刪除 0.5～2.1 秒 | 6 次：**2.0～2.5 秒**（從叢集內呼叫 K8s API 計時）；刪除 0.7～2.0 秒 | 不做預熱池；啟動逾時 60 秒很寬裕（3.5） |
| M28 | 沙箱以 `subPath` 掛載 hare-core 正在使用的 `workspace` PVC | **可以**：兩個 Pod 同時讀寫，各寫 2000 行沒有遺失；git 接受目錄的擁有者；沙箱看不到別的 session 的目錄，也不能寫自己 repo 的上一層；換一個新的沙箱，檔案還在 | Azure Disk 上**可以**：同時各寫 2000 行沒有遺失，git 與目錄的隔離結果相同 | 照 3.3 的做法 |
| M29 | 單一節點（2 vCPU／8 GiB）扣掉平台元件後，還剩多少可分配的 CPU 與記憶體 | 不適用 | 可分配 1900m CPU、約 5.7 GiB 記憶體；平台元件與 hare-core 已要走 1622m、約 2.1 GiB，**只剩約 278m CPU**、3.6 GiB 記憶體 | 3 個沙箱各要 100m 就放不下，request 改成 50m（3.6） |
| M30 | 行程數上限是否生效；fork bomb 時 hare-core 還能不能回應 | `podPidsLimit: 1024` **生效**：fork bomb 停在 1023 個行程，`hare ping` 5 次都成功（平時約 0.8 秒，最慢 1.4 秒），另一個沙箱照常執行。沙箱裡 6 次都開不出新指令，刪除 Pod 約 1 秒。另外證實 `ulimit -u` 跨 Pod 計算：一個沙箱有 200 個行程時，另一個設 `ulimit -u 100` 的沙箱無法 fork | 預設是 `-1`，**完全沒有上限**。`pod_max_pid = 1024` **生效**：節點的行程數從 932 增加到約 1950 就停住；`hare ping` 6 次都成功（平時 0.9～1.8 秒，最慢 2.3 秒），另一個沙箱照常執行。改它時叢集就地更新，但**節點會換掉**：全程約 9 分鐘，hare-core 會重啟，PVC 的資料還在 | 照 3.6 的做法；fork bomb 之後只能刪 Pod（3.5）。上限設在 Pod 的 cgroup，容器裡的 `pids.max` 顯示的是 9397，不能拿來確認 |
| M31 | 沙箱的 NetworkPolicy 是否擋住該擋的、放行該放的；剛啟動時有沒有空窗 | 規則**有效**：hare-core、其他沙箱、節點、kubelet、K8s API、IMDS 與 WireServer（假目標）、port 22 都逾時，DNS、80、443 正常。拿掉 `except` 之後，節點、K8s API、IMDS 都連得到。**但有空窗**：逐一啟動 8 個 Pod，每一個在最初 **190～305 毫秒**都連得到 K8s API；同時啟動 5 個時，最長到 836 毫秒。擋住之後沒有再打開 | 規則**有效**：hare-core、其他沙箱、kubelet、IMDS、WireServer、port 22 都逾時，DNS、80、443 正常。**但 K8s API 仍連得到**：它是公開 IP，走的是放行的 443。拿掉 `except` 之後 IMDS 與 WireServer 都連得到。**沒有空窗**：6 個 Pod 從第一次連線就被擋 | `except` 不能省；runner 要先確認規則已生效才回報就緒（3.7） |
| M32 | hare-core 套用 egress 規則後，能不能連到 K8s API | **可以**，不必加規則。用 3.4 的 `Role` 以 `httpx` 建立 Pod 得到 201（24 毫秒）；讀 Secret 得到 403；特權 Pod 被 PodSecurity 拒絕；掛載 `hare-auth` 的 Pod **會被接受**，證實 3.4 的提醒 | **可以**，不必加規則，三項權限的結果都相同（建立 80 毫秒）。但**現行規則連不到沙箱**，要用 `podSelector` 放行 7439 | 權限照 3.4；hare-core 的規則加上沙箱（3.7） |
| M33 | 沙箱超過記憶體上限時的行為 | runner 和指令**一起被終止**（`memory.oom.group` 為 1）；Pod 變成 `Failed`，容器的原因是 `OOMKilled`、結束碼 137；hare-core 沒有重啟 | 沒有重測 | 能分辨記憶體不足，錯誤訊息可以說明原因（3.5） |
| M34 | `emptyDir` 超過 `sizeLimit` 後多久 Pod 被驅逐 | 上限 64 MiB 時寫得進 200 MiB，**約 42 秒後**才被驅逐，Pod 的原因是 `Evicted`；其他 Pod 不受影響 | 沒有重測 | 它不是即時的配額，短時間內可以寫超過（3.6） |
| M35 | hare-core 消失後，沙箱多久被回收；Argo CD 怎麼看待這些 Pod | 刪掉 hare-core 的 Pod，沙箱 **3.7 秒**內被回收；只 `SIGKILL` hare-core 而 Pod 還在時，沙箱**會留下**。Argo CD（`v3.6.6`，開啟 `prune` 與 `selfHeal`）強制重新整理並同步之後，仍是 `Synced`／`Healthy`，沒有刪掉沙箱；沙箱執行失敗也不影響它的健康狀態 | 沒有重測 | 啟動時的掃描不能省（3.5） |

## 2. 架構

```text
  client ──wss + token──▶ Envoy Gateway ──▶ hare-core Pod（StatefulSet，replicas: 1）
                                              │  對話、LLM 迴圈、核准、權限規則
                                              │  LLM 金鑰、token 雜湊、/data
                                              │
              K8s API ◀── 建立、查詢、刪除 Pod ─┤
                                              │ ws://<Pod IP>:7439 + 這個沙箱專用的 token
                         ┌────────────────────┴───────────────────┐
                         ▼                                        ▼
                  sandbox Pod（session A）                  sandbox Pod（session B）
                    hare-sandbox（runner）                    hare-sandbox（runner）
                    bash、read_file、write_file、list_dir      （同左）
                    只掛載 A 的 repo                           只掛載 B 的 repo
                         │
                         └──▶ 公開網路（DNS、80、443）
                              ✗ hare-core、其他沙箱、K8s API、節點、IMDS
```

重點是**核准之外多了一道 Pod 的邊界**：hare-core 決定一個呼叫能不能執行，沙箱負責執行；沙箱回傳的一切都是不可信的資料。

## 3. 設計決定

### 3.1 哪些工具移到沙箱

| 工具 | 在哪裡執行 | 理由 |
|---|---|---|
| `bash` | 沙箱 | 這一階段的目的 |
| `read_file`、`write_file`、`list_dir` | 沙箱 | 見下 |
| `skill` 讀取專案的 skill（`<workspace>/.hare/skills`） | 沙箱 | 同上；全域的 skill 來自 `/etc/hare`，留在 hare-core |
| `task_*`、`memory_*`、`agent`、`agent_result` | hare-core | 只碰 hare-core 自己的狀態，不碰 workspace |
| `mcp__*` | hare-core | 這一階段不動 |

**只移 `bash` 不夠。** 檔案工具現在的做法是先解開路徑、確認在 workspace 裡，再開檔。模型的指令一旦能和 hare-core 同時改同一個目錄，就能在這兩步之間把檔案換成指向 `/proc/self/environ` 或 `/data` 的符號連結，讓 hare-core 替它讀出金鑰。

所以規則是：**session 的沙箱存在期間，hare-core 不碰那個 session 的 workspace。** hare-core 只在沒有沙箱時碰它：

- clone（沙箱還沒建立）。
- session 開始或恢復時讀 `HARE.md` 與專案 skill 的索引。恢復之前，先確認這個 session 沒有殘留的沙箱，有就刪掉並等它消失。

**專案 skill 有兩條讀取的路，兩條都要移到沙箱。** 一條是模型呼叫 `skill` 工具；另一條是使用者輸入 `/<skill 名稱>`，由 `AgentRunner.start_turn` 直接讀 `SKILL.md`，不經過 `ToolRegistry`。只移工具的話，第二條仍然由 hare-core 在沙箱存在時讀 workspace。

**打開沙箱時，hare-core 只留工具的聲明，在沙箱執行的實作一律停用。** 上面的規則不只靠程式每次都走對路，而是讓 hare-core 沒有能執行的東西：

- 每個工具聲明自己在哪裡執行，沒有聲明的就拒絕執行，和 `effect` 沒聲明就當成最危險是同一個原則（[ADR 0004](../adr/0004-tool-permission-model.md)）。
- `skill` 工具本身留在 hare-core，只有讀 `SKILL.md` 這一步經執行介面：專案的 skill 由沙箱讀，全域的由 hare-core 讀。`/<skill 名稱>` 用同一個方法，所以兩條路只有一份實作。
- **skill 的拒絕規則由 hare-core 比對。** `read_file` 的拒絕規則也適用於專案的 `SKILL.md`（例如它連結到 `.env`），但沙箱不該知道規則。所以沙箱回傳檔案的實際路徑與內容，hare-core 先比對路徑，通過了才解析內容、交給模型。
- 名稱、說明、參數格式與 `effect` 留在 hare-core：模型要在沙箱建立之前就看到工具清單，而要不要核准不能由不可信的沙箱決定。
- 在沙箱執行的函式換成一呼叫就報錯的版本，hare-core 也不啟動 `bash` 的守護行程（`bash_guard.py`）。`ToolContext` 也記下這個 session 使用沙箱：之後解開 workspace 的路徑一律報錯，繞過 `ToolRegistry` 直接呼叫實作也一樣；建立 subagent 時不再重新檢查 workspace 目錄。
- `bash` 的 `subject` 與 `describe` 只看指令文字，不讀 workspace，所以留在 hare-core；交給沙箱的話，被干擾的沙箱可以謊報指令，繞過規則。
- 沒有打開沙箱時（本機、`--local`、compose）不變，實作仍在自己的行程裡執行。

這不能防止 prompt injection：模型仍然可能被 repo 的內容說服去呼叫 `bash`，只是指令在沙箱裡執行。攔下它的是核准，限制損害的是沙箱。

### 3.2 執行介面與 runner

- **先抽出介面，再加沙箱**，和第 3 階段抽傳輸層的順序相同。介面有兩個實作：在本行程執行（現在的行為），以及送到沙箱。由 `HARE_SANDBOX` 選擇，預設是前者。
- **介面以「一個工具呼叫」為單位，不是一行指令。** 檔案工具除了執行，還有兩個步驟要讀 workspace，都要在沙箱裡做（`bash` 的這兩步不讀，留在 hare-core，見 3.1）：
  - `subject`：把路徑解成實際位置，權限規則靠它判斷。它現在是同步函式，要改成非同步。
  - `describe`：算出核准畫面的 diff，以及 `write_file` 在寫入前用來確認「核准之後檔案沒變」的雜湊（`base`）。
- **權限規則、核准與稽核 log 留在 hare-core。** runner 不知道什麼是核准，收到就執行。log 裡的指令內容由 hare-core 自己記，不採信 runner 回報的版本。現在的 `bash run` 與 `file write` 寫在工具的實作裡，會跟著搬到沙箱，所以送出呼叫的那一端要另外記一筆。
- **runner 是同一個映像裡的另一個指令 `hare-sandbox`**，重用 `shell.py` 的逾時、行程群組、輸出截斷與 `bash_guard.py`。映像不分開，部署的仍然是同一個 digest。
- **連線用既有的 WebSocket 與 JSON-RPC，每一步一條連線**：`subject`、`describe`、`run` 各自連線，因為執行介面的每一步都是獨立的，而 `describe` 與 `run` 之間可能等核准等很久。平行的 subagent 不必排隊，取消就是關掉連線。
- **runner 有自己的連線處理，不用 hare-core 的 `SocketServer`**：後者在處理一個請求時不讀連線，不會發現對方斷線。runner 同時等指令與連線，連線斷掉就停掉指令。
- **每一步都有期限**：`run` 用工具自己的逾時；`subject`、`describe` 與讀 skill 只讀檔，30 秒沒有回應就回錯誤。
- **每個沙箱有自己的隨機 token**，由 hare-core 產生，放在 Pod 的環境變數。NetworkPolicy 依賴 CNI，不能是唯一的防線（和 ADR 0007、0008 的理由相同）。模型讀得到自己沙箱的 token，但它只能打開同一個沙箱。
- **沙箱的回應是不可信的資料**：用 pydantic 驗證格式、沿用 1 MiB 的訊息上限；格式不對就當成工具失敗，不讓 hare-core 出錯。錯誤訊息也有長度上限：`ToolRegistry` 只截斷成功的輸出，不截斷錯誤。模型的指令和 runner 同一個 UID，能干擾 runner，後果只限於自己的 session。
- **不會退回本機執行**：`HARE_SANDBOX=k8s` 時，沙箱起不來或 K8s API 連不上，工具就回錯誤。
- 不用 K8s 的 `exec` API：它要求 `pods/exec` 權限，而且連線中斷不保證指令會停，逾時與行程群組都要重做一次。

### 3.3 workspace：沿用同一個 PVC，每個沙箱只掛自己的目錄

| 做法 | 優點 | 缺點 |
|---|---|---|
| **沿用 `workspace` PVC，以 `subPath` 掛載 `<session_id>/repo`**（採用） | 不必搬資料；沙箱回收後，沒提交的修改還在，`--resume` 照舊 | 沙箱要和 hare-core 在同一個節點、同一個 namespace；沒有個別的磁碟配額 |
| 每個 session 一個 PVC | 有磁碟配額，可以放在獨立的 namespace | 每個 PVC 都是一顆 Azure Disk，掛載較慢、要計費，而小型節點能掛的磁碟數很少 |
| `emptyDir` | 最快，有大小上限 | 沙箱一回收，沒提交的修改就消失，和 ADR 0009 的決定衝突 |

- 掛載的路徑和現在相同（`/workspace/<session_id>/repo`），session 檔記的 workspace、模型看到的路徑都不變。
- PVC 是 `ReadWriteOnce`，同一個節點上的多個 Pod 可以共用。目前只有一個節點，所以成立；多節點要等第 6 階段把 workspace 外部化。
- **代價要寫明**：一個 session 可以寫滿整個 PVC，讓別人的 clone 或寫入失敗。`/data` 是另一個 PVC，對話紀錄不受影響。ADR 0009 原本把磁碟配額排在第 5 階段，改到第 6 階段和 workspace 的保留期限一起做。
- **`HARE_SANDBOX=k8s` 時只接受 `repo`，不接受 `workspace` 路徑**，經 TCP 也一樣：任意路徑無法只掛給一個沙箱。恢復舊 session 時也套用同一條規則，而且比對的是**這個 session 自己的 `<HARE_CLONE_DIR>/<session_id>/repo`**，不是「在 `HARE_CLONE_DIR` 底下」：舊 session 可能記著 `/workspace` 或別人的 repo，照著掛載就會讓沙箱看到所有人的檔案。

### 3.4 hare-core 的 K8s 權限

- 專用的 ServiceAccount，`Role` 只有 namespace `hare` 裡 `pods` 的 `create`、`get`、`list`、`delete`（等待用輪詢，所以不需要 `watch`）。沒有 `pods/exec`、`secrets`，也沒有任何叢集層級的權限。
- **沙箱 Pod 不掛 ServiceAccount token**（`automountServiceAccountToken: false`）。
- **「能建立 Pod」等於「能掛載這個 namespace 的任何 Secret 與 PVC」。** 能這樣做的只有 hare-core，而它本來就持有這些資料，所以沒有多給它東西；但 namespace `hare` 不能再放別的服務的秘密。
- 沙箱不能放在獨立的 namespace：PVC 不能跨 namespace 掛載（3.3）。隔離靠 Pod 的設定、NetworkPolicy 與 PodSecurity `restricted`，不靠 namespace。
- 只用到 Pod 的四個操作，用既有的 `httpx` 直接呼叫 K8s API，不加 `kubernetes` 套件。ServiceAccount token 會輪替，每次都要重新讀檔。

### 3.5 沙箱的生命週期

| 時機 | 行為 |
|---|---|
| 建立 | 第一次有工具要在沙箱執行時才建立；只聊天的 session 不佔資源 |
| 等待 | 等 runner 回應，最多 `HARE_SANDBOX_START_TIMEOUT`；超過就刪掉 Pod，工具回錯誤 |
| 重用 | 同一個 session 的呼叫、subagent 都用同一個沙箱 |
| 閒置 | 超過 `HARE_SANDBOX_IDLE_MINUTES` 沒有呼叫就刪掉；session 仍然開著，下次呼叫再建立 |
| 關閉 session | 刪掉沙箱，workspace 保留 |
| 沙箱異常結束（記憶體不足、被驅逐） | 這次呼叫回錯誤並說明原因，下次呼叫建立新的。`restartPolicy: Never`，不讓 kubelet 自己重啟 |
| runner 沒有回應 | 超過指令逾時加上寬限時間，就刪掉整個 Pod。fork bomb 之後 runner 開不出新的行程（M30），只能刪 Pod |
| hare-core 正常關機 | 刪掉所有沙箱 |
| hare-core 當掉後在同一個 Pod 重啟 | 啟動時依 label 列出並刪掉所有沙箱，完成後才接受 session |
| hare-core 的 Pod 被刪除 | 沙箱帶有指向它的 `ownerReferences`，由 K8s 回收 |

- 達到 `HARE_SANDBOX_MAX` 時，先回收最久沒用、沒有指令在跑的沙箱；都在忙就回錯誤，說明目前已滿。
- 沙箱回收後，`HOME` 與 `/tmp` 的內容會消失（例如 `pip install --user` 裝的套件），只有 workspace 會留下。工具的說明要告訴模型。
- 判斷沙箱怎麼結束，看 Pod 的 `phase` 與 `reason`，再看容器的結束原因：被驅逐時，容器的狀態會是 `ContainerStatusUnknown`（M34）。
- **沙箱的狀態用新事件 `sandbox.changed` 告訴 client**：`starting`、`ready`、`failed`、`stopped`，後兩者附上原因。啟動中還沒有工具結果可以放，所以不能只靠工具結果；失敗的原因則兩邊都有，模型也要知道。
- **同一個 session 同時只建立一個**：平行的 subagent 等同一次啟動。其中一個取消不影響其他人，最後一個也取消時才放棄啟動並刪掉 Pod。建立的請求已經送出時，等它有結果再刪，否則刪除可能比建立先到。
- **等沙箱啟動的時間不算進工具的逾時**：`write_file` 只有 30 秒，等核准時沙箱被回收的話，重建就可能用完。逾時因此由執行介面計算，從沙箱就緒之後開始；沙箱這邊再多給 5 秒，正常的 runner 會先自己回報逾時，連這都沒有才算沒有回應，刪掉 Pod。
- **runner 開不出新行程時，會用專屬的錯誤碼告訴 hare-core**，hare-core 直接換掉沙箱，不必等逾時。
- **`ownerReferences` 的 UID 由 hare-core 啟動時查詢自己的 Pod 得到**（Pod 名稱就是 hostname）。同時依 label 刪掉殘留的沙箱；這些做完才開始接受連線，30 秒內做不到就結束，由 K8s 重啟。
- 執行期間也定期比對：帶有自己的 label 卻不認得的 Pod 一律刪掉，補上 K8s API 暫時連不上時沒刪成功的。

**考慮過 [`kubernetes-sigs/agent-sandbox`](https://github.com/kubernetes-sigs/agent-sandbox)。** 它用 CRD 提供沙箱與預熱池。這一階段的生命週期只有建立與刪除，自己呼叫 API 就夠，也少一個要維護的 controller。M27 量到約 2 秒，也不需要它的預熱池。

### 3.6 隔離與資源上限

- 安全設定和 hare-core 相同：非 root、唯讀根檔案系統、拿掉所有 capability、`seccompProfile: RuntimeDefault`、`enableServiceLinks: false`。PodSecurity `restricted` 會強制其中非 root、seccomp 與 capability 的部分。
- 可寫的只有 workspace、`HOME`、`/tmp`。後兩者是有大小上限的 `emptyDir`；超過時約 40 秒後才驅逐 Pod（M34），所以它是事後處理，不是即時的配額。
- **環境變數從零開始**：不從 hare-core 傳入任何既有的變數，包括 `HARE_BASH_ENV` 列出的；要給沙箱的變數只能寫在 chart 的 values。
- 資源的初始值：request 為 50m CPU、256 MiB，limit 為 1 CPU、1 GiB，同時最多 3 個。AKS 的節點只剩約 278m CPU 可以要（M29），各要 100m 時第三個會排不上去。CPU 不夠時依 request 的比例分配，hare-core 是 250m，所以會先分到。
- 沙箱用較低的 `PriorityClass`，節點記憶體不足時優先驅逐沙箱。同一個 `PriorityClass` 也讓 `ResourceQuota` 只計算沙箱，當作 `HARE_SANDBOX_MAX` 之外的第二道上限。
- **行程數上限要設在節點。** Pod 規格沒有這個欄位，[AKS 預設也不限制](https://learn.microsoft.com/en-us/azure/aks/custom-node-configuration)：
  - AKS：Terraform 的 `default_node_pool.kubelet_config.pod_max_pid`；kind：`KubeletConfiguration` 的 `podPidsLimit`，要重建叢集。初始值 1024，套用到節點上的每一個 Pod。
  - 不用 `ulimit -u`：它依 UID 計算，而 hare-core 和所有沙箱都是 `10001`，一個沙箱就能用完所有人的額度。
- **一般容器仍然共用節點的 kernel。** kernel 漏洞能突破這一層；VM 級的隔離（AKS 的 Kata）需要巢狀虛擬化，[目前的 B 系列節點不支援](https://learn.microsoft.com/en-us/azure/virtual-machines/basv2)。chart 保留 `sandbox.runtimeClassName`，換了節點就能打開。

### 3.7 網路

namespace `hare` 先加一條**套用到所有 Pod 的預設拒絕**，再各自放行。這樣即使哪個 Pod 少了 label，也不會變成完全開放。ADR 0012 延後的「所有 namespace 都擋 IMDS」，也因此先做到了 `hare` 這一個。

| 對象 | 連入 | 連出 |
|---|---|---|
| hare-core | Envoy 的 namespace → 7438（不變） | 原有的規則，加上沙箱的 7439 與 K8s API |
| 沙箱 | 只有 hare-core → 7439 | kube-dns，以及公開網路的 TCP 80、443；排除私有網段、IMDS、WireServer |

- **規則要在兩種 CNI 上都成立。** AKS 的 Cilium [不讓 `ipBlock` 比對 Pod 與節點的 IP](https://learn.microsoft.com/en-us/azure/aks/azure-cni-powered-by-cilium)，所以 hare-core 連沙箱一定要用 `podSelector` 放行；其他 CNI 可能會比對，所以沙箱的 `0.0.0.0/0` 一定要明確排除私有網段。只在其中一邊測過都不算數（M31）。
- **runner 確認規則已生效，才回報就緒。** Pod 剛啟動時有零點幾秒的空窗，這時的指令連得到 K8s API 與 IMDS（M31）。runner 啟動後反覆連一個「沒有規則時連得到、有規則時連不到」的位址，連不到了才開始接受指令；一直連得到，就在啟動逾時後結束，工具回錯誤。這樣也能發現 CNI 根本沒有執行 NetworkPolicy 的叢集，而不是默默失去這道防線。
  - **逾時或無法到達才算擋住，「拒絕連線」不算**：對方回了拒絕，代表封包到得了。名稱解析失敗也不算。要連續兩次擋住才算數，避免一次掉包就誤判。
  - 規則生效之前 runner 不開 port，所以 hare-core 看到的是「還連不上」，不需要另一種狀態。
  - 探測的位址依環境設定：kind 用 K8s API，AKS 用 IMDS（`169.254.169.254:80`）。AKS 的 K8s API 不能用，因為它一直連得到，沙箱會永遠不就緒。
  - 不能用叢集內的 Pod（例如在 hare-core 開一個專用 port）：kindnet 上，這種連線從一開始就被擋，這時 K8s API 還連得到，會誤判成規則已生效。
  - Cilium 上沒有量到空窗，但仍然檢查，才能發現規則沒有部署的情況。
- **AKS 的沙箱連得到 K8s API，這是接受的結果。** 它和網際網路上任何人一樣，只能連到這個公開位址；沙箱沒有 ServiceAccount token，不能用它做事。真正要擋的是憑證，所以 3.4 的「不掛 token」不能省。
- **資料外傳仍然擋不住**：沙箱連得到公開網路，模型可以把 repo 的內容送出去。遠端連線的 `bash`、`write` 上限因此維持 `ask`，有了沙箱也不放寬。
- 加分：網域白名單。沙箱只能連到一個 egress proxy，由 proxy 比對網域。AKS 內建的 FQDN 過濾要[另外付費](https://learn.microsoft.com/azure/aks/advanced-container-networking-services-overview)，不採用。即使做了，放行 `github.com` 仍然能外傳資料。

### 3.8 session 的擁有者

沙箱隔開了指令，但任何持有 token 的人現在都能對別人的 session 送 `turn.start`、回答核准、關閉它，等於借別人的 session 使用那個沙箱。

- **擁有者是一個名字，不是 `principal`。** `principal` 是 token 雜湊的前 8 碼，而 `make cloud-token` 每次都換新 token；直接綁它，輪替一次就再也接不回自己的 session。
- token 雜湊檔的一行從 `<雜湊>` 擴充成 `<雜湊> <名字>`。同一個名字可以有多個 token，輪替時不影響擁有者。沒有名字的舊格式仍然可用，名字就是 `principal`。
- `session.started` 記下擁有者。經 WebSocket 時，`session.*`、`turn.*`、`tool.approve` 只能用在自己的 session，總覽也只列出自己的。別人的 session 一律回 `SESSION_NOT_FOUND`，不透露它存在。
- 沒有記錄擁有者的舊 session，經 WebSocket 不能恢復，只能經 TCP。
- 本機 TCP 不受限制，留給管理使用：在 K8s 上，連得到它就代表已經有 K8s 的權限（ADR 0008）。
- **記憶也要分開。** 全域記憶會載入每個 session 的 system prompt；共用的話，一個人存下的內容會變成對另一個人的模型下的指示。經 WebSocket 建立的 session 使用 `<HARE_MEMORY_DIR>/owners/<名字>`。
- 理由與擋不住的情況見 [ADR 0014](../adr/0014-sessions-have-an-owner.md)。實作時另外決定：
  - 總覽每個擁有者各自編號 `seq`；共用的話，跳號會透露別人正在使用。
  - 記憶看 session 的擁有者，不看目前的連線，所以經 TCP 恢復別人的 session 時，用的仍是他的記憶。
  - 沒有設定 token 的 WebSocket 只能聽 loopback，和 TCP 一樣不受限制。
  - `make k8s-token`、`make cloud-token` 的名字是 `TOKEN_NAME`（預設 `default`），只換掉同名的 token；替 `default` 產生時，沒有名字的舊 token 也一起換掉，因為它們來自只有一位使用者的時候；替別人產生時不動它們，免得管理者自己被擋在外面。
- **OIDC 延到第 6 階段。** ADR 0008、0010 把它排在第 5 階段，但它解決的是「怎麼發身分」，和沙箱無關；有了擁有者的概念之後，OIDC 只是換一個名字的來源。

### 3.9 上線順序

chart 的改動合併到 `main` 就會部署，但新的映像要等更新 digest 的 PR 合併。兩者不同步時，新 chart 會配上沒有 runner 的舊映像。

所以 chart 的 `sandbox.enabled` 預設是 `false`，順序是：合併 `src/` 與 chart → 合併 digest PR → 用另一個 PR 在 `deploy/envs/aks/hare-core.yaml` 打開。出問題時 revert 最後那個 PR，指令就回到 hare-core 的 Pod 裡執行。

**上線後的演練發現，當時的 chart 光靠 revert 不夠。** chart 關閉沙箱時不寫 `serviceAccountName`，但更新執行中的 StatefulSet 時，Kubernetes 會用舊欄位 `serviceAccount` 把值補回來。那個 ServiceAccount 已經被 Argo CD 刪除，所以新的 Pod 建立不了，hare-core 停擺（[Issue 44](https://github.com/SeafoamHare/hare_code/issues/44)）。現在關閉時明確寫 `serviceAccountName: default`，revert 才真的可用。事前只比對了 chart 的渲染結果，看不出這種只在更新時發生的問題，所以 `make k8s-smoke` 多了第 18 項：在執行中的叢集上關閉沙箱。

帶名字的雜湊檔（3.8）也有順序：舊映像把它當成格式錯誤而拒絕啟動。所以要等新映像上線，才能用 `make cloud-token` 產生帶名字的 token；之後若要退回舊映像，得先換回沒有名字的 token。

### 3.10 設定

| 環境變數 | 預設 | 意義 |
|---|---|---|
| `HARE_SANDBOX` | `off` | `off`：在 hare-core 的行程裡執行；`k8s`：每個 session 一個 Pod |
| `HARE_SANDBOX_TEMPLATE` | 空白 | Pod 範本的路徑（JSON，不必多加 YAML 套件），由 chart 以 ConfigMap 掛載；映像、資源與安全設定都寫在裡面，不寫死在程式裡。要有名為 `sandbox` 的容器與名為 `workspace` 的 volume；名稱、label、token、掛載與 `ownerReferences` 由程式填入 |
| `HARE_SANDBOX_MAX` | `3` | 同時存在的沙箱數（M29） |
| `HARE_SANDBOX_START_TIMEOUT` | `60`（秒） | 實測約 2 秒（M27）；留時間給第一次下載映像 |
| `HARE_SANDBOX_NETWORK_PROBE` | 空白 | runner 用來確認網路規則已生效的 `host:port`（3.7）；空白時拒絕啟動沙箱 |
| `HARE_SANDBOX_IDLE_MINUTES` | `15` | 閒置多久回收 |

runner（`hare-sandbox`）只讀環境變數，由 5.4 寫進 Pod。`HARE_SANDBOX_START_TIMEOUT` 與 `HARE_SANDBOX_NETWORK_PROBE` 同上，另外有：

| 環境變數 | 預設 | 意義 |
|---|---|---|
| `HARE_SANDBOX_TOKEN` | 必填 | 這個沙箱專用的 token |
| `HARE_SANDBOX_WORKSPACE` | 必填 | session 的 repo |
| `HARE_SANDBOX_SESSION` | `sandbox` | session 的 id，用在 `HARE_BASH_RUN` 與 log |
| `HARE_SANDBOX_HOST`、`HARE_SANDBOX_PORT` | `0.0.0.0`、`7439` | 聽哪裡 |
| `HARE_BASH_ENV` | 空白 | 和 hare-core 的意義相同，但指的是沙箱自己的環境變數 |

5.3 只有 runner 與送出呼叫的實作，`HARE_SANDBOX` 與建立 Pod 在 5.4 加入；在那之前，使用者沒有辦法打開沙箱。

## 4. 要新增和修改的檔案

```text
src/hare_code/
  agent/tools/executor.py            執行介面與本機的實作
  sandbox/protocol.py                hare-core 與 runner 之間的訊息
  sandbox/runner.py                  hare-sandbox：在沙箱裡執行工具
  sandbox/probe.py                   確認網路規則已生效
  sandbox/client.py                  把工具呼叫送到沙箱的實作
  sandbox/pods.py                    以 httpx 呼叫 K8s API
  sandbox/template.py                讀取 Pod 範本，填入一個沙箱的資料
  sandbox/manager.py                 每個 session 的沙箱：建立、回收、上限、孤兒
deploy/charts/hare-core/templates/
  rbac.yaml                          ServiceAccount、Role、RoleBinding
  sandbox.yaml                       Pod 範本的 ConfigMap、PriorityClass、ResourceQuota
docs/adr/0013-run-commands-in-a-sandbox-pod.md
docs/adr/0014-sessions-have-an-owner.md
```

修改：
- 程式：`agent/tools/`（`base.py`、`registry.py` 與每個工具）、`agent/mcp/adapter.py`、`agent/skills.py`、`agent/runner.py`、`agent/events.py`、`agent_setup.py`、`config.py`、`core/app.py`、`core/auth.py`、`core/server.py`、`core/dispatch.py`、`core/forwarder.py`、`core/sessions.py`、`cli/commands/chat.py`、`pyproject.toml`（`hare-sandbox` 指令）。
- 部署：chart 的 `statefulset.yaml`、`networkpolicy.yaml`、`values.yaml`，`deploy/kind/cluster.yaml`、`cluster-smoke.yaml`，`deploy/envs/aks/hare-core.yaml`，`infra/aks/main.tf`。
- 腳本與文件：`scripts/smoke-k8s.sh`、`smoke-cloud.sh`、`new_token.py`、`k8s-token.sh`、`cloud-token.sh`、`WIRE_PROTOCOL`、RUNBOOK、README、[總計畫](cloud-native.md)，以及 ADR 0006 到 0010、0012 的修訂。

## 5. 工作清單

依序做，分支名稱標在標題後面，一個分支一個 PR。5.0 和 5.1 共用 `C5-0`，5.3 到 5.6 共用 `C5-2`，其他各自一個；分支的編號連續，所以和節的編號不同。5.2、5.3、5.5 在本機就能測，不需要叢集。

幾個分法的理由：
- **5.0 與 5.1 共用一個分支**：兩節都只改這份計畫，實測完再合併，`main` 上的計畫就是驗證過的版本。
- **5.2 不和 5.3 合併**：5.2 靠「既有測試幾乎不用改」證明行為沒變，混進新功能就看不出來。
- **5.3 到 5.6 共用一個分支**：5.3、5.4、5.6 合起來才是能用的沙箱，5.5 又和 5.4 改同一段流程。一起合併，要上線的 digest PR 也只有一個。代價是 PR 很大，所以每一節各自 commit，訊息標上節的編號（例如 `phase 5, 5.4`），審查時一節一節看；每一節的驗收通過，才開始下一節。
- **5.5 排在 5.6 之前，不和 5.4 平行做**：5.4 與 5.5 都會改 `core/sessions.py` 建立與恢復 session 的流程；兩個功能都進了映像才上線，只需要一輪。
- **5.6 的 chart 和驗收腳本一起合併**：5.4 只用假的 K8s API 測過，沙箱第一次在叢集裡真的執行就是在這裡。chart 合併到 `main` 就會部署，所以要先由 PR 上的 `make k8s-smoke` 證明隔離有效。
- **5.7 的 PR 只打開開關**：出問題時才能單獨 revert（3.9）。

### 5.0 收尾第 4 階段（`docs/C5-0-plan`）

- [x] 合併 [PR 33](https://github.com/SeafoamHare/hare_code/pull/33)（AKS 的新 token 存成檔案）。5.5 也會改 `cloud-token.sh`，先合併可以避免衝突。
- [x] 把 `terraform` 設為 `main` 的必要檢查（第 4 階段 5.3 留下的）。
- [x] 提交這份計畫，等 5.1 的結果填回後一起合併。

### 5.1 實測（`docs/C5-0-plan`，和 5.0 同一個 PR）

- [x] kind：M27、M28、M30 到 M35（2026-12-23）。設計因此多了一項：runner 要先確認網路規則已生效（3.7）。
- [x] AKS：M27 到 M32（2026-12-23）。改了三處：沙箱的 CPU request（3.6）、探測的位址依環境設定（3.7）、接受沙箱連得到 AKS 的 K8s API（3.7）。
      - 任何一項不成立時，先改這份文件，再動手。

### 5.2 抽出執行介面（`refactor/C5-1-executor`，不改行為）

- [x] 先寫 [ADR 0013](../adr/0013-run-commands-in-a-sandbox-pod.md)：為什麼一個 session 一個 Pod、為什麼檔案工具也要移、為什麼不用 `exec` API、hare-core 的 K8s 權限、擋得住什麼和擋不住什麼。
- [x] 工具呼叫改經執行介面，只有本機的實作；`subject` 改成非同步（[PR 35](https://github.com/SeafoamHare/hare_code/pull/35)，自動出現的 digest PR 是 [PR 36](https://github.com/SeafoamHare/hare_code/pull/36)）。
      - 驗收：`make verify` 全部通過。既有測試只改和 `subject` 有關的：直接呼叫它的單元測試，以及 `test_approval.py` 裡假工具的 `subject`（改成 `async def`）。
      - 驗收：這是第一個改到 `src/` 的 PR，合併之後要自動出現 digest PR。行為沒變，適合先走一次這條路；合併 digest PR、走到新映像上線需要 AKS 開著，最晚在 5.7 完成。
      - 使用者輸入 `/<skill 名稱>` 的路徑（3.1）這一節不動，5.3 處理。

### 5.3 runner（`feat/C5-2-runner`）

- [x] `hare-sandbox` 與把呼叫送過去的實作。測試把 runner 當成本機的子行程，不需要叢集。
      - 驗收：既有的 bash 與檔案工具測試，對本機與 runner 兩種實作各跑一次，結果相同。bash 的測試原本直接呼叫 `bash()`，要改成經執行介面；檔案工具的測試在單元測試裡，整合測試用 runner 再跑同一份。只和本機實作內部有關的（例如替換 event loop 的函式）不重跑。
      - 驗收：取消 turn、逾時、連線中斷之後，runner 裡沒有殘留的行程。
      - 驗收：沒有 token 或 token 錯誤時被拒絕。
      - 驗收：探測的位址一直連得到時，runner 不接受指令；沒有設定位址時也一樣（3.7）。
      - 驗收：runner 回傳格式錯誤或超過上限的訊息時，工具回錯誤，hare-core 與 session 照常運作。
      - 驗收：核准之後、寫入之前檔案變了，`write_file` 仍然拒絕寫入。
      - 驗收：hare-core 的 log 有每個送到沙箱的指令，內容來自 hare-core 自己。
- [x] 每個工具聲明在哪裡執行；使用 runner 時，hare-core 停用在沙箱執行的實作（3.1）。
      - 驗收：使用 runner 時，在 hare-core 的行程裡直接呼叫 `bash` 或檔案工具的實作會報錯，也沒有 `bash_guard` 行程。
      - 驗收：沒有聲明在哪裡執行的工具，使用 runner 時回錯誤，不會執行。
      - 驗收：runner 回報假的指令內容時，`bash` 的拒絕規則與核准畫面不受影響。
      - 驗收：沒有使用 runner 時，既有的測試照常通過。
- [x] 使用者輸入 `/<skill 名稱>` 時，專案的 skill 也經執行介面讀取（3.1）。`AgentRunner.start_turn` 現在是同步函式，讀取沙箱要等待，所以它和呼叫它的地方都要調整。它現在靠「檢查和開始之間沒有 `await`」保證同時只有一個 turn，改成非同步之後，讀 skill 之前要先佔住位置。
      - 驗收：使用 runner 時，輸入 `/<skill 名稱>` 不會讓 hare-core 的行程讀專案的 `SKILL.md`；全域的 skill 仍由 hare-core 讀取。
      - 驗收：skill 讀不到時，仍然回錯誤而且不開始新的 turn。
      - 驗收：讀 skill 的期間，第二個 `turn.start` 得到 `TURN_IN_PROGRESS`；取消或關閉 session 會停止讀取，不開始 turn。
      - 驗收：專案的 `SKILL.md` 連結到 `read_file` 拒絕規則擋下的檔案時，使用 runner 也一樣被拒絕。

### 5.4 沙箱的生命週期（`feat/C5-2-runner`，和 5.3 同一個 PR）

- [x] 呼叫 K8s API、建立與回收、數量上限、孤兒清理（3.4、3.5）。單元測試用假的 K8s API。
      - 驗收：只聊天的 session 不建立 Pod；連續兩次呼叫用同一個 Pod。
      - 驗收：建立到一半時取消 turn 或關閉 session，不留下 Pod。
      - 驗收：K8s API 連不上時工具回錯誤，指令沒有在 hare-core 裡執行。
      - 驗收：`HARE_SANDBOX=k8s` 時，`workspace` 路徑經 TCP 也被拒絕。
- [x] 沙箱還在啟動時，輸入 `/<專案的 skill>` 仍能取消（5.3 實作時發現）。hare-core 處理完一個請求才讀同一條連線的下一個，而 `turn.start` 要等 skill 讀完才回覆，所以同一個 client 送的 `turn.cancel` 會排在後面；從另一條連線取消則有效。client 等回覆的預設時間也只有 5 秒，第一次下載映像時會超過。
      - 做法：`turn.start` 等待時，伺服器繼續讀同一條連線的下一個請求，回覆等有結果再送（JSON-RPC 的回覆本來就用 id 對應，不必照順序）；client 對帶有 `skill` 的 `turn.start` 不設期限。考慮過立即回覆、失敗時再送 `turn.failed`，但那會推翻 5.3「skill 讀不到就不開始 turn」。
      - 驗收：沙箱啟動中，用同一條連線取消，不必等沙箱就緒就生效，而且不開始 turn。
      - 驗收：沙箱啟動超過 5 秒時，client 不會把已經開始的 turn 顯示成失敗。
- 5.4 只用假的 K8s API 測過，整合測試裡每個 Pod 是一個真的 `hare-sandbox` 行程。真的叢集留到 5.6：那時才有 RBAC、範本與 NetworkPolicy。

### 5.5 session 的擁有者（`feat/C5-2-runner`，和 5.3 同一個 PR）

- [x] 先寫 [ADR 0014](../adr/0014-sessions-have-an-owner.md)：為什麼綁名字而不是 `principal`、為什麼記憶要分開、為什麼 OIDC 延後。
- [x] 雜湊檔加上名字、session 記下擁有者、記憶分開（3.8）；`make k8s-token`、`make cloud-token` 可以指定名字。
      - 驗收：兩個名字的 token 互相看不到、操作不了對方的 session，也不能替對方回答核准。
      - 驗收：同一個名字換了新 token，仍然能恢復自己的 session。
      - 驗收：舊格式的雜湊檔照常可用。
      - 驗收：一個人存的全域記憶，不會出現在另一個人的 system prompt。

### 5.6 Chart、網路、節點與驗收腳本（`feat/C5-2-runner`，和 5.3 同一個 PR）

- [x] RBAC、Pod 範本、`PriorityClass`、`ResourceQuota`、NetworkPolicy，以 `sandbox.enabled` 開關，預設關閉（3.9）。實作時決定：
      - `ResourceQuota` 的 Pod 數是 `sandbox.max` 的兩倍。配額在 Pod 消失之後才釋放，設成剛好相等時，回收一個再建立一個可能被拒絕。
      - 沙箱用 `podAffinity` 限定和 hare-core 同一個節點（3.3），所以不會排到掛不上 PVC 的節點。
      - 打開沙箱卻關掉 `networkPolicy.enabled` 時，chart 直接報錯：沒有規則，沙箱永遠不會就緒。
      - 給模型指令的變數寫在 `sandbox.env`，chart 同時把名稱填進 `HARE_BASH_ENV`。
      - `PriorityClass` 不屬於任何 namespace，所以名稱帶上 namespace。
      - 已在拋棄式 kind 叢集手動測過（2026-12-23）：關閉時 chart 的輸出和之前逐字相同；打開時三個 session 同時在各自的沙箱執行，沙箱連不到 hare-core、K8s API 與 IMDS。AKS 在 5.7 驗收。
- [x] kind 與 AKS 的行程數上限，都是 1024，只寫在設定檔裡：既有的 kind 叢集要重建才有，AKS 在 5.7 套用。
      - 驗收：`sandbox.enabled: false` 時，chart 產生的 StatefulSet 和第 4 階段相同，沒有 ServiceAccount token。
      - 驗收：打開之後，`kubectl auth can-i` 顯示 hare-core 只能操作 namespace `hare` 的 Pod，不能讀 Secret，也不能 `exec`。檢查 `exec` 要用 `--subresource=exec`：寫成 `pods/exec` 會被當成名叫 `exec` 的 Pod，永遠顯示 `yes`。
- [x] `scripts/smoke-k8s.sh` 打開 `sandbox.enabled`，並修改既有的項目：
      - 第 1 項不再要求 hare-core 沒有 ServiceAccount token，改成檢查它的權限範圍。
      - 第 2、7 項的 `--workspace /workspace` 改用 `--repo`；第 6、7 項的指令改在沙箱裡檢查。
      - 第 10 項從另一個 namespace 多測 7437。第 3 項的 Pod 和 hare-core 在同一個 namespace，打開沙箱後它自己就連不出去，證明不了 hare-core 那一側的規則。
- [x] `scripts/smoke-k8s.sh` 新增五項（2026-12-23 在本機的 kind 通過，全部 17 項約 4 分鐘）：
      - 第 13 項：兩個 session 的沙箱互相看不到檔案，也連不到對方。
      - 第 14 項：沙箱裡讀不到 LLM 金鑰、token 雜湊、ServiceAccount token；連不到 hare-core 的 7437 與 7438、IMDS；kind 上也連不到 K8s API（AKS 連得到，見 3.7）。
      - 第 15 項：一個沙箱跑 fork bomb，另一個用光記憶體，期間第三個 session 完成一輪對話，hare-core 沒有重啟。
      - 第 16 項：刪掉沙箱之後，下一個指令在新的沙箱執行，沒提交的修改還在。
      - 第 17 項：`rollout restart` 與 `SIGKILL` hare-core 之後，沒有殘留的沙箱。
      - 第 18 項在 5.7 的回滾演練之後才加：在執行中的叢集上關閉沙箱，hare-core 會回來，指令在它自己的 Pod 裡執行（3.9）。
- [x] `scripts/smoke-cloud.sh` 加上沙箱的隔離檢查，5.7 上線時才在 AKS 上執行。
      - `main` 上的 `sandbox.enabled` 還沒打開時，這一項顯示 `SKIPPED`，其餘照常。
      - 它也檢查節點的行程數上限，但不跑 fork bomb：那是線上的叢集，5.7 另外跑一次。
      - 合併前只把腳本指到拋棄式 kind 叢集試過；AKS 在 5.7 跑過。
      - 驗收：這個 PR 的 `k8s` 檢查通過，包含新增的五項。

### 5.7 上線（`chore/C5-3-enable-sandbox`，只打開 `sandbox.enabled`）

需要開發者操作，依 3.9 的順序：

- [x] 合併 digest PR，讓含有 5.2 到 5.5 的映像上線（[PR 36](https://github.com/SeafoamHare/hare_code/pull/36)）。
      - 驗收：改 `src/` 的 PR 合併之後，自動出現 digest PR，一路走到新映像上線。這是第 4 階段 5.7 留下、還沒一次走完的那一項。（通過：[PR 40](https://github.com/SeafoamHare/hare_code/pull/40) 合併後約 1 分鐘，Release 自動開出 [PR 41](https://github.com/SeafoamHare/hare_code/pull/41)，合併後新映像上線）
- [x] 套用 AKS 的行程數上限。會換掉節點，約 9 分鐘，期間 hare-core 會重啟（M30）；環境平常是拆掉的，跟著下一次 `make cloud-up` 建立就不必輪替。（通過：重建時一起套用，kubelet 的 `podPidsLimit` 是 1024）
- [x] 用這個分支的 PR，在 `deploy/envs/aks/hare-core.yaml` 打開 `sandbox.enabled`（[PR 39](https://github.com/SeafoamHare/hare_code/pull/39)）。
      - 驗收：AKS 上 `make cloud-smoke` 通過；fork bomb 的檢查也在 AKS 上跑過一次。（通過，2026-12-24）
        - `make cloud-smoke` 第一次失敗，原因在 client：輸入來自管線的 `hare chat` 在等下一行時不回應 ping，連線被切斷。PR 40 修正後，七項全部通過。
        - fork bomb：沙箱停在 1020 個行程，節點的行程數從 940 增加到約 1960。期間 `hare ping` 5 次都成功，最慢 1.97 秒；另一個 session 照常執行指令；hare-core 沒有重啟。刪除那個沙箱花了 2.5 秒。
      - 驗收：revert 打開沙箱的 PR，指令回到 hare-core 的 Pod 裡執行，再重新打開。（第一次失敗，修正後通過，2026-12-24）
        - [PR 42](https://github.com/SeafoamHare/hare_code/pull/42) 關閉沙箱後，hare-core 停擺約 33 分鐘，資料沒有遺失。原因見 3.9 與 [Issue 44](https://github.com/SeafoamHare/hare_code/issues/44)。
        - [PR 43](https://github.com/SeafoamHare/hare_code/pull/43) 修正 chart 並合併後，hare-core 自動恢復。這時 8 個沙箱資源都已刪除，`make cloud-smoke` 通過（沙箱那一項是 `SKIPPED`），指令執行時沒有建立沙箱。
        - [PR 45](https://github.com/SeafoamHare/hare_code/pull/45) 重新打開沙箱，`make cloud-smoke` 七項全部通過。
- [x] 產生帶名字的 token（新映像上線之後才能做，3.9）。不必另外執行 `make cloud-token`：環境是用新版的腳本重建的，`make cloud-up` 產生的 token 已經帶有名字 `default`。

### 5.8 文件（`docs/C5-4-phase5`）

- [x] ADR 0013、0014 改為「已採用」，只留決定、理由與影響，實作細節寫在這份計畫；修訂 ADR 0004、0006 到 0010、0012 裡「等第 5 階段」的說法。
- [x] RUNBOOK：查看與刪除沙箱、調整上限、沙箱起不來時怎麼查、關閉沙箱之後 hare-core 沒有回來時怎麼查。替使用者產生 token 在 5.5 已經寫好。
- [x] README 的架構圖與[總計畫](cloud-native.md)的狀態。

## 6. 完成的定義

1. 模型的 `bash` 與檔案工具都在 session 自己的沙箱 Pod 執行；hare-core 裡的實作已停用，沙箱起不來時回錯誤，不會退回 hare-core 裡執行。
2. 兩個 session 互相看不到檔案，也連不到對方的沙箱。
3. 沙箱裡讀不到 hare-core 的任何金鑰，連不到 hare-core 與 IMDS，也沒有能操作 K8s API 的憑證。
4. 一個沙箱跑 fork bomb 或用光記憶體時，hare-core 與其他 session 照常運作。
5. 沙箱被刪除後能重建，沒提交的修改還在；session 關閉、hare-core 重啟後沒有殘留的沙箱。
6. 持有不同名字 token 的人，看不到也操作不了對方的 session；輪替 token 不影響自己的 session。
7. `hare chat --local` 與 compose 的行為不變。
8. PR 上的檢查都通過，AKS 上驗收過；ADR 0013、0014、RUNBOOK、README 都更新。

八項都已達成，驗收紀錄在第 5 節。還沒驗證或還沒做的：

- 兩個不同名字的 token 只在測試裡驗證過（5.5）；AKS 上目前只有 `default` 一個名字。
- 沙箱用光記憶體只在 kind 驗證過（`make k8s-smoke` 第 15 項），AKS 沒有重測。
- 驗收腳本用的都是假的 LLM，沒有用真的模型驗收過沙箱。
- hare-core 停擺時重新打開沙箱，理論上也能恢復，但沒有在停擺的狀態下測過（3.9）。
- hare-core 停擺時沒有告警，演練中的停擺是主動查看才發現的。這屬於第 6 階段可觀測的範圍，還沒安排。
- 等待沙箱啟動時 log 要寫什麼、要不要改掉輪詢，還在 [Issue 37](https://github.com/SeafoamHare/hare_code/issues/37) 討論。

## 7. 風險

| 風險 | 怎麼處理 |
|---|---|
| 抽介面時改壞既有的工具 | 5.2 只重構；同一組測試之後對兩種實作各跑一次 |
| 沙箱啟動太慢，第一個指令要等很久 | kind 約 1.5 秒、AKS 約 2 秒（M27）；上線後在 AKS 約 3 秒，多的是每秒查詢一次 Pod 的間隔。不能接受時再做預熱池 |
| 回滾時才發現退路不能用 | 真的發生過（3.9）。`make k8s-smoke` 第 18 項在 CI 檢查；處理方式寫在 RUNBOOK |
| 節點放不下 hare-core、平台元件加上多個沙箱 | M29 決定數量；`PriorityClass` 讓沙箱優先被驅逐 |
| NetworkPolicy 在 kind 通過、在 AKS 不成立，或相反 | M31；兩邊的 smoke 都檢查 |
| hare-core 被攻破後，用 K8s 權限建立任意 Pod | 權限只限一個 namespace 的 Pod；PodSecurity `restricted` 擋下特權與 hostPath；預設拒絕的 NetworkPolicy 也套用到這些 Pod |
| 殘留的沙箱佔滿資源 | 三層清理：正常關機、啟動時掃描、`ownerReferences` |
| 沙箱寫滿共用的 workspace PVC | 這一階段擋不住（3.3）；錯誤訊息說明磁碟不足，清理寫在 RUNBOOK |
| 模型把 repo 的內容送到外部 | 這一階段擋不住（3.7）；遠端上限維持 `ask` |
| 透過 kernel 漏洞逃出容器 | 這一階段擋不住（3.6）；非 root、seccomp、無 capability 縮小攻擊面，保留 `runtimeClassName` |
| MCP server 仍在 hare-core 的 Pod 裡，讀得到金鑰與 K8s 權限 | 設定只來自 `/etc/hare`，預設沒有任何 server；寫進 ADR 0013 |

## 8. 面試能講的點

- 為什麼一個 session 一個 Pod：核准只能擋下看得出來的危險，沙箱限制的是核准之後會發生什麼。
- 只移 `bash` 為什麼不夠：檢查路徑與開檔之間的空隙（TOCTOU），會讓有金鑰的行程替攻擊者讀檔。
- 為了隔離指令，反而第一次給 hare-core K8s 權限：怎麼把範圍縮到最小，以及「能建立 Pod」實際上代表什麼。
- fork bomb 的防線在節點而不在 Pod；`ulimit -u` 在所有 Pod 共用一個 UID 時為什麼會適得其反。
- 同一份 NetworkPolicy 在不同 CNI 上的意義不同，所以兩邊都要實測；而且 Pod 啟動後有零點幾秒還沒套用，所以由沙箱自己確認規則生效才開始工作。
- 擁有者為什麼不能是 token 的雜湊：身分要比憑證活得久。
- 回滾要真的演練：渲染結果完全正確的 revert，仍然讓服務停擺 33 分鐘。Git 描述的是目標狀態，叢集怎麼走到那裡是另一回事。
- 誠實的邊界：共用 kernel、資料外傳、共用磁碟這三件事還擋不住，以及各自要付出什麼代價才擋得住。
