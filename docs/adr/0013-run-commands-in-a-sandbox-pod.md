# ADR 0013：模型的指令在每個 session 自己的沙箱 Pod 裡執行

- 狀態：已採用（第 5 階段計畫 5.2 到 5.7 實作，2026-12-24 在 AKS 上線）
- 日期：2026-12-23

## 背景

到第 4 階段為止，所有 session 的指令都跑在 hare-core 自己的 Pod 裡，用同一個 UID `10001`（[ADR 0007](0007-run-hare-core-on-kubernetes.md)）。
防止模型做壞事的只有使用者核准（[ADR 0004](0004-tool-permission-model.md)）。核准擋得下看得出來的危險，管不到同意之後指令實際做了什麼：

- 讀 `/proc/*/environ`，拿到 LLM 金鑰。
- 連 `127.0.0.1:7437`，以 TCP 的權限建立不用核准的 session，繞過遠端的上限（[ADR 0010](0010-remote-connections-have-a-permission-cap.md)）。
- 讀寫別的 session 的 repo、對話紀錄和記憶。
- 用 fork bomb 或用光記憶體，拖垮所有 session。

[ADR 0006](0006-run-hare-core-in-a-container.md)、0007、0010 和 [0012](0012-hare-core-on-the-public-internet.md) 都把這類情況列為擋不住，留給第 5 階段的沙箱。

## 決定

1. **每個 session 有自己的沙箱 Pod；hare-core 決定一個呼叫能不能執行，沙箱負責執行。**
   LLM 迴圈、權限規則、核准與稽核 log 留在 hare-core，沙箱不知道什麼是核准。
   金鑰、token 雜湊和 `/data` 都不進沙箱；沙箱只掛載自己 session 的 repo，環境變數也從零開始，不繼承 hare-core 的。
   同一個 session 的 subagent 共用一個沙箱，因為它們本來就在同一個 workspace 工作。

2. **讀寫 workspace 的工具也移進沙箱，不只是 `bash`。**
   檔案工具先解開路徑、確認在 workspace 裡，再開檔。模型的指令若能同時改同一個目錄，就能在兩步之間把檔案換成指向 `/proc/self/environ` 或 `/data` 的符號連結，讓持有金鑰的 hare-core 替它讀出來（TOCTOU）。
   所以規則是：**session 的沙箱存在期間，hare-core 不碰那個 session 的 workspace。**
   權限規則需要的實際路徑、核准畫面的 diff，以及專案的 skill，也都經由沙箱讀取。

3. **hare-core 透過一個執行介面呼叫工具，沙箱裡由同一個映像的 `hare-sandbox` 接收。**
   介面以一個工具呼叫為單位，有「在本行程執行」和「送到沙箱」兩種實作。本機的 hare-core、`hare chat --local` 和 compose 用前者，行為不變。
   連線沿用 WebSocket 與 JSON-RPC，每個沙箱有自己的隨機 token：NetworkPolicy 依賴 CNI，不能是唯一的防線（ADR 0007、[0008](0008-websocket-and-token-auth.md)）。

4. **沙箱回傳的一切都是不可信的資料。**
   模型的指令和 `hare-sandbox` 用同一個 UID，能干擾它。hare-core 驗證回應的格式與大小，不對就當成工具失敗；log 裡的指令內容由 hare-core 自己記，不採信沙箱回報的版本。

5. **沙箱不能用時，工具回錯誤，不退回 hare-core 的 Pod 裡執行。** 自動退回等於在最需要隔離的時候悄悄拿掉它。

6. **hare-core 第一次有 K8s 權限，只限 namespace `hare` 的 Pod。**
   - 專用的 ServiceAccount 只能對 `pods` 做 `create`、`get`、`list`、`delete`；沒有 `pods/exec`、`secrets`，也沒有叢集層級的權限。
   - 沙箱 Pod 不掛 ServiceAccount token。
   - **能建立 Pod，就等於能使用這個 namespace 裡的任何 Secret、PVC 和 ServiceAccount。** 這裡的 Secret 與 PVC 本來就是 hare-core 的，所以沒有多給它資料；代價是 namespace `hare` 從此不能放別的服務的秘密，或權限更高的 ServiceAccount。

7. **沙箱沿用 hare-core 的 `workspace` PVC，以 `subPath` 只掛載自己的 repo。**
   沙箱回收後，沒提交的修改還在，`--resume` 照舊（[ADR 0009](0009-workspace-from-git.md)）。
   PVC 不能跨 namespace 掛載，所以沙箱和 hare-core 在同一個 namespace；隔離靠 Pod 的設定、NetworkPolicy 與 PodSecurity `restricted`，不靠 namespace。

