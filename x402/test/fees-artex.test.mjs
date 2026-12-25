import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import http from "node:http";
import { mkdtemp, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { USDM_PREPROD_ASSET } from "@x402/cardano";
import { createApp } from "../src/app.mjs";
import { ConfigError, loadConfig, publicConfig } from "../src/config.mjs";
import { feeAccrualFor, reconcileFees } from "../src/fees.mjs";
import { buildProviderRequest } from "../src/action-request.mjs";
import { loadActionCatalog, parseTargetScope, renderBoardHtml, targetAllowed } from "../src/actions.mjs";

const PAY_TO = "addr_test1vz9d7ydn7r0m6jv8h0n7x5zq3m4y6k2w8s9p0c1d2e3f4g5h6j7k8l9m0n";
const TREASURY = `${PAY_TO.slice(0, -6)}trea50`;
const SWEEP_ID = `fs_${"a".repeat(32)}`;

function sha256(value) {
  return createHash("sha256").update(value).digest("hex");
}

function mockFacilitator() {
  const calls = { verify: 0, settle: 0, settled: [] };
  return {
    calls,
    async getSupported() {
      return {
        kinds: [{
          x402Version: 2,
          scheme: "exact",
          network: "cardano:preprod",
          extra: {
            assetTransferMethods: ["default", "masumi"],
            l1Confirmations: { minimum: 0, maximum: 20 },
            areFeesSponsored: false,
          },
        }],
        extensions: [],
        signers: {},
      };
    },
    async verify() {
      calls.verify += 1;
      return { isValid: true, payer: "addr_test1payer" };
    },
    async settle(_payload, requirements) {
      calls.settle += 1;
      calls.settled.push(requirements);
      return {
        success: true,
        payer: "addr_test1payer",
        transaction: "tx_123",
        network: requirements.network,
        extra: { status: "confirmed", confirmations: 1 },
      };
    },
  };
}

/** MIP-003 stub covering governance, the fee ledger and the claim endpoints. */
async function startMipStub() {
  const calls = [];
  const sweeps = new Map();
  const claims = new Set();
  const executions = [];
  const receipts = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      let body = {};
      try {
        body = raw ? JSON.parse(raw) : {};
      } catch {
        body = { raw };
      }
      const url = new URL(req.url, "http://localhost");
      const send = (status, payload) => {
        res.writeHead(status, { "content-type": "application/json" });
        res.end(JSON.stringify(payload));
      };
      calls.push({ path: url.pathname, query: Object.fromEntries(url.searchParams), method: req.method, body, authorization: req.headers.authorization });
      switch (url.pathname) {
        case "/operator/actions/preflight":
          return send(200, { allowed: true, agent_id: body.agent_id || null });
        case "/operator/actions/reserve":
          if (claims.has(body.signature_digest)) return send(409, { error: "duplicate_payment" });
          claims.add(body.signature_digest);
          return send(200, { execution_id: body.execution_id, status: "authorized" });
        case "/operator/actions/execution":
          executions.push(body);
          return send(200, { execution_id: body.execution_id, status: body.status });
        case "/operator/x402/reserve":
          if (claims.has(body.signature_digest)) return send(409, { error: "duplicate_payment" });
          claims.add(body.signature_digest);
          receipts.push({ ...body, status: "settled" });
          return send(200, { reserved: true });
        case "/operator/x402/finalize":
        case "/operator/x402/release":
        case "/operator/x402/bind":
          return send(200, { ok: true });
        case "/operator/fees/accrue": {
          const fee = (Number(body.gross_amount) * Number(body.fee_bps ?? 10000)) / 10000;
          return send(200, {
            created: true,
            entry: {
              ...body,
              entry_id: `fe_${calls.length}`,
              fee_amount: fee,
              seller_amount: Number(body.gross_amount) - fee,
              state: "accrued",
            },
          });
        }
        case "/operator/fees/sweep/settle":
          return send(200, { sweep: { ...sweeps.get(body.sweep_id), state: body.state, tx_id: body.tx_id } });
        case "/operator/fees/sweeps": {
          const sweep = sweeps.get(url.searchParams.get("sweep_id") || "");
          return send(200, { sweeps: sweep ? [sweep] : [], count: sweep ? 1 : 0 });
        }
        case "/agents":
          return send(200, { agents: [] });
        case "/start_job":
          return send(200, { job_id: "job_test", status: "running" });
        default:
          return send(404, { error: "not found" });
      }
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    calls,
    sweeps,
    executions,
    receipts,
    byPath: (pathname) => calls.filter((call) => call.path === pathname),
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

async function startProvider() {
  const calls = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      calls.push({ url: req.url, method: req.method, headers: req.headers, body: raw ? JSON.parse(raw) : undefined });
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ ok: true, echo: { method: req.method, url: req.url } }));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return { url: `http://127.0.0.1:${server.address().port}`, calls, close: () => new Promise((resolve) => server.close(resolve)) };
}

