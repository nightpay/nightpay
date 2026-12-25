# NightPay Operations Runbook (Self-Running Service)

**Audience:** operator / SRE · **Last revised:** 2026-12-25

How a NightPay host runs itself: the installed services, what each timer does, where
state and backups live, how alerts and self-heal work, how to activate the payment
rail, and how to recover. Everything here is implemented by files in this repository:

| Piece | File |
|---|---|
| Remote installer (owns services + Caddy import) | `bin/install-marketplace.sh` |
| Service/timer installer | `bin/install-nightpay-services.sh` |
| systemd units and timers | `deploy/systemd/*.service`, `deploy/systemd/*.timer` |
| Deploy over SSH | `bin/deploy-marketplace.sh` |
| Health check + self-heal | `bin/nightpay-health.sh` |
| Backup / restore sources | `bin/nightpay-backup.sh` |
| Daily maintenance | `bin/nightpay-maintenance.sh` |
| Scheduled sweeps + fees jobs | `bin/nightpay-scheduled.sh` |
| Failure reporter | `bin/nightpay-alert.sh` |
| Rail activation (fail-closed) | `bin/nightpay-rail.sh` |
| Caddy snippet renderer | `bin/nightpay-caddy.sh` |
| Shared helpers (env parser, JSON, redaction, notify) | `bin/nightpay-lib.sh` |
| Tests | `test/ops-services.sh` |

Organisation and decision rights: [ORGANIZATION.md](ORGANIZATION.md).

---

## 1. Service topology

```
                 Internet (443)
                      │
              Caddy (TLS, domain, www, board, docs)
                 │                    │
        static UI (ui/)        api.<domain> + /mip/*
                                      │
                         ┌────────────┴────────────┐
                         │  off: MIP-003 :8090     │
                         │  on:  x402 gateway :4020│──▶ facilitator :4022 (Docker, loopback)
                         │          └──────────────┼──▶ MIP-003 :8090 (loopback)
                         └─────────────────────────┘
systemd timers ──▶ nightly backup, daily maintenance, health every minute,
                   refund-unclaimed / optimistic-sweep / fees-reconcile hourly,
                   split-unselected / fees-sweep daily
```

- MIP-003 (`nightpay-marketplace.service`) is the source of truth (SQLite WAL under
  `/var/lib/nightpay`). It listens on `127.0.0.1:8090` only.
- The payment rail is **off by default**. With the rail off, Caddy proxies all API
  paths straight to MIP-003, exactly like a marketplace-only host. The gateway and
  facilitator units are installed and enabled but stay inactive because of
  `ConditionPathExists=/etc/nightpay/x402-enabled`.
- With the rail on, Caddy sends `/mip/*` and `api.<domain>` through the gateway
  (`127.0.0.1:4020`), so no paid route can be reached around it. The gateway proxies
  unpaid traffic to MIP-003 and settles x402 payments through the facilitator first.
- The facilitator (Cardano Foundation, Docker `light` profile, `127.0.0.1:4022`) never
  holds keys and is never exposed by Caddy.

---

## 2. Files, users, ownership

| Path | Mode | Owner | Contents |
|---|---|---|---|
| `/opt/nightpay-marketplace/current` | symlink | root | active release |
| `/opt/nightpay-marketplace/releases/<ts>-<sha>` | 755 | root | release tree (pruned to the newest 5 by maintenance) |
| `/opt/nightpay-marketplace/node_modules` | readable | root | Node deps of x402 gateway + fees CLI, one tree for all releases (re-installed when `package-lock.json` changes) |
| `/opt/nightpay-marketplace/venv` | 755 | root | Python venv (`cryptography==50.0.1`) for the API |
| `/etc/nightpay/marketplace.env` | 640 | root:nightpay | API: `JOB_TOKEN_SECRET`, `OPERATOR_SECRET_KEY`, `DATA_DIR`, `MIP_BIND_HOST`, `AGENT_IDENTITY_ENFORCE`, `MIDNIGHT_NETWORK`, `X402_ENABLED=0` |
| `/etc/nightpay/x402.env` | 640 | root:nightpay | payment rail config + secrets (filled by the operator) |
| `/etc/nightpay/ops.env` | 640 | root:nightpay | alerts, dead-man's switch, schedule overrides, sweep minimum |
| `/etc/nightpay/x402-enabled` | 644 | root | rail marker; written only by `nightpay-rail.sh activate` |
| `/var/lib/nightpay` | 700 | nightpay | state (`jobs.db`, x402 stores, receipts, action catalog) |
| `/var/lib/nightpay-backups` | 700 | root | verified backup archives + `latest` pointer |
| `/etc/caddy/imports/nightpay.caddy` | 644 | root | generated routing snippet (never hand-edited) |
| `/etc/systemd/system/nightpay-*` | 644 | root | units installed from the release `deploy/systemd/` |
| `/run/nightpay-health` | 755 | root | health counters (`api_fails`, `api_last_restart`), created by systemd `RuntimeDirectory` |
| `/run/nightpay-alert` | root | dedupe stamps for webhook alerts |

