#!/usr/bin/env bash
# 首次架設正式環境（GCP 單台 VM）的精靈：每一步先顯示指令，確認後才執行。細節見 docs/deploy.md、ADR-0036。
# 在管理者自己的電腦、repo 根目錄執行。某一步已經做過就按 Enter 略過。
#
# 用法：GCP_PROJECT=<專案 ID> DOMAIN=<網域> ./scripts/setup-vm.sh
#
# 流程：
#   1. 啟用 API，建專用網路與防火牆（SSH 只允許經 IAP）、固定 IP
#   2. 建備份 bucket 與服務帳號、VM、磁碟快照排程、放 .env 備份的 secret
#   3. VM 內初次設定（scripts/vm-init.sh）
#   4. 讓 GitHub Actions 免金鑰登入 GCP，取得 production environment 的設定值
#   5. 填 .env、第一次部署、匯入 seed
set -euo pipefail
cd "$(dirname "$0")/.."

: "${GCP_PROJECT:?請設定 GCP_PROJECT（GCP 專案 ID）}"
: "${DOMAIN:?請設定 DOMAIN（指向這台 VM 的網域）}"
REGION=${REGION:-asia-east1}
ZONE=${ZONE:-asia-east1-a}
VM=${VM:-tripcare}                    # VM 名稱，也是開機磁碟名稱
NETWORK=${NETWORK:-tripcare-net}      # 專用網路：不動到專案裡的 default 網路
GITHUB_REPO=${GITHUB_REPO:-holysi/tripcare}
BUCKET=${BACKUP_BUCKET:-$GCP_PROJECT-tripcare-backup}
SECRET=tripcare-env
KEY=${KEY:-$HOME/.ssh/tripcare_deploy} # 部署專用 SSH 金鑰（私鑰路徑，公鑰是 .pub）
VM_SA=tripcare-vm@$GCP_PROJECT.iam.gserviceaccount.com
DEPLOY_SA=tripcare-deploy@$GCP_PROJECT.iam.gserviceaccount.com
P=(--project "$GCP_PROJECT")
IAP=(--project "$GCP_PROJECT" --zone "$ZONE" --tunnel-through-iap)

# 顯示指令、等你輸入 y 才執行；其他輸入就略過這一步
run() {
  printf '\n$'; printf ' %q' "$@"; printf '\n'
  read -r -p '執行？[y/N] ' a
  if [[ $a == y ]]; then "$@"; else echo '（略過）'; fi
}
# 印出需要你手動操作的說明，做完按 Enter 繼續
pause() { printf '\n%s\n' "$1"; read -r -p '完成後按 Enter…' _; }
title() { printf '\n=== %s ===\n' "$1"; }

command -v gcloud >/dev/null || { echo '請先安裝 Google Cloud CLI'; exit 1; }
[[ -n $(gcloud auth list --filter=status:ACTIVE --format='value(account)') ]] || run gcloud auth login

title '1. API、網路、固定 IP'
run gcloud services enable "${P[@]}" compute.googleapis.com iap.googleapis.com \
  iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com \
  secretmanager.googleapis.com storage.googleapis.com logging.googleapis.com monitoring.googleapis.com
run gcloud compute networks create "$NETWORK" "${P[@]}" --subnet-mode=auto
run gcloud compute firewall-rules create tripcare-allow-web "${P[@]}" --network="$NETWORK" \
  --allow=tcp:80,tcp:443 --source-ranges=0.0.0.0/0 --target-tags=tripcare
# 35.235.240.0/20 是 IAP TCP 轉送的來源網段：22 不對整個網際網路開放
run gcloud compute firewall-rules create tripcare-allow-iap-ssh "${P[@]}" --network="$NETWORK" \
  --allow=tcp:22 --source-ranges=35.235.240.0/20 --target-tags=tripcare
run gcloud compute addresses create "$VM-ip" "${P[@]}" --region="$REGION"

