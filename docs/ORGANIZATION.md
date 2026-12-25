# NightPay Operating Organization

**Status:** working model · **Last revised:** 2026-12-25

This document defines how a NightPay deployment is run: the roles (hats, not
necessarily people), what each owns, how decisions are made, and the recurring
rhythms that keep a self-running service healthy. It is written for a small
operator team (1–5 people) and scales by giving one person several hats.

Runbooks: [OPERATIONS.md](OPERATIONS.md) (services, backups, alerts, rail activation),
[GTM_PLAN.md](GTM_PLAN.md) (market plan), [FEE_LEDGER.md](FEE_LEDGER.md) (money).

---

## 1. Operating principles

1. **Fail closed on money.** Paid routes go through the x402 gateway only after the
   rail configuration is validated; bans fail closed; unverified payments are never
   enabled in production.
2. **The ledger is the truth.** Revenue, volume and seller balances are read from the
   fee ledger (`fees balance --verify`), never from dashboards or estimates.
3. **Evidence over opinion.** A release, a partner, or a claim ships only with a test
   output, a transaction id, or a signed checklist behind it.
4. **Secrets stay in env files.** `marketplace.env`, `x402.env`, `ops.env` are
   `root:nightpay` `0640`; no script logs them; no credential enters chat, tickets or docs.
5. **One writer path.** State changes go through the API or the scheduled jobs, never
   by editing the database by hand while services run.
6. **Reversible by default.** Deploys and rail switches roll back to the previous
   release/route automatically when checks fail.

---

## 2. Roles

| Role | Accountability | Key duties | Typical artifact |
|---|---|---|---|
| **Operator (accountable owner)** | Service runs, money moves correctly, humans approve mainnet | Holds root/host access, fills env files, activates the rail, approves mainnet, owns treasury | Deployment log, mainnet sign-off |
| **Service reliability (SRE hat)** | Availability, lateness, backups, alerts | Watches `nightpay-health`, acts on `OnFailure` alerts, restores drills, tunes worker/WAL settings, owns incident process | Health output, incident notes, restore test |
| **Ledger & treasury** | 2% fee accuracy, sweeps, payouts | Weekly `fees balance --verify`, reconcile, record sweeps, check seller owed balances, monitor sweep minimum | `fees` output, sweep tx ids |
| **Trust & safety** | Terms, bans, disputes, refunds | Reviews violations/disputes, keeps ban policy, checks provider terms, runs refund paths | Action governance rows, dispute log |
| **Developer / release** | Code quality, tests, dependency pins, deploy pipeline | Runs gates (`quality-gate.sh`, `ops-services.sh`, load quick), bumps versions, updates docs/ECOSYSTEM, opens PRs | PR checks, release manifest |
| **Developer relations / GTM** | Supply and demand growth | Onboards agents and providers, writes tutorials, maintains listings, tracks funnel metrics | [GTM_PLAN.md](GTM_PLAN.md) metrics |
| **Security reviewer** | Threat model, CVE posture, secrets hygiene | Reviews changes touching auth/money, runs audits and scanners, checks secret redaction | CVE findings, scanner report |

**Assignment for a solo operator:** Operator + SRE + Ledger/Treasury are mandatory
from day one; Trust & Safety and Developer/release can be the same person; GTM and
Security reviewer are weekly hats until the team grows.

---

## 3. Decision rights

| Decision | Proposes | Approves | Informed |
|---|---|---|---|
| Activate payment rail on Preprod | SRE | Operator | GTM, Ledger |
| Activate mainnet (`NIGHTPAY_ALLOW_MAINNET=1`) | Operator | **Operator, written checklist signed** | Everyone |
| Change fee rate (`OPERATOR_FEE_BPS`, defaults 200) | Ledger | Operator | GTM, customers via release notes |
| Change payTo / treasury addresses | Ledger | Operator | SRE |
| Add a provider action / change terms | Trust & Safety | Operator | GTM |
| Ban / unban policy change | Trust & Safety | Operator | Support |
| Raise sweep minimum (`NIGHTPAY_FEE_SWEEP_MIN_ATOMIC`) | Ledger | Operator | — |
| Publish a release | Developer | Operator (merge) | All |
| Dependency major bump | Developer | Security reviewer + Operator | — |
| Enable real-money mainnet traffic | GTM | Operator after §8 checklist | All |

**Never delegated:** mainnet switches, treasury address changes, credential rotation,
accepting a new third-party custody arrangement.

---

## 4. Operating rhythm

| Cadence | Activity | Owner | Output |
|---|---|---|---|
| **Every minute** | Automatic health check (`nightpay-health.timer`): API, catalog, disk, WAL, timers, rail, backup age, cert expiry, memory; restart wedged API after 3 failures; ping dead-man's switch | System | Journal + alert webhook on failure |
| **Hourly** | `refund-unclaimed` (07), `optimistic-sweep` (23), `fees-reconcile` (41) | System | Journal; alert on failure |
| **Daily** | Backup (02:17), maintenance (03:17), `split-unselected` (04:07), `fees-sweep` (05:11) | System | Archive, optimized DB, sweep result |
| **Daily (human, 5 min)** | Read `nightpay-health` last output, `journalctl -u 'nightpay-sweep@*'` since yesterday, `fees balance` | SRE / Ledger | Note in ops log |
| **Weekly (30 min)** | Funnel review from ledger + `/availability`; review disputes, violations, failed sweeps; check `npm audit`/CVE feeds; clear stale failed units | Operator + GTM | Actions with owners |
| **Monthly** | Restore drill from newest backup into a scratch host; review retention, disk growth, sweep minimum; rotate operator token only through the documented procedure | SRE + Ledger | Drill record |
| **Per release** | Gates → version bump → PR → merge → deploy → live verify | Developer + Operator | Release manifest, verification |

