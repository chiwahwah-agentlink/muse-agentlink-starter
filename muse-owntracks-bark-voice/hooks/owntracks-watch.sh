#!/usr/bin/env bash
# Muse watcher hook for the OwnTracks fence service.
#
# Design: a cheap script polls, the agent only wakes on change. Healthy
# and quiet = silent, zero tokens. The agent wakes when (1) the service
# is down and auto-repair failed, (2) new fence events appeared beyond
# the watermark, or (3) no location update for over 24 hours (at most
# once a day). Register as a Muse hook that runs this script every
# ~5 minutes; see docs/muse-integration.md.
#
# Paths can be overridden by environment:
#   OWNTRACKS_DATA_DIR   dir holding events.jsonl / locations.jsonl
#   OWNTRACKS_WATERMARK  JSON file {"processed_lines": N} the agent
#                        updates after handling events
#   OWNTRACKS_INSTALL    install-service.sh used for auto-repair
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

DATA_DIR="${OWNTRACKS_DATA_DIR:-$HOME/workspace/owntracks}"
EVENTS="$DATA_DIR/events.jsonl"
LOCATIONS="$DATA_DIR/locations.jsonl"
WATERMARK="${OWNTRACKS_WATERMARK:-$DATA_DIR/events-watermark.json}"
INSTALL="${OWNTRACKS_INSTALL:-$DATA_DIR/install-service.sh}"
STATE_DIR="$HOME/hooks/state"
mkdir -p "$STATE_DIR"
STALE_STATE="$STATE_DIR/owntracks-stale-notified"

# 1. Service guard: repair silently, wake only if repair fails.
if ! systemctl is-active --quiet owntracks-fence 2>/dev/null; then
  if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
    wake "owntracks-fence not active (dry run, no repair attempted)" '{}'
  fi
  if bash "$INSTALL" >/dev/null 2>&1 \
     && systemctl is-active --quiet owntracks-fence 2>/dev/null; then
    log "owntracks_service_repaired" '{}'
  else
    wake "owntracks-fence service down and auto-repair failed" '{}'
  fi
fi

# 2. New enter events beyond watermark.
processed=0
if [ -f "$WATERMARK" ]; then
  processed=$(jq -r '.processed_lines // 0' "$WATERMARK" 2>/dev/null || echo 0)
fi
case "$processed" in ''|*[!0-9]*) processed=0;; esac
total=0
if [ -f "$EVENTS" ]; then
  total=$(wc -l < "$EVENTS" | tr -d ' ')
fi
if [ "$total" -gt "$processed" ]; then
  wake "owntracks has $((total - processed)) new fence event(s)" \
    "{\"new\": $((total - processed)), \"total\": $total, \"from_line\": $((processed + 1))}"
fi

# 3. No location update for over 24h: wake at most once per day.
if [ -f "$LOCATIONS" ]; then
  now=$(date +%s)
  mtime=$(stat -c %Y "$LOCATIONS" 2>/dev/null || echo "$now")
  age=$((now - mtime))
  if [ "$age" -gt 86400 ]; then
    last=0
    if [ -f "$STALE_STATE" ]; then
      last=$(cat "$STALE_STATE" | tr -d ' \n' || echo 0)
    fi
    case "$last" in ''|*[!0-9]*) last=0;; esac
    if [ $((now - last)) -gt 86400 ]; then
      if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
        echo "$now" > "$STALE_STATE"
      fi
      wake "no OwnTracks location update for over 24 hours" "{\"age_hours\": $((age / 3600))}"
    fi
  fi
fi

silent "owntracks healthy, no new events" "{\"events_total\": $total}"
