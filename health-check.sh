#!/usr/bin/env bash
set -u
cd "$(dirname "$0")"

# Run every 60 seconds (hook or systemd timer). Exit 0 = healthy.
# On failure, reinstall/restart the service; notify the user only if it stays down.
HEARTBEAT_MAX_AGE_SECS="${HEARTBEAT_MAX_AGE_SECS:-180}"

healthy=1
systemctl --user is-active --quiet agent-link.service || healthy=0

if [ "$healthy" = 1 ]; then
  .venv/bin/python - <<'PY' || healthy=0
import json, os, sys
from datetime import datetime, timezone, timedelta
try:
    st = json.load(open("link_state/status.json", encoding="utf-8"))
    hb = datetime.fromisoformat(st["heartbeat"])
    age = (datetime.now(timezone(timedelta(hours=8))) - hb).total_seconds()
    sys.exit(0 if st.get("connected") and age <= int(os.environ.get("HEARTBEAT_MAX_AGE_SECS", "180")) else 1)
except Exception:
    sys.exit(1)
PY
fi

if [ "$healthy" = 1 ]; then
  exit 0
fi

echo "agent-link unhealthy; reinstalling/restarting" >&2
./install-service.sh || systemctl --user restart agent-link.service || true
sleep 5
systemctl --user is-active --quiet agent-link.service && exit 0
echo "agent-link still down after restart" >&2
exit 1
