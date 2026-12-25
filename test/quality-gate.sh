#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

run_step() {
  local label="$1"
  local script="$2"
  echo
  echo "==== $label ===="
  if [[ ! -f "$ROOT_DIR/$script" ]] && git -C "$ROOT_DIR" check-ignore -q "$script" 2>/dev/null; then
    echo "[PASS] skipped (gitignored private): $script"
    return 0
  fi
  bash "$ROOT_DIR/$script"
}

run_py() {
  local label="$1"
  local script="$2"
  echo
  echo "==== $label ===="
  local python_bin
  python_bin="$(command -v python3 2>/dev/null || true)"
  if [[ -z "$python_bin" || "$python_bin" == *WindowsApps* ]]; then
    python_bin="$(command -v python 2>/dev/null || true)"
  fi
  "$python_bin" "$ROOT_DIR/$script"
}

run_node() {
  local label="$1"
  shift
  echo
  echo "==== $label ===="
  node "$@"
}

echo "NightPay quality gate"
echo "root: $ROOT_DIR"

run_step "Script sanity" "test/script-sanity.sh"
run_step "Server sync CLI" "test/server-sync-start-args.sh"
run_step "MIP-003 strict mode" "test/mip003-strict.sh"
run_py "Marketplace HTTP flows" "test/marketplace.py"
run_py "Masumi transport" "test/masumi-transport.py"
run_step "Fee ledger + scale" "test/fee-ledger.sh"
run_step "Fee ledger CLI" "test/fees-cli.sh"
run_step "Service set (units, backup, health, alerts, rail)" "test/ops-services.sh"
run_step "Load calibration (2,000 agents)" "test/load-quick.sh"
run_py "End-to-end flows against a real local stack" "test/e2e-flows.py"
run_step "x402 edge gate" "test/x402-gate.sh"
run_step "Action governance" "test/action-governance.sh"
echo
echo "==== x402 unit tests ===="
npm --prefix "$ROOT_DIR/x402" test
run_node "MCP discovery" "test/mcp-discovery.mjs"
run_node "npm pack contents" "test/pack-cli.mjs"
run_py "Web artifact hashes" "test/web-artifact.py"
run_py "Docs flow + versions" "test/docs-flow.py"
run_step "Smoke suite" "test/smoke.sh"
run_step "Bridge runtime" "test/bridge-runtime.sh"

echo
echo "Quality gate PASSED"
