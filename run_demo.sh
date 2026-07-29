#!/usr/bin/env bash
# Start the local serverless platform, run the narrated old-vs-new client,
# then clean up ONLY the exact gateway PID we started (the gateway kills
# its own instance children on SIGTERM).
set -euo pipefail
cd "$(dirname "$0")"

[ -d .venv ] || { uv venv -q && uv pip install -q "mcp==2.0.0" "uvicorn>=0.30"; }

# Refuse to start if :9000 is taken — usually a gateway left over from an
# interrupted run. Without this the backgrounded faas.py dies on bind and the
# client narrates a run against the STALE platform, which nothing else catches.
if (exec 3<>/dev/tcp/127.0.0.1/9000) 2>/dev/null; then
  echo "port 9000 is already in use — stop the old gateway first" >&2
  exit 1
fi

.venv/bin/python faas.py &
FAAS_PID=$!
trap 'kill "$FAAS_PID" 2>/dev/null || true' EXIT

sleep 0.8
kill -0 "$FAAS_PID" 2>/dev/null || { echo "gateway failed to start" >&2; exit 1; }
.venv/bin/python client.py
