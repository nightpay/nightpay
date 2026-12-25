# NightPay Operator Fee Ledger

NightPay takes **2% of every settled payment** (`OPERATOR_FEE_BPS=200`), on
both rails, and records it in one ledger the operator can consolidate and
sweep **at any time** — no minimum age, no minimum size, no lock window.

```text
settled payment ──▶ fee_entries (append-only, booked once)
                        │
            accrued ────┴──▶ consolidated (batch) ──▶ swept (on-chain sweep)
                        │                                   ▲
                        └──▶ reversed (operator correction)  │ a prepared sweep
                                                   released ──┘ never paid

        fee_rollup / fee_seller_rollup  ← updated in the same transaction, so a
                                           balance read never scans the ledger
```

## 1. What is booked

| Kind | When | Rate |
|---|---|---|
| `job_fee` | A bounty or direct hire settles (`/complete_job`) | 200 bps |
| `contest_split_fee` | A contest bounty is split among submitters with no winner | 200 bps, applied before the split |
| `split_remainder` | Indivisible specks left over from an even contest split | the remainder |
| `x402_api_fee` | A paid API route settles (`/start_job`, `/management/chat`) | 100% to the operator (`MIP_X402_FEE_BPS_API`) |
| `x402_escrow_fee` | A job funded through Masumi escrow settles, **or** a paid Masumi service order settles (both rail bindings and Masumi-escrow service orders) | 200 bps (`MIP_X402_FEE_BPS_ESCROW`), booked in the escrow's Cardano asset (`cardano:<network>` + unit, e.g. `lovelace` or tUSDM) |
| `x402_action` | A paid board action settles | the operator's share; a third-party `seller` keeps its declared share |
| `forfeit` | A paid action is ruled a terms violation | the forfeited amount |

The fee is exact integer math on atomic units: `fee = floor(gross × bps / 10000)`;
the seller receives `gross − fee`. A speck that does not divide stays with the
seller, so the sum of fees never exceeds 2% of volume. The rate is capped at
500 bps: MIP-003 refuses to start above the on-chain contract's cap.

Every entry is keyed by `(kind, reference_id)` — `job:<id>`, the action
execution id, or the sha256 of the settled payment signature — so a retried
request, a reconciling pass, or two concurrent settlement calls book **once**.

The fee is written in the same database transaction as the settlement it
belongs to, so a job can never be marked settled without its fee, or the
reverse.

## 2. Read the ledger

```bash
npx nightpay fees balance                 # human summary, every network/asset
npx nightpay fees balance --verify        # also recompute the rollup, report drift
npx nightpay fees balance --detail        # plus the latest ledger entries
npx nightpay fees balance --network cardano:preprod --asset lovelace --json
npx nightpay fees sellers                 # what is owed to third-party providers
npx nightpay fees sweep-status <sweep_id>
```

`gateway.sh fees`, `fees-sellers`, `fees-batches` and `fees-sweeps` are the
shell equivalents, and an operator running the MCP server with the operator
bearer configured gets a read-only `fees_status` tool.

Each balance reports, per network and asset:

| Field | Meaning |
|---|---|
| `gross_volume` | Settled volume behind the fees |
| `fee_total` | Effective operator fee = `available.amount + reserved + swept` |
| `available.accrued` | Booked, not yet folded into a batch |
| `available.consolidated` | Folded into batches (open, or held by a prepared sweep) |
| `available.reserved` | Held by a prepared sweep that is not paid yet |
| `available.amount` | **Sweepable now** = accrued + consolidated − reserved |
| `swept` | Moved on-chain and recorded |
| `reversed` | Undone by an operator correction (excluded from `fee_total`) |
| `seller_total` | Owed to third-party providers |
| `prepared_sweeps` | Sweeps waiting to be paid, recorded or released |

`fees balance --verify` recomputes every rollup cell from the ledger entries.
`rollup_drift` must be empty; if it is not, stop sweeping and investigate.

## 3. Consolidate and sweep

```bash
# Prepare only: consolidates, then reserves the whole sweepable balance.
npx nightpay fees sweep --network cardano:preprod --asset lovelace

# Consolidate and pay the sweep on-chain through the x402 rail.
export CARDANO_MNEMONIC="..."          # operator wallet; secret
npx nightpay fees sweep --network cardano:preprod --asset lovelace --execute

# You moved the funds yourself: record the transaction against the prepared sweep.
npx nightpay fees sweep --record <sweep_id> --tx <transaction_hash>

# A prepared sweep that was never paid: give the fees back to the sweepable balance.
npx nightpay fees sweep --release <sweep_id>
```

`--execute` is one on-chain payment like any other on the rail:

1. MIP-003 consolidates every accrued fee and opens a sweep over all open
   batches of that network/asset. The amount is the exact sum of the batches.
2. The gateway's `POST /x402/sweep/prepare` (operator, loopback only) re-reads
   that sweep from MIP-003 and stages it for payment.
3. The operator wallet pays `POST /x402/sweep` with `X-NightPay-Sweep-Id`. The
   facilitator verifies and settles to the treasury
   (`X402_TREASURY_ADDRESS_<NET>`). The operator token never waives it.
4. The gateway's after-settle hook records the transaction in MIP-003; the CLI
   does the same if that bookkeeping lost the race.

