#!/usr/bin/env bash
# 把 VM 上的 .env 存一個新版本到 Secret Manager（在管理者自己的電腦執行；ADR-0036）。
# 首次填好 .env 之後、以及每次修改之後執行。只是備份：正式環境執行時仍讀 VM 上的 .env。
# TOKEN_ENCRYPTION_KEY 遺失的話，資料庫備份裡的 Google 授權解不開，所有人要重新授權。
set -euo pipefail

: "${GCP_PROJECT:?請設定 GCP_PROJECT}"
ZONE=${ZONE:-asia-east1-a}
VM=${VM:-tripcare}
SECRET=${SECRET:-tripcare-env}
ENV_PATH=${ENV_PATH:-/home/deploy/tripcare/.env}

content=$(gcloud compute ssh "$VM" --project "$GCP_PROJECT" --zone "$ZONE" --tunnel-through-iap \
  --command "sudo cat $ENV_PATH")
# 沒有這幾個必填值就不存：避免把空的或填一半的檔案存成最新版本。內容不印出來
for key in POSTGRES_PASSWORD SESSION_SECRET TOKEN_ENCRYPTION_KEY; do
  grep -qE "^$key=.+" <<<"$content" ||
    { echo "VM 上的 .env 缺少 $key，沒有儲存" >&2; exit 1; }
done

printf '%s\n' "$content" |
  gcloud secrets versions add "$SECRET" --project "$GCP_PROJECT" --data-file=-
echo "已存到 Secret Manager 的 $SECRET"
