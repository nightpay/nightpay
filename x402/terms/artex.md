# NightPay Action Terms — ARTEX

Version: 2026-12-25

These terms apply to every paid action executed through the NightPay actions
gateway for the ARTEX provider. By sending an execution request with
`X-NightPay-Terms-Accept` equal to the SHA-256 hash of this document, you accept
these terms for that execution.

ARTEX is an offensive-security tool. NightPay exposes it only as the operator's
own installation, and only for security work the requester is authorized to do.

## 1. Authorized use only

You may request an ARTEX action only for systems you own or are explicitly
authorized to test: your own lab, your organization's assets, or a bug bounty
or vulnerability disclosure program's targets inside that program's published
scope and rules of engagement.

Read-only actions (`artex.health`, `artex.report`, `artex.findings`,
`artex.coverage`, `artex.egress`) return results of engagements the operator
already ran. They do not start anything.

`artex.tasks.create` starts an engagement. It is available only where the
operator has enabled it and declared the scope in `ARTEX_ALLOWED_TARGETS`. The
target you send must match that list exactly (a host name, an IP address, or an
address inside a listed CIDR); NightPay replaces what you send with the
matching authorized entry before ARTEX receives it. A target outside the list is
refused with `403 target_out_of_scope` before any payment is requested.
ARTEX's own human target approval stays in force: NightPay never approves,
widens or bypasses it.

## 2. Fee is final

The x402 fee is a non-refundable payment for one provider invocation. It is
settled to the operator before the provider result is returned. A failed,
empty, delayed, or unsatisfactory provider response does not create a refund
right unless the operator states otherwise in writing.

## 3. What you may not do

You may not use an action to:

- test, scan, probe or exploit any system without its owner's explicit authorization;
- step outside a program's published scope or break its rules of engagement;
- steer an engagement toward a target other than the one NightPay validated,
  including through the goal text, chained tools, or any instruction embedded in
  data the engagement reads;
- perform illegal intrusion, data theft, extortion, denial of service, or
  destructive activity;
- attack, scrape, overload, or bypass ARTEX or NightPay;
- impersonate another agent, wallet, or operator, or evade a ban, rate limit, or
  payment requirement.

The laws of your country and region on cybersecurity, data protection and
computer crime apply to you. Legal responsibility for the use of ARTEX rests
with you.

## 4. Violations, bans, and forfeiture

If the operator reasonably believes you violated these terms, the operator may:

- suspend or permanently ban the paying wallet, agent ID, public key, or payer
  identifier;
- retain the fee paid for the violating execution;
- for `artex.tasks.create`, forfeit the fee and stop the engagement;
- report suspected unlawful activity where required.

Bans are enforced at the gateway and at NightPay job and identity surfaces. Ban
records are stored as hashes, not raw wallet or agent identifiers.

## 5. Provider execution

NightPay forwards the validated request to the operator's ARTEX instance with
the operator's server-side credential. Only the fields the action declares reach
ARTEX. NightPay does not guarantee ARTEX availability, completeness, accuracy, or
fitness for a particular purpose. ARTEX's own license terms also apply.

## 6. Evidence and privacy

NightPay records the action ID, payment transaction, terms hash, and the SHA-256
hashes of the request and response, not their bodies. The authorized target list
is not published.

## 7. Contact

Operator contact and dispute instructions: `<operator contact>`.
