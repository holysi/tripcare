#!/usr/bin/env bash
# VM 內的初次設定（由 scripts/setup-vm.sh 複製到 VM 上用 sudo 執行；重跑不會弄壞既有設定）。
# 需要的環境變數：
#   DEPLOY_PUBKEY   部署用 SSH 公鑰（GitHub Actions 用對應的私鑰登入 deploy 帳號）
#   BACKUP_BUCKET   資料庫備份的 bucket 名稱
set -euo pipefail

main() {
  [[ $EUID == 0 ]] || { echo '要用 sudo 執行' >&2; exit 1; }
  : "${DEPLOY_PUBKEY:?}" "${BACKUP_BUCKET:?}"
  local repo_url=${REPO_URL:-https://github.com/holysi/tripcare.git}
  local home=/home/deploy
  local dir=$home/tripcare

  # 4 GB 記憶體跑 7 個容器，加 swap 避免尖峰時行程被直接砍掉
  if [[ ! -f /swapfile ]]; then
    fallocate -l "${SWAP_SIZE:-2G}" /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
  fi
  swapon --show=NAME --noheadings | grep -qx /swapfile || swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab

  command -v docker >/dev/null || curl -fsSL https://get.docker.com | sh

  # 部署帳號：在 docker 群組（等同 root 權限），私鑰只放在 GitHub 的 production environment
  id deploy >/dev/null 2>&1 || useradd --create-home --shell /bin/bash deploy
  usermod -aG docker deploy
  install -d -m 700 -o deploy -g deploy "$home/.ssh"
  touch "$home/.ssh/authorized_keys"
  grep -qxF "$DEPLOY_PUBKEY" "$home/.ssh/authorized_keys" ||
    printf '%s\n' "$DEPLOY_PUBKEY" >>"$home/.ssh/authorized_keys"
  chown deploy:deploy "$home/.ssh/authorized_keys"
  chmod 600 "$home/.ssh/authorized_keys"

  # compose.prod.yaml、docker/db/init 與備份腳本都從這份 clone 讀；之後的版本由 make deploy 切換
  [[ -d $dir/.git ]] || sudo -u deploy git clone "$repo_url" "$dir"
  if [[ ! -f $dir/.env ]]; then
    install -m 600 -o deploy -g deploy "$dir/.env.prod.example" "$dir/.env"
  fi
  chmod 600 "$dir/.env"

  [[ -f $dir/scripts/systemd/tripcare-backup.timer ]] ||
    { echo "$dir 沒有備份腳本：確認含備份腳本的版本已合併到 main，在 VM 上 git pull 後重跑" >&2; exit 1; }
  printf 'BACKUP_BUCKET=%s\n' "$BACKUP_BUCKET" >/etc/tripcare-backup.env
  install -m 644 "$dir"/scripts/systemd/tripcare-backup.{service,timer} /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now tripcare-backup.timer

  # Ops Agent：磁碟與記憶體用量要靠它回報，監控告警才有資料
  if ! systemctl list-unit-files 'google-cloud-ops-agent.service' | grep -q google-cloud-ops-agent; then
    local tmp
    tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/add-repo.sh" https://dl.google.com/cloudagents/add-google-cloud-ops-agent-repo.sh
    bash "$tmp/add-repo.sh" --also-install
    rm -rf "$tmp"
  fi

  echo 'VM 初次設定完成'
}

main "$@"