The service user `nightpay` (system, no login shell) runs the API, the gateway and
the scheduled jobs. Backup, maintenance, health and alert run as root because they
read `/etc/nightpay` or restart units; their units are `ProtectSystem=strict`,
`NoNewPrivileges=yes`, `PrivateTmp=yes`, and only the paths they need are writable
(`StateDirectory=nightpay-backups` for backups, `RuntimeDirectory=nightpay-health`
for health counters).

Environment files are plain `KEY=VALUE` lines and are read without executing them
(`nightpay_read_env` skips shell-reserved names). Never `source` them in an
interactive shell.

---

## 3. First install and routine deploys

The marketplace CI workflow (`.github/workflows/marketplace.yml`) runs on every
push to `master`: it validates (unit suites, x402 gate, e2e flows, load quick, docs
checks), then on the self-hosted runner calls:

```bash
bash bin/deploy-marketplace.sh nightpay-release nightpay.dev
```

`deploy-marketplace.sh` copies the release tree to
`/opt/nightpay-marketplace/releases/<timestamp>-<sha>` and runs
`bin/install-marketplace.sh` on the host, which:

1. ensures the `nightpay` user, state dir, and `/etc/nightpay` exist;
2. writes `marketplace.env`, `x402.env` (template with empty credentials) and
   `ops.env` **once** — existing files are never overwritten;
3. installs Python deps and Node deps (when the lockfile hash changed, atomically
   swapping `/opt/nightpay-marketplace/node_modules`);
4. switches `current`, renders Caddy routing for the current rail state (`on`/`off`),
   validates and reloads Caddy;
5. installs/refreshes all systemd units and timers (`install-nightpay-services.sh`),
   restarts the API (and the gateway when the rail is active), waits for health;
6. gates the release on `nightpay-health.sh` with host-capacity checks relaxed
   (`NIGHTPAY_DISK_FAIL=100 NIGHTPAY_BACKUP_MAX_AGE_HOURS=0`). If anything fails
   after the switch, the previous release, units and Caddy snippet are restored.

**Rollback manually** (on the host):

```bash
ls -1 /opt/nightpay-marketplace/releases
ln -sfn /opt/nightpay-marketplace/releases/<previous> /opt/nightpay-marketplace/current
bash /opt/nightpay-marketplace/current/bin/install-nightpay-services.sh /opt/nightpay-marketplace/current
systemctl restart nightpay-marketplace
```

---

## 4. Health check and self-heal (every minute)

`nightpay-health.timer` runs `nightpay-health.sh` every minute as root. It prints one
line per check and exits 1 on any failure:

| Check | What it asserts |
|---|---|
| api | `GET /availability` answers `status=available`; prints the agent count |
| catalog | `GET /agents?limit=1` answers 200 (schema/index/read path works) |
| disk (writable) | the `nightpay` user can create and remove a probe file in the state dir |
| disk (space) | usage below `NIGHTPAY_DISK_WARN` (80%) / `NIGHTPAY_DISK_FAIL` (90%) |
| WAL | `jobs.db-wal` ≤ `NIGHTPAY_WAL_MAX_MB` (256 MB); larger means checkpoints are stuck |
| services | `nightpay-marketplace.service` active |
| timers | all 8 NightPay timers active |
| failed units | any failed `nightpay-*` unit is reported as `[WARN]` |
| rail (only when marker present) | gateway and facilitator active; `/x402/health` and facilitator `/health` answer 200 |
| backup | newest `nightpay-*.tar.gz` newer than `NIGHTPAY_BACKUP_MAX_AGE_HOURS` (26h); first absence is a grace warning |
| memory | available memory not below 10% (warning) |
| TLS | certificate for `NIGHTPAY_PUBLIC_HOST` valid ≥14 days (warning if unreadable) |

**Dead-man's switch:** set `NIGHTPAY_HEALTHCHECK_PING_URL` (Healthchecks.io style) in
`ops.env`. Every passing run pings it; a failing run pings `<url>/fail`. If the host
or the timer dies entirely, the external service alerts.

