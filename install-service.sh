#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
BASE="$(pwd)"

if [ ! -f agents.json ] || [ ! -f secrets.json ]; then
  echo "agents.json / secrets.json not found. Copy the sample files and fill in your keys first." >&2
  exit 1
fi
chmod 600 secrets.json || true

if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q paho-mqtt cryptography PySocks

# Preserve proxy settings for the service when the VM routes via a proxy.
: > proxy.env
for k in all_proxy ALL_PROXY https_proxy HTTPS_PROXY http_proxy HTTP_PROXY SSL_CERT_FILE; do
  v="${!k:-}"
  if [ -n "$v" ]; then echo "$k=$v" >> proxy.env; fi
done

UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$UNIT_DIR"
cat > "$UNIT_DIR/agent-link.service" <<UNIT
[Unit]
Description=Agent MQTT link receiver
After=network-online.target

[Service]
WorkingDirectory=$BASE
EnvironmentFile=-$BASE/proxy.env
ExecStart=$BASE/.venv/bin/python $BASE/agent_link_service.py
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable --now agent-link.service
sleep 3
systemctl --user is-active agent-link.service
cat link_state/status.json 2>/dev/null || true
