# 部署（GitHub CD → GHCR → GCP 單台 VM）

決策見 [ADR-0001](adr/0001-single-vm-docker-compose-deploy.md)（單台 VM + docker compose）與 [ADR-0036](adr/0036-gcp-single-vm-hardening.md)（搬到 GCP 並加固）。

## 流程

推 `v*` tag（或到 Actions 頁面手動執行 Deploy，選 main 或某個 tag）：

1. `check`：commit 必須在 main 歷史上，而且 main 上的 CI 已成功
2. `build`：在 GitHub 打包 `backend`、`caddy`（含前端）推到 `ghcr.io/holysi/tripcare-{backend,caddy}:<commit SHA>`；該 SHA 的 image 已存在就跳過
3. `deploy`（Environment `production`）：用 Workload Identity Federation 登入 GCP，經 IAP SSH 進 VM 執行 `make deploy`，再從外部檢查 `https://<網域>/api/v1/health`

連續觸發：打包中的舊版會被取消；正在部署的跑完，排隊的只留最新一次。

```bash
git tag v0.1.0 && git push origin v0.1.0
```

## 切換到伺服器端 session（ADR-0037）

含 `user_session` 資料表的版本部署後，所有既有使用者要重新登入一次（舊的簽章 cookie 不再有效），部署前先告知。部署後用自己的帳號做非破壞性驗證（只會撤銷這次測試登入的 session）：

1. 開無痕視窗登入正式站，在開發者工具的 Application → Cookies 複製 `session` 的值。這個值等同登入憑證，不要貼到指令列、聊天或文件裡。
2. 在 bash 執行下面指令，提示出現後貼上（畫面不顯示，也不會進 shell 歷史與行程清單）：

```bash
read -rsp 'session cookie: ' C; echo
check() { printf 'cookie = "session=%s"\n' "$C" | curl -K - -s -o /dev/null -w '%{http_code}\n' https://<網域>/api/v1/auth/me; }
check   # 登出前應為 200
```

3. 回無痕視窗按登出，再執行：

```bash
check   # 登出後應為 401
unset C; unset -f check
```

不要加 `curl -v` 或 `set -x`，它們會印出 cookie。

## 首次架設