A prepared sweep **reserves** its fees: `available.amount` drops by exactly the
sweep amount and a second sweep cannot take the same money. The reservation
ends when the sweep is recorded, paid, released, or — if it simply sat unpaid
for `FEE_SWEEP_STALE_HOURS` (default 24) — released by MIP-003's maintenance
loop. If `--execute` fails before any payment is attempted, the CLI releases
the sweep itself. If a payment was attempted and its outcome is unknown, the
sweep stays prepared: find the transaction and `--record` it, or `--release`
it once you know nothing moved.

Sweep transfers are the operator moving fees that are already booked. They are
never booked again as revenue and never treated as a client payment.

Without a treasury for the network, the gateway refuses to prepare a sweep.
Set `X402_TREASURY_ADDRESS_PREPROD` / `X402_TREASURY_ADDRESS_MAINNET`.

**Scheduled and on demand.** Any accrued amount can be consolidated and swept at any
time by hand. On a self-running host (`docs/OPERATIONS.md`), `nightpay-sweep@fees-reconcile.timer`
reconciles and verifies the ledger hourly, and `nightpay-sweep@fees-sweep.timer`
consolidates daily and sweeps Cardano balances at or above
`NIGHTPAY_FEE_SWEEP_MIN_ATOMIC` (default 5,000,000 atomic units) to the treasury when
the payment rail is active. NIGHT specks consolidate in the same run and wait for the
Midnight bridge. A manual `fees sweep --execute` has no minimum.

## 4. Keep it right

- `npx nightpay fees reconcile` rebuilds ledger rows from the settlement
  records (settled action executions and settled payment receipts). The
  gateway books fees inline, best effort; a ledger outage never changes the
  payment outcome, and reconcile restores whatever was missed. It is idempotent.
- `npx nightpay fees reverse <entry_id> --reason "<why>"` undoes a booking.
  Reversed entries leave the balance. Entries of a prepared sweep must be
  released first; swept entries cannot be reversed.
- `npx nightpay fees payout --network … --asset … --seller <id> --amount <atomic> --tx <hash>`
  records a provider payout and reduces what is owed. It refuses to record more
  than owed.
- Seller payables are paid from the operator's own balance on the operator's
  schedule; the ledger only tracks what is owed.

Run reconcile and a balance check on a schedule; see
[`OPERATIONS.md`](OPERATIONS.md).

## 5. API

All endpoints need the operator bearer (`Authorization: Bearer $OPERATOR_SECRET_KEY`)
and answer `401` without it. They are on MIP-003, which stays private.

| Endpoint | Purpose |
|---|---|
| `GET /operator/fees?network=&asset=&state=&kind=&verify=1&detail=1&limit=&offset=` | Balances, pending estimate, optional entries and rollup check |
| `GET /operator/fees/batches?network=&asset=&state=` | Consolidation batches |
| `GET /operator/fees/sweeps?sweep_id=&state=` | Sweeps |
| `GET /operator/fees/sellers?network=&asset=` | Seller payables |
| `GET /operator/x402/receipts?status=settled&limit=&offset=` | Settlement receipts behind the fees |
| `POST /operator/fees/consolidate` `{network?, asset?}` | Fold accrued fees into batches |
| `POST /operator/fees/sweep` `{network, asset, pay_to?}` | Open a sweep over the open batches |
| `POST /operator/fees/sweep/settle` `{sweep_id, tx_id, state: settled}` | Record an on-chain move |
| `POST /operator/fees/sweep/settle` `{sweep_id, state: failed}` | Release a prepared sweep |
| `POST /operator/fees/accrue` | Book an external settled payment (idempotent) |
| `POST /operator/fees/reverse` `{entry_id, reason}` | Reverse an entry |
| `POST /operator/fees/payout` `{network, asset, seller_id, amount, tx_id?}` | Record a seller payout |

`POST /operator/fees/sweep` answers `409` with `code: nothing_to_sweep` when
there is nothing sweepable. `detail` says why, and `prepared_sweeps` lists the
sweeps holding the balance.

A balance entry:

```json
{
  "network": "cardano:preprod",
  "asset": "lovelace",
  "gross_volume": 100000,
  "fee_total": 2000,
  "seller_total": 98000,
  "available": { "accrued": 0, "consolidated": 2000, "reserved": 0, "amount": 2000 },
  "prepared_sweeps": 0,
  "swept": 0,
  "reversed": 0,
  "marketplace_fee": 0,
  "by_kind": { "x402_action": 2000 },
  "fee_bps": 200
}
```

## 6. Environment

| Variable | Default | Purpose |
|---|---|---|
| `OPERATOR_FEE_BPS` | `200` | Marketplace fee per settled job (max 500) |
| `MIP_X402_FEE_BPS_API` | `10000` | Operator share of a paid API route |
| `MIP_X402_FEE_BPS_ACTION` | `10000` | Default operator share of a paid action |
| `MIP_X402_FEE_BPS_ESCROW` | `OPERATOR_FEE_BPS` | Fee on an escrow-funded job |
| `FEE_SWEEP_STALE_HOURS` | `24` | Release unpaid prepared sweeps after this long (`0` disables) |
| `X402_TREASURY_ADDRESS_<NET>` | — | Sweep destination; required before a sweep can be prepared |
| `CARDANO_MNEMONIC` | — | Operator wallet that signs `--execute`; secret |

## 7. Tests

```bash
python test/fee-ledger.py       # booking, exact math, rollup, reserve/release, reverse, forfeit
bash test/fees-cli.sh           # gateway.sh fees*, npx nightpay fees, against a real MIP-003
npm --prefix x402 test          # gateway accrual, reconcile, sweep through verify/settle
```
