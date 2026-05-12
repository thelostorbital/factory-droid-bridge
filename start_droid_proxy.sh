#!/usr/bin/env bash
# Idempotent launcher for the Droid Responses-API translation proxy.
# Designed to run as a Droid SessionStart hook: returns instantly if the proxy
# is already listening on :18080, otherwise spawns it in the background and
# waits up to ~3s for the port to be ready.

set -u

PORT=18080
SCRIPT="$HOME/.factory/bin/droid_responses_proxy.py"
LOG_DIR="$HOME/.factory/logs"
STDOUT_LOG="$LOG_DIR/droid_responses_proxy.stdout.log"
PYTHON=/usr/bin/python3

mkdir -p "$LOG_DIR"

if /usr/sbin/lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  exit 0
fi

if [ ! -f "$SCRIPT" ]; then
  echo "[droid-proxy] missing $SCRIPT — cannot start proxy" >&2
  exit 1
fi

UPSTREAM="${UPSTREAM:-https://opencode.ai/zen/go/v1/chat/completions}" \
PORT="$PORT" \
PROXY_LOG="$LOG_DIR/droid_responses_proxy.log" \
nohup "$PYTHON" "$SCRIPT" >>"$STDOUT_LOG" 2>&1 </dev/null &
disown

for _ in 1 2 3 4 5 6; do
  if /usr/sbin/lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
    exit 0
  fi
  sleep 0.5
done

echo "[droid-proxy] proxy did not bind :$PORT within 3s — check $STDOUT_LOG" >&2
exit 0
