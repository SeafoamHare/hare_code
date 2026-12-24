# ADR 0008：對外的入口是必須驗證的 WebSocket，TCP 仍然只聽 127.0.0.1

- 狀態：已採用
- 日期：2026-12-21

## 背景

第 3 階段要讓另一台機器上的 `hare chat` 不經 `kubectl` 連到 hare-core（[計畫](../design/cloud-native-phase3.md)）。
到第 2 階段為止，安全邊界是網路位置：hare-core 只聽 `127.0.0.1`，能連的只有 Pod 裡的行程和 `kubectl port-forward`，後者由 K8s API 驗證（[ADR 0007](0007-run-hare-core-on-kubernetes.md)）。
傳輸本身沒有驗證（[ADR 0002](0002-tcp-ndjson-transport.md)）。

要從叢集外連進來，前面一定有一層代理（Gateway）終止 TLS 再轉送到 Pod IP。只要代理連得到 hare-core，**網路位置就不再代表身分**：同一叢集的任何 Pod 也連得到同一個位址。所以驗證必須搬到應用層。

hare 的核心是伺服器主動推送事件（[ADR 0003](0003-push-events-as-notifications.md)），訊息一行一則 JSON-RPC。要換的只有傳輸，不是協定。

## 決定

1. **兩個入口、兩種信任。**
   - TCP（`7437`）維持不驗證，只聽 `127.0.0.1`：給 Pod 裡的探針、`kubectl exec` 和 `port-forward` 用，這些已經由 K8s API 驗證。
   - WebSocket（`7438`，`HARE_WS_HOST`）是唯一對外的入口，一則 text message 就是原本的一行，JSON-RPC、事件、`seq` 與 `since_seq` 全部不變。兩個入口共用同一套連線處理，只有「讀一行／寫一行」各有一份實作。
2. **驗證放在 WebSocket 握手，不做成 JSON-RPC method。**
   握手時檢查 `Authorization: Bearer <token>`，失敗回 HTTP 401，連線不升級，不建 `EventForwarder`，也進不了 Dispatcher 和 trace；只記一行 log。
   沒通過的連線連協定解析都碰不到，所以 Dispatcher 和每個 handler 都不必知道驗證的存在。
3. **hare-core 只存 token 的 SHA-256 雜湊。**
   `HARE_TOKENS_FILE` 一行一個雜湊，可以有多個，以便輪替；只在啟動時讀。比對用固定時間的比較，不從回應時間洩漏資訊。
   token 由 `secrets.token_urlsafe(32)` 產生（256 位元），雜湊外洩也還原不出 token，所以不加鹽、不用慢雜湊，也不做暴力嘗試的速率限制。
   log 和 trace 只記由雜湊導出的 `principal`，看得出是哪一把，又不洩漏它。
4. **Origin：帶了 `Origin` 而不在 `HARE_WS_ORIGINS` 上就回 403**，預設清單是空的。
   網頁可以讓瀏覽器開 WebSocket 連到任何位址（跨站 WebSocket 劫持，CSWSH），瀏覽器一定送 `Origin`；命令列 client 不送，所以不受影響。Origin 先於 token 檢查，網頁連「token 對不對」都問不到。
   這是 TCP「第一行必須是 `{`」那道檢查在 WebSocket 上的對應。
5. **設定錯誤就拒絕啟動，不是印警告。**
   `HARE_WS_HOST` 是非 loopback 位址時，`HARE_TOKENS_FILE` 必須設定、讀得到、而且至少有一個雜湊，否則 hare-core 以結束碼 2 停止。
   loopback 上的 WebSocket 可以不設 token：能連的只有這台機器上的行程，和 TCP 相同；瀏覽器則由 Origin 檢查擋下。
6. **client 不讓 token 以明文或可見的方式出現。**
   token 從 `HARE_TOKEN` 或 `--token-file` 讀，不提供 `--token`（命令列參數會出現在 `ps` 和 shell 歷史）；只放在 header，不放在 URL（URL 會進代理的 access log）。
   `ws://` 只准連 loopback；`wss://` 用系統信任的 CA，或 `--ca-file` 指定的 CA，**不提供跳過憑證驗證的選項**。
   這包括第三方套件的除錯紀錄：任何 log 等級下，握手的 header 都不能寫進 log（實作時發現的例子見第 3 階段計畫 5.4）。
7. **TLS 在 Gateway 終止**，Gateway 到 Pod 是叢集內的 `ws://`；hare-core 不管憑證與輪替（第 3 階段計畫 3.5）。
   代價是 token 在叢集內以明文傳送一段，見下表；這一階段接受：能看到這段流量的，通常是節點上的 root，它本來就讀得到 Pod 的記憶體與檔案。

