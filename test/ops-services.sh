#!/usr/bin/env bash
# Service-set test: the systemd units and the scripts they run.
#
#   bash test/ops-services.sh       any Linux, no root needed. Static checks of every
#                                   unit, then the backup, health, alert, scheduled-job,
#                                   maintenance and rail scripts against a real MIP-003
#                                   server with mock webhooks and a mock facilitator.
#   sudo bash test/ops-services.sh  also installs the units under systemd for real and
#                                   exercises the timers, self-heal and the alert
#                                   pipeline. Needs systemd as PID 1 (WSL, a VM) and
#                                   refuses to run where a NightPay install already exists.
set -uo pipefail
[[ "$(uname -s)" == Linux ]] || { echo "test/ops-services.sh targets the Linux service set (run it in WSL, a VM or CI); nothing to do on $(uname -s)"; exit 0; }
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="$ROOT/bin"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/nightpay-ops-XXXXXX")"
PASS=0 FAIL=0
MIP_PID=""
OUT=""
ok() { PASS=$((PASS + 1)); echo "  ok   $*"; }
bad() { FAIL=$((FAIL + 1)); echo "  FAIL $*"; }
section() { echo; echo "== $*"; }
check() { local name="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi; }
# outcome <exit code> <needle or '' or ~regex> <label>: the last wrapped command (see
# below) exited with that code and its output, held in $OUT, contains the needle.
outcome() {
  local code="$1" needle="$2" label="$3"
  if [[ "${PREV_RC:-}" != "$code" ]]; then bad "$label (exit ${PREV_RC:-?}, wanted $code)"; return; fi
  if [[ "$needle" == ~* ]]; then
    if ! grep -Eq -- "${needle#\~}" <<<"$OUT"; then bad "$label (output lacks /${needle#\~}/)"; sed 's/^/       /' <<<"$OUT" | tail -n 6; return; fi
  elif [[ -n "$needle" ]] && ! contains "$OUT" "$needle"; then
    bad "$label (output lacks: $needle)"; sed 's/^/       /' <<<"$OUT" | tail -n 6; return
  fi
  ok "$label"
}
# expect <exit code> <label> <command...>: run, compare the exit code
expect() { local code="$1" name="$2"; shift 2; local rc=0; "$@" >/dev/null 2>&1 || rc=$?; [[ "$rc" == "$code" ]] && ok "$name" || bad "$name (exit $rc, wanted $code)"; }
contains() { grep -qF -- "$2" <<<"$1"; }
free_port() { python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'; }
wait_http() {
  local deadline=$((SECONDS + $2)) code
  while ((SECONDS < deadline)); do
    code="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$1" || true)"
    [[ "$code" == "$3" ]] && return 0
    sleep 1
  done
  return 1
}

cat >"$WORK/mock.py" <<'PY'
import json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
NETWORK_FILE = sys.argv[1]
CALLS = []
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def reply(self, code, payload, content_type='application/json'):
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path != '/_calls':
            CALLS.append({'method': 'GET', 'path': self.path, 'body': ''})
        if self.path == '/_calls':
            return self.reply(200, CALLS)
        if self.path == '/supported':
            network = open(NETWORK_FILE).read().strip() if os.path.exists(NETWORK_FILE) else 'cardano:preprod'
            return self.reply(200, {'kinds': [{
                'x402Version': 2, 'scheme': 'exact', 'network': network,
                'extra': {'assetTransferMethods': ['default', 'masumi'],
                          'l1Confirmations': {'minimum': 0, 'maximum': 20}, 'areFeesSponsored': False}}],
                'extensions': [], 'signers': {}})
        if self.path in ('/health', '/ping', '/ping/fail'):
            return self.reply(200, {'ok': True})
        self.reply(404, {'error': 'not_found'})
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get('content-length') or 0)).decode('utf-8', 'replace')
        CALLS.append({'method': 'POST', 'path': self.path, 'body': body})
        if '/api/webhooks/' in self.path:
            self.send_response(204); self.send_header('Content-Length', '0'); self.end_headers()
        elif 'sendMessage' in self.path:
            self.reply(200, {'ok': True})
        else:
            self.reply(200, b'ok', 'text/plain')
ThreadingHTTPServer(('127.0.0.1', int(sys.argv[2])), Handler).serve_forever()
PY

MOCK_PORT="$(free_port)"
MOCK="http://127.0.0.1:$MOCK_PORT"
python3 "$WORK/mock.py" "$WORK/facilitator_network" "$MOCK_PORT" &
MOCK_PID=$!
facilitator_network() { echo "$1" >"$WORK/facilitator_network"; }
# count_exact <path> [method]: mock calls with exactly this path
count_exact() {
  curl -s -m 5 "$MOCK/_calls" | python3 -c 'import json, sys
calls = json.load(sys.stdin)
print(sum(1 for c in calls if c["path"] == sys.argv[1] and (len(sys.argv) == 2 or c["method"] == sys.argv[2])))' "$@"
}
# body_of <path-substring>: decoded request bodies of matching POSTs, one per line
body_of() {
  curl -s -m 5 "$MOCK/_calls" | python3 -c 'import json, sys
for c in json.load(sys.stdin):
    if sys.argv[1] in c["path"] and c["method"] == "POST": print(c["body"])' "$1"
}
export MOCK
export -f count_exact body_of

