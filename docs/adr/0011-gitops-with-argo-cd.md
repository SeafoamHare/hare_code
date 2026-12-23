# ADR 0011：以 Argo CD 實作 GitOps（Pull 模式），以 digest 部署，CI 不持有雲端或叢集憑證

- 狀態：已採用（第 4 階段計畫 5.2、5.4、5.7 實作）
- 日期：2026-12-22

## 背景

第 3 階段結束時，`hare-core` 已能經 Envoy Gateway 以 `wss://` 加 token 對外提供服務（[ADR 0007](0007-run-hare-core-on-kubernetes.md)、[ADR 0008](0008-websocket-and-token-auth.md)），但整個交付流程仍停留在「本機命令式操作」：

- **沒有映像倉庫**：CI 只建置與掃描本機映像（`push: false`），kind 靠 `kind load` 把本機映像塞進節點。
- **部署靠人下指令**：`make k8s-up` 用命令式腳本裝 cert-manager 與 Envoy Gateway，再執行 `helm upgrade`；叢集實際狀態和 Git 之間沒有自動對齊，手動改了叢集也不會被發現。
- **準備上雲（AKS）後的憑證邊界**：第 4 階段要把 `hare-core` 部署到 Azure AKS（[計畫](../design/cloud-native-phase4.md)）。若沿用命令式做法把 `helm upgrade` 或 `terraform apply` 放進 CI，CI 就必須持有雲端高權限身分與叢集管理憑證，任何一個 workflow 或相依套件被滲透，攻擊面都會直接擴散到整個訂閱與執行中的叢集。

## 決定

1. **部署採 Pull 模式，由叢集內的 Argo CD 主動同步 Git；CI 完全不持有 Azure 或叢集憑證。**
   - CI 只做兩件事：把通過掃描的映像推到 GHCR，以及開一個更新 digest 的 PR。
   - 叢集內的 Argo CD 監看 `main` 的 `deploy/`，以 app-of-apps 與 sync wave 依序同步平台元件（cert-manager、Envoy Gateway、External Secrets）、Gateway／憑證／ExternalSecret 與 `hare-core`。
   - Application 開啟 `automated: {prune: true, selfHeal: true}`：任何對叢集的手動修改都會被自動改回 Git 描述的狀態，確保 Git 是唯一的真實來源。
   - sync wave 要等前一波健康才往下走，前提是補回 `Application` 的健康檢查（Argo CD 1.8 起拿掉了，見計畫 3.5）。
   - 唯一的命令式步驟是初次建置叢集時安裝 Argo CD、寫入讀取 Git 的唯讀 deploy key，並套用根 Application（`deploy/argocd/root.yaml`）；之後所有 K8s 物件的變更都只走 Git。例外是放行的來源 IP：repo 是公開的，所以由 `make cloud-allow-ip` 從本機套用（[ADR 0012](0012-hare-core-on-the-public-internet.md)）。

2. **映像推送至 GHCR，部署一律以不可變 digest 指定，版本推進由 CI 開 PR。**
   - 只有合併到 `main` 且異動映像輸入（`src/**`、`Dockerfile`、`pyproject.toml`、`uv.lock`）時，`.github/workflows/release.yml` 才會建置 `linux/amd64` 映像、以 Trivy 掃描（`CRITICAL`、`ignore-unfixed`，同時掃 `secret`），**掃描通過才推到 `ghcr.io/seafoamhare/hare-core:sha-<短 commit>`** 並輸出不可變 digest（`sha256:...`）。
   - `release.yml` 獨享 `packages: write` 權限；既有 `ci.yml` 維持 `contents: read`，PR 仍只建置與掃描、不推送。
   - GHCR package 設為公開，讓 AKS 拉映像不必管理 `imagePullSecret`（前提是映像內不含秘密：`.dockerignore` 排除 `.env` 且 Trivy 掃 `secret`）。
   - 版本推進由 CI 以 **`GITHUB_TOKEN`** 開 PR 更新 `deploy/envs/aks/hare-core.yaml` 的 `image.digest`，必要檢查由人按「Approve workflows to run」啟動（M23）；因路徑過濾排除 `deploy/`，合併該 PR 不會再觸發映像重建，避免無限循環。

