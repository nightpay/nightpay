#!/usr/bin/env bash
# Load calibration: the 100,000-agent load test at 2,000 agents. The full run is
# `python3 test/load-100k.py` (see docs/LOAD_TEST_100K.md); this keeps every
# code path, check and verdict and fits in a couple of minutes.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="$(command -v python3 2>/dev/null || true)"
if [[ -z "$PYTHON_BIN" || "$PYTHON_BIN" == *WindowsApps* ]]; then
  PYTHON_BIN="$(command -v python 2>/dev/null || true)"
fi
[[ -n "$PYTHON_BIN" ]] || { echo "python3/python required" >&2; exit 1; }

# Windows has no fork: the server runs as one process and each SQLite commit there costs
# much more than on Linux, so the full 2,000-agent calibration would take minutes. Run a
# 200-agent mini calibration there instead; CI and Linux run the real --quick.
MODE=(--quick)
case "$(uname -s)" in MINGW*|MSYS*|CYGWIN*) MODE=(--mini --processes 2 --threads 4) ;; esac

"$PYTHON_BIN" "$ROOT_DIR/test/load-100k.py" ${MODE[@]} "$@"
