#!/usr/bin/env bash
# Install (or refresh) every NightPay systemd unit and timer from a release directory.
# Called by bin/install-marketplace.sh once `current` points at the release; safe to
# re-run: unit files are overwritten, timers are enabled and restarted, and running
# services keep their old definition until their next restart.
#
# The payment-rail units (gateway, facilitator) are enabled but stay inactive until
# /etc/nightpay/x402-enabled exists — that marker is created only by
# bin/nightpay-rail.sh activate, after the configuration has been validated.
set -euo pipefail

RELEASE="${1:?release directory required}"
SOURCE="$RELEASE/deploy/systemd"
test -d "$SOURCE" || { echo "ERROR: $SOURCE is missing from the release" >&2; exit 1; }
command -v systemctl >/dev/null || { echo 'systemd is required' >&2; exit 1; }

for unit in "$SOURCE"/*.service "$SOURCE"/*.timer; do
  sed -i 's/\r$//' "$unit"
  install -m 644 "$unit" "/etc/systemd/system/$(basename "$unit")"
done
systemctl daemon-reload

TIMERS=(
  nightpay-health.timer
  nightpay-backup.timer
  nightpay-maintenance.timer
  nightpay-sweep@refund-unclaimed.timer
  nightpay-sweep@optimistic-sweep.timer
  nightpay-sweep@split-unselected.timer
  nightpay-sweep@fees-reconcile.timer
  nightpay-sweep@fees-sweep.timer
)
systemctl enable "${TIMERS[@]}" >/dev/null 2>&1
systemctl restart "${TIMERS[@]}"
# Installed and enabled, started by the rail script (ConditionPathExists gates them at boot).
systemctl enable nightpay-x402-gateway.service nightpay-x402-facilitator.service >/dev/null 2>&1 || true