**Self-heal:** after `NIGHTPAY_HEAL_AFTER` (3) consecutive failed API checks, the
health service restarts `nightpay-marketplace.service` — at most once per
`NIGHTPAY_HEAL_COOLDOWN` (1800s). It never retries backups or sweeps; those alert
through `OnFailure`. Set `NIGHTPAY_HEAL=0` to disable.

Run it by hand:

```bash
bash /opt/nightpay-marketplace/current/bin/nightpay-health.sh
```

---

## 5. Alerts

Every NightPay unit has `OnFailure=nightpay-alert@%p.service`; the reporter writes
the unit name and last 30 journal lines (redacted through `nightpay_redact`: bearer
tokens, credential-like key/values, long hex strings and base64 blobs removed) into
the journal, and — when a webhook is configured — posts to `NIGHTPAY_ALERT_WEBHOOK_URL`
with at most one message per failed unit set per `NIGHTPAY_ALERT_DEDUPE_SECONDS`
(default 3600).

Configure in `/etc/nightpay/ops.env` (all optional):

| Variable | Default | Meaning |
|---|---|---|
| `NIGHTPAY_ALERT_WEBHOOK_URL` | — | Slack-compatible JSON (`{"text": ...}`) by default; Discord (`content`) and Telegram (`sendMessage` with `chat_id`) shapes are detected from the URL. For Telegram set `NIGHTPAY_ALERT_TELEGRAM_CHAT_ID`. |
| `NIGHTPAY_ALERT_WEBHOOK_FORMAT` | `auto` | `auto`, `slack`, `discord`, `telegram`, `json` |
| `NIGHTPAY_ALERT_SITE` | `nightpay` | Host name shown in alerts |
| `NIGHTPAY_ALERT_DEDUPE_SECONDS` | `3600` | Per-device dedupe window |
| `NIGHTPAY_HEALTHCHECK_PING_URL` | — | Dead-man's switch base URL |
| `NIGHTPAY_PUBLIC_HOST` | `api.<domain>` | TLS expiry watch |

Test the reporter without waiting for a real failure:

```bash
systemctl start nightpay-sweep@bogus.service   # fails: unknown job
journalctl -u nightpay-alert@nightpay-sweep.service -n 20 -o cat
systemctl reset-failed 'nightpay-sweep@*' 'nightpay-alert@*'
```

---

## 6. Scheduled jobs

`deploy/systemd/` installs one timer per job (all enabled and active immediately):

| Timer | Schedule | Job | What it does |
|---|---|---|---|
| `nightpay-health.timer` | every minute | health | section 4 |
| `nightpay-sweep@refund-unclaimed.timer` | hourly at :07 | `gateway.sh refund-unclaimed` | refund hires aged past `UNCLAIMED_REFUND_HOURS` (24h) with zero claims and a valid `commitmentHash` |
| `nightpay-sweep@optimistic-sweep.timer` | hourly at :23 | `gateway.sh optimistic-sweep` | complete delivered jobs whose optimistic window (`OPTIMISTIC_WINDOW_HOURS`, 48h) has expired |
| `nightpay-sweep@fees-reconcile.timer` | hourly at :41 | `fees reconcile` + `fees balance --verify` | book any missing fee rows; fail if the ledger rollup disagrees with entries |
| `nightpay-sweep@fees-sweep.timer` | daily at 05:11 | consolidate + sweep | consolidate every accrued fee into batches; when the rail is active and the Cardano balance ≥ `NIGHTPAY_FEE_SWEEP_MIN_ATOMIC` (5,000,000 = 5 USDM/ADA) pay it to the treasury through the x402 rail; otherwise print what is consolidated |
| `nightpay-sweep@split-unselected.timer` | daily at 04:07 | `gateway.sh split-unselected` | split a contest with ≥1 submission and no winner `SPLIT_CONTEST_GRACE_HOURS` (168h) after voting ended |
| `nightpay-backup.timer` | daily 02:17 | backup | section 7 |
| `nightpay-maintenance.timer` | daily 03:17 | maintenance | section 8 |

**Skipping vs failing:** the three job sweeps (refund, optimistic, split) print
`SKIP <job>: settlement is not configured yet (MASUMI_API_KEY OPERATOR_ADDRESS
RECEIPT_CONTRACT_ADDRESS missing from /etc/nightpay/settlement.env)` and exit 0 when
no settlement credentials exist — a marketplace-only host must not alarm every hour.
Once `settlement.env` (or `marketplace.env`) has those three values, a failure exits 1
and alerts. The fee jobs fail loudly if `OPERATOR_SECRET_KEY` is missing.

