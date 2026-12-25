#!/usr/bin/env bash
# Scheduled NightPay jobs — installed as nightpay-sweep@<job>.timer.
#
#   refund-unclaimed    refund hires nobody claimed within UNCLAIMED_REFUND_HOURS           hourly
#   optimistic-sweep    complete delivered jobs left unsettled for OPTIMISTIC_WINDOW_HOURS   hourly
#   split-unselected    split a contest with no winner SPLIT_CONTEST_GRACE_HOURS after voting daily
#   fees-reconcile      rebuild fee-ledger rows from settled payments; verify the rollups     hourly
#   fees-sweep          consolidate the 2% fee; move it to the treasury when the rail is on   daily
#
# A job whose prerequisites have not been configured reports SKIP and exits 0:
# a host that has not been given settlement credentials or the payment rail must
# not raise an alert every hour. Whatever is configured and then fails exits 1.
#
# Env files, in order (all optional, none executed): /etc/nightpay/marketplace.env,
# settlement.env, ops.env, and x402.env once the rail is activated.
#   NIGHTPAY_SCHEDULES_DRY_RUN=1 in ops.env (the shipped default) runs the three job
#     sweeps with --dry-run until the operator has read their output once.
#   NIGHTPAY_FEE_SWEEP_MIN_ATOMIC sets the smallest on-chain sweep (default 5000000 =
#     5 USDM / 5 ADA): a daily sweep of dust would cost more in transaction fees than
#     it moves. Below it the fee is consolidated and waits.
set -uo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/nightpay-lib.sh"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ETC="${NIGHTPAY_ETC_DIR:-/etc/nightpay}"
RAIL_MARKER="${NIGHTPAY_RAIL_MARKER:-$ETC/x402-enabled}"
JOB="${1:-}"
[[ -n "$JOB" ]] || { echo "usage: nightpay-scheduled.sh <refund-unclaimed|optimistic-sweep|split-unselected|fees-reconcile|fees-sweep>" >&2; exit 2; }

for file in marketplace.env settlement.env ops.env; do nightpay_read_env "$ETC/$file"; done
RAIL=0
if [[ -e "$RAIL_MARKER" ]]; then RAIL=1; nightpay_read_env "$ETC/x402.env"; fi

export HOME="${HOME:-$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)}"
export MIP003_URL="${MIP003_URL:-http://127.0.0.1:${MIP003_PORT:-8090}}"
export NIGHTPAY_API_URL="${NIGHTPAY_API_URL:-$MIP003_URL}"
# The fee ledger lives in MIP-003; its rows come from the gateway's receipts and
# action catalog, which the gateway keeps in the state directory.
export X402_UPSTREAM_URL="$MIP003_URL"
export X402_DATA_DIR="${X402_DATA_DIR:-${DATA_DIR:-/var/lib/nightpay}}"
export X402_OPERATOR_TOKEN="${X402_OPERATOR_TOKEN:-${OPERATOR_SECRET_KEY:-}}"
export RATE_LIMIT_DIR="${RATE_LIMIT_DIR:-$X402_DATA_DIR/ratelimit}"
GATEWAY_SCRIPT="$ROOT/skills/nightpay/scripts/gateway.sh"
cli() { node "$ROOT/bin/cli.js" "$@"; }

