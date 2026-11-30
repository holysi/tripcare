#!/usr/bin/env bash
# 設定正式環境的監控告警（第一次部署、第一次備份成功之後執行一次；ADR-0036）。
# 每一步先顯示指令、確認後才執行。重跑會建出重複的資源，已經建過的步驟按 Enter 略過。
#
# 用法：GCP_PROJECT=<專案 ID> DOMAIN=<網域> ALERT_EMAIL=<信箱> ./scripts/setup-monitoring.sh
#
# 告警：網站健康檢查失敗、磁碟超過 80%、記憶體超過 90%、備份失敗、23 小時沒有成功的備份
set -euo pipefail

: "${GCP_PROJECT:?請設定 GCP_PROJECT}"
: "${DOMAIN:?請設定 DOMAIN}"
: "${ALERT_EMAIL:?請設定 ALERT_EMAIL}"
P=(--project "$GCP_PROJECT")
CHANNEL_NAME='Tripcare alerts'
CHECK_NAME=tripcare-health
METRIC=tripcare_backup_success
BACKUP_LOG="logName=\"projects/$GCP_PROJECT/logs/tripcare-backup\""

# 確認的回答固定從 fd 3（腳本原本的 stdin）讀：policy 函式的 stdin 是 heredoc
exec 3<&0
run() {
  printf '\n$'; printf ' %q' "$@"; printf '\n'
  read -r -p '執行？[y/N] ' a <&3
  if [[ $a == y ]]; then "$@"; else echo '（略過）'; fi
}

command -v gcloud >/dev/null || { echo '請先安裝 Google Cloud CLI'; exit 1; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

run gcloud beta monitoring channels create "${P[@]}" --display-name="$CHANNEL_NAME" \
  --type=email --channel-labels="email_address=$ALERT_EMAIL"
channel=$(gcloud beta monitoring channels list "${P[@]}" \
  --filter="displayName=\"$CHANNEL_NAME\"" --format='value(name)' | head -n 1)
[[ -n $channel ]] || { echo '找不到通知管道，先建立它再重跑' >&2; exit 1; }

run gcloud monitoring uptime create "$CHECK_NAME" "${P[@]}" \
  --resource-type=uptime-url --resource-labels="host=$DOMAIN,project_id=$GCP_PROJECT" \
  --protocol=https --path=/api/v1/health --period=5 --timeout=10
check=$(gcloud monitoring uptime list-configs "${P[@]}" \
  --filter="displayName=\"$CHECK_NAME\"" --format='value(name)' | head -n 1)
check=${check##*/}
[[ -n $check ]] || { echo '找不到 uptime check，先建立它再重跑' >&2; exit 1; }

run gcloud logging metrics create "$METRIC" "${P[@]}" \
  --description='資料庫備份成功次數' --log-filter="$BACKUP_LOG AND severity=\"INFO\""

# 建一條告警規則：$1 檔名、stdin 是 policy JSON
policy() {
  cat >"$tmp/$1.json"
  run gcloud monitoring policies create "${P[@]}" \
    --policy-from-file="$tmp/$1.json" --notification-channels="$channel"
}

policy uptime <<EOF
{
  "displayName": "Tripcare 網站健康檢查失敗",
  "combiner": "OR",
  "conditions": [{
    "displayName": "多個地點連不到 /api/v1/health",
    "conditionThreshold": {
      "filter": "metric.type=\"monitoring.googleapis.com/uptime_check/check_passed\" AND resource.type=\"uptime_url\" AND metric.label.check_id=\"$check\"",
      "aggregations": [{
        "alignmentPeriod": "1200s",
        "perSeriesAligner": "ALIGN_NEXT_OLDER",
        "crossSeriesReducer": "REDUCE_COUNT_FALSE",
        "groupByFields": ["resource.label.host"]
      }],
      "comparison": "COMPARISON_GT",
      "thresholdValue": 1,
      "duration": "300s"
    }
  }]
}
EOF

# 只看真正的磁碟：Ubuntu 的 snap loop 裝置固定是 100%
policy disk <<EOF
{
  "displayName": "Tripcare 磁碟超過 80%",
  "combiner": "OR",
  "conditions": [{
    "displayName": "disk percent_used > 80",
    "conditionThreshold": {
      "filter": "metric.type=\"agent.googleapis.com/disk/percent_used\" AND resource.type=\"gce_instance\" AND metric.label.state=\"used\" AND metric.label.device=monitoring.regex.full_match(\"/dev/(root|sd.*|nvme.*)\")",
      "aggregations": [{"alignmentPeriod": "300s", "perSeriesAligner": "ALIGN_MEAN"}],
      "comparison": "COMPARISON_GT",
      "thresholdValue": 80,
      "duration": "300s"
    }
  }]
}
EOF

policy memory <<EOF
{
  "displayName": "Tripcare 記憶體超過 90%",
  "combiner": "OR",
  "conditions": [{
    "displayName": "memory percent_used > 90",
    "conditionThreshold": {
      "filter": "metric.type=\"agent.googleapis.com/memory/percent_used\" AND resource.type=\"gce_instance\" AND metric.label.state=\"used\"",
      "aggregations": [{"alignmentPeriod": "300s", "perSeriesAligner": "ALIGN_MEAN"}],
      "comparison": "COMPARISON_GT",
      "thresholdValue": 90,
      "duration": "600s"
    }
  }]
}
EOF

policy backup-failed <<EOF
{
  "displayName": "Tripcare 資料庫備份失敗",
  "combiner": "OR",
  "conditions": [{
    "displayName": "tripcare-backup 出現 ERROR",
    "conditionMatchedLog": {
      "filter": "logName=\"projects/$GCP_PROJECT/logs/tripcare-backup\" AND severity=\"ERROR\""
    }
  }],
  "alertStrategy": {"notificationRateLimit": {"period": "3600s"}}
}
EOF

# 排程沒跑、VM 關機等「連失敗紀錄都沒有」的狀況。缺資料告警的上限是 23.5 小時；備份一天兩次
echo '新的 log metric 要幾分鐘才查得到；下一步報找不到 metric 時，稍後重跑。'
policy backup-absent <<EOF
{
  "displayName": "Tripcare 23 小時沒有成功的資料庫備份",
  "combiner": "OR",
  "conditions": [{
    "displayName": "沒有備份成功紀錄",
    "conditionAbsent": {
      "filter": "metric.type=\"logging.googleapis.com/user/$METRIC\" AND resource.type=\"global\"",
      "aggregations": [{"alignmentPeriod": "3600s", "perSeriesAligner": "ALIGN_SUM"}],
      "duration": "82800s"
    }
  }]
}
EOF

echo
echo '完成。確認信箱收得到通知：到 Monitoring → Alerting 查看；缺資料告警要在有過一次成功紀錄後才會生效。'
