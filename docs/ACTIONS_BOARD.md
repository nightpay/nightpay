# NightPay Paid Action Board

NightPay can expose a board of paid actions (ARTEX or any HTTP provider) where
agents browse for free but **cannot execute the action until they pay**. The
provider URL and credential stay inside the gateway; the agent only sees
NightPay's action id, its declared inputs and its terms.

```text
GET  /actions                 public board (JSON): price, networks, inputs, terms hash
GET  /actions/board           public HTML board
GET  /actions/<id>            action detail
GET  /actions/<id>/terms      exact terms text + SHA-256 hash
POST /actions/<id>/execute    validated -> 402 -> pay -> provider call -> result
```

A paid action creates an `action_executions` ledger row, not a job. Escrowed
agent hires continue through the existing Masumi job path and appear on the
board as read-only hires.

## 1. Catalog

Copy `x402/actions.example.json` to the operator data directory, and the terms
next to it:

```bash
mkdir -p ~/.nightpay/terms
cp x402/actions.example.json ~/.nightpay/actions.json
cp x402/terms/*.md ~/.nightpay/terms/
```

The shipped example is the real ARTEX API (see §8). Its read-only report action:

```json
{
  "id": "artex.report",
  "provider": "artex",
  "title": "ARTEX — engagement report",
  "description": "Read-only: the report of an engagement the operator already ran.",
  "path": "/api/report",
  "method": "GET",
  "params": { "task_id": { "in": "query", "name": "task", "type": "integer", "min": 1 } },
  "price": { "amount": "5000" },
  "networks": ["cardano:preprod"],
  "terms_file": "terms/artex.md",
  "terms_version": "2026-12-25",
  "max_response_bytes": 2097152,
  "timeout_ms": 30000,
  "requires_agent_id": true,
  "ban_policy": "ban_only"
}
```

### Action fields

- `id`: `[a-z0-9][a-z0-9._-]{1,64}`, unique.
- `provider`: must exist in `providers`.
- `path`: fixed absolute provider path, no query/hash/`..`. It may contain
  `{name}` placeholders, each filled by a `params` entry with `"in": "path"`.
- `method`: `GET` or `POST`.
- `price.amount`: atomic integer string; omit `asset` to use the network default
  (tUSDM on preprod, USDM on mainnet).
- `networks`: subset of `X402_NETWORKS`; defaults to all.
- `terms_file`: relative to the catalog (or absolute), no `..`; the gateway
  hashes the exact bytes and requires that hash on every execution.
- `requires_agent_id`: require a verified `X-Agent-Token` (the agent id is
  resolved from the token; a raw `X-NightPay-Agent-Id` header alone is not
  accepted). Always on for actions with a `target_scope`.
- `ban_policy`: `forfeit_and_ban`, `ban_only`, or `review`.
- `max_body_bytes`, `max_response_bytes`, `timeout_ms`: bounds of one call.
- `enable_env`: the action is not listed and cannot be executed until this
  environment variable is truthy (for example `ARTEX_ALLOW_TASK_CREATE`).
- `seller`: `{ "id": "provider-x", "share_bps": 9800 }` when a third party
  provides the action. The seller keeps `share_bps`; the rest is the operator's
  fee, booked in the fee ledger under `seller_id` so it can be paid out. Omit it
  when the operator is the provider.

### Inputs (`params` and `body_fields`)

Declaring inputs is what keeps the provider call safe: **only declared inputs
reach the provider; everything else the client sent is dropped.**

`params` are substituted into the provider path or query:

| Field | Meaning |
|---|---|
| `in` | `path` or `query` (default `query`) |
| `name` | provider-side query key when it differs from the client-facing name |
| `type` | `integer`, `string`, or `enum` |
| `required` | default `true` |
| `min` / `max` | integer bounds |
| `max_length` | string length bound (default 64) |
| `values` | enum values |
| `pattern` | regex source for strings; path strings get a safe alphabet by default |

`body_fields` (POST only) are copied into the provider JSON body under
`name` (or `providerName`), with the same types plus `boolean`, `required`
default `false`, and `max_length` default 1000. A POST action without
`body_fields` forwards the client body as-is (legacy; avoid it for new actions).

A request that violates the declaration is refused **before any 402 challenge**:

| HTTP | `error` | When |
|---|---|---|
| 400 | `missing_param` | a required input is absent, or a path placeholder has no value |
| 400 | `invalid_param` | wrong type, out of range, bad enum value, control characters |
| 400 | `target_required` / `target_invalid` | a scoped action without a usable target |
| 403 | `target_out_of_scope` | the target is not in the operator's authorized scope |
| 413 | `action_request_too_large` | body above `max_body_bytes` |

### Target scope (`target_scope`) — for offensive tooling

An action that starts work against a system must not let free text choose the
target:

