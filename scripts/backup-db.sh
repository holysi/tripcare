#!/usr/bin/env bash
# 正式環境資料庫備份（ADR-0036）：pg_dump → 確認檔案讀得出來 → 上傳 Cloud Storage → 寫一筆 log 給監控。
# VM 上由 systemd 的 tripcare-backup.timer 執行；手動跑一次：sudo systemctl start tripcare-backup
# 直接用 VM 服務帳號的權杖呼叫 API：只需要「新增物件」權限，這台 VM 讀不到、改不了、刪不掉既有備份。
set -euo pipefail

cd "$(dirname "$0")/.."

: "${BACKUP_BUCKET:?請設定 BACKUP_BUCKET（bucket 名稱，不含 gs://）}"
# 下面三個網址只有本機測試時才覆寫
METADATA_URL=${METADATA_URL:-http://metadata.google.internal/computeMetadata/v1}
STORAGE_URL=${STORAGE_URL:-https://storage.googleapis.com}
LOGGING_URL=${LOGGING_URL:-https://logging.googleapis.com/v2}
COMPOSE=(docker compose -f compose.prod.yaml)

metadata() { curl -fsS --max-time 10 -H 'Metadata-Flavor: Google' "$METADATA_URL/$1"; }

# 印出 Authorization header，用管線交給 curl -H @-：權杖不出現在指令列（ps 看得到指令列）
auth_header() {
  local token
  token=$(metadata instance/service-accounts/default/token |
    sed -nE 's/.*"access_token" *: *"([^"]+)".*/\1/p')
  [[ -n $token ]] || { echo '拿不到服務帳號的權杖' >&2; return 1; }
  printf 'Authorization: Bearer %s\n' "$token"
}

# 寫到 Cloud Logging 的 tripcare-backup；監控靠它判斷「備份失敗」與「很久沒成功」。
# 訊息只用固定文字，不放引號與資料內容
log_event() {
  local severity=$1 message=$2 project body
  project=$(metadata project/project-id) || return 1
  body=$(printf '{"entries":[{"logName":"projects/%s/logs/tripcare-backup","resource":{"type":"global","labels":{"project_id":"%s"}},"severity":"%s","textPayload":"%s"}]}' \
    "$project" "$project" "$severity" "$message")
  auth_header | curl -fsS --max-time 30 -X POST -H @- -H 'Content-Type: application/json' \
    --data "$body" "$LOGGING_URL/entries:write" >/dev/null
}

umask 077 # 備份檔含個資，暫存檔只有自己讀得到
tmp=$(mktemp -d)
finish() {
  local rc=$?
  rm -rf "$tmp"
  if ((rc != 0)); then
    echo "備份失敗（exit $rc）" >&2
    log_event ERROR "資料庫備份失敗 exit $rc" || echo '失敗紀錄也送不出去' >&2
  fi
}
trap finish EXIT

stamp=$(date -u +%Y%m%dT%H%M%SZ)
name="db/${stamp:0:4}/${stamp:4:2}/tripcare-$stamp.dump"
file=$tmp/db.dump

# shellcheck disable=SC2016 # 變數要在 db 容器內展開
"${COMPOSE[@]}" exec -T db sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' >"$file"
# 讀得出目錄才上傳：擋掉空檔與壞檔
"${COMPOSE[@]}" exec -T db pg_restore --list <"$file" >/dev/null

# ifGenerationMatch=0：同名物件已存在就失敗，不覆蓋
auth_header | curl -fsS --max-time 600 -X POST -H @- -H 'Content-Type: application/octet-stream' \
  -T "$file" \
  "$STORAGE_URL/upload/storage/v1/b/$BACKUP_BUCKET/o?uploadType=media&ifGenerationMatch=0&name=${name//\//%2F}" \
  >/dev/null

echo "備份完成：gs://$BACKUP_BUCKET/$name（$(stat -c %s "$file") bytes）"
log_event INFO "資料庫備份成功" || echo '警告：成功紀錄送不出去，監控可能會誤報' >&2
