#!/usr/bin/env bash
# 一键安装：在 Ubuntu / Debian VPS 上，进入仓库目录后运行  sudo bash setup.sh
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE=ps5-alert
RUN_USER="${SUDO_USER:-$(id -un)}"

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 sudo 运行：sudo bash setup.sh（如果你本来就是 root，直接 bash setup.sh）"
  exit 1
fi

echo "==> 安装 Python"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip >/dev/null

as_user() { if [ "$RUN_USER" = root ]; then "$@"; else runuser -u "$RUN_USER" -- "$@"; fi; }

echo "==> 建虚拟环境并安装依赖"
as_user python3 -m venv "$DIR/.venv"
as_user "$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt"

if [ ! -f "$DIR/.env" ]; then
  echo "==> 生成 .env（从 .env.example 复制）"
  cp "$DIR/.env.example" "$DIR/.env"
fi
chown "$RUN_USER":"$(id -gn "$RUN_USER")" "$DIR/.env"
chmod 600 "$DIR/.env"

echo "==> 安装 systemd 服务（以 $RUN_USER 身份运行）"
cat > /etc/systemd/system/$SERVICE.service <<UNIT
[Unit]
Description=PS5 Pro restock alert (alert only)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$DIR
ExecStart=$DIR/.venv/bin/python -u $DIR/ps5_alert.py
Restart=always
RestartSec=30
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable $SERVICE >/dev/null 2>&1

filled() { grep -Eq "^$1=.+" "$DIR/.env"; }
if filled PUSHOVER_USER && filled PUSHOVER_TOKEN; then
  systemctl restart $SERVICE
  echo "==> 已启动。"
  STARTED=1
else
  STARTED=0
fi

PY="$DIR/.venv/bin/python $DIR/ps5_alert.py"
echo
echo "================ 接下来 ================"
if [ "$STARTED" -eq 0 ]; then
  echo "1. 填 Pushover 两个 key：   nano $DIR/.env"
  echo "2. 测试手机会不会响：       $PY --test-alert"
  echo "3. 查一次页面看结果：       $PY --once"
  echo "4. 启动常驻服务：           sudo systemctl restart $SERVICE"
else
  echo "测试手机会不会响：  $PY --test-alert"
  echo "查一次页面看结果：  $PY --once"
fi
echo
echo "看日志：   journalctl -u $SERVICE -f"
echo "停止：     sudo systemctl stop $SERVICE"
echo "改了 .env：sudo systemctl restart $SERVICE"
