# 雲原生第 4 階段：GitOps 與上雲（AKS）

狀態：計畫中（分支 `feat/C4-gitops`，尚未動手）。前提是第 3 階段（[計畫](cloud-native-phase3.md)）已合併到 `main`（[PR 19](https://github.com/SeafoamHare/hare_code/pull/19)）。總計畫與各階段的關係見[雲原生改造計畫](cloud-native.md)。

前提：
- hare-core 以單副本 StatefulSet 跑在 kind 上，經 Envoy Gateway 以 `wss://` 加 token 對外（[ADR 0008](../adr/0008-websocket-and-token-auth.md)），憑證由 cert-manager 的自簽 CA 簽發，client 要帶 `--ca-file`。
- 映像只在 CI 建出、用 Trivy 掃描，不推到任何 registry（`push: false`）；chart 的映像是 `hare-core:<本機 tag>`，由 `kind load` 放進節點。
- 部署全靠命令式的 `make k8s-up`：`scripts/k8s-gateway.sh` 裝 cert-manager 與 Envoy Gateway，再 `helm upgrade`。
- token 雜湊由 `make k8s-token` 用 `kubectl` 寫進 Secret `hare-auth`；LLM 金鑰的 Secret `hare-llm` 照 RUNBOOK 手動建立。
- 總計畫 §7 的「第 4 階段用哪一朵雲」已決定：**AKS**。

## 0. 目標與範圍

**合併到 `main` 的一個改動（程式或設定），不需要任何人下 `kubectl` 或 `helm`，就會跑在 Azure 的 AKS 上；另一台機器用 `wss://<公開網域>`、不帶 `--ca-file` 就能完成一輪對話；`make cloud-down` 之後，Azure 上除了 Terraform state 不留下任何計費的資源。**

| 做 | 不做（留到哪個階段） |
|---|---|
| 映像推到 GHCR，部署時用 digest 指定 | 映像簽章與叢集端驗證（Kyverno、Ratify）：列為加分 |
| Terraform 建 AKS、Key Vault 與身分，state 放在 Azure Storage | 多環境（staging／prod）、多區域、私有叢集：一個人的作品集，一個環境就說得清楚 |
| Argo CD 以 Git 為準，同步 hare-core 與平台元件 | 對外開放 Argo CD、SSO：只用 `port-forward` |
| Let's Encrypt 正式憑證，網域用 Azure 給的 `*.cloudapp.azure.com` | 自己的網域與 Azure DNS：可選 |
| Key Vault 加 External Secrets 交付 LLM 金鑰與 token 雜湊 | 每位使用者的身分（5） |
| CI 完全不登入 Azure、不持有叢集憑證（3.1） | 在 CI 自動 `terraform apply`（3.4 說明為什麼不做） |
| 成本控制：預算警示、一鍵 destroy、`az aks stop` | 多副本、HPA（6）；bash 沙箱（5） |

這一階段**原則上不改 `src/`**：要改的是交付流程與基礎設施。唯一可能的例外是 M21（client 不帶 `--ca-file` 時用哪一份信任的 CA）。

和前三階段最大的不同是：**hare-core 第一次放到網際網路上**，而 bash 還沒有沙箱（第 5 階段才有）。所以 3.6 的對外限制與擋住 IMDS（Azure 執行個體中繼資料服務）不是加分項，而是上線的前提。

## 1. 動手前要實測

在一個暫時的 resource group 裡做，做完就整個刪掉。版本號與結果在實測後填回表格。

| # | 測什麼 | 結果 | 對設計的影響 |
|---|---|---|---|
| M16 | 離台灣近的區域（例如 `japaneast`、`eastasia`）中，AKS 與候選 VM 型號是否可用、訂閱配額是否足夠 | 待測 | 決定 `location` 與 `node_vm_size` |
| M17 | `az aks get-versions` 列出的 Kubernetes 版本，和 kind 目前用的 `v1.36.1` 差多少 | 待測 | 固定 `kubernetes_version`；kind 是否要跟著換版本，讓 CI 測的版本和雲上的一致 |
| M18 | Azure CNI Overlay 加 Cilium 是否真的執行第 3 階段的 ingress NetworkPolicy（smoke 第 10 項），以及 3.6 的 egress 規則 | 待測 | 叢集的 `network_data_plane`、`network_policy`。主要防線是 token，NetworkPolicy 是第二道 |
| M19 | Envoy Gateway 的 `LoadBalancer` Service 加上 `service.beta.kubernetes.io/azure-dns-label-name` 後，能不能拿到 `<label>.<region>.cloudapp.azure.com`；`loadBalancerSourceRanges` 是否生效；WebSocket 經過 Azure LB 時的閒置逾時（Azure LB 預設 4 分鐘） | 待測 | 第 3 階段 M13 的 20 秒 ping 應該夠用，要確認；不夠時調整 LB 的 idle timeout |
| M20 | cert-manager 透過 Gateway API 的 HTTP-01 向 Let's Encrypt（先用 staging）簽出 `cloudapp.azure.com` 子網域的憑證；這個網域會不會撞到速率限制 | 待測 | HTTP-01 不行時，改成自有網域加 Azure DNS 的 DNS-01 |
| M21 | 用 uv 裝的 Python 3.12（macOS 與 Linux），client 不帶 `--ca-file` 能不能驗證 Let's Encrypt 的憑證 | 待測 | 不行時，client 改用 `certifi`，或在 RUNBOOK 寫 `SSL_CERT_FILE`。這是本階段唯一可能改到 `src/` 的地方 |
| M22 | External Secrets Operator 透過 Workload Identity 讀 Key Vault，同步成 `hare-auth`、`hare-llm`；改了 Key Vault 之後多久會同步過去 | 待測 | `refreshInterval` 與輪替流程（3.7） |
| M23 | CI 在 `main` 上開出的「更新映像 digest」PR 會不會觸發必要檢查（用 `GITHUB_TOKEN` 開的 PR 不會觸發 workflow） | 待測 | 改用 GitHub App 的 token；或改採 Argo CD Image Updater（3.3） |
| M24 | Azure Disk（`managed-csi`）在 Pod 重建後能不能掛回；`rollout restart` 之後用 `--resume` 接回 | 待測 | node pool 固定在單一可用區，或改用 ZRS 的 StorageClass |
| M25 | 一天的實際花費（node、LB、公開 IP、磁碟），以及 `az aks stop` 之後還剩下多少 | 待測 | 預算警示的金額；RUNBOOK 的成本表 |
| M26 | 在 hare-core 的 Pod 裡用 bash 存取 IMDS（`169.254.169.254`）與 Azure WireServer（`168.63.129.16`），在套用 3.6 的 egress 規則前後各試一次 | 待測 | 確認 egress 規則擋得住；擋不住就不能對外開放 |

## 2. 架構

```text
  開發者 ── PR ──▶ GitHub Actions：既有九項檢查 + terraform（fmt、validate、trivy config）
            merge
              ▼
  release.yml（main，只在 src/、Dockerfile、pyproject.toml、uv.lock 改變時）
    build ─▶ Trivy ─▶ push ghcr.io/seafoamhare/hare-core:sha-<commit>（記下 digest）
                └─▶ 開 PR：把 digest 寫進 deploy/envs/aks/hare-core.yaml ─▶ 必要檢查 ─▶ merge
                                                                              │
  ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ CI 到此為止，沒有任何 Azure 或叢集的憑證 ─ ─ ─ ─ ─ ─ ─ ─│─ ─ ─
                                                                              │ pull
  Azure（Terraform 建立）                                                       ▼
  AKS（Free tier、OIDC issuer、Workload Identity、Cilium）     Argo CD（監看 main 的 deploy/）
    │                                                            │ 依 sync wave 同步
    ├─ cert-manager、Envoy Gateway、External Secrets  ◀───────────┤
    │        │                     │ Workload Identity            │
    │        │                     └────────▶ Key Vault（token 雜湊、LLM 金鑰）
    │        ▼
    │   Azure LB：<label>.<region>.cloudapp.azure.com:443（Let's Encrypt，只允許指定的來源 IP）
    │        │
    │        ▼ Gateway ─▶ HTTPRoute
    └─ namespace hare：StatefulSet hare-core ×1（Azure Disk PVC）
                         egress 擋 IMDS 與 WireServer，不掛任何 Azure 身分
  client：hare chat --url wss://<label>.<region>.cloudapp.azure.com --repo ...
```

**Terraform 與 Argo CD 的分界**：Terraform 只管 Azure 的資源（resource group、AKS、Key Vault、身分、預算）；叢集裡的所有 K8s 物件都由 Argo CD 從 Git 同步。唯一的例外是第一次安裝 Argo CD 本身（3.5）。

## 3. 設計決定

### 3.1 部署模型：pull，不是 push

完整的理由與替代方案見 ADR 0011（5.2 動手前寫，寫好後補上連結）。3.4「不在 CI 裡 `apply`」也記在同一份：兩者回答的是同一個問題，誰握有改正式環境的權限。

- **CI 不持有叢集憑證**。CI 只做兩件事：推映像、改 Git。叢集裡的 Argo CD 主動拉取 Git，把叢集改成 Git 描述的樣子。
  用 push 模式（CI 裡跑 `helm upgrade`）的話，CI 就要拿到能改叢集的憑證，而且叢集實際的狀態只存在於最後一次成功的 CI 紀錄裡。
- **Git 就是部署紀錄**：線上跑的是哪個 digest、哪組設定，看 `deploy/envs/aks/` 就知道；**回滾就是 `git revert`**。
  不用 Argo CD UI 的 Rollback：它會關掉自動同步，讓叢集和 Git 不一致。
- Argo CD 的 Application 設 `automated: {prune: true, selfHeal: true}`：有人手動改了叢集，會被改回 Git 的樣子。這正是驗收「不用手動 `kubectl`」的另一面：手動改也留不下來。

### 3.2 映像：GHCR，以 digest 部署

- 推到 `ghcr.io/seafoamhare/hare-core`，tag 是 `sha-<短 commit>`，**部署時用 digest**（`repo@sha256:...`）。tag 可以被移動，digest 不行。
  chart 加上 `image.digest`：有值時用 digest，沒有值時沿用 `image.tag`，所以 kind 的路徑完全不變。
- **只有 `main` 推送**，PR 上照舊只建置、掃描、跑 smoke，不推送。推送前一樣要通過 Trivy（CRITICAL、`ignore-unfixed`），沒通過就不推。
- **package 設成公開**：叢集拉映像時不需要 `imagePullSecret`，也就少一把要管的憑證。前提是映像裡沒有秘密：`.dockerignore` 排除 `.env`，Trivy 也掃 `secret`，這兩件事第 1 階段就做好了。
- release workflow 需要 `packages: write`，只給這個 workflow，`ci.yml` 維持 `contents: read`。
- 加分項（不在完成的定義裡）：`actions/attest-build-provenance` 產生來源證明（provenance）。

### 3.3 版本推進：由 CI 開 PR 更新 digest

- 推送成功後，`release.yml` 開一個 PR，只改 `deploy/envs/aks/hare-core.yaml` 的 `image.digest`。合併之後，Argo CD 就會部署新版本。
- **避免無限循環**：這個 PR 合併後又是一次 push 到 `main`。`release.yml` 只在 `src/**`、`Dockerfile`、`pyproject.toml`、`uv.lock` 改變時執行，只改 `deploy/` 的 commit 不會再建一次映像。
- **必要檢查要能跑**：用 `GITHUB_TOKEN` 開的 PR 不會觸發其他 workflow，必要檢查永遠不會出現，PR 也就合併不了（M23）。所以要改用 GitHub App 的 token 開 PR。App 的私鑰存在 repo 的 Actions secret 裡，這是 CI 唯一新增的秘密。
- **不用 Argo CD Image Updater**：它在叢集裡直接寫回 Git，跳過 PR 與檢查；而且叢集要握有 Git 的寫入權限，和 3.1「叢集只讀 Git」的方向相反。
- **不讓 CI 直接 commit 到 `main`**：`main` 有 branch protection，替 bot 開例外等於替它開一條不經檢查的路。
- 設定的修改（例如 `remote.bashMax`、log level）不經過映像，直接改 `deploy/envs/aks/hare-core.yaml` 開 PR 就好。這就是第 0 節「改一行設定」的路徑。

### 3.4 Terraform：管 Azure，不管叢集內部

- **目錄**：
  - `infra/bootstrap/`：只建 Terraform state 用的 resource group、Storage Account 與 container。它自己的 state 只放在本機，不提交，因為很小，而且隨時可以 `terraform import` 回來。這是解決「state 要放在 Terraform 建的東西裡」的雞生蛋問題。
  - `infra/aks/`：`backend "azurerm"`（`use_azuread_auth = true`，用 blob lease 鎖住 state），建立其他所有資源。
- **state 的保護**：Storage Account 關掉公開存取與 shared key，只允許 Entra ID 驗證；開啟 blob 版本控制，state 被寫壞時可以回復。
  **秘密的值不進 state**：Terraform 只建立 Key Vault 和權限，不建立 secret 的值（3.7）。`azurerm_kubernetes_cluster` 會把 kubeconfig 存進 state，所以要關掉本機帳戶（見下），state 裡就沒有 admin 憑證。
- **AKS 的設定**：
  - `sku_tier = "Free"`：控制平面不收費，沒有 SLA。作品集 demo 不需要 SLA。
  - 一個 system node pool，1 個節點，VM 型號依 M16 與 M25 決定。
  - `oidc_issuer_enabled`、`workload_identity_enabled`：External Secrets 用 Workload Identity 存取 Key Vault，不保存任何 client secret。
  - `network_plugin = "azure"`、`network_plugin_mode = "overlay"`、`network_data_plane = "cilium"`、`network_policy = "cilium"`（M18）。
  - `local_account_disabled = true` 加上 Entra ID 整合與 Azure RBAC：`kubectl` 用 `az aks get-credentials` 加 `kubelogin` 登入，叢集上不存在長期有效的 admin 憑證。
  - `automatic_upgrade_channel = "patch"`、節點 OS 映像自動更新，並設定維護時段。
- **provider 固定版本**，提交 `.terraform.lock.hcl`。
- **CI 只做靜態檢查**：`terraform fmt -check`、`terraform validate`（`-backend=false`），加上 `trivy config` 掃 IaC 的設定錯誤。這三項都不需要 Azure 的憑證。
- **不在 CI 裡 `apply`**：基礎設施很少改，每次 apply 都牽涉費用；要在 CI 裡 apply，就得給 CI 一個權限很大的 Azure 身分（建 AKS 需要訂閱層級的權限）。`make cloud-up`／`make cloud-down` 在本機執行，用開發者自己的 `az login`。
  PR 上跑 `terraform plan`（需要 OIDC 聯合身分）列為加分。

### 3.5 Argo CD：一次性的 bootstrap，之後全部交給 Git

- `make cloud-up` 在 `terraform apply` 之後，用固定版本的 Helm chart 安裝 Argo CD，再套用一個根 Application（`deploy/argocd/root.yaml`）。**這是整個流程中唯一一次命令式的叢集操作**，之後的一切都從 Git 來。
- 根 Application 指向 `deploy/argocd/apps/`（app-of-apps），每個檔案是一個 Application，用 sync wave 排出順序：

  | wave | Application | 來源 |
  |---|---|---|
  | -2 | `cert-manager`、`envoy-gateway`、`external-secrets` | 上游的 Helm chart，固定版本（和 kind 相同：cert-manager `v1.22.0`、Envoy Gateway `v1.10.1`） |
  | -1 | `platform` | `deploy/gateway/aks/`、`deploy/envs/aks/secrets/`：GatewayClass、EnvoyProxy、Gateway、ClusterIssuer、Certificate、ClusterSecretStore、ExternalSecret |
  | 0 | `hare-core` | `deploy/charts/hare-core`，加上 `deploy/envs/aks/hare-core.yaml` |

- **kind 和 AKS 用同一份 chart**，差異只放在 `deploy/envs/aks/` 的 values。kind 仍然用 `make k8s-up`，讓 CI 的 `k8s` smoke 維持快速，不需要 Argo CD。
  代價是平台元件的版本寫在兩個地方（`scripts/k8s-gateway.sh` 和 `deploy/argocd/apps/`），所以加一個 CI 檢查，比對兩邊的版本是否一致。
- Argo CD 不對外：用 `make cloud-argocd`（`port-forward`）看 UI。初始的 admin 密碼登入後就刪掉。
- 這一階段不讓 Argo CD 管理它自己。

### 3.6 入口、憑證與對外暴露

這一節和 3.7 的「秘密的值不經過哪些地方」一起構成上公網後的安全邊界，擋得住與擋不住的情況見 ADR 0012（5.5 動手前寫，寫好後補上連結）。

- `deploy/gateway/aks/` 的 `EnvoyProxy` 把 Envoy 的 Service 設成 `LoadBalancer`，並加上註記：`azure-dns-label-name` 用來取得網域，`loadBalancerSourceRanges` 限制來源 IP（M19）。kind 的 `hostPort` 設定留在 `deploy/gateway/` 原地，不受影響。
- **憑證**：`ClusterIssuer` 分成 `letsencrypt-staging` 和 `letsencrypt-prod`，用 Gateway API 的 HTTP-01 驗證（M20）。所以 Gateway 要多一個 port 80 的 listener 給 ACME 驗證用。先用 staging，確認流程正確後再換 prod，避免撞到速率限制。
  client 不再需要 `--ca-file`（M21）；`--ca-file` 照常保留給 kind 使用。
- **只開給指定的來源 IP**：`allowed_source_ranges` 預設只有開發者自己的 IP；要給面試官 demo 時才放寬，demo 完就改回來。
  hare-core 能執行 bash，bash 又還沒有沙箱。token 有 256 位元，是主要防線，但沒有理由讓整個網際網路都能碰到握手。
- **擋住 IMDS**：bash 跑在 hare-core 的 Pod 裡，模型下的指令能存取節點的網路。在 Azure 上，`169.254.169.254` 可以換到節點受控身分（kubelet identity）的 token。
  chart 的 NetworkPolicy 加上 egress 規則：允許對外（clone 與 LLM API 需要），但擋掉 `169.254.169.254/32` 與 `168.63.129.16/32`（M26）。
  hare-core 的 ServiceAccount 不綁任何 Workload Identity（已經是 `automountServiceAccountToken: false`），它本來就不需要存取 Azure。
- [ADR 0007](../adr/0007-run-hare-core-on-kubernetes.md) 寫的「模型的指令連得到 `127.0.0.1:7437`」仍然成立；IMDS 是上雲之後才出現的新攻擊面。兩者都要等第 5 階段的沙箱，才能從根本解決。

### 3.7 秘密：Key Vault 加 External Secrets

- Key Vault 用 RBAC 模式。External Secrets 的 ServiceAccount 透過 Workload Identity 對應到一個 user-assigned identity，這個身分只有 `Key Vault Secrets User` 權限。
- `ExternalSecret` 同步出 `hare-auth`（`tokens`）和 `hare-llm`（`NVIDIA_API_KEY`）。名稱和第 3 階段相同，**所以 chart 完全不用改**，chart 只引用 Secret 的名稱。
- **秘密的值不經過 Git、Terraform 或命令列參數**：
  - `make cloud-token`：在同一個行程裡產生 token 與雜湊，雜湊寫進權限 600 的暫存檔，用 `az keyvault secret set --file` 上傳，token 只印一次。做法和 `scripts/k8s-token.sh` 相同。
  - `make cloud-llm-key`：從 `.env` 讀 `NVIDIA_API_KEY`，同樣經過檔案上傳。
- **輪替**：更新 Key Vault 之後，External Secrets 在 `refreshInterval` 內同步（M22）；hare-core 只在啟動時讀 token，所以還要重啟 Pod。
  這一階段把「重啟」當成維運動作，寫進 RUNBOOK，不算部署。讓 hare-core 偵測檔案變更自動重讀，留到第 6 階段。
- 選 External Secrets 的理由只記在這裡，不另寫 ADR：chart 只引用 Secret 名稱，換成別的機制只要改 `deploy/envs/aks/secrets/`，反悔的成本很低。長期有效的規則（秘密的值不經過 Git、state、命令列參數）屬於安全邊界，記在 ADR 0012。
- **為什麼不用 SOPS／Sealed Secrets**：加密後的秘密會進入 Git 歷史，解密金鑰又是另一把要管的秘密。
  **為什麼不用 AKS 的 Key Vault CSI driver**：它直接掛成檔案，很適合 `tokens`，但 LLM 金鑰是環境變數，還是得同步成 Secret；兩種機制並存不如只用一種。External Secrets 也不綁定 Azure。
- Key Vault 的名稱加上隨機後綴，provider 設定 `purge_soft_delete_on_destroy`：避免 destroy 之後名稱被軟刪除佔住，下次無法建立。

### 3.8 成本

- 控制平面 Free tier；1 個節點；預算用 `azurerm_consumption_budget_resource_group` 設警示，收信地址放在不提交的 `terraform.tfvars`。
- `make cloud-stop`／`cloud-start`（`az aks stop`／`start`）：不用時把節點停掉，但磁碟和公開 IP 仍然計費（M25）。
- `make cloud-down`：`terraform destroy`，只保留 state 的 resource group。完成後用 `az resource list` 確認沒有殘留，包括 AKS 自動建立的 `MC_*` resource group 裡的磁碟與 IP。
- 每天的實際花費記在 RUNBOOK。

### 3.9 設定（Terraform 變數，名稱為暫定）

| 變數 | 預設 | 意義 |
|---|---|---|
| `location` | 依 M16 | 區域 |
| `kubernetes_version` | 依 M17 | 固定版本，升級時改這裡 |
| `node_vm_size`、`node_count` | 依 M16、M25；`1` | |
| `budget_amount`、`alert_email` | 無（必填） | 放在不提交的 `terraform.tfvars` |

網域的 DNS label 與來源 IP 允許清單寫在 K8s 物件（`deploy/gateway/aks/`）裡，由 Argo CD 管理，**不在 Terraform 再寫一份**。兩邊各寫一份，就會有兩個真相。

## 4. 要新增和修改的檔案

```text
infra/
  bootstrap/                     state 用的 resource group、Storage Account、container（本機 state）
  aks/
    versions.tf                  provider 固定版本、backend "azurerm"
    main.tf                      resource group、AKS
    keyvault.tf                  Key Vault、RBAC
    identity.tf                  External Secrets 的 user-assigned identity 與聯合身分
    budget.tf
    variables.tf、outputs.tf、terraform.tfvars.example、.terraform.lock.hcl
deploy/
  argocd/
    root.yaml                    app-of-apps
    apps/                        cert-manager、envoy-gateway、external-secrets、platform、hare-core
  gateway/aks/                   EnvoyProxy（LoadBalancer、DNS label、來源 IP）、GatewayClass、Gateway、ClusterIssuer、Certificate
  envs/aks/
    hare-core.yaml               image.digest、hostname、storageClassName、remote 上限
    secrets/                     ClusterSecretStore、ExternalSecret ×2
.github/workflows/release.yml    main：build → Trivy → push GHCR → 開更新 digest 的 PR
scripts/
  cloud-up.sh                    terraform apply → 安裝 Argo CD → 套用 root
  cloud-token.sh                 make cloud-token、make cloud-llm-key
  smoke-cloud.sh                 5.7 的驗收
  check-platform-versions.sh     kind 與 Argo CD 的平台元件版本一致
docs/adr/0011-gitops-pull-no-credentials-in-ci.md   pull 模式、digest、回滾就是 revert、CI 不 apply
docs/adr/0012-hare-core-on-the-public-internet.md   上公網後的安全邊界：來源 IP、IMDS、身分、秘密
```

修改：chart 的 `values.yaml`、`statefulset.yaml`（`image.digest`）、`networkpolicy.yaml`（egress）；`.github/workflows/ci.yml`（`terraform` job、版本一致檢查）；`Makefile`（`cloud-*`）；`.gitignore`（`*.tfstate`、`terraform.tfvars`、`.terraform/`）；
`docs/RUNBOOK.md`、`README.md`、`docs/design/cloud-native.md`；ADR 0007 補一段修訂（映像來自 registry、平台元件由 Argo CD 管理）。

## 5. 工作清單

依序做，每一步各自一個 commit。5.2 不需要 Azure；5.3 之後需要訂閱，做完一段就 `make cloud-down`。

### 5.0 收尾第 3 階段

- [x] 合併 `feat/C3-remote`（[PR 19](https://github.com/SeafoamHare/hare_code/pull/19)），從 `main` 開 `feat/C4-gitops`。
- [x] `cloud-native-phase3.md` 與總計畫的狀態改為已合併。

### 5.1 實測

- [ ] 依第 1 節的 M16 到 M26 實測，結果填回表格。
      - 任何一項不成立時，先改這份文件，再動手。

### 5.2 映像推到 GHCR

- [ ] 先寫 ADR 0011（GitOps：pull 模式、CI 不持有任何雲端或叢集憑證、用 digest 部署、回滾就是 `git revert`、Terraform 不在 CI 裡 apply；考慮過的替代方案：CI 跑 `helm upgrade`、Argo CD Image Updater、Flux）。
- [ ] `release.yml`：`main` 上、路徑過濾（3.3），build → Trivy → push，輸出 digest；GHCR package 設為公開。
- [ ] chart 加 `image.digest`；`helm lint` 和 kind smoke 照舊通過（digest 是空的）。
      - 驗收：合併一個改到 `src/` 的 PR 之後，GHCR 上出現 `sha-<commit>`；沒有登入也拉得到。
      - 驗收：故意引入一個 CRITICAL 弱點時，Trivy 失敗，映像沒有被推送。
      - 驗收：只改 `deploy/` 或文件的 commit 不會觸發 release。

### 5.3 Terraform

- [ ] `infra/bootstrap`、`infra/aks`；`make cloud-up`（到 AKS 建好為止）、`make cloud-down`、`make cloud-kubeconfig`。
- [ ] CI 加 `terraform` job（`fmt -check`、`validate`、`trivy config`），並加進 branch protection 的必要檢查。
      - 驗收：從零開始 `make cloud-up` 建出叢集；馬上再 apply 一次，顯示沒有變更。
      - 驗收：`make cloud-down` 之後，`az resource list` 只剩 state 的 resource group。
      - 驗收：state 裡找不到 admin kubeconfig，也找不到任何秘密的值。

### 5.4 Argo CD 與平台元件

- [ ] `cloud-up.sh` 安裝 Argo CD、套用 root；`deploy/argocd/apps/` 的五個 Application 與 sync wave；版本一致檢查加進 CI。
      - 驗收：bootstrap 之後，除了查看狀態，不再下任何 `kubectl`／`helm`，所有 Application 都是 `Synced`／`Healthy`。
      - 驗收：手動刪掉 hare-core 的 Service，Argo CD 會把它建回來（selfHeal）。

### 5.5 秘密

- [ ] 先寫 ADR 0012（hare-core 放上網際網路後的安全邊界：來源 IP 允許清單、擋 IMDS 與 WireServer、Pod 不綁 Azure 身分、秘密的值不進 Git／state／命令列；擋不住的部分交給第 5 階段。沿用 0006、0007 的「擋得住／擋不住」表；選 AKS 的理由只在背景寫一句）。5.5 和 5.6 都在實作它。
- [ ] Key Vault 與 identity（Terraform）、ClusterSecretStore 與 ExternalSecret（Git）、`make cloud-token`、`make cloud-llm-key`。
      - 驗收：`hare-auth`、`hare-llm` 由 External Secrets 建立；Git、Terraform state、Argo CD 的 Application 狀態、命令列歷史裡都找不到 token 或金鑰。
      - 驗收：照 RUNBOOK 輪替 token 之後，舊 token 得到 401，新 token 可以連。

### 5.6 入口、憑證與對外限制

- [ ] `deploy/gateway/aks/`：LoadBalancer、DNS label、來源 IP 限制、port 80 的 ACME listener、Let's Encrypt（先 staging 再 prod）。
- [ ] chart 的 egress NetworkPolicy 擋掉 IMDS 與 WireServer（3.6）。
      - 驗收：從筆電執行 `hare chat --url wss://<fqdn> --repo https://github.com/octocat/Hello-World.git`，不帶 `--ca-file` 完成一輪。
      - 驗收：從不在允許清單裡的 IP 連 443 連不上。
      - 驗收：在 Pod 裡用 bash 存取 `169.254.169.254` 失敗；`git clone` 和 LLM API 仍然正常。
      - kind 上也套用同一條 egress 規則，在 smoke 加一項檢查（kind 沒有 IMDS，只驗證規則有被執行、對外連線沒被誤擋）。

### 5.7 版本推進與驗收

- [ ] GitHub App 與更新 digest 的 PR（3.3）。
- [ ] `scripts/smoke-cloud.sh`：對公開網域跑 `ping`、`chat --repo`、無 token 得到 401、IMDS 被擋、`rollout restart` 後 `--resume`，並確認 Pod 的 `imageID` 等於 Git 裡的 digest。
      - 驗收（第 0 節的主要目標）：開一個只改 `deploy/envs/aks/hare-core.yaml` 一行（例如 `log.level`）的 PR，合併之後，幾分鐘內線上的 Pod 換成新設定，期間沒有人下 `kubectl`。
      - 驗收：改 `src/` 的 PR 合併之後，自動出現更新 digest 的 PR，它的必要檢查都會執行；合併後新映像上線。
      - 驗收：`git revert` 那個更新 digest 的 commit，Argo CD 把舊 digest 部署回去。
      - smoke 需要 Azure 和 token，所以**不放進 PR 的 CI**，在本機執行，或用 `workflow_dispatch` 手動觸發；結果記在 RUNBOOK。

### 5.8 文件

- [ ] ADR 0011、0012 的狀態改為「已採用」，補上實作時決定的細節。ADR 0007 補一段修訂。
- [ ] RUNBOOK 加「在 AKS 上執行」：前置條件（`az`、`terraform`、`kubelogin`）、`cloud-up`、token 與 LLM 金鑰、連線、輪替、回滾、暫停與銷毀、成本表。
- [ ] README 與[總計畫](cloud-native.md)的狀態；README 的架構圖加上雲端那一段。

## 6. 完成的定義

1. 合併一行設定的 PR 之後，AKS 上的 hare-core 自動換成新設定；改 `src/` 時，從映像建置到上線，除了合併 PR 之外沒有任何手動步驟。
2. 回滾就是 `git revert`，而且實際演練過一次。
3. 筆電用 `wss://<fqdn>` 和 token、不帶 `--ca-file` 完成一輪對話；Pod 重啟後用 `--resume` 接回。
4. CI 沒有任何 Azure 或叢集的憑證；秘密的值不在 Git、Terraform state、Helm／Argo CD 的紀錄裡。
5. hare-core 的 Pod 存取不到 IMDS；只有允許清單裡的 IP 連得到 443。
6. `make cloud-down` 之後，Azure 上只剩 state；每天的費用記在 RUNBOOK。
7. PR 上的檢查（含新的 `terraform`）都通過；ADR 0011、0012、RUNBOOK、README 都更新。

## 7. 風險

| 風險 | 怎麼處理 |
|---|---|
| 帳單失控（忘了 destroy、殘留磁碟或 IP） | 預算警示；`cloud-down` 後用 `az resource list` 確認；完成的定義第 6 項 |
| 能執行 bash 的服務放上網際網路 | token 是主要防線；來源 IP 允許清單；遠端權限上限預設 `ask`；不用時就 `cloud-stop` 或 `cloud-down` |
| 模型的指令經 IMDS 拿到節點身分 | egress NetworkPolicy（M26）；hare-core 不綁任何 Azure 身分；第 5 階段的沙箱是根本解法 |
| 更新 digest 的 PR 不觸發檢查，或觸發無限循環 | GitHub App token（M23）；release 的路徑過濾 |
| kind 與 AKS 的平台元件版本漂移 | CI 的版本一致檢查 |
| Let's Encrypt 速率限制 | 先用 staging；M20 確認 `cloudapp.azure.com` 的限制 |
| Key Vault 名稱被軟刪除佔住 | 隨機後綴，destroy 時一併 purge |
| Terraform state 外洩或被寫壞 | 只允許 Entra ID 存取、版本控制、lease 鎖；秘密不進 state；關掉本機帳戶 |
| Azure Disk 掛不回重建的 Pod（可用區不同） | M24；單一可用區或 ZRS |
| Argo CD 本身是高權限元件 | 不對外、刪掉初始密碼；它只讀 Git，不寫回 |

## 8. 面試能講的點

- push 與 pull 兩種部署模型：為什麼 CI 不該持有叢集憑證，以及「Git 就是部署紀錄」帶來什麼好處。
- 用 digest 部署、回滾就是 `git revert`；為什麼不用 Argo CD UI 的 Rollback。
- 版本推進的兩個坑：`GITHUB_TOKEN` 開的 PR 不觸發 workflow，以及 bot 的 commit 造成無限循環。
- Terraform state：遠端儲存、鎖、bootstrap 的雞生蛋問題、為什麼秘密不能進 state、為什麼不在 CI 裡 apply。
- Terraform 與 Argo CD 的分界：Azure 資源和 K8s 物件分別由誰管。
- Workload Identity 取代保存起來的金鑰；而一個會執行不可信指令的 Pod，在雲上多了 IMDS 這個攻擊面。
- 成本控制：Free tier、單節點、`az aks stop`、預算警示、一鍵 destroy，以及實際量到的花費。