8. **行程數上限設在節點，不用 `ulimit -u`。**
   Pod 規格沒有這個欄位。`ulimit -u` 依 UID 計算，而 hare-core 和所有沙箱都是 `10001`，一個沙箱就能用完所有人的額度。

生命週期、資源數字、網路規則與設定名稱見[第 5 階段計畫](../design/cloud-native-phase5.md)第 3 節。關鍵的假設已在 kind 與 AKS 上實測（計畫第 1 節）。

## 擋得住什麼、擋不住什麼

這是打開沙箱（`HARE_SANDBOX=k8s`）時的樣子，AKS 從 2026-12-24 起是這樣。沒有打開時（chart 的預設、compose、本機），ADR 0006、0007、0010、0012 的表仍然成立。

| 情況 | 擋得住嗎 | 靠什麼 |
|---|---|---|
| 模型的指令讀到 LLM 金鑰、token 雜湊或 ServiceAccount token | 擋得住 | 沙箱裡沒有這些東西；不同的 Pod，看不到 hare-core 的 `/proc` |
| 用符號連結讓 hare-core 代讀金鑰 | 擋得住 | 沙箱存在期間，hare-core 不碰 workspace |
| 模型的指令連 `127.0.0.1:7437`，建立不用核准的 session | 擋得住 | 沙箱的 `127.0.0.1` 是它自己的；hare-core 的 TCP 只聽自己 Pod 的 loopback |
| 一個 session 的指令讀寫另一個 session 的檔案 | 擋得住 | `subPath` 只掛載自己的 repo |
| 沙箱連到其他沙箱 | 擋得住 | NetworkPolicy，加上每個沙箱各自的 token |
| 沙箱經 IMDS 拿到節點的身分 | 擋得住 | NetworkPolicy；`hare-sandbox` 確認規則生效後才接受指令 |
| fork bomb 或用光記憶體拖垮其他 session | 擋得住 | 節點的 Pod 行程數上限、沙箱的記憶體上限 |
| 被干擾的沙箱回報假的路徑或 diff | **擋不住** | 要先有一個惡意指令被執行。之後這個 session 的檔案規則和核准畫面都不可信；能改到的仍然只有它自己的 workspace |
| 模型把 repo 的內容傳到外部 | **擋不住** | 沙箱要連公開網路才能裝套件、用 git。遠端的 `bash`、`write` 上限因此維持 `ask` |
| 一個 session 寫滿共用的 workspace PVC | **擋不住** | `subPath` 沒有個別配額。`/data` 是另一個 PVC，對話紀錄不受影響 |
| 利用 kernel 漏洞逃出容器 | **擋不住** | 和節點共用 kernel；非 root、seccomp、沒有 capability 只能縮小攻擊面 |
| hare-core 本身被攻破 | **擋不住** | 它持有金鑰，也能建立 Pod。權限只限一個 namespace，PodSecurity 擋下特權與 hostPath |
| MCP server 讀到金鑰與 K8s 權限 | **擋不住** | 它仍在 hare-core 的 Pod 裡。設定只來自 `/etc/hare`，預設沒有任何 server |
| 持有 token 的人操作別人的 session，借用他的沙箱 | **這份 ADR 不處理** | session 的擁有者見 [ADR 0014](0014-sessions-have-an-owner.md) |

**所以沙箱限制的是核准之後會發生什麼，不能取代核准。**

## 考慮過的其他做法