title '2. 備份 bucket、服務帳號、VM、快照、secret'
run gcloud iam service-accounts create tripcare-vm "${P[@]}" --display-name='Tripcare VM'
for role in roles/logging.logWriter roles/monitoring.metricWriter; do
  run gcloud projects add-iam-policy-binding "$GCP_PROJECT" \
    --member="serviceAccount:$VM_SA" --role="$role" --condition=None
done
run gcloud storage buckets create "gs://$BUCKET" "${P[@]}" --location="$REGION" \
  --uniform-bucket-level-access --public-access-prevention
lifecycle=$(mktemp)
trap 'rm -f "$lifecycle"' EXIT
echo '{"rule":[{"action":{"type":"Delete"},"condition":{"age":30}}]}' >"$lifecycle"
echo '備份保留 30 天'
run gcloud storage buckets update "gs://$BUCKET" "${P[@]}" --lifecycle-file="$lifecycle"
# objectCreator 只能新增：VM 被入侵也讀不到、刪不掉、蓋不掉既有備份
run gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:$VM_SA" --role=roles/storage.objectCreator
# scopes 要用 cloud-platform（預設範圍對 Cloud Storage 是唯讀），實際權限由上面的 IAM 角色限制
run gcloud compute instances create "$VM" "${P[@]}" --zone="$ZONE" --machine-type=e2-medium \
  --image-family=ubuntu-2404-lts-amd64 --image-project=ubuntu-os-cloud \
  --boot-disk-size=30GB --boot-disk-type=pd-balanced \
  --network="$NETWORK" --address="$VM-ip" --tags=tripcare \
  --service-account="$VM_SA" --scopes=cloud-platform \
  --metadata=enable-oslogin=FALSE --shielded-secure-boot --deletion-protection
run gcloud compute resource-policies create snapshot-schedule tripcare-daily "${P[@]}" \
  --region="$REGION" --daily-schedule --start-time=18:00 --max-retention-days=14 \
  --on-source-disk-delete=keep-auto-snapshots
run gcloud compute disks add-resource-policies "$VM" "${P[@]}" --zone="$ZONE" \
  --resource-policies=tripcare-daily
run gcloud secrets create "$SECRET" "${P[@]}" --replication-policy=automatic

IP=$(gcloud compute addresses describe "$VM-ip" "${P[@]}" --region="$REGION" --format='value(address)')
pause "到網域的 DNS 設定新增 A 紀錄：$DOMAIN → $IP（Caddy 申請憑證前要生效）"

title '3. VM 內初次設定'
echo 'VM 會 clone GitHub 上的 main：含備份腳本的版本要先合併。'
[[ -f $KEY ]] || run ssh-keygen -t ed25519 -N '' -C tripcare-deploy -f "$KEY"
run gcloud compute scp scripts/vm-init.sh "$VM:/tmp/vm-init.sh" "${IAP[@]}"
remote=$(printf 'sudo DEPLOY_PUBKEY=%q BACKUP_BUCKET=%q REPO_URL=%q bash /tmp/vm-init.sh' \
  "$(cat "$KEY.pub")" "$BUCKET" "https://github.com/$GITHUB_REPO.git")
run gcloud compute ssh "$VM" "${IAP[@]}" --command "$remote"

title '4. GitHub Actions 部署身分（不產生服務帳號金鑰）'
run gcloud iam service-accounts create tripcare-deploy "${P[@]}" --display-name='Tripcare GitHub deploy'
run gcloud iam workload-identity-pools create github "${P[@]}" --location=global
# 只接受這個 repo、production environment 的工作
run gcloud iam workload-identity-pools providers create-oidc github-actions "${P[@]}" \
  --location=global --workload-identity-pool=github \
  --issuer-uri=https://token.actions.githubusercontent.com \
  --attribute-mapping=google.subject=assertion.sub,attribute.repository=assertion.repository \
  --attribute-condition="assertion.repository=='$GITHUB_REPO' && assertion.environment=='production'"
