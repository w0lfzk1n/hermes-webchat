#!/usr/bin/env bash
# Install this checkout as the Hermes "webchat" platform plugin.
#
#   scripts/install.sh
#
# Environment overrides: HERMES_HOME (default ~/.hermes), WEBCHAT_HOST
# (default 127.0.0.1), WEBCHAT_PORT (default 9120).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
PLUGINS="$HERMES_HOME/plugins"
TARGET="$PLUGINS/webchat"
HOST="${WEBCHAT_HOST:-127.0.0.1}"
PORT="${WEBCHAT_PORT:-9120}"

PY="${HERMES_PYTHON:-$HERMES_HOME/hermes-agent/venv/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3)"

command -v hermes >/dev/null 2>&1 || {
  echo "error: 'hermes' CLI not found in PATH — install Hermes Agent first" >&2
  exit 1
}

echo "==> validating plugin manifest"
hermes plugins validate "$ROOT"

echo "==> linking $TARGET -> $ROOT"
mkdir -p "$PLUGINS"
if [ -e "$TARGET" ] && [ ! -L "$TARGET" ]; then
  if [ "$(cd "$TARGET" && pwd -P)" != "$ROOT" ]; then
    echo "error: $TARGET exists and is not a symlink to $ROOT" >&2
    echo "       remove it first or install with: hermes plugins install <owner>/<repo> --enable" >&2
    exit 1
  fi
else
  ln -sfn "$ROOT" "$TARGET"
fi

echo "==> enabling plugin"
if ! hermes plugins enable webchat --no-allow-tool-override >/dev/null 2>&1; then
  echo "    (enable returned non-zero — it may already be enabled; check: hermes plugins list)"
fi

echo "==> configuring platform ($HOST:$PORT)"
hermes config set platforms.webchat.enabled true >/dev/null
hermes config set platforms.webchat.host "$HOST" >/dev/null
hermes config set platforms.webchat.port "$PORT" >/dev/null
hermes config set display.platforms.webchat.tool_progress false >/dev/null

ENVFILE="$HERMES_HOME/.env"
if ! grep -q '^WEBCHAT_ALLOW_ALL_USERS=' "$ENVFILE" 2>/dev/null; then
  echo 'WEBCHAT_ALLOW_ALL_USERS=true' >> "$ENVFILE"
  echo "==> added WEBCHAT_ALLOW_ALL_USERS=true to $ENVFILE"
fi

echo "==> runtime import check"
hermes plugins doctor webchat || true

cat <<EOF

Installed. Next steps:
  1. create the login credential (prompts, no echo):
       "$PY" "$ROOT/reset-password.py"
  2. restart the gateway from OUTSIDE the gateway process:
       hermes gateway restart
  3. open http://$HOST:$PORT/
EOF
