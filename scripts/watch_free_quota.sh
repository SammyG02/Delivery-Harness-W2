#!/usr/bin/env bash
# Log OpenRouter's free-model daily counter every 15 min (GET /api/v1/key: free, read-only, not a model request).
# Usage: scripts/watch_free_quota.sh [until-HH:MM-UTC]   Output: var/free-quota.log
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
UNTIL="${1:-00:15}"
STOP=$(date -u -d "tomorrow $UNTIL" +%s 2>/dev/null)
[ "$(date -u +%H:%M)" \< "$UNTIL" ] && STOP=$(date -u -d "today $UNTIL" +%s)
while [ "$(date -u +%s)" -le "$STOP" ]; do
  q=$(curl -sS --max-time 60 -H "Authorization: Bearer $OPENROUTER_API_KEY" https://openrouter.ai/api/v1/key \
      | jq -c '.data.free_model_daily_requests' 2>/dev/null)
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $q" >> var/free-quota.log
  sleep 900
done
