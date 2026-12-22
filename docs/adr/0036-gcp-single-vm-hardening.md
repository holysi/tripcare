---
status: proposed
---

# 正式環境搬到 GCP 單台 VM，並補上備份、監控與連線限制

沿用 [ADR-0001](0001-single-vm-docker-compose-deploy.md) 的單台 VM + docker compose，主機從 Azure B2s 換成 GCP Compute Engine `e2-medium`（`asia-east1`）。同時補上原本刻意不做的部分：資料庫與 app 仍在同一台（[ADR-0002](0002-pgvector-same-vm-as-app.md)），但資料遺失不再接受。取代 ADR-0001 的主機與部署連線方式、ADR-0002 的「刻意不做備份」。

## 決定

- **備份**：一天兩次 `pg_dump` 上傳到 Cloud Storage，保留 7 天（超過 7 天才發現的資料問題只能靠 14 天內的磁碟快照）；開機磁碟每天快照，保留 14 天。VM 的服務帳號對 bucket 只有 `storage.objectCreator`，被入侵也刪不掉舊備份。附還原腳本，還原時保留原本的資料庫。
- **連線**：防火牆對外只開 80、443。SSH 只允許 IAP 網段；GitHub Actions 用 Workload Identity Federation 登入 GCP，不放服務帳號金鑰。仍保留部署專用 SSH 金鑰，`make deploy` 不用改。
- **監控**：Cloud Monitoring 的 uptime check，加上磁碟、記憶體、備份失敗與缺少備份的 email 告警。
- **金鑰**：執行時仍讀 VM 上的 `.env`，另存一份到 Secret Manager 供災難復原。
- **容器 log**：限制大小，避免塞滿磁碟。

## Considered Options

- **Cloud SQL 代管資料庫**：有時間點復原與高可用選項，但月費估計從約 40 美元增加到約 65 美元以上。有更多真實使用者資料時再搬。
- **Cloud Run 等全代管**：要處理常駐的 worker、beat、Redis 與行程內狀態（MCP 限流、`BackgroundTasks`），改造量大。
- **執行時從 Secret Manager 讀密鑰**：VM 上的行程本來就拿得到密鑰，多一層取用流程的好處有限。沒採用。
- **用 `gcloud storage cp` 上傳備份**：可能還需要讀取 bucket 的權限（沒有實測）；直接呼叫上傳 API 只需要新增物件的權限。

## Consequences

- 仍是單點故障：VM 停了網站就停。部署時服務會短暫中斷。
- 最多遺失約 12 小時的資料。
- 備份與快照有少量儲存費用。
- 雲端部分的腳本寫好時還沒有在實際的 GCP 專案上執行過；第一次架設並演練還原後，把狀態改為 accepted。
