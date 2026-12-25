#!/usr/bin/env bash
# Operator fee ledger (exact 2%, consolidate, sweep anytime) and 100k-agent scale behavior.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="$(command -v python3 2>/dev/null || true)"
if [[ -z "$PYTHON_BIN" || "$PYTHON_BIN" == *WindowsApps* ]]; then
  PYTHON_BIN="$(command -v python 2>/dev/null || true)"
fi
[[ -n "$PYTHON_BIN" ]] || { echo "python3/python required" >&2; exit 1; }

"$PYTHON_BIN" "$ROOT_DIR/test/fee-ledger.py"