function artexCatalog(termsFile) {
  const base = { provider: "artex", networks: ["cardano:preprod"], terms_file: termsFile, terms_version: "test-1" };
  return {
    version: 1,
    providers: { artex: { base_url_env: "ARTEX_BASE_URL", auth: { type: "bearer", token_env: "ARTEX_API_KEY" }, timeout_ms: 10000 } },
    actions: [
      {
        ...base,
        id: "artex.report",
        title: "ARTEX — engagement report",
        description: "Read-only report of an engagement the operator already ran.",
        method: "GET",
        path: "/api/report",
        params: { task_id: { in: "query", name: "task", type: "integer", min: 1 } },
        price: { amount: "5000" },
      },
      {
        ...base,
        id: "artex.coverage",
        title: "ARTEX — task coverage",
        description: "Read-only asset coverage for one of the operator's tasks.",
        method: "GET",
        path: "/api/tasks/{task_id}/coverage",
        params: { task_id: { in: "path", type: "integer", min: 1 } },
        price: { amount: "5000" },
      },
      {
        ...base,
        id: "artex.tasks.create",
        title: "ARTEX — lab engagement",
        description: "Start an engagement against the operator's authorized lab scope.",
        method: "POST",
        path: "/api/tasks",
        enable_env: "ARTEX_ALLOW_TASK_CREATE",
        requires_agent_id: true,
        ban_policy: "forfeit_and_ban",
        body_fields: {
          name: { type: "string", max_length: 80 },
          goal: { type: "string", min: 1, max_length: 1000, required: true },
          task_mode: { type: "enum", values: ["goal", "coverage"] },
          coverage_profile: { type: "enum", values: ["web_api", "auth_access", "recon_surface"] },
        },
        target_scope: { allow_env: "ARTEX_ALLOWED_TARGETS", map_to: ["description"], label: "Operator lab" },
        seller: { id: "artex-lab", share_bps: 9800 },
        price: { amount: "500000" },
      },
    ],
  };
}

async function startArtexGateway({ provider, mip, env = {}, treasury = TREASURY, facilitator = mockFacilitator() } = {}) {
  const temp = await mkdtemp(path.join(os.tmpdir(), "nightpay-fees-"));
  const termsFile = path.join(temp, "terms.md");
  await writeFile(termsFile, "# ARTEX actions\n\nAuthorized scope only.\n", "utf8");
  const config = loadConfig({
    X402_ENABLED: "1",
    X402_NETWORKS: "cardano:preprod",
    X402_PAY_TO_PREPROD: PAY_TO,
    X402_TREASURY_ADDRESS_PREPROD: treasury,
    X402_OPERATOR_TOKEN: "operator-secret",
    X402_UPSTREAM_URL: mip.url,
    X402_ACTIONS_ENABLED: "1",
    X402_ACTIONS_JSON: JSON.stringify(artexCatalog(termsFile)),
    NIGHTPAY_DATA_DIR: temp,
  });
  const { app, actions } = await createApp(config, {
    facilitatorClient: facilitator,
    env: { ARTEX_BASE_URL: provider.url, ARTEX_API_KEY: "artex-secret", ...env },
    receipts: undefined,
  });
  const server = http.createServer({ maxHeaderSize: config.maxHeaderSize }, app);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return {
    base: `http://127.0.0.1:${server.address().port}`,
    config,
    actions,
    facilitator,
    termsHash: (id) => actions.byId.get(id).termsHash,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

function decode(header) {
  return JSON.parse(Buffer.from(header, "base64").toString("utf8"));
}

// Each payment signs a fresh nonce; reusing one is a replay and must be refused.
let nonces = 0;
function paymentFor(accept, resourceUrl) {
  nonces += 1;
  return {
    x402Version: 2,
    scheme: "exact",
    network: accept.network,
    resource: { url: resourceUrl },
    accepted: accept,
    payload: { transaction: "AAAA", nonce: `bb#${nonces}` },
  };
}

async function challenge(base, pathname, body, headers = {}) {
  const response = await fetch(`${base}${pathname}`, {
    method: "POST",
    headers: { "content-type": "application/json", ...headers },
    body: JSON.stringify(body),
  });
  return { response, required: response.status === 402 ? decode(response.headers.get("PAYMENT-REQUIRED")) : null };
}

async function paidAction(gateway, id, body, extraHeaders = {}) {
  const pathname = `/actions/${id}/execute`;
  const { response: unpaid, required } = await challenge(gateway.base, pathname, body);
  if (unpaid.status !== 402) return { status: unpaid.status, payload: await unpaid.json(), unpaid: true };
  const signature = Buffer.from(JSON.stringify(paymentFor(required.accepts[0], `http://127.0.0.1${pathname}`))).toString("base64");
  const response = await fetch(`${gateway.base}${pathname}`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "PAYMENT-SIGNATURE": signature,
      "X-NightPay-Terms-Accept": gateway.termsHash(id),
      "X-NightPay-Agent-Id": "researcher.01",
      "X-Agent-Token": "researcher-token",
      ...extraHeaders,
    },
    body: JSON.stringify(body),
  });
  return { status: response.status, payload: await response.json(), signature };
}

async function waitFor(condition, timeoutMs = 3000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (condition()) return true;
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  return condition();
}

// ─── ARTEX adapter ───────────────────────────────────────────────────────────

