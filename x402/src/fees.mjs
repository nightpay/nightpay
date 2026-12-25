import { spawn } from "node:child_process";
import { fileURLToPath, pathToFileURL } from "node:url";
import { ConfigError, loadConfig } from "./config.mjs";
import { actionForPath, loadActionCatalog } from "./actions.mjs";
import { executionIdFromContext } from "./action-executor.mjs";
import { MipActionError, mipOperatorGet, mipOperatorRequest } from "./mip-actions.mjs";
import { claimFromTransport } from "./payment-claims.mjs";
import { isSweepPath } from "./sweeps.mjs";

export const FEE_KIND_API = "x402_api_fee";
export const FEE_KIND_ACTION = "x402_action";
const COMMANDS = new Set(["balance", "sellers", "reconcile", "consolidate", "sweep", "sweep-status", "reverse", "payout"]);
const PAGE = 500;

function transportPath(context) {
  const transport = context?.transportContext?.request || context?.transportContext || context;
  return String(transport?.path || transport?.adapter?.getPath?.() || "");
}

/**
 * The ledger row a settled payment must produce, or null when the transfer is
 * not operator revenue: escrowed job value is booked by MIP when the job
 * settles, and a fee sweep is the operator moving fees that are already booked.
 */
export function feeAccrualFor(context, record, catalog) {
  if (String(record?.transfer_method || "default") === "masumi") return null;
  if (isSweepPath(record?.method, record?.route)) return null;
  const method = String(
    context?.method ||
      context?.transportContext?.method ||
      context?.transportContext?.request?.method ||
      context?.transportContext?.adapter?.getMethod?.() ||
      "POST",
  ).toUpperCase();
  const action = actionForPath(catalog, method, transportPath(context));
  const claim = claimFromTransport(context?.transportContext);
  const common = {
    network: String(record?.network || ""),
    asset: String(record?.asset || ""),
    gross_amount: String(record?.amount || "0"),
    tx_id: record?.tx || undefined,
  };
  if (action) {
    const executionId = executionIdFromContext(context);
    if (!executionId) return null;
    return {
      kind: FEE_KIND_ACTION,
      source: "action",
      reference_id: executionId,
      // A third-party provider keeps its declared share; the marketplace keeps the rest.
      ...(action.seller ? { fee_bps: action.seller.feeBps, seller_id: action.seller.id } : {}),
      ...common,
      meta: { action_id: action.id, route: record?.route, job_id: record?.job_id || undefined },
    };
  }
  const reference = claim.signatureDigest
    ? `sig:${claim.signatureDigest}`
    : record?.tx
      ? `tx:${record.tx}`
      : "";
  if (!reference) return null;
  return {
    kind: FEE_KIND_API,
    source: "route",
    reference_id: reference,
    ...common,
    meta: { route: record?.route, job_id: record?.job_id || undefined },
  };
}

/**
 * Books one settled payment in the MIP fee ledger. Best effort by design: a
 * ledger outage must never change the payment outcome already reported to the
 * client. The settlement receipt is still written and `fees reconcile` rebuilds
 * whatever this call missed.
 */
export async function accrueSettledFee(config, catalog, context, record, deps = {}) {
  const accrual = feeAccrualFor(context, record, catalog);
  if (!accrual) return { skipped: true };
  try {
    const result = await mipOperatorRequest(config, "/operator/fees/accrue", accrual, {
      fetchImpl: deps.mipFetchImpl || fetch,
      timeoutMs: 10_000,
    });
    return { booked: true, created: Boolean(result?.created), entry: result?.entry };
  } catch (error) {
    console.error(`[x402] fee accrual failed (fees reconcile will retry): ${String(error?.message || error)}`);
    return { booked: false, error: String(error?.message || error).slice(0, 200) };
  }
}

async function paged(config, path, query, listKey, options) {
  const items = [];
  for (let offset = 0; ; offset += PAGE) {
    const page = await mipOperatorGet(config, path, { ...query, limit: PAGE, offset }, options);
    const batch = Array.isArray(page?.[listKey]) ? page[listKey] : [];
    items.push(...batch);
    if (batch.length < PAGE) break;
  }
  return items;
}