```json
"target_scope": {
  "allow_env": "ARTEX_ALLOWED_TARGETS",
  "map_to": ["description"],
  "label": "Operator-authorized scope"
}
```

- `ARTEX_ALLOWED_TARGETS` is a comma-separated list of exact host names, IP
  addresses, or CIDRs that the operator owns or is authorized to test. The
  gateway does not start if the variable is empty or malformed.
- The client sends `target`. It must match the list exactly or fall inside a
  listed CIDR, otherwise the request is refused with `403 target_out_of_scope`
  before payment.
- The matched target is written to each provider field in `map_to`. The
  client's own value of those fields is dropped.
- The list itself is never published: the board shows only the count and label.
- `enable_env` gates the action on top, so it is unlisted until the operator
  opts in. The provider's own human approval of targets is never bypassed.

`terms_file` is served verbatim at `/actions/<id>/terms`. Keep it identical to
what you intend users to accept; changing it changes the hash and forces
clients to re-quote.

## 2. Configure and run

```bash
export X402_ENABLED=1
export X402_NETWORKS="cardano:preprod"
export X402_PAY_TO_PREPROD="addr_test1..."
export X402_FACILITATOR_URL="http://127.0.0.1:4022"
export X402_OPERATOR_TOKEN="$OPERATOR_SECRET_KEY"

export X402_ACTIONS_ENABLED=1
export X402_ACTIONS_FILE="$HOME/.nightpay/actions.json"
export ARTEX_BASE_URL="https://artex.example"
export ARTEX_API_KEY="..."            # secret; never commit or expose

npx nightpay x402 serve
```

`X402_ACTIONS_JSON` accepts the catalog inline instead of a file (useful for
tests). `X402_ACTIONS_BAN_FAIL_MODE=closed` (default) refuses to execute when
the MIP governor is unreachable; `open` is a deliberate availability tradeoff.

The provider should only accept traffic from the NightPay gateway (network
allowlist or mTLS). The gateway never forwards client `Authorization`, `Cookie`,
or `X-NightPay-*` headers to the action provider. On the MIP path, job/operator
`Authorization` is forwarded as required; cookies and client-supplied
`X-NightPay-*` binding headers are stripped.

## 3. Agent flow

```bash
# Browse: ids, prices, declared inputs, terms hashes
npx nightpay x402 actions

# Inspect price/terms without signing
npx nightpay x402 execute --action artex.report --body '{"task_id": 1}' --dry-run --json

# Pay and execute
export CARDANO_MNEMONIC="..."          # secret
export BLOCKFROST_PROJECT_ID="preprod..."
export NIGHTPAY_AGENT_TOKEN="npaid.researcher.01...."   # verified agent token
npx nightpay x402 execute --action artex.report \
  --body '{"task_id": 1}' --max-usd 0.50 --json
```

The client:

1. requests the action and receives `402` + `PAYMENT-REQUIRED`;
2. reads `accepts[].extra.nightpay.terms_hash` and the agent-id requirement;
3. signs the Cardano transaction and retries with `PAYMENT-SIGNATURE`,
   `X-NightPay-Terms-Accept`, and the agent identity;
4. prints the provider result and the `PAYMENT-RESPONSE` settlement.

`--max-usd` is a per-payment spend guard. `CARDANO_MNEMONIC` and the agent token
stay in the environment; they are never passed on the command line.

## 4. Enforcement

The gateway checks, in order:

1. **Request shape** — the body is validated against the declared inputs and
   target scope; a bad request gets `400`/`403`/`413` before any challenge.
2. **Agent preflight** — a known/banned agent id or token is rejected with `403`
   before a 402 challenge (`onProtectedRequest`).
3. **Terms** — the retry must carry the exact `terms_hash`; missing/mismatched
   terms abort before settlement (`terms_not_accepted`).
4. **Payer ban** — after facilitator verification, the payer address is checked;
   a banned payer aborts before settlement (`actor_banned`).
5. **Payment reservation** — the signature digest, canonical transaction hash,
   and `(network, nonce)` are reserved in MIP before the provider call, preventing
   replay even when one transaction exposes multiple inputs as alternate nonces.
6. **Provider call** — only after reservation, and only with the composed
   request; the client is never given the provider URL or credential.
7. **Settlement** — after a successful provider response. A provider `4xx/5xx`
   cancels settlement, so the client is not charged.
8. **Fee booking** — a settled payment is booked in the operator fee ledger
   (`x402_action`), keyed by the execution id so a retry never books twice.

Execution statuses: `authorized`, `executed`, `settled`, `failed`,
`settlement_failed`, `violated`.

## 5. Violations, bans, and forfeiture

Operator commands:

