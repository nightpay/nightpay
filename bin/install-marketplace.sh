#!/usr/bin/env bash
# Remote installer. Owns the NightPay service set and its dedicated Caddy import.
#
# Installs, from a release directory:
#   - the marketplace API (MIP-003), supervised and auto-restarting
#   - a health check every minute (self-heal and alert), a daily backup, daily
#     maintenance and the five scheduled jobs, as systemd timers
#   - the x402 gateway and facilitator units — installed but inactive until
#     bin/nightpay-rail.sh activate has validated /etc/nightpay/x402.env
#   - the Node dependencies of the gateway and the fees CLI, once per lockfile,
#     under /opt/nightpay-marketplace/node_modules
#
# The release is accepted only when the whole service set passes its own health
# check; a failure after the switch restores the previous release and routing.
# Settlement credentials are never created here: x402.env is a template the
# operator fills in, and the rail marker is written only by the rail script.
set -euo pipefail
RELEASE="${1:?release directory required}"
DOMAIN="${2:-nightpay.dev}"
[[ "$RELEASE" =~ ^/opt/nightpay-marketplace/releases/[A-Za-z0-9T-]+$ ]] || exit 1
[[ "$DOMAIN" =~ ^[a-z0-9.-]+$ ]] || exit 1
BASE=/opt/nightpay-marketplace
ETC=/etc/nightpay
RAIL_MARKER=$ETC/x402-enabled
SNIPPET=/etc/caddy/imports/nightpay.caddy
test -f "$RELEASE/ui/index.html"
test -f "$RELEASE/skills/nightpay/scripts/mip003-server.sh"
test -d "$RELEASE/deploy/systemd"
test -f "$RELEASE/bin/nightpay-caddy.sh"
test -f "$RELEASE/bin/nightpay-health.sh"
test -f "$RELEASE/package-lock.json"
command -v caddy >/dev/null
grep -q 'import imports/\*.caddy' /etc/caddy/Caddyfile || { echo 'Dedicated Caddy import is not configured'; exit 1; }

wait_http() {  # <url> <seconds>: succeed on HTTP 200
  local deadline=$((SECONDS + $2)) code
  while ((SECONDS < deadline)); do
    code="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "$1" || true)"
    [[ "$code" == 200 ]] && return 0
    sleep 2
  done
  return 1
}

id nightpay >/dev/null 2>&1 || useradd --system --home /var/lib/nightpay --shell /usr/sbin/nologin nightpay
install -d -o nightpay -g nightpay -m 700 /var/lib/nightpay
install -d -m 750 -o root -g nightpay "$ETC"
if [[ ! -f "$ETC/marketplace.env" ]]; then
  python3 - <<'PY'
import os, secrets
path='/etc/nightpay/marketplace.env'
fd=os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o640)
with os.fdopen(fd,'w') as f:
    f.write('JOB_TOKEN_SECRET='+secrets.token_hex(32)+'\nOPERATOR_SECRET_KEY='+secrets.token_hex(32)+'\n')
    f.write('DATA_DIR=/var/lib/nightpay\nMIP_BIND_HOST=127.0.0.1\nAGENT_IDENTITY_ENFORCE=1\nMANAGEMENT_LLM_ENABLED=0\nMIDNIGHT_NETWORK=preprod\nX402_ENABLED=0\n')
PY
fi
chown root:nightpay "$ETC/marketplace.env"
chmod 640 "$ETC/marketplace.env"

RAIL_WAS=off
[[ -e "$RAIL_MARKER" ]] && RAIL_WAS=on

# Payment rail template, written once. The operator token is copied from the API env
# so the two cannot drift; every payment credential stays empty until filled in.
if [[ ! -f "$ETC/x402.env" ]]; then
  OPERATOR_TOKEN="$(sed -n 's/^OPERATOR_SECRET_KEY=//p' "$ETC/marketplace.env" | head -n 1 | tr -d '"\r')"
  cat >"$ETC/x402.env" <<EOF