/**
 * Rebuilds ledger rows the inline accrual missed: every settled action
 * execution and every settled payment claim. Idempotent: MIP ignores a
 * (kind, reference) pair it already has.
 */
export async function reconcileFees(config, catalog, deps = {}) {
  const options = { fetchImpl: deps.mipFetchImpl || deps.fetchImpl || fetch };
  const booked = [];
  const failures = [];
  const book = async (accrual) => {
    try {
      const result = await mipOperatorRequest(config, "/operator/fees/accrue", accrual, options);
      if (result?.created) booked.push(result.entry?.entry_id);
    } catch (error) {
      failures.push({ reference: accrual.reference_id, error: String(error?.message || error) });
    }
  };

  const executions = await paged(config, "/operator/actions/executions", { status: "settled" }, "executions", options);
  for (const execution of executions) {
    const action = catalog?.byId?.get(String(execution.action_id || ""));
    await book({
      kind: FEE_KIND_ACTION,
      source: "reconcile",
      reference_id: execution.execution_id,
      network: execution.network,
      asset: execution.asset,
      gross_amount: execution.amount,
      tx_id: execution.tx_id || undefined,
      // Without the catalog the default action rate is used; the inline path
      // normally books third-party shares first.
      ...(action?.seller ? { fee_bps: action.seller.feeBps, seller_id: action.seller.id } : {}),
      meta: { action_id: execution.action_id, reconciled: true },
    });
  }

  const receipts = await paged(config, "/operator/x402/receipts", { status: "settled" }, "receipts", options);
  for (const receipt of receipts) {
    // Escrow locks are job value, not operator revenue; MIP books those on completion.
    if (String(receipt.route || "").replace(/\/+$/, "") === "/start_job/escrow") continue;
    if (!receipt.signature_digest) continue;
    await book({
      kind: FEE_KIND_API,
      source: "reconcile",
      reference_id: `sig:${receipt.signature_digest}`,
      network: receipt.network,
      asset: receipt.asset,
      gross_amount: receipt.amount,
      tx_id: receipt.tx_id || undefined,
      meta: { route: receipt.route, reconciled: true },
    });
  }
  return { booked, failures, scanned: { executions: executions.length, receipts: receipts.length } };
}

function usage() {
  return `NightPay operator fee ledger

Usage (npx nightpay fees <command>, or: npx nightpay x402 fees <command>):
  balance [--network <id>] [--asset <id>] [--detail] [--verify] [--json]
  sellers [--network <id>] [--asset <id>] [--json]
  reconcile [--json]
  consolidate [--network <id>] [--asset <id>] [--json]
  sweep --network <id> --asset <id> [--to <treasury>] [--execute] [--json]
  sweep --record <sweep_id> --tx <hash> [--json]
  sweep --release <sweep_id> [--json]
  sweep-status <sweep_id> [--json]
  reverse <entry_id> --reason "<why>" [--json]
  payout --network <id> --asset <id> --seller <id> --amount <atomic> [--tx <hash>] [--json]

Environment:
  X402_UPSTREAM_URL / MIP_PORT     MIP-003 base URL that holds the ledger
  X402_OPERATOR_TOKEN              or OPERATOR_SECRET_KEY: operator bearer for the ledger
  X402_GATEWAY_URL                 gateway used by --execute (default http://127.0.0.1:<X402_PORT>)
  X402_TREASURY_ADDRESS[_<NET>]    destination of on-chain sweeps
  CARDANO_MNEMONIC                 operator hot wallet; read only by --execute, never printed

Any accrued amount consolidates and sweeps immediately; there is no minimum age or size.`;
}

const BOOL_FLAGS = new Set(["help", "h", "json", "execute", "record", "release", "detail", "verify"]);
// Options each command accepts; anything else is a typo and exits 2.
const OPTIONS = {
  balance: ["network", "asset", "state", "kind", "limit", "offset"],
  sellers: ["network", "asset"],
  reconcile: [],
  consolidate: ["network", "asset"],
  sweep: ["network", "asset", "to", "tx", "gateway"],
  "sweep-status": [],
  reverse: ["reason"],
  payout: ["network", "asset", "seller", "amount", "tx"],
};