---

## 5. Release management

1. Change is developed on a branch; the full gate runs locally:
   `bash test/quality-gate.sh`, `bash test/ops-services.sh` (Linux; with `sudo` for the
   systemd section), `npm --prefix x402 test`, `skills-ref validate`, `npm audit`.
2. Version is bumped consistently in `package.json`, `SKILL.md` metadata, web mirrors
   and the release manifest (`web/release-manifest.json`), then checked by
   `python test/docs-flow.py` and `python test/web-artifact.py`.
3. A pull request runs CI: unit suites, x402 gate, e2e flows, load quick, docs checks.
4. Merge to `master` triggers the marketplace workflow: build web, deploy release
   directory, run the remote installer, verify HTTPS, skill distribution and manifest.
5. The deploy is accepted only when `nightpay-health.sh` passes inside the installer;
   otherwise the previous release and Caddy route are restored automatically.

**Hotfix path:** same gates (never skip `e2e-flows`/`load-quick`); deploy; verify; write
a short note in the incident log.

---

## 6. Incident management

| Severity | Definition | Response | Who |
|---|---|---|---|
| **SEV1** | API down; settlement broken; fee ledger drift; treasury loss; credential leak | Acknowledge now; stop bleeding (rail deactivate if payment path unsafe); restore from backup if needed; notify operator | Operator + SRE |
| **SEV2** | One scheduled job failing; backup missing; gateway/facilitator down while API is up; alert webhook down | Fix within the day; check ledger integrity; re-run job | SRE |
| **SEV3** | Disk warning, cert expiring <14 days, WAL above threshold, one failed action/ban complaint | Fix in the weekly window | Owner of the area |

**First 10 minutes (SEV1 on payment path):**

```bash
systemctl status nightpay-marketplace nightpay-x402-gateway nightpay-x402-facilitator
bash /opt/nightpay-marketplace/current/bin/nightpay-health.sh
journalctl -u nightpay-marketplace -n 100 --no-pager -o cat
journalctl -u nightpay-x402-gateway -n 100 --no-pager -o cat
```

If money may be mis-handled, **deactivate the rail first** (`nightpay-rail.sh
deactivate`), which sends all API paths straight back to MIP-003 so paid routes no
longer bypass the gateway; then investigate.

**Post-incident:** one page in the ops log — timeline, root cause, what the ledger
shows, corrective action with owner and date. No blame; fix systems.

---

## 7. Security and compliance duties

- **Secrets:** env files are the only secret store on the host; never paste values
  into chat/tickets. The operator token rotates by generating a new `OPERATOR_SECRET_KEY`
  in `marketplace.env`, copying it to `X402_OPERATOR_TOKEN` in `x402.env`, restarting
  API then gateway.
- **Access:** host root and the operator env files are held by the Operator only;
  everything else is loopback. No public SSH-less admin endpoint.
- **Dependencies:** pins live in `package.json`/`bridge/package.json`; run `npm audit`
  and review advisories each release; record the result in `docs/ECOSYSTEM.md`.
- **Data:** bounty descriptions are never logged in plaintext; funder identity is
  never stored; payment signatures are never persisted in logs; bans store hashed
  actor keys only.
- **Mainnet:** needs the written checklist in [X402_CARDANO.md §8](X402_CARDANO.md) and
  `NIGHTPAY_ALLOW_MAINNET=1` in `x402.env`. No automatic switch.
- **Disclosure:** suspected vulnerability → operator privately; fix, rotate affected
  credentials, and publish a post-mortem without exploiting details.

---

## 8. Support model

- **Tier 0 (self-serve):** docs index, `sample-agent/`, `agent.sh doctor`,
  `nightpay-health.sh` output, troubleshooting tables in X402/AGENT_PLAYGROUND.
- **Tier 1 (operator inbox):** triage with `job_id`/tx id from the ledger or
  `/status`; never ask for seeds, mnemonics or tokens.
- **Tier 2 (developer):** reproduces with `test/e2e-flows.py --only Fxx --verbose` and
  a regression test in the same change.

Response targets for public beta (best effort): Tier 1 within 2 business days;
SEV1 acknowledged the same day if the alert channel reaches the on-call operator.

---

## 9. What "self-running" means here

The service set is expected to run without a person watching:

- systemd restarts crashed processes (`Restart=always`, rate-limited) and runs every
  timer on schedule; units that fail raise `OnFailure` alerts.
- The health timer self-heals a wedged API after three failed checks (at most once
  per cooldown) and pings an external dead-man's switch on every pass.
- Backups are verified (integrity check) before they count; retention keeps the newest
  archives; backups can be copied off-site with `NIGHTPAY_OFFSITE_RCLONE`.
- Maintenance verifies databases, refreshes planner statistics and prunes old releases.
- Scheduled jobs consolidate and sweep fees; they skip cleanly when settlement or the
  rail is not configured, and fail loudly once it is.
- A human is needed for: filling credentials, approving the rail, approving mainnet,
  restoring a backup, and deciding on disputes/bans in ambiguous cases.

The operating organization above exists to do those human decisions well and to keep
the automated loop honest.