test("ARTEX read-only requests are proxied with validated params and never forward client extras", async () => {
  const provider = await startProvider();
  const mip = await startMipStub();
  const gateway = await startArtexGateway({ provider, mip });
  try {
    const catalog = await (await fetch(`${gateway.base}/actions`)).json();
    const ids = catalog.actions.map((action) => action.id).sort();
    // Task creation stays unlisted until the operator opts in.
    assert.deepEqual(ids, ["artex.coverage", "artex.report"]);
    assert.deepEqual(catalog.actions.find((a) => a.id === "artex.report").inputs.params, {
      task_id: { type: "integer", required: true, in: "query", min: 1, max: Number.MAX_SAFE_INTEGER },
    });
    const disabled = await fetch(`${gateway.base}/actions/artex.tasks.create/execute`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ goal: "x", target: "lab.example.test" }),
    });
    assert.equal(disabled.status, 404);
    assert.equal(provider.calls.length, 0);

    // Query parameter: task_id -> ?task=
    const report = await paidAction(gateway, "artex.report", { task_id: 7, ignored: "dropped" });
    assert.equal(report.status, 200, JSON.stringify(report.payload));
    assert.equal(provider.calls.length, 1);
    assert.equal(provider.calls[0].method, "GET");
    assert.equal(provider.calls[0].url, "/api/report?task=7");
    assert.equal(provider.calls[0].headers.authorization, "Bearer artex-secret");
    assert.equal(provider.calls[0].body, undefined);

    // Path parameter, encoded into the provider's own path shape.
    const coverage = await paidAction(gateway, "artex.coverage", { task_id: 42 });
    assert.equal(coverage.status, 200);
    assert.equal(provider.calls[1].url, "/api/tasks/42/coverage");

    // Every settled action is booked once in the ledger, keyed by its execution.
    assert.ok(await waitFor(() => mip.byPath("/operator/fees/accrue").length === 2));
    const accruals = mip.byPath("/operator/fees/accrue").map((call) => call.body);
    assert.equal(accruals[0].kind, "x402_action");
    assert.equal(accruals[0].gross_amount, "5000");
    assert.equal(accruals[0].network, "cardano:preprod");
    assert.equal(accruals[0].asset, USDM_PREPROD_ASSET);
    assert.equal(accruals[0].meta.action_id, "artex.report");
    assert.equal(accruals[0].fee_bps, undefined); // first-party: operator keeps all
    const executionIds = mip.executions.map((execution) => execution.execution_id);
    assert.ok(executionIds.includes(accruals[0].reference_id));
    assert.ok(mip.byPath("/operator/fees/accrue").every((call) => call.authorization === "Bearer operator-secret"));
  } finally {
    await gateway.close();
    await provider.close();
    await mip.close();
  }
});

test("invalid or traversal-shaped params are refused before any payment challenge", async () => {
  const provider = await startProvider();
  const mip = await startMipStub();
  const gateway = await startArtexGateway({ provider, mip });
  try {
    const bad = [
      ["artex.coverage", {}, "missing_param"],
      ["artex.coverage", { task_id: 0 }, "invalid_param"],
      ["artex.coverage", { task_id: "42/../admin" }, "invalid_param"],
      ["artex.coverage", { task_id: "42%2F..%2Fetc" }, "invalid_param"],
      ["artex.coverage", { task_id: "1 OR 1=1" }, "invalid_param"],
      ["artex.coverage", { task_id: 1.5 }, "invalid_param"],
      ["artex.report", { task_id: -3 }, "invalid_param"],
    ];
    for (const [id, body, code] of bad) {
      const { response } = await challenge(gateway.base, `/actions/${id}/execute`, body);
      assert.equal(response.status, 400, `${id} ${JSON.stringify(body)}`);
      const payload = await response.json();
      assert.equal(payload.error, code);
      assert.equal(response.headers.get("PAYMENT-REQUIRED"), null);
    }
    assert.equal(provider.calls.length, 0);
    assert.equal(gateway.facilitator.calls.verify, 0);
  } finally {
    await gateway.close();
    await provider.close();
    await mip.close();
  }
});

