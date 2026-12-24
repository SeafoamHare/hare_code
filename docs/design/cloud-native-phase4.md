# 雲原生第 4 階段：GitOps 與上雲（AKS）

狀態：已完成（2026-12-23，從 PR 21 開始），還沒驗證的幾項列在[第 6 節](#6-完成的定義)。下一階段見[第 5 階段計畫](cloud-native-phase5.md)。前提是第 3 階段（[計畫](cloud-native-phase3.md)）已合併到 `main`（[PR 19](https://github.com/SeafoamHare/hare_code/pull/19)）。總計畫與各階段的關係見[雲原生改造計畫](cloud-native.md)。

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

這階段原則上不改 `src/`，唯一例外已由 M21 實測確認：**client 在未帶 `--ca-file` 時需支援以 `certifi` 補齊 CA 信任鏈**（python.org macOS Python 3.12 與未裝 `ca-certificates` 的精簡 Linux 容器預設沒有系統 CA）。其餘改動全在交付流程與基礎設施。

和前三階段最大的不同是：**hare-core 第一次放到網際網路上**，而 bash 還沒有沙箱（第 5 階段才有）。所以 3.6 的對外限制與擋住 IMDS（Azure 執行個體中繼資料服務）不是加分項，而是上線的前提。

## 1. 動手前要實測

2026-12-21 在暫時 resource group `rg-hare-p4-exp`（`eastasia`、`Azure for Students` 訂閱、`AKS 1.36.1` Free tier、`Standard_B2as_v2` ×1 單區 `1`、`Azure CNI Overlay + Cilium`、`cert-manager v1.22.0`、`Envoy Gateway v1.10.1`、`External Secrets Operator 3.0.0`）完成 5.1 實測，測完即刪除整個 resource group 並 purge Key Vault：

| # | 測什麼 | 結果 | 對設計的影響 |
|---|---|---|---|
| M16 | 離台灣近的區域（例如 `japaneast`、`eastasia`）中，AKS 與候選 VM 型號是否可用、訂閱配額是否足夠 | 訂閱有系統 Policy `sys.regionrestriction`，僅開放 `eastasia`、`japaneast`、`koreacentral`、`indonesiacentral`、`australiaeast`；區域總 vCPU 配額 **6**（`Bsv2`/`Basv2` 10、`DSv3/v4` 4、**`DSv5` 為 0**）。`eastasia`（香港）無可用區限制，`Standard_B2as_v2`（2 vCPU / 8 GiB，Linux \$0.105/hr）與 `Standard_B2s_v2`（\$0.117/hr）三區皆可用；`japaneast` 無 `B2as_v2` 且 `B2s_v2` 限 1、2 區。`B2ls_v2`（4 GiB）雖較省，但單節點跑齊平台元件 + Argo CD + hare-core 偏緊 | 定為 `location = "eastasia"`、`node_vm_size = "Standard_B2as_v2"`（2 vCPU / 8 GiB）、`node_count = 1`；另 AKS 預設 OS 磁碟為 128 GiB `Premium_LRS`（P10，\$21.68/月），Terraform 改設 `os_disk_size_gb = 32`（P4，\$5.81/月）省成本 |
| M17 | `az aks get-versions` 列出的 Kubernetes 版本，和 kind 目前用的 `v1.36.1` 差多少 | `eastasia` 與 `japaneast` 的 AKS 預設 GA 版本即為 **`1.36`**（`1.36.0`～`1.36.6`，另支援 `1.37.0`～`1.37.2`）；本次以 `1.36.1` 建立與運作皆正常 | `kubernetes_version` 固定次要版本 `"1.36"`，修補版交給 AKS 的 `patch` 自動升級（3.4）；與 kind `v1.36.1` 次要版本一致，**kind 不必換版本** |
| M18 | Azure CNI Overlay 加 Cilium 是否真的執行第 3 階段的 ingress NetworkPolicy（smoke 第 10 項），以及 3.6 的 egress 規則 | **支援**：套用 Ingress（僅允許 `envoy-gateway-system` 連 `7438`）+ Egress（允許 `kube-system/kube-dns:53` 與 `0.0.0.0/0` 排除 IMDS/WireServer）後，`hare-other` namespace Pod 直連 `7438` 逾時被擋，經 Envoy Gateway 連 `wss://` 通過，Pod 內 DNS 與 GitHub HTTPS 正常（HTTP 200） | 確認採 `azure` + `overlay` + `cilium`；chart 的 `networkpolicy.yaml` 開啟 `Egress` 時**必須補上 `kube-system` 的 `kube-dns`（UDP/TCP 53）規則** |
| M19 | Envoy Gateway 的 `LoadBalancer` Service 加上 `service.beta.kubernetes.io/azure-dns-label-name` 後，能不能拿到 `<label>.<region>.cloudapp.azure.com`；`loadBalancerSourceRanges` 是否生效；WebSocket 經過 Azure LB 時的閒置逾時（Azure LB 預設 4 分鐘） | ① 加上註記後成功取得 `hare-p4-exp2612.eastasia.cloudapp.azure.com`（`20.239.44.129`）；② 加上 `loadBalancerSourceRanges` 後，清單內 IP 可 `hare ping`（`pong`），非清單 IP 連 **443 與 80 皆逾時被擋**；③ WebSocket 以預設 20 秒 ping 閒置 **270.4 秒**（> 4 分鐘）後送 `core.ping` 仍回 `pong` | 不必調 Azure LB idle timeout。但發現 **`loadBalancerSourceRanges` 會同時擋掉 port 80，導致 Let's Encrypt HTTP-01 初次簽發與 60 天自動續簽失敗**；改以 Envoy Gateway `SecurityPolicy`（`clientCIDRs`）搭 `externalTrafficPolicy: Local` 僅限制 443 的 `HTTPRoute`，保留 port 80 給 ACME（3.6） |
| M20 | cert-manager 透過 Gateway API 的 HTTP-01 向 Let's Encrypt（先用 staging）簽出 `cloudapp.azure.com` 子網域的憑證；這個網域會不會撞到速率限制 | **成功**：`cert-manager v1.22.0` 開啟 `config.enableGatewayAPI=true` 後，`letsencrypt-staging`（< 54s）與 `letsencrypt-prod`（30s，簽發者 `Let's Encrypt / CN=YR1`）皆順利簽發，未撞速率限制（`cloudapp.azure.com` 已在 Public Suffix List） | 沿用 HTTP-01 + `*.eastasia.cloudapp.azure.com`，不必買網域；Argo CD 的 cert-manager 必須開啟 `config.enableGatewayAPI: true` |
| M21 | 用 uv 裝的 Python 3.12（macOS 與 Linux），client 不帶 `--ca-file` 能不能驗證 Let's Encrypt 的憑證 | **部分失敗**：`uv` 託管 Python 3.12（macOS `3.12.10` 讀 `/private/etc/ssl/cert.pem` 128 張 CA；有裝 `ca-certificates` 的 Linux `3.12.16` 讀 `/etc/ssl/certs`）免 `--ca-file` 可過；但本機 `.venv` 所連的 **python.org macOS Python 3.12.8**（預設 0 張 CA）與**未裝 `ca-certificates` 的精簡 Linux 容器**皆失敗（`unable to get local issuer certificate`），改以 `certifi` 後回 `pong` | 屬於第 0 節預留的唯一 `src/` 修改：`rpc_client.py` 未帶 `--ca-file` 且環境未設 `SSL_CERT_FILE` 時，以 `certifi.where()` 補齊信任鏈（並在 `pyproject.toml` 顯式宣告 `certifi`） |
| M22 | External Secrets Operator 透過 Workload Identity 讀 Key Vault，同步成 `hare-auth`、`hare-llm`；改了 Key Vault 之後多久會同步過去 | **成功**：ESO `3.0.0` 透過 AKS OIDC 聯合身分 + `Key Vault Secrets User` RBAC 成功建立 `hare-auth` 與 `hare-llm`（使用 `external-secrets.io/v1` API）；`refreshInterval: 15s` 下更新 Key Vault 秘密值後 **17 秒**同步到 K8s Secret。註：安裝時 `podLabels."azure.workload.identity/use"` 必須是字串 `"true"`，否則 Helm `--set` 轉布林會讓 SSA 報錯 | 固定 ESO chart 版本 `3.0.0`（Argo CD values 中 `"true"` 加引號）；`refreshInterval` 設 `1m`，輪替時於 RUNBOOK 記錄以 `force-sync` annotation 立即觸發同步再重啟 Pod（3.7） |
| M23 | CI 在 `main` 上開出的「更新映像 digest」PR 會不會觸發必要檢查 | **會建立，但要有人核准才開始跑**（2026-12-23 依 [GitHub 文件](https://docs.github.com/en/actions/concepts/security/github_token)更正；原本記錄為「不會觸發，會卡住」，是查舊的規範，沒有實測）：`main` branch protection 設 `strict: true` 及 9 項必要檢查；目前 repo Actions 設定 `can_approve_pull_request_reviews: false`、`default_workflow_permissions: read`，而 `GITHUB_TOKEN` 開啟或更新 PR 時，`pull_request` workflow 會停在等待核准，有寫入權限的人按「Approve workflows to run」才執行。另確認 repo 目前為 `private: true` | 3.3 用 **`GITHUB_TOKEN`** 開 PR，不必建立 GitHub App；repo 要打開「Allow GitHub Actions to create and approve pull requests」（5.7）。另留意：若上雲前 repo 尚未轉公開，Argo CD 需設定唯讀 deploy key 或 GitHub App 拉取 Git |
| M24 | Azure Disk（`managed-csi`）在 Pod 重建後能不能掛回；`rollout restart` 之後用 `--resume` 接回 | **成功**：`eastasia` 內建 `managed-csi` 預設即為 **`StandardSSD_ZRS`**（區域備援、`WaitForFirstConsumer`）。node pool 固定區 `1`，`rollout restart` 後新 Pod **9 秒**就緒並掛回 `/data` 與 `/workspace`，經 `wss://` 執行 `hare chat --resume` 成功接回原 session | 直接沿用內建 `managed-csi`（已是 ZRS，不必自建 StorageClass），node pool 仍固定單一可用區 `1` |
| M25 | 一天的實際花費（node、LB、公開 IP、磁碟），以及 `az aks stop` 之後還剩下多少 | 依 `eastasia` Azure Retail Prices 與實測 `MC_*` 資源清單（1× `Standard_B2as_v2` \$2.52/天、Standard LB \$0.60/天、2× Standard Public IP \$0.24/天、2× E1 ZRS PVC \$0.03/天、OS 磁碟：預設 128 GiB P10 \$0.72/天或 32 GiB P4 \$0.19/天）：**執行中約 \$3.58/天**（P4；預設 P10 為 \$4.11/天）。實測 `az aks stop` 耗時 1m38s 進入 `Stopped`，LB、2 個 Public IP 與所有磁碟皆保留，**停機後仍計費約 \$1.06/天**（P4；預設 P10 為 \$1.59/天） | Terraform 將 `os_disk_size_gb` 設為 `32`（月省 \$15.87）；預算警示可設 \$30/月；`az aks stop` 只適合隔夜暫停，多日不用應直接 `make cloud-down`（\$0/天） |
| M26 | 在 hare-core 的 Pod 裡用 bash 存取 IMDS（`169.254.169.254`）與 Azure WireServer（`168.63.129.16`），在套用 3.6 的 egress 規則前後各試一次 | **套用前**：即使 `automountServiceAccountToken: false` 與非 root，`169.254.169.254` 的 metadata（HTTP 200，4976B）與 **kubelet identity token 端點（HTTP 200，2761B）皆可直接取得**，`168.63.129.16:53` 可連通（`:80` 預設逾時）。**套用後**：IMDS 與 WireServer（`:80`、`:53`）**全部逾時被擋**，DNS 與 GitHub HTTPS 仍為 HTTP 200 | 實證 IMDS 風險真實存在且 Cilium egress NetworkPolicy 確實攔截成功，滿足對外開放前提 |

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

**Terraform 與 Argo CD 的分界**：Terraform 只管 Azure 的資源（resource group、AKS、Key Vault、身分、預算）；叢集裡的所有 K8s 物件都由 Argo CD 從 Git 同步。例外是第一次安裝 Argo CD 本身（3.5），以及放行的來源 IP（3.6）。

## 3. 設計決定

### 3.1 部署模型：pull，不是 push

完整的理由與替代方案見 [ADR 0011](../adr/0011-gitops-with-argo-cd.md)。3.4「不在 CI 裡 `apply`」也記在同一份：兩者回答的是同一個問題，誰握有改正式環境的權限。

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
- **用 `GITHUB_TOKEN` 開 PR，不用 GitHub App**：`GITHUB_TOKEN` 開的 PR，必要檢查要等人按「Approve workflows to run」才開始跑（M23），PR 每次更新後也要再按一次。這個 PR 本來就由人合併，多按一次的成本很低。
  換來的是 CI 不必新增任何秘密：GitHub App 的檢查會自動開始，但要保存一把長期有效、能寫入 repo 的私鑰。上版變得頻繁，或想讓這個 PR 自動合併時，再考慮 App。
  寫入權限（`contents`、`pull-requests`）只給 `digest-pr` 這個 job，token 在 job 結束時失效。repo 的設定步驟在 [RUNBOOK](../RUNBOOK.md)。
- **同時最多一個 digest PR**：`scripts/open-digest-pr.sh` 固定用 `bot/aks-digest` 分支，每次都從最新的 `main` 重寫。上一個還沒合併時，直接改成新的版本，不會堆積舊的 PR，也不會先合併新的、再合併舊的而退版。
- **不用 Argo CD Image Updater**：它在叢集裡直接寫回 Git，跳過 PR 與檢查；而且叢集要握有 Git 的寫入權限，和 3.1「叢集只讀 Git」的方向相反。
- **不讓 CI 直接 commit 到 `main`**：`main` 有 branch protection，替 bot 開例外等於替它開一條不經檢查的路。
- 設定的修改（例如 `remote.bashMax`、log level）不經過映像，直接改 `deploy/envs/aks/hare-core.yaml` 開 PR 就好。這就是第 0 節「改一行設定」的路徑。

### 3.4 Terraform：管 Azure，不管叢集內部

- **目錄**：
  - `infra/bootstrap/`：建 `make cloud-down` 之後仍要留著的東西：Terraform state 用的 resource group、Storage Account 與 container，訂閱層級的預算警示（3.8），以及 External Secrets 的 user-assigned identity 與 Key Vault 名稱的隨機後綴（3.7）。它自己的 state 只放在本機，不提交，因為很小，而且隨時可以 `terraform import` 回來。這是解決「state 要放在 Terraform 建的東西裡」的雞生蛋問題。
  - `infra/aks/`：`backend "azurerm"`（`use_azuread_auth = true`，用 blob lease 鎖住 state），建立其他所有資源。
- **state 的保護**：Storage Account 關掉匿名讀取與 shared key，只允許 Entra ID 驗證；開啟 blob 版本控制，state 被寫壞時可以回復。
  provider 要設 `storage_use_azuread = true`，否則它預設用 shared key 存取，關掉之後就會失敗。
  訂閱的 Owner 沒有資料層權限，所以 bootstrap 另外把 `Storage Blob Data Contributor` 指派給執行的人；指派要一段時間才生效，`cloud-up.sh` 會重試 `terraform init`。
  bootstrap 的本機 state 例外：`azurerm_storage_account` 一定會把 access key 寫進去。shared key 已關閉，實測用 key 存取會得到 `KeyBasedAuthenticationNotPermitted`，所以這把 key 沒有作用；但不要重新開啟 shared key，也不要提交這份 state。
  **秘密的值不進 state**（[ADR 0012](../adr/0012-hare-core-on-the-public-internet.md)）：Terraform 只建立 Key Vault 和權限，不建立 secret 的值（3.7）。`azurerm_kubernetes_cluster` 會把 kubeconfig 存進 state，所以要關掉本機帳戶（見下），state 裡就沒有 admin 憑證。
- **AKS 的設定**：
  - `sku_tier = "Free"`：控制平面不收費，沒有 SLA。作品集 demo 不需要 SLA。
  - 一個 system node pool，1 個節點，固定於可用區 `1`（`zones = ["1"]`），VM 型號 `Standard_B2as_v2`（2 vCPU / 8 GiB RAM），OS 磁碟 `os_disk_size_gb = 32`（P4 LRS，取代預設 128 GiB P10，依 M16、M25）。
  - `oidc_issuer_enabled`、`workload_identity_enabled`：External Secrets 用 Workload Identity 存取 Key Vault，不保存任何 client secret。
  - `network_plugin = "azure"`、`network_plugin_mode = "overlay"`、`network_data_plane = "cilium"`、`network_policy = "cilium"`（M18）。
  - `local_account_disabled = true` 加上 Entra ID 整合與 Azure RBAC：`kubectl` 用 `az aks get-credentials` 加 `kubelogin` 登入，叢集上不存在長期有效的 admin 憑證。
    開啟 Azure RBAC 之後，訂閱的 Owner 也不能操作叢集內的物件，所以 Terraform 另外把 `Azure Kubernetes Service RBAC Cluster Admin` 指派給執行的人，範圍只有這個叢集。
  - `automatic_upgrade_channel = "patch"`、節點 OS 映像自動更新，並設定維護時段。
    `kubernetes_version` 因此只寫到次要版本 `"1.36"`：寫死 `"1.36.1"` 的話，AKS 自動升級之後，Terraform 會一直想改回舊版。
- **provider 固定版本**，提交 `.terraform.lock.hcl`。`azurerm` 用 5.x；它預設不再自動註冊 resource provider（訂閱已在 M16～M26 註冊過，新訂閱要先手動註冊）。
- **CI 只做靜態檢查**：`terraform fmt -check`、`terraform validate`（`-backend=false`），加上 `trivy config` 掃 IaC 的設定錯誤。這三項都不需要 Azure 的憑證。
  `trivy config` 擋 HIGH 與 CRITICAL，略過三條並在程式碼裡註明理由：AKS 的 API server（AZU-0041）、state 的 Storage Account（AZU-0012）和 Key Vault（AZU-0013，5.5 加上）都沒有限制來源 IP。三者都只接受 Entra ID 登入，而開發者的 IP 會變，鎖 IP 會把自己擋在外面（ADR 0012）。hare-core 的 443 仍然限制來源 IP（3.6）。
- **不在 CI 裡 `apply`**：基礎設施很少改，每次 apply 都牽涉費用；要在 CI 裡 apply，就得給 CI 一個權限很大的 Azure 身分（建 AKS 需要訂閱層級的權限）。`make cloud-up`／`make cloud-down` 在本機執行，用開發者自己的 `az login`。
  PR 上跑 `terraform plan`（需要 OIDC 聯合身分）列為加分。

### 3.5 Argo CD：一次性的 bootstrap，之後全部交給 Git

- `make cloud-up` 在 `terraform apply` 與上傳秘密（3.7）之後，用固定版本的 Helm chart（`10.20.12`，Argo CD `v3.6.6`）安裝 Argo CD，再套用一個根 Application（`deploy/argocd/root.yaml`）。**除了放行的來源 IP（3.6），這是整個流程中唯一一次命令式的叢集操作**，之後的一切都從 Git 來。
  安裝步驟在 `scripts/argocd-install.sh`，只認 `CONTEXT`，所以也能在 kind 上試。`cloud-up.sh` 用暫時的 kubeconfig 呼叫它，不改動開發者目前的 context。
- **Argo CD 用唯讀的 deploy key 讀 Git**：M23 實測時 repo 是 private，現在已經公開，做法不變。私鑰放在不提交的 `infra/bootstrap/argocd-deploy-key`，用 `--from-file` 寫成 Secret `argocd/hare-code-repo`，不經過命令列參數。
  金鑰由開發者自己產生並登記到 GitHub；沒有這個檔案時，`cloud-up.sh` 在建立任何資源之前就停下來，並印出要執行的指令。repo 轉公開之後同一條路仍然能用。
- **Argo CD 監看 `main`**，所以 `deploy/argocd/` 合併之前，根 Application 找不到東西可以同步。順序是先合併，再執行 `make cloud-up`。
- 根 Application 指向 `deploy/argocd/apps/`（app-of-apps），每個檔案是一個 Application，用 sync wave 排出順序：

  | wave | Application | 來源 |
  |---|---|---|
  | -3 | `envoy-gateway` | 上游的 Helm chart `v1.10.1`，也帶來 Gateway API 的 CRD |
  | -2 | `cert-manager`、`external-secrets` | 上游的 Helm chart：cert-manager `v1.22.0`（開啟 `config.enableGatewayAPI: true`，M20）、External Secrets `3.0.0`（5.5 加上 `podLabels."azure.workload.identity/use": "true"`（M22），以及 ServiceAccount 的 `azure.workload.identity/client-id` 註記，3.7） |
  | -1 | `platform` | `deploy/envs/aks/platform/`：namespace `hare`（5.4）、ClusterSecretStore 與 ExternalSecret（5.5）；`deploy/gateway/aks/`：GatewayClass、EnvoyProxy、Gateway、ClusterIssuer、Certificate（5.6） |
  | 0 | `hare-core` | `deploy/charts/hare-core`，加上 `deploy/envs/aks/hare-core.yaml` |

- **`envoy-gateway` 要比 `cert-manager` 早一個 wave**：cert-manager 只在啟動時檢查 Gateway API 的 CRD 在不在，晚到的話要重啟才會生效。
- **sync wave 要等前一波健康，得自己設定**：Argo CD 從 1.8 起不再評估 `Application` 的健康狀態，沒有設定時，app-of-apps 的 wave 只決定建立的順序，不會等。`deploy/argocd/values.yaml` 用 `resource.customizations.health.argoproj.io_Application` 補回官方文件提供的檢查。
  只有官方的檢查還不夠：`platform` 自己也有 wave，同步到一半、只有 namespace 存在時會短暫回報 `Healthy`，`hare-core` 就提早部署（5.5 在 kind 上實測）。所以再加一條：還沒 `Synced` 的 Application 一律算 `Progressing`。
  代價是：任何一個 Application 一直無法 `Synced`，後面的 wave 就全部停住。
- **把 AKS 對 webhook 的改動寫進 Git**：AKS 的 admissions enforcer 會在每個 webhook 的 `namespaceSelector` 加上兩條規則（`control-plane`、`kubernetes.azure.com/managedby`），避免影響系統 namespace，改回去之後又會加上。
  cert-manager 的 chart 自己也定義了這個清單，所以在 AKS 上幾乎一直是 `OutOfSync`，只在每次重新同步後閃過不到一秒的 `Synced`；後面的 wave 要剛好碰上那一刻才會放行（2026-12-22 第一次 `make cloud-up` 因此卡了約 20 分鐘；kind 沒有這個元件）。
  `apps/cert-manager.yaml` 用 chart 的 `webhook.validatingWebhookConfiguration.namespaceSelector` 寫出同樣的三條，內容和順序都要一致，Git 就等於實際狀態。這會取代 chart 的預設清單，升級 cert-manager 時要比對。
  不用 `ignoreDifferences`：受影響的只有這一個 chart，而且同步時 Argo CD 仍會先刪掉那兩條。不用 `admissions.enforcer/disabled`：那會連 AKS 對系統 namespace 的保護一起拿掉。
- **`hare` namespace 由 `platform` 管理**，帶著 kind 上由 Makefile 加的兩個 label：`pod-security.kubernetes.io/enforce=restricted`、`hare-code/gateway-routes=allowed`。
  它標上 `Prune=false`、`Delete=false`：刪掉 namespace 會連 PVC（session、記憶、workspace）一起刪掉，不能因為 Git 裡少了一個檔案就發生。
- 用不到的 Argo CD 元件不裝：Dex（沒有 SSO）、notifications、ApplicationSet controller。單節點的 CPU 只剩約 0.7 核可以分配。
- **kind 和 AKS 用同一份 chart**，差異只放在 `deploy/envs/aks/` 的 values。kind 仍然用 `make k8s-up`，讓 CI 的 `k8s` smoke 維持快速，不需要 Argo CD。
  代價是平台元件的版本寫在兩個地方（`scripts/k8s-gateway.sh` 和 `deploy/argocd/apps/`），所以加一個 CI 檢查（`make deploy-check`），比對兩邊的版本是否一致，並用 AKS 的 values 檢查 chart。
- Argo CD 不對外：用 `make cloud-argocd`（`port-forward`）看 UI。初始的 admin 密碼登入後就刪掉。
- 這一階段不讓 Argo CD 管理它自己。

### 3.6 入口、憑證與對外暴露

這一節和 3.7 的「秘密的值不經過哪些地方」一起構成上公網後的安全邊界，擋得住與擋不住的情況見 [ADR 0012](../adr/0012-hare-core-on-the-public-internet.md)。

- `deploy/gateway/aks/` 的 `EnvoyProxy` 把 Envoy 的 Service 設成 `LoadBalancer`、加上 `service.beta.kubernetes.io/azure-dns-label-name` 取得網域，並設 `externalTrafficPolicy: Local` 保留真實客戶端 IP。kind 的 `hostPort` 設定留在 `deploy/gateway/` 原地，不受影響。
- **憑證**：`ClusterIssuer` 分成 `letsencrypt-staging` 和 `letsencrypt-prod`，用 Gateway API 的 HTTP-01 驗證（M20）。所以 Gateway 要多一個 port 80 的 listener 給 ACME 驗證用。先用 staging，確認流程正確後再換 prod（只改 `Certificate` 的 `issuerRef` 一行），避免撞到速率限制。
  兩個 issuer 都不填 email：Let's Encrypt 不要求，也就不必把信箱寫進公開的 repo。
  網域固定為 `hare-ncnv7khy.eastasia.cloudapp.azure.com`，沿用 Key Vault 的隨機後綴，重建之後不變。
  client 不再需要 `--ca-file`（M21 實測需由 client 以 `certifi` 補齊 CA 信任鏈）；`--ca-file` 照常保留給 kind 使用。
- **只開給指定的來源 IP**：依 M19 實測，Azure LoadBalancer 的 `loadBalancerSourceRanges` 會在 L4 同時擋住 port 80 與 443，會讓 Let's Encrypt HTTP-01 初次簽發與自動續簽失敗。因此改在 Envoy Gateway 使用 **`SecurityPolicy`（`authorization`）**，分成兩條，只有第一條在 Git 裡（ADR 0012）：

  | 規則 | 綁在哪裡 | 內容 | 從哪裡來 |
  |---|---|---|---|
  | `deny-by-default` | Gateway 的 443 listener（`sectionName: https`） | `defaultAction: Deny` | `deploy/gateway/aks/`，Argo CD 同步 |
  | `allowed-ips` | namespace `hare` 的 `HTTPRoute` `hare-core` | `defaultAction: Deny`，放行 `clientCIDRs` | 不提交的 `infra/bootstrap/allowed-ips`，`make cloud-allow-ip` 套用 |

  綁在 `HTTPRoute` 的規則會覆蓋綁在 Gateway 的規則，所以 `allowed-ips` 自己也要寫 `defaultAction: Deny`。port 80 的 listener 不受影響，仍然能回應 ACME 驗證。
  2026-12-22 在拋棄式 kind 叢集（Envoy Gateway `v1.10.1`、443 用 TLS、兩個不同 IP 的 client）實測：只有第一條時兩個 client 都是 403；加上第二條後，清單內 200、清單外 403；刪掉第二條後都回到 403；先有規則、後有路由也正確；格式錯誤的 CIDR 會被 API server 拒絕，原本的規則不變；port 80 全程是 200。
  Argo CD 不會動到 `allowed-ips`：它不在 Git 裡，也沒有 Argo CD 的追蹤標記，強制同步並 prune 之後還在（5.6 實測）。AKS 上看到的是真實的客戶端 IP：只放行筆電的公開 IP，筆電就連得到（5.6 上線時確認）。
  `allowed-ips` 需要 Envoy Gateway 的 CRD（wave -3）和 namespace `hare`（wave -1），所以 `cloud-up.sh` 最後才呼叫 `cloud-allow-ip.sh`，由它等這兩樣出現。檔案不存在時，和缺少 deploy key 一樣，在建立任何資源之前就停下來。
  IP 變了、或是要給面試官 demo 時，改檔案再執行一次 `make cloud-allow-ip`；demo 完要改回來。
  這是 HTTP 層的規則：清單以外的 IP 仍然能和 Envoy 完成 TLS，之後得到 **403**（`RBAC: access denied`），請求不會轉送到 hare-core。
  hare-core 能執行 bash，bash 又還沒有沙箱。token 有 256 位元，是主要防線，但沒有理由讓整個網際網路都能碰到 hare-core 的握手。
- **擋住 IMDS**：bash 跑在 hare-core 的 Pod 裡，模型下的指令能存取節點的網路。M26 已實證在 Azure 上，`169.254.169.254` 即使在 `automountServiceAccountToken: false` 與非 root 下仍可直接換到節點受控身分（kubelet identity）的 token。
  chart 的 NetworkPolicy 加上 egress 規則：允許 `kube-system` 的 `kube-dns`（UDP/TCP 53，M18），以及對外 `0.0.0.0/0` 但擋掉 `169.254.169.254/32` 與 `168.63.129.16/32`（M26）。
  hare-core 的 ServiceAccount 不綁任何 Workload Identity（已經是 `automountServiceAccountToken: false`），它本來就不需要存取 Azure。
- [ADR 0007](../adr/0007-run-hare-core-on-kubernetes.md) 寫的「模型的指令連得到 `127.0.0.1:7437`」仍然成立；IMDS 是上雲之後才出現的新攻擊面。兩者都要等第 5 階段的沙箱，才能從根本解決。

### 3.7 秘密：Key Vault 加 External Secrets

- Key Vault 用 RBAC 模式，讀與寫分成兩個身分，範圍都只限這個 Key Vault：

  | 誰 | 角色 | 怎麼登入 |
  |---|---|---|
  | External Secrets（讀） | `Key Vault Secrets User` | ServiceAccount 透過 Workload Identity 對應到一個 user-assigned identity |
  | 執行 `make cloud-up` 的開發者（寫） | `Key Vault Secrets Officer` | 自己的 `az login` |

  開發者的角色要另外指派：訂閱的 Owner 能建立 Key Vault，但沒有資料層權限，寫入秘密會得到 403（和 3.4 的 state、AKS 相同）。指派要一段時間才生效，上傳的腳本遇到 403 要重試。
- **會寫進 Git 的值，重建之後不能變。** Git 裡要寫 Key Vault 的網址（ClusterSecretStore）和 identity 的 client ID（`deploy/argocd/apps/external-secrets.yaml`）。
  如果兩者都由 `infra/aks` 產生，每次 `cloud-down` 再 `cloud-up` 都會換新值，Git 裡的就失效，要再合併一個 PR 才會恢復。所以依生命週期分開：

  | 放在哪裡 | 資源 | 為什麼 |
  |---|---|---|
  | `infra/bootstrap`（保留） | user-assigned identity、Key Vault 名稱的隨機後綴 | 值要固定；identity 不收費，單獨存在時沒有任何權限 |
  | `infra/aks`（一起拆掉） | Key Vault、兩個角色指派、聯合身分（federated credential） | 聯合身分綁定叢集的 OIDC issuer，每次重建都不同 |

  `cloud-lib.sh` 從 bootstrap 的輸出取得名稱，用 `TF_VAR_*` 交給 `infra/aks`。client ID 和 Key Vault 的網址都不是秘密，可以提交。
  `cloud-up.sh` 在建立叢集之前比對 Git 與 bootstrap 的輸出，不一致就停下來，並印出要改的檔案和值；第一次建立時一定會停在這裡一次。
- ClusterSecretStore 用 `conditions` 限制只有 namespace `hare` 能引用。
  External Secrets 的文件通常建議改用 `serviceAccountRef`，讓 controller 自己沒有 Azure 權限；M22 測的是把身分掛在 controller 上，這裡沿用。它的風險是能建立 SecretStore 的人都能借用這個身分，而這個叢集裡只有管理者與 Argo CD 能建立。
- `ExternalSecret` 同步出 `hare-auth`（`tokens`）和 `hare-llm`（`NVIDIA_API_KEY`）。名稱和第 3 階段相同，**所以 chart 完全不用改**，chart 只引用 Secret 的名稱。
- **秘密的值不經過 Git、Terraform 或命令列參數**：
  - `make cloud-token`：在同一個行程裡產生 token 與雜湊，雜湊寫進權限 600 的暫存檔，用 `az keyvault secret set --file` 上傳，token 寫進 `TOKEN_OUT`。做法和 `scripts/k8s-token.sh` 相同。
    `make cloud-up` 和 `make cloud-token` 預設寫進 `~/.hare/token`，`make cloud-smoke` 也從這裡讀：每次重建都換 token，印在終端機上容易忘了存，也會留在捲動紀錄裡。
  - `make cloud-llm-key`：從 `.env` 讀 `NVIDIA_API_KEY`，同樣經過檔案上傳。檔案結尾不能有換行，否則換行會成為金鑰的一部分。
  - 上傳都要加 `--output none`：`az keyvault secret set` 預設會把秘密的值印在輸出裡。
  - Key Vault 的秘密名稱只能用英數字和 `-`，所以取名 `hare-auth-tokens`、`hare-llm-api-key`，由 ExternalSecret 對應到 `tokens`、`NVIDIA_API_KEY`。
- **先上傳秘密，再安裝 Argo CD。** `cloud-up.sh` 的順序是 `terraform apply` → Key Vault 裡缺少的秘密自動上傳（已經有的不動） → `argocd-install.sh`。
  Key Vault 是空的時，ExternalSecret 是 `Degraded`（Argo CD 內建的健康檢查），`platform` 就不健康，wave 0 的 `hare-core` 不會部署（前提是 3.5 的健康檢查）；補上秘密之後會自動恢復。Key Vault 會跟著 `cloud-down` 拆掉，所以每次重建都會遇到，不只第一次。
  代價是每次重建都換一個新的 token，client 要跟著更新。`.env` 沒有 `NVIDIA_API_KEY` 時，和缺少 deploy key 一樣，在建立任何資源之前就停下來。
- **輪替**：更新 Key Vault 之後，External Secrets 在 `refreshInterval` 內同步（M22）；hare-core 只在啟動時讀 token 與金鑰，所以還要重啟 Pod。
  兩支腳本在 hare-core 已經部署時，會加上 `force-sync` 註記、確認 K8s Secret 已經是新的值，再重啟；順序反了，新的 Pod 會讀到舊的值。
  這一階段把「重啟」當成維運動作，寫進 RUNBOOK，不算部署。讓 hare-core 偵測檔案變更自動重讀，留到第 6 階段。
- 選 External Secrets 的理由只記在這裡，不另寫 ADR：chart 只引用 Secret 名稱，換成別的機制只要改 `deploy/envs/aks/platform/`，反悔的成本很低。長期有效的規則（秘密的值不經過 Git、state、命令列參數）屬於安全邊界，記在 ADR 0012。
- **為什麼不用 SOPS／Sealed Secrets**：加密後的秘密會進入 Git 歷史，解密金鑰又是另一把要管的秘密。
  **為什麼不用 AKS 的 Key Vault CSI driver**：它直接掛成檔案，很適合 `tokens`，但 LLM 金鑰是環境變數，還是得同步成 Secret；兩種機制並存不如只用一種。External Secrets 也不綁定 Azure。
- Key Vault 的名稱全 Azure 唯一，所以加上隨機後綴。後綴固定之後，每次重建都用同一個名稱，因此 destroy 時必須 purge（`purge_soft_delete_on_destroy`），否則名稱會被軟刪除佔住；也因此不開 purge protection。

### 3.8 成本

- 控制平面 Free tier；1 個節點；預算用 `azurerm_consumption_budget_subscription` 設警示，收信地址放在不提交的 `infra/bootstrap/terraform.tfvars`。
  **預算設在訂閱層級，而且放在 `infra/bootstrap`**：節點、磁碟、LB 和公開 IP 都在 AKS 自動建立的 `MC_*` resource group，只看 `infra/aks` 自己的 resource group 會漏掉幾乎所有費用；放在 bootstrap，`cloud-down` 之後警示還在，才抓得到忘了刪的殘留資源。
- `az aks stop`／`start`（指令在 [RUNBOOK](../RUNBOOK.md#在-aks-上執行)，沒有另外包成 make target）：不用時把節點停掉（省 \$2.52/天 VM 費），但 Standard LB（\$0.60/天）、2 個公開 IP（\$0.24/天）與磁碟（約 \$0.22/天）仍然計費，停機狀態約剩 \$1.06/天（M25）；因此只適合隔夜暫停，多日不用直接 `make cloud-down`。
- `make cloud-down`：`terraform destroy`，只保留 `infra/bootstrap` 的資源。完成後用 `az resource list` 確認沒有殘留，包括 AKS 自動建立的 `MC_*` resource group 裡的磁碟與 IP。
  例外是 `NetworkWatcherRG`：訂閱第一次建 VNet 時由 Azure 自動建立，不收費，檢查時略過。
- 每天的花費記在 RUNBOOK，依牌價和實際的資源清單計算（M25）。

### 3.9 設定（Terraform 變數，名稱為暫定）

| 變數 | 預設 | 意義 |
|---|---|---|
| `location` | `"eastasia"`（M16） | 區域（訂閱 Policy 允許且三區皆無機型限制） |
| `kubernetes_version` | `"1.36"`（M17） | 固定次要版本，與 kind 一致，升級時改這裡；修補版由 AKS 自動升級 |
| `node_vm_size`、`node_count`、`os_disk_size_gb` | `"Standard_B2as_v2"`、`1`、`32`（M16、M25） | 單節點 2 vCPU / 8 GiB，P4 OS 磁碟省成本 |
| `budget_amount`、`alert_email` | 無（必填，建議約 30 USD/月；金額以訂閱的計費幣別計算，本訂閱是 TWD，填 `1000`） | 放在不提交的 `infra/bootstrap/terraform.tfvars` |

網域的 DNS label 寫在 K8s 物件（`deploy/gateway/aks/`）裡，由 Argo CD 管理；放行的來源 IP 只在不提交的 `infra/bootstrap/allowed-ips`（3.6）。**兩者都不在 Terraform 再寫一份**。兩邊各寫一份，就會有兩個真相。

## 4. 要新增和修改的檔案

```text
infra/
  bootstrap/                     state 用的 resource group、Storage Account、container，訂閱的預算警示（本機 state）
    identity.tf                  External Secrets 的 user-assigned identity、Key Vault 名稱的隨機後綴（5.5）
  aks/
    versions.tf                  provider 固定版本、backend "azurerm"
    main.tf                      resource group、AKS
    keyvault.tf                  Key Vault、讀與寫的角色指派、聯合身分（5.5）
    variables.tf、outputs.tf、.terraform.lock.hcl
deploy/
  argocd/
    values.yaml                  Argo CD 自己的 Helm values（Application 健康檢查、關掉用不到的元件）
    root.yaml                    app-of-apps
    apps/                        cert-manager、envoy-gateway、external-secrets、platform、hare-core
  gateway/aks/                   EnvoyProxy（LoadBalancer、DNS label）、預設拒絕的 SecurityPolicy、GatewayClass、Gateway、ClusterIssuer、Certificate
  envs/aks/
    hare-core.yaml               image.digest、hostname、storageClassName、remote 上限
    platform/                    namespace.yaml（5.4）；secrets.yaml：ClusterSecretStore、ExternalSecret ×2（5.5）
.github/workflows/release.yml    main：build → Trivy → push GHCR → 開更新 digest 的 PR
scripts/
  cloud-up.sh                    bootstrap → terraform apply（5.3）→ 上傳缺少的秘密（5.5）→ argocd-install.sh（5.4）
  argocd-install.sh              安裝 Argo CD → 寫入 deploy key → 套用 root
  cloud-down.sh                  terraform destroy → 列出殘留的資源
  cloud-kubeconfig.sh、cloud-lib.sh   make cloud-kubeconfig；cloud-*.sh 共用的函式
  cloud-token.sh、cloud-llm-key.sh   make cloud-token、make cloud-llm-key
  cloud-allow-ip.sh              make cloud-allow-ip：套用不提交的來源 IP 清單（5.6）
  new_token.py                   產生 token 與雜湊，k8s-token.sh 與 cloud-token.sh 共用
  open-digest-pr.sh              release.yml 用它開或更新 digest 的 PR（5.7）
  smoke-cloud.sh                 make cloud-smoke：5.7 的驗收
  check-platform-versions.sh     kind 與 Argo CD 的平台元件版本一致
docs/adr/0011-gitops-with-argo-cd.md   pull 模式、digest、回滾就是 revert、CI 不 apply
docs/adr/0012-hare-core-on-the-public-internet.md   上公網後的安全邊界：來源 IP、IMDS、身分、秘密
```

修改：chart 的 `values.yaml`、`statefulset.yaml`（`image.digest`）、`networkpolicy.yaml`（egress，含 `kube-dns`）；`src/hare_code/rpc_client.py`、`pyproject.toml`、`uv.lock`（M21：`certifi` CA 信任鏈）；`.github/workflows/ci.yml`（`terraform` job、版本一致檢查）；`Makefile`（`cloud-*`）；`.gitignore`（`*.tfstate`、`terraform.tfvars`、`.terraform/`、`infra/bootstrap/allowed-ips`）；
`docs/RUNBOOK.md`、`README.md`、`docs/design/cloud-native.md`；ADR 0007 補一段修訂（映像來自 registry、平台元件由 Argo CD 管理）。

## 5. 工作清單

依序做，每一步各自一個 commit。5.2 不需要 Azure；5.3 之後需要訂閱，做完一段就 `make cloud-down`。

### 5.0 收尾第 3 階段

- [x] 合併 `feat/C3-remote`（[PR 19](https://github.com/SeafoamHare/hare_code/pull/19)），從 `main` 開 `feat/C4-1-gitops`。
- [x] `cloud-native-phase3.md` 與總計畫的狀態改為已合併。

### 5.1 實測

- [x] 依第 1 節的 M16 到 M26 實測，結果填回表格。
      - 任何一項不成立時，先改這份文件，再動手。（已依 M16～M26 結果更新 0、1、3.4～3.9、4 與 5.6）

### 5.2 映像推到 GHCR

- [x] 先寫 ADR 0011（GitOps：pull 模式、CI 不持有任何雲端或叢集憑證、用 digest 部署、回滾就是 `git revert`、Terraform 不在 CI 裡 apply；考慮過的替代方案：CI 跑 `helm upgrade`、Argo CD Image Updater、Flux）。
- [x] `release.yml`：`main` 上、路徑過濾（3.3），build → Trivy → push，輸出 digest；GHCR package 設為公開。
- [x] chart 加 `image.digest`；`helm lint` 和 kind smoke 照舊通過（digest 是空的）。
      - 驗收：合併一個改到 `src/` 的 PR 之後，GHCR 上出現 `sha-<commit>`；沒有登入也拉得到。（通過：PR 25 合併後自動推出 `sha-bc83252`，不登入就讀得到）
      - 驗收：故意引入一個 CRITICAL 弱點時，Trivy 失敗，映像沒有被推送。（**未測**：掃描在推送之前，失敗就會中止 job，但沒有用真的弱點試過）
      - 驗收：只改 `deploy/` 或文件的 commit 不會觸發 release。（通過：PR 23、28、29、30 只改 `deploy/`，PR 27 只改文件、腳本和 workflow，合併後都沒有觸發）

### 5.3 Terraform

- [x] `infra/bootstrap`、`infra/aks`；`make cloud-up`（到 AKS 建好為止）、`make cloud-down`、`make cloud-kubeconfig`。Key Vault 與 identity 留到 5.5。（2026-12-22 已 `apply`，AKS `1.36.6`，建立約 6 分鐘，拆除約 5 分鐘）
- [x] CI 加 `terraform` job（`fmt -check`、`validate`、`trivy config`），並加進 branch protection 的必要檢查。（2026-12-23 在第 5 階段 5.0 設定，連同原有的九項共十項）
      - 驗收：從零開始 `make cloud-up` 建出叢集；馬上再 apply 一次，顯示沒有變更。（通過：兩份設定的 `plan -detailed-exitcode` 都是 0）
      - 驗收：`make cloud-down` 之後，`az resource list` 只剩 `infra/bootstrap` 的資源（`NetworkWatcherRG` 除外，3.8）。（通過：2026-12-23 只剩 state 的 Storage Account、External Secrets 的身分和 `NetworkWatcherRG`；沒有殘留的磁碟、公開 IP，也沒有軟刪除的 Key Vault）
      - 驗收：`kubectl` 用 Entra ID 登入可以列出節點；訂閱層級的預算建立成功（`Azure for Students` 是否支援要在這時確認）。（通過：節點 `Ready`、kubeconfig 只有 `kubelogin` 的 `exec`；`Azure for Students` 支援訂閱層級的預算）
      - 驗收：state 裡找不到 admin kubeconfig，也找不到任何秘密的值。（通過：`infra/aks` 的 state 沒有任何憑證；bootstrap 的例外見 3.4）

### 5.4 Argo CD 與平台元件

這一步只把 GitOps 的骨架架起來。hare-core 的 Pod 要掛載 `hare-auth`，那是 5.5 才有的；Gateway 與憑證屬於 5.6。所以這一步結束時，`hare-core` 停在 `Progressing` 是預期的，「全部 `Healthy`」移到 5.6 驗收。

- [x] `deploy/argocd/`（`values.yaml`、`root.yaml`、五個 Application 與 sync wave）、`deploy/envs/aks/`（`hare-core.yaml`、`platform/namespace.yaml`）。`hare-core.yaml` 先設 `gateway.enabled: false`，5.6 有了 Gateway 再打開。
- [x] `scripts/argocd-install.sh`，由 `cloud-up.sh` 呼叫；`make cloud-argocd`。
- [x] `check-platform-versions.sh` 與 `make deploy-check`，加進 CI 的 `k8s` job。
      - 2026-12-22 在拋棄式 kind 叢集上用同一支腳本、同一組 Application 試過（Git 來源換成本機副本）：依 wave 順序等前一波健康；四個平台 Application 都是 `Synced`／`Healthy`，`hare-core` 只等 `hare-auth`；刪掉的 Service 1 秒內建回；從 Git 移除 namespace 的檔案，namespace 與 PVC 都還在。
        沒有試到的是 AKS 與 deploy key（SSH），留給下一項。
- [x] 上線（需要開發者操作）：登記 deploy key → 合併到 `main` → 手動執行一次 release（`workflow_dispatch`；這個分支沒有改到映像的輸入，合併不會觸發）→ 把 digest 寫進 `deploy/envs/aks/hare-core.yaml` → `make cloud-up`。
      - 驗收：`make cloud-up` 之後，除了查看狀態，不再下任何 `kubectl`／`helm`；`envoy-gateway`、`cert-manager`、`external-secrets`、`platform` 都是 `Synced`／`Healthy`，而且依 wave 的順序建立。（狀態與順序通過：2026-12-22 依 −3 → −2 → −1 → 0 建立；「不再下任何指令」未通過：`cert-manager` 卡住，補跑了一次 `scripts/argocd-install.sh`，修正見 3.5。2026-12-23 從零重跑，通過：中途沒有補任何指令，全部 `Synced`／`Healthy`）
      - 驗收：`hare-core` 是 `Synced`，Pod 只因為缺少 `hare-auth` 而等待，沒有其他錯誤。（不再適用：5.5 先上線，`hare-auth` 已經存在，Pod 直接 `Ready`）
      - 驗收：手動刪掉 hare-core 的 Service，Argo CD 會把它建回來（selfHeal）。（通過：約 1 秒）
      - 驗收：把 `scripts/k8s-gateway.sh` 或 `deploy/argocd/apps/` 其中一邊的版本改掉，`make deploy-check` 失敗。（通過）

### 5.5 秘密

線上的驗收要等 5.4 上線（合併到 `main`、有映像的 digest、`make cloud-up`）；程式與文件可以先寫。

- [x] 先寫 [ADR 0012](../adr/0012-hare-core-on-the-public-internet.md)（hare-core 放上網際網路後的安全邊界）。5.5 和 5.6 都在實作它。
- [x] `infra/bootstrap`：identity 與 Key Vault 名稱的後綴；`infra/aks`：Key Vault、兩個角色指派、聯合身分（3.7）。Key Vault 略過 `AZU-0013` 並註明理由。
- [x] `deploy/envs/aks/platform/`：ClusterSecretStore 與兩個 ExternalSecret；`deploy/argocd/apps/external-secrets.yaml`：Workload Identity 的 label 與註記。
- [x] `make cloud-token`、`make cloud-llm-key`；`cloud-up.sh` 在安裝 Argo CD 之前上傳缺少的秘密。
      - 2026-12-22 在拋棄式 kind 叢集上試過：真的 Argo CD 與 External Secrets，Key Vault 換成 `fake` provider，`az` 與 `terraform` 換成替身。
        空的 Key Vault 擋住 `hare-core`，補上秘密後 13 秒內全部 `Healthy`；輪替後舊 token 得到 401，新 token 得到 `pong`；token 與金鑰不在 Application 的狀態與 `az` 的參數裡；403 會重試。
        沒有試到的是 Azure 本身（Key Vault、角色指派、Workload Identity），留給下一項。
- [x] 上線（需要開發者操作）：合併到 `main` → `make cloud-up`。（`infra/bootstrap` 已於 2026-12-22 套用，client ID 與 Key Vault 名稱已寫進 `deploy/`）
      - 驗收：從零開始 `make cloud-up`，中途不用補任何指令，`hare-auth`、`hare-llm` 就由 External Secrets 建立，`platform` 是 `Healthy`，hare-core 的 Pod 是 `Ready`。（結果通過；「中途不用補任何指令」未通過，原因同 5.4。2026-12-23 從零重跑，通過）
      - 驗收：Git、Terraform state、Argo CD 的 Application 狀態、命令列歷史與腳本的輸出裡都找不到金鑰；token 原文只出現在產生它的那一次輸出（或 `TOKEN_OUT`）。（通過：另外查過 Argo CD 與 hare-core 的 log，以及 base64 的形式）
      - 驗收：`make cloud-down` 再 `make cloud-up`，不改 Git，秘密照樣同步。（通過：2026-12-23 重建後兩個 ExternalSecret 都是 `SecretSynced`）
      - 驗收：照 RUNBOOK 輪替 token 之後，舊 token 得到 401，新 token 可以連。AKS 上的 Gateway 到 5.6 才有，這一步用 `kubectl port-forward pod/hare-core-0 7438:7438` 加 `ws://127.0.0.1:7438` 測：驗證 token 的是 hare-core，不是 Gateway。（通過：舊 token 得到 HTTP 401，新 token 得到 `pong`；換 token 到新 Pod 就緒約 25 秒）

### 5.6 入口、憑證與對外限制

- [x] `deploy/gateway/aks/`：LoadBalancer（`externalTrafficPolicy: Local`）、DNS label、port 80 的 ACME listener、Let's Encrypt（先 staging 再 prod）、預設拒絕 443 的 `SecurityPolicy`（3.6）。`platform` 加上這個來源，`hare-core.yaml` 打開 `gateway.enabled` 並設定 hostname。
- [x] `make cloud-allow-ip`：從不提交的 `infra/bootstrap/allowed-ips` 套用放行的來源 IP，由 `cloud-up.sh` 最後呼叫（3.6）。
- [x] client 收到 403 時不再一律說是 `Origin not allowed`：也可能是來源 IP 不在清單裡（`src/hare_code/rpc_client.py`）。
- [x] client TLS 補齊 `certifi` 信任鏈（M21：`src/hare_code/rpc_client.py`、`pyproject.toml`、`uv.lock` + 單元測試）。
- [x] chart 的 egress NetworkPolicy 允許 `kube-dns` 並擋掉 IMDS 與 WireServer（3.6、M18、M26）。
      - 2026-12-22 在拋棄式 kind 叢集上用真的 Argo CD、同一組 Application 試過（Git 來源換成本機副本，Let's Encrypt 換成它的測試伺服器 Pebble，沒有 Key Vault）：
        `platform` 先拿到憑證才輪到 `hare-core`，全部 `Synced`／`Healthy`；清單內的 IP 得到 `pong`，清單外的 IP 帶正確的 token 仍是 403，偽造 `X-Forwarded-For` 等標頭也一樣，hare-core 的 log 只有前者；
        強制同步（含 prune）之後 `allowed-ips` 還在；刪掉它、或清單是空的，所有人都是 403。
        沒有試到的是 Azure 的 Load Balancer（DNS label、真實的客戶端 IP）、Let's Encrypt 本身，以及真的 IMDS，留給下一項。
- [x] 上線（需要開發者操作）：建立 `infra/bootstrap/allowed-ips` → 合併到 `main`，等 `platform` 健康 → `make cloud-allow-ip` → 確認 staging 憑證簽出來 → 用一個 PR 把 `Certificate` 的 `issuerRef` 改成 `letsencrypt-prod`。（2026-12-22 完成，PR 25、26；staging 憑證不到 2 分鐘、正式憑證不到 30 秒簽發）
      - 驗收：五個 Application 都是 `Synced`／`Healthy`（從 5.4 移過來）。（通過）
      - 驗收：從筆電執行 `hare chat --url wss://<fqdn> --repo https://github.com/octocat/Hello-World.git`，不帶 `--ca-file` 完成一輪。（通過：用沒有任何系統 CA 的 python.org Python 3.12.8，加 `--llm nim` 由真的模型呼叫 `list_dir`）
      - 驗收：從不在允許清單裡的 IP 連 443，即使帶正確的 token 也得到 403，hare-core 的 log 沒有這次連線。（通過：把清單暫時換成別的位址，讓筆電變成清單外；還原後得到 `pong`，log 也看得到連線）
      - 驗收：Git 裡找不到放行的 IP；刪掉 `allowed-ips` 之後，原本能連的 IP 也得到 403；Argo CD 同步之後，`allowed-ips` 還在。（通過：含 Git 的所有歷史，以及帶 prune 的強制同步）
      - 驗收：在 Pod 裡用 bash 存取 `169.254.169.254` 失敗；`git clone` 和 LLM API 仍然正常。（通過：IMDS 與 WireServer 都逾時；用 `kubectl exec` 在同一個 Pod 裡測，沒有經過模型的 bash）
      - 驗收：kind 上也套用同一條 egress 規則，smoke 有一項檢查。（通過：第 12 項在節點上放了兩個同位址的假目標，沒有規則的 Pod 連得到，hare-core 的 Pod 逾時；第 8 項的 `git clone` 確認對外連線沒被誤擋）

### 5.7 版本推進與驗收

- [x] `release.yml` 的 `digest-pr` job 與 `scripts/open-digest-pr.sh`（3.3）。
      - 2026-12-22 用本機的 bare repo 和替身 `gh` 試過：第一次開 PR、再來一版就更新同一個 PR、digest 沒變就不開、輸入不對或 API 失敗就讓 job 失敗；改動只有一行，chart 用它渲染出新的 digest。沒有試到的是在 GitHub 上真的開 PR，留給下一項。
      - 2026-12-23 從 GitHub App 改成 `GITHUB_TOKEN`（3.3），同樣用 bare repo 和替身 `gh` 重新試過。
- [x] 上線（需要開發者操作）：照 RUNBOOK 允許 Actions 開 PR → 合併到 `main` → 手動執行一次 release（這次沒有改到映像的輸入，合併不會觸發），應該出現第一個更新 digest 的 PR；按「Approve workflows to run」之後，確認必要檢查全部執行。（2026-12-23 完成：第一個是 PR 28，由 `github-actions[bot]` 開啟，只改一行；按下核准之前沒有任何檢查執行，按下之後全部執行並通過）
- [x] `scripts/smoke-cloud.sh`（`make cloud-smoke`）：對公開網域跑 `ping`、`chat --repo`、無 token 得到 401、IMDS 被擋、`rollout restart` 後 `--resume`，並確認 Pod 的 `imageID` 等於 `main` 上的 digest。（2026-12-22 在 AKS 上通過，46 秒；換成錯的 token 會失敗）
      - 驗收（第 0 節的主要目標）：開一個只改 `deploy/envs/aks/hare-core.yaml` 一行（例如 `log.level`）的 PR，合併之後，幾分鐘內線上的 Pod 換成新設定，期間沒有人下 `kubectl`。（通過：PR 29 把 log level 改成 `DEBUG`，合併後 2 分 3 秒新的 Pod 就緒；PR 30 revert 回 `INFO`，2 分 22 秒。digest 都沒變，也都沒有觸發 Release）
      - 驗收：改 `src/` 的 PR 合併之後，自動出現更新 digest 的 PR，核准之後它的必要檢查都會執行；合併後新映像上線。（分兩段通過，還沒有一次走完：PR 25 改了 `src/`，合併後自動觸發 Release，當時還沒有 `digest-pr`；PR 28 的 Release 是手動執行的，合併後 2 分 19 秒新映像就緒）
      - 驗收：`git revert` 那個更新 digest 的 commit，Argo CD 把舊 digest 部署回去。（通過：PR 31 revert PR 28，合併後 49 秒，舊映像 `sha-31374c5` 的 Pod 就緒，兩個 PVC 沿用原來的，也沒有觸發 Release）
      - smoke **只在本機執行，不進 CI**，`workflow_dispatch` 也不行：它要叢集憑證，而 CI 不持有（3.1）；GitHub runner 的 IP 也不在允許清單裡（3.6）。

### 5.8 文件

- [x] ADR 0011、0012 的狀態改為「已採用」，補上實作時決定的細節。ADR 0007 補一段修訂。
- [x] RUNBOOK 加「在 AKS 上執行」：前置條件（`az`、`terraform`、`kubelogin`）、`cloud-up`、token 與 LLM 金鑰、連線、輪替、回滾、暫停與銷毀、成本表。
- [x] README 與[總計畫](cloud-native.md)的狀態；README 的架構圖加上雲端那一段。

## 6. 完成的定義

1. 合併一行設定的 PR 之後，AKS 上的 hare-core 自動換成新設定；改 `src/` 時，從映像建置到上線，除了核准檢查與合併 PR 之外沒有任何手動步驟。
2. 回滾就是 `git revert`，而且實際演練過一次。
3. 筆電用 `wss://<fqdn>` 和 token、不帶 `--ca-file` 完成一輪對話；Pod 重啟後用 `--resume` 接回。
4. CI 沒有任何 Azure 或叢集的憑證；秘密的值不在 Git、Terraform state、Helm／Argo CD 的紀錄裡。
5. hare-core 的 Pod 存取不到 IMDS；只有允許清單裡的 IP 能經 443 連到 hare-core，其他得到 403。
6. `make cloud-down` 之後，Azure 上只剩 `infra/bootstrap` 的資源（state 與不收費的 identity）和不收費的 `NetworkWatcherRG`；再次 `make cloud-up` 不必改 Git；每天的費用記在 RUNBOOK。
7. PR 上的檢查（含新的 `terraform`）都通過；ADR 0011、0012、RUNBOOK、README 都更新。

七項都已達成，驗收紀錄在第 5 節。第 1 項改 `src/` 的部分當時是分兩段驗證的（5.7），2026-12-24 在第 5 階段一次走完：[PR 40](https://github.com/SeafoamHare/hare_code/pull/40) 合併後，Release 自動開出 [PR 41](https://github.com/SeafoamHare/hare_code/pull/41)，合併後新映像上線。還沒驗證的：

- 用真的 CRITICAL 弱點確認 Trivy 會擋下推送（5.2）。

## 7. 風險

| 風險 | 怎麼處理 |
|---|---|
| 帳單失控（忘了 destroy、殘留磁碟或 IP） | 訂閱層級的預算警示，`cloud-down` 後仍在；`cloud-down` 後用 `az resource list` 確認；完成的定義第 6 項 |
| 能執行 bash 的服務放上網際網路 | token 是主要防線；來源 IP 允許清單；遠端權限上限預設 `ask`；不用時就 `make cloud-down` |
| 模型的指令經 IMDS 拿到節點身分 | egress NetworkPolicy（M26）；hare-core 不綁任何 Azure 身分；第 5 階段的沙箱是根本解法 |
| 更新 digest 的 PR 不觸發檢查，或觸發無限循環 | 由人按「Approve workflows to run」啟動檢查（M23）；release 的路徑過濾 |
| kind 與 AKS 的平台元件版本漂移 | CI 的版本一致檢查 |
| Let's Encrypt 速率限制 | 先用 staging；M20 確認 `cloudapp.azure.com` 的限制。同一個網域每週最多簽 5 張相同的憑證，而每次 `cloud-down` 再 `cloud-up` 都會重簽；簽不出來時 `platform` 不健康，`hare-core` 也不會部署。反覆重建時把 `issuerRef` 改回 staging |
| Key Vault 名稱被軟刪除佔住 | 隨機後綴（固定在 bootstrap），destroy 時一併 purge；不開 purge protection |
| Terraform state 外洩或被寫壞 | 只允許 Entra ID 存取、版本控制、lease 鎖；秘密不進 state；關掉本機帳戶 |
| Azure Disk 掛不回重建的 Pod（可用區不同） | M24；單一可用區或 ZRS |
| Argo CD 本身是高權限元件 | 不對外、刪掉初始密碼；它只讀 Git，不寫回；deploy key 是唯讀的，而且只限這個 repo |
| Git 裡少了一個檔案，`prune` 就刪掉資料 | namespace `hare` 標上 `Prune=false`；PVC 由 StatefulSet 建立，不歸 Argo CD 管 |

## 8. 面試能講的點

- push 與 pull 兩種部署模型：為什麼 CI 不該持有叢集憑證，以及「Git 就是部署紀錄」帶來什麼好處。
- 用 digest 部署、回滾就是 `git revert`；為什麼不用 Argo CD UI 的 Rollback。
- 版本推進的兩個坑：`GITHUB_TOKEN` 開的 PR，檢查要等人核准才會跑（為什麼寧可多按一次，也不保存 GitHub App 的私鑰），以及 bot 的 commit 造成無限循環。
- Terraform state：遠端儲存、鎖、bootstrap 的雞生蛋問題、為什麼秘密不能進 state、為什麼不在 CI 裡 apply。
- Terraform 與 Argo CD 的分界：Azure 資源和 K8s 物件分別由誰管。
- Workload Identity 取代保存起來的金鑰；而一個會執行不可信指令的 Pod，在雲上多了 IMDS 這個攻擊面。
- 成本控制：Free tier、單節點、`az aks stop`、預算警示、一鍵 destroy，以及實際量到的花費。