- **所有 session 共用一個沙箱 Pod**：能保護 hare-core 的金鑰，也省資源，但 session 之間仍然看得到彼此的檔案，一個 fork bomb 也會影響所有人。
- **每個指令一個 Pod**：隔離最強，但每個呼叫都要多等約 2 秒；指令寫在 `/tmp` 或 `HOME` 的東西，下一個呼叫也看不到。
- **在 hare-core 的 Pod 裡用 bubblewrap 隔離**：不需要 K8s 權限，也不用等 Pod 啟動。但它要建立 user namespace，和這個 Pod 的 seccomp、無 capability 設定衝突；資源上限也還是和 hare-core 共用。
- **用 K8s 的 `exec` API 執行指令，不寫 `hare-sandbox`**：少一個元件，但 hare-core 要有 `pods/exec`，等於能在這個 namespace 的任何 Pod 裡執行指令；而且連線中斷時不保證指令會停，逾時與行程群組都要重做一次。
- **只移 `bash`，檔案工具留在 hare-core**：改動較小，但有第 2 點的 TOCTOU。也可以改寫每個檔案工具的開檔方式來防，但每個工具都要寫對；移走之後，hare-core 根本沒有被騙去讀的機會。
- **每個 session 一個 PVC**：有磁碟配額，沙箱也能放在獨立的 namespace；但每個 PVC 都是一顆 Azure Disk，掛載較慢、要計費，小型節點能掛的數量也很少。
- **[`kubernetes-sigs/agent-sandbox`](https://github.com/kubernetes-sigs/agent-sandbox)**：用 CRD 提供沙箱與預熱池。這裡的生命週期只有建立與刪除，啟動也只要約 2 秒，不值得多維護一個 controller。
- **用 VM 隔離（Kata）**：不和節點共用 kernel，但目前的節點型號不支援巢狀虛擬化。chart 保留 `runtimeClassName`，換了節點就能打開。

## 影響

- **打開沙箱時只接受 `repo`，不接受 `workspace` 路徑**，經 TCP 也一樣：任意路徑無法只掛給一個沙箱。
- **第一個要在沙箱執行的呼叫會多等約 3 秒**，用來建立沙箱（動手前量到約 2 秒，上線後加上每秒查詢一次 Pod 的間隔）。只聊天的 session 不建立。
- **沙箱回收後，`HOME` 與 `/tmp` 的內容會消失**，例如 `pip install --user` 裝的套件；只有 workspace 會留下。
- **沙箱要和 hare-core 在同一個節點**，因為 PVC 是 `ReadWriteOnce`。
- **節點要有行程數上限**：kind 要重建叢集，AKS 會換掉節點。
- **預設關閉**：先抽出介面（計畫 5.2），再加沙箱，最後用單獨的 PR 打開；出問題時 revert 那個 PR，指令就回到 hare-core 的 Pod 裡執行。這條退路演練過，第一次失敗，見最後一節。

刻意延後：

| 延後的事 | 什麼時候需要 |
|---|---|
| 限制沙箱能連到哪些網域 | 要減少資料外傳時；第 5 階段列為加分項 |
| 每個 session 的磁碟配額、workspace 的保留期限 | workspace 外部化時（第 6 階段） |
| 沙箱分散到多個節點 | workspace 不再依賴 `ReadWriteOnce` 的 PVC 時（第 6 階段） |
| MCP server 移出 hare-core 的 Pod | 要在多人共用的環境設定 MCP server 時（第 6 階段） |
| VM 級的隔離 | 節點支援，且要執行完全不可信的程式時 |

## 實作時決定的細節（2026-12-24 補記）

- **打開沙箱時，hare-core 裡的 `bash` 與檔案工具一呼叫就報錯。** 每個工具聲明自己在哪裡執行，沒有聲明的拒絕執行。所以程式走錯路時會得到錯誤，不會在 hare-core 裡執行指令。
- **沙箱確認網路規則生效，才接受指令。** Pod 剛啟動時規則可能還沒套用，kind 上量到最長 836 毫秒的空窗。`hare-sandbox` 先反覆連一個只有規則才擋得住的位址，連不到了才開始聽。叢集沒有執行 NetworkPolicy 時，沙箱會起不來，而不是默默少一道防線。
- **AKS 的沙箱連得到 K8s API，這是接受的結果。** 那是一個公開位址，沙箱和網際網路上的任何人一樣，沒有能用的憑證。
- **數量有兩道上限。** hare-core 自己數到 `HARE_SANDBOX_MAX`，滿了就回收閒置最久的；`ResourceQuota` 設成它的兩倍，防止 hare-core 數錯。
- **清理有三層。** 正常關機時刪除；啟動時與執行期間，刪掉不認得的沙箱；hare-core 的 Pod 消失時，由 K8s 依 `ownerReferences` 回收。
- **等沙箱啟動的時間不算進工具的逾時**，否則 `write_file` 的 30 秒可能在等待時就用完。
- **關閉沙箱時，StatefulSet 要明確寫 `serviceAccountName: default`。** 回滾演練發現，只拿掉這個欄位時，Kubernetes 會用舊值補回，而那個 ServiceAccount 已經刪除，hare-core 因此停擺約 33 分鐘。原因與處理見 [Issue 44](https://github.com/SeafoamHare/hare_code/issues/44)。
