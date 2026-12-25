import { CARDANO_ADDRESS_REGEX } from "@x402/cardano";
import { mipOperatorGet, mipOperatorRequest } from "./mip-actions.mjs";

/** The paid route an operator wallet calls to move one consolidated sweep on-chain. */
export const SWEEP_PATH = "/x402/sweep";
export const SWEEP_ROUTE = `POST ${SWEEP_PATH}`;
export const SWEEP_PREPARE_PATH = "/x402/sweep/prepare";
const SWEEP_ID = /^fs_[0-9a-f]{32}$/;
const PREPARE_TTL_MS = 15 * 60_000;

export function isSweepPath(method, path) {
  return (
    String(method).toUpperCase() === "POST" &&
    String(path || "").split("?")[0].replace(/\/+$/, "") === SWEEP_PATH
  );
}

export function isSweepPreparePath(method, path) {
  return (
    String(method).toUpperCase() === "POST" &&
    String(path || "").split("?")[0].replace(/\/+$/, "") === SWEEP_PREPARE_PATH
  );
}

function networkSuffix(network) {
  return String(network).split(":")[1]?.toUpperCase().replace(/[^A-Z0-9]/g, "_") || "CARDANO";
}

/**
 * Prepared sweeps held in memory. MIP-003's fee_sweeps row is the record of
 * truth; this only carries the amount and destination the payment middleware
 * needs between the 402 challenge and the paid retry, so a gateway restart
 * just requires calling prepare again.
 */
export function createSweepBook() {
  const prepared = new Map();
  return {
    prepare(sweep) {
      prepared.set(sweep.sweepId, { ...sweep, expiresAt: Date.now() + PREPARE_TTL_MS });
      return sweep.sweepId;
    },
    get(sweepId) {
      const sweep = prepared.get(String(sweepId || ""));
      if (!sweep) return null;
      if (sweep.expiresAt < Date.now()) {
        prepared.delete(sweep.sweepId);
        return null;
      }
      return sweep;
    },
    remove(sweepId) {
      prepared.delete(String(sweepId || ""));
    },
    get size() {
      return prepared.size;
    },
  };
}

function headerFromContext(context, name) {
  try {
    const value = context?.adapter?.getHeader?.(name);
    return typeof value === "string" ? value.trim() : "";
  } catch {
    return "";
  }
}

function sweepFor(context, book, network) {
  const sweepId = headerFromContext(context, "x-nightpay-sweep-id");
  const sweep = book.get(sweepId);
  if (!sweep || sweep.network !== network) {
    // Fail closed: no prepared sweep, no payable requirement.
    throw Object.assign(new Error("no prepared fee sweep for this request"), {
      code: "sweep_not_prepared",
    });
  }
  return sweep;
}

/**
 * Payment options for the sweep route. x402 resolves `payTo` and `price`
 * per request, so the challenge carries exactly the consolidated amount and
 * the treasury address of the sweep named in X-NightPay-Sweep-Id.
 */
export function sweepRouteOptions(config, book) {
  return config.networks.map((network) => ({
    scheme: "exact",
    network: network.id,
    payTo: (context) => sweepFor(context, book, network.id).payTo,
    price: (context) => {
      const sweep = sweepFor(context, book, network.id);
      return { amount: sweep.amount, asset: sweep.asset };
    },
    maxTimeoutSeconds: config.maxTimeoutSeconds,
    extra: {
      confirmationPolicy: { l1Confirmations: network.confirmations },
      nightpay: { kind: "fee_sweep" },
    },
  }));
}

function assertAddress(address, network, label) {
  const value = String(address || "").trim();
  if (!CARDANO_ADDRESS_REGEX.test(value)) {
    throw Object.assign(new Error(`${label} must be a bech32 Cardano address`), { status: 400 });
  }
  if (network === "cardano:mainnet" && !value.startsWith("addr1")) {
    throw Object.assign(new Error(`${label} must be a mainnet addr1… address`), { status: 400 });
  }
  if (network !== "cardano:mainnet" && !value.startsWith("addr_test1")) {
    throw Object.assign(new Error(`${label} must be a testnet addr_test1… address`), { status: 400 });
  }
  return value;
}

/**
 * Registers a MIP fee sweep with the payment layer so the operator's wallet can
 * pay it. The sweep must already exist in MIP in state `prepared`, and the
 * amount, network and asset are re-read from MIP so a typo can never move a
 * different amount than the one the ledger consolidated.
 */
export async function prepareSweep(config, book, body, { fetchImpl = fetch } = {}) {
  const sweepId = String(body?.sweep_id || "").trim();
  if (!SWEEP_ID.test(sweepId)) {
    throw Object.assign(new Error("sweep_id must be an fs_ sweep id"), { status: 400 });
  }
  const network = String(body?.network || "").trim();
  const configNetwork = config.networks.find((item) => item.id === network);
  if (!configNetwork) {
    throw Object.assign(new Error(`network ${network || "(empty)"} is not configured on this gateway`), {
      status: 400,
    });
  }
  const listing = await mipOperatorGet(config, "/operator/fees/sweeps", { sweep_id: sweepId }, { fetchImpl });
  const sweeps = Array.isArray(listing?.sweeps) ? listing.sweeps : [];
  const sweep = sweeps.find((item) => item.sweep_id === sweepId);
  if (!sweep) throw Object.assign(new Error("sweep not found in the fee ledger"), { status: 404 });
  if (sweep.state !== "prepared") {
    throw Object.assign(new Error(`sweep is already ${sweep.state}`), { status: 409 });
  }

  const asset = String(sweep.asset || "").trim();
  const amount = String(sweep.amount || "").trim();
  if (!/^[1-9][0-9]{0,29}$/.test(amount)) {
    throw Object.assign(new Error("sweep amount is not a positive atomic integer"), { status: 409 });
  }
  if (!/^(lovelace|[0-9a-f]{56}\.[0-9a-f]+)$/.test(asset)) {
    throw Object.assign(new Error("sweep asset is not a Cardano asset id"), { status: 409 });
  }
  const suffix = networkSuffix(network);
  const payTo = assertAddress(
    body?.pay_to || config.treasuryByNetwork[network] || "",
    network,
    `X402_TREASURY_ADDRESS_${suffix} (or pay_to)`,
  );
  if (configNetwork.payTo && payTo === configNetwork.payTo) {
    throw Object.assign(
      new Error("treasury equals the payTo wallet; record the sweep with `fees sweep --record` instead"),
      { status: 409 },
    );
  }

  book.prepare({ sweepId, network, asset, amount, payTo });
  return { sweep_id: sweepId, network, asset, amount, pay_to: payTo, entry_count: sweep.entry_count };
}

/** Marks the MIP sweep settled with the on-chain transaction the facilitator returned. */
export async function recordSweepSettlement(config, sweepId, txId, { fetchImpl = fetch } = {}) {
  const result = await mipOperatorRequest(
    config,
    "/operator/fees/sweep/settle",
    { sweep_id: sweepId, tx_id: txId || "", state: "settled" },
    { fetchImpl },
  );
  return result?.sweep || null;
}
