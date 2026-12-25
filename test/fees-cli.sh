#!/usr/bin/env bash
# Operator fee ledger through its command-line surfaces, against a real MIP-003
# process: gateway.sh fees*, `npx nightpay fees`, and `npx nightpay x402 fees`.
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MIP="$ROOT_DIR/skills/nightpay/scripts/mip003-server.sh"
GATEWAY="$ROOT_DIR/skills/nightpay/scripts/gateway.sh"
TMP_DIR="$(mktemp -d)"
MIP_PID=""
PASS=0
FAIL=0
SWEEP_TX="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

cleanup() {
  if [[ -n "$MIP_PID" ]]; then
    if command -v taskkill >/dev/null 2>&1; then
      taskkill //T //F //PID "$MIP_PID" >/dev/null 2>&1 || true
    else
      kill "$MIP_PID" 2>/dev/null || true
    fi
  fi
  sleep 0.5
  rm -rf "$TMP_DIR" 2>/dev/null || true
}
trap cleanup EXIT

pass() { PASS=$((PASS + 1)); echo "[PASS] $1"; }
fail() { FAIL=$((FAIL + 1)); echo "[FAIL] $1"; }
summary() { echo; echo "Summary: $PASS passed, $FAIL failed"; [[ "$FAIL" -eq 0 ]]; }

PYTHON_BIN="$(command -v python3 2>/dev/null || true)"
if [[ -z "$PYTHON_BIN" || "$PYTHON_BIN" == *WindowsApps* ]]; then
  PYTHON_BIN="$(command -v python 2>/dev/null || true)"
fi
[[ -n "$PYTHON_BIN" ]] || { echo "python3/python required" >&2; exit 1; }
NODE_BIN="${NODE_BIN:-$(command -v node 2>/dev/null || true)}"
[[ -n "$NODE_BIN" ]] || { echo "node required" >&2; exit 1; }

# assert_json <label> <json-text> <python expression over d>
assert_json() {
  local label="$1" payload="$2" expression="$3"
  if printf '%s' "$payload" | "$PYTHON_BIN" -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if eval(sys.argv[1]) else 1)' "$expression" 2>/dev/null; then
    pass "$label"
  else
    fail "$label"
    printf '%s\n' "$payload" | head -c 600
    echo
  fi
}
assert_exit() { # <label> <expected-code> <actual-code>
  [[ "$3" == "$2" ]] && pass "$1" || fail "$1 (expected exit $2, got $3)"
}
json_field() { # <json-text> <python expression over d>
  printf '%s' "$1" | "$PYTHON_BIN" -c 'import json,sys; d=json.load(sys.stdin); print(eval(sys.argv[1]))' "$2" 2>/dev/null
}

JOB_TOKEN_SECRET="$("$PYTHON_BIN" -c 'import secrets;print(secrets.token_hex(32))')"
OPERATOR_SECRET_KEY="$("$PYTHON_BIN" -c 'import secrets;print(secrets.token_hex(32))')"
export JOB_TOKEN_SECRET OPERATOR_SECRET_KEY
MIP_PORT="$("$PYTHON_BIN" -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')"
MIP_URL="http://127.0.0.1:$MIP_PORT"
mkdir -p "$TMP_DIR/mip"
env DATA_DIR="$TMP_DIR/mip" bash "$MIP" "$MIP_PORT" >"$TMP_DIR/mip.log" 2>&1 &
MIP_PID=$!
for _ in $(seq 1 120); do
  curl -sf --max-time 2 "$MIP_URL/availability" >/dev/null 2>&1 && break
  sleep 0.25
done
curl -sf --max-time 2 "$MIP_URL/availability" >/dev/null 2>&1 || { echo "MIP-003 did not start" >&2; exit 1; }