## 擋得住什麼、擋不住什麼

| 情況 | 擋得住嗎 | 靠什麼 |
|---|---|---|
| 沒有 token 或 token 錯誤的連線送出 JSON-RPC | 擋得住 | 握手時 401，連線不升級 |
| 網頁讓瀏覽器連 hare-core 的 WebSocket（CSWSH） | 擋得住 | `Origin` 不在清單上就 403 |
| 從 log、trace 或 URL 取得 token | 擋得住 | 只記 `principal`；token 只在 header；握手的 header 不進 log |
| 從 hare-core 的檔案或記憶體還原 token | 擋得住 | 只有雜湊 |
| 竊聽叢集外的網路取得 token | 擋得住 | 對外只有 `wss://`；`ws://` 只准 loopback，client 端就拒絕 |
| 設定錯誤時對外開出沒有驗證的入口 | 擋得住 | 非 loopback 卻沒有 token 時拒絕啟動 |
| 叢集裡其他 Pod 直連 Pod IP 的 `7438` | 擋得住 | 需要 token；NetworkPolicy 是第二道防線（第 3 階段計畫 3.1） |
| 持有 token 的人做 token 允許範圍外的事 | **這一篇不處理** | 授權上限見 [ADR 0010](0010-remote-connections-have-a-permission-cap.md) |
| 區分持有 token 的不同使用者 | **擋不住** | 假設只有一位使用者，session 共用。第 5 階段起，每把 token 有名字，只能操作同一個名字的 session（[ADR 0014](0014-sessions-have-an-owner.md)） |
| 模型的指令連 `127.0.0.1:7437`，繞過驗證 | **擋不住** | 同 Pod，和 ADR 0007 相同。打開沙箱後擋得住：指令在別的 Pod 執行（[ADR 0013](0013-run-commands-in-a-sandbox-pod.md)） |
| token 外洩後被使用 | **擋不住** | 只能輪替：換掉雜湊檔並重啟 |
| 竊聽叢集內 Gateway 到 Pod 的流量取得 token | **擋不住** | 這一段是 `ws://`；要擋時改成 Gateway 到 Pod 也走 TLS |

## 考慮過的其他做法

- **在 TCP 上加驗證，對外開 TCP**：要自己做 TLS 與握手，Gateway API 的 `HTTPRoute` 也轉送不了裸 TCP（`TCPRoute` 仍是實驗性）。
- **改成 HTTP API 或 gRPC**：hare 靠伺服器主動推送事件，換成 request/response 要重新設計訂閱與補送；gRPC 串流可行，但協定、client 和 trace 全部重寫。
- **驗證做成第一個 JSON-RPC method（`auth.login`）**：未驗證的連線已經進到 Dispatcher，每個 handler 都要檢查連線狀態，漏一個就是漏洞。
- **token 放在 query string**：瀏覽器的 WebSocket API 不能設 header，所以常見，但 URL 會留在 Gateway 和代理的 access log。hare 的 client 是命令列，可以送 header。
- **在 hare-core 自己終止 TLS（Gateway 只轉送 TLS，或直接對外）**：token 全程加密，但 hare-core 要管憑證與輪替，而 Gateway 和 cert-manager 本來就做這件事；直接對外還要自己面對網際網路。
- **mTLS**：在 Gateway 做 client 憑證驗證，要發與撤銷 client 憑證，對單一使用者太重；第 6 階段的 OIDC 會取代 token，到時一起重新評估。
- **`aiohttp`**：也能做 WebSocket server 與 client，但會帶進整套 HTTP framework；`websockets` 純 asyncio、沒有額外相依。

## 影響

- **新增執行期相依 `websockets`**，這是第 1 階段以來第一個。
- **新增設定**：hare-core 的 `HARE_TOKENS_FILE`、`HARE_WS_ORIGINS`；client 的 `HARE_TOKEN`、`--token-file`、`--ca-file`。
- **輪替 token 要重啟 hare-core**：雜湊只在啟動時讀。雜湊檔可以同時放新舊兩把，換完再拿掉舊的。
- **trace 的 `conn.opened` 多了 `transport` 與 `principal`**，`hare trace` 一併顯示。

刻意延後：

| 延後的事 | 什麼時候需要 |
|---|---|
| 每個使用者各自的身分、session 綁定擁有者 | 已在第 5 階段加入：雜湊檔的每一行可以有名字（[ADR 0014](0014-sessions-have-an-owner.md)） |
| OIDC／SSO | 使用者多到不適合手動發 token 時（第 6 階段） |
| 驗證失敗的速率限制 | token 改成人可記憶的密碼，或改用其他驗證方式時 |
| 不重啟就換 token | 有自動輪替的需求時 |
