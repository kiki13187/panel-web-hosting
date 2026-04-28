#!/usr/bin/env bash
set -euo pipefail

ACTION="${1:-}"

PANEL_USER="botpanel"
PANEL_GROUP="botpanel"
PANEL_HOME="/opt/bot-panel"
PANEL_PORT="${PANEL_PORT:-8080}"

red() { printf "\033[0;31m%s\033[0m\n" "$*"; }
green() { printf "\033[0;32m%s\033[0m\n" "$*"; }
yellow() { printf "\033[1;33m%s\033[0m\n" "$*"; }

need_root() {
  if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    red "Ce script doit être exécuté en root (ou via sudo)."
    exit 1
  fi
}

detect_os() {
  if [[ -f /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    echo "${ID:-unknown}"
    return
  fi
  echo "unknown"
}

apt_install() {
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y
  apt-get install -y --no-install-recommends "$@"
}

ensure_user() {
  if ! id -u "$PANEL_USER" >/dev/null 2>&1; then
    useradd --system --create-home --home-dir "/home/${PANEL_USER}" --shell /usr/sbin/nologin "$PANEL_USER"
  fi
  groupadd -f "$PANEL_GROUP" >/dev/null 2>&1 || true
  usermod -a -G "$PANEL_GROUP" "$PANEL_USER" || true
}

sync_files() {
  mkdir -p "$PANEL_HOME"
  rsync -a --delete \
    --exclude ".git" \
    --exclude "node_modules" \
    --exclude ".venv" \
    "$(pwd)/app/" "$PANEL_HOME/app/"
  chown -R "$PANEL_USER:$PANEL_GROUP" "$PANEL_HOME"
}

setup_node() {
  if ! command -v node >/dev/null 2>&1; then
    yellow "Node.js non détecté, installation Node.js 20..."
    curl -fsSL https://deb.nodesource.com/setup_20.x | bash -
    apt_install nodejs
  fi
  if ! command -v pm2 >/dev/null 2>&1; then
    npm install -g pm2
  fi
}

setup_python() {
  apt_install python3 python3-venv python3-pip
  sudo -u "$PANEL_USER" python3 -m venv "$PANEL_HOME/.venv"
  sudo -u "$PANEL_USER" "$PANEL_HOME/.venv/bin/pip" install --upgrade pip
  sudo -u "$PANEL_USER" "$PANEL_HOME/.venv/bin/pip" install -r "$PANEL_HOME/app/requirements.txt"
}

write_env() {
  if [[ ! -f "$PANEL_HOME/app/.env" ]]; then
    local secret enc_key admin_pass
    secret="$(openssl rand -hex 32)"
    enc_key="$(openssl rand -hex 32)"
    admin_pass="$(openssl rand -base64 18 | tr -d '=+/')"

    cat >"$PANEL_HOME/app/.env" <<EOF
BOT_PANEL_HOME=${PANEL_HOME}/app
PANEL_PORT=${PANEL_PORT}
PANEL_BIND=0.0.0.0
SECRET_KEY=${secret}
TOKEN_ENC_KEY=${enc_key}
BOT_EXECUTOR=pm2
BOT_DOCKER_IMAGE=python:3.11-slim
CLIENT_BOT_QUOTA=3
ADMIN_USERNAME=admin
ADMIN_PASSWORD=${admin_pass}
EOF
    chown "$PANEL_USER:$PANEL_GROUP" "$PANEL_HOME/app/.env"
    chmod 600 "$PANEL_HOME/app/.env"
    green "Identifiants admin générés:"
    echo "  username: admin"
    echo "  password: ${admin_pass}"
    yellow "Note: changez le mot de passe ensuite."
  fi
}

install_systemd() {
  cat >/etc/systemd/system/bot-panel.service <<EOF
[Unit]
Description=Bot Panel (Flask + Socket.IO)
After=network.target

[Service]
Type=simple
User=${PANEL_USER}
Group=${PANEL_GROUP}
WorkingDirectory=${PANEL_HOME}/app
EnvironmentFile=${PANEL_HOME}/app/.env
Environment=PATH=/usr/local/bin:/usr/bin:/bin
Environment=HOME=/home/${PANEL_USER}
Environment=PM2_HOME=/home/${PANEL_USER}/.pm2
ExecStart=${PANEL_HOME}/.venv/bin/python -m bot_panel
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

  systemctl daemon-reload
  systemctl enable --now bot-panel
}

setup_pm2_startup() {
  # Ensure the PM2 daemon exists for the panel user + survives reboots
  pm2 startup systemd -u "$PANEL_USER" --hp "/home/${PANEL_USER}" >/dev/null
  sudo -u "$PANEL_USER" pm2 save >/dev/null 2>&1 || true
}

open_firewall_hint() {
  yellow "Firewall: autorisez le port TCP ${PANEL_PORT} (ou mettez Nginx en reverse-proxy)."
  yellow "Ex: ufw allow ${PANEL_PORT}/tcp"
}

install_all() {
  need_root

  local os
  os="$(detect_os)"
  case "$os" in
    ubuntu|debian) ;;
    *)
      yellow "OS non détecté comme Debian/Ubuntu (${os}). Tentative quand même."
      ;;
  esac

  apt_install curl ca-certificates gnupg rsync sqlite3 openssl
  ensure_user
  sync_files
  setup_node
  setup_python
  setup_pm2_startup
  write_env
  install_systemd
  open_firewall_hint

  green "OK: Panel démarré."
  green "URL: http://$(hostname -I | awk '{print $1}'):${PANEL_PORT}"
}

case "$ACTION" in
  install) install_all ;;
  *)
    echo "Usage: $0 install"
    exit 1
    ;;
esac