# The ledger only needs the operator bearer: none of the Masumi / contract env
# that the bounty lifecycle requires.
gw() {
  env -u MASUMI_API_KEY -u OPERATOR_ADDRESS -u RECEIPT_CONTRACT_ADDRESS \
    NIGHTPAY_API_URL="$MIP_URL" bash "$GATEWAY" "$@" 2>"$TMP_DIR/stderr"
}
fees_js() {
  env X402_UPSTREAM_URL="$MIP_URL" X402_OPERATOR_TOKEN="$OPERATOR_SECRET_KEY" \
    "$NODE_BIN" "$ROOT_DIR/x402/src/fees.mjs" "$@" 2>"$TMP_DIR/stderr"
}
nightpay() {
  env X402_UPSTREAM_URL="$MIP_URL" X402_OPERATOR_TOKEN="$OPERATOR_SECRET_KEY" \
    "$NODE_BIN" "$ROOT_DIR/bin/cli.js" "$@" 2>"$TMP_DIR/stderr"
}
mip_post() { # path, json -> body
  curl -sS --max-time 15 -X POST "$MIP_URL$1" -H "Authorization: Bearer $OPERATOR_SECRET_KEY" \
    -H "Content-Type: application/json" -d "$2"
}
book_job() { # amount (the fee is booked when the job settles)
  local body job_id
  body=$(curl -sS --max-time 15 -X POST "$MIP_URL/start_job" -H "Content-Type: application/json" \
    -d "{\"amount_specks\": $1, \"input_data\": {\"description\": \"fee ledger CLI test\"}}")
  job_id="$(json_field "$body" "d['job_id']")"
  curl -sS --max-time 15 -X POST "$MIP_URL/complete_job/$job_id" \
    -H "Authorization: Bearer $OPERATOR_SECRET_KEY" -H "Content-Type: application/json" -d '{}' >/dev/null
}

echo "== fee ledger: gateway.sh =="
book_job 50000   # fee 1000
book_job 250000  # fee 5000

out="$(gw fees)" || fail "gateway.sh fees exits non-zero"
assert_json "gateway.sh fees shows the 2% rate" "$out" "d['fee_bps'] == 200"
assert_json "gateway.sh fees totals booked fees" "$out" \
  "d['balances'][0]['fee_total'] == 6000 and d['balances'][0]['gross_volume'] == 300000"
assert_json "gateway.sh fees: available = accrued before consolidation" "$out" \
  "d['balances'][0]['available']['amount'] == 6000 and d['balances'][0]['available']['accrued'] == 6000"

out="$(gw fees --detail --verify)" || fail "gateway.sh fees --detail --verify exits non-zero"
assert_json "gateway.sh fees --detail lists entries and a consistent rollup" "$out" \
  "d['entries_total'] == 2 and len(d['entries']) == 2 and d['rollup_drift'] == []"
assert_json "gateway.sh fees --detail entries carry exact amounts" "$out" \
  "sorted(e['fee_amount'] for e in d['entries']) == [1000, 5000]"
assert_json "gateway.sh fees --detail shows pending estimate as zero jobs" "$out" "d['pending']['jobs'] == 0"

out="$(gw fees --kind job_fee --detail)" || fail "gateway.sh fees --kind exits non-zero"
assert_json "gateway.sh fees filters by kind" "$out" "d['entries_total'] == 2"

out="$(gw fees --state swept --detail)" || fail "gateway.sh fees --state exits non-zero"
assert_json "gateway.sh fees filters by state" "$out" "d['entries_total'] == 0"

out="$(gw fees --detail --limit 1)" || fail "gateway.sh fees --limit exits non-zero"
assert_json "gateway.sh fees pages entries" "$out" "d['entries_total'] == 2 and len(d['entries']) == 1"
out="$(gw fees --detail --limit 1 --offset 1)" || fail "gateway.sh fees --offset exits non-zero"
assert_json "gateway.sh fees pages entries by offset" "$out" \
  "d['entries_total'] == 2 and len(d['entries']) == 1 and d['entries'][0]['fee_amount'] == 1000"

out="$(gw fees-consolidate)" || fail "gateway.sh fees-consolidate exits non-zero"
assert_json "gateway.sh fees-consolidate opens a batch" "$out" \
  "len(d['batches']) == 1 and d['batches'][0]['entry_count'] == 2 and d['batches'][0]['fee_total'] == 6000"

out="$(gw fees)" || fail "gateway.sh fees exits non-zero after consolidation"
assert_json "gateway.sh fees: everything consolidated, still sweepable anytime" "$out" \
  "d['balances'][0]['available']['amount'] == 6000 and d['balances'][0]['available']['consolidated'] == 6000"

out="$(gw fees-batches)" || fail "gateway.sh fees-batches exits non-zero"
assert_json "gateway.sh fees-batches lists the open batch" "$out" \
  "len(d['batches']) == 1 and d['batches'][0]['state'] == 'open'"

