#!/usr/bin/env bash
# NightPay health check — installed as nightpay-health.timer (every minute).
#
# Prints one line per check. Exits 1 when any check fails, so the unit's
# OnFailure= raises an alert and a dead-man's switch (NIGHTPAY_HEALTHCHECK_PING_URL,
# Healthchecks.io style) sees the failure; every passing run pings the switch.
#
# Self-heal: the API service is restarted after NIGHTPAY_HEAL consecutive failed
# API checks, at most once per NIGHTPAY_HEAL_COOLDOWN seconds. Nothing else is
# acted on — a failed backup or sweep is reported, never retried from here.
#
# Env (ops env file first, then these defaults):
#   NIGHTPAY_API_URL                  MIP-003 base                  http://127.0.0.1:8090
#   NIGHTPAY_RAIL_MARKER              marker file of the x402 rail   /etc/nightpay/x402-enabled
#   NIGHTPAY_X402_URL                 gateway base                  http://127.0.0.1:4020
#   NIGHTPAY_FACILITATOR_URL          facilitator base              http://127.0.0.1:4022
#   NIGHTPAY_DATA_DIR                 state directory               /var/lib/nightpay
#   NIGHTPAY_BACKUP_DIR               backups                       /var/lib/nightpay-backups
#   NIGHTPAY_BACKUP_MAX_AGE_HOURS     freshness limit (0 = off)     26
#   NIGHTPAY_DISK_WARN / _FAIL        used-percent thresholds        80 / 90
#   NIGHTPAY_WAL_MAX_MB               write-ahead log ceiling        256
#   NIGHTPAY_PUBLIC_HOST              optional: warn before its TLS certificate expires
#   NIGHTPAY_HEAL                     restart a wedged API (1/0)    1
#   NIGHTPAY_HEAL_AFTER               consecutive failed checks     3
#   NIGHTPAY_HEAL_COOLDOWN            seconds between restarts       1800
#   NIGHTPAY_CHECK_UNITS              check systemd units (1/0)     1
#   NIGHTPAY_SERVICE_USER             user the services run as       nightpay
#   NIGHTPAY_HEALTH_STATE_DIR         counters (tmpfs)              /run/nightpay-health
#   NIGHTPAY_HEALTHCHECK_PING_URL     dead-man's switch push URL
set -uo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/nightpay-lib.sh"
nightpay_read_env "${NIGHTPAY_OPS_ENV:-/etc/nightpay/ops.env}"

API_URL="${NIGHTPAY_API_URL:-http://127.0.0.1:8090}"
RAIL_MARKER="${NIGHTPAY_RAIL_MARKER:-/etc/nightpay/x402-enabled}"
X402_URL="${NIGHTPAY_X402_URL:-http://127.0.0.1:4020}"
FACILITATOR_URL="${NIGHTPAY_FACILITATOR_URL:-http://127.0.0.1:4022}"
DATA_DIR="${NIGHTPAY_DATA_DIR:-/var/lib/nightpay}"
BACKUP_DIR="${NIGHTPAY_BACKUP_DIR:-/var/lib/nightpay-backups}"
BACKUP_MAX_AGE_HOURS="${NIGHTPAY_BACKUP_MAX_AGE_HOURS:-26}"
DISK_WARN="${NIGHTPAY_DISK_WARN:-80}"
DISK_FAIL="${NIGHTPAY_DISK_FAIL:-90}"
WAL_MAX_MB="${NIGHTPAY_WAL_MAX_MB:-256}"
PUBLIC_HOST="${NIGHTPAY_PUBLIC_HOST:-}"
HEAL="${NIGHTPAY_HEAL:-1}"
HEAL_AFTER="${NIGHTPAY_HEAL_AFTER:-3}"
HEAL_COOLDOWN="${NIGHTPAY_HEAL_COOLDOWN:-1800}"
CHECK_UNITS="${NIGHTPAY_CHECK_UNITS:-1}"
SERVICE_USER="${NIGHTPAY_SERVICE_USER:-nightpay}"
STATE_DIR="${NIGHTPAY_HEALTH_STATE_DIR:-/run/nightpay-health}"
API_UNIT="${NIGHTPAY_API_UNIT:-nightpay-marketplace.service}"
GATEWAY_UNIT="${NIGHTPAY_GATEWAY_UNIT:-nightpay-x402-gateway.service}"
FACILITATOR_UNIT="${NIGHTPAY_FACILITATOR_UNIT:-nightpay-x402-facilitator.service}"
TIMERS="${NIGHTPAY_TIMERS:-nightpay-health.timer nightpay-backup.timer nightpay-maintenance.timer nightpay-sweep@fees-reconcile.timer nightpay-sweep@fees-sweep.timer nightpay-sweep@refund-unclaimed.timer nightpay-sweep@optimistic-sweep.timer nightpay-sweep@split-unselected.timer}"

