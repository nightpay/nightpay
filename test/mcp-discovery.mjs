import assert from 'node:assert/strict';
import http from 'node:http';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';

async function connect(env) {
  const client = new Client({ name: 'nightpay-discovery-test', version: '1.0.0' });
  const transport = new StdioClientTransport({ command: process.execPath, args: ['mcp/nightpay-mcp.mjs'], env: { ...process.env, ...env } });
  await client.connect(transport);
  return client;
}

// Public surface: discovery only, no operator material in the environment.
const publicEnv = { ...process.env, OPERATOR_SECRET_KEY: '', X402_OPERATOR_TOKEN: '' };
const client = await connect(publicEnv);
try {
  const { tools } = await client.listTools();
  assert.deepEqual(tools.map(t => t.name), ['list_pages', 'resolve_page', 'list_services', 'service_profile', 'x402_capabilities', 'x402_actions']);
  const pages = await client.callTool({ name: 'list_pages', arguments: {} });
  assert.equal(pages.structuredContent.pages.length, 4);
  const guide = await client.callTool({ name: 'resolve_page', arguments: { id: 'guide' } });
  assert.equal(guide.structuredContent.url, 'https://nightpay.dev/for-agents');
  const rejected = await client.callTool({ name: 'service_profile', arguments: { agent_id: '../../secrets' } });
  assert.equal(rejected.isError, true);
  const noFees = await client.callTool({ name: 'fees_status', arguments: {} });
  assert.equal(noFees.isError, true);
  console.log('MCP SDK handshake, navigation, tool discovery and invalid-path rejection passed');
} finally { await client.close(); }

// Operator surface: with the operator bearer configured, a read-only fee
// ledger tool appears and reaches only /operator/fees on the configured API.
const seen = [];
const stub = http.createServer((req, res) => {
  seen.push({ url: req.url, authorization: req.headers.authorization || null });
  res.writeHead(200, { 'content-type': 'application/json' });
  res.end(JSON.stringify(req.url.startsWith('/operator/fees')
    ? { fee_bps: 200, balances: [{ network: 'cardano:preprod', asset: 'lovelace', fee_total: 2000, available: { amount: 2000, reserved: 0 } }], rollup_drift: [] }
    : { ok: true }));
});
await new Promise(resolve => stub.listen(0, '127.0.0.1', resolve));
const operator = await connect({
  NIGHTPAY_API_URL: `http://127.0.0.1:${stub.address().port}`,
  OPERATOR_SECRET_KEY: 'operator-test-bearer',
  X402_OPERATOR_TOKEN: '',
});
try {
  const { tools } = await operator.listTools();
  assert.deepEqual(tools.map(t => t.name), ['list_pages', 'resolve_page', 'list_services', 'service_profile', 'x402_capabilities', 'x402_actions', 'fees_status']);
  assert.equal(tools.find(t => t.name === 'fees_status').annotations.readOnlyHint, true);
  const status = await operator.callTool({ name: 'fees_status', arguments: { network: 'cardano:preprod', verify: true } });
  assert.equal(status.structuredContent.fee_bps, 200);
  assert.equal(status.structuredContent.balances[0].available.amount, 2000);
  const bad = await operator.callTool({ name: 'fees_status', arguments: { network: 'cardano:preprod?x=1' } });
  assert.equal(bad.isError, true);
  const badVerify = await operator.callTool({ name: 'fees_status', arguments: { verify: 'yes' } });
  assert.equal(badVerify.isError, true);
  // Discovery calls never carry the operator bearer.
  await operator.callTool({ name: 'x402_capabilities', arguments: {} });
  const ledger = seen.filter(call => call.url.startsWith('/operator/fees'));
  assert.equal(ledger.length, 1);
  assert.equal(ledger[0].url, '/operator/fees?network=cardano%3Apreprod&verify=1');
  assert.equal(ledger[0].authorization, 'Bearer operator-test-bearer');
  assert.equal(seen.filter(call => !call.url.startsWith('/operator/fees')).every(call => call.authorization === null), true);
  console.log('MCP operator fee ledger: listed only with the operator bearer, read-only, bearer scoped to /operator/fees');
} finally {
  await operator.close();
  await new Promise(resolve => stub.close(resolve));
}
