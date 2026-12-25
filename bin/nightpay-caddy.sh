#!/usr/bin/env bash
# Render the dedicated Caddy import of a NightPay host on stdout:
#   nightpay-caddy.sh <domain> <off|on> [install base]
#
# off: every API path goes straight to MIP-003 on 8090 — the marketplace-only
#      host, exactly as before the payment rail existed.
# on:  the x402 gateway on 4020 sits in front of every API path, so no paid route
#      can be reached around it. MIP-003 (8090) and the facilitator (4022) stay
#      loopback-only in both modes.
#
# Used by bin/install-marketplace.sh (which reads the rail marker) and by
# bin/nightpay-rail.sh (which switches modes after a health check).
set -euo pipefail

DOMAIN="${1:?usage: nightpay-caddy.sh <domain> <off|on> [install base]}"
MODE="${2:?usage: nightpay-caddy.sh <domain> <off|on> [install base]}"
BASE="${3:-/opt/nightpay-marketplace}"
[[ "$DOMAIN" =~ ^[a-z0-9.-]+$ ]] || { echo 'Invalid domain' >&2; exit 1; }
[[ "$BASE" =~ ^/[A-Za-z0-9._/-]+$ ]] || { echo 'Invalid install base' >&2; exit 1; }
case "$MODE" in
  off) UPSTREAM=127.0.0.1:8090 ;;
  on) UPSTREAM=127.0.0.1:4020 ;;
  *) echo 'Mode must be off or on' >&2; exit 1 ;;
esac

cat <<CADDY
# Managed by NightPay (bin/install-marketplace.sh, bin/nightpay-rail.sh): edit there, not here.
# Payment rail: $MODE -> every API path goes to $UPSTREAM.
$DOMAIN, www.$DOMAIN, board.$DOMAIN, docs.$DOMAIN {
  encode zstd gzip
  handle_path /mip/* {
    reverse_proxy $UPSTREAM
  }
  handle /ontology* {
    reverse_proxy $UPSTREAM
  }
  handle /api/* {
    header Content-Type application/json
    respond "{\"error\":\"Settlement bridge is awaiting operator configuration\"}" 503
  }
  handle {
    root * $BASE/current/ui
    try_files {path} /index.html
    file_server
  }
}
api.$DOMAIN {
  reverse_proxy $UPSTREAM
}
CADDY
