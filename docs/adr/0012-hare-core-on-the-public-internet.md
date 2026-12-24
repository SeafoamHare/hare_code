# ADR 0012：hare-core 上公網：來源 IP 預設拒絕，Pod 不帶雲端身分，秘密不進 Git

- 狀態：已採用（第 4 階段計畫 5.5、5.6 實作）
- 日期：2026-12-22

## 背景

第 4 階段把 hare-core 部署到 Azure 的 AKS（[計畫](../design/cloud-native-phase4.md)），第一次有公開的網域。
選 AKS 而不是 GKE 或 EKS，依據是目標職缺最常列哪一個（[總計畫](../design/cloud-native.md)）。
在這之前，能連到它的只有本機、區網和同一個 kind 叢集。上雲之後，有三件事不同：

- **誰都碰得到入口。** hare-core 能執行 `bash`，而 bash 還沒有沙箱（第 5 階段）。token（[ADR 0008](0008-websocket-and-token-auth.md)）和遠端權限上限（[ADR 0010](0010-remote-connections-have-a-permission-cap.md)）仍然有效，但不該是僅有的防線。
- **Pod 旁邊多了雲端的身分。** 每個 Azure 節點都有 IMDS（執行個體中繼資料服務，`169.254.169.254`）。實測在 hare-core 的 Pod 裡，即使非 root、`automountServiceAccountToken: false`，一個 HTTP 請求就能拿到節點受控身分的 token（計畫 M26）。模型的指令也做得到。
- **秘密要離開開發者的電腦。** 原本 token 雜湊與 LLM 金鑰由人用 `kubectl` 寫進叢集。改由 Git 部署之後，要有一個不經過 Git 的來源。

## 決定

1. **來源 IP 允許清單是 token 之外的另一道防線，在 Envoy 執行。**
   443 上通往 hare-core 的路由預設拒絕，只放行清單裡的 IP；其他來源得到 HTTP 403，請求到不了 hare-core。
   port 80 對所有來源開放，只用來回應 Let's Encrypt 的 HTTP-01 驗證，不通往 hare-core。
   **Git 只寫「全部拒絕」，放行的 IP 不進 Git**：repo 是公開的，開發者的 IP 一旦提交就永遠留在歷史裡。
   - Git 裡有一條綁在 Gateway 443 listener 的 `SecurityPolicy`，拒絕所有來源。
   - 放行的 IP 放在不提交的本機檔案，由 `make cloud-allow-ip` 寫成另一條綁在 hare-core `HTTPRoute` 的 `SecurityPolicy`，它會覆蓋 Git 的那條。
   - 放行的規則不存在時（還沒套用、被刪掉、重建叢集），結果是全部拒絕，不是全部開放。

2. **hare-core 的 Pod 沒有任何 Azure 身分，也拿不到節點的。**
   - 不替它的 ServiceAccount 設定 Workload Identity，它不需要存取 Azure。
   - egress NetworkPolicy 擋掉 IMDS（`169.254.169.254`）與 WireServer（`168.63.129.16`）。
   - 這條規則是上線的前提：規則沒有生效，就不開放對外的路由。

3. **hare-core 的秘密（token 雜湊與 LLM 金鑰）在雲端只存在 Key Vault 與叢集的 Secret 裡，不經過 Git、Terraform state、Argo CD 的設定或命令列參數。**
   - 來源在開發者的本機：LLM 金鑰來自不提交的 `.env`，token 在本機產生。
   - Terraform 只建立 Key Vault 和權限，不建立秘密的值，因為它管理的值都會進 state。
   - 值由開發者在本機以檔案上傳，指令的輸出也不能印出它。
   - token 只存雜湊，原文只交給使用者（ADR 0008）。
   - Argo CD 讀 Git 的 deploy key 不經過 Key Vault：它在本機產生，安裝 Argo CD 時從檔案直接寫成叢集的 Secret（ADR 0011）。