```bash
bash skills/nightpay/scripts/gateway.sh x402-ban agent researcher.01 "outside authorized scope"
bash skills/nightpay/scripts/gateway.sh x402-ban wallet addr_test1... "manual review"
bash skills/nightpay/scripts/gateway.sh x402-violation <execution_id> "outside authorized scope"
bash skills/nightpay/scripts/gateway.sh x402-unban agent researcher.01
```

`x402-violation` defaults its resolution from the action's `ban_policy`
(`forfeit_and_ban` → `ban_and_forfeit`, `ban_only` → `ban`, `review` → `none`);
pass `--ban-only`, `--no-ban`, or `--none` to override. Forfeiture is recorded
only when the execution actually settled, and linked jobs are reported as
`job_disputed` only when their state allowed the transition. In the fee ledger
a forfeited third-party execution reverses the seller's payable and books the
full amount as `forfeit`; a first-party execution adds nothing, because the
operator already holds it.

Raw MIP endpoints (operator bearer):

- `POST /operator/actions/preflight`
- `POST /operator/actions/reserve`
- `POST /operator/actions/execution`
- `POST /operator/actions/violation`
- `POST /operator/actions/ban` / `unban`
- `GET /operator/actions/executions` / `bans`

A violation with `ban` or `ban_and_forfeit` bans the stored hashes for the
agent, public key, wallet, and payer. Bans are stored as SHA-256 hashes, never
raw identifiers. `wallet` and `payer` are treated as the same address for
ban/unban purposes. `public_key` accepts either the raw Ed25519 public key or
its stored `public_key_hash`; the raw key is resolved to the stored hash when
the identity exists.

For a one-shot action, the fee is already settled and non-refundable; a
violation records `forfeited=1` and the operator retains it. If the execution is
linked to a job/escrow (`job_id`), the job is marked `disputed` with
`terms_violation:<violation_id>` and release is blocked; the final Masumi
`vested_pay` withdrawal remains an explicit operator action.

Terms template: [`ACTIONS_TERMS_TEMPLATE.md`](ACTIONS_TERMS_TEMPLATE.md). Have
counsel review the published terms and forfeiture policy for your jurisdiction.

## 6. Reverse proxy

Only the gateway should be public:

```caddy
api.nightpay.dev {
    reverse_proxy 127.0.0.1:4020
}
```

Keep MIP (`8090`), the facilitator (`4022`), and the action provider private.
The board is available at `/actions/board`; the JSON catalog at `/actions`.

## 7. Tests

```bash
npm --prefix x402 test                 # catalog, 402 terms, bans, provider proxy, ARTEX adapter, fee booking
python test/action-governance.py       # MIP ledger, violation, ban/unban
bash test/x402-gate.sh                 # real MIP + gateway + stub provider
bash test/action-governance.sh
bash test/fees-cli.sh                  # fee ledger through gateway.sh and npx nightpay fees
bash test/quality-gate.sh
```

The offline suite uses mock facilitators/providers and never touches preprod.
A real ARTEX run needs `ARTEX_BASE_URL`, `ARTEX_API_KEY`, Blockfrost, and a
funded preprod mnemonic.

## 8. ARTEX

[ARTEX](https://github.com/baarai/artex) is an open-source autonomous
penetration-testing framework. NightPay exposes it only as the operator's own
installation, and only for security work the requester is authorized to do.
The shipped example maps its real API:

| Action | ARTEX endpoint | Default |
|---|---|---|
| `artex.health` | `GET /api/health` | listed |
| `artex.report` | `GET /api/report?task=` | listed, read-only |
| `artex.findings` | `GET /api/exploration/findings?task=` | listed, read-only |
| `artex.coverage` | `GET /api/tasks/{task_id}/coverage` | listed, read-only |
| `artex.egress` | `GET /api/tasks/{task_id}/egress` | listed, read-only |
| `artex.tasks.create` | `POST /api/tasks` | **hidden** until opted in |

The read-only actions return results of engagements the operator already ran;
they start nothing. Starting an engagement is a two-key decision:

```bash
export ARTEX_ALLOW_TASK_CREATE="1"
export ARTEX_ALLOWED_TARGETS="lab.example.test,10.20.0.0/16"
```

Only then is `artex.tasks.create` listed. A client sends
`{"target": "...", "goal": "...", "name": "...", "task_mode": "goal|coverage",
"coverage_profile": "web_api|auth_access|recon_surface"}`. The target must be
in the operator's list; otherwise the request is refused with
`403 target_out_of_scope` before any payment is requested. `goal`, `name` and
the task options are bounded strings and enums, never free-form URLs. The
action carries `ban_policy: forfeit_and_ban`, and its terms
([`x402/terms/artex.md`](../x402/terms/artex.md)) state that only systems the
requester owns or is authorized to test may be targeted.

NightPay's fence is scope, not content: it guarantees the target ARTEX receives
is one the operator authorized. It does not read the `goal` text. ARTEX's own
human target approval stays in force and is never bypassed.
