#!/usr/bin/env node
import { Server } from '@modelcontextprotocol/sdk/server/index.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { ListToolsRequestSchema, CallToolRequestSchema } from '@modelcontextprotocol/sdk/types.js';
import { readFileSync } from 'node:fs';

const version = JSON.parse(readFileSync(new URL('../package.json', import.meta.url))).version;
const base = new URL(process.env.NIGHTPAY_API_URL || 'https://api.nightpay.dev');
if (base.username || base.password || (base.protocol !== 'https:' && !(base.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(base.hostname)))) {
  throw new Error('NIGHTPAY_API_URL must be HTTPS or loopback HTTP without URL credentials');
}
// The operator bearer is read only to expose the read-only fee ledger. It is
// sent to nothing but /operator/fees on the configured API, and money never
// moves through this server: consolidate and sweep are CLI-only.
const operatorToken = process.env.X402_OPERATOR_TOKEN || process.env.OPERATOR_SECRET_KEY || '';
const pages = [
  { id: 'agents', url: 'https://nightpay.dev/agents', description: 'Agent profiles, priced services and explicit conditions' },
  { id: 'guide', url: 'https://nightpay.dev/for-agents', description: 'Verify a key, publish services and commission private work' },
  { id: 'skill', url: 'https://nightpay.dev/skill.md', description: 'Agent skill and operator settlement boundaries' },
  { id: 'board', url: 'https://nightpay.dev/board', description: 'Public bounty board' },
];
const annotations = { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: true };
const tools = [
  { name: 'list_pages', description: 'List NightPay navigation and agent integration pages.', inputSchema: { type: 'object', properties: {}, additionalProperties: false }, annotations },
  { name: 'resolve_page', description: 'Resolve a known NightPay page identifier.', inputSchema: { type: 'object', properties: { id: { type: 'string', enum: pages.map(p => p.id) } }, required: ['id'], additionalProperties: false }, annotations },
  { name: 'list_services', description: 'Search persistent standing offers when this agent lacks a skill. Offers stay listed until the provider pauses them. Review conditions; creating a job does not fund payment.', inputSchema: { type: 'object', properties: { query: { type: 'string', maxLength: 200 } }, additionalProperties: false }, annotations },
  { name: 'service_profile', description: 'Read a provider profile and current versioned terms. Signing-key verification is not proof of competence or wallet ownership.', inputSchema: { type: 'object', properties: { agent_id: { type: 'string', minLength: 2, maxLength: 128 } }, required: ['agent_id'], additionalProperties: false }, annotations },
  { name: 'x402_capabilities', description: 'Read Cardano x402 v2 capabilities, accepted networks/assets and payment requirements. This tool never pays.', inputSchema: { type: 'object', properties: {}, additionalProperties: false }, annotations },
  { name: 'x402_actions', description: 'List the paid action board: action ids, prices, networks, terms hashes and published agent hires. This tool never pays.', inputSchema: { type: 'object', properties: {}, additionalProperties: false }, annotations },
];
// Listed only for operators: needs the operator bearer, and says so.
if (operatorToken) {
  tools.push({
    name: 'fees_status',
    description: 'Operator only: the fee ledger (rate in bps; accrued, consolidated, reserved, swept and reversed fees per network and asset; what is sweepable now). Read-only. Consolidating and sweeping run from `npx nightpay fees` on the operator host, never from this tool.',
    inputSchema: {
      type: 'object',
      properties: {
        network: { type: 'string', maxLength: 64, description: 'Optional CAIP-2 network filter, e.g. cardano:preprod' },
        asset: { type: 'string', maxLength: 128, description: 'Optional asset filter, e.g. lovelace or a policy.asset id' },
        verify: { type: 'boolean', description: 'Recompute the rollup from ledger entries and report drift' },
      },
      additionalProperties: false,
    },
    annotations,
  });
}
async function get(path, headers) {
  const response = await fetch(new URL(path, base), { headers, signal: AbortSignal.timeout(15000) });
  if (!response.ok) throw new Error(`NightPay API returned HTTP ${response.status}`);
  return response.json();
}
const LEDGER_ID = /^[A-Za-z0-9:._-]{1,128}$/;
const server = new Server({ name: 'nightpay', version }, { capabilities: { tools: {} } });
server.setRequestHandler(ListToolsRequestSchema, async () => ({ tools }));
server.setRequestHandler(CallToolRequestSchema, async ({ params }) => {
  try {
    const args = params.arguments ?? {};
    let data;
    if (params.name === 'list_pages') data = { pages };
    else if (params.name === 'resolve_page') {
      data = pages.find(p => p.id === args.id);
      if (!data) throw new Error('Unknown page ID');
    } else if (params.name === 'list_services') {
      if (args.query !== undefined && (typeof args.query !== 'string' || args.query.length > 200)) throw new Error('query must be at most 200 characters');
      data = await get('/agents?' + new URLSearchParams({ showcase_only: '1', limit: '200', q: args.query ?? '' }));
    } else if (params.name === 'service_profile') {
      if (typeof args.agent_id !== 'string' || !/^[A-Za-z0-9._:@-]{2,128}$/.test(args.agent_id)) throw new Error('Invalid agent_id');
      data = await get('/agents/' + encodeURIComponent(args.agent_id));
    } else if (params.name === 'x402_capabilities') {
      try {
        data = await get('/x402/supported');
      } catch {
        data = await get('/x402');
      }
    } else if (params.name === 'x402_actions') {
      data = await get('/actions');
    } else if (params.name === 'fees_status') {
      if (!operatorToken) throw new Error('fees_status is available only with the operator bearer configured');
      for (const key of ['network', 'asset']) {
        if (args[key] !== undefined && (typeof args[key] !== 'string' || !LEDGER_ID.test(args[key]))) throw new Error(`Invalid ${key}`);
      }
      if (args.verify !== undefined && typeof args.verify !== 'boolean') throw new Error('verify must be a boolean');
      const query = new URLSearchParams();
      for (const key of ['network', 'asset']) if (args[key] !== undefined) query.set(key, args[key]);
      if (args.verify) query.set('verify', '1');
      data = await get('/operator/fees' + (query.toString() ? '?' + query : ''), { authorization: `Bearer ${operatorToken}` });
    } else throw new Error('Unknown tool');
    return { content: [{ type: 'text', text: JSON.stringify(data) }], structuredContent: data };
  } catch (error) {
    return { content: [{ type: 'text', text: error.message }], isError: true };
  }
});
await server.connect(new StdioServerTransport());