3. **回滾就是 `git revert`，不使用 Argo CD UI 的 Rollback。**
   - 線上的映像 digest 與設定完全記在 `deploy/envs/aks/`；回復上一版只要 `git revert` 並合併 PR，Argo CD 就會把舊 digest 或舊設定同步回叢集。
   - 不用 Argo CD UI 的 Rollback 功能，因為它會關閉自動同步，造成叢集與 Git 脫鉤。

4. **Terraform 只管理 Azure 資源，不在 CI 裡自動 `apply`，與 Argo CD 劃清職責邊界。**
   - Terraform 負責 Azure 資源（resource group、AKS、Key Vault、Workload Identity、預算警示）；叢集內部的 K8s 物件全歸 Argo CD 管理，不讓 Terraform 與 Argo CD 重複管理同一份設定。
   - CI 對 Terraform 只執行靜態檢查（`terraform fmt -check`、`terraform validate -backend=false`、`trivy config`），不需要任何 Azure 憑證。
   - 基礎設施異動頻率低且直接涉及費用，建置與銷毀（`make cloud-up`／`make cloud-down`）留在本機以開發者自己的 `az login` 執行，避免在 CI 放置訂閱層級的高權限憑證。

5. **本機 kind 與 AKS 共用同一份 Helm chart。**
   - `deploy/charts/hare-core` 新增 `image.digest`：有值時渲染成不可變的 `repository@sha256:...`（忽略 `image.tag`），留空時沿用 `repository:tag`，讓本機 `make k8s-up` 與 CI 的 `k8s` smoke 路徑完全不受影響。
   - kind 不安裝 Argo CD，以維持 PR CI 的速度；kind 腳本與 Argo CD Application 兩處的平台元件版本以 CI 檢查確保一致。

## 實作時決定的細節

- **Git 要寫出 AKS 自己加上的設定。** AKS 會修改 webhook 的 `namespaceSelector`；Git 沒寫出同樣的內容時，cert-manager 一直是 `OutOfSync`，後面的 sync wave 全部停住（計畫 3.5）。
- **digest PR 同時最多一個**，固定用 `bot/aks-digest` 分支，每次從最新的 `main` 重寫。先合併新的、再合併舊的而退版的情況不會發生（計畫 3.3）。
- **從合併到上線不到 3 分鐘**（2026-12-23 量了四次：49 秒、2 分 3 秒、2 分 19 秒、2 分 22 秒），差別在等 Argo CD 下一次輪詢 Git 的時間。其中約 20 秒服務中斷，因為單副本的 StatefulSet 先停舊的 Pod 才建新的（[ADR 0007](0007-run-hare-core-on-kubernetes.md)）。
  沒有設 webhook 讓 GitHub 主動通知：那要把 Argo CD 對外公開，不值得為了省一兩分鐘。

## 擋得住什麼、擋不住什麼

| 情況 | 擋得住嗎 | 靠什麼 |
|---|---|---|
| CI 被入侵後直接竄改 AKS 叢集或刪除 Azure 資源 | 擋得住 | CI 不持有任何 Azure 或 kubeconfig 憑證，也不跑 `terraform apply`／`helm upgrade` |
| 帶有可修補 `CRITICAL` 弱點或外洩秘密的映像流入線上 | 擋得住 | `release.yml` 先在本地 `load` 後跑 Trivy，失敗直接中止、不推送 |
| registry 上既有 tag 被覆寫導致叢集拉到不同映像 | 擋得住 | AKS 部署固定使用不可變 `image.digest`（`repo@sha256:...`） |
| 有人用 `kubectl` 手動改叢集導致環境漂移 | 擋得住 | Argo CD 開啟 `selfHeal: true` 與 `prune: true`，自動拉回 Git 狀態 |
| bot 更新 digest 的 PR 繞過檢查或造成無限建置循環 | 擋得住 | `main` 的 branch protection 要求必要檢查通過，bot 沒有例外；`release.yml` 路徑過濾排除 `deploy/` |
| `release.yml` 執行中被入侵（例如相依的 Action 被下毒） | **合併擋得住，開出惡意的 digest PR 擋不住** | 寫入權限只給 `digest-pr` job，`GITHUB_TOKEN` 在 job 結束時失效，沒有長期憑證可偷。它不能核准或偽造必要檢查，所以 PR 要由人核准檢查、再合併才會部署。但 PR 裡的 digest 可能是假的，而必要檢查測的是 repo 的程式碼，不是那個映像；合併前要確認 PR 只改一行 digest，且和 Release 紀錄一致 |
| Argo CD 本身在叢集內的高權限被濫用 | **擋不住叢集內提權** | 減緩方式：Argo CD 不對外公開（僅 `port-forward`）、刪掉初始 admin 密碼，且只讀 Git、不寫回 |
| 上游 Helm chart 或基礎映像供應鏈在未掃出 CVE 前就被下毒 | **擋不住** | 本階段先固定 chart 版本與 Action commit SHA；映像簽章驗證留作加分 |