# NightPay payment rail (x402 v2 on Cardano). Fill every empty value, then run:
#   bash /opt/nightpay-marketplace/current/bin/nightpay-rail.sh preflight
#   bash /opt/nightpay-marketplace/current/bin/nightpay-rail.sh activate
# Secrets stay in this file (root:nightpay, 0640); no NightPay script logs them.
X402_ENABLED=1
X402_BIND_HOST=127.0.0.1
X402_PORT=4020
X402_UPSTREAM_URL=http://127.0.0.1:8090
X402_FACILITATOR_URL=http://127.0.0.1:4022
X402_DATA_DIR=/var/lib/nightpay
# cardano:preprod, cardano:mainnet, or both. Mainnet also needs NIGHTPAY_ALLOW_MAINNET=1
# below: a human decision (checklist: docs/X402_CARDANO.md section 8).
X402_NETWORKS=cardano:preprod
# Payout address of the operator hot wallet, one per network (preprod addr_test1..., mainnet addr1...).
X402_PAY_TO_PREPROD=
X402_PAY_TO_MAINNET=
# Treasury: consolidated 2% fees are swept here.
X402_TREASURY_ADDRESS_PREPROD=
X402_TREASURY_ADDRESS_MAINNET=
# Mnemonic of that hot wallet. The fee sweep signs with it. Never print or paste it anywhere else.
CARDANO_MNEMONIC=
# Masumi escrow for POST /start_job/escrow: enable only with a Masumi deployment.
X402_MASUMI_ENABLED=0
X402_MASUMI_NETWORK=cardano:preprod
X402_MASUMI_AMOUNT=1000000
X402_MASUMI_STORAGE=/var/lib/nightpay/x402-masumi-terms.json
# Paid action board: copy x402/actions.example.json to the file below, edit it, then enable.
X402_ACTIONS_ENABLED=0
X402_ACTIONS_FILE=/var/lib/nightpay/actions.json
X402_ACTIONS_BAN_FAIL_MODE=closed
# Must equal the API's OPERATOR_SECRET_KEY (set by the installer from marketplace.env).
X402_OPERATOR_TOKEN=$OPERATOR_TOKEN
EOF
  unset OPERATOR_TOKEN
fi
chown root:nightpay "$ETC/x402.env"
chmod 640 "$ETC/x402.env"

# Operations settings (alerts, dead-man's switch, schedule overrides), written once.
if [[ ! -f "$ETC/ops.env" ]]; then
  cat >"$ETC/ops.env" <<EOF
# NightPay operations. Every value is optional; all have safe defaults.
# Failures of any NightPay unit are posted to this webhook, at most once per unit
# per hour. Slack-compatible JSON by default; Discord and Telegram by URL shape.
NIGHTPAY_ALERT_WEBHOOK_URL=
NIGHTPAY_ALERT_TELEGRAM_CHAT_ID=
# Name of this host as it appears in alerts.
NIGHTPAY_ALERT_SITE=nightpay
# Dead-man's switch: a Healthchecks.io-style push URL. Every passing health check
# pings it, a failing one pings <url>/fail. If pings stop altogether, it alerts you.
NIGHTPAY_HEALTHCHECK_PING_URL=
# The public API name; its TLS certificate is watched and warns 14 days before expiry.
NIGHTPAY_PUBLIC_HOST=api.$DOMAIN
# 1: the job sweeps (refund-unclaimed, optimistic-sweep, split-unselected) only report
# what they would do. 0 (default) lets them act once settlement credentials exist;
# without them they print SKIP and exit 0. Set 1 to preview a change safely.
NIGHTPAY_SCHEDULES_DRY_RUN=0
# Smallest on-chain fee sweep, in atomic units (5 USDM / 5 ADA). Smaller amounts are
# consolidated and wait: sweeping dust daily costs more in fees than it moves.
NIGHTPAY_FEE_SWEEP_MIN_ATOMIC=5000000
# Sweep windows, in hours.
UNCLAIMED_REFUND_HOURS=24
SPLIT_CONTEST_GRACE_HOURS=168
OPTIMISTIC_WINDOW_HOURS=48
EOF
fi
chown root:nightpay "$ETC/ops.env"
chmod 640 "$ETC/ops.env"

# Isolated Python environment; no modification of other services' dependencies.
test -x "$BASE/venv/bin/python3" || python3 -m venv "$BASE/venv"
"$BASE/venv/bin/pip" install --disable-pip-version-check 'cryptography==50.0.1'

