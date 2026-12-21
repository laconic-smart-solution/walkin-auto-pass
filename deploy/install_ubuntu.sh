#!/usr/bin/env bash
# Install or update PMS Walk-in Auto Pass as a systemd service on Ubuntu 22.04 / 24.04.
#
# Run from a checkout of this repository:
#   sudo bash deploy/install_ubuntu.sh [LAN_SUBNET] [SENSEFACE_IP]
#   e.g. sudo bash deploy/install_ubuntu.sh 192.168.23.0/24 192.168.23.121
#
# Safe to run again for updates: code is replaced, data files (config.json, day_passes.json,
# adms_queue.json, unlock_log.json, alerts/) in /opt/pms-walkin are kept.
set -euo pipefail

LAN_SUBNET="${1:-192.168.23.0/24}"
SENSEFACE_IP="${2:-192.168.23.121}"
APP_DIR=/opt/pms-walkin
APP_USER=pms
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo: sudo bash deploy/install_ubuntu.sh" >&2
  exit 1
fi

echo "==> Installing system packages"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip >/dev/null
python3 -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10+ required"'

echo "==> Creating service user '$APP_USER'"
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
fi

echo "==> Copying application code to $APP_DIR"
install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$APP_DIR"
for f in app.py adms_manager.py alerts.py cctv_watcher.py senseface_client.py sip_listener.py \
         requirements.txt config.example.json; do
  install -m 640 -o "$APP_USER" -g "$APP_USER" "$SRC_DIR/$f" "$APP_DIR/$f"
done

if [[ ! -f "$APP_DIR/config.json" ]]; then
  install -m 600 -o "$APP_USER" -g "$APP_USER" "$SRC_DIR/config.example.json" "$APP_DIR/config.json"
  echo "    !! Created $APP_DIR/config.json from config.example.json."
  echo "    !! Copy your real config.json (and day_passes.json etc.) from the old PC, then:"
  echo "    !!   sudo systemctl restart pms-walkin"
fi
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 600 "$APP_DIR/config.json"

echo "==> Creating Python virtual environment"
sudo -u "$APP_USER" python3 -m venv "$APP_DIR/.venv"
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install -q --upgrade pip
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

echo "==> Installing systemd service"
install -m 644 "$SRC_DIR/deploy/pms-walkin.service" /etc/systemd/system/pms-walkin.service
systemctl daemon-reload
systemctl enable pms-walkin >/dev/null
systemctl restart pms-walkin

if command -v ufw >/dev/null 2>&1; then
  echo "==> Firewall (ufw): dashboard/ADMS 8095 from $LAN_SUBNET, SIP 5060/udp from $SENSEFACE_IP"
  ufw allow from "$LAN_SUBNET" to any port 8095 proto tcp comment 'PMS dashboard + ADMS' >/dev/null
  ufw allow from "$SENSEFACE_IP" to any port 5060 proto udp comment 'PMS SIP doorbell' >/dev/null
  ufw status | grep -q "Status: active" || echo "    (ufw is installed but not active; rules are added for when you enable it)"
fi

echo "==> Clock: the app syncs the SenseFace clock to this server, so keep NTP on"
timedatectl set-ntp true || true

sleep 3
echo
systemctl --no-pager --lines=0 status pms-walkin | head -5 || true
IP="$(hostname -I | awk '{print $1}')"
echo
echo "Done. Dashboard: http://$IP:8095  (log in with security.admin_token from $APP_DIR/config.json)"
echo "Logs:           journalctl -u pms-walkin -f"
echo "Set the SenseFace ADMS server address and SIP target to $IP."