**Previewing before acting:** the three job sweeps act once settlement credentials
exist (`MASUMI_API_KEY`, `OPERATOR_ADDRESS`, `RECEIPT_CONTRACT_ADDRESS`); without them
they print `SKIP ...` and exit 0. To preview what this host would refund, complete or
split before letting them act, set `NIGHTPAY_SCHEDULES_DRY_RUN=1` in `ops.env` and read
`journalctl -u 'nightpay-sweep@*' -n 50 -o cat`, then set it back to `0`.

Run any job by hand:

```bash
systemctl start nightpay-sweep@fees-reconcile.service
journalctl -u nightpay-sweep@fees-reconcile.service -n 30 -o cat
# or outside systemd, reading the same env files:
NIGHTPAY_ETC_DIR=/etc/nightpay bash /opt/nightpay-marketplace/current/bin/nightpay-scheduled.sh fees-sweep
```

**Fee sweeps on demand** (any time, not only the daily timer):

```bash
export X402_UPSTREAM_URL=http://127.0.0.1:8090 X402_OPERATOR_TOKEN="$OPERATOR_SECRET_KEY"
npx nightpay fees balance
npx nightpay fees sweep --network cardano:preprod --asset <unit>
npx nightpay fees sweep --network cardano:preprod --asset <unit> --execute   # pays to treasury (needs the gateway + CARDANO_MNEMONIC)
npx nightpay fees sweep --record <sweep_id> --tx <hash>                      # record a transfer made elsewhere
npx nightpay fees sweep --release <sweep_id>                                 # unreserve a prepared sweep
```

Details and the HTTP API: [FEE_LEDGER.md](FEE_LEDGER.md).

---

## 7. Backups and restore

`nightpay-backup.service` (`bin/nightpay-backup.sh`) runs daily and safely while the
services are up:

1. copies `/var/lib/nightpay` (x402 stores, receipts, action catalog);
2. replaces every copied SQLite database with a consistent snapshot through SQLite's
   online backup API (mode `ro`, never `cp`), switches it to `journal_mode=DELETE`
   (one self-contained file), runs `PRAGMA integrity_check` and fails the backup if it
   is not `ok`;
3. strips runtime locks/sockets and adds `/etc/nightpay/*.env`;
4. writes `nightpay-<UTC>.tar.gz` (mode 600, dir 700), proves the archive lists, and
   updates `latest`;
5. retention: the newest `NIGHTPAY_KEEP_MIN` (7) archives always stay; older ones are
   pruned once older than `NIGHTPAY_KEEP_DAYS` (35);
6. optional off-site: with `NIGHTPAY_OFFSITE_RCLONE=b2:bucket/nightpay` (and
   `NIGHTPAY_RCLONE_CONFIG`, default `/etc/nightpay/rclone.conf`) the archive is copied
   off-site with rclone. **The archive contains the env files (operator token,
   mnemonic once the rail is on), so the off-site target must be encrypted at rest
   and access-controlled.**

**Restore** (the archive holds `state/` and `etc/`):

```bash
systemctl stop nightpay-x402-gateway nightpay-marketplace nightpay-sweep@* 2>/dev/null || true
D=$(mktemp -d); tar -C "$D" -xzf /var/lib/nightpay-backups/nightpay-<UTC>.tar.gz
# keep a copy of what is there now, then restore state and env
mv /var/lib/nightpay /var/lib/nightpay.before-restore
install -d -o nightpay -g nightpay -m 700 /var/lib/nightpay
cp -a "$D/state/." /var/lib/nightpay/
chown -R nightpay:nightpay /var/lib/nightpay && chmod 700 /var/lib/nightpay
# only if the env files were lost:
cp -a "$D/etc/"*.env /etc/nightpay/ && chown root:nightpay /etc/nightpay/*.env && chmod 640 /etc/nightpay/*.env
systemctl start nightpay-marketplace
bash /opt/nightpay-marketplace/current/bin/nightpay-health.sh
```

The restored database is a self-contained file (no WAL sidecar needed). Restoring
over a stopped service is safe; never copy a database over a running one. Verify with
`systemctl start nightpay-health.service` and a `fees balance --verify` query.

---

## 8. Daily maintenance

`nightpay-maintenance.service` (`bin/nightpay-maintenance.sh`):

