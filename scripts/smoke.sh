#!/usr/bin/env bash
# Run the transport/auth/API smoke test (no gateway required, throwaway HERMES_HOME).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${HERMES_PYTHON:-${HERMES_HOME:-$HOME/.hermes}/hermes-agent/venv/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3)"

exec "$PY" "$ROOT/smoke_test.py" "$@"
