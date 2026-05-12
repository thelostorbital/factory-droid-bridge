#!/usr/bin/env bash
# install.sh — copy the proxy + launcher into ~/.factory/bin/ and stage logs dir.
#
# Run this AFTER cloning the repo, from inside the cloned directory:
#   ./install.sh
#
# If the cloned directory IS ~/.factory/bin/ already, this script will detect
# that and skip the copy step.

set -e

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="$HOME/.factory/bin"
LOG_DIR="$HOME/.factory/logs"

PY=$(command -v python3 || true)
if [ -z "$PY" ]; then
  echo "ERROR: python3 not found in PATH. Install Python 3.10+ first." >&2
  exit 1
fi

PY_VERSION=$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
PY_OK=$("$PY" -c 'import sys; print(1 if sys.version_info >= (3,10) else 0)')
if [ "$PY_OK" != "1" ]; then
  echo "ERROR: python3 is $PY_VERSION; this proxy needs 3.10 or newer." >&2
  exit 1
fi

mkdir -p "$TARGET_DIR" "$LOG_DIR"

if [ "$REPO_DIR" != "$TARGET_DIR" ]; then
  cp "$REPO_DIR/droid_responses_proxy.py" "$TARGET_DIR/droid_responses_proxy.py"
  cp "$REPO_DIR/start_droid_proxy.sh"     "$TARGET_DIR/start_droid_proxy.sh"
  if [ ! -f "$TARGET_DIR/proxy_routes.json" ]; then
    # Leave the per-user routes file to auto-generate on first proxy start.
    # Copy the example as a reference next to it.
    cp "$REPO_DIR/proxy_routes.example.json" "$TARGET_DIR/proxy_routes.example.json"
  fi
else
  echo "Repo is already at $TARGET_DIR — skipping copy."
fi

chmod +x "$TARGET_DIR/start_droid_proxy.sh"

echo "Installed:"
echo "  $TARGET_DIR/droid_responses_proxy.py"
echo "  $TARGET_DIR/start_droid_proxy.sh"
echo "  $TARGET_DIR/proxy_routes.example.json"
echo
echo "Smoke test:"
echo "  $TARGET_DIR/start_droid_proxy.sh"
echo "  curl http://127.0.0.1:18080/health"
echo
echo "Next:"
echo "  1. Register the SessionStart hook in ~/.factory/settings.json"
echo "  2. Add your customModels entries pointing at http://127.0.0.1:18080"
echo "  See README.md > Configure for the exact JSON snippets."