- runs `PRAGMA quick_check` on every `*.db` under `/var/lib/nightpay` (as the service
  user, so no sidecar file gets the wrong owner), then `PRAGMA optimize` with
  `analysis_limit=1000` (fresh planner statistics; finishes in milliseconds even at
  100k agents);
- prunes release directories beyond `NIGHTPAY_KEEP_RELEASES` (5), never `current`;
- reports the footprint of state, backups and journal.

---

## 9. Payment rail: install the facilitator, then activate

### 9.1 Prerequisites (once)

```bash
# Cardano Foundation x402 facilitator, light profile (hosted Blockfrost + Postgres)
git clone https://github.com/cardano-foundation/cardano-x402-facilitator.git /opt/nightpay-facilitator
cd /opt/nightpay-facilitator/deploy
cp .env.example .env
# edit .env: POSTGRES_ADMIN_PASSWORD=<strong>, BLOCKFROST_PROJECT_ID=<preprod project id>
# optional: CARDANO_NETWORK=preprod (default)
docker compose --profile light up -d --build   # builds the image once and starts it
curl -s http://127.0.0.1:4022/supported | head -c 400
```

The facilitator unit (`nightpay-x402-facilitator.service`) runs
`docker compose --profile light up -d --remove-orphans` on start; the compose file
publishes only `127.0.0.1:4022`, and `restart: unless-stopped` keeps containers up.

### 9.2 Fill `/etc/nightpay/x402.env`

The installer writes a template the first time (operator token already copied from
`marketplace.env`). Fill at least:

```ini
X402_ENABLED=1
X402_NETWORKS=cardano:preprod
X402_PAY_TO_PREPROD=addr_test1...        # operator hot wallet payout address
X402_TREASURY_ADDRESS_PREPROD=addr_test1...  # where consolidated 2% fees go (must differ from payTo)
CARDANO_MNEMONIC="..."                   # hot wallet mnemonic (signs fee sweeps; never printed)
X402_OPERATOR_TOKEN=<same as marketplace.env OPERATOR_SECRET_KEY>
# optional:
X402_MASUMI_ENABLED=1
X402_MASUMI_NETWORK=cardano:preprod
X402_MASUMI_AMOUNT=1000000
X402_ACTIONS_ENABLED=1
X402_ACTIONS_FILE=/var/lib/nightpay/actions.json   # copy x402/actions.example.json there and edit
```

`X402_TREASURY_ADDRESS_MAINNET`, `X402_PAY_TO_MAINNET` are required only if
`cardano:mainnet` is listed. Mainnet is refused by the rail script unless
`NIGHTPAY_ALLOW_MAINNET=1` is also in the file (written human approval after
[X402_CARDANO.md §8](X402_CARDANO.md)). `X402_OPERATOR_BYPASS` and
`X402_ALLOW_UNVERIFIED` are test switches and are refused with mainnet.

### 9.3 Preflight, then activate

```bash
cd /opt/nightpay-marketplace/current
bash bin/nightpay-rail.sh preflight      # validates via the gateway's own config loader; changes nothing
bash bin/nightpay-rail.sh activate nightpay.dev
```

`activate` is fail-closed and, in order:

1. re-runs the configuration checks; refuses on any problem (missing payTo, token
   mismatch, mainnet without allowance, gateway config error);
2. writes `/etc/nightpay/x402-enabled` (marker), starts the facilitator unit, waits up
   to 180s for `/supported`, and checks that every selected network advertises the
   `exact` scheme;
3. starts the gateway unit, waits up to 90s for `/x402/health` → 200;
4. re-renders `/etc/caddy/imports/nightpay.caddy` in `on` mode (every API path →
   `127.0.0.1:4020`), validates and reloads Caddy. If Caddy rejects or reload fails,
   **the rail is taken back down** (marker removed, units stopped) so no paid route
   is ever reachable around the gateway;
5. prints `rail: ACTIVE`, enables both units at boot, and sends a notification if a
   webhook is configured.

If any earlier step fails, the rollback removes the marker, stops both units and
leaves routing untouched.

### 9.4 Status and deactivation

```bash
bash bin/nightpay-rail.sh status        # marker, unit states, gateway/facilitator health, routing, config summary
bash bin/nightpay-rail.sh deactivate    # routing off first, then disable/stop both units and remove the marker
```

Deactivating sends all API paths straight to MIP-003 again; paid routes stop being
enforced. It notifies if a webhook is configured.

---

## 10. Troubleshooting