function parseArgs(argv) {
  const args = { command: "balance", json: false, flags: {}, positional: [] };
  // A leading word is always the command, known or not: `fees spend` must not
  // fall through and run `balance`.
  if (argv.length && /^[a-z][a-z-]*$/.test(argv[0]) && !BOOL_FLAGS.has(argv[0])) {
    args.command = argv[0];
    argv = argv.slice(1);
  }
  const allowed = new Set(OPTIONS[args.command]);
  for (let index = 0; index < argv.length; index += 1) {
    const token = argv[index];
    if (token === "--help" || token === "-h") args.flags.help = true;
    else if (token === "--json") args.json = true;
    else if (token === "--execute") args.flags.execute = true;
    else if (token === "--record") args.flags.record = true;
    else if (token === "--release") args.flags.release = true;
    else if (token === "--detail") args.flags.detail = true;
    else if (token === "--verify") args.flags.verify = true;
    else if (token.startsWith("--")) {
      const key = token.slice(2);
      if (!allowed.has(key)) throw new Error(`unknown option ${token} for '${args.command}'`);
      const value = argv[index + 1];
      if (value === undefined || value.startsWith("--")) throw new Error(`${token} requires a value`);
      args.flags[key] = value;
      index += 1;
    } else args.positional.push(token);
  }
  return args;
}

function atomicToDecimal(amount, decimals = 6) {
  const digits = String(amount).padStart(decimals + 1, "0");
  return `${digits.slice(0, -decimals)}.${digits.slice(-decimals)}`.replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");
}

function gatewayUrl(config, flags) {
  return String(flags.gateway || process.env.X402_GATEWAY_URL || `http://127.0.0.1:${config.port}`).replace(/\/+$/, "");
}

