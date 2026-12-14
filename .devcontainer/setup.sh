#!/usr/bin/env bash
# Week 2 dev container setup. Long timeouts and retries because this PC's internet is slow.
set -euo pipefail
export PIP_DEFAULT_TIMEOUT=120 PIP_RETRIES=10
export UV_HTTP_TIMEOUT=300
python3 -m pip install --user --disable-pip-version-check uv
echo "---- installed versions ----"
node --version
python3 --version
docker --version || true
# cloudflared (tunnel for the front door); retries because the connection is slow
if ! command -v cloudflared >/dev/null; then
  curl -fsSL --retry 5 --retry-delay 5 -o /tmp/cloudflared.deb \
    https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb \
    && sudo dpkg -i /tmp/cloudflared.deb && rm -f /tmp/cloudflared.deb
fi
