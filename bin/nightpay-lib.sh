#!/usr/bin/env bash
# Shared helpers for the NightPay service scripts (bin/nightpay-*.sh). Source it:
#   source "$(dirname "${BASH_SOURCE[0]}")/nightpay-lib.sh"

# Read KEY=VALUE lines from a systemd EnvironmentFile without executing anything.
# Values may be wrapped in double quotes; comments and blank lines are ignored.
# Names bash reserves or depends on are skipped, so a config file can never
# change PATH, HOME, IFS or the shell options of the script reading it.
nightpay_read_env() {
  local file="$1" line key value
  [[ -r "$file" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]] || continue
    key="${line%%=*}"
    value="${line#*=}"
    [[ "$key" =~ ^(UID|EUID|PPID|SHELLOPTS|BASHOPTS|BASH[A-Z_]*|FUNCNAME|GROUPS|SECONDS|RANDOM|LINENO|OPTARG|OPTIND|IFS|PATH|HOME)$ ]] && continue
    if [[ ${#value} -ge 2 && "$value" == \"*\" ]]; then
      value="${value:1:${#value}-2}"
    fi
    printf -v "$key" '%s' "$value"
    export "$key"
  done <"$file"
}

# JSON helpers: python3 is always present (the MIP-003 server needs it); jq is not assumed.
#   nightpay_json 'expression over j' [value]   reads JSON from stdin, prints one result;
#                                               the optional second argument is available as ARG
#   nightpay_each 'expression over j'           prints one line per item; list items are tab-joined
nightpay_json() {
  python3 -c 'import json, sys
sys.stdout.write(str(eval(sys.argv[1], {"j": json.load(sys.stdin), "len": len, "ARG": sys.argv[2] if len(sys.argv) > 2 else None})) + "\n")' "$@"
}

nightpay_each() {
  python3 -c 'import json, sys
for item in eval("[" + sys.argv[1] + "]", {"j": json.load(sys.stdin)}):
    print("\t".join(map(str, item)) if isinstance(item, (list, tuple)) else item)' "$1"
}

nightpay_log() { printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }

# Defence in depth for text leaving the host: bearer credentials, credential-like
# key/value pairs, long hex strings and base64 blobs. The services never log
# secrets in the first place; this is the second line.
nightpay_redact() {
  sed -E 's/(Bearer[[:space:]]+)[A-Za-z0-9._~+\/=-]+/\1<redacted>/g
          s/((token|secret|mnemonic|password|api[_-]?key)"?[[:space:]]*[:=][[:space:]]*"?)[^"[:space:],}]+/\1<redacted>/Ig
          s/[0-9a-fA-F]{40,}/<hex>/g
          s/[A-Za-z0-9+\/]{96,}={0,2}/<blob>/g'
}

# Post a message to the operator webhook (Slack-compatible JSON by default;
# Discord and Telegram shapes are detected from the URL). Reads
# NIGHTPAY_ALERT_WEBHOOK_URL, _FORMAT (auto|slack|discord|telegram|json) and
# NIGHTPAY_ALERT_TELEGRAM_CHAT_ID from the environment. Returns 1 when no
# webhook is configured or the post fails; the URL is never printed.
nightpay_notify() {
  local title="$1" body="$2"
  local url="${NIGHTPAY_ALERT_WEBHOOK_URL:-}" format="${NIGHTPAY_ALERT_WEBHOOK_FORMAT:-auto}" payload err
  [[ -n "$url" ]] || return 1
  if [[ "$format" == auto ]]; then
    if [[ "$url" == *api.telegram.org/* ]]; then format=telegram
    elif [[ "$url" == *discord.com/api/webhooks/* || "$url" == *discordapp.com/api/webhooks/* || "$url" == *"/api/webhooks/"* ]]; then format=discord
    else format=slack; fi
  fi
  local text="$body"
  [[ -n "$title" ]] && text="$title"$'\n\n'"$body"
  case "$format" in
    telegram)
      [[ -n "${NIGHTPAY_ALERT_TELEGRAM_CHAT_ID:-}" ]] || { echo "ERROR: Telegram alerts need NIGHTPAY_ALERT_TELEGRAM_CHAT_ID" >&2; return 2; }
      if ! err="$(curl -sS -m 20 -o /dev/null -X POST "$url" \
            --data-urlencode "chat_id=$NIGHTPAY_ALERT_TELEGRAM_CHAT_ID" --data-urlencode "text=$text" 2>&1)"; then
        echo "ERROR: webhook post failed: ${err//$url/<webhook>}" >&2
        return 1
      fi
      ;;
    discord)
      payload="$(printf '%s' "$text" | python3 -c 'import json, sys; print(json.dumps({"content": sys.stdin.read()[:1900]}))')"
      nightpay_post_json "$url" "$payload" || return 1
      ;;
    slack|json)
      payload="$(printf '%s' "$text" | python3 -c 'import json, sys; print(json.dumps({"text": sys.stdin.read()[:3500]}))')"
      nightpay_post_json "$url" "$payload" || return 1
      ;;
    *)
      echo "ERROR: unknown NIGHTPAY_ALERT_WEBHOOK_FORMAT '$format' (auto, slack, discord, telegram or json)" >&2
      return 2
      ;;
  esac
}

nightpay_post_json() {
  local url="$1" payload="$2" err
  if ! err="$(curl -sS -m 20 -o /dev/null -X POST -H 'Content-Type: application/json' -d "$payload" "$url" 2>&1)"; then
    echo "ERROR: webhook post failed: ${err//$url/<webhook>}" >&2
    return 1
  fi
}