echo "== fee ledger: sweep (prepare, reserve, release, record) =="
out="$(gw fees-sweep --network midnight:preprod --asset night --json)" || fail "gateway.sh fees-sweep exits non-zero"
assert_json "gateway.sh fees-sweep prepares a sweep for the whole balance" "$out" \
  "d['sweep']['state'] == 'prepared' and d['sweep']['amount'] == 6000 and d['sweep']['entry_count'] == 2"
SWEEP_ID="$(json_field "$out" "d['sweep']['sweep_id']")"

out="$(gw fees)" || fail "gateway.sh fees exits non-zero after preparing a sweep"
assert_json "a prepared sweep reserves its fees" "$out" \
  "d['balances'][0]['available']['amount'] == 0 and d['balances'][0]['available']['reserved'] == 6000 and d['balances'][0]['prepared_sweeps'] == 1"

out="$(gw fees-sweep --network midnight:preprod --asset night --json)"; code=$?
assert_json "gateway.sh fees-sweep cannot reserve the same fees twice" "$out" \
  "d['nothing_to_sweep'] is True and d['prepared_sweeps'] == ['$SWEEP_ID'] and 'prepared sweep' in d['detail']"
assert_exit "nothing-to-sweep exits 0" 0 "$code"

out="$(gw fees-sweeps)" || fail "gateway.sh fees-sweeps exits non-zero"
assert_json "gateway.sh fees-sweeps lists the prepared sweep" "$out" \
  "len(d['sweeps']) == 1 and d['sweeps'][0]['sweep_id'] == '$SWEEP_ID' and d['sweeps'][0]['state'] == 'prepared'"
out="$(gw fees-sweeps "$SWEEP_ID")" || fail "gateway.sh fees-sweeps <id> exits non-zero"
assert_json "gateway.sh fees-sweeps <id> filters by sweep" "$out" "len(d['sweeps']) == 1 and d['sweeps'][0]['sweep_id'] == '$SWEEP_ID'"

out="$(fees_js sweep-status "$SWEEP_ID")" || fail "fees sweep-status exits non-zero"
if [[ "$out" == *"$SWEEP_ID"* && "$out" == *"prepared"* ]]; then pass "fees sweep-status prints state"; else fail "fees sweep-status prints state: $out"; fi

# A prepared sweep that was never paid is released; the fees become sweepable again.
out="$(gw fees-sweep --release "$SWEEP_ID" --json)" || fail "gateway.sh fees-sweep --release exits non-zero"
assert_json "gateway.sh fees-sweep --release reopens the batches" "$out" \
  "d['sweep']['sweep_id'] == '$SWEEP_ID' and d['sweep']['state'] == 'failed'"
out="$(gw fees)" || fail "gateway.sh fees exits non-zero after release"
assert_json "released fees are sweepable again" "$out" \
  "d['balances'][0]['available']['amount'] == 6000 and d['balances'][0]['available']['reserved'] == 0"
out="$(fees_js sweep --record "$SWEEP_ID" --tx "$SWEEP_TX" --json)"; code=$?
[[ $code -ne 0 ]] && pass "a released sweep cannot be recorded" || fail "a released sweep cannot be recorded"

out="$(gw fees-sweep --network midnight:preprod --asset night --json)" || fail "gateway.sh fees-sweep exits non-zero (second prepare)"
assert_json "gateway.sh fees-sweep prepares a fresh sweep after a release" "$out" \
  "d['sweep']['state'] == 'prepared' and d['sweep']['amount'] == 6000 and d['sweep']['sweep_id'] != '$SWEEP_ID'"
SWEEP_ID="$(json_field "$out" "d['sweep']['sweep_id']")"

out="$(fees_js sweep --record "$SWEEP_ID" --tx "$SWEEP_TX" --json)" || fail "fees sweep --record exits non-zero"
assert_json "fees sweep --record settles the sweep" "$out" \
  "d['sweep']['sweep_id'] == '$SWEEP_ID' and d['sweep']['state'] == 'settled' and d['sweep']['tx_id'] == '$SWEEP_TX'"
