#!/usr/bin/env bash
# NightPay payment rail — fail-closed activation of the x402 v2 Cardano rail.
#
# The gateway and facilitator units carry ConditionPathExists=/etc/nightpay/x402-enabled,
# so they stay inactive until this script has checked the configuration and seen the
# services come up healthy. Nothing here invents credentials: the operator fills
# /etc/nightpay/x402.env (payTo, treasury, hot-wallet mnemonic, Masumi keys) and
# installs the facilitator once (docs/OPERATIONS.md). Mainnet is refused unless the
# env file itself says NIGHTPAY_ALLOW_MAINNET=1 — an explicit human decision.
#
#   nightpay-rail.sh status                 what is configured, running and routed
#   nightpay-rail.sh preflight              validate the configuration; change nothing
#   nightpay-rail.sh activate [domain]      start, verify, then route every API path through the gateway
#   nightpay-rail.sh deactivate [domain]    route around it and stop it (marker removed)
set -uo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/nightpay-lib.sh"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"

ETC="${NIGHTPAY_ETC_DIR:-/etc/nightpay}"
MARKER="${NIGHTPAY_RAIL_MARKER:-$ETC/x402-enabled}"
ENV_FILE="$ETC/x402.env"
ACTION="${1:-}"
DOMAIN="${2:-nightpay.dev}"
CADDY_SNIPPET="${NIGHTPAY_CADDY_SNIPPET:-/etc/caddy/imports/nightpay.caddy}"
CADDYFILE="${NIGHTPAY_CADDYFILE:-/etc/caddy/Caddyfile}"
GATEWAY_UNIT="${NIGHTPAY_GATEWAY_UNIT:-nightpay-x402-gateway.service}"
FACILITATOR_UNIT="${NIGHTPAY_FACILITATOR_UNIT:-nightpay-x402-facilitator.service}"
FACILITATOR_DIR="${NIGHTPAY_FACILITATOR_DIR:-/opt/nightpay-facilitator/deploy}"
GATEWAY_URL="${NIGHTPAY_X402_URL:-http://127.0.0.1:4020}"
FACILITATOR_URL="${NIGHTPAY_FACILITATOR_URL:-http://127.0.0.1:4022}"
NODE="${NIGHTPAY_NODE:-node}"

die() { echo "ERROR: $*" >&2; exit 1; }
need_root() { [[ "$(id -u)" == 0 ]] || die "nightpay-rail.sh $ACTION must run as root"; }
unit_active() { systemctl is-active --quiet "$1" 2>/dev/null; }
http_code() {
  local code
  code="$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$1" 2>/dev/null || true)"
  [[ "$code" =~ ^[0-9]{3}$ ]] && echo "$code" || echo 000
}

load_config() {
  nightpay_read_env "$ETC/marketplace.env"
  [[ -r "$ENV_FILE" ]] && nightpay_read_env "$ENV_FILE"
  return 0
}

# Validate x402.env with the gateway's own loader and print its public view
# (no mnemonic, token or key); non-zero when the gateway would refuse to start.
validate_config() {
  local out
  if ! out="$("$NODE" --input-type=module -e '
    const { loadConfig, publicConfig, ConfigError } = await import(process.argv[1]);
    try {
      process.stdout.write(JSON.stringify(publicConfig(loadConfig(process.env))));
    } catch (error) {
      process.stderr.write(`configuration error: ${error instanceof ConfigError ? error.message : String(error?.message || error)}\n`);
      process.exit(1);
    }' "file://$ROOT/x402/src/config.mjs" 2>&1)"; then
    printf '%s\n' "$out" | nightpay_redact >&2
    return 1
  fi
  printf '%s' "$out"
}

facilitator_advertises() {  # network -> "True"/"False"; empty when the facilitator does not answer
  local supported
  supported="$(curl -fsS -m 10 "$FACILITATOR_URL/supported" 2>/dev/null)" || return 1
  printf '%s' "$supported" | nightpay_json 'any(k.get("network") == ARG and k.get("scheme", "exact") == "exact" for k in j.get("kinds", []))' "$1" 2>/dev/null || echo False
}

