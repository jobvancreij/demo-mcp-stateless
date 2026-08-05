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
# The test is "can the venv import mcp", not "does .venv exist": an
# interrupted first run leaves the directory behind, and every later run would
# then skip the install and die on ImportError. VIRTUAL_ENV is cleared because
# `uv pip install` prefers it over ./.venv, which would install the deps into
# whatever environment the operator happened to have activated.
# Every module the demo imports directly, not just `mcp`: an interrupted
# install can leave a venv that imports mcp and then dies inside every cold
# start, which surfaces only as "instance i1 died during cold start".
if ! .venv/bin/python -c "import mcp, mcp_types, uvicorn, anyio, pydantic" 2>/dev/null
then
  env -u VIRTUAL_ENV uv venv -q
  env -u VIRTUAL_ENV uv pip install -q -r pyproject.toml
fi

# Refuse to start if a port we need is taken. :9000 is usually a gateway left
# over from an interrupted run — without this check the backgrounded faas.py
# dies on bind and the client narrates a run against the STALE platform. The
# instance ports matter just as much: cold_start refuses to adopt a process it
# does not own, but by then the failure reaches the client as a generic error
# with the real reason only in the gateway's log.
# Asked of faas.py rather than hard-coded, so the two cannot drift: instances
# are allocated from a fixed pool of MAX_FLEET ports above BASE_PORT.
PORTS=$(.venv/bin/python -c "import faas; print(9000, *faas._free_ports)")
for port in $PORTS; do
  if (exec 3<>/dev/tcp/127.0.0.1/"$port") 2>/dev/null; then
    echo "port $port is already in use — stop the leftover process first" >&2
    exit 1
  fi
done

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