FAILURES=0
ok() { printf '[OK]   %s\n' "$*"; }
info() { printf '[INFO] %s\n' "$*"; }
warn() { printf '[WARN] %s\n' "$*"; }
fail() { printf '[FAIL] %s\n' "$*"; FAILURES=$((FAILURES + 1)); }
active() { systemctl is-active --quiet "$1" 2>/dev/null; }
http_code() {
  local code
  code="$(curl -s -o /dev/null -m 15 -w '%{http_code}' "$1" 2>/dev/null || true)"
  [[ "$code" =~ ^[0-9]{3}$ ]] && echo "$code" || echo 000
}
NOW="$(date +%s)"
HAS_SYSTEMD=0
if [[ "$CHECK_UNITS" == 1 ]] && command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
  HAS_SYSTEMD=1
fi

# ── 1. The API answers and reports itself available ─────────────────────────
API_OK=0
if BODY="$(curl -fsS -m 10 "$API_URL/availability" 2>/dev/null)"; then
  STATUS="$(printf '%s' "$BODY" | nightpay_json 'j.get("status", "")' 2>/dev/null || true)"
  if [[ "$STATUS" == "available" ]]; then
    API_OK=1
    ok "api: available, $(printf '%s' "$BODY" | nightpay_json 'j.get("total_agents", "?")' 2>/dev/null || echo '?') agents registered"
  else
    fail "api: /availability answered status=$STATUS"
  fi
else
  fail "api: no answer from $API_URL/availability"
fi

# ── 2. A real catalog query: proves the schema, indexes and read path work ──
if ((API_OK)); then
  CODE="$(http_code "$API_URL/agents?limit=1")"
  if [[ "$CODE" == 200 ]]; then ok "api: catalog query answers HTTP 200"
  elif [[ "$CODE" == 401 || "$CODE" == 403 ]]; then ok "api: catalog query answers HTTP $CODE (readable, access restricted)"
  else fail "api: catalog query answers HTTP $CODE"; fi
fi

# ── 3. The service user can write to the state directory ───────────────────
WRITABLE=no
if id "$SERVICE_USER" >/dev/null 2>&1 && command -v runuser >/dev/null 2>&1; then
  runuser -u "$SERVICE_USER" -- sh -c 'f=$(mktemp "$1/.health-probe.XXXXXX") && rm -f "$f"' _ "$DATA_DIR" >/dev/null 2>&1 && WRITABLE=yes
else
  PROBE="$(mktemp "$DATA_DIR/.health-probe.XXXXXX" 2>/dev/null)" && { rm -f "$PROBE"; WRITABLE=yes; }
fi
if [[ "$WRITABLE" == yes ]]; then
  ok "disk: state directory is writable by $SERVICE_USER"
else
  fail "disk: $SERVICE_USER cannot write to $DATA_DIR"
fi

# ── 4. Disk space on the state partition ────────────────────────────────────
USED="$(df -P "$DATA_DIR" 2>/dev/null | awk 'NR==2 {gsub(/%/, "", $5); print $5}')"
FREE_GB="$(df -Pk "$DATA_DIR" 2>/dev/null | awk 'NR==2 {printf "%.1f", $4 / 1048576}')"
if [[ "$USED" =~ ^[0-9]+$ ]]; then
  if ((USED >= DISK_FAIL)); then fail "disk: ${USED}% used, ${FREE_GB}G free (limit ${DISK_FAIL}%)"
  elif ((USED >= DISK_WARN)); then warn "disk: ${USED}% used, ${FREE_GB}G free (warn at ${DISK_WARN}%)"
  else ok "disk: ${USED}% used, ${FREE_GB}G free"; fi
