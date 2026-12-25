#!/usr/bin/env bash
# Deploy a release directory and install the NightPay service set on a host over SSH.
#
#   bash bin/deploy-marketplace.sh <ssh-host> [domain]
#
# Ships the API, the x402 gateway, the CLI, the operations scripts and the systemd
# units, then runs bin/install-marketplace.sh there (which restarts the API, enables
# the timers, installs the rail units inactive and gates on the health check).
# Release directories are pruned to the newest five by the daily maintenance job.
set -euo pipefail
HOST="${1:?Usage: bash bin/deploy-marketplace.sh <ssh-host> [domain]}"
DOMAIN="${2:-nightpay.dev}"
[[ "$HOST" =~ ^[A-Za-z0-9_.@:-]+$ ]] || { echo 'Invalid SSH host' >&2; exit 1; }
[[ "$DOMAIN" =~ ^[a-z0-9.-]+$ ]] || { echo 'Invalid domain' >&2; exit 1; }
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WEB="$ROOT/web"
test -f "$WEB/index.html" || { echo 'Build ui and run node bin/package-ui.mjs first' >&2; exit 1; }
RELEASE="$(date -u +%Y%m%dT%H%M%SZ)-$(git -C "$ROOT" rev-parse --short HEAD)"
REMOTE="/opt/nightpay-marketplace/releases/$RELEASE"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=20 "$HOST")

"${SSH[@]}" "mkdir -p '$REMOTE/ui'"
# skills/nightpay without caches: the API, gateway.sh and its config. deploy/systemd
# holds the unit files; package-lock.json pins the Node dependencies installed on the host.
tar -C "$ROOT" --exclude='__pycache__' -cf - \
  skills/nightpay bin/cli.js bin/install-marketplace.sh bin/install-nightpay-services.sh bin/nightpay-*.sh \
  deploy/systemd x402/src x402/package.json x402/terms x402/actions.example.json \
  package.json package-lock.json mcp | "${SSH[@]}" "tar -xf - -C '$REMOTE'"
tar -C "$WEB" -cf - . | "${SSH[@]}" "tar -xf - -C '$REMOTE/ui'"
# A Windows checkout can carry CRLF; the hashed web assets are never touched.
"${SSH[@]}" "find '$REMOTE' -type f -not -path '$REMOTE/ui/*' \
  \( -name '*.sh' -o -name '*.mjs' -o -name '*.js' -o -name '*.service' -o -name '*.timer' -o -name '*.json' \
     -o -name '*.py' -o -name '*.txt' -o -name '*.md' -o -name '*.compact' \) -exec sed -i 's/\r\$//' {} +"
"${SSH[@]}" "bash '$REMOTE/bin/install-marketplace.sh' '$RELEASE' '$DOMAIN'"
"${SSH[@]}" "systemctl --no-pager --no-legend list-timers 'nightpay-*' | awk '{print \"  \" \$1, \$2, \$3, \$NF}'; \
             echo '  services:'; systemctl is-active nightpay-marketplace nightpay-x402-gateway nightpay-x402-facilitator | paste -sd' ' | sed 's/^/    /'; \
             systemctl is-enabled nightpay-x402-gateway nightpay-x402-facilitator 2>&1 | paste -sd' ' | sed 's/^/    rail units (enabled, start only when activated): /'"