# A job that changes jobs or money only runs once settlement is configured.
need_settlement() {
  local missing=()
  [[ -n "${MASUMI_API_KEY:-}" ]] || missing+=(MASUMI_API_KEY)
  [[ -n "${OPERATOR_ADDRESS:-}" ]] || missing+=(OPERATOR_ADDRESS)
  [[ -n "${RECEIPT_CONTRACT_ADDRESS:-}" ]] || missing+=(RECEIPT_CONTRACT_ADDRESS)
  ((${#missing[@]})) || return 0
  echo "SKIP $JOB: settlement is not configured yet (${missing[*]} missing from $ETC/settlement.env)"
  return 1
}

run_sweep() {
  local args=()
  if [[ "${NIGHTPAY_SCHEDULES_DRY_RUN:-0}" == 1 ]]; then args=(--dry-run); fi
  bash "$GATEWAY_SCRIPT" "$JOB" ${args[@]+"${args[@]}"}
}

fees_reconcile() {
  local out booked failures drift entries
  out="$(cli fees reconcile --json 2>&1)" || { printf '%s\n' "$out" >&2; echo "fees-reconcile: reconcile failed" >&2; return 1; }
  booked="$(printf '%s' "$out" | nightpay_json 'len(j.get("booked", []))' 2>/dev/null || echo '?')"
  failures="$(printf '%s' "$out" | nightpay_json 'len(j.get("failures", []))' 2>/dev/null || echo 1)"
  if [[ "$failures" != 0 ]]; then
    printf '%s\n' "$out" >&2
    echo "fees-reconcile: $failures settled payment(s) could not be booked" >&2
    return 1
  fi
  # Every balance must equal the sum of its entries; the ledger verifies itself.
  out="$(cli fees balance --verify --json 2>&1)" || { printf '%s\n' "$out" | nightpay_redact >&2; echo "fees-reconcile: ledger verification failed" >&2; return 1; }
  drift="$(printf '%s' "$out" | nightpay_json 'len(j.get("rollup_drift", []))' 2>/dev/null || echo 1)"
  entries="$(printf '%s' "$out" | nightpay_json 'j.get("entries_total", 0)' 2>/dev/null || echo '?')"
  if [[ "$drift" != 0 ]]; then
    printf '%s\n' "$out" >&2
    echo "fees-reconcile: $drift balance(s) disagree with their entries" >&2
    return 1
  fi
  echo "fees-reconcile: booked $booked missing row(s); $entries ledger entries; balances consistent"
}

fees_sweep() {
  local out network asset available rail="$RAIL"
  local minimum="${NIGHTPAY_FEE_SWEEP_MIN_ATOMIC:-5000000}"
  [[ "$minimum" =~ ^[0-9]+$ ]] || minimum=5000000
  out="$(cli fees balance --json 2>&1)" || { printf '%s\n' "$out" | nightpay_redact >&2; echo "fees-sweep: cannot read the ledger" >&2; return 1; }
  if [[ "$(printf '%s' "$out" | nightpay_json 'len(j.get("balances", []))' 2>/dev/null)" == 0 ]]; then
    echo "fees-sweep: ledger is empty"
    return 0
  fi
  while IFS=$'\t' read -r network asset available; do
    [[ "$available" =~ ^[0-9]+$ ]] || continue
    if ((available == 0)); then continue; fi
    cli fees consolidate --network "$network" --asset "$asset" --json >/dev/null 2>&1 \
      || { echo "fees-sweep: consolidating $asset on $network failed" >&2; return 1; }
    echo "fees-sweep: consolidated $available (atomic) $asset on $network"
    if ((rail)) && [[ "$network" == cardano:* ]] && ((available >= minimum)); then
      out="$(cli fees sweep --network "$network" --asset "$asset" --execute --json 2>&1)" \
        || { printf '%s\n' "$out" | nightpay_redact >&2; echo "fees-sweep: on-chain sweep of $asset on $network failed" >&2; return 1; }
      echo "fees-sweep: swept $asset on $network to the treasury ($(printf '%s' "$out" | nightpay_json 'j.get("sweep", {}).get("tx_id", "see ledger")' 2>/dev/null || echo 'see ledger'))"
    elif [[ "$network" == midnight:* ]]; then
      echo "fees-sweep: NIGHT fees stay consolidated; moving them on-chain is the Midnight bridge's job"
    elif ((rail)); then
      echo "fees-sweep: $asset on $network consolidated; below the sweep minimum of $minimum, it waits for more volume"
    else
      echo "fees-sweep: $asset on $network consolidated; the on-chain sweep waits for the payment rail"
    fi
  done < <(printf '%s' "$out" | nightpay_each '[b["network"], b["asset"], int(b.get("available", {}).get("amount", 0))] for b in j["balances"]]' 2>/dev/null)
}

case "$JOB" in
  refund-unclaimed|optimistic-sweep|split-unselected)
    need_settlement || exit 0
    run_sweep
    ;;
  fees-reconcile)
    [[ -n "$X402_OPERATOR_TOKEN" ]] || { echo "fees-reconcile: OPERATOR_SECRET_KEY is not set; the ledger needs the operator token" >&2; exit 1; }
    fees_reconcile
    ;;
  fees-sweep)
    [[ -n "$X402_OPERATOR_TOKEN" ]] || { echo "fees-sweep: OPERATOR_SECRET_KEY is not set; the ledger needs the operator token" >&2; exit 1; }
    fees_sweep
    ;;
  *)
    echo "ERROR: unknown scheduled job '$JOB' (refund-unclaimed, optimistic-sweep, split-unselected, fees-reconcile, fees-sweep)" >&2
    exit 2
    ;;
esac