cleanup() {
  [[ -n "$MIP_PID" ]] && kill "$MIP_PID" >/dev/null 2>&1 || true
  [[ -n "$MOCK_PID" ]] && kill "$MOCK_PID" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

if ! command -v node >/dev/null 2>&1 || (( $(node -p 'process.versions.node.split(".")[0]') < 22 )); then
  echo "FAIL: Node.js 22+ is required (the fee CLI and the gateway run under it)"
  exit 1
fi

# ── 1. Static: scripts, routing, units ──────────────────────────────────────
section "static"
for script in "$BIN"/nightpay-*.sh "$BIN"/install-nightpay-services.sh "$BIN"/install-marketplace.sh "$BIN"/deploy-marketplace.sh; do
  check "syntax: $(basename "$script")" bash -n "$script"
done
OFF="$(bash "$BIN/nightpay-caddy.sh" example.test off)"
ON="$(bash "$BIN/nightpay-caddy.sh" example.test on)"
upstreams() { grep -oE 'reverse_proxy [0-9.:]+' | awk '{print $2}' | sort -u; }
check "routing off: every API path goes to MIP-003 on 8090" test "$(upstreams <<<"$OFF")" = 127.0.0.1:8090
check "routing off: three proxied API blocks" test "$(grep -c 'reverse_proxy' <<<"$OFF")" = 3
check "routing on: every API path goes through the gateway on 4020" test "$(upstreams <<<"$ON")" = 127.0.0.1:4020
check "routing: the facilitator is never proxied" bash -c "[[ '$OFF$ON' != *4022* ]]"
check "routing: the static site keeps its root" contains "$ON" 'root * /opt/nightpay-marketplace/current/ui'
expect 1 "routing: a bad domain is refused" bash "$BIN/nightpay-caddy.sh" 'bad domain' off
expect 1 "routing: a bad mode is refused" bash "$BIN/nightpay-caddy.sh" example.test sideways
UNITS="$ROOT/deploy/systemd"
for unit in "$UNITS"/*.service; do
  if [[ "$(basename "$unit")" != nightpay-alert@.service ]]; then
    check "$(basename "$unit") reports its failure" grep -q '^OnFailure=nightpay-alert@%p.service$' "$unit"
  fi
  while IFS= read -r target; do
    check "$(basename "$unit"): $target exists in the release" test -f "$ROOT/${target#/opt/nightpay-marketplace/current/}"
  done < <(grep -oE '/opt/nightpay-marketplace/current/[A-Za-z0-9_./-]+' "$unit" | sort -u)
done
for unit in "$UNITS"/*.timer; do
  service="$(sed -n 's/^Unit=//p' "$unit")"
  template="$service"
  if [[ "$template" == *@*.* && ! -f "$UNITS/$template" ]]; then template="${template%%@*}@.service"; fi
  check "$(basename "$unit"): schedules an existing service" test -f "$UNITS/$template"
  check "$(basename "$unit"): has a calendar" grep -q '^OnCalendar=' "$unit"
done
for timer in "$UNITS"/nightpay-sweep@*.timer; do
  check "$(basename "$timer"): has a service instance template" test -f "$UNITS/nightpay-sweep@.service"
done
check "gateway waits for the rail marker" grep -q '^ConditionPathExists=/etc/nightpay/x402-enabled$' "$UNITS/nightpay-x402-gateway.service"
check "facilitator waits for the rail marker" grep -q '^ConditionPathExists=/etc/nightpay/x402-enabled$' "$UNITS/nightpay-x402-facilitator.service"
check "facilitator: light profile only" bash -c "grep -q 'docker compose --profile light up -d' '$UNITS/nightpay-x402-facilitator.service' && ! grep -qE 'profile (full|yano)' '$UNITS/nightpay-x402-facilitator.service'"
check "API restarts on its own" grep -q '^Restart=always$' "$UNITS/nightpay-marketplace.service"
check "gateway restarts on its own" grep -q '^Restart=always$' "$UNITS/nightpay-x402-gateway.service"
check "the gateway runs as the service user, never root" grep -q '^User=nightpay$' "$UNITS/nightpay-x402-gateway.service"
check "no unit enables unverified payments" bash -c "! grep -rlE 'X402_ALLOW_UNVERIFIED|X402_OPERATOR_BYPASS' '$UNITS'"
check "no unit selects mainnet" bash -c "! grep -rl 'cardano:mainnet' '$UNITS'"
check "no unit holds a credential" bash -c "! grep -rlE 'MNEMONIC=|SECRET_KEY=[0-9a-f]|TOKEN=[0-9a-f]' '$UNITS'"
if command -v systemd-analyze >/dev/null 2>&1; then
  systemd-analyze verify "$UNITS"/*.service "$UNITS"/*.timer >"$WORK/verify.log" 2>&1 || true
  # systemd-analyze also reports unrelated system units and host paths. Only lines
  # about our units that are not an expected host dependency may fail the check.
  BAD_VERIFY="$(grep -iE 'nightpay-' "$WORK/verify.log"     | grep -viE 'docker\.service|/etc/nightpay/|marked (executable|world-writable)|/usr/bin/(node|docker) is not executable' || true)"
  if [[ -n "$BAD_VERIFY" ]]; then
    bad "systemd-analyze verify"
    sed 's/^/       /' <<<"$BAD_VERIFY" | head -n 12
  else
    ok "systemd-analyze verify: every unit loads"
  fi
else
  echo "  skip systemd-analyze verify (not installed)"
fi

# ── 2. A real MIP-003 server, as the service set will talk to it ────────────
section "fixture"
MIP_PORT="$(free_port)"
MIP="http://127.0.0.1:$MIP_PORT"
MIP_DATA="$WORK/data"
mkdir -p "$MIP_DATA" "$WORK/etc" "$WORK/backups" "$WORK/x402data"
MIP_SECRET="ops-test-operator-$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
marketplace_env() {
  cat >"$WORK/etc/marketplace.env" <<EOF
DATA_DIR=$MIP_DATA
JOB_TOKEN_SECRET=ops-test-job-secret
OPERATOR_SECRET_KEY=$MIP_SECRET
MIP_BIND_HOST=127.0.0.1
MIP003_PORT=$MIP_PORT
EOF
}
marketplace_env
cat >"$WORK/etc/ops.env" <<EOF
NIGHTPAY_ALERT_SITE=ops-test
EOF
DATA_DIR="$MIP_DATA" JOB_TOKEN_SECRET=ops-test-job-secret OPERATOR_SECRET_KEY="$MIP_SECRET" \
  MIP_BIND_HOST=127.0.0.1 MIP_WORKERS=1 MIP003_MODE=compat \
  bash "$ROOT/skills/nightpay/scripts/mip003-server.sh" "$MIP_PORT" >"$WORK/mip.log" 2>&1 &
MIP_PID=$!
if wait_http "$MIP/availability" 60 200; then ok "MIP-003 is up on port $MIP_PORT"; else
  bad "MIP-003 did not start"; tail -n 20 "$WORK/mip.log"; echo "FAILED: $FAIL"; exit 1
fi
check "mock webhook / dead-man's switch / facilitator is up" wait_http "$MOCK/health" 20 200
facilitator_network cardano:preprod
scheduled() {  # -> exit code in PREV_RC, output in $OUT
  NIGHTPAY_ETC_DIR="$WORK/etc" bash "$BIN/nightpay-scheduled.sh" "$@" >"$WORK/scheduled.out" 2>&1
  PREV_RC=$?; OUT="$(cat "$WORK/scheduled.out")"; return "$PREV_RC"
}
health() {  # health [VAR=value ...] -> exit code of the check, output in $OUT
  env NIGHTPAY_CHECK_UNITS=0 NIGHTPAY_API_URL="$MIP" NIGHTPAY_DATA_DIR="$MIP_DATA" NIGHTPAY_BACKUP_DIR="$WORK/backups" \
      NIGHTPAY_HEALTH_STATE_DIR="$WORK/health-state" NIGHTPAY_OPS_ENV="$WORK/etc/ops.env" "$@" \
      bash "$BIN/nightpay-health.sh" >"$WORK/health.out" 2>&1
  PREV_RC=$?
  OUT="$(cat "$WORK/health.out")"
  return "$PREV_RC"
}
alert() {  # alert <unit prefix> [VAR=value ...] -> exit code of the reporter
  local unit="$1"; shift
  env NIGHTPAY_OPS_ENV="$WORK/etc/ops.env" NIGHTPAY_ALERT_STATE_DIR="$WORK/alert-state" "$@" \
      bash "$BIN/nightpay-alert.sh" "$unit" >"$WORK/alert.out" 2>&1
  PREV_RC=$?
  OUT="$(cat "$WORK/alert.out")"
  return "$PREV_RC"
}
rail() {  # rail <action> [VAR=value ...] -> exit code of the rail script
  local action="$1"; shift
  env NIGHTPAY_ETC_DIR="$WORK/etc" NIGHTPAY_FACILITATOR_URL="$MOCK" "$@" \
      bash "$BIN/nightpay-rail.sh" "$action" example.test >"$WORK/rail.out" 2>&1
  PREV_RC=$?
  OUT="$(cat "$WORK/rail.out")"
  return "$PREV_RC"
}

# ── 3. Backup ────────────────────────────────────────────────────────────────
section "backup"
printf 'OPERATOR_SECRET_KEY=ops-test-not-a-real-secret\n' >"$WORK/etc/marketplace.env"
backup() { env NIGHTPAY_DATA_DIR="$MIP_DATA" NIGHTPAY_BACKUP_DIR="$WORK/backups" NIGHTPAY_BACKUP_ETC="$WORK/etc" "$@" bash "$BIN/nightpay-backup.sh"; }
backup >"$WORK/backup.out" 2>&1
BACKUP_RC=$?
check "backup: exits 0" test "$BACKUP_RC" = 0
check "backup: reports ok" grep -q '^backup ok:' "$WORK/backup.out"
ARCHIVE="$(sed -n 's/^backup ok: \(nightpay-[0-9TZ]*\.tar\.gz\).*/\1/p' "$WORK/backup.out" | head -n 1)"
check "backup: the archive exists" test -f "$WORK/backups/$ARCHIVE"
check "backup: archive mode 600" test "$(stat -c %a "$WORK/backups/$ARCHIVE")" = 600
check "backup: directory mode 700" test "$(stat -c %a "$WORK/backups")" = 700
check "backup: latest pointer names it" grep -q "^$ARCHIVE " "$WORK/backups/latest"
check "backup: holds the database" bash -c "tar -tzf '$WORK/backups/$ARCHIVE' | grep -qx 'state/jobs.db'"
check "backup: holds the env files" bash -c "tar -tzf '$WORK/backups/$ARCHIVE' | grep -qx 'etc/marketplace.env'"
check "backup: no lock or sidecar files inside" bash -c "! tar -tzf '$WORK/backups/$ARCHIVE' | grep -Eq 'write-lock|-wal|-shm|-journal'"
restore() { rm -rf "$WORK/restore"; mkdir -p "$WORK/restore"; tar -C "$WORK/restore" -xzf "$WORK/backups/$1"; }
restore "$ARCHIVE"
check "restore: the database copy is intact, complete and self-contained" python3 - "$WORK/restore/state/jobs.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
assert db.execute("SELECT count(*) FROM sqlite_master WHERE name='agents'").fetchone()[0] == 1
PY
check "backup: nothing is left staging" bash -c "! ls -d '$WORK'/backups/.stage.* >/dev/null 2>&1"

# A backup taken while the server is writing must still restore: the copy goes through
# SQLite's online backup API, not cp.
cat >"$WORK/writer.py" <<'PY'
import json, sys, threading, time, urllib.request
base, deadline, out = sys.argv[1], time.time() + 20, sys.argv[2]
def hammer(worker):
    posted = 0
    while time.time() < deadline:
        body = json.dumps({'amount_specks': 1000, 'visibility': 'public',
                           'input_data': {'description': f'ops backup load {worker} {posted}'}}).encode()
        try:
            urllib.request.urlopen(urllib.request.Request(base + '/start_job', data=body,
                                   headers={'Content-Type': 'application/json'}), timeout=5).read()
            posted += 1
        except OSError:
            time.sleep(0.05)
    print(posted)
threads = [threading.Thread(target=hammer, args=(n,)) for n in range(4)]
for t in threads: t.start()
for t in threads: t.join()
PY
python3 "$WORK/writer.py" "$MIP" "$WORK/posted" >"$WORK/posted" 2>/dev/null &
WRITER_PID=$!
sleep 1
backup >"$WORK/backup2.out" 2>&1
wait "$WRITER_PID" 2>/dev/null || true
ARCHIVE2="$(sed -n 's/^backup ok: \(nightpay-[0-9TZ]*\.tar\.gz\).*/\1/p' "$WORK/backup2.out" | head -n 1)"
restore "$ARCHIVE2"
check "backup under load: restores intact with the rows written so far" python3 - "$WORK/restore/state/jobs.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
assert db.execute('SELECT count(*) FROM jobs').fetchone()[0] > 0, 'no jobs captured'
PY

# Retention: old archives go, the newest NIGHTPAY_KEEP_MIN stay whatever their age.
rm -f "$WORK"/backups/nightpay-*.tar.gz "$WORK/backups/latest"
for day in 01 02 03 04 05 06; do
  touch -d '2020-01-01 UTC' "$WORK/backups/nightpay-202001${day}T000000Z.tar.gz"
done
backup NIGHTPAY_KEEP_DAYS=35 NIGHTPAY_KEEP_MIN=4 >"$WORK/backup3.out" 2>&1
check "retention: pruned the stale beyond the four newest" grep -q 'pruned 3' "$WORK/backup3.out"
check "retention: the newest four remain" test "$(ls "$WORK"/backups/nightpay-*.tar.gz | wc -l)" = 4
NEWEST="$(basename "$(ls -t "$WORK"/backups/nightpay-*.tar.gz | head -n 1)")"
check "retention: latest points at the newest archive" grep -q "^$NEWEST " "$WORK/backups/latest"
marketplace_env

# ── 4. Scheduled jobs ────────────────────────────────────────────────────────
section "scheduled jobs"
if scheduled fees-reconcile; then ok "fees-reconcile: exits 0"; else bad "fees-reconcile: exit $?"; sed 's/^/       /' "$WORK/scheduled.out"; fi
check "fees-reconcile: reports the ledger as consistent" grep -q '^fees-reconcile: booked 0 missing row(s); [0-9]* ledger entries; balances consistent' "$WORK/scheduled.out"
if scheduled fees-sweep; then ok "fees-sweep: exits 0 on an empty ledger"; else bad "fees-sweep: exit $?"; sed 's/^/       /' "$WORK/scheduled.out"; fi
check "fees-sweep: says the ledger is empty" grep -q '^fees-sweep: ledger is empty' "$WORK/scheduled.out"
for job in refund-unclaimed optimistic-sweep split-unselected; do
  if scheduled "$job"; then ok "$job without settlement: exits 0 (SKIP)"; else bad "$job without settlement: exit $?"; sed 's/^/       /' "$WORK/scheduled.out"; fi
  check "$job without settlement: says what is missing" grep -q "^SKIP $job: settlement is not configured yet (MASUMI_API_KEY OPERATOR_ADDRESS RECEIPT_CONTRACT_ADDRESS missing" "$WORK/scheduled.out"
done
cat >"$WORK/etc/settlement.env" <<EOF
MASUMI_API_KEY=ops-test-not-a-real-key
OPERATOR_ADDRESS=$(printf 'a%.0s' {1..64})
RECEIPT_CONTRACT_ADDRESS=$(printf 'b%.0s' {1..64})
EOF
if scheduled refund-unclaimed; then ok "refund-unclaimed with settlement: scans MIP-003 and exits 0"; else bad "refund-unclaimed with settlement: exit $?"; sed 's/^/       /' "$WORK/scheduled.out"; fi
check "refund-unclaimed with settlement: ran gateway.sh against the configured server" grep -q 'Scanning for unclaimed refunds' "$WORK/scheduled.out"
if scheduled optimistic-sweep; then ok "optimistic-sweep with settlement: scans MIP-003 and exits 0"; else bad "optimistic-sweep with settlement: exit $?"; sed 's/^/       /' "$WORK/scheduled.out"; fi
check "optimistic-sweep with settlement: ran gateway.sh against the configured server" grep -q 'Scanning for auto-approvable jobs' "$WORK/scheduled.out"
if scheduled split-unselected; then ok "split-unselected with settlement: scans MIP-003 and exits 0"; else bad "split-unselected with settlement: exit $?"; sed 's/^/       /' "$WORK/scheduled.out"; fi
scheduled bogus-job
outcome 2 '' "an unknown job is refused with exit 2"
printf 'DATA_DIR=%s\nMIP003_PORT=%s\n' "$MIP_DATA" "$MIP_PORT" >"$WORK/etc/marketplace.env"
scheduled fees-sweep
outcome 1 '~^fees-sweep: OPERATOR_SECRET_KEY is not set' "fees-sweep without the operator token fails loudly"
marketplace_env
rm -f "$WORK/etc/settlement.env"

# ── 5. Health check ──────────────────────────────────────────────────────────
section "health"
if health; then ok "health: a healthy server passes"; else bad "health: expected exit 0"; fi
check "health: prints health: OK" contains "$OUT" "health: OK"
check "health: api available line" grep -q '^\[OK\]   api: available' <<<"$OUT"
check "health: catalog query" grep -q '^\[OK\]   api: catalog query answers HTTP 200' <<<"$OUT"
check "health: write-ahead log" grep -q '^\[OK\]   db: ' <<<"$OUT"
check "health: rail reported as not activated" grep -q '^\[INFO\] rail: payment rail not activated' <<<"$OUT"
check "health: unit checks skipped on request" bash -c "! grep -q 'service:' <<<'$OUT'"
if health NIGHTPAY_DISK_WARN=0; then ok "health: a disk warning alone does not fail"; else bad "health: disk warn"; fi
check "health: disk warning shown" grep -q '^\[WARN\] disk: ' <<<"$OUT"
if health NIGHTPAY_BACKUP_MAX_AGE_HOURS=1; then ok "health: a fresh backup passes"; else bad "health: fresh backup"; fi
check "health: backup age reported" grep -q '^\[OK\]   backup: newest is 0h old' <<<"$OUT"
touch -d '3 hours ago' "$WORK"/backups/nightpay-*.tar.gz "$WORK/backups/latest"
if health NIGHTPAY_BACKUP_MAX_AGE_HOURS=1; then bad "health: a stale backup must fail"; else ok "health: a stale backup fails"; fi
check "health: stale backup reported" grep -q '^\[FAIL\] backup: newest backup is 3h old' <<<"$OUT"
rm -f "$WORK"/backups/nightpay-*.tar.gz
if health NIGHTPAY_BACKUP_MAX_AGE_HOURS=1; then ok "health: no backup yet is a grace warning, not a failure"; else bad "health: grace"; fi
check "health: grace warning shown" grep -q '^\[WARN\] backup: none yet (grace period)' <<<"$OUT"

# Dead-man's switch: a pass pings, a failure pings /fail.
if health NIGHTPAY_HEALTHCHECK_PING_URL="$MOCK/ping"; then ok "health: pass with a dead-man's switch"; else bad "health: pass with switch"; fi
check "dead-man's switch: pinged on pass" bash -c "[[ \$(count_exact /ping GET) -ge 1 ]]"

kill "$MIP_PID" 2>/dev/null || true
wait "$MIP_PID" 2>/dev/null || true
MIP_PID=""
rm -rf "$WORK/health-state"
if health NIGHTPAY_HEAL=1 NIGHTPAY_HEAL_AFTER=2 NIGHTPAY_HEALTHCHECK_PING_URL="$MOCK/ping"; then bad "health: a down server must fail"; else ok "health: a down server fails"; fi
check "health: failure names the API" grep -q '^\[FAIL\] api: no answer from' <<<"$OUT"
check "health: FAILED summary" contains "$OUT" "health: FAILED (1 check(s))"
check "dead-man's switch: /fail pinged on failure" bash -c "[[ \$(count_exact /ping/fail GET) -ge 1 ]]"
health NIGHTPAY_HEAL=1 NIGHTPAY_HEAL_AFTER=2 || true
health NIGHTPAY_HEAL=1 NIGHTPAY_HEAL_AFTER=2 || true
check "health: three failures in a row are counted" test "$(cat "$WORK/health-state/api_fails")" = 3
if [[ "$(id -u)" != 0 ]]; then
  check "health: self-heal is not attempted without root" grep -q '^\[WARN\] heal: restarting nightpay-marketplace.service needs root and systemd' <<<"$OUT"
else
  echo "  (root: the heal path is exercised under systemd below)"
fi
head -c 2100000 /dev/zero | tr '\0' 'x' >"$MIP_DATA/jobs.db-wal"
if health NIGHTPAY_WAL_MAX_MB=1 NIGHTPAY_HEAL=0; then bad "health: an oversized WAL must fail"; else ok "health: an oversized write-ahead log fails"; fi
check "health: WAL failure reported" grep -q '^\[FAIL\] db: write-ahead log is 2 MB (limit 1 MB)' <<<"$OUT"
rm -f "$MIP_DATA/jobs.db-wal"

# ── 6. Alerts ────────────────────────────────────────────────────────────────
section "alerts"
if alert nightpay-backup.service; then ok "alert without a webhook: exits 0"; else bad "alert without a webhook: exit $?"; fi
check "alert without a webhook: still names the unit in the journal" grep -q '^NightPay \[ops-test\]: nightpay-backup.service failed' <<<"$OUT"
check "alert without a webhook: nothing is posted" test "$(count_exact /webhook POST)" = 0
if alert nightpay-backup.service NIGHTPAY_ALERT_WEBHOOK_URL="$MOCK/webhook"; then ok "alert: Slack-compatible webhook accepted"; else bad "alert: webhook exit $?"; sed 's/^/       /' <<<"$OUT"; fi
check "alert: JSON text carries the unit and the site" bash -c "body_of /webhook | tail -n 1 | python3 -c 'import json,sys; t=json.load(sys.stdin)[\"text\"]; assert \"nightpay-backup.service failed\" in t and \"ops-test\" in t'"
alert nightpay-backup.service NIGHTPAY_ALERT_WEBHOOK_URL="$MOCK/webhook"
check "alert: the same failure is not posted twice within the hour" test "$(count_exact /webhook POST)" = 1
alert nightpay-backup.service NIGHTPAY_ALERT_WEBHOOK_URL="$MOCK/webhook" NIGHTPAY_ALERT_DEDUPE_SECONDS=0
check "alert: posted again once the dedupe window is lifted" test "$(count_exact /webhook POST)" = 2
alert nightpay-backup.service NIGHTPAY_ALERT_WEBHOOK_URL="$MOCK/api/webhooks/123/abc" NIGHTPAY_ALERT_DEDUPE_SECONDS=0
check "alert: Discord shape is chosen from the URL" bash -c "body_of /api/webhooks/ | python3 -c 'import json,sys; assert \"content\" in json.loads(sys.stdin.read())'"
alert nightpay-backup.service NIGHTPAY_ALERT_WEBHOOK_URL="$MOCK/webhook" NIGHTPAY_ALERT_WEBHOOK_FORMAT=telegram NIGHTPAY_ALERT_TELEGRAM_CHAT_ID=4242 NIGHTPAY_ALERT_DEDUPE_SECONDS=0
check "alert: Telegram shape sends chat_id and text" bash -c "body_of /webhook | tail -n 1 | python3 -c 'import sys, urllib.parse; q=urllib.parse.parse_qs(sys.stdin.read()); assert q[\"chat_id\"]==[\"4242\"] and \"nightpay-backup.service failed\" in q[\"text\"][0]'"
alert nightpay-backup.service NIGHTPAY_ALERT_WEBHOOK_URL="$MOCK/webhook" NIGHTPAY_ALERT_WEBHOOK_FORMAT=telegram NIGHTPAY_ALERT_DEDUPE_SECONDS=0
outcome 1 '' "alert: Telegram without a chat id is a configuration error"
alert nightpay-backup.service NIGHTPAY_ALERT_WEBHOOK_URL="http://127.0.0.1:9/webhook" NIGHTPAY_ALERT_DEDUPE_SECONDS=0
outcome 1 '' "alert: an unreachable webhook is an error, so the failure is not lost"
check "alert: the webhook URL never appears in the output" bash -c "! grep -q '127.0.0.1:9' <<<'$OUT'"
alert "bad name.service"
outcome 2 '' "alert: a malformed unit name is refused"
check "redaction: bearer credentials, long hex and blobs are removed; ids and amounts stay" python3 - "$BIN" <<'PY'
import subprocess, sys
bin_dir = sys.argv[1]
sample = "\n".join([
    "Authorization: Bearer abcDEF0123.-_x",
    "commitment 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "blob QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZnaGlqa2xtbm9wcXJzdHV2d3h5ejAxMjM0NTY3ODkwQUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZnaGlqa2xtbm9wcXJzdHV2d3h5ejAxMjM0NTY3ODkw",
    "token: s3cr3t-value",
    "job fee 200 bps",
    "AUTO-REFUND OK: 5f2c7c1a-9f3b-4c5d-8e7a-6b5c4d3e2f1a",
])
out = subprocess.run(["bash", "-c", f'source "{bin_dir}/nightpay-lib.sh"; nightpay_redact'], input=sample,
                     capture_output=True, text=True, check=True).stdout
assert "Bearer <redacted>" in out and "abcDEF0123" not in out, out
assert "commitment <hex>" in out and "0123456789abcdef" not in out, out
assert "blob <blob>" in out, out
assert "token: <redacted>" in out and "s3cr3t-value" not in out, out
assert "job fee 200 bps" in out, out
assert "5f2c7c1a-9f3b-4c5d-8e7a-6b5c4d3e2f1a" in out, out
PY

# ── 7. Payment rail script: the configuration gate (activation needs root + Caddy) ─
section "payment rail"
RAIL_ENV="$WORK/etc/x402.env"
PREPROD_PAY_TO='addr_test1vz9d7ydn7r0m6jv8h0n7x5zq3m4y6k2w8s9p0c1d2e3f4g5h6j7k8l9m0n'
MAINNET_PAY_TO='addr1vz9d7ydn7r0m6jv8h0n7x5zq3m4y6k2w8s9p0c1d2e3f4g5h6j7k8l9m0n'
TREASURY='addr_test1vz9d7ydn7r0m6jv8h0n7x5zq3m4y6k2w8s9p0c1d2e3f4g5h6j7k8l9m0q'
rail_env() {  # rail_env [extra lines...]
  {
    echo "X402_ENABLED=1"
    echo "X402_NETWORKS=cardano:preprod"
    echo "X402_PAY_TO_PREPROD=$PREPROD_PAY_TO"
    echo "X402_PAY_TO_MAINNET=$MAINNET_PAY_TO"
    echo "X402_TREASURY_ADDRESS_PREPROD=$TREASURY"
    echo "X402_OPERATOR_TOKEN=$MIP_SECRET"
    echo "X402_DATA_DIR=$WORK/x402data"
    printf '%s\n' "$@"
  } >"$RAIL_ENV"
}
rm -f "$RAIL_ENV"
rail status
outcome 0 '~^rail marker: absent' "status without a configuration: no marker"
outcome 0 '~^config: .*x402.env not found' "status without a configuration says so"
rail preflight
outcome 1 '' "preflight without a configuration fails"
rail_env "X402_NETWORKS=cardano:preprod" "X402_PAY_TO_PREPROD="
rail preflight
outcome 1 '~X402_PAY_TO_PREPROD \(or X402_PAY_TO\) is required' "preflight: a missing payTo fails"
rail_env "X402_OPERATOR_TOKEN=something-else"
rail preflight
outcome 1 'X402_OPERATOR_TOKEN must equal OPERATOR_SECRET_KEY' "preflight: a mismatched operator token fails"
rail_env "X402_NETWORKS=cardano:mainnet"
rail preflight
outcome 1 'cardano:mainnet is selected. Mainnet is an explicit human decision' "preflight: mainnet without an explicit allowance is refused"
rail_env "X402_NETWORKS=cardano:mainnet" "X402_OPERATOR_BYPASS=1" "NIGHTPAY_ALLOW_MAINNET=1"
rail preflight
outcome 1 'X402_OPERATOR_BYPASS is a test switch' "preflight: the test bypass is refused with mainnet"
rail_env
rail preflight
outcome 0 '~^preflight: OK' "preflight: a valid preprod configuration passes"
check "preflight: reports the network" grep -q '^config: valid for cardano:preprod' <<<"$OUT"
facilitator_network cardano:mainnet
rail preflight
outcome 1 'does not advertise the exact scheme on cardano:preprod' "preflight: a facilitator on another network fails"
facilitator_network cardano:preprod
rail status
outcome 0 '~^gateway /x402/health: HTTP 000' "status: the gateway is reported as down"
outcome 0 '~^facilitator health: HTTP 200' "status: the facilitator is reported as up"
rail activate
outcome 1 '' "activate: stops at the first unmet precondition"
check "activate: changed nothing" test ! -e "$WORK/etc/x402-enabled"

# ── 8. Maintenance ───────────────────────────────────────────────────────────
section "maintenance"
for n in 1 2 3 4 5 6 7; do
  mkdir -p "$WORK/releases/2026010${n}T000000Z-aaaaaa$n"
  touch -d "2026-01-0${n} UTC" "$WORK/releases/2026010${n}T000000Z-aaaaaa$n"
done
NIGHTPAY_DATA_DIR="$MIP_DATA" NIGHTPAY_RELEASES_DIR="$WORK/releases" NIGHTPAY_KEEP_RELEASES=5 \
  bash "$BIN/nightpay-maintenance.sh" >"$WORK/maint.out" 2>&1
MAINT_RC=$?
check "maintenance: exits 0" test "$MAINT_RC" = 0
check "maintenance: reports the database intact" grep -q '^  ok jobs.db: .* integrity ok' "$WORK/maint.out"
check "maintenance: pruned the two oldest releases" grep -q '^  pruned ' "$WORK/maint.out"
check "maintenance: five releases remain" test "$(ls -d "$WORK"/releases/*/ | wc -l)" = 5
check "maintenance: OK line" grep -q '^maintenance: OK' "$WORK/maint.out"
printf 'not a database' >"$MIP_DATA/broken.db"
NIGHTPAY_DATA_DIR="$MIP_DATA" NIGHTPAY_RELEASES_DIR="$WORK/releases" bash "$BIN/nightpay-maintenance.sh" >"$WORK/maint2.out" 2>&1
MAINT2_RC=$?
check "maintenance: a corrupt database fails the run" test "$MAINT2_RC" = 1
check "maintenance: names the corrupt file" grep -q '^  FAIL broken.db' "$WORK/maint2.out"
rm -f "$MIP_DATA/broken.db"

# ── 9. For real, under systemd (root only) ───────────────────────────────────
section "systemd"
if [[ "$(id -u)" != 0 || ! -d /run/systemd/system ]]; then
  echo "  skipped: needs root on a host where systemd is PID 1 (sudo bash test/ops-services.sh in WSL or a VM)"
elif ls -d /opt/nightpay-marketplace /etc/nightpay /var/lib/nightpay /var/lib/nightpay-backups /opt/nightpay-facilitator >/dev/null 2>&1 || id nightpay >/dev/null 2>&1; then
  echo "  skipped: a NightPay install already exists on this host; the test never touches one"
else
  cleanup_root() {
    systemctl disable --now 'nightpay-*.timer' 'nightpay-sweep@*.timer' >/dev/null 2>&1 || true
    systemctl stop 'nightpay-*' 'nightpay-sweep@*' >/dev/null 2>&1 || true
    rm -rf /etc/systemd/system/nightpay-* /etc/systemd/system/timers.target.wants/nightpay-* /run/nightpay-health /run/nightpay-alert
    systemctl daemon-reload
    systemctl reset-failed 'nightpay-*' 'nightpay-sweep@*' >/dev/null 2>&1 || true
    rm -rf /opt/nightpay-marketplace /etc/nightpay /var/lib/nightpay /var/lib/nightpay-backups /usr/local/libexec/nightpay-test
    userdel nightpay >/dev/null 2>&1 || true
  }
  trap 'cleanup; cleanup_root' EXIT
  useradd --system --home /var/lib/nightpay --shell /usr/sbin/nologin nightpay
  install -d -o nightpay -g nightpay -m 700 /var/lib/nightpay
  install -d -m 750 -o root -g nightpay /etc/nightpay
  cat >/etc/nightpay/marketplace.env <<EOF
DATA_DIR=/var/lib/nightpay
JOB_TOKEN_SECRET=ops-test-job-secret
OPERATOR_SECRET_KEY=$MIP_SECRET
MIP_BIND_HOST=127.0.0.1
MIP003_MODE=compat
EOF
  cat >/etc/nightpay/ops.env <<EOF
NIGHTPAY_ALERT_SITE=ops-test
NIGHTPAY_ALERT_WEBHOOK_URL=$MOCK/webhook
NIGHTPAY_ALERT_DEDUPE_SECONDS=0
EOF
  REL=/opt/nightpay-marketplace/releases/test
  mkdir -p "$REL" /opt/nightpay-marketplace
  cp -a "$ROOT/bin" "$ROOT/skills" "$ROOT/deploy" "$ROOT/package.json" "$ROOT/package-lock.json" "$REL/"
  mkdir -p "$REL/x402" && cp -a "$ROOT/x402/src" "$ROOT/x402/package.json" "$ROOT/x402/terms" "$ROOT/x402/actions.example.json" "$REL/x402/"
  cp -a "$ROOT/node_modules" /opt/nightpay-marketplace/node_modules
  ln -sfn "$REL" /opt/nightpay-marketplace/current
  bash "$BIN/install-nightpay-services.sh" "$REL" >"$WORK/install.out" 2>&1
  check "install: exits 0" test "$?" = 0
  check "install: the units are in place" test -f /etc/systemd/system/nightpay-marketplace.service
  # Test-only: the sweep units get the Node this test runs under. A Node under /root or
# /home is unreadable for the service user, so copy the binary somewhere world-executable.
NODE_BIN="$(command -v node)"
NODE_DIR="$(dirname "$NODE_BIN")"
if [[ "$(realpath "$NODE_BIN")" == /root/* || "$(realpath "$NODE_BIN")" == /home/* ]]; then
  install -d -m 755 /usr/local/libexec/nightpay-test
  install -m 755 "$NODE_BIN" /usr/local/libexec/nightpay-test/node
  NODE_DIR=/usr/local/libexec/nightpay-test
fi
PROTECT=""
case "$NODE_DIR" in /root/*|/home/*) PROTECT="ProtectHome=no" ;; esac
mkdir -p /etc/systemd/system/nightpay-sweep@.service.d
printf '[Service]\nEnvironment=PATH=%s:/usr/bin:/bin\n%s\n' "$NODE_DIR" "$PROTECT" >/etc/systemd/system/nightpay-sweep@.service.d/override.conf
systemctl daemon-reload
  systemctl start nightpay-marketplace.service
  check "systemd: the API comes up under its unit" wait_http http://127.0.0.1:8090/availability 90 200
  check "systemd: the API runs as the service user" test "$(ps -o user= -p "$(systemctl show -p MainPID --value nightpay-marketplace.service)")" = nightpay
  check "systemd: the API listens on loopback only" bash -c "[[ \"\$(ss -ltn | awk '{print \$4}' | grep -E ':8090\$')\" == 127.0.0.1:8090 ]]"
  TIMERS=(nightpay-health.timer nightpay-backup.timer nightpay-maintenance.timer
          nightpay-sweep@refund-unclaimed.timer nightpay-sweep@optimistic-sweep.timer
          nightpay-sweep@split-unselected.timer nightpay-sweep@fees-reconcile.timer
          nightpay-sweep@fees-sweep.timer)
  for timer in "${TIMERS[@]}"; do
    check "systemd: $timer is active and enabled" bash -c "systemctl is-active --quiet '$timer' && systemctl is-enabled --quiet '$timer'"
  done
  check "systemd: rail units are enabled but inactive until activated" bash -c "
    systemctl is-enabled --quiet nightpay-x402-gateway.service nightpay-x402-facilitator.service
    [[ \"\$(systemctl is-active nightpay-x402-gateway.service)\" == inactive ]]
    [[ \"\$(systemctl is-active nightpay-x402-facilitator.service)\" == inactive ]]"
  run_unit() { systemctl reset-failed "$1" 2>/dev/null || true; systemctl start "$1" >/dev/null 2>&1; [[ "$(systemctl show -p Result --value "$1")" == success ]]; }
  unit_log() { journalctl --no-pager -o cat -u "$1" -n 200 2>/dev/null; }
  # Run the health unit and judge it by what it printed, not by a Result property a
  # concurrently firing timer could race with.
  health_unit_ok() {
    local since
    since="$(date '+%Y-%m-%d %H:%M:%S')"
    systemctl reset-failed nightpay-health.service 2>/dev/null || true
    systemctl start nightpay-health.service >/dev/null 2>&1 || true
    for attempt in $(seq 1 40); do
      [[ "$(systemctl is-active nightpay-health.service)" == inactive ]] && break
      sleep 0.25
    done
    journalctl --no-pager -o cat -u nightpay-health.service --since "$since" 2>/dev/null | grep -q '^health: OK$'
  }
  export -f run_unit unit_log health_unit_ok
  check "systemd: the health unit passes against the live service set" health_unit_ok
  check "systemd: the health unit saw all eight timers" bash -c "unit_log nightpay-health.service | grep -q '^\[OK\]   timers: 8 scheduled'"
  check "systemd: the state directory is writable by the service user" bash -c "unit_log nightpay-health.service | grep -q '^\[OK\]   disk: state directory is writable by nightpay'"
  check "systemd: no NightPay unit is in a failed state" bash -c "! systemctl list-units --state=failed --no-legend 'nightpay-*' | grep -q ."
  # Timers would fire while this test stops the API on purpose; drive the units by
  # hand, then start the timers again (explicit list: systemctl does not glob here).
  systemctl stop "${TIMERS[@]}" >/dev/null 2>&1 || true
  check "systemd: the backup unit writes a 600 archive" bash -c "run_unit nightpay-backup.service && [[ \"\$(stat -c %a /var/lib/nightpay-backups/nightpay-*.tar.gz)\" == 600 ]]"
  check "systemd: the backup holds the database and the env file" bash -c "tar -tzf /var/lib/nightpay-backups/nightpay-*.tar.gz | grep -qx 'etc/marketplace.env' && tar -tzf /var/lib/nightpay-backups/nightpay-*.tar.gz | grep -qx 'state/jobs.db'"
  check "systemd: fees-reconcile runs under its unit" bash -c "run_unit nightpay-sweep@fees-reconcile.service && unit_log nightpay-sweep@fees-reconcile.service | grep -q '^fees-reconcile: booked'"
  check "systemd: fees-sweep runs under its unit" bash -c "run_unit nightpay-sweep@fees-sweep.service && unit_log nightpay-sweep@fees-sweep.service | grep -q '^fees-sweep: '"
  check "systemd: refund-unclaimed skips cleanly without settlement" bash -c "run_unit nightpay-sweep@refund-unclaimed.service && unit_log nightpay-sweep@refund-unclaimed.service | grep -q '^SKIP refund-unclaimed'"
  check "systemd: maintenance runs under its unit" run_unit nightpay-maintenance.service

  # Self-heal: a stopped API is restarted by the health check after three failed checks.
  systemctl stop nightpay-marketplace.service
  systemctl start nightpay-health.service >/dev/null 2>&1 || true
  systemctl start nightpay-health.service >/dev/null 2>&1 || true
  check "self-heal: two failures do not restart yet" bash -c "! systemctl is-active --quiet nightpay-marketplace.service"
  systemctl start nightpay-health.service >/dev/null 2>&1 || true
  check "self-heal: the third failed check restarts the API" wait_http http://127.0.0.1:8090/availability 60 200
  check "self-heal: the restart is on record" bash -c "unit_log nightpay-health.service | grep -q '^\[FAIL\] heal: API failed 3 checks in a row; restarted nightpay-marketplace.service'"
  check "self-heal: the restart reached the webhook" bash -c "body_of /webhook | grep -q 'restarted nightpay-marketplace.service'"
  # The health check verifies the timers too, so bring them back before the passing run.
  systemctl start "${TIMERS[@]}" >/dev/null 2>&1 || true
  check "self-heal: the next check passes again" health_unit_ok
  check "self-heal: recovery is noted" bash -c "unit_log nightpay-health.service | grep -q '^\[INFO\] heal: API answered again'"
  check "self-heal: the passing run is healthy" bash -c "unit_log nightpay-health.service | grep -q '^health: OK'"
  systemctl stop "${TIMERS[@]}" >/dev/null 2>&1 || true

  # Crash restart: systemd itself brings the API back.
  kill -9 "$(systemctl show -p MainPID --value nightpay-marketplace.service)"
  check "crash: systemd restarts the API on its own" wait_http http://127.0.0.1:8090/availability 60 200

  # Alert pipeline: a failing unit reaches the webhook through OnFailure.
  BEFORE="$(count_exact /webhook POST)"
  systemctl reset-failed 'nightpay-sweep@*' 'nightpay-alert@*' >/dev/null 2>&1 || true
  systemctl start nightpay-sweep@bogus.service >/dev/null 2>&1 || true
  check "alert pipeline: the failed job is in failed state" bash -c "systemctl is-failed --quiet nightpay-sweep@bogus.service"
  # OnFailure is dispatched asynchronously; give the reporter a few seconds.
  for attempt in $(seq 1 30); do
    unit_log nightpay-alert@nightpay-sweep.service | grep -q 'unit(s): nightpay-sweep@bogus.service' && break
    sleep 0.5
  done
  check "alert pipeline: OnFailure ran the reporter" bash -c "[[ \"\$(systemctl show -p Result --value nightpay-alert@nightpay-sweep.service)\" == success ]]"
  check "alert pipeline: the reporter names the failed instance in its journal" bash -c "unit_log nightpay-alert@nightpay-sweep.service | grep -q 'unit(s): nightpay-sweep@bogus.service'"
  check "alert pipeline: the webhook received it" bash -c "[[ \$(count_exact /webhook POST) -gt $BEFORE ]] && body_of /webhook | grep -q 'nightpay-sweep.service failed'"
  systemctl reset-failed 'nightpay-*' 'nightpay-sweep@*' >/dev/null 2>&1 || true

  # Timers back on; the health timer fires on its own at the next minute.
  systemctl start "${TIMERS[@]}" >/dev/null 2>&1 || true
  ALL_ACTIVE=1
  for timer in "${TIMERS[@]}"; do systemctl is-active --quiet "$timer" || ALL_ACTIVE=0; done
  check "timer: all eight timers are active again" test "$ALL_ACTIVE" = 1
  SINCE="$(date '+%Y-%m-%d %H:%M:%S')"
  sleep $((61 - 10#$(date +%S)))
  DEADLINE=$((SECONDS + 75))
  FIRED=0
  while ((SECONDS < DEADLINE)); do
    if journalctl --no-pager -o cat -u nightpay-health.service --since "$SINCE" 2>/dev/null | grep -q '^health: OK'; then FIRED=1; break; fi
    sleep 3
  done
  check "timer: the health check fired by itself within the minute" test "$FIRED" = 1
  cleanup_root
  trap cleanup EXIT
  check "cleanup: nothing of the test install remains" bash -c "! ls -d /opt/nightpay-marketplace /etc/nightpay /var/lib/nightpay /var/lib/nightpay-backups /etc/systemd/system/nightpay-* >/dev/null 2>&1 && ! id nightpay >/dev/null 2>&1"
fi

echo
echo "ops services: $PASS passed, $FAIL failed"
[[ "$FAIL" == 0 ]]
