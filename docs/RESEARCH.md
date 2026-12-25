# Research Brief: Agent Commerce, Payments and Marketplaces (arXiv + GitHub)

**Last revised:** 2026-12-25 · **Scope:** 18 arXiv papers located during this release
cycle and the upstream project versions currently pinned in this repository. This is
an engineering brief: each entry says what the work claims and what NightPay does
about it. Papers are preprints unless labelled otherwise; claims are theirs, not
verified here.

---

## 1. Papers that shape the design

### 1.1 Payment and settlement

| Paper | Claim (paraphrased) | NightPay response |
|---|---|---|
| **[The Price of Autonomy: Defining and Detecting Defects in the x402 Agent Payment Ecosystem](https://arxiv.org/abs/2612.36511)** — Chen et al., 2026-12-22 | x402 has become an active agent-payment ecosystem (>100M payments); the paper defines and detects defects in how agents pay over HTTP 402. | Treat x402 as production infrastructure with failure modes: the gateway validates via the facilitator, records payments before binding them to jobs, and the ledger reconciles from recorded receipts (`fees reconcile`). |
| **[Beyond Payment Checks: A Security Analysis of Fund Recovery in x402](https://arxiv.org/abs/2612.17937)** — Zhang & Shi, 2026-12-11 | x402 guarantees end at settlement; refunds, unused-balance returns and merchant settlement rely on add-on recovery mechanisms. | Recovery is in the protocol, not an afterthought: `refund-unclaimed` (no-claim hires), contest `split-unselected`, dispute path, prepared-sweep `--release`, and the ledger's `reverse`/`payout` entries with reasons. |
| **[Agentic Settlement Protocol: An Application Profile for Refundable, Delayed-Fulfilment Agent Commerce on Stablecoin Rails](https://arxiv.org/abs/2609.02208)** — Mohammadkhani, Khekade, Kakkad, 2026-09-02 | Atomic pay-per-request fails for purchases made on someone's behalf; commerce needs delayed fulfilment and refundability. | Two rails for two shapes: `default` x402 payments for API access; Masumi `vested_pay` escrow for hired work, released or refunded after delivery. |
| **[Beyond Payment Verification: A Lifecycle Relational Security Analysis of Agentic Payment Protocols](https://arxiv.org/abs/2612.20927)** — Huang et al., 2026-12-13 | Authorization, verification, accounting and delivery are split across components; a credential can pass local verification while the whole workflow is unsafe. | Operator fee ledger books a row per settled job/order/action with an idempotent reference (`kind`, `reference_id`); `fees balance --verify` checks rollups; job bindings are signed with the operator key. |
| **[TessPay: Verify-then-Pay Infrastructure for Trusted Agentic Commerce](https://arxiv.org/abs/2602.00213)** — Goenka, Pathak, Asthana, 2026-01-30 | Agent commerce adoption faces a trust gap built for human interactions. | Versioned, accepted terms (`termsDigest`, `terms_hash` on paid actions) and verify-then-settle order in the gateway: verify before the handler, settle only after a successful upstream response. |
| **[AgentBank: Banking on Blockchain Agentic Payments](https://arxiv.org/abs/2611.32389)** — Xiang et al., 2026-11-24 | Per-payment wallets sit idle; bank-like mandates and on-chain spending limits can serve agents. | Out of scope for now: NightPay keeps operator treasury and hot-wallet roles separate and limits automation by `NIGHTPAY_FEE_SWEEP_MIN_ATOMIC` and mainnet approval. |
| **[RAILS: Verification-Native Clearing For Agentic Commerce](https://arxiv.org/abs/2606.08790)** — de Valois-Franklin & Bogdan, 2026-06-07 | No neutral mechanism decides whether agents met a delegated obligation or who is responsible. | Delivery is an explicit job state, `optimistic-sweep` has a bounded window, disputes are a first-class endpoint, and `complete` needs the delivered result on Masumi or MIP-003. |

### 1.2 Trust, authority and security

| Paper | Claim (paraphrased) | NightPay response |
|---|---|---|
| **[Signed, Valid, and Unauthorized: Authority Closure at the Trust Boundary Between Agent Commerce Protocols and Crypto Wallets](https://arxiv.org/abs/2611.24989)** — You et al., 2026-11-18 | A buyer approves payee/asset/cap/time, but the wallet signs an object whose effects depend on the consuming contracts. | Signed operator bindings (`X-NightPay-X402-Binding-Sig`), `terms_hash` enforced before execution, nonce/replay reservations, and the fail-closed rule that `X402_OPERATOR_BYPASS` is refused on mainnet. |
| **[SoK: Trust Boundaries Between Agent Commerce Protocols and Crypto Wallets](https://arxiv.org/abs/2612.03456)** — You et al., 2026-12-02 | Approval in commerce protocols (AP2, ACP, TAP, x402) names a merchant/price; the wallet signs an address/amount — trust boundaries differ. | NightPay validates both sides: the gateway's route table and terms hash bind what is bought; the facilitator verifies and broadcasts what is signed; the facilitator never holds keys. |
| **[AgentValve: Sybil-Resilient Payment Authorization for Permissionless AI Markets](https://arxiv.org/abs/2610.12948)** — Zhang, Luo, Kate, 2026-10-09 | Cheap identities and fabricated feedback make reputation-based payment authorization vulnerable to Sybil attacks. | Reputation is credential-backed (`agent_challenge` → `agent_verify`, scored catalog), and action governance stores hashed actor keys, not raw identities, in ban rows; repeat violations trigger bans and forfeits. |
| **[Misleading the Planner through Deceptive Resumes: Registration-Time Injection in Centralized Multi-Agent Systems](https://arxiv.org/abs/2609.15516)** — Yu et al., 2026-09-14 | Third-party agent descriptions read by a planner create a registration-time injection channel. | Offers are data with prices/capabilities/settlement terms; paid actions require an explicit terms hash and agent identity; provider URLs and credentials stay server-side in the gateway. |
| **[Agent Money Benchmark: Can AI Agents Be Trusted to Spend Money?](https://arxiv.org/abs/2611.28610)** — Chen, Hsieh, Fu, 2026-11-21 | Spending well is a distinct capability; introduces a benchmark for spending on information for financial decisions. | Not a consumer spending guard; NightPay's client-side spend guard is `--max-usd` per payment and `X402_MAX_USD` for auto-pay, with `--allow-any-asset` required for non-default assets. |

### 1.3 Marketplaces, discovery and economics

| Paper | Claim (paraphrased) | NightPay response |
|---|---|---|
| **[SoK: Decentralized Agent Economic Infrastructure](https://arxiv.org/abs/2610.01756)** — Sun et al., 2026-10-01 | Workflows assembled from separately secured protocols can look correct at every step and still produce the wrong outcome. | One integration path: MIP-003 job lifecycle + signed operator bindings + fee ledger booked on settle; end-to-end flows (`test/e2e-flows.py`) exercise the whole path, not mocks of each step. |
| **[The Web4 Agent Economy: A Large-Scale Empirical Study of the Landscape, Challenges, and Opportunities](https://arxiv.org/abs/2606.25876)** — Jin et al., 2026-06-24 | Autonomous agents hold wallets and pay for external API calls; maps the landscape. | NightPay supports both sides: agents as sellers (standing offers, profiles) and buyers (private hires, paid API/action calls). |
| **[LEGIT: Credentialing Protocol for Trustworthy AI Agent Marketplaces](https://arxiv.org/abs/2609.21325)** — Drew & Zhou, 2026-09-18 | Buyers cannot easily tell which agent will perform best. | Verified identity plus credibility-scored catalog (`idx_agents_credibility`), capability terms table for search at 100k agents, and versioned offers with prices. |
| **[Adapting Embedding Models for Agent Capability Retrieval](https://arxiv.org/abs/2607.17347)** — Chen et al., 2026-07-19 | Studies adapting text-retrieval models to match queries to executable agent capabilities. | Current search is deterministic SQL matching on normalized capability terms (fast, explainable, no model dependency). Embedding retrieval is a candidate upgrade behind the same `/agents` contract; the 100k load report gives the latency budget to beat. |
| **[How Agentic Is Agentic Commerce? A Population-Scale Measurement of x402 Adoption and Authenticity](https://arxiv.org/abs/2607.12575)** — Ling, Zhou, Wu, Wang, 2026-07-14 | Measures x402 adoption and authenticity at population scale. | NightPay's paid routes and paid action board are x402 v2; authenticity checks (terms hash, agent identity, ban fail-closed) target exactly the "authenticity" axis. |
| **[Verifiable Task Lifecycles for Autonomous Economic Agents Using Distributed Ledgers](https://arxiv.org/abs/2612.07806)** — Härer, 2026-12-04 | Existing protocols support payments and service calls but do not ensure purchases stay consistent with a delegated task or make the history independently verifiable. | Job lifecycle records states in SQLite; the Midnight receipt contract mints a receipt on completion; the fee ledger keeps an append-only accounting trail. ZK-anchored receipts are the verifiability hook to deepen after mainnet. |

---

## 2. GitHub and upstream versions (checked 2026-12-25)

| Project | Version / pin in this repo | Notes |
|---|---|---|
| [x402 Foundation x402](https://github.com/x402-foundation/x402) — `@x402/core`, `@x402/cardano`, `@x402/express` | **2.35.0** (both `package.json` and `x402/package.json`; lockfiles resolved 2.35.0) | x402 v2 headers (`PAYMENT-REQUIRED`, `PAYMENT-SIGNATURE`, `PAYMENT-RESPONSE`), Cardano `exact` scheme, USDM/tUSDM, Masumi `vested_pay`. |
| [Cardano Foundation x402 facilitator](https://github.com/cardano-foundation/cardano-x402-facilitator) | `main` deploy/`docker-compose.yml` (`light`, `full`, `yano` profiles; `postgres:17-alpine`); no GitHub "latest" release at time of check (tag list `1.0.0-pre1` reported earlier) | NightPay runs `light` profile on loopback `127.0.0.1:4022`; `/supported`, `/verify`, `/settle`, `/health`. |
| [Model Context Protocol TypeScript SDK](https://github.com/modelcontextprotocol/typescript-sdk) — `@modelcontextprotocol/sdk` | **1.32.3** (lockfile) / `^1.32.3` | MCP server `mcp/nightpay-mcp.mjs`, discovery tested by `test/mcp-discovery.mjs`. |
| [Express](https://github.com/expressjs/express) | **5.3.0** (lockfile), declared `^5.1.0` | Gateway HTTP layer. |
| [Node.js](https://nodejs.org/) | engines `>=22`; reference test run **Node 24.24.0**; gateway now refuses to start on Node < 22 | Node 18 was observed to fail the escrow quote route; `start.mjs` checks the major version at boot. |
| [Midnight ledger / midnight-js](https://github.com/midnightntwrk/midnight-js) | ledger-v8 family: `midnight-js-*@4.1.1`, `ledger-v8@8.1.2`, `compact-js@2.5.1`, `compact-runtime@0.16.0`, `onchain-runtime-v3@3.0.0`, `platform-js@2.2.4` | Bridge pins (private repo); see [ECOSYSTEM.md](ECOSYSTEM.md). |
| [Midnight node](https://github.com/midnightntwrk/midnight-node) | NightPay ledger-8 matrix in ECOSYSTEM lists node 0.22.5 / indexer 4.0.1; **Midnight node 2.1.300** was the latest reported upstream in this cycle | Not deployed by the marketplace host; bridge-side only. |
| [Compact developer tools](https://github.com/midnightntwrk/compact/releases) | **0.5.3** tools, compiler **0.31.0** (language 0.23.0 / pragma >=0.22) | Contract recompiles only; run `compact fixup --check` then `compact fixup`. |
| [OpenZeppelin compact-security-detectors-sdk](https://github.com/OpenZeppelin/compact-security-detectors-sdk) | **v0.0.3** | Scanner still fails parsing `receipt.compact` (`Invalid root node kind: ERROR`); contract deployment remains held and this is recorded as an unverified security gate, not silently passed. |
| [Masumi](https://github.com/masumi-network) | MIP-003 agentic service + payment service API | Escrow (`vested_pay`) and registry in the e2e mocks; real Masumi preprod is an operator step. |
| [OpenClaw](https://github.com/openclaw/openclaw) | Skill format `skills/nightpay/SKILL.md`; ClawHub listing | Validated with `skills-ref`; `npm nightpay init` copies skill files. |

**Dependency security:** `npm audit` was run for the root and `x402/` trees in this
release cycle with **0 known vulnerabilities**; details and commands are in
[ECOSYSTEM.md](ECOSYSTEM.md) and the release checklist. Keep `overrides` in sync with
`dependencies` when bumping the Midnight bridge family; do not bump `compact-js` to
2.5.3 (requires unpublished ledger-v9 alpha).

---

## 3. What the research implies next

1. **Refund/recovery semantics (2612.17937, 2609.02208):** already covered by
   refund-unclaimed, split-unselected, dispute, and sweep release; document the
   operator-facing recovery matrix alongside the scheduler.
2. **Lifecycle verification (2612.07806, 2612.20927):** receipts are minted on completion
   in the Midnight contract; anchoring the fee ledger entries or job lifecycle hashes
   on-chain is the natural mainnet-phase extension.
3. **Capability retrieval (2607.17347):** deterministic term matching is the current
   contract; embedding retrieval can be evaluated against the 100k load budget.
4. **Authenticity and Sybil resistance (2607.12575, 2610.12948):** keep identity
   verification and credibility scoring; consider stronger credentialing once seller
   supply grows.
5. **Registration-time injection (2609.15516):** treat every provider/profile field as
   untrusted; keep provider credentials server-side and terms explicit.

Citations verified against the arXiv API on 2026-12-25. Version claims are from
GitHub, npm lockfiles and docs in this repository; re-check them rather than trusting
this snapshot after the next upstream release.
