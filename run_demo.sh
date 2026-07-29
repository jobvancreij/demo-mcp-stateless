#!/usr/bin/env bash
# Start 3 stateless MCP server instances + a round-robin balancer, run the
# narrated client, then clean up ONLY the exact PIDs we started.
set -euo pipefail
cd "$(dirname "$0")"

rm -f jobs.db
PIDS=()
cleanup() {
  for pid in "${PIDS[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT

for spec in blue:9001 green:9002 red:9003; do
  INSTANCE="${spec%%:*}" PORT="${spec##*:}" python3 server.py &
  PIDS+=($!)
done
python3 balancer.py &
PIDS+=($!)

sleep 0.7   # let everything bind
python3 client.py
