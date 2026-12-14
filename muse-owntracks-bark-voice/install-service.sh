#!/bin/bash
# Install/refresh the OwnTracks fence service.
#
# Data (config.json, fences.json, state, logs, venv) lives in
# $OWNTRACKS_DATA_DIR (default ~/workspace/owntracks on Muse, so the
# agent can read events and edit fences there); code lives in this repo.
# Re-running this script is the recovery path after a VM replacement:
# it rebuilds the venv, re-renders the unit and restarts the service.
set -eu
REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
DATA_DIR="${OWNTRACKS_DATA_DIR:-$HOME/workspace/owntracks}"
mkdir -p "$DATA_DIR"

if [ ! -x "$DATA_DIR/.venv/bin/python" ]; then
  python3 -m venv "$DATA_DIR/.venv"
fi
"$DATA_DIR/.venv/bin/pip" install -q -r "$REPO_DIR/requirements.txt"

# Muse VM egress goes through an HTTP CONNECT proxy; capture it for
# systemd (which does not inherit the shell env). proxy.env may contain
# proxy credentials: keep it chmod 600 and never commit it.
if [ -n "${all_proxy:-}" ]; then
  DATA_DIR="$DATA_DIR" python3 - <<'PY'
import os
from urllib.parse import urlparse
p = urlparse(os.environ["all_proxy"])
plain = f"http://{p.hostname}:{p.port}"
lines = [f"all_proxy={os.environ['all_proxy']}", f"https_proxy={plain}",
         f"HTTPS_PROXY={plain}", f"http_proxy={plain}", f"HTTP_PROXY={plain}",
         f"SSL_CERT_FILE={os.environ.get('SSL_CERT_FILE','')}"]
path = os.path.join(os.environ["DATA_DIR"], "proxy.env")
open(path, "w").write("\n".join(lines) + "\n")
os.chmod(path, 0o600)
PY
fi

sed -e "s|__DATA_DIR__|$DATA_DIR|g" -e "s|__REPO_DIR__|$REPO_DIR|g" \
  "$REPO_DIR/systemd/owntracks-fence.service" > /etc/systemd/system/owntracks-fence.service
systemctl daemon-reload
systemctl enable owntracks-fence.service
systemctl restart owntracks-fence.service
systemctl is-active owntracks-fence.service
