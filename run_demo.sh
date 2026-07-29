#!/usr/bin/env bash
# Start the local serverless platform, run the narrated old-vs-new client,
# then clean up ONLY the exact gateway PID we started (the gateway kills
# its own instance children on SIGTERM).
set -euo pipefail
cd "$(dirname "$0")"

[ -d .venv ] || { uv venv -q && uv pip install -q "mcp==2.0.0" "uvicorn>=0.30"; }

.venv/bin/python faas.py &
FAAS_PID=$!
trap 'kill "$FAAS_PID" 2>/dev/null || true' EXIT

sleep 0.8
.venv/bin/python client.py