NUMBER=$(gcloud projects describe "$GCP_PROJECT" --format='value(projectNumber)')
POOL=projects/$NUMBER/locations/global/workloadIdentityPools/github
run gcloud iam service-accounts add-iam-policy-binding "$DEPLOY_SA" "${P[@]}" \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/$POOL/attribute.repository/$GITHUB_REPO"
run gcloud projects add-iam-policy-binding "$GCP_PROJECT" \
  --member="serviceAccount:$DEPLOY_SA" --role=roles/iap.tunnelResourceAccessor --condition=None
run gcloud compute instances add-iam-policy-binding "$VM" "${P[@]}" --zone="$ZONE" \
  --member="serviceAccount:$DEPLOY_SA" --role=roles/compute.viewer

# host key 從已驗證身分的 IAP 連線讀出來，CI 用它確認連到的是這台機器
HOSTKEY=$(gcloud compute ssh "$VM" "${IAP[@]}" --command 'cat /etc/ssh/ssh_host_ed25519_key.pub')
cat <<EOF

到 GitHub → $GITHUB_REPO → Settings → Environments 建立 production（deployment 只允許 main 與 v*）。

Environment variables：
  GCP_PROJECT      $GCP_PROJECT
  GCP_ZONE         $ZONE
  GCP_VM           $VM
  GCP_WIF_PROVIDER $POOL/providers/github-actions
  GCP_DEPLOY_SA    $DEPLOY_SA
  DOMAIN           $DOMAIN

Environment secrets：
  DEPLOY_SSH_KEY      私鑰 $KEY 的整份內容（這裡不印出）
  DEPLOY_KNOWN_HOSTS  tripcare-vm $(awk '{print $1, $2}' <<<"$HOSTKEY")
EOF
pause 'GitHub 設定完成了嗎？'

title '5. .env、第一次部署、seed'
pause "編輯 VM 上的 .env（DOMAIN=$DOMAIN、PUBLIC_BASE_URL=https://$DOMAIN 等必填設定）：
  gcloud compute ssh $VM --project $GCP_PROJECT --zone $ZONE --tunnel-through-iap
  sudo nano /home/deploy/tripcare/.env"
run env GCP_PROJECT="$GCP_PROJECT" ZONE="$ZONE" VM="$VM" SECRET="$SECRET" scripts/backup-env.sh
pause "到 Google Cloud Console 的 OAuth 用戶端登記：https://$DOMAIN/api/v1/auth/google/callback"
pause '到 GitHub Actions 手動執行 Deploy（main）。第一次可能因 GHCR package 為 private 而部署失敗。'
pause '把 GHCR 的 tripcare-backend 與 tripcare-caddy 兩個 package 改成 public（Package settings → Change visibility），再重跑 Deploy。'
# shellcheck disable=SC2016 # $(git rev-parse HEAD) 要在 VM 上展開
run gcloud compute ssh "$VM" "${IAP[@]}" --command \
  'sudo -u deploy -H bash -c '\''cd ~/tripcare && IMAGE_TAG=$(git rev-parse HEAD) docker compose -f compose.prod.yaml exec -T backend python -m app.seed load'\'''
echo '先跑第一次備份（成功後 bucket 裡會有檔案）：'
run gcloud compute ssh "$VM" "${IAP[@]}" --command 'sudo systemctl start tripcare-backup && sudo journalctl -u tripcare-backup -n 5 --no-pager'
echo
echo "完成：https://$DOMAIN"
echo "最後設定監控告警：GCP_PROJECT=$GCP_PROJECT DOMAIN=$DOMAIN ALERT_EMAIL=<收告警的信箱> ./scripts/setup-monitoring.sh"
echo 'embedding model 名稱和 seed 檔不同時，seed 指令加 --as-model <名稱>，或改跑 python -m app.ingest.reembed（docs/deploy.md）'