/** Pays one prepared sweep by running the stock client against the sweep route. */
export function payForSweep(config, sweep, gateway) {
  const amount = Number(atomicToDecimal(sweep.amount));
  if (!Number.isFinite(amount) || amount <= 0) {
    return Promise.resolve({ code: 2, stdout: "", stderr: "sweep amount is not payable" });
  }
  const usd = (amount * 1.05 + 0.1).toFixed(6);
  const argv = [
    fileURLToPath(new URL("./client.mjs", import.meta.url)),
    "pay",
    "--url",
    `${gateway}/x402/sweep`,
    "--network",
    sweep.network,
    "--header",
    `X-NightPay-Sweep-Id: ${sweep.sweep_id}`,
    "--max-usd",
    usd,
    "--allow-any-asset",
    "--json",
    "--timeout",
    String(Math.max(30_000, config.facilitatorTimeoutMs + 10_000)),
  ];
  return new Promise((resolve) => {
    const child = spawn(process.execPath, argv, { env: process.env, stdio: ["ignore", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => {
      stdout += chunk;
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    child.on("error", (error) => resolve({ code: 1, stdout: "", stderr: String(error?.message || error) }));
    child.on("close", (code) => resolve({ code, stdout: stdout.trim(), stderr: stderr.trim() }));
  });
}

function safeCatalog(config) {
  try {
    return loadActionCatalog(config, process.env);
  } catch (error) {
    if (error instanceof ConfigError) {
      console.error(`[fees] action catalog unavailable (${error.message}); reconciling with default rates`);
      return null;
    }
    throw error;
  }
}

async function main() {
  let args;
  try {
    args = parseArgs(process.argv.slice(2));
  } catch (error) {
    console.error(`[fees] ${error.message}`);
    console.error(usage());
    process.exitCode = 2;
    return;
  }
  if (args.flags.help || !COMMANDS.has(args.command)) {
    if (!args.flags.help) process.exitCode = 2;
    if (args.flags.help) console.log(usage());
    else {
      console.error(`[fees] unknown command: ${args.command}\n\n${usage()}`);
    }
    return;
  }
  const takesPositional = args.command === "sweep-status" || args.command === "reverse";
  if (takesPositional && args.positional.length !== 1) {
    console.error(`[fees] ${args.command} needs exactly one argument\n\n${usage()}`);
    process.exitCode = 2;
    return;
  }
  let config;
  try {
    config = loadConfig();
  } catch (error) {
    console.error(`[fees] configuration error: ${error.message}`);
    process.exitCode = 1;
    return;
  }
  if (!config.operatorToken) {
    console.error("[fees] X402_OPERATOR_TOKEN (or OPERATOR_SECRET_KEY) is required");
    process.exitCode = 1;
    return;
  }
  const { flags, json } = args;
  const emit = (payload) => void console.log(JSON.stringify(payload, null, 2));
  let failed = false;
  const run = async (label, work) => {
    try {
      return await work();
    } catch (error) {
      const status = error instanceof MipActionError ? ` (HTTP ${error.status})` : "";
      console.error(`[fees] ${label} failed${status}: ${String(error?.message || error)}`);
      failed = true;
      return null;
    }
  };

  switch (args.command) {
    case "balance": {
      const data = await run("balance", () =>
        mipOperatorGet(config, "/operator/fees", {
          network: flags.network,
          asset: flags.asset,
          state: flags.state,
          kind: flags.kind,
          verify: flags.verify ? "1" : undefined,
          detail: flags.detail || flags.state || flags.kind ? "1" : undefined,
          limit: flags.limit || "200",
          offset: flags.offset,
        }),
      );
      if (!data) break;
      if (json) {
        emit(data);
        break;
      }
      console.log(`Operator fee: ${data.fee_bps} bps (${(data.fee_bps / 100).toFixed(2)}%)`);
      if (!data.balances.length) console.log("No ledger entries yet.");
      for (const balance of data.balances) {
        console.log(`\n${balance.network} · ${balance.asset}`);
        console.log(`  volume            ${balance.gross_volume}`);
        console.log(`  operator fee      ${balance.fee_total}   (marketplace rate ${balance.marketplace_fee})`);
        console.log(
          `  available to sweep ${balance.available.amount}   accrued ${balance.available.accrued} · consolidated ${balance.available.consolidated}` +
            (balance.available.reserved
              ? ` · reserved by ${balance.prepared_sweeps} prepared sweep(s) ${balance.available.reserved}`
              : ""),
        );
        console.log(`  swept             ${balance.swept}`);
        console.log(`  owed to sellers   ${balance.seller_total}`);
        for (const [kind, amount] of Object.entries(balance.by_kind || {})) {
          console.log(`    ${kind.padEnd(19)} ${amount}`);
        }
      }
      if (data.entries) {
        console.log(`\nEntries (${data.entries_total}):`);
        for (const entry of data.entries) {
          console.log(
            `  ${entry.created_at}  ${entry.state.padEnd(11)} ${entry.kind.padEnd(18)} ${String(entry.fee_amount).padStart(14)}  ${entry.reference_id}`,
          );
        }
      }
      if (data.rollup_drift) {
        console.log(`\nRollup check: ${data.rollup_drift.length === 0 ? "consistent" : "DRIFT DETECTED"}`);
        if (data.rollup_drift.length) failed = true;
      }
      console.log(`\nPending: ~${data.pending.estimated_fee} from ${data.pending.jobs} job(s) awaiting completion`);
      break;
    }
    case "sellers": {
      const data = await run("sellers", () =>
        mipOperatorGet(config, "/operator/fees/sellers", { network: flags.network, asset: flags.asset }),
      );
      if (!data) break;
      if (json) {
        emit(data);
        break;
      }
      console.log(`Owed to sellers: ${data.owed_total}`);
      for (const row of data.sellers) {
        console.log(
          `  ${row.seller_id.padEnd(40)} ${String(row.owed).padStart(14)}  (${row.network} ${row.asset}; paid ${row.paid_total})`,
        );
      }
      break;
    }
    case "reconcile": {
      const result = await run("reconcile", () => reconcileFees(config, safeCatalog(config)));
      if (!result) break;
      if (json) {
        emit(result);
        break;
      }
      console.log(
        `Scanned ${result.scanned.executions} settled action(s) and ${result.scanned.receipts} settled payment(s); booked ${result.booked.length} missing ledger row(s)`,
      );
      for (const failure of result.failures) console.error(`  failed ${failure.reference}: ${failure.error}`);
      if (result.failures.length) failed = true;
      break;
    }
    case "consolidate": {
      const data = await run("consolidate", () =>
        mipOperatorRequest(config, "/operator/fees/consolidate", { network: flags.network, asset: flags.asset }),
      );
      if (!data) break;
      if (json) {
        emit(data);
        break;
      }
      if (!data.batches.length) console.log("Nothing to consolidate.");
      for (const batch of data.batches) {
        const noun = batch.entry_count === 1 ? "entry" : "entries";
        console.log(`Consolidated ${batch.entry_count} ${noun} · ${batch.network} ${batch.asset} · fee ${batch.fee_total}`);
        console.log(`  batch ${batch.batch_id}  digest ${batch.digest.slice(0, 16)}…`);
      }
      break;
    }
    case "sweep-status": {
      const sweepId = args.positional[0];
      if (!sweepId) {
        console.error("[fees] sweep id required");
        process.exitCode = 2;
        break;
      }
      const data = await run("sweep status", () => mipOperatorGet(config, "/operator/fees/sweeps", { sweep_id: sweepId }));
      if (!data) break;
      if (json) {
        emit(data);
        break;
      }
      if (!data.sweeps.length) console.log("Sweep not found.");
      for (const sweep of data.sweeps) {
        console.log(`${sweep.sweep_id}  ${sweep.state}  ${sweep.amount} ${sweep.asset}  tx ${sweep.tx_id || "-"}`);
      }
      break;
    }
    case "reverse": {
      const entryId = args.positional[0];
      if (!entryId || !flags.reason) {
        console.error('[fees] usage: fees reverse <entry_id> --reason "<why>"');
        process.exitCode = 2;
        break;
      }
      const data = await run("reverse", () =>
        mipOperatorRequest(config, "/operator/fees/reverse", { entry_id: entryId, reason: flags.reason }),
      );
      if (!data) break;
      if (json) {
        emit(data);
        break;
      }
      console.log(`Reversed ${data.entry.entry_id} (${data.entry.kind}, ${data.entry.fee_amount})`);
      break;
    }
    case "payout": {
      const payload = {
        network: flags.network,
        asset: flags.asset,
        seller_id: flags.seller,
        amount: flags.amount,
        tx_id: flags.tx,
      };
      if (!payload.network || !payload.asset || !payload.seller_id || !payload.amount) {
        console.error("[fees] --network, --asset, --seller and --amount are required");
        process.exitCode = 2;
        break;
      }
      const data = await run("payout", () => mipOperatorRequest(config, "/operator/fees/payout", payload));
      if (!data) break;
      if (json) {
        emit(data);
        break;
      }
      console.log(`Payout ${data.payout_id}: ${data.amount} to ${data.seller_id}; ${data.owed_after} still owed`);
      break;
    }
    case "sweep": {
      const network = String(flags.network || "");
      const asset = String(flags.asset || "");
      const sweepId = args.positional[0] || "";
      const finishSweep = async (label, payload) => {
        const data = await run(label, () => mipOperatorRequest(config, "/operator/fees/sweep/settle", payload));
        if (!data) return null;
        if (json) {
          emit(data);
          return data;
        }
        const sweep = data.sweep;
        console.log(
          sweep.state === "settled"
            ? `Sweep ${sweep.sweep_id} recorded as moved on-chain: ${sweep.tx_id}`
            : `Sweep ${sweep.sweep_id} released · ${sweep.amount} ${sweep.asset} back in the sweepable balance`,
        );
        return data;
      };
      if (flags.record || flags.release) {
        if (!sweepId || (flags.record && !flags.tx)) {
          console.error("[fees] usage: sweep --record <sweep_id> --tx <hash> | sweep --release <sweep_id>");
          process.exitCode = 2;
          break;
        }
        await finishSweep(
          flags.record ? "sweep record" : "sweep release",
          flags.record
            ? { sweep_id: sweepId, tx_id: flags.tx, state: "settled" }
            : { sweep_id: sweepId, state: "failed", note: "released: never paid" },
        );
        break;
      }
      if (!network || !asset) {
        console.error("[fees] --network and --asset are required (see `fees balance`)");
        process.exitCode = 2;
        break;
      }

      await run("consolidate", () => mipOperatorRequest(config, "/operator/fees/consolidate", { network, asset }));
      if (failed) break;
      // An empty or fully reserved ledger is a normal result for a scheduled
      // sweep, not a failure.
      let idle = null;
      const created = await run("sweep", async () => {
        try {
          return await mipOperatorRequest(config, "/operator/fees/sweep", { network, asset, pay_to: flags.to });
        } catch (error) {
          if (error instanceof MipActionError && error.code === "nothing_to_sweep") {
            idle = {
              nothing_to_sweep: true,
              network,
              asset,
              detail: error.body?.detail || null,
              prepared_sweeps: error.body?.prepared_sweeps || [],
            };
            return idle;
          }
          throw error;
        }
      });
      if (!created) break;
      if (created === idle) {
        if (json) {
          emit(idle);
          break;
        }
        console.log(`Nothing to sweep for ${network} ${asset}: ${idle.detail}.`);
        break;
      }
      const sweep = created.sweep;
      if (!flags.execute) {
        if (json) {
          emit(created);
          break;
        }
        console.log(
          `Sweep ${sweep.sweep_id} prepared · ${sweep.network} ${sweep.asset} · ${sweep.amount} over ${sweep.entry_count} entries`,
        );
        console.log(
          "This balance is reserved for that sweep until it is paid or recorded. Pay it on-chain (`fees sweep … --execute`), record a transfer you made (`fees sweep --record <sweep_id> --tx <hash>`), or give it back (`fees sweep --release <sweep_id>`).",
        );
        break;
      }

      const gateway = gatewayUrl(config, flags);
      const prepared = await run("gateway prepare", async () => {
        const response = await fetch(`${gateway}/x402/sweep/prepare`, {
          method: "POST",
          headers: { "content-type": "application/json", authorization: `Bearer ${config.operatorToken}` },
          body: JSON.stringify({ sweep_id: sweep.sweep_id, network, pay_to: flags.to }),
          signal: AbortSignal.timeout(15_000),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(`${data.error || `HTTP ${response.status}`}${data.detail ? `: ${data.detail}` : ""}`);
        return data;
      });
      if (!prepared) {
        // No payment was attempted, so the reservation must not linger.
        await run("sweep release", () =>
          mipOperatorRequest(config, "/operator/fees/sweep/settle", {
            sweep_id: sweep.sweep_id,
            state: "failed",
            note: "released: payment never started",
          }),
        );
        break;
      }
      if (!process.env.CARDANO_MNEMONIC) {
        console.error("[fees] CARDANO_MNEMONIC is required to sign the sweep from the operator wallet");
        process.exitCode = 1;
        break;
      }
      const paid = await payForSweep(config, sweep, gateway);
      let outcome = null;
      try {
        outcome = JSON.parse(paid.stdout);
      } catch {
        outcome = null;
      }
      const txId = String(outcome?.settle?.transaction || "");
      if (paid.code !== 0 || !outcome?.settle?.success || !txId) {
        console.error(`[fees] sweep payment did not settle${paid.stderr ? `: ${paid.stderr}` : ""}`);
        if (json) emit({ sweep, prepared, payment: outcome, exit: paid.code });
        process.exitCode = 1;
        break;
      }
      // The gateway's after-settle hook marks the sweep; finish it here if that
      // bookkeeping lost the race, then report the ledger's own state.
      let status = await run("sweep status", () =>
        mipOperatorGet(config, "/operator/fees/sweeps", { sweep_id: sweep.sweep_id }),
      );
      if (status && status.sweeps?.[0]?.state !== "settled") {
        status = await run("sweep settle", () =>
          mipOperatorRequest(config, "/operator/fees/sweep/settle", {
            sweep_id: sweep.sweep_id,
            tx_id: txId,
            state: "settled",
          }),
        );
      }
      const finalSweep = status?.sweeps?.[0] || status?.sweep || { sweep_id: sweep.sweep_id, state: "unknown" };
      if (json) {
        emit({ sweep: finalSweep, prepared, payment: outcome });
        break;
      }
      console.log(`Sweep ${finalSweep.sweep_id} ${finalSweep.state} · tx ${finalSweep.tx_id || txId} · ${sweep.amount} ${sweep.asset}`);
      break;
    }
    default:
  }
  if (failed) process.exitCode = 1;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((error) => {
    console.error(`[fees] ${String(error?.message || error)}`);
    process.exitCode = 1;
  });
}
