#!/usr/bin/env bash
# Start the local serverless platform, run the narrated old-vs-new client,
# then clean up ONLY the exact gateway PID we started (the gateway kills
# its own instance children on SIGTERM).
set -euo pipefail
cd "$(dirname "$0")"

command -v uv >/dev/null || { echo "this demo needs uv: https://docs.astral.sh/uv/" >&2; exit 1; }
# Read the dependency list from pyproject.toml rather than restating it here,
# so the two cannot drift.
# `uv venv` honours requires-python from pyproject.toml (>=3.11).
[ -d .venv ] || { uv venv -q && uv pip install -q -r pyproject.toml; }

# Refuse to start if :9000 is taken — usually a gateway left over from an
# interrupted run. Without this the backgrounded faas.py dies on bind and the
# client narrates a run against the STALE platform, which nothing else catches.
if (exec 3<>/dev/tcp/127.0.0.1/9000) 2>/dev/null; then
  echo "port 9000 is already in use — stop the old gateway first" >&2
  exit 1
fi

.venv/bin/python faas.py &
FAAS_PID=$!
# wait, not just kill: otherwise this script can exit while the gateway is
# still SIGTERMing the instance processes it started.
trap 'kill "$FAAS_PID" 2>/dev/null || true; wait "$FAAS_PID" 2>/dev/null || true' EXIT

# Poll until the gateway is actually LISTENING. `kill -0` only proves the
# process exists, which on a slow machine is true well before it binds :9000.
for _ in $(seq 1 100); do
  (exec 3<>/dev/tcp/127.0.0.1/9000) 2>/dev/null && break
  kill -0 "$FAAS_PID" 2>/dev/null || { echo "gateway died on startup" >&2; exit 1; }
  sleep 0.1
done
(exec 3<>/dev/tcp/127.0.0.1/9000) 2>/dev/null || {
  echo "gateway never bound :9000" >&2; exit 1; }

.venv/bin/python client.py