需要：GCP 專案（已啟用帳單，操作者是 Owner 或同等權限）、一個可以改 DNS 的網域、本機的 [Google Cloud CLI](https://cloud.google.com/sdk/docs/install)。含部署腳本的版本要先合併到 main（VM 會 clone main）。

在 repo 根目錄執行，每一步先顯示指令、確認後才執行：

```bash
GCP_PROJECT=<專案 ID> DOMAIN=<網域> ./scripts/setup-vm.sh
```

精靈建立的資源：

| 資源 | 名稱 | 說明 |
| --- | --- | --- |
| 網路與防火牆 | `tripcare-net` | 對外只開 80、443；22 只允許 IAP 網段 |
| VM | `tripcare` | `e2-medium`、Ubuntu 24.04、30GB、固定 IP、Secure Boot、刪除保護 |
| 服務帳號 | `tripcare-vm` | 寫 log 與監控指標、在備份 bucket 新增物件 |
| 服務帳號 | `tripcare-deploy` | 給 GitHub Actions：開 IAP 通道、讀這台 VM 的資訊 |
| Bucket | `<專案 ID>-tripcare-backup` | 資料庫備份，保留 30 天 |
| 快照排程 | `tripcare-daily` | 每天台灣時間 02:00，保留 14 天 |
| Secret | `tripcare-env` | `.env` 的備份 |

區域預設 `asia-east1-a`，可用 `REGION`、`ZONE` 等環境變數覆蓋（見腳本開頭）。

GitHub 的 `production` environment（deployment 只允許 `main` 與 `v*`）要設定，值由精靈印出：

- variables：`GCP_PROJECT`、`GCP_ZONE`、`GCP_VM`、`GCP_WIF_PROVIDER`、`GCP_DEPLOY_SA`、`DOMAIN`
- secrets：`DEPLOY_SSH_KEY`（部署專用私鑰）、`DEPLOY_KNOWN_HOSTS`（`tripcare-vm <VM 的 host key>`）

精靈中途會請你手動完成三件事：

- DNS 新增 A 紀錄指向固定 IP
- 到 Google Cloud Console 的 OAuth 用戶端登記 `https://<網域>/api/v1/auth/google/callback`
- 第一次部署後，把 GHCR 的 `tripcare-backend`、`tripcare-caddy` 兩個 package 改成 public（預設 private，VM 才能不登入 pull），再重跑部署

LLM 供應商在 `.env` 設定，欄位見 `.env.prod.example`（預設 `azure_openai`，也可用 `openai`）。

`.env` 必須補齊 [integration-plan](integration-plan.md) 列的正式環境必填設定（Google、`TOKEN_ENCRYPTION_KEY`、`ADMIN_EMAILS` 等）與 `FLOWER_BASIC_AUTH`，缺任何一項部署的 `--wait` 會失敗。

提醒信要另外補 `SMTP_*` 與 `MAIL_FROM`（專案專用的 Gmail，見下方「提醒信」）。沒補不會讓部署失敗，但信會寄不出去，worker 的 log 會一直出現寄信失敗與重試。

匯入 seed（VM 上不能用 `make seed`；精靈最後一步會執行）：

```bash
IMAGE_TAG=$(git rev-parse HEAD) docker compose -f compose.prod.yaml exec backend python -m app.seed load
```

seed 檔的向量是 `text-embedding-3-large`。正式環境用同一個模型但名稱不同（例如 Azure deployment 名稱）時加 `--as-model <名稱>`；換成別的模型時，匯入後執行 `python -m app.ingest.reembed` 重算向量。

## 進 VM

22 port 不對外開放，一律經 IAP（操作者需要 `roles/iap.tunnelResourceAccessor`，Owner 已包含）：

```bash
gcloud compute ssh tripcare --project <專案 ID> --zone asia-east1-a --tunnel-through-iap
```

服務跑在 `deploy` 帳號的 `~/tripcare`。以下在 VM 上的指令，先切到那裡：

```bash
sudo -iu deploy
cd tripcare
```

## 回滾

手動部署舊的 tag。GHCR 已有該版 image 就不重新打包。每次部署完會清掉 VM 上沒在用的 image，所以回滾時會從 GHCR 重新 pull。

注意：

- 不會退回 migration。舊程式碼與新資料表結構不相容時，要寫新的 migration 修正，不能直接回滾。
- 備份腳本跟著部署的版本走。回滾到沒有 `scripts/backup-db.sh` 的舊版時，備份會停擺，監控會告警。

## 本機手動部署（GitHub Actions 不能用時）

在自己的 `~/.ssh/config` 加一段，需要部署私鑰：

```
Host tripcare-vm
  User deploy
  IdentityFile ~/.ssh/tripcare_deploy
  ProxyCommand gcloud compute start-iap-tunnel tripcare %p --listen-on-stdin --project=<專案 ID> --zone=asia-east1-a --verbosity=warning
```

```bash
make deploy DEPLOY_HOST=tripcare-vm REF=v0.1.0
```

該版 image 必須已由 CD 打包過（`--no-build`，不存在會直接失敗）。

## 備份

兩種備份，用途不同：

| 備份 | 時間 | 保留 | 用在 |
| --- | --- | --- | --- |
| `pg_dump` 到 Cloud Storage | 台灣時間 03:00、15:00 | 30 天 | 資料誤刪、資料庫損壞 |
| 開機磁碟快照 | 每天 02:00 | 14 天 | 整台 VM 或磁碟壞掉 |

最多會遺失約 12 小時的資料。

- 備份由 VM 上的 `tripcare-backup.timer` 執行 `scripts/backup-db.sh`。VM 的服務帳號只能新增物件，讀不到、刪不掉舊備份。
- 備份檔含使用者個資，bucket 只給需要的人讀取權限。
- 手動備份（例如上線前）與查結果：

```bash
sudo systemctl start tripcare-backup
sudo journalctl -u tripcare-backup -n 20 --no-pager
systemctl list-timers tripcare-backup.timer
```

改了 `scripts/systemd/` 底下的檔案，部署不會自動套用，要重跑 `scripts/vm-init.sh`（或手動複製到 `/etc/systemd/system/` 後 `sudo systemctl daemon-reload`）。

## 還原

### 資料庫

1. 在自己的電腦下載要還原的備份，傳到 VM：

```bash
gcloud storage ls "gs://<bucket>/db/**"
gcloud storage cp gs://<bucket>/db/<年>/<月>/<檔名>.dump .
gcloud compute scp <檔名>.dump tripcare:/tmp/restore.dump --project <專案 ID> --zone asia-east1-a --tunnel-through-iap
```

2. 在 VM 上（讓 `deploy` 讀得到檔案）：

```bash
sudo chown deploy /tmp/restore.dump
sudo -iu deploy
cd tripcare
scripts/restore-db.sh /tmp/restore.dump
```

腳本先還原到新的資料庫，成功了才停掉 backend、worker、beat、Flower，把兩個資料庫改名對調，再開回服務。原本的資料庫改名為 `<名稱>_before_<時間>` 保留，確認沒問題後照腳本印出的指令刪除。完成後刪掉 `/tmp/restore.dump`。

- `.env` 的 `TOKEN_ENCRYPTION_KEY` 要和備份當時相同，否則 Google 授權解不開。
- 備份比目前程式舊：backend 啟動時會套用 migration 補到最新。備份比目前程式新：先部署對應的版本。

### 整台 VM

用快照建立新磁碟，再用它建立 VM（沿用固定 IP、`tripcare` 標籤與 `tripcare-vm` 服務帳號，舊 VM 要先解除刪除保護）。快照是開機中擷取的，資料庫啟動時會做一次 crash recovery；資料以最近的 `pg_dump` 為準時，建好後再照上面還原資料庫。

### 演練

上線後與每次改備份相關設定之後，實際下載一份備份，還原到本機或測試環境確認讀得出資料。沒演練過的備份不能算數。

## `.env` 與金鑰

執行時讀 VM 上的 `~deploy/tripcare/.env`（權限 600）。每次改完在自己的電腦存一份到 Secret Manager：

```bash
GCP_PROJECT=<專案 ID> ./scripts/backup-env.sh
```

取回：`gcloud secrets versions access latest --secret=tripcare-env --project <專案 ID>`（會把密鑰印在畫面上，導到權限受限的檔案）。VM 的服務帳號沒有讀這個 secret 的權限。

## 監控

第一次部署、第一次備份成功之後執行一次：

```bash
GCP_PROJECT=<專案 ID> DOMAIN=<網域> ALERT_EMAIL=<信箱> ./scripts/setup-monitoring.sh
```

| 告警 | 條件 | 先看哪裡 |
| --- | --- | --- |
| 網站健康檢查失敗 | 多個地點連不到 `/api/v1/health` 超過 5 分鐘 | `docker compose -f compose.prod.yaml ps`、`logs backend caddy` |
| 磁碟超過 80% | 持續 5 分鐘 | `df -h`、`docker system df` |
| 記憶體超過 90% | 持續 10 分鐘 | `free -h`、`docker stats --no-stream` |
| 資料庫備份失敗 | 出現 ERROR 紀錄 | `sudo journalctl -u tripcare-backup` |
| 23 小時沒有成功的備份 | 沒有成功紀錄 | `systemctl list-timers`、VM 是否開著 |

容器 log 每個最多保留 5 個 10MB 的檔案。

## VM 停機

停機期間網站不能用、不備份，健康檢查與備份告警會一直通知：要長時間停機時先到 Monitoring 停用告警規則。磁碟與固定 IP 停機時仍計費。

部署前不會自動開機。VM 關機時部署會連線失敗；開機後重跑 workflow。開機後 timer 會補做錯過的備份。

## 在 VM 上手動執行 compose

要自己帶 `IMAGE_TAG`：

```bash
IMAGE_TAG=$(git rev-parse HEAD) docker compose -f compose.prod.yaml ps
```

本機驗證正式環境（不經 GHCR）：`docker compose -f compose.prod.yaml up --build`。

## 部署連線排查

| 狀況 | 處理 |
| --- | --- |
| IAP 通道回 4003 或權限錯誤 | 確認防火牆規則 `tripcare-allow-iap-ssh`、`tripcare-deploy` 的 `iap.tunnelResourceAccessor` |
| `compute.instances.get` 權限錯誤 | 確認 `tripcare-deploy` 在這台 VM 上有 `roles/compute.viewer` |
| GitHub 登入 GCP 失敗 | 工作要在 `production` environment、repo 要和 Workload Identity provider 的條件一致 |
| Host key verification failed | VM 重建過：更新 `DEPLOY_KNOWN_HOSTS` |

## 請求限制

Caddy（`docker/caddy/Caddyfile`）在公開入口限制請求，超過的不會整份轉給後端。後端各上傳端點自己的大小、型態與權限檢查照舊。

| `.env` 設定 | 預設 | 超過時 |
| --- | --- | --- |
| `MAX_REQUEST_BODY_BYTES` | `32505856`（31 MiB） | 回 413 與 `{"detail": "上傳的內容超過大小上限…"}` |
| `REQUEST_HEADER_TIMEOUT` | `10s` | 中斷連線 |
| `REQUEST_READ_TIMEOUT` | `5m`（含本文，30 MiB 上傳約需 0.9 Mbps 以上） | 中斷請求 |

- 有 `Content-Length` 的超大請求直接回 413，不轉給後端。沒有的（串流）讀到上限就中斷並回 413；後端沒讀本文就拒絕時（例如沒有存取權杖的 `/mcp`），回後端的狀態碼。
- 調高 `INGEST_MAX_UPLOAD_MB` 或 `POLICY_MAX_UPLOAD_MB` 時，`MAX_REQUEST_BODY_BYTES` 要跟著調到至少大 1 MiB。
- 改完要重建 Caddy：`IMAGE_TAG=$(git rev-parse HEAD) docker compose -f compose.prod.yaml up -d caddy`
- 本機驗證：`make test-proxy`（起用完即丟的資料庫、後端與 Caddy，需要 docker）。
- 正式環境只做小量檢查，不做大流量測試。下面的指令只宣告長度、實際只送 1 個位元組，應回 `413`；再確認 `/api/v1/health` 回 200：

```bash
curl --http1.1 -s -o /dev/null -w "%{http_code}\n" --max-time 10 -X POST -H "Content-Length: 40000000" --data-binary x https://<網域>/api/v1/policies
```

## LINE webhook 的請求大小上限

後端在驗簽前最多讀 `LINE_WEBHOOK_MAX_BYTES`（預設 1048576 位元組 = 1 MiB），超過回 413，有沒有 `Content-Length` 都一樣。要調整就改 VM 的 `.env` 後重新部署。

部署後只做小量驗證，不做壓力測試。LINE 有啟用時，送一個剛超過預設上限的請求，應回 413；沒啟用時同一個指令回 404：

```bash
head -c 1048577 /dev/zero | curl -s -o /dev/null -w '%{http_code}\n' --data-binary @- https://<網域>/line/webhook
```

## 提醒信（Celery）

決策見 [ADR-0031](adr/0031-reminder-email-with-celery-redis.md)。正式環境多三個服務，都不對外開 port：`redis`（佇列，不保存資料）、`worker`（寄信）、`beat`（每 10 分鐘排一次掃描）。三個都用 backend 的 image，部署時一起更新。

- **VM 停機**：停機期間不會寄信；開機後下一次掃描會補寄到期的信（每張保單只補一封）。
- **寄件設定**：用專案專用的 Gmail 寄出，申請方式見下方「申請寄信用的 Gmail」。改完 `.env` 要重新建立容器，`restart` 不會重讀：

```bash
IMAGE_TAG=$(git rev-parse HEAD) docker compose -f compose.prod.yaml up -d worker beat
```

- **確認寄得出去**：在 VM 上用正式設定寄一封測試信給自己（會真的寄出）：

```bash
IMAGE_TAG=$(git rev-parse HEAD) docker compose -f compose.prod.yaml exec worker python -c "
from app.domain.reminder.mailer import SmtpMailer, OutgoingMail
from app.domain.reminder.letter import Letter
SmtpMailer().send(OutgoingMail(to='<你的信箱>', letter=Letter('好險有你 測試信', '測試', '<p>測試</p>'), message_id='<deploy-check@example.com>'))"
```

### 申請寄信用的 Gmail

只要做一次，免費。另外申請一個帳號，不要用成員的個人信箱：個人信箱會公開給所有收件者，應用程式密碼外洩也等於個人信箱外洩。

1. 申請新的 Gmail，名稱取得像系統信箱（例如 `haoxianyouni.noreply@gmail.com`）。手機驗證與兩步驟驗證用負責管理的成員的手機，交接時一起轉移。
2. Google 帳戶 →「安全性」→ 開啟**兩步驟驗證**。
3. Google 帳戶搜尋「**應用程式密碼**」，新增一組（例如命名為 `好險有你提醒信`），複製 16 碼密碼。只會顯示一次。
4. VM 與要測試的本機 `.env` 填入（密碼用私訊交接，不要貼在群組或 commit 裡）：

```
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_STARTTLS=true
SMTP_USERNAME=<專用 Gmail 地址>
SMTP_PASSWORD=<16 碼應用程式密碼>
MAIL_FROM=<專用 Gmail 地址>
```

5. 本機先寄一封測試信確認（會真的寄出）：

```bash
make test-mail to=<你的信箱>
```

注意：

- `MAIL_FROM` 要和 `SMTP_USERNAME` 相同，Gmail 會把寄件地址改成登入的帳號；顯示名稱仍是「好險有你 Tripcare」。
- 本機填了這些值，提醒信就會真的寄到 Google 登入帳號的信箱，不再進 Mailpit。測完把 `SMTP_*` 改回 `.env.example` 的值，再 `docker compose up -d worker beat`。
- 一般 Gmail 每天寄送有上限（約數百封），超過會暫停寄信約一天，不會收費。
- 使用者回信會進這個信箱；課程結束後到 Google 帳戶刪掉應用程式密碼。
- 寄件地址是 `@gmail.com`。要換成 no-reply@產品網域，得另外買網域並改用交易信服務（ADR-0031）。

### 用 Flower 看工作

Flower 跟著其他服務一直開著，用瀏覽器開 `https://<網域>/flower`，輸入 `.env` 的 `FLOWER_BASIC_AUTH`（格式「帳號:密碼」）登入。

- 第一次部署前要在 VM 的 `.env` 填好 `FLOWER_BASIC_AUTH`；沒填 Flower 會拒絕啟動，`/flower` 回 502，網站其他功能不受影響。
- 產生密碼：

```bash
openssl rand -base64 18
```

- 改了帳號密碼要重建 Flower 才會讀到新值：

```bash
IMAGE_TAG=$(git rev-parse HEAD) docker compose -f compose.prod.yaml up -d flower
```

- Flower 能取消與終止工作：帳號密碼只給需要的人，懷疑外洩就換掉。
- Flower 只記得它這次啟動之後的工作，重啟後之前的紀錄會清空。

### 排查

先看狀態與 log：

```bash
IMAGE_TAG=$(git rev-parse HEAD) docker compose -f compose.prod.yaml ps
```

```bash
IMAGE_TAG=$(git rev-parse HEAD) docker compose -f compose.prod.yaml logs --tail=200 worker
```

| 狀況 | 怎麼看出來 | 處理 |
| --- | --- | --- |
| worker 卡住（還在跑但不做事） | `ps` 顯示 `unhealthy`；Flower 看到工作堆積；log 停在某個時間點 | `restart worker` |
| 改了 `.env` 沒生效 | 新的 SMTP 設定沒用到 | 用上面的 `up -d worker beat` 重新建立，不要用 `restart` |
| 設定錯誤（例如 `REDIS_URL`） | 容器一直重啟又馬上結束 | 修正 `.env`，再 `up -d` |
| 寄信一直失敗 | log 反覆出現 `Retry in` 或 SMTP 錯誤（例如 `535 Username and Password not accepted`） | 檢查 `SMTP_USERNAME`、應用程式密碼與 `MAIL_FROM`；應用程式密碼被刪除或改了 Google 密碼都會失效，要重建一組；重啟沒有用 |
| Postgres 或 Redis 停了 | log 出現連線錯誤 | 先處理 db 或 redis，worker 會自己重新連上 |

寄信失敗重試 5 次（10、20、40、80、160 秒）都失敗也不會漏寄：計數沒加，下一次掃描會再派發。不需要手動補寄。