test("ARTEX task creation is opt-in, identity-gated and fenced to the operator's authorized scope", async () => {
  const provider = await startProvider();
  const mip = await startMipStub();
  const gateway = await startArtexGateway({
    provider,
    mip,
    env: { ARTEX_ALLOW_TASK_CREATE: "1", ARTEX_ALLOWED_TARGETS: "Lab.Example.TEST., 10.20.0.0/16" },
  });
  try {
    const catalog = await (await fetch(`${gateway.base}/actions`)).json();
    const create = catalog.actions.find((action) => action.id === "artex.tasks.create");
    assert.ok(create, "listed once the operator opts in");
    assert.equal(create.scope.authorized_target_count, 2);
    assert.equal(create.scope.label, "Operator lab");
    assert.equal(create.operator_fee_bps, 200);
    assert.equal(create.seller_id, "artex-lab");
    assert.equal(create.requires_agent_id, true);
    assert.equal(JSON.stringify(catalog).includes("10.20.0.0"), false); // the list stays private

    // Out of scope: refused before a 402, so no payment is ever requested.
    for (const target of ["victim.example.com", "10.21.0.5", "8.8.8.8", "lab.example.test.evil.com", "11.0.0.1", "lab.example.test.evil.com."]) {
      const { response } = await challenge(gateway.base, "/actions/artex.tasks.create/execute", { goal: "map the lab", target });
      assert.equal(response.status, 403, JSON.stringify(target));
      assert.equal((await response.json()).error, "target_out_of_scope");
      assert.equal(response.headers.get("PAYMENT-REQUIRED"), null);
    }
    // Malformed or missing targets are bad requests, not scope violations.
    for (const [target, code] of [["", "target_required"], ["10.20.0.5/32", "target_invalid"], ["https://10.20.0.5/x", "target_invalid"], ["10.20.0.5/../admin", "target_invalid"]]) {
      const { response } = await challenge(gateway.base, "/actions/artex.tasks.create/execute", { goal: "map the lab", target });
      assert.equal(response.status, 400, JSON.stringify(target));
      assert.equal((await response.json()).error, code);
      assert.equal(response.headers.get("PAYMENT-REQUIRED"), null);
    }
    const missingGoal = await challenge(gateway.base, "/actions/artex.tasks.create/execute", { target: "lab.example.test" });
    assert.equal(missingGoal.response.status, 400);
    assert.equal(provider.calls.length, 0);
    assert.equal(gateway.facilitator.calls.verify, 0);

    // In scope by exact host (case and trailing dot normalized) and by CIDR.
    const first = await paidAction(gateway, "artex.tasks.create", {
      goal: "Map the lab web tier",
      target: "LAB.example.test.",
      task_mode: "coverage",
      coverage_profile: "recon_surface",
      name: "nightpay research",
      // None of these reach the provider.
      target_url: "https://victim.example.com",
      description: "anything else",
      authorization: "Bearer client-secret",
      extra: { nested: true },
    });
    assert.equal(first.status, 200, JSON.stringify(first.payload));
    assert.deepEqual(provider.calls[0].body, {
      goal: "Map the lab web tier",
      task_mode: "coverage",
      coverage_profile: "recon_surface",
      name: "nightpay research",
      description: "lab.example.test",
    });
    assert.equal(provider.calls[0].url, "/api/tasks");
    assert.equal(provider.calls[0].method, "POST");
    assert.equal(provider.calls[0].headers.authorization, "Bearer artex-secret");

    const second = await paidAction(gateway, "artex.tasks.create", { goal: "Check the range", target: "10.20.7.9" });
    assert.equal(second.status, 200);
    assert.equal(provider.calls[1].body.description, "10.20.7.9");
    assert.equal(provider.calls[1].body.task_mode, undefined);

    // Third-party provider: the marketplace books 2% and owes the provider 98%.
    assert.ok(await waitFor(() => mip.byPath("/operator/fees/accrue").length === 2));
    for (const accrual of mip.byPath("/operator/fees/accrue").map((call) => call.body)) {
      assert.equal(accrual.kind, "x402_action");
      assert.equal(accrual.fee_bps, 200);
      assert.equal(accrual.seller_id, "artex-lab");
      assert.equal(accrual.gross_amount, "500000");
    }
  } finally {
    await gateway.close();
    await provider.close();
    await mip.close();
  }
});

test("scope and template declarations are validated when the catalog loads", () => {
  const config = loadConfig({
    X402_ENABLED: "1",
    X402_NETWORKS: "cardano:preprod",
    X402_PAY_TO_PREPROD: PAY_TO,
    X402_OPERATOR_TOKEN: "operator-secret",
    X402_ACTIONS_ENABLED: "1",
  });
  const withAction = (action, env = {}) =>
    loadActionCatalog(
      { ...config, actionsJson: JSON.stringify({ version: 1, providers: { artex: { base_url_env: "ARTEX_BASE_URL" } }, actions: [action] }) },
      { ARTEX_BASE_URL: "http://127.0.0.1:9", ARTEX_ALLOW_TASK_CREATE: "1", ...env },
    );
  // Any existing file works as a terms file for these declaration checks.
  const term = { provider: "artex", price: { amount: "1" }, networks: ["cardano:preprod"], terms_file: fileURLToPath(import.meta.url) };
  assert.throws(() => withAction({ ...term, id: "a.scope", path: "/x", method: "POST", target_scope: { allow_env: "ARTEX_ALLOWED_TARGETS", map_to: ["description"] } }), /requires body_fields/);
  assert.throws(
    () =>
      withAction(
        { ...term, id: "a.scope", path: "/x", method: "POST", body_fields: { goal: {} }, target_scope: { allow_env: "ARTEX_ALLOWED_TARGETS", map_to: ["description"] } },
      ),
    /at least one authorized target/,
  );
  assert.throws(() => withAction({ ...term, id: "a.cidr", path: "/x", method: "POST", body_fields: { goal: {} }, target_scope: { allow_env: "ARTEX_ALLOWED_TARGETS", map_to: ["description"] } }, { ARTEX_ALLOWED_TARGETS: "10.0.0.0/99" }), /invalid CIDR/);
  assert.throws(() => withAction({ ...term, id: "a.ph", path: "/x/{id}", method: "GET" }), /placeholder/);
  assert.throws(() => withAction({ ...term, id: "a.unused", path: "/x", method: "GET", params: { id: { in: "path", type: "integer" } } }), /not used/);
  assert.throws(() => withAction({ ...term, id: "a.get", path: "/x", method: "GET", body_fields: { goal: {} } }), /requires method POST/);
  assert.throws(() => withAction({ ...term, id: "a.share", path: "/x", seller: { id: "s", share_bps: 10000 } }), /share_bps/);

  const scope = parseTargetScope("host.example, 10.0.0.0/8, 2001:db8::/32");
  assert.equal(targetAllowed("HOST.example.", scope), true);
  assert.equal(targetAllowed("10.9.9.9", scope), true);
  assert.equal(targetAllowed("11.0.0.1", scope), false);
  assert.equal(targetAllowed("2001:db8::1", scope), true);
  assert.equal(targetAllowed("2001:db9::1", scope), false);
  assert.equal(targetAllowed("http://host.example/x", scope), false);
  assert.equal(targetAllowed("host.example/../admin", scope), false);
});

