#!/usr/bin/env bash
# 把備份檔還原到正式環境資料庫（在 VM 的 repo 目錄執行；ADR-0036、docs/deploy.md「還原」）。
# 用法：scripts/restore-db.sh <備份檔.dump>
#
# 做法：先還原到一個新的資料庫，成功了才停掉應用程式服務、把兩個資料庫改名對調。
# 原本的資料庫改名保留，不刪除；還原失敗時原本的資料庫完全沒動到。
set -euo pipefail

[[ $# == 1 && -f $1 ]] || { echo '用法：scripts/restore-db.sh <備份檔.dump>' >&2; exit 1; }
file=$(readlink -f "$1")
cd "$(dirname "$0")/.."
COMPOSE=(docker compose -f compose.prod.yaml)
APP_SERVICES=(backend worker beat flower) # 會連資料庫的服務

"${COMPOSE[@]}" exec -T db pg_restore --list <"$file" >/dev/null ||
  { echo '讀不出這個備份檔（要是 pg_dump -Fc 的格式）' >&2; exit 1; }

# exec -T 會吃掉 stdin：不需要輸入的呼叫一律接 /dev/null，確認用的輸入才不會被讀走
db=$("${COMPOSE[@]}" exec -T db printenv POSTGRES_DB </dev/null)
user=$("${COMPOSE[@]}" exec -T db printenv POSTGRES_USER </dev/null)
stamp=$(date -u +%Y%m%d%H%M%S)
new="${db}_restore_$stamp"
old="${db}_before_$stamp"

psql_admin() { "${COMPOSE[@]}" exec -T db psql -v ON_ERROR_STOP=1 -q -U "$user" -d postgres "$@"; }

echo "要用 $file 取代資料庫「$db」。備份時間點之後的資料不會在還原後的資料庫裡。"
answer=${CONFIRM:-}
[[ -n $answer ]] || read -r -p "輸入資料庫名稱確認：" answer
[[ $answer == "$db" ]] || { echo '名稱不符，取消' >&2; exit 1; }

swapped=
stopped=()
finish() {
  local rc=$?
  # 沒對調成功就刪掉半成品
  if [[ -z $swapped ]]; then
    psql_admin -c "DROP DATABASE IF EXISTS \"$new\" WITH (FORCE)" </dev/null || true
  fi
  # 不管成敗都把停掉的服務開回來
  if ((${#stopped[@]})); then
    "${COMPOSE[@]}" start "${stopped[@]}" || echo "服務沒有開回來：${stopped[*]}" >&2
  fi
  ((rc == 0)) || echo '還原失敗' >&2
}
trap finish EXIT

echo "1/3 還原到暫時的資料庫 $new"
psql_admin -c "CREATE DATABASE \"$new\" TEMPLATE template0" </dev/null
"${COMPOSE[@]}" exec -T db pg_restore --exit-on-error -U "$user" -d "$new" <"$file"

echo '2/3 停掉應用程式服務'
running=$("${COMPOSE[@]}" ps --services --status running)
for s in "${APP_SERVICES[@]}"; do
  if grep -qx "$s" <<<"$running"; then stopped+=("$s"); fi
done
if ((${#stopped[@]})); then "${COMPOSE[@]}" stop "${stopped[@]}"; fi

echo '3/3 對調資料庫'
psql_admin -c "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname = '$db' AND pid <> pg_backend_pid()" </dev/null >/dev/null
# 兩個改名在同一個 transaction：第二個失敗時第一個一起復原
psql_admin --single-transaction <<SQL
ALTER DATABASE "$db" RENAME TO "$old";
ALTER DATABASE "$new" RENAME TO "$db";
SQL
swapped=1

echo "完成。原本的資料庫保留為「$old」，確認沒問題後刪除："
echo "  docker compose -f compose.prod.yaml exec db psql -U $user -d postgres -c 'DROP DATABASE \"$old\"'"
echo '服務開回來後 backend 會套用 migration；用 docker compose -f compose.prod.yaml ps 確認狀態。'