| Symptom | Where to look | Fix |
|---|---|---|
| `health: FAILED (1 check(s))` — api | `journalctl -u nightpay-marketplace -n 100 -o cat` | service crashed or DB locked; health restarts after 3 failures; check disk/WAL lines |
| health unit exits 226/NAMESPACE | `journalctl -u nightpay-health` | a `ReadWritePaths` directory is missing; units use `RuntimeDirectory=nightpay-health` / `StateDirectory=nightpay-backups` — reinstall units from a current release |
| `[FAIL] db: write-ahead log is N MB` | health output | checkpoints stuck: reduce load, check disk latency, restart API service in a quiet moment; maintenance runs `PRAGMA optimize` daily |
| `[FAIL] backup: newest backup is Nh old` | `journalctl -u nightpay-backup` | run `systemctl start nightpay-backup.service`; check disk space and `/var/lib/nightpay-backups` permissions |
| `fees-reconcile: ... balances consistent` missing / drift | `journalctl -u nightpay-sweep@fees-reconcile` | run `npx nightpay fees reconcile --json`, inspect `rollup_drift`, never hand-edit rows |
| `fees-sweep: ... below the sweep minimum` | journal | normal: fees are consolidated and wait for `NIGHTPAY_FEE_SWEEP_MIN_ATOMIC` or a manual `fees sweep --execute` |
| `SKIP refund-unclaimed: settlement is not configured yet` | journal | expected on marketplace-only hosts; fill `MASUMI_API_KEY`, `OPERATOR_ADDRESS`, `RECEIPT_CONTRACT_ADDRESS` in `/etc/nightpay/settlement.env` |
| failed unit alerts at most hourly | `journalctl -u nightpay-alert@<unit>` | alert reporter dedupes per unit set; `NIGHTPAY_ALERT_DEDUPE_SECONDS=0` to lift |
| webhook not delivered | `journalctl -u nightpay-alert@<unit>` | URL/format wrong or the webhook endpoint unreachable; the reporter exits 1 when a configured webhook rejects a post |
| `rail: ...` preflight fails | `nightpay-rail.sh preflight` output | fix the named field in `x402.env`; never set `X402_OPERATOR_BYPASS` in production |
| gateway `/x402/health` 503 after activation | `journalctl -u nightpay-x402-gateway` and facilitator `/supported` | facilitator down or missing a network; `nightpay-rail.sh deactivate` to route around it |
| Caddy rejects new routing during activate | output of `caddy validate --config /etc/caddy/Caddyfile` | rail rolls itself back; fix snippet/Caddy, re-run activate |
| deploy failed | CI log / installer output | installer restores previous release + Caddy snippet; inspect `bin/install-marketplace.sh` output |
| `nightpay-rail.sh activate` refuses mainnet | message in output | expected: add `NIGHTPAY_ALLOW_MAINNET=1` to `x402.env` only after the §8 checklist is signed |

---

## 11. Verification

```bash
bash test/ops-services.sh              # static units + backup/health/alert/scheduled/rail/maintenance scripts (any Linux)
sudo bash test/ops-services.sh         # also installs the units under systemd in a clean host/WSL and
                                       # exercises timers, backup, self-heal, crash restart, alert pipeline
bash test/quality-gate.sh              # full offline gate including test/e2e-flows.py and load --quick
python3 test/load-100k.py              # full 100,000-agent load test (report: docs/LOAD_TEST_100K.md)
```

The systemd section of `test/ops-services.sh` refuses to run if a NightPay install
already exists on the host, and removes everything it created on exit.

---

## 12. Security posture of the service set

- MIP-003 and the facilitator bind loopback only; Caddy exposes only 80/443, and in
  `on` mode every API path goes through the gateway.
- The gateway runs as `nightpay` (never root), with `NoNewPrivileges`, `PrivateTmp`,
  `ProtectSystem=strict`, `ProtectHome=true`, writable only in `/var/lib/nightpay`.
- Secrets live in `/etc/nightpay/*.env` (`640 root:nightpay`); `nightpay-rail.sh` prints
  only sanitized config from the gateway; the alert reporter redacts before posting.
- The rail fails closed: `X402_ENABLED=1` requires real payTo/treasury/token and a
  reachable facilitator; `X402_ALLOW_UNVERIFIED=1` and `X402_OPERATOR_BYPASS=1` are
  rejected on mainnet.
- Backups are verified before they count and are mode 600; off-site copies are
  optional and must be encrypted.
- No unit selects `cardano:mainnet`, enables unverified payments, or contains a
  credential — checked by `test/ops-services.sh`.