# Node dependencies of the gateway and the fees CLI. One tree serves every release
# (Node resolves up to /opt/nightpay-marketplace/node_modules) and is swapped
# atomically when package-lock.json changes. The API alone does not need it, so a
# failure is only fatal while the payment rail is active.
install_node_modules() {
  local hash tmp
  command -v npm >/dev/null 2>&1 || { echo 'npm not found: Node.js 22+ is needed for the x402 gateway' >&2; return 1; }
  hash="$(sha256sum "$RELEASE/package-lock.json" | cut -c1-64)"
  if [[ -f "$BASE/node_modules/.lock-sha256" && "$(cat "$BASE/node_modules/.lock-sha256")" == "$hash" ]]; then return 0; fi
  tmp="$(mktemp -d "$BASE/.deps.XXXXXX")"
  cp "$RELEASE/package.json" "$RELEASE/package-lock.json" "$tmp/" || { rm -rf "$tmp"; return 1; }
  if ! (cd "$tmp" && npm ci --omit=dev --ignore-scripts --no-audit --no-fund --loglevel=error); then
    rm -rf "$tmp"
    return 1
  fi
  echo "$hash" >"$tmp/node_modules/.lock-sha256"
  chmod -R a+rX "$tmp/node_modules"
  rm -rf "$BASE/node_modules.previous"
  if [[ -d "$BASE/node_modules" ]]; then mv "$BASE/node_modules" "$BASE/node_modules.previous"; fi
  mv "$tmp/node_modules" "$BASE/node_modules"
  rm -rf "$tmp" "$BASE/node_modules.previous"
}
if ! install_node_modules; then
  if [[ "$RAIL_WAS" == on ]]; then
    echo 'Node dependencies failed to install while the payment rail is active; release refused' >&2
    exit 1
  fi
  echo 'WARNING: Node dependencies failed to install; the x402 gateway stays unavailable until npm ci passes' >&2
fi

PREVIOUS="$(readlink -f "$BASE/current" || true)"
BACKUP="$BASE/caddy-before-$(basename "$RELEASE").txt"
HAD_SNIPPET=0
if [[ -f "$SNIPPET" ]]; then cp "$SNIPPET" "$BACKUP"; HAD_SNIPPET=1; fi
rollback() {
  if [[ -n "$PREVIOUS" && "$PREVIOUS" != "$BASE/current" && -d "$PREVIOUS" ]]; then
    ln -sfn "$PREVIOUS" "$BASE/current"
    if [[ -d "$PREVIOUS/deploy/systemd" ]]; then
      bash "$PREVIOUS/bin/install-nightpay-services.sh" "$PREVIOUS" || true
      systemctl restart nightpay-marketplace || true
      if [[ "$RAIL_WAS" == on ]]; then systemctl restart nightpay-x402-gateway || true; fi
    else
      # A release from before the service set: take the new units down with it.
      systemctl disable --now 'nightpay-*.timer' 'nightpay-sweep@*.timer' >/dev/null 2>&1 || true
      systemctl stop nightpay-x402-gateway nightpay-x402-facilitator >/dev/null 2>&1 || true
      systemctl restart nightpay-marketplace || true
    fi
  else
    systemctl stop nightpay-marketplace >/dev/null 2>&1 || true
  fi
  if [[ "$HAD_SNIPPET" == 1 ]]; then cp "$BACKUP" "$SNIPPET"; else rm -f "$SNIPPET"; fi
  caddy validate --config /etc/caddy/Caddyfile >/dev/null 2>&1 && systemctl reload caddy || true
  echo 'NightPay deploy failed; the previous release and routing were restored.' >&2
}
trap rollback ERR

ln -sfn "$RELEASE" "$BASE/current"
bash "$RELEASE/bin/nightpay-caddy.sh" "$DOMAIN" "$RAIL_WAS" "$BASE" >"$SNIPPET"
caddy validate --config /etc/caddy/Caddyfile >/dev/null
bash "$RELEASE/bin/install-nightpay-services.sh" "$RELEASE"

systemctl restart nightpay-marketplace
wait_http http://127.0.0.1:8090/availability 60
if [[ "$RAIL_WAS" == on ]]; then
  systemctl restart nightpay-x402-gateway
  wait_http http://127.0.0.1:4020/x402/health 90
fi
systemctl reload caddy

# The release stands only if the service set passes its own health check. Host
# conditions (disk nearly full, no backup yet) are reported there, not held against it.
NIGHTPAY_DISK_FAIL=100 NIGHTPAY_BACKUP_MAX_AGE_HOURS=0 bash "$RELEASE/bin/nightpay-health.sh"
trap - ERR
echo "NightPay release installed: $RELEASE"
echo "  payment rail: $RAIL_WAS"
if [[ "$RAIL_WAS" == off ]]; then
  echo "  to take payments: fill in $ETC/x402.env, install the facilitator, then run"
  echo "    bash $BASE/current/bin/nightpay-rail.sh activate $DOMAIN"
fi