out="$(gw fees)" || fail "gateway.sh fees exits non-zero after recording"
assert_json "recorded sweep counts as swept" "$out" \
  "d['balances'][0]['swept'] == 6000 and d['balances'][0]['fee_total'] == 6000 and d['balances'][0]['prepared_sweeps'] == 0"
out="$(gw fees-sweeps "$SWEEP_ID")" || fail "gateway.sh fees-sweeps <id> exits non-zero (settled)"
assert_json "gateway.sh fees-sweeps shows the recorded sweep" "$out" "d['sweeps'][0]['state'] == 'settled'"

echo "== fee ledger: reverse, sellers, payout, reconcile =="
book_job 2000   # fee 40
out="$(gw fees --detail)" || fail "gateway.sh fees --detail exits non-zero"
ENTRY_ID="$(json_field "$out" "[e['entry_id'] for e in d['entries'] if e['fee_amount'] == 40][0]")"
[[ -n "$ENTRY_ID" ]] && pass "new entry is listed as accrued" || fail "new entry is listed as accrued"

out="$(gw fees-reverse "$ENTRY_ID" --reason "duplicate settlement in test")" || fail "gateway.sh fees-reverse exits non-zero"
assert_json "gateway.sh fees-reverse reverses the entry" "$out" \
  "d['entry']['entry_id'] == '$ENTRY_ID' and d['entry']['state'] == 'reversed'"
out="$(gw fees)" || fail "gateway.sh fees exits non-zero after reverse"
assert_json "reversed fee leaves the balance" "$out" \
  "d['balances'][0]['reversed'] == 40 and d['balances'][0]['available']['amount'] == 0 and d['balances'][0]['fee_total'] == 6000"

# A reversal cannot be reversed twice, and a swept entry cannot be touched.
gw fees-reverse "$ENTRY_ID" --reason "again" >/dev/null 2>&1; code=$?
[[ $code -ne 0 ]] && pass "gateway.sh fees-reverse refuses a second reversal" || fail "gateway.sh fees-reverse refuses a second reversal"
SWEEP_ENTRY="$(gw fees --state swept --detail | "$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["entries"][0]["entry_id"])')"
gw fees-reverse "$SWEEP_ENTRY" --reason "swept" >/dev/null 2>&1; code=$?
[[ $code -ne 0 ]] && pass "gateway.sh fees-reverse refuses a swept entry" || fail "gateway.sh fees-reverse refuses a swept entry"

# Third-party provider share: 100000 gross, the seller keeps 9800 bps.
for _ in 1 2; do  # the same reference books once
  mip_post /operator/fees/accrue '{"kind":"x402_action","source":"test","reference_id":"exe_clitest_1","network":"cardano:preprod","asset":"lovelace","gross_amount":100000,"fee_bps":200,"seller_id":"seller-artex","meta":{"action_id":"artex.report"}}' >/dev/null
done

out="$(gw fees-sellers --network cardano:preprod)" || fail "gateway.sh fees-sellers exits non-zero"
assert_json "gateway.sh fees-sellers shows the seller payable once" "$out" \
  "d['owed_total'] == 98000 and len(d['sellers']) == 1 and d['sellers'][0]['owed'] == 98000"
out="$(gw fees --network cardano:preprod --asset lovelace)" || fail "gateway.sh fees --network exits non-zero"
assert_json "third-party action books the marketplace share only" "$out" \
  "d['balances'][0]['fee_total'] == 2000 and d['balances'][0]['seller_total'] == 98000"

out="$(gw fees-payout --network cardano:preprod --asset lovelace --seller seller-artex --amount 30000 --tx abc123)" || fail "gateway.sh fees-payout exits non-zero"
assert_json "gateway.sh fees-payout records the payout" "$out" \
  "d['payout_id'] and d['amount'] == 30000 and d['owed_after'] == 68000"
out="$(gw fees-sellers --network cardano:preprod)" || fail "gateway.sh fees-sellers exits non-zero after payout"
assert_json "seller payable drops by the payout" "$out" "d['owed_total'] == 68000 and d['sellers'][0]['paid_total'] == 30000"
gw fees-payout --network cardano:preprod --asset lovelace --seller seller-artex --amount 99999999 >/dev/null 2>&1; code=$?
[[ $code -ne 0 ]] && pass "gateway.sh fees-payout refuses more than owed" || fail "gateway.sh fees-payout refuses more than owed"