4. **讀與寫 Key Vault 是兩個身分，範圍都只限這一個 Key Vault。**
   - 叢集裡只有 External Secrets 能讀，用 Workload Identity 換取短期憑證，不保存 client secret；它不能寫。
   - 執行 `make cloud-up` 的開發者能寫，用自己的 `az login`。訂閱的 Owner 預設沒有這個權限，要明確指派。
   - CI 兩者都沒有（[ADR 0011](0011-gitops-with-argo-cd.md)）。

5. **管理用的入口只認身分，不限制來源 IP。**
   適用於 AKS 的 API server、存放 Terraform state 的 Storage Account 和 Key Vault：三者都只接受 Entra ID 登入，並由 Azure RBAC 決定能做什麼。
   開發者的 IP 會變，鎖 IP 會把自己擋在外面。和第 1 點的差別是：這些入口背後是 Azure 的驗證與權限控管，hare-core 背後是一個能執行指令的行程。
   `trivy config` 對應的規則在程式碼裡逐一略過並註明理由，不整批關掉。

第 1、2 點都已在 AKS 上實測，紀錄見[計畫](../design/cloud-native-phase4.md#56-入口憑證與對外限制) 5.6。

## 擋得住什麼、擋不住什麼

| 情況 | 擋得住嗎 | 靠什麼 |
|---|---|---|
| 清單以外的 IP 連到 hare-core，即使有正確的 token | 擋得住 | Envoy 回 403，不轉送 |
| 清單以內的 IP，但沒有 token | 擋得住 | 握手時 401（ADR 0008） |
| 模型的指令經 IMDS 拿到節點身分的 token | 擋得住 | egress NetworkPolicy |
| 從 Git、Terraform state、Argo CD 或 shell 歷史取得秘密 | 擋得住 | 值從未寫進去 |
| hare-core 的 Pod 直接讀 Key Vault | 擋得住 | 沒有 Azure 身分 |
| CI 被入侵後讀取秘密 | 擋得住 | CI 沒有 Azure 或叢集的憑證（ADR 0011） |
| token 外洩，而對方也在清單裡的 IP（例如同一個 NAT 後面） | **擋不住** | 對方能建立 session 並自己按下同意（ADR 0010）；只能輪替 token |
| 模型的指令讀到 LLM 金鑰 | **擋不住** | 和 hare-core 同一個 UID，讀得到 `/proc/*/environ`（[ADR 0007](0007-run-hare-core-on-kubernetes.md)）。Key Vault 改善的是保管與交付，不是使用時的隔離 |
| 模型的指令把資料傳到網際網路 | **擋不住** | 要連 GitHub 與 LLM，egress 只擋 IMDS 與 WireServer |
| 模型的指令連 `127.0.0.1:7437`，或影響別的 session | **擋不住** | 同一個 Pod（ADR 0007、0010） |
| 有權讀取叢集 Secret 的人取得秘密 | **擋不住** | External Secrets 最後產生的是一般的 K8s Secret；能讀的只有叢集管理者與叢集內的高權限元件 |
| Envoy 自己的漏洞被清單以外的 IP 利用 | **擋不住** | 允許清單在 TLS 握手之後才判斷，任何人都連得到 Envoy；靠更新版本 |
| 平台元件（Envoy、Argo CD 等）被入侵後經 IMDS 取得節點身分 | **擋不住** | egress 規則只套用在 hare-core 的 Pod |

**所以這些規則縮小了誰能連進來，以及出事時能波及多遠，仍然不是隔離不可信指令的沙箱。** 防止模型執行危險指令的，還是使用者核准（[ADR 0004](0004-tool-permission-model.md)）；遠端權限上限因此維持 `ask`。

## 考慮過的其他做法

- **等沙箱完成再上線**：最安全，但第 4 階段要驗證的是交付流程，會整個卡在第 5 階段後面。改成縮小暴露：限制來源 IP，不用時就把環境拆掉。
- **不公開，只用 `port-forward` 或 VPN**：暴露最少，但 `port-forward` 要給每個 client 叢集的權限，VPN 要多管一個元件，也達不到「另一台機器用公開網域直接連線」的目標。
- **在 Load Balancer 限制來源 IP（`loadBalancerSourceRanges`）**：在 L4 就擋下，連 Envoy 都碰不到；但它同時擋掉 port 80，憑證無法簽發與續期（計畫 M19）。
- **把允許清單寫進 Git**：放寬與收回都有 PR 紀錄，也不必有 Git 以外的步驟；但 repo 是公開的，等於公布開發者的 IP。
- **Key Vault 只開放指定的 IP 或私有端點**：前者除了開發者的 IP 會變，還要放行叢集的對外 IP；後者讓開發者無法直接從本機寫入。
- **讓 hare-core 自己讀 Key Vault**：少一個元件、不會產生 K8s Secret，但 Pod 就要有 Azure 身分，模型的指令也能用它。
- **把加密後的秘密放進 Git（SOPS、Sealed Secrets）**：密文會永遠留在 Git 歷史裡，解密金鑰又是另一把要管的秘密。

## 影響

- **開發者的 IP 變了就連不上**，要改本機的檔案，再執行一次 `make cloud-allow-ip`；不需要 PR。
- **Git 不再是入口規則的完整紀錄**：從 Git 只看得出預設拒絕，目前放行了誰要查叢集，改動也沒有 PR 紀錄。demo 放寬之後要自己記得收回。
- **上線順序受到限制**：egress 規則和「全部拒絕」的規則要先於（或同時）對外的路由生效。
- **Key Vault 隨環境一起拆掉**，重建時要重新上傳秘密，並換一個新的 token。
- **kind 套用同一條 egress 規則**，讓 CI 能發現它誤擋正常的對外連線；kind 沒有 IMDS，擋不擋得住只能在 AKS 上驗收。

刻意延後：

| 延後的事 | 什麼時候需要 |
|---|---|
| 指令與 hare-core 分開執行，讀不到金鑰、也連不到 TCP | 已在第 5 階段加入，見下方的修訂 |
| 限制模型的指令能連到哪些網域 | 要減少資料外傳時。第 5 階段只限制到 port 80、443，沒有做網域白名單（[計畫](../design/cloud-native-phase5.md) 3.7） |
| 每位使用者各自的身分，取代共用的 token | 已在第 5 階段加入：每把 token 有名字（[ADR 0014](0014-sessions-have-an-owner.md)）。OIDC 延到第 6 階段 |
| 所有 namespace 都擋 IMDS | 叢集裡放進更多不受信任的工作負載時。第 5 階段已擴大到 namespace `hare` 的所有 Pod |

## 修訂：沙箱（2026-12-24）

第 5 階段在 AKS 打開每個 session 一個沙箱 Pod（[ADR 0013](0013-run-commands-in-a-sandbox-pod.md)）。入口、秘密與身分的決定不變，上面的表有這幾列改變：

| 情況 | 原本 | 現在 |
|---|---|---|
| 模型的指令讀到 LLM 金鑰 | 擋不住 | 擋得住：沙箱裡沒有金鑰 |
| 模型的指令連 `127.0.0.1:7437`，或影響別的 session | 擋不住 | 擋得住：指令在別的 Pod，只掛載自己的 repo。例外是共用的 workspace 磁碟可能被寫滿 |
| 模型的指令經 IMDS 拿到節點身分的 token | 擋得住 | 仍然擋得住，而且沙箱確認連不到 IMDS，才開始接受指令 |
| 模型的指令把資料傳到網際網路 | 擋不住 | 仍然**擋不住**：沙箱連得到公開網路的 port 80、443 |

沙箱限制的是核准之後會發生什麼，不能取代核准，所以遠端權限上限仍然是 `ask`。