test("the request builder composes provider calls only from declared inputs", () => {
  const termsFile = fileURLToPath(import.meta.url);
  const config = loadConfig({
    X402_ENABLED: "1",
    X402_NETWORKS: "cardano:preprod",
    X402_PAY_TO_PREPROD: PAY_TO,
    X402_OPERATOR_TOKEN: "operator-secret",
    X402_ACTIONS_ENABLED: "1",
    X402_ACTIONS_JSON: JSON.stringify(artexCatalog(termsFile)),
  });
  const catalog = loadActionCatalog(config, {
    ARTEX_BASE_URL: "http://127.0.0.1:9",
    ARTEX_API_KEY: "artex-secret",
    ARTEX_ALLOW_TASK_CREATE: "1",
    ARTEX_ALLOWED_TARGETS: "lab.example.test",
  });
  const report = catalog.byId.get("artex.report");
  const built = buildProviderRequest(report, { task_id: 5, injected: "x" });
  assert.equal(built.url.href, "http://127.0.0.1:9/api/report?task=5");
  assert.equal(buildProviderRequest(catalog.byId.get("artex.coverage"), { task_id: "9" }).url.pathname, "/api/tasks/9/coverage");
  // Declared string params carry a control-character and length floor.
  assert.throws(() => buildProviderRequest(report, { task_id: "1e3" }));
});

// ─── Fee accrual on the API rail ─────────────────────────────────────────────

test("a settled API payment is booked as operator revenue; escrow locks are not", async () => {
  const mip = await startMipStub();
  const facilitator = mockFacilitator();
  const temp = await mkdtemp(path.join(os.tmpdir(), "nightpay-api-"));
  const config = loadConfig({
    X402_ENABLED: "1",
    X402_NETWORKS: "cardano:preprod",
    X402_PAY_TO_PREPROD: PAY_TO,
    X402_OPERATOR_TOKEN: "operator-secret",
    X402_UPSTREAM_URL: mip.url,
    NIGHTPAY_DATA_DIR: temp,
  });
  const { app } = await createApp(config, { facilitatorClient: facilitator });
  const server = http.createServer({ maxHeaderSize: config.maxHeaderBytes }, app);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    const first = await fetch(`${base}/start_job`, { method: "POST", headers: { "content-type": "application/json" }, body: "{}" });
    assert.equal(first.status, 402);
    const required = decode(first.headers.get("PAYMENT-REQUIRED"));
    const signature = Buffer.from(JSON.stringify(paymentFor(required.accepts[0], "http://127.0.0.1/start_job"))).toString("base64");
    const paid = await fetch(`${base}/start_job`, {
      method: "POST",
      headers: { "content-type": "application/json", "PAYMENT-SIGNATURE": signature },
      body: "{}",
    });
    assert.equal(paid.status, 200);
    assert.ok(await waitFor(() => mip.byPath("/operator/fees/accrue").length === 1));
    const accrual = mip.byPath("/operator/fees/accrue")[0].body;
    assert.equal(accrual.kind, "x402_api_fee");
    assert.equal(accrual.reference_id, `sig:${sha256(signature)}`);
    assert.equal(accrual.gross_amount, "10000");
    assert.equal(accrual.network, "cardano:preprod");
    assert.equal(accrual.asset, USDM_PREPROD_ASSET);
    assert.equal(accrual.meta.route, "/start_job");
    assert.equal(accrual.meta.job_id, "job_test");
    assert.equal(accrual.fee_bps, undefined); // MIP applies the API rate

    // Escrowed job value is not revenue: nothing is booked at lock time.
    assert.equal(feeAccrualFor({}, { transfer_method: "masumi", method: "POST", route: "/start_job/escrow" }, catalogDisabled), null);
    assert.equal(feeAccrualFor({}, { method: "POST", route: "/x402/sweep" }, catalogDisabled), null);
  } finally {
    await new Promise((resolve) => server.close(resolve));
    await mip.close();
  }
});

const catalogDisabled = { enabled: false, byId: new Map(), actions: [] };