out="$(gw fees-reconcile --json)" || fail "gateway.sh fees-reconcile exits non-zero"
assert_json "gateway.sh fees-reconcile finds nothing missing" "$out" \
  "d['booked'] == [] and d['failures'] == [] and d['scanned']['executions'] == 0 and d['scanned']['receipts'] == 0"

echo "== fee ledger: npx nightpay fees =="
out="$(nightpay fees balance --json)" || fail "nightpay fees balance exits non-zero"
assert_json "nightpay fees balance reads the ledger" "$out" \
  "d['fee_bps'] == 200 and any(b['fee_total'] == 6000 and b['swept'] == 6000 for b in d['balances'])"
out="$(nightpay x402 fees sellers --json)" || fail "nightpay x402 fees sellers exits non-zero"
assert_json "nightpay x402 fees is the same ledger" "$out" "d['owed_total'] == 68000"
out="$(nightpay fees balance)" || fail "nightpay fees balance (text) exits non-zero"
if [[ "$out" == *"Operator fee: 200 bps (2.00%)"* && "$out" == *"swept             6000"* ]]; then pass "nightpay fees balance prints the human summary"; else fail "nightpay fees balance prints the human summary: $out"; fi
out="$(nightpay fees consolidate --network midnight:preprod --asset night --json)" || fail "nightpay fees consolidate exits non-zero"
assert_json "nightpay fees consolidate is a no-op on a folded balance" "$out" "d['count'] == 0 and len(d['batches']) == 0"

echo "== fee ledger: refusals =="
"$NODE_BIN" "$ROOT_DIR/x402/src/fees.mjs" balance --netwerk x >/dev/null 2>"$TMP_DIR/stderr"; code=$?
[[ $code -eq 2 && "$(cat "$TMP_DIR/stderr")" == *"unknown option --netwerk"* ]] && pass "unknown option exits 2" || fail "unknown option exits 2 (got $code: $(cat "$TMP_DIR/stderr"))"
"$NODE_BIN" "$ROOT_DIR/x402/src/fees.mjs" spend >/dev/null 2>"$TMP_DIR/stderr"; code=$?
[[ $code -eq 2 && "$(cat "$TMP_DIR/stderr")" == *"unknown command: spend"* ]] && pass "unknown command exits 2 instead of running balance" || fail "unknown command exits 2 instead of running balance (got $code)"
"$NODE_BIN" "$ROOT_DIR/x402/src/fees.mjs" sweep-status >/dev/null 2>&1; code=$?
[[ $code -eq 2 ]] && pass "sweep-status without an id exits 2" || fail "sweep-status without an id exits 2 (got $code)"
env -u OPERATOR_SECRET_KEY -u X402_OPERATOR_TOKEN X402_UPSTREAM_URL="$MIP_URL" "$NODE_BIN" "$ROOT_DIR/x402/src/fees.mjs" balance >/dev/null 2>"$TMP_DIR/stderr"; code=$?
[[ $code -eq 1 && "$(cat "$TMP_DIR/stderr")" == *"X402_OPERATOR_TOKEN"* ]] && pass "fees without the operator bearer exits 1" || fail "fees without the operator bearer exits 1 (got $code)"
out="$(env -u OPERATOR_SECRET_KEY NIGHTPAY_API_URL="$MIP_URL" bash "$GATEWAY" fees 2>&1)"; code=$?
[[ $code -ne 0 && "$out" == *"Set OPERATOR_SECRET_KEY"* ]] && pass "gateway.sh fees refuses without the operator key" || fail "gateway.sh fees refuses without the operator key (got $code)"
out="$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "$MIP_URL/operator/fees")"
[[ "$out" == "401" ]] && pass "ledger endpoint refuses a missing bearer" || fail "ledger endpoint refuses a missing bearer (got $out)"
WRONG_BEARER="wrong-operator-bearer"
out="$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $WRONG_BEARER" "$MIP_URL/operator/fees")"
[[ "$out" == "401" ]] && pass "ledger endpoint refuses a wrong bearer" || fail "ledger endpoint refuses a wrong bearer (got $out)"
if grep -qi "$OPERATOR_SECRET_KEY" "$TMP_DIR/mip.log"; then fail "MIP log never contains the operator key"; else pass "MIP log never contains the operator key"; fi

summary