else
  warn "disk: could not read usage of $DATA_DIR"
fi

# ── 5. Write-ahead log stays bounded: a large one means checkpoints are stuck ─
WAL="$DATA_DIR/jobs.db-wal"
if [[ -f "$WAL" ]]; then
  WAL_MB=$(( $(stat -c %s "$WAL") / 1048576 ))
  if ((WAL_MB > WAL_MAX_MB)); then fail "db: write-ahead log is ${WAL_MB} MB (limit ${WAL_MAX_MB} MB): checkpoints are stuck"
  else ok "db: write-ahead log ${WAL_MB} MB"; fi
else
  ok "db: no write-ahead log (idle, fully checkpointed)"
fi

# ── 6. systemd units and timers ─────────────────────────────────────────────
if ((HAS_SYSTEMD)); then
  if active "$API_UNIT"; then ok "service: $API_UNIT active"
  else fail "service: $API_UNIT is not active"; fi

  INACTIVE=()
  for timer in $TIMERS; do active "$timer" || INACTIVE+=("$timer"); done
  if ((${#INACTIVE[@]})); then fail "timers: not active: ${INACTIVE[*]}"
  else ok "timers: $(wc -w <<<"$TIMERS") scheduled"; fi

  FAILED_UNITS="$(systemctl list-units --all --state=failed --no-legend --plain 'nightpay-*' 2>/dev/null \
    | awk '{print $1}' | grep -v -E '^nightpay-(health|alert@)' | tr '\n' ' ')"
  [[ -z "$FAILED_UNITS" ]] || warn "units: in failed state: $FAILED_UNITS"
else
  info "units: systemd is not managing this process, unit and timer states not checked"
fi

# ── 7. The payment rail, when activated ─────────────────────────────────────
if [[ -e "$RAIL_MARKER" ]]; then
  if ((HAS_SYSTEMD)); then
    active "$GATEWAY_UNIT" && ok "rail: $GATEWAY_UNIT active" || fail "rail: $GATEWAY_UNIT is not active"
    active "$FACILITATOR_UNIT" && ok "rail: $FACILITATOR_UNIT active" || fail "rail: $FACILITATOR_UNIT is not active"
  fi
  CODE="$(http_code "$X402_URL/x402/health")"
  if [[ "$CODE" == 200 ]]; then ok "rail: gateway /x402/health answers 200"
  else fail "rail: gateway /x402/health answers HTTP $CODE"; fi
  CODE="$(http_code "$FACILITATOR_URL/health")"
  if [[ "$CODE" == 200 ]]; then ok "rail: facilitator /health answers 200"
  else fail "rail: facilitator /health answers HTTP $CODE"; fi
else
  info "rail: payment rail not activated (no $RAIL_MARKER)"
fi

# ── 8. Backups are recent ───────────────────────────────────────────────────
if [[ "$BACKUP_MAX_AGE_HOURS" =~ ^[0-9]+$ ]] && ((BACKUP_MAX_AGE_HOURS > 0)); then
  NEWEST="$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'nightpay-*.tar.gz' -printf '%T@\n' 2>/dev/null | sort -rn | head -n 1)"
  if [[ -n "$NEWEST" ]]; then
    AGE_H=$(( (NOW - ${NEWEST%.*}) / 3600 ))
    if ((AGE_H > BACKUP_MAX_AGE_HOURS)); then fail "backup: newest backup is ${AGE_H}h old (limit ${BACKUP_MAX_AGE_HOURS}h)"
    else ok "backup: newest is ${AGE_H}h old"; fi
    rm -f "$STATE_DIR/no-backup-since"
  else
    # Not an alarm on the first day of a new install; one after that.
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    FIRST="$(cat "$STATE_DIR/no-backup-since" 2>/dev/null || echo)"
    [[ "$FIRST" =~ ^[0-9]+$ ]] || { FIRST=$NOW; echo "$NOW" >"$STATE_DIR/no-backup-since" 2>/dev/null || true; }
    if (( (NOW - FIRST) > BACKUP_MAX_AGE_HOURS * 3600 )); then fail "backup: none in $BACKUP_DIR"
    else warn "backup: none yet (grace period)"; fi
  fi
fi

# ── 9. Memory headroom ──────────────────────────────────────────────────────
if [[ -r /proc/meminfo ]]; then
  read -r MEM_TOTAL MEM_AVAIL < <(awk '/^MemTotal/ {t=$2} /^MemAvailable/ {a=$2} END {print int(t/1024), int(a/1024)}' /proc/meminfo)
  if [[ "${MEM_TOTAL:-0}" =~ ^[0-9]+$ && $((MEM_AVAIL * 10)) -lt "${MEM_TOTAL:-0}" ]]; then
    warn "memory: ${MEM_AVAIL} MB available of ${MEM_TOTAL} MB"
  else
    ok "memory: ${MEM_AVAIL} MB available of ${MEM_TOTAL} MB"
  fi
fi

# ── 10. TLS certificate of the public name, when given ──────────────────────
if [[ -n "$PUBLIC_HOST" ]]; then
  if command -v openssl >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1; then
    END="$(timeout 10 openssl s_client -connect "$PUBLIC_HOST:443" -servername "$PUBLIC_HOST" </dev/null 2>/dev/null \
      | openssl x509 -noout -enddate 2>/dev/null | cut -d= -f2)"
    if [[ -n "$END" ]]; then
      DAYS=$(( ( $(date -ud "$END" +%s) - NOW ) / 86400 ))
      if ((DAYS < 14)); then fail "tls: certificate for $PUBLIC_HOST expires in ${DAYS}d"
      else ok "tls: certificate for $PUBLIC_HOST valid ${DAYS}d"; fi
    else
      warn "tls: could not read the certificate of $PUBLIC_HOST"
    fi
  else
    warn "tls: openssl not installed, certificate expiry not checked"
  fi
fi

# ── Self-heal: restart the API after consecutive failures ───────────────────
mkdir -p "$STATE_DIR" 2>/dev/null || true
COUNT_FILE="$STATE_DIR/api_fails"
RESTART_FILE="$STATE_DIR/api_last_restart"
COUNT=0
[[ -f "$COUNT_FILE" ]] && read -r COUNT <"$COUNT_FILE" || COUNT=0
[[ "$COUNT" =~ ^[0-9]+$ ]] || COUNT=0
if ((API_OK)); then
  if ((COUNT > 0)); then info "heal: API answered again after $COUNT failed check(s)"; fi
  echo 0 >"$COUNT_FILE" 2>/dev/null || true
else
  COUNT=$((COUNT + 1))
  echo "$COUNT" >"$COUNT_FILE" 2>/dev/null || true
  if [[ "$HEAL" == 1 ]] && ((COUNT >= HEAL_AFTER)); then
    LAST=0
    [[ -f "$RESTART_FILE" ]] && read -r LAST <"$RESTART_FILE" || LAST=0
    [[ "$LAST" =~ ^[0-9]+$ ]] || LAST=0
    if ((LAST > 0 && NOW - LAST < HEAL_COOLDOWN)); then
      fail "heal: API still down $(((NOW - LAST) / 60))m after its restart; next restart in $(((HEAL_COOLDOWN - (NOW - LAST) + 59) / 60))m"
    elif [[ "$(id -u)" != 0 ]] || ! ((HAS_SYSTEMD)); then
      warn "heal: restarting $API_UNIT needs root and systemd; not attempted"
    elif systemctl restart "$API_UNIT" >/dev/null 2>&1; then
      echo "$NOW" >"$RESTART_FILE"
      fail "heal: API failed $COUNT checks in a row; restarted $API_UNIT"
    else
      fail "heal: API failed $COUNT checks in a row and restarting $API_UNIT failed"
    fi
  fi
fi

# ── Result: alert on failure, ping the dead-man's switch either way ─────────
PING_URL="${NIGHTPAY_HEALTHCHECK_PING_URL:-}"
ping() { curl -fsS -m 10 --retry 2 "$1" >/dev/null 2>&1 || echo "[WARN] dead-man's switch could not be reached" >&2; }
if ((FAILURES > 0)); then
  echo "health: FAILED ($FAILURES check(s))"
  [[ -n "$PING_URL" ]] && ping "${PING_URL%/}/fail"
  exit 1
fi
echo "health: OK"
[[ -n "$PING_URL" ]] && ping "$PING_URL"
exit 0
