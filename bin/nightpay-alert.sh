#!/usr/bin/env bash
# Failure reporter for every NightPay systemd unit (OnFailure=nightpay-alert@%p.service).
#
# Always records which unit failed and its last log lines in the journal. When
# NIGHTPAY_ALERT_WEBHOOK_URL is set in the ops env file it also posts there — at
# most once per failed unit per hour, so a unit that keeps failing reminds
# instead of flooding. The argument is the failed unit's prefix; for a template
# such as nightpay-sweep@fees-sweep.service the failed instances are listed.
#
# Env (defaults suit the systemd unit):
#   NIGHTPAY_OPS_ENV                 ops env file                 /etc/nightpay/ops.env
#   NIGHTPAY_ALERT_STATE_DIR         dedupe stamps (tmpfs)        /run/nightpay-alert
#   NIGHTPAY_ALERT_DEDUPE_SECONDS    minimum seconds between posts for one unit set   3600
#   NIGHTPAY_ALERT_LOG_LINES         journal lines to include     30
set -uo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/nightpay-lib.sh"

PREFIX="${1:?usage: nightpay-alert.sh <unit prefix>.service}"
PREFIX="${PREFIX%.service}"
[[ "$PREFIX" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "ERROR: not a unit name: $PREFIX" >&2; exit 2; }
nightpay_read_env "${NIGHTPAY_OPS_ENV:-/etc/nightpay/ops.env}"
STATE_DIR="${NIGHTPAY_ALERT_STATE_DIR:-/run/nightpay-alert}"
DEDUPE_SECONDS="${NIGHTPAY_ALERT_DEDUPE_SECONDS:-3600}"
LOG_LINES="${NIGHTPAY_ALERT_LOG_LINES:-30}"
SITE="${NIGHTPAY_ALERT_SITE:-nightpay}"

# Which units are in a failed state right now (instances of a template included).
UNITS=()
if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
  while IFS= read -r unit; do
    case "$unit" in
      "${PREFIX}.service"|"${PREFIX}@"*.service) UNITS+=("$unit") ;;
    esac
  done < <(systemctl list-units --all --state=failed --no-legend --plain 2>/dev/null | awk '{print $1}' | sort -u)
fi
((${#UNITS[@]})) || UNITS=("${PREFIX}.service")

LOG=""
if command -v journalctl >/dev/null 2>&1; then
  LOG="$(journalctl --no-pager -o cat -n "$LOG_LINES" -u "${PREFIX}.service" -u "${PREFIX}@*.service" 2>/dev/null | nightpay_redact | tail -n "$LOG_LINES" || true)"
fi
TITLE="NightPay [$SITE]: ${PREFIX}.service failed"
BODY="$(date -u +%Y-%m-%dT%H:%M:%SZ) unit(s): ${UNITS[*]}"
[[ -n "$LOG" ]] && BODY+=""$'\n\n'"$LOG"

# Always in the journal, webhook or not.
printf '%s\n%s\n' "$TITLE" "$BODY"

NOW="$(date +%s)"
STAMP_FILE="$STATE_DIR/$(printf '%s' "${UNITS[*]}" | tr ' /' '__').sent"
SEND=1
if [[ -f "$STAMP_FILE" ]]; then
  SENT="$(cat "$STAMP_FILE" 2>/dev/null || echo 0)"
  [[ "$SENT" =~ ^[0-9]+$ ]] && ((NOW - SENT < DEDUPE_SECONDS)) && SEND=0
fi
if ((SEND)) && nightpay_notify "$TITLE" "$BODY"; then
  mkdir -p "$STATE_DIR" && printf '%s\n' "$NOW" >"$STAMP_FILE"
  echo "alert delivered"
elif ((SEND)); then
  # No webhook configured is a quiet no-op; a webhook that rejected the post is not.
  [[ -z "${NIGHTPAY_ALERT_WEBHOOK_URL:-}" ]] || exit 1
fi
