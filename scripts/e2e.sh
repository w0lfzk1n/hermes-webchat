#!/usr/bin/env bash
# Drive a REAL running gateway with this plugin enabled, end to end.
#
#   scripts/e2e.sh [base_url] [password]
#
# Credentials come from the HERMES_HOME the gateway uses (see reset-password.py).
# WEBCHAT_URL / WEBCHAT_PASSWORD / WEBCHAT_USER override the defaults.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${HERMES_PYTHON:-${HERMES_HOME:-$HOME/.hermes}/hermes-agent/venv/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3)"

exec "$PY" "$ROOT/e2e_live_test.py" "$@"
