#!/usr/bin/env bash
# Start a cloudflared quick tunnel to the front door and print its https URL.
# Runs separately from the harness, so restarting the harness keeps the same URL.
# The URL changes only if this tunnel process stops: keep it running for a whole Sim Hours run.
set -euo pipefail
PORT="${PORT:-8080}"
LOG="${TUNNEL_LOG:-var/tunnel.log}"
mkdir -p "$(dirname "$LOG")"
if pgrep -x cloudflared >/dev/null; then
  echo "cloudflared is already running; URL: $(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' "$LOG" | tail -1)"
  exit 0
fi
nohup cloudflared tunnel --no-autoupdate --url "http://localhost:${PORT}" >"$LOG" 2>&1 &
for _ in $(seq 1 30); do
  URL=$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' "$LOG" | head -1 || true)
  [ -n "$URL" ] && break
  sleep 2
done
[ -z "${URL:-}" ] && { echo "no URL yet; see $LOG"; exit 1; }
echo "$URL" > var/tunnel.url
echo "Front door: ${URL}/mcp   (health: ${URL}/healthz)"