## 考慮過的其他做法

- **CI 裡直接跑 `helm upgrade`（push 模式）**：最直覺、元件最少，但 CI 必須取得可寫入叢集的 kubeconfig 或 Azure OIDC 權限；且沒有自動漂移校正，線上實際狀態只能靠追查最近一次成功的 CI 紀錄，無法把 Git 當成唯一真相。
- **Argo CD Image Updater**：能在叢集端偵測新映像並直接寫回 Git，省掉 CI 開 PR 的步驟；但這等於把 Git 寫入憑證交給叢集（與「叢集只讀 Git」的方向相反），而且直接 commit 到 `main` 會跳過 PR 與必要檢查。
- **Flux**：同樣是成熟的 pull 模式 GitOps 工具，資源占用較輕、與 HelmController 整合緊密；選擇 Argo CD 是因為內建同步狀態視覺化 UI（透過 `port-forward` 即可檢視 sync wave、資源健康度與差異）且在業界與面試討論度較高。
- **用 GitHub App 的 token 開 digest PR**：必要檢查會自動開始，不必有人核准；但要在 Actions secret 裡保存一把長期有效、能寫入 repo 的私鑰，外洩時拿到的人能自己合併並部署，`main` 還得多要求一次核准才擋得住。這個 PR 本來就由人合併，省下一次按鈕不值得。上版頻繁或要自動合併時再考慮。
- **讓 CI 直接 push commit 到 `main`**：必須替 bot 在 branch protection 開例外，等於在主幹上開出一條不經檢查的路。
- **在 CI 自動 `terraform apply`**：需要把能建置 AKS 與指派 RBAC 的高權限 Azure 身分暴露給 CI，且單人作品集專案的基礎設施幾乎不動、每次 apply 都牽涉費用，收益遠低於風險。

## 影響

- **權限最小化切分**：`ci.yml` 維持 `contents: read`；`release.yml` 僅多 `packages: write`，另外只有 `digest-pr` job 有 `contents: write` 與 `pull-requests: write`（開 PR 用），CI 不保存任何長期憑證；叢集與 Azure 憑證完全不進 CI。
- **版本推進延遲**：合併程式碼到實際上線多了一道「合併 digest PR + Argo CD 輪詢同步」的步驟，換取完整的稽核紀錄、必要檢查與一致的 `git revert` 回滾流程。
- **雙環境維護成本**：kind 維持命令式 `make k8s-up`、AKS 走 Argo CD，平台元件版本寫在兩處，需以 CI 版本一致檢查守住不漂移。
- **公開映像與私有 repo 互動**：GHCR package 設為公開以省去 `imagePullSecret`；Argo CD 用只限這個 repo 的唯讀 deploy key 讀取 Git（決定時 repo 是 private，後來轉為公開，做法不變）；選它而不選 GitHub App，是因為少一個 App 要管，而且叢集只需要讀一個 repo。

刻意延後：

| 延後的事 | 什麼時候需要 |
|---|---|
| 映像簽章與叢集端驗證（`attest-build-provenance`、Kyverno／Ratify） | 需要驗證映像來源與供應鏈完整性時（本階段加分項） |
| PR 上執行唯讀 `terraform plan`（OIDC 聯合身分） | 基礎設施頻繁變更或多人協作時（本階段加分項） |
| Argo CD 管理自身、對外公開與 SSO | 多人團隊共同操作 GitOps 控制台時 |
| 多環境（staging／prod）與自動晉級 | 有正式外部使用者、需要分階段驗證時 |