# Configuration checks that need nothing running. Sets NETWORKS (array) and prints a summary.
check_config() {
  PROBLEMS=()
  local public
  [[ -r "$ENV_FILE" ]] || die "$ENV_FILE does not exist. Fill in the template the installer wrote there."
  load_config
  [[ -n "${OPERATOR_SECRET_KEY:-}" ]] || PROBLEMS+=("OPERATOR_SECRET_KEY is missing from $ETC/marketplace.env")
  if [[ -n "${X402_OPERATOR_TOKEN:-}" && -n "${OPERATOR_SECRET_KEY:-}" && "$X402_OPERATOR_TOKEN" != "$OPERATOR_SECRET_KEY" ]]; then
    PROBLEMS+=("X402_OPERATOR_TOKEN must equal OPERATOR_SECRET_KEY: the gateway signs job bindings with the operator key MIP-003 verifies")
  fi
  NETWORKS=()
  if public="$(validate_config)"; then
    mapfile -t NETWORKS < <(printf '%s' "$public" | nightpay_each 'n["id"] for n in j["networks"]')
    if [[ "$(printf '%s' "$public" | nightpay_json 'j["enabled"]')" != True ]]; then
      PROBLEMS+=("X402_ENABLED must be 1 in $ENV_FILE")
    fi
    echo "config: valid for ${NETWORKS[*]:-no network}"
    echo "config: Masumi escrow $(printf '%s' "$public" | nightpay_json '"on" if j["masumi"]["enabled"] else "off"'), treasury set for $(printf '%s' "$public" | nightpay_json '", ".join(j["fee_sweeps"]["networks"]) or "no network"')"
    case " ${NETWORKS[*]} " in
      *" cardano:mainnet "*)
        if [[ "${NIGHTPAY_ALLOW_MAINNET:-0}" != 1 ]]; then
          PROBLEMS+=("cardano:mainnet is selected. Mainnet is an explicit human decision: add NIGHTPAY_ALLOW_MAINNET=1 to $ENV_FILE once it is approved and the checklist in docs/X402_CARDANO.md §8 is done")
        fi
        [[ "${X402_OPERATOR_BYPASS:-0}" == 1 ]] && PROBLEMS+=("X402_OPERATOR_BYPASS is a test switch and must not be set with mainnet")
        ;;
    esac
  else
    PROBLEMS+=("the gateway rejects this configuration (see above)")
  fi
  (( ${#PROBLEMS[@]} == 0 ))
}

preflight() {
  check_config || true
  local network found
  for network in "${NETWORKS[@]}"; do
    if found="$(facilitator_advertises "$network")"; then
      [[ "$found" == True ]] || PROBLEMS+=("the facilitator does not advertise the exact scheme on $network")
    else
      echo "config: facilitator not running yet at $FACILITATOR_URL (it starts with the rail); networks will be checked during activation"
    fi
  done
  report_problems "preflight"
}

report_problems() {
  local problem
  if (( ${#PROBLEMS[@]} )); then
    for problem in "${PROBLEMS[@]}"; do echo "  - $problem" >&2; done
    echo "$1: FAILED" >&2
    return 1
  fi
  echo "$1: OK"
}

# Re-point Caddy at `mode` and reload. Returns 1 — with the previous file and
# reload state intact — when Caddy is missing, rejects the snippet or will not reload.
switch_routing() {
  local mode="$1" backup
  if ! command -v caddy >/dev/null 2>&1; then echo "ERROR: caddy is not installed" >&2; return 1; fi
  if [[ ! -f "$CADDYFILE" ]]; then echo "ERROR: $CADDYFILE not found" >&2; return 1; fi
  backup="$(mktemp)"
  [[ -f "$CADDY_SNIPPET" ]] && cp "$CADDY_SNIPPET" "$backup"
  if ! "$HERE/nightpay-caddy.sh" "$DOMAIN" "$mode" >"$CADDY_SNIPPET.tmp" 2>/dev/null || ! mv "$CADDY_SNIPPET.tmp" "$CADDY_SNIPPET"; then
    rm -f "$CADDY_SNIPPET.tmp" "$backup"
    echo "ERROR: could not write $CADDY_SNIPPET" >&2
    return 1
  fi
  if ! caddy validate --config "$CADDYFILE" >/dev/null 2>&1; then
    [[ -f "$backup" ]] && cp "$backup" "$CADDY_SNIPPET"
    rm -f "$backup"
    echo "ERROR: Caddy rejected the new routing; previous routing kept (run: caddy validate --config $CADDYFILE)" >&2
    return 1
  fi
  if ! systemctl reload caddy >/dev/null 2>&1; then
    [[ -f "$backup" ]] && cp "$backup" "$CADDY_SNIPPET"
    systemctl reload caddy >/dev/null 2>&1 || true
    rm -f "$backup"
    echo "ERROR: Caddy reload failed; previous routing restored" >&2
    return 1
  fi
  rm -f "$backup"
}

activate() {
  need_root
  command -v systemctl >/dev/null 2>&1 || die "systemd is required"
  preflight || exit 1
  [[ -d "$FACILITATOR_DIR" ]] || die "facilitator checkout not found at $FACILITATOR_DIR (docs/OPERATIONS.md § 'Payment rail')"
  if [[ -e "$MARKER" ]] && unit_active "$GATEWAY_UNIT"; then
    echo "rail: already active"
  fi
  local network waited code found
  rollback() {
    systemctl stop "$GATEWAY_UNIT" "$FACILITATOR_UNIT" >/dev/null 2>&1 || true
    rm -f "$MARKER"
    echo "rail: activation failed; the rail is off again and routing is unchanged" >&2
  }
  date -u +%Y-%m-%dT%H:%M:%SZ >"$MARKER"
  chmod 644 "$MARKER"
  systemctl start "$FACILITATOR_UNIT" >/dev/null 2>&1 || { rollback; die "the facilitator unit did not start (journalctl -u $FACILITATOR_UNIT)"; }
  waited=0
  until curl -fsS -m 5 "$FACILITATOR_URL/supported" >/dev/null 2>&1; do
    ((waited < 180)) || { rollback; die "the facilitator did not answer /supported within ${waited}s (journalctl -u $FACILITATOR_UNIT)"; }
    sleep 5; waited=$((waited + 5))
  done
  for network in "${NETWORKS[@]}"; do
    found="$(facilitator_advertises "$network")"
    [[ "$found" == True ]] || { rollback; die "the facilitator does not advertise the exact scheme on $network"; }
  done
  systemctl start "$GATEWAY_UNIT" >/dev/null 2>&1 || { rollback; die "the gateway unit did not start (journalctl -u $GATEWAY_UNIT)"; }
  waited=0
  code=000
  while ((waited < 90)); do
    code="$(http_code "$GATEWAY_URL/x402/health")"
    [[ "$code" == 200 ]] && break
    unit_active "$GATEWAY_UNIT" || break
    sleep 3; waited=$((waited + 3))
  done
  if [[ "$code" != 200 ]]; then rollback; die "gateway /x402/health answered HTTP $code after ${waited}s (journalctl -u $GATEWAY_UNIT)"; fi
  systemctl enable "$GATEWAY_UNIT" "$FACILITATOR_UNIT" >/dev/null 2>&1 || true
  # A healthy rail that Caddy does not route through would leave the paid routes
  # reachable around it, so a routing failure takes the rail back down.
  if ! switch_routing on; then
    rollback
    die "routing was not switched; the rail was taken back down so no paid route bypasses the gateway"
  fi
  echo "rail: ACTIVE — ${NETWORKS[*]}, gateway on $GATEWAY_URL, api.$DOMAIN and /mip/* route through it"
  nightpay_notify "NightPay: payment rail activated" "api.$DOMAIN routes through the x402 gateway (${NETWORKS[*]})."
}

deactivate() {
  need_root
  command -v systemctl >/dev/null 2>&1 || die "systemd is required"
  switch_routing off || die "routing was not switched; the rail stays active and routed through the gateway"
  systemctl disable --now "$GATEWAY_UNIT" "$FACILITATOR_UNIT" >/dev/null 2>&1 || true
  rm -f "$MARKER"
  echo "rail: OFF — api.$DOMAIN goes straight to MIP-003 again. Paid routes answer without payment until the rail is activated again."
  nightpay_notify "NightPay: payment rail deactivated" "api.$DOMAIN goes straight to MIP-003; paid routes are not enforced."
}

status() {
  local public code
  echo "rail marker: $([[ -e "$MARKER" ]] && echo "present ($(head -n 1 "$MARKER" 2>/dev/null))" || echo absent)"
  if [[ -e "$MARKER" ]] && command -v systemctl >/dev/null 2>&1; then
    echo "$GATEWAY_UNIT: $(systemctl is-active "$GATEWAY_UNIT" 2>/dev/null || true)"
    echo "$FACILITATOR_UNIT: $(systemctl is-active "$FACILITATOR_UNIT" 2>/dev/null || true)"
  fi
  code="$(http_code "$GATEWAY_URL/x402/health")"
  echo "gateway /x402/health: HTTP $code"
  code="$(http_code "$FACILITATOR_URL/health")"
  [[ "$code" == 200 ]] || code="$(http_code "$FACILITATOR_URL/actuator/health")"
  echo "facilitator health: HTTP $code"
  if [[ -r "$CADDY_SNIPPET" ]]; then
    case "$(awk '/^api\./ {f=1} f && /reverse_proxy/ {print $2; exit}' "$CADDY_SNIPPET" 2>/dev/null)" in
      *:4020) echo "routing: api.* and /mip/* go through the gateway" ;;
      *:8090) echo "routing: api.* and /mip/* go straight to MIP-003" ;;
      *) echo "routing: unknown (no reverse_proxy for api.* in $CADDY_SNIPPET)" ;;
    esac
  else
    echo "routing: $CADDY_SNIPPET not found"
  fi
  if [[ -r "$ENV_FILE" ]]; then
    check_config || true
    report_problems "config"
  else
    echo "config: $ENV_FILE not found (rail never configured)"
  fi
}

case "$ACTION" in
  status) status ;;
  preflight) preflight ;;
  activate|deactivate)
    [[ "$DOMAIN" =~ ^[a-z0-9.-]+$ ]] || die "invalid domain: $DOMAIN"
    "$ACTION"
    ;;
  *)
    echo "usage: nightpay-rail.sh <status|preflight|activate|deactivate> [domain]" >&2
    exit 2
    ;;
esac