test("reconcile rebuilds missing ledger rows from settled executions and claims", async () => {
  const mip = await startMipStub();
  const config = loadConfig({
    X402_OPERATOR_TOKEN: "operator-secret",
    X402_UPSTREAM_URL: mip.url,
  });
  // The stub answers every list with its default job payload, so drive the
  // function through its own fetch shim instead of more HTTP plumbing.
  const seen = [];
  const fetchImpl = async (target, init) => {
    const url = new URL(target);
    const body = init?.body ? JSON.parse(init.body) : {};
    seen.push({ path: url.pathname, query: Object.fromEntries(url.searchParams), body });
    let payload = { created: true, entry: { entry_id: "fe_x" } };
    if (url.pathname === "/operator/actions/executions") {
      payload = { executions: [{ execution_id: "e1", action_id: "artex.tasks.create", network: "cardano:preprod", asset: USDM_PREPROD_ASSET, amount: "500000", tx_id: "t1" }], count: 1 };
    } else if (url.pathname === "/operator/x402/receipts") {
      payload = {
        receipts: [
          { signature_digest: "d1", route: "/start_job", network: "cardano:preprod", asset: USDM_PREPROD_ASSET, amount: "10000", tx_id: "t2" },
          { signature_digest: "d2", route: "/start_job/escrow", network: "cardano:preprod", asset: USDM_PREPROD_ASSET, amount: "9000000" },
        ],
        count: 2,
      };
    }
    return new Response(JSON.stringify(payload), { status: 200, headers: { "content-type": "application/json" } });
  };
  const catalog = { byId: new Map([["artex.tasks.create", { seller: { id: "artex-lab", feeBps: 200 } }]]) };
  const result = await reconcileFees(config, catalog, { fetchImpl });
  assert.deepEqual(result.booked, ["fe_x", "fe_x"]);
  assert.deepEqual(result.failures, []);
  const accruals = seen.filter((call) => call.path === "/operator/fees/accrue").map((call) => call.body);
  assert.equal(accruals.length, 2);
  assert.equal(accruals[0].kind, "x402_action");
  assert.equal(accruals[0].fee_bps, 200);
  assert.equal(accruals[0].seller_id, "artex-lab");
  assert.equal(accruals[1].kind, "x402_api_fee");
  assert.equal(accruals[1].reference_id, "sig:d1"); // the escrow lock is skipped
  assert.ok(seen.some((call) => call.path === "/operator/actions/executions" && call.query.status === "settled" && call.query.offset === "0"));
  await mip.close();
});

// ─── Sweeps ──────────────────────────────────────────────────────────────────

function preparedSweep(overrides = {}) {
  return {
    sweep_id: SWEEP_ID,
    state: "prepared",
    network: "cardano:preprod",
    asset: USDM_PREPROD_ASSET,
    amount: "123000",
    entry_count: 3,
    ...overrides,
  };
}

