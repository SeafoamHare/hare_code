# 雲原生第 3 階段：能從遠端安全使用

狀態：進行中（分支 `feat/C3-remote`，已完成 5.0 收尾、5.1 實測、5.2 抽出傳輸層、5.3 WebSocket server 與 client、5.4 驗證與 Origin、5.5 授權上限與 git workspace、5.6 Chart 與叢集、5.7 驗收腳本與 CI、5.8 文件；待 PR 上的 `k8s` 檢查通過後合併）。前提是第 2 階段（[計畫](cloud-native-phase2.md)）已合併到 `main`（[PR 18](https://github.com/SeafoamHare/hare_code/pull/18)）。總計畫與各階段的關係見[雲原生改造計畫](cloud-native.md)。

前提：
- hare-core 以單副本 StatefulSet 跑在 kind 上，Pod 裡只聽 `127.0.0.1`，只能經 `kubectl port-forward` 連線（[ADR 0007](../adr/0007-run-hare-core-on-kubernetes.md)）。
- 傳輸是 TCP 上一行一則的 JSON-RPC，沒有驗證（[ADR 0002](../adr/0002-tcp-ndjson-transport.md)）。
- workspace 是 hare-core 檔案系統上的絕對路徑，由 client 送來（`session.create` 的 `workspace`）；第 2 階段整個 Pod 共用一個由 initContainer clone 的 repo。

## 0. 目標與範圍

**另一台機器上的 `hare chat` 不經 `kubectl`，用 `wss://` 加上 token 連到 hare-core，指定一個公開 repo，完成一輪對話；沒有 token 的連線在進入 JSON-RPC 之前就被拒絕。**

| 做 | 不做（留到哪個階段） |
|---|---|
| WebSocket 傳輸，同一套 JSON-RPC 訊息 | 改成 HTTP API、gRPC（不做，理由見 3.2） |
| 握手時驗證 bearer token、檢查 Origin | 每個使用者各自的身分、OIDC／SSO、session 擁有者（5） |
| 伺服器端限制遠端連線能要求的權限 | 每個 session 一個沙箱 Pod、限制對外網路（5） |
| 在 Gateway 終止 TLS（kind 上用自簽 CA） | 公開網域、正式憑證、推映像到 registry、雲端叢集（4） |
| 每個 session 各自 clone 一個公開 repo | 私人 repo 的憑證、workspace 自動清理（6） |
| NetworkPolicy 當第二道防線 | 多副本、斷線自動重連（6） |
| 保留 TCP 與 `port-forward`，供本機、探針與管理使用 | |

和前兩階段不同，**這一階段一定要改 `src/`**：傳輸、驗證和 workspace 的來源都是程式的行為。每一項改動都要先有 ADR。

## 1. 動手前要實測

2026-12-21 在暫時叢集 `hare-p3-exp`（`kind 0.32.0`、`kindest/node:v1.36.1`、`Envoy Gateway v1.10.1`、`cert-manager v1.22.0`、`websockets 17.4`）完成 5.1 實測：

| # | 測了什麼 | 結果 | 對設計的影響 |
|---|---|---|---|
| M10 | kind 0.32 預設的 `kindnet`（`kindnetd:v20260528-9350166c`）是否真的執行 NetworkPolicy | **支援**：套用 `deny-all-ingress` 後連線逾時被擋；加上 `namespaceSelector` + port `7438` 規則後，允許的 namespace 可連、其他 namespace 仍被擋 | 不需要改裝 Calico；5.7 第 10 項 smoke 可以驗證實際阻擋效果 |
| M11 | Envoy Gateway `v1.10.1` 在 kind 上能不能轉送 WebSocket upgrade | **支援**：標準 `HTTPRoute` 會自動產生 `upgrade_type: websocket`，經 `wss://hare.local:8443` 取得 HTTP 101 並雙向收發成功。Envoy 以非 root 跑在 `containerPort: 10443`，需以 `EnvoyProxy` patch `hostPort: 443` 對應 kind 的 `extraPortMappings`；另從接在 `kind` 網路的獨立容器連 `<節點 IP>:443` 也通過 | 確定選用 Envoy Gateway `v1.10.1`；實測發現 Envoy proxy Pod 預設跑在 `envoy-gateway-system` namespace（而非 `Gateway` 所在的 `gateway`），NetworkPolicy 的 `namespaceSelector` 要對齊它（3.1、3.5） |
| M12 | 經過 Gateway 的連線閒置多久會被切斷（兩端皆 `ping_interval=None`） | **301 秒**被切斷（對應 Envoy 預設 `stream_idle_timeout: 300s`），沒有送 WS close frame | 5 分鐘不夠撐過長時間等 LLM 或核准，必須靠 WebSocket ping 保活 |
| M13 | `websockets`（`17.4`）預設 ping（每 20 秒）能不能讓連線撐過 M12 的逾時 | **可以**：閒置撐過 301 秒至 **366 秒**後送應用層訊息仍正常回傳 | 沿用 `websockets` 預設 20 秒 ping 即可，不必額外設定 `BackendTrafficPolicy` 調逾時 |
| M14 | 在 Pod 裡（CPU 上限 1、非 root、唯讀根檔案系統）`git clone` 的時間與磁碟用量 | `octocat/Hello-World`：0.80s / 188 KiB；`pallets/flask`：2.34s / 16 MiB（`.git` 13 MiB）；`fastapi/fastapi`：12.45s / 105 MiB（`.git` 61 MiB） | 維持 `session.create` 同步 clone（不必改非同步）；`HARE_CLONE_TIMEOUT` 預設設為 `120` 秒（client 逾時略大於此）；`workspace` PVC 維持預設 `2Gi`（約可容納 15～20 個中型 repo） |
| M15 | `cert-manager v1.22.0` 自簽 CA（`isCA: true` ECDSA-256 + `ClusterIssuer`）簽出的 `hare.local` 憑證，Python `ssl` 加 `--ca-file` 能否驗證 | **可以**：Python 3.12 `ssl.create_default_context(cafile=...)` 以 TLS 1.3 驗證通過（`SAN: DNS:hare.local`）；未帶 `--ca-file` 或錯誤 SNI 均被拒絕 | 沿用兩層自簽 CA 設計（bootstrap `selfSigned` → CA `Certificate` → `ca` `ClusterIssuer` → `hare-tls`） |

## 2. 架構

```text
  另一台機器                              kind 叢集
  hare chat --url wss://hare.local
       │ TLS + Authorization: Bearer      namespace: gateway
       ▼                                  Gateway（終止 TLS，憑證由 cert-manager 簽）
  kind 節點的 443 ─────────────────────▶       │ HTTPRoute，ws://，Pod IP:7438
                                               ▼
                                        namespace: hare
                                        StatefulSet hare-core（replicas: 1）
                                          ├─ WebSocket 7438，聽 0.0.0.0，必須有 token  ◀─ NetworkPolicy：只允許 Envoy proxy 所在的 namespace（預設 envoy-gateway-system）
                                          ├─ TCP 7437，仍然只聽 127.0.0.1（探針、port-forward）
                                          ├─ /data       ◀─ PVC（session、任務、記憶）
                                          ├─ /workspace  ◀─ PVC，每個 session 一個目錄：/workspace/<session_id>/repo
                                          ├─ /etc/hare        ◀─ ConfigMap，唯讀
                                          └─ /etc/hare-auth   ◀─ Secret，唯讀（token 的雜湊值）
```

重點是**兩個入口、兩種信任**：沒有驗證的 TCP 留在 `127.0.0.1`，和第 2 階段一樣；唯一對外的是必須驗證的 WebSocket。

## 3. 設計決定

### 3.1 安全邊界從網路移到應用層

第 2 階段靠「只聽 `127.0.0.1`」擋住叢集裡其他 Pod。Gateway 要轉送連線，就必須連得到 Pod IP，這道防線對 WebSocket 不再成立，所以驗證變成主要防線：

1. **驗證（主要）**：WebSocket 握手時檢查 token，失敗回 HTTP 401，連線不會升級，也就到不了 Dispatcher（3.3）。
2. **NetworkPolicy（第二道）**：hare-core 的 7438 只接受 Envoy proxy 所在 namespace 的連線（M11 實測 Envoy Gateway 預設把 proxy Pod 建在 `envoy-gateway-system`，除非另外啟用 `gatewayNamespaceMode`；實作時對齊實際 namespace）。它依賴 CNI，所以只當第二道防線，理由和 ADR 0007 相同（M10 已確認 kindnet 0.32 確實執行）。
3. **沒有設定 token 就不對外聽 WebSocket**：WebSocket 的位址不是 loopback 卻沒有 token（沒設 `HARE_TOKENS_FILE`、讀不到，或檔案裡沒有雜湊）時，hare-core 拒絕啟動（結束碼 2），而不是只印 WARNING。
   loopback 上可以不設 token：能連的只有這台機器上的行程，和 TCP 一樣；瀏覽器由 Origin 檢查擋下（3.3）。
   第 1 階段對 TCP 的 WARNING 保持不變：compose 仍然靠主機的 `127.0.0.1` 保護。

TCP 不加驗證，理由是它只在 `127.0.0.1` 上，能連的只有 Pod 裡的行程、`kubectl exec` 和 `port-forward`；這些已經由 K8s API 驗證。
擋不住的和 ADR 0007 相同：模型的指令和 hare-core 同在一個 Pod，連得到 `127.0.0.1:7437`。這要靠第 5 階段的沙箱。

### 3.2 傳輸：WebSocket，一則訊息就是一行 JSON-RPC

- **一個 WebSocket text message 就是原本的一行**，不含換行字元。訊息內容、事件推送、`seq` 與 `since_seq` 全部不變，[WIRE_PROTOCOL](../WIRE_PROTOCOL.md) 只多一節「傳輸」。
- 訊息上限沿用 `MAX_LINE_BYTES`（1 MiB），設成 `websockets` 的 `max_size`。超過時對方關閉連線，行為和 TCP 一樣。
- **用 `websockets` 套件**：它是純 asyncio、型別完整、沒有額外相依，同時提供 server 和 client。這是第 1 階段以來第一個新的執行期相依，要在 ADR 裡寫明。
  `aiohttp` 也能做，但會帶進一整套 HTTP framework，hare-core 不需要。
- **先抽出傳輸層，再加 WebSocket**：`SocketServer`、`EventForwarder` 和 `RpcClient` 目前直接用 asyncio 的 `StreamReader`/`StreamWriter`。
  抽成「讀一行／寫一行／關閉」的介面，TCP 和 WebSocket 各實作一份。`Dispatcher` 只看到一行一行的訊息，本來就不需要改。
- **連線保活**：`websockets` 預設每 20 秒送 ping，間隔必須比 Gateway 的閒置逾時短（M12、M13）。
- 不改成 HTTP API 或 gRPC：hare 的核心是伺服器主動推送事件，WebSocket 讓現有的 JSON-RPC 與事件模型原封不動，只換傳輸；換成 request/response 就要重新設計訂閱。

### 3.3 驗證：握手時的 bearer token

- client 在握手的 `Authorization: Bearer <token>` 送出 token。**不放在 URL 的 query string**：URL 會出現在 Gateway 和代理的 access log 裡。
- token 用 `secrets.token_urlsafe(32)` 產生，256 位元，所以這一階段不做暴力嘗試的速率限制。
- **hare-core 只存 token 的 SHA-256 雜湊**：Secret 掛載在 `/etc/hare-auth/tokens`，一行一個雜湊，可以有多個，以便輪替。
  比對時先算雜湊，再用 `hmac.compare_digest` 逐一比對，避免時間差洩漏資訊。即使雜湊外洩，也還原不出 token。
- 以 `websockets` 的 `process_request` 實作：握手階段就回 401，不建立 `EventForwarder`，也不寫進 trace 的連線紀錄，只記一行 log。
- **log 和 trace 都不出現 token**：連線紀錄改記 `principal`，也就是雜湊的前 8 碼，看得出是哪一把 token，又不洩漏它。
- **Origin**：TCP 原本「第一行必須是 `{`」的檢查，是用來擋瀏覽器送來的 POST。WebSocket 對應的風險是跨站 WebSocket 劫持（CSWSH）：網頁可以讓瀏覽器開 WebSocket。
  規則：握手帶有 `Origin` 標頭而不在允許清單上（預設清單是空的），就回 403。命令列 client 不送 `Origin`，所以不受影響。
- client 從環境變數 `HARE_TOKEN` 或 `--token-file` 取得 token，**不提供 `--token`**：命令列參數會出現在 `ps` 和 shell 歷史裡。
- 產生 token 的方式：`make k8s-token` 印出一次新 token，同時用 `kubectl` 把它的雜湊寫進 Secret；hare-core 只在啟動時讀取，所以接著 `kubectl rollout restart`。
  **Secret 不歸 Helm 管**：chart 只以 `auth.existingSecret` 引用它（和 `llm.existingSecret` 相同）。Helm 只能對自己產生的資源算 checksum，所以不用 checksum annotation；這樣 Helm 的紀錄裡連雜湊都沒有，重跑 `make k8s-up` 也不會覆蓋 Secret。
  **Secret 不存在時 Pod 起不來**（卡在 `ContainerCreating`），所以 `make k8s-up` 在建立 namespace 之後、`helm upgrade` 之前檢查 Secret，不存在就先執行一次 `k8s-token`，第一次的 token 就印在 `k8s-up` 的輸出裡。Secret 已存在時不動它。
  這時 StatefulSet 可能還不存在，`k8s-token` 只在它存在時才 `rollout restart`。

### 3.4 授權：遠端連線能做的事比本機少

token 只回答「是誰」，不回答「能做什麼」。目前任何連上的 client 都能做三件危險的事，透過 WebSocket 時要收緊。
完整的理由與擋不住的情況見 [ADR 0010](../adr/0010-remote-connections-have-a-permission-cap.md)。

| 能做的事 | 本機 TCP | WebSocket |
|---|---|---|
| `session.create` 指定任意的 `workspace` 絕對路徑 | 可以 | **不行**，只能用 `repo`（3.6）。否則可以把 workspace 指到 `/data`，讀別的 session 和記憶 |
| 把 `bash`、`write` 設成 `allow` | 可以 | 不能超過伺服器設定的上限 `HARE_REMOTE_BASH_MAX`、`HARE_REMOTE_WRITE_MAX`，預設 `ask` |
| 對任何 session 送 `tool.approve`、訂閱所有 session | 可以 | 可以（見下） |

- 上限的判斷放在 `SessionRegistry`，依連線的來源（TCP 或 WebSocket）決定，不信任 client 送來的任何欄位。`session.resume` 一樣受限：不能藉由恢復一個本機建立、設成 `allow` 的 session 來繞過。
  上限套在最後生效的模式上，不只是 client 要求的值：伺服器的 `HARE_BASH`、`HARE_WRITE` 或 session 檔記下的模式是 `allow` 時，遠端也只能拿到上限。
- 經 WebSocket 恢復時，記下的 workspace 必須在 clone 根目錄底下，否則拒絕：不能藉由恢復一個 workspace 指向任意路徑的本機 session 來繞過第一列（[ADR 0010](../adr/0010-remote-connections-have-a-permission-cap.md) 第 4 點）。
- **這一階段假設只有一位使用者**：持有 token 的人都是同一個人，所以 session 仍然共用，任何連線都能回答核准。
  多人時要把 session 綁到 `principal`，那是第 5 階段多租戶的一部分，在 ADR 0010 裡列為刻意延後。

### 3.5 TLS 與入口：Gateway API

- **在 Gateway 終止 TLS**，Gateway 到 Pod 是叢集內的 `ws://`。在 Pod 裡自己處理 TLS 會讓 hare-core 管憑證和輪替，而 Gateway 本來就做這件事。
- **用 Gateway API，不用 Ingress**：ingress-nginx 已經停止維護，新的專案應該直接用 Gateway API。實作確定使用 Envoy Gateway `v1.10.1`（M11～M13 已驗證），並透過 `EnvoyProxy` 將非 root Envoy 容器的 `10443` 映射到節點 `hostPort: 443`。
- 憑證：cert-manager `v1.22.0` 加上兩層自簽 CA（`selfSigned` → `isCA: true` CA → `ca` `ClusterIssuer`），簽出 SAN 為 `hare.local` 的憑證（M15 已驗證）。client 用 `--ca-file` 信任這個 CA，**不提供跳過驗證的選項**。
- kind 叢集要加 `extraPortMappings`，把節點的 443 對應到主機的 `127.0.0.1:8443`。預設只開在主機的 loopback；要讓區網的另一台機器連，在 RUNBOOK 寫明怎麼改，以及這樣做代表什麼。
  改 `extraPortMappings` 要重建叢集。
- Gateway、cert-manager 用固定版本、以 Helm 安裝，放在 `make k8s-up` 裡（`scripts/k8s-gateway.sh`）；`Gateway` 與它的 `Certificate` 是共用的基礎設施，放在 `deploy/gateway/`，同在 `gateway` namespace，listener 引用憑證不需要 `ReferenceGrant`。
  chart 本身只建立 `HTTPRoute` 和 `NetworkPolicy`，並以 values 開關；`Gateway` 只接受帶 `hare-code/gateway-routes=allowed` 標籤的 namespace 的 route（`make k8s-up` 會加上）。依賴只有一個方向：chart 知道要掛到哪個 Gateway，Gateway 不知道 chart。

### 3.6 workspace：每個 session 從 git clone

這也是總計畫 §7 待決定事項的答案：用 git clone，不用上傳壓縮檔。coding agent 實際上就是在操作一個 repo，而且 clone 下來的 repo 可以用 `git diff` 看出模型改了什麼。

完整的理由與安全限制見 [ADR 0009](../adr/0009-workspace-from-git.md)。

- `session.create` 新增 `repo: {url, ref}`，和 `workspace` **只能擇一**。hare-core clone 到 `/workspace/<session_id>/repo`（clone 根目錄是 `HARE_CLONE_DIR`）；`ref` 可以是分支、tag 或 commit，空白就是預設分支。
  放在子目錄是因為 M3：git 不接受擁有者不符的 volume 根目錄。
- clone 完成後，session 的 workspace 就是那個路徑，連同 `repo` 的 `url`、`ref` 與實際 checkout 的 commit 記進 session 檔（`session.started`）。`session.resume` 沿用它，**不重新 clone**，模型沒提交的修改都還在。
  repo 目錄不見了（例如被手動清掉）時，恢復失敗，錯誤訊息說明 workspace 不存在。
- **clone 的安全限制**：
  - 只接受 `https://` 的 URL，網址裡不能有帳號密碼、query 或 fragment（帳密會寫進 session 檔和 log）。
  - `ref` 不能以 `-` 開頭，不能含空白與控制字元；URL 與 `ref` 放在 `--` 之後傳給 git，不讓它們被當成選項。
  - 執行 git 時設 `GIT_ALLOW_PROTOCOL=https`（submodule 與重新導向也受限）、`GIT_TERMINAL_PROMPT=0`、`GIT_CONFIG_NOSYSTEM=1`、`GIT_CONFIG_GLOBAL=/dev/null`，不讀 Pod 裡任何 git 設定檔。
  - 環境變數用和 bash 工具相同的白名單（`agent/tools/shell.py` 的 `PASSED_ENV`），**不把 API 金鑰傳給 git**。
  - 不 clone submodule，clone 後也不跑任何安裝指令。
  - 有逾時（`HARE_CLONE_TIMEOUT`，預設 120 秒），用非同步子行程執行，不擋住其他連線。
  - 先 clone 到同一個 `<session_id>` 目錄下的暫時目錄，成功後才改名成 `repo`。失敗、逾時、或 hare-core 在 clone 時關機，都結束子行程並刪掉整個 `<session_id>` 目錄，不留下一半的 repo，也不建立 session 檔。
  - 錯誤訊息區分 URL 不合規則、repo 或 `ref` 不存在、逾時、磁碟不足；git 的 stderr 經過裁切才放進錯誤，不整段轉回 client。
- `session.create` 要等 clone 完成才回應，client 對這個請求的逾時要比 `HARE_CLONE_TIMEOUT` 長。M14 量到中型 repo 2.3 秒、大型 12.5 秒，同步就夠了；之後要支援更大的 repo，再改成先回應、再用事件回報 clone 的進度。
- **不受信任的 repo**：repo 裡的 `HARE.md` 和 `.hare/skills` 會被載入，等於讓 repo 的作者能對模型下指示（prompt injection）。權限規則只來自 `/etc/hare`，repo 改不了規則，這一點要有測試保護。
  這是 [ADR 0010](../adr/0010-remote-connections-have-a-permission-cap.md) 把遠端預設上限設為 `ask` 的理由之一。
- 第 2 階段的 initContainer 與 `workspace.git` values **移除**：兩種 clone 方式並存只會讓人困惑。
- 不做自動清理：session 關閉後 workspace 保留，`--resume` 才接得回來。PVC 滿了時 clone 會失敗，錯誤訊息要說明是磁碟不足；手動清理的方法寫進 RUNBOOK。保留期限等第 6 階段 session 外部化時一起設計。

### 3.7 client 的使用方式

```bash
export HARE_TOKEN="$(cat ~/.hare/token)"
uv run hare chat --url wss://hare.local:8443 --ca-file hare-ca.crt \
    --repo https://github.com/octocat/Hello-World.git
uv run hare chat --url wss://hare.local:8443 --ca-file hare-ca.crt --resume <session id>
uv run hare ping --url wss://hare.local:8443 --ca-file hare-ca.crt
```

- `--url` 和 `--host`/`--port` 擇一。沒有 `--url` 時行為完全不變，既有的測試和文件都不用改。
- 連 `ws://`（沒有 TLS）只允許 loopback 位址，避免 token 以明文送出。
- 斷線不自動重連，和現在一樣用 `--resume` 接回。

### 3.8 設定（名稱為暫定，實作時確定）

| 環境變數 | 預設 | 意義 |
|---|---|---|
| `HARE_WS_HOST` | 空白（不聽 WebSocket） | WebSocket 的位址；不是 loopback 時必須有 token（3.1） |
| `HARE_WS_PORT` | `7438` | |
| `HARE_TOKENS_FILE` | 空白 | token 雜湊檔的路徑，K8s 裡是 `/etc/hare-auth/tokens` |
| `HARE_WS_ORIGINS` | 空白 | 允許的 `Origin`，逗號分隔；空白代表帶 `Origin` 的握手一律拒絕 |
| `HARE_TOKEN` | 空白 | client 出示的 token；`--token-file` 優先 |
| `HARE_REMOTE_BASH_MAX`、`HARE_REMOTE_WRITE_MAX` | `ask` | WebSocket 連線最多能要求的模式 |
| `HARE_CLONE_DIR` | 空白（不接受 `repo`） | clone 根目錄，K8s 裡是 `/workspace`；每個 session clone 到 `<這裡>/<session_id>/repo` |
| `HARE_CLONE_TIMEOUT` | `120`（秒，依 M14 決定） | |

## 4. 要新增和修改的檔案

```text
src/hare_code/
  protocol/transport.py              加上 WebSocket 的預設 port 與共用的介面
  protocol/transport_ws.py           WebSocket 的 LineReader／LineWriter（server 與 client 共用）
  core/server.py                     WebSocket 監聽；5.4 加上握手驗證與 Origin
  core/auth.py                       讀 token 雜湊、比對、principal、握手檢查（WsGate）
  core/workspaces.py                 clone 與路徑規則
  rpc_client.py                      支援 ws:// 與 wss://
deploy/
  kind/cluster.yaml                  extraPortMappings 443
  kind/cluster-smoke.yaml            smoke 用，沒有 port 對應，能和 `hare` 叢集並存
  gateway/gateway.yaml               EnvoyProxy（hostPort 443）、GatewayClass、Gateway
  gateway/certificates.yaml          兩層自簽 CA 與 hare.local 的憑證
  charts/hare-core/templates/
    httproute.yaml、networkpolicy.yaml
scripts/k8s-gateway.sh               安裝 cert-manager、Envoy Gateway 與 deploy/gateway/
scripts/k8s-token.sh                 make k8s-token
scripts/smoke-k8s.sh                 加上遠端的檢查（5.7）
docs/adr/0008-websocket-and-token-auth.md
docs/adr/0009-workspace-from-git.md            （5.5 動手前寫）
docs/adr/0010-remote-connections-have-a-permission-cap.md （5.5 動手前寫）
```

修改：`core/server.py`、`core/forwarder.py`、`core/sessions.py`、`core/app.py`、`config.py`、`protocol/commands.py`、
`cli/commands/chat.py`、`cli/remote.py`、`pyproject.toml`、`uv.lock`、chart 的 `values.yaml` 與 `statefulset.yaml`、`Makefile`、
`.github/workflows/ci.yml`、`docs/WIRE_PROTOCOL.md`（由 `make docs` 產生的部分）、`docs/RUNBOOK.md`、`README.md`、
`docs/design/cloud-native.md`、ADR 0002 與 ADR 0004（各補一段修訂）。

## 5. 工作清單

依序做，每一步各自一個 commit。5.2 到 5.5 在本機就能測，不需要 kind。

### 5.0 收尾第 2 階段

- [x] 在 GitHub 把九個檢查設為 `main` 的必要條件，合併 `feat/C2-k8s`（[PR 18](https://github.com/SeafoamHare/hare_code/pull/18)），從 `main` 開 `feat/C3-remote`。

### 5.1 實測

- [x] 依第 1 節的 M10 到 M15 實測，結果填回表格。
      - 任何一項不成立時，先改這份文件，再動手（六項全數成立，並已同步修正 Envoy proxy 預設 namespace 與 `hostPort: 443` 細節）。

### 5.2 抽出傳輸層（不改行為）

- [x] `SocketServer`、`EventForwarder`、`RpcClient` 改用「讀一行／寫一行／關閉」的介面，TCP 是唯一的實作。
      - 介面在 `protocol/transport.py`：`LineReader`（`read_line`，結束時回 `None`）與 `LineWriter`（`write_line`、`close`、`wait_closed`、`abort`、`is_closing`），TCP 實作是 `TcpLineReader`／`TcpLineWriter`；行太長統一丟 `LineTooLong`（`ValueError` 子類別）。
      - `SocketServer` 的連線迴圈抽成不分傳輸的 `_serve(reader, writer, peer)`，5.3 的 WebSocket server 直接重用；監聽與關機時序仍是 TCP 專屬。
      - `EventForwarder`、`RpcClient` 的建構子仍接受 asyncio stream（自動包成 TCP 實作），所以既有測試不用改。
      - 驗收：`make verify` 全部通過，測試一行都不用改。這一步只重構。

### 5.3 WebSocket server 與 client（還沒有驗證，只允許 loopback）

- [x] 加入 `websockets` 相依，實作 server 與 client；`HARE_WS_HOST` 這一步只接受 loopback 位址。
      - 驗收：integration 測試用 WebSocket 跑完既有 e2e 的一輪對話、事件訂閱與 `since_seq` 補送，結果和 TCP 相同。
      - 驗收：超過 1 MiB 的訊息兩端都會關閉連線。
      - 實作：`websockets>=17.4`；`protocol/transport_ws.py` 的 `WsLineReader`／`WsLineWriter`（server 與 client 共用，所以放在 `protocol` 而不是 `core`）；`SocketServer.start_websocket()` 開第二個監聽，兩邊共用 `_serve()` 與關機流程；`HARE_WS_HOST`（空白＝不聽）、`HARE_WS_PORT`（`7438`）；`RpcClient.connect(url=...)` 與 CLI 的 `--url`（和 `--host`／`--port` 擇一，只接受 `ws://` 連 loopback；`wss://` 與 `--ca-file` 留到 5.4）。
      - 測試：`test_session_methods.py` 的一輪對話與補送改成 TCP／WebSocket 各跑一次；`test_websocket.py`（integration）測 1 MiB 上限兩個方向、第一則不是 JSON 物件就關閉、關機；`tests/e2e/test_websocket.py` 用真的行程比對 `hare chat` 經 TCP 與 WebSocket 的輸出相同。
      - 差異：WebSocket 訊息不含換行，所以同樣 1 MiB 上限可多放 1 byte 內容；`RpcClient` 送出前的檢查仍把換行算進去，比較保守。

### 5.4 驗證與 Origin

- [x] token 雜湊檔、握手時檢查、`principal` 寫進 log 和 trace；設了非 loopback 的 `HARE_WS_HOST` 卻沒有 token 時拒絕啟動。
      - 驗收：沒有 token、token 錯誤、雜湊檔是空的，都在握手時得到 401，Dispatcher 沒有收到任何訊息。
      - 驗收：帶不在清單上的 `Origin` 得到 403。
      - 驗收：log、trace 和錯誤訊息裡都找不到 token 本身（測試裡搜尋整份輸出）。
      - 驗收：設了非 loopback 位址卻沒有 token，hare-core 以結束碼 2 停止。
      - 先寫 [ADR 0008](../adr/0008-websocket-and-token-auth.md)（原排在 5.8，依第 0 節「每一項改動都要先有 ADR」提前）。
      - 實作：`core/auth.py` 的 `TokenSet`（讀雜湊檔、`hmac.compare_digest` 逐一比對、`principal`）與 `WsGate`（先 Origin 後 token）；`SocketServer.start_websocket(..., gate)` 以 `process_request` 在握手時回 401／403（401 附 `WWW-Authenticate: Bearer`），通過的連線以 `Peer(address, transport, principal)` 交給 `_serve()`，log 與 trace 的 `conn.opened` 多了 `transport`、`principal`。
      - 啟動規則：`HARE_TOKENS_FILE` 設了就一律要 token；非 loopback 沒設 → 設定錯誤（結束碼 2）；檔案讀不到或格式錯 → 結束碼 2；檔案沒有雜湊 → 非 loopback 結束碼 2、loopback 只警告（所有握手 401）。loopback 不設 token 時仍檢查 Origin。
      - 發現：`websockets` 在 DEBUG 會把握手的每個 header（含 `Authorization`）寫進 log。兩端改用固定在 INFO 的 logger（`transport_ws.SERVER_LOG`、`CLIENT_LOG`）；拿掉這個固定，整合與 e2e 的洩漏測試都會失敗。
      - client（原本 5.3 留到這一步）：`--url` 接受 `wss://`（任何位址）與 `ws://`（只限 loopback），不接受帳密、query 與 fragment；token 從 `HARE_TOKEN` 或 `--token-file`，放在 `Authorization`；`--ca-file` 只能配 `wss://`；401／403 成為 `AccessDenied`，說明缺 token 還是 token 不對；憑證驗證失敗時提示 `--ca-file`。
      - 測試：`tests/unit/core/test_auth.py`；`tests/integration/core/test_websocket.py` 的握手測試（Dispatcher 與 tap 都沒收到東西、DEBUG log 裡沒有 token）；整合測試的 WebSocket 一律帶 token；`tests/e2e/test_websocket.py` 用真的行程在 DEBUG、開 trace 下跑 401 與成功的 ping，再搜尋 tmp 目錄下所有寫出的檔案與兩端輸出，找不到 token。

### 5.5 授權上限與 git workspace

- [x] 依連線來源套用 3.4 的上限，`session.resume` 也受限。
      - 先寫 [ADR 0010](../adr/0010-remote-connections-have-a-permission-cap.md)（從 ADR 0009 拆出授權的部分，已完成，狀態為「提議」）。
      - 驗收：WebSocket 連線送 `bash: allow` 時被拒絕（或降為 `ask`，實作時決定並寫進協定文件）；送 `workspace` 絕對路徑被拒絕。
      - 決定：client **明確要求**超過上限回 `INVALID_PARAMS`（`data.bash`／`data.write`）；伺服器預設或 session 檔記下的值超過上限時**降為上限**，實際的模式寫在 `session.started`／`session.resumed`。理由寫進 ADR 0010 第 7 點，行為寫進 WIRE_PROTOCOL 的 `session.create`／`session.resume`。
      - 實作：`Connection.remote`（`SocketServer` 依監聽器設定，`EventForwarder(remote=...)`）；`SessionRegistry._capped` 依 `off < ask < allow` 判斷，在 clone 之前檢查；WebSocket 的 `session.create` 帶 `workspace` 回 `INVALID_PARAMS`；WebSocket 的 `session.resume` 只接受 `GitCloner.holds()` 的 workspace（解開符號連結後在 `HARE_CLONE_DIR` 底下）。設定 `HARE_REMOTE_BASH_MAX`、`HARE_REMOTE_WRITE_MAX`，預設 `ask`。
      - 測試：`tests/unit/core/test_remote_cap.py`；整合測試的 WebSocket 一律改用 `repo`（`agent_server` 從 `git_host` clone）；`tests/e2e/test_websocket.py` 用真的行程檢查 `--workspace` 與 `--bash allow` 被拒、`HARE_BASH=allow` 降為 `ask`。
- [x] `session.create` 的 `repo`，以及 3.6 的 clone 規則。
      - 先寫 [ADR 0009](../adr/0009-workspace-from-git.md)（原排在 5.8，和 ADR 0008 一樣提前，已完成）。
      - 驗收：clone 公開 repo 後模型能在裡面執行 `git status`；`--resume` 不重新 clone，沒提交的修改還在。
      - 驗收：`file://`、`ssh://`、`ext::`、網址帶帳號密碼的都被拒絕；clone 逾時或失敗不留下目錄。
      - 驗收：clone 時 git 的環境變數裡沒有 `NVIDIA_API_KEY`。
      - 驗收：repo 裡的檔案改不了權限規則。
      - 實作：`core/workspaces.py` 的 `check_repo`（URL 與 ref 的規則）與 `GitCloner`（`<HARE_CLONE_DIR>/<session_id>/.clone` → `repo`、整段 `HARE_CLONE_TIMEOUT`、git 自成一個 process group，逾時或取消就整組結束並刪掉 `<session_id>`）；環境變數白名單抽成 `agent/tools/shell.py` 的 `passed_environment`，bash 與 git 共用。
        `session.create` 的 `workspace` 改成選填、新增 `repo: {url, ref}`，兩者擇一；`session.started`／`session.resumed` 多了 `repo: {url, ref, commit}`（非 clone 的 session 為 `null`，舊 session 檔沒有這個欄位也能讀）。
        新錯誤碼 `CLONE_FAILED`（1006），`data.reason` 區分 `not_found`、`ref_not_found`、`unreachable`、`timeout`、`no_space`、`failed`；`repo` 不合規則或 hare-core 沒設 `HARE_CLONE_DIR` 是 `INVALID_PARAMS`。clone 之後 session 起不來（例如 `LLM_UNAVAILABLE`）也刪掉 clone。
        client：`hare chat --repo URL [--ref REF]`，等 session 的時間是 `HARE_CLONE_TIMEOUT + --timeout`。`hare tui` 也有 `--repo`／`--ref`：每個新 session（Enter、`/new`）各自 clone，只有建立 session 的那個請求用 `HARE_CLONE_TIMEOUT + --timeout`。
      - 測試：`tests/conftest.py` 的 `git_host` 是 127.0.0.1 上的 https git server（自簽憑證、dumb HTTP），hare-core 經 `HARE_BASH_ENV=GIT_SSL_CAINFO` 信任它，和使用者對自架 git server 的做法相同；需要 `openssl` 指令。
        `tests/unit/core/test_workspaces.py`（URL 與 ref 規則）、`tests/integration/core/test_workspaces.py`（真的 git：ref、失敗不留目錄、`file://` 被 `GIT_ALLOW_PROTOCOL` 擋下、環境變數、逾時、取消）、`tests/integration/core/test_repo_sessions.py`（session 層級）、`tests/e2e/test_repo.py`（真的行程，含 `--resume`）。
- [x] 實作完成後，把 ADR 0009、0010 的狀態改為「已採用」，並把實作時決定的細節（超過上限時回錯誤還是降級）寫回 ADR 0010。

### 5.6 Chart 與叢集

- [x] `cluster.yaml` 加 `extraPortMappings`；`make k8s-up` 安裝固定版本的 cert-manager 與 Gateway，token Secret 不存在時先執行 `k8s-token`（3.3）。
- [x] chart 加 `HTTPRoute`、`NetworkPolicy`，並以 `auth.existingSecret` 掛載 `make k8s-token` 建立的 Secret（chart 不建立它）；`HARE_WS_HOST=0.0.0.0`，TCP 維持 `127.0.0.1`；移除 initContainer。`Certificate` 改放 `deploy/gateway/`（3.5）。
- [x] `make k8s-token`：產生 token、用 `kubectl` 把雜湊寫入 Secret、StatefulSet 存在時 `kubectl rollout restart`，token 只印一次。
      - 驗收：從主機 `hare chat --url wss://hare.local:8443 --repo ...` 完成一輪；`helm get values`、`helm get manifest` 看不到 token 或雜湊以外的東西。
      - 實作：`make k8s-up` 依序是叢集 → `scripts/k8s-gateway.sh`（Helm 裝 cert-manager `v1.22.0`、Envoy Gateway `v1.10.1`，套用 `deploy/gateway/`，等憑證 Ready、Gateway Programmed）→ namespace 與標籤 → Secret 不存在時 `k8s-token` → 映像 → chart。`k8s-token` 在同一個行程產生 token 與雜湊，token 不經過命令列參數；設了 `TOKEN_OUT` 就寫進檔案（mode 600）而不印出。`make k8s-ca` 把 CA 寫成 `hare-ca.crt`。
        Envoy 的 hostPort 一個節點只能有一個 Pod 佔用，所以 `EnvoyProxy` 設 1 個副本、`Recreate`。chart 的 values：`websocket`、`auth`、`gateway`、`networkPolicy`、`remote`、`clone`；`gateway.enabled` 沒有 `websocket.enabled` 時 render 失敗。smoke 改用 `cluster-smoke.yaml`、先建 Secret、關掉 `gateway`（5.7 再加上 Gateway）。
      - 實測（2026-12-21，暫時叢集 `hare-p36`）：重跑 `make k8s-up` 不出錯；主機經 `127.0.0.1:8443` 以 SNI `hare.local` 完成 `ping` 與 `chat --repo https://github.com/octocat/Hello-World.git`，Pod 裡 `/workspace/<session_id>/repo` 是 clone 下來的 repo；沒有 token 得到 401；`helm get all`、Pod log、`k8s-up` 的輸出裡找不到 token 也找不到雜湊；Pod log 的連線紀錄只有 `principal`。
      - 發現：`wss://` 不給 `--ca-file` 時，`websockets` 不接受 `ssl=None`，client 丟出 `ValueError` 而不是提示 `--ca-file`（5.4 留下的）。改成 `wss://` 一律建立 TLS context（沒有 `--ca-file` 就用系統的 CA），`tests/integration/test_rpc_client.py` 加上兩個 wss 測試。

### 5.7 驗收腳本與 CI

`scripts/smoke-k8s.sh` 保留第 2 階段的七項，再加上：

- [x] 8. 從叢集外的另一個容器（接在 docker 的 `kind` 網路上，用 `--add-host hare.local:<節點 IP>`）用 `wss` 完成一輪。這就是「另一台機器」。
- [x] 9. 同一個容器：沒有 token 得到 401、帶錯誤的 `Origin` 得到 403、用 `ws://` 連非 loopback 被 client 拒絕。
- [x] 10. 從叢集裡另一個 namespace 的 Pod 直接連 Pod IP 的 7438：沒有 token 被 401 擋下；M10 成立時，連線本身就被 NetworkPolicy 擋下。
- [x] 11. `kubectl rollout restart` 之後，經 `wss` 用 `--resume` 接回，workspace 裡的修改還在。
- [x] CI 的 `k8s` job 跑新的 smoke；新的第三方 action 照既有規則固定到 commit。
      - 實作：`scripts/smoke-k8s.sh` 建完 `hare-smoke` 後呼叫 `scripts/k8s-gateway.sh` 裝 cert-manager、Envoy Gateway 與 `deploy/gateway/`，匯出 `ca.crt` 並替 namespace 加上 `hare-code/gateway-routes=allowed`、移除 `--set gateway.enabled=false`；外部容器複用 `hare-core:local` 映像（`--network kind --add-host hare.local:<節點 IP>`），token 經 `--env-file`（mode 600）帶入、不經過 argv；第 8 項以 `hare chat --url wss://hare.local --ca-file ... --repo https://github.com/octocat/Hello-World.git` 完成一輪並確認 Pod log 不含明文 token；第 9 項分別驗證無 token 回 401、帶 `Origin: https://evil.example` 回 403、`ws://hare.local` 被 client 以結束碼 2 拒絕；第 10 項從 `hare-other` namespace 探測 Pod IP:7438 確認被 NetworkPolicy 擋下逾時；第 11 項先經 `wss` 以 `RemoteSession` 核准 `write_file` 在 clone 的 repo 寫入未提交檔案，再 `rollout restart` 並用 `hare chat --url wss://hare.local --resume` 讀回同一個檔案。`.github/workflows/ci.yml` 的 `k8s` job 原有 `setup-helm`、`kind-action` 等固定 commit SHA 的 action 已足夠，直接執行更新後的 `make k8s-smoke`（`timeout-minutes: 20`；本機完整 11 項實測耗時 3m59s 全數通過）。

### 5.8 文件

- [x] **ADR 0008**：WebSocket 與 token 驗證（5.4 時寫）。為什麼兩個入口、為什麼驗證放在握手、為什麼只存雜湊、擋得住什麼和擋不住什麼。
- [x] **ADR 0009**：workspace 從 git clone（5.5 動手前寫）。為什麼不上傳、clone 的原則、不受信任的 repo 帶來的風險；具體參數留在 3.6。
- [x] **ADR 0010**：遠端連線的權限上限（5.5 動手前寫）。為什麼依連線來源、為什麼套在最後生效的模式、為什麼 `resume` 也受限。
- [x] ADR 0002 補一段修訂：對外的入口改成必須驗證的 WebSocket，TCP 仍然只在本機。ADR 0004 補一段修訂：模式多了依連線來源的上限。
- [x] `WIRE_PROTOCOL` 加「傳輸」一節；RUNBOOK 加「從遠端連線」：產生 token、信任 CA、連線、輪替 token、讓區網連進來、清理 workspace。
      - `WIRE_PROTOCOL` 由 `scripts/gen_protocol_doc.py` 產生，所以「傳輸」改在產生器裡：分成 TCP、WebSocket（握手時的 403／401、`ws://` 只限 loopback、ping、遠端連線的限制）與兩者共通。
      - RUNBOOK 的「從遠端連線」分成本機試用、遠端連線能做的事、從 K8s 連線（含輪替 token、讓區網連進來、清理 workspace）；「在 K8s 裡執行」的指令表補上 `k8s-token`、`k8s-ca`。`k8s-token.sh` 會建立 `TOKEN_OUT` 的目錄。
- [x] README 與[總計畫](cloud-native.md)的狀態。

## 6. 完成的定義

1. 叢集外的另一台機器（smoke 裡是另一個容器）用 `wss://` 和 token 連上，指定公開 repo，完成一輪對話；Pod 重啟後用 `--resume` 接下去。
2. 沒有 token、token 錯誤、不允許的 `Origin` 都在握手時被拒絕，沒有任何訊息進到 Dispatcher。
3. 遠端連線不能指定任意路徑當 workspace，也不能超過伺服器設定的權限上限。
4. log、trace、Helm 的紀錄裡都沒有 token；hare-core 不知道 token 本身，只有雜湊。
5. 沒有驗證的 TCP 仍然只聽 `127.0.0.1`，第 2 階段的七項檢查照樣通過。
6. PR 上的 `k8s` 檢查通過；ADR 0008、0009、0010、RUNBOOK、README 都更新。

## 7. 風險

| 風險 | 怎麼處理 |
|---|---|
| Gateway 不轉送 WebSocket，或閒置逾時太短 | 5.1 先測（M11 到 M13）；換實作或調整逾時 |
| kind 的 NetworkPolicy 不生效，第二道防線測不到 | M10；必要時改裝 Calico。主要防線是驗證，不依賴它 |
| 抽傳輸層時改壞既有的行為 | 5.2 只重構、不改測試；既有 e2e 是保護網 |
| clone 太慢或 repo 太大，佔滿 PVC | M14 決定逾時和大小；錯誤訊息說清楚；清理寫進 RUNBOOK |
| 不受信任的 repo 對模型下指示 | 遠端預設 `ask`；權限規則只來自 `/etc/hare`；ADR 寫明 |
| token 外洩 | 只存雜湊、支援多把以便輪替、不出現在 URL、log 和命令列 |
| 模型的指令連 `127.0.0.1:7437`，繞過驗證 | 這一階段擋不住，和 ADR 0007 相同；第 5 階段的沙箱把指令移出這個 Pod |

## 8. 面試能講的點

- 安全邊界從「只聽 `127.0.0.1`」移到應用層的時機和理由：只要前面有一層代理，網路位置就不再代表身分。
- 兩個入口、兩種信任：沒有驗證的入口留在 loopback，唯一對外的入口必須驗證；設定錯誤時拒絕啟動，而不是印警告。
- 驗證放在 WebSocket 握手，而不是做成一個 JSON-RPC method：沒通過的連線連協定解析都碰不到。
- 驗證和授權不同：有 token 不代表可以把 bash 設成 `allow`，也不代表可以讀任意路徑。
- 換傳輸而不換協定：先抽出「讀一行／寫一行」的介面，WebSocket 只是另一個實作，事件推送與補送完全不用改。
- 為什麼選 Gateway API：ingress-nginx 停止維護後的選型，以及 WebSocket 經過代理時的閒置逾時問題。