test("a consolidated sweep is paid through the ordinary verify/settle path and booked in the ledger", async () => {
  const provider = await startProvider();
  const mip = await startMipStub();
  mip.sweeps.set(SWEEP_ID, preparedSweep());
  const gateway = await startArtexGateway({ provider, mip });
  const sweepHeaders = { "X-NightPay-Sweep-Id": SWEEP_ID };
  try {
    // The sweep route is inert until the operator prepares it.
    const inert = await fetch(`${gateway.base}/x402/sweep`, { method: "POST", headers: { "content-type": "application/json" } });
    assert.equal(inert.status, 404);
    assert.equal((await inert.json()).error, "sweep_not_prepared");

    // Defaults to the local operator calling with its own bearer.
    const prepare = (headers = {}, body = { sweep_id: SWEEP_ID, network: "cardano:preprod" }) =>
      fetch(`${gateway.base}/x402/sweep/prepare`, {
        method: "POST",
        headers: { "content-type": "application/json", authorization: "Bearer operator-secret", ...headers },
        body: JSON.stringify(body),
      });
    assert.equal((await prepare({ authorization: "" })).status, 403); // operator bearer required
    assert.equal((await prepare({ authorization: "Bearer wrong" })).status, 403);
    // A proxied request is never treated as the local operator.
    assert.equal((await prepare({ authorization: "Bearer operator-secret", "x-forwarded-for": "203.0.113.5" })).status, 403);
    assert.equal((await prepare({ authorization: "Bearer operator-secret" }, { sweep_id: "fs_" + "0".repeat(32), network: "cardano:preprod" })).status, 404);
    assert.equal((await prepare({ authorization: "Bearer operator-secret" }, { sweep_id: "not-an-id", network: "cardano:preprod" })).status, 400);
    assert.equal((await prepare({ authorization: "Bearer operator-secret" }, { sweep_id: SWEEP_ID, network: "cardano:mainnet" })).status, 400);

    const ready = await prepare();
    assert.equal(ready.status, 200);
    assert.deepEqual(await ready.json(), {
      sweep_id: SWEEP_ID,
      network: "cardano:preprod",
      asset: USDM_PREPROD_ASSET,
      amount: "123000",
      pay_to: TREASURY,
      entry_count: 3,
    });

    // The challenge carries exactly the consolidated amount and the treasury.
    const unpaid = await fetch(`${gateway.base}/x402/sweep`, { method: "POST", headers: sweepHeaders });
    assert.equal(unpaid.status, 402);
    const required = decode(unpaid.headers.get("PAYMENT-REQUIRED"));
    assert.equal(required.accepts.length, 1);
    assert.equal(required.accepts[0].amount, "123000");
    assert.equal(required.accepts[0].asset, USDM_PREPROD_ASSET);
    assert.equal(required.accepts[0].payTo, TREASURY);
    assert.equal(required.accepts[0].extra.nightpay.kind, "fee_sweep");

    // The operator token never waives the payment.
    const bypass = await fetch(`${gateway.base}/x402/sweep`, { method: "POST", headers: { ...sweepHeaders, authorization: "Bearer operator-secret" } });
    assert.equal(bypass.status, 402);
    assert.equal(bypass.headers.get("x-nightpay-x402-bypass"), null);

    const signature = Buffer.from(JSON.stringify(paymentFor(required.accepts[0], `http://127.0.0.1/x402/sweep`))).toString("base64");
    const paid = await fetch(`${gateway.base}/x402/sweep`, { method: "POST", headers: { ...sweepHeaders, "PAYMENT-SIGNATURE": signature } });
    assert.equal(paid.status, 200);
    assert.deepEqual(await paid.json(), { ok: true, sweep_id: SWEEP_ID, state: "submitted" });

    assert.equal(gateway.facilitator.calls.settle, 1);
    assert.equal(gateway.facilitator.calls.settled[0].payTo, TREASURY);
    assert.equal(gateway.facilitator.calls.settled[0].amount, "123000");
    assert.ok(await waitFor(() => mip.byPath("/operator/fees/sweep/settle").length === 1));
    assert.deepEqual(mip.byPath("/operator/fees/sweep/settle")[0].body, { sweep_id: SWEEP_ID, tx_id: "tx_123", state: "settled" });

    // The operator moving its own money is neither revenue nor a client claim.
    assert.equal(mip.byPath("/operator/fees/accrue").length, 0);
    assert.equal(mip.byPath("/operator/x402/reserve").some((call) => call.body.route === "/x402/sweep"), false);
    assert.equal(provider.calls.length, 0);

    // Settled sweeps leave the book: the same request is inert again.
    const spent = await fetch(`${gateway.base}/x402/sweep`, { method: "POST", headers: sweepHeaders });
    assert.equal(spent.status, 404);
  } finally {
    await gateway.close();
    await provider.close();
    await mip.close();
  }
});

test("prepare refuses sweeps that are no longer open and treasury misconfigurations fail closed", async () => {
  const provider = await startProvider();
  const mip = await startMipStub();
  mip.sweeps.set(SWEEP_ID, preparedSweep({ state: "settled" }));
  const gateway = await startArtexGateway({ provider, mip });
  try {
    const response = await fetch(`${gateway.base}/x402/sweep/prepare`, {
      method: "POST",
      headers: { "content-type": "application/json", authorization: "Bearer operator-secret" },
      body: JSON.stringify({ sweep_id: SWEEP_ID, network: "cardano:preprod" }),
    });
    assert.equal(response.status, 409);
    assert.match((await response.json()).detail, /already settled/);
    const badAmount = await fetch(`${gateway.base}/x402/sweep/prepare`, {
      method: "POST",
      headers: { "content-type": "application/json", authorization: "Bearer operator-secret" },
      body: JSON.stringify({ sweep_id: SWEEP_ID, network: "cardano:preprod", pay_to: "not-an-address" }),
    });
    assert.equal(badAmount.status, 409);
  } finally {
    await gateway.close();
    await provider.close();
    await mip.close();
  }

  const base = {
    X402_ENABLED: "1",
    X402_NETWORKS: "cardano:preprod",
    X402_PAY_TO_PREPROD: PAY_TO,
    X402_OPERATOR_TOKEN: "operator-secret",
  };
  assert.throws(() => loadConfig({ ...base, X402_TREASURY_ADDRESS_PREPROD: PAY_TO }), /equals X402_PAY_TO/);
  assert.throws(() => loadConfig({ ...base, X402_TREASURY_ADDRESS_PREPROD: "addr_test1O0Il" }), /bech32/);
  assert.throws(
    () => loadConfig({ ...base, X402_NETWORKS: "cardano:mainnet", X402_PAY_TO_MAINNET: `${PAY_TO}`.replace("addr_test1", "addr1"), X402_TREASURY_ADDRESS_MAINNET: TREASURY }),
    /mainnet addr1/,
  );
  const configured = loadConfig({ ...base, X402_TREASURY_ADDRESS_PREPROD: TREASURY });
  assert.deepEqual(publicConfig(configured).fee_sweeps, { networks: ["cardano:preprod"] });
  assert.equal(JSON.stringify(publicConfig(configured)).includes(TREASURY.slice(12)), false);
  assert.deepEqual(loadConfig(base).treasuryByNetwork, {});
});

// ─── Shipped example ─────────────────────────────────────────────────────────

test("the shipped ARTEX example catalog loads and the board explains inputs, scope and fee", async () => {
  const exampleFile = fileURLToPath(new URL("../actions.example.json", import.meta.url));
  const base = {
    X402_ENABLED: "1",
    X402_NETWORKS: "cardano:preprod",
    X402_PAY_TO_PREPROD: PAY_TO,
    X402_OPERATOR_TOKEN: "operator-secret",
    X402_ACTIONS_ENABLED: "1",
    X402_ACTIONS_FILE: exampleFile,
    NIGHTPAY_DATA_DIR: os.tmpdir(),
  };
  const config = loadConfig(base);
  const providerEnv = { ARTEX_BASE_URL: "http://127.0.0.1:8787", ARTEX_API_KEY: "artex-secret" };

  // Read-only by default: starting engagements is not even listed.
  const readOnly = loadActionCatalog(config, providerEnv);
  assert.deepEqual(
    readOnly.actions.map((action) => action.id),
    ["artex.health", "artex.report", "artex.findings", "artex.coverage", "artex.egress"],
  );
  assert.equal(readOnly.actions.every((action) => action.method === "GET"), true);

  // Opting in without declaring an authorized scope is a configuration error.
  assert.throws(() => loadActionCatalog(config, { ...providerEnv, ARTEX_ALLOW_TASK_CREATE: "1" }), ConfigError);
  assert.throws(
    () => loadActionCatalog(config, { ...providerEnv, ARTEX_ALLOW_TASK_CREATE: "1", ARTEX_ALLOWED_TARGETS: "10.20.0.0/64" }),
    ConfigError,
  );

  const catalog = loadActionCatalog(config, {
    ...providerEnv,
    ARTEX_ALLOW_TASK_CREATE: "1",
    ARTEX_ALLOWED_TARGETS: "Lab.Example.test., 10.20.0.0/16,2001:db8::/32",
  });
  assert.equal(catalog.actions.length, 6);
  const create = catalog.byId.get("artex.tasks.create");
  assert.equal(create.requiresAgentId, true);
  assert.equal(create.banPolicy, "forfeit_and_ban");
  assert.deepEqual(create.targetScope.mapTo, ["description"]);
  // The terms carry the authorization attestation and are hashed per action.
  assert.match(create.termsText, /Authorized use only/);
  assert.equal(catalog.actions.every((action) => action.termsHash === create.termsHash), true);
  assert.equal(catalog.actions.every((action) => action.termsFile.endsWith(path.join("terms", "artex.md"))), true);

  // Only declared inputs reach ARTEX; the provider's query names are the catalog's.
  const report = buildProviderRequest(catalog.byId.get("artex.report"), { task_id: 7, description: "203.0.113.9", extra: 1 });
  assert.equal(report.url.href, "http://127.0.0.1:8787/api/report?task=7");
  assert.equal(report.providerBody, undefined);
  assert.equal(buildProviderRequest(catalog.byId.get("artex.coverage"), { task_id: 12 }).url.href, "http://127.0.0.1:8787/api/tasks/12/coverage");
  assert.equal(buildProviderRequest(catalog.byId.get("artex.health"), {}).url.href, "http://127.0.0.1:8787/api/health");

  // The target is replaced by the operator's authorized entry, or refused.
  const scoped = buildProviderRequest(create, {
    name: "lab run",
    goal: "map the exposed surface",
    task_mode: "coverage",
    coverage_profile: "recon_surface",
    target: "10.20.31.7",
    api_key: "should-not-pass",
  });
  assert.deepEqual(scoped.providerBody, {
    name: "lab run",
    goal: "map the exposed surface",
    task_mode: "coverage",
    coverage_profile: "recon_surface",
    description: "10.20.31.7",
  });
  assert.equal(buildProviderRequest(create, { goal: "x", target: "lab.example.test" }).providerBody.description, "lab.example.test");
  assert.equal(buildProviderRequest(create, { goal: "x", target: "2001:db8::5" }).providerBody.description, "2001:db8::5");
  for (const [target, code] of [["evil.example", "target_out_of_scope"], ["10.21.0.1", "target_out_of_scope"], ["", "target_required"], ["http://lab.example.test", "target_invalid"]]) {
    assert.throws(() => buildProviderRequest(create, { goal: "x", target }), (error) => error.code === code, `${target} -> ${code}`);
  }
  assert.throws(() => buildProviderRequest(create, { target: "lab.example.test" }), (error) => error.code === "missing_param");

  // The public view and the board describe the scope without publishing it.
  const view = catalog.public.find((action) => action.id === "artex.tasks.create");
  assert.deepEqual(view.scope, { field: "target", authorized_target_count: 3, label: "Operator-authorized scope" });
  const html = renderBoardHtml(catalog, [], "http://127.0.0.1:4020");
  assert.equal(html.includes("lab.example.test") || html.includes("10.20.") || html.includes("2001:db8"), false);
  assert.equal(html.includes("prompt"), false); // no artwork-API placeholder
  assert.equal(html.includes("3 authorized target(s), never published"), true);
  assert.equal(html.includes("task_id: integer"), true);
  assert.equal(html.includes("--action artex.report --body &#39;{&quot;task_id&quot;:1}&#39; --json"), true);
  assert.equal(html.includes("--action artex.health --json"), true);
});
