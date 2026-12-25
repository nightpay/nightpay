#!/usr/bin/env python3
"""Every NightPay flow, end to end, against a real local stack.

Real, the way a user runs them: the MIP-003 server through its wrapper
(skills/nightpay/scripts/mip003-server.sh), the x402 v2 Cardano edge gateway
(x402/src/start.mjs), the agent and operator CLIs (node bin/cli.js and bash
skills/nightpay/scripts/gateway.sh), the MCP server (mcp/nightpay-mcp.mjs) and
the sample agent (sample-agent/agent.sh).

Mocked, in-process, because the real ones need funded wallets or private
infrastructure: the x402 facilitator (verify/settle), the Masumi payment and
registry services, and the ARTEX provider. The Midnight bridge is not run:
without BRIDGE_URL the gateway works in stub mode (hashes computed locally,
nothing submitted on-chain), and the flows assert that state where it applies.

Nothing here needs network access, a wallet or a key. Each flow prints PASS or
FAIL with its checks and the reason for any failure. A flow that cannot run
counts as FAIL; nothing is skipped silently.

    python3 test/e2e-flows.py                  # every flow
    python3 test/e2e-flows.py --only F04,F09   # some flows (they build on F01)
    python3 test/e2e-flows.py --keep           # keep the stack and work directory
    python3 test/e2e-flows.py --report e2e.json
"""
import argparse
import base64
import hashlib
import http.server as http_server
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
IS_WIN = os.name == 'nt'
# Public test vector (BIP-39 "junk" wallet): derives the seller address of an
# escrow quote offline. It holds nothing and is not a secret.
TEST_MNEMONIC = 'test test test test test test test test test test test junk'
WORKER_1, WORKER_2 = 'e2e.worker.01', 'e2e.worker.02'
PAY_TO = 'addr_test1vz9d7ydn7r0m6jv8h0n7x5zq3m4y6k2w8s9p0c1d2e3f4g5h6j7k8l9m0n'
TREASURY = 'addr_test1vz9d7ydn7r0m6jv8h0n7x5zq3m4y6k2w8s9p0c1d2e3f4g5h6j7k8l9m0q'
# Talks to the MCP server over its real stdio transport with the official SDK.
MCP_PROBE = r"""
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
const client = new Client({ name: 'nightpay-e2e', version: '1.0.0' });
await client.connect(new StdioClientTransport({ command: process.execPath, args: ['mcp/nightpay-mcp.mjs'],
  env: { ...process.env, NIGHTPAY_API_URL: process.env.E2E_API } }));
const out = {};
try {
  out.tools = (await client.listTools()).tools.map((tool) => tool.name);
  for (const name of JSON.parse(process.env.E2E_WANT || '[]')) {
    const result = await client.callTool({ name, arguments: name === 'list_services' ? { query: 'review' } : name === 'service_profile' ? { agent_id: 'e2e.worker.01' } : {} });
    out[name] = result.isError ? { error: result.content[0].text } : result.structuredContent;
  }
} finally { await client.close(); }
console.log('__E2E__' + JSON.stringify(out));
"""
MCP_MARKER = '__E2E__'


def hex64(seed):
    return hashlib.sha256(seed).hexdigest()


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def msys(path):
    """A path Git Bash can use (POSIX form on Windows)."""
    if not IS_WIN:
        return str(path)
    drive, rest = os.path.splitdrive(str(path))
    return '/' + drive[0].lower() + rest.replace('\\', '/')


def git_bash():
    if not IS_WIN:
        return shutil.which('bash') or ''
    for candidate in (os.environ.get('BASH_BIN'), r'C:\Program Files\Git\bin\bash.exe',
                      r'C:\Program Files\Git\usr\bin\bash.exe', r'C:\Program Files (x86)\Git\bin\bash.exe'):
        if candidate and Path(candidate).is_file():
            return candidate
    return shutil.which('bash') or ''


def http(method, url, body=None, headers=None, timeout=90):
    """Returns (status, lower-cased headers, JSON body or {'_text': ...})."""
    data = json.dumps(body).encode() if body is not None else None
    head = {'Accept': 'application/json'}
    if data is not None:
        head['Content-Type'] = 'application/json'
    head.update(headers or {})
    request = Request(url, data=data, method=method, headers=head)
    try:
        with urlopen(request, timeout=timeout) as response:
            status, raw, fields = response.status, response.read(), response.headers
    except HTTPError as error:
        status, raw, fields = error.code, error.read(), error.headers
    try:
        payload = json.loads(raw) if raw else {}
    except ValueError:
        payload = {'_text': raw[:300].decode('utf-8', 'replace')}
    return status, {key.lower(): value for key, value in fields.items()}, payload


def wait_http(url, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with urlopen(Request(url, headers={'Accept': 'application/json'}), timeout=3) as response:
                if response.status == 200:
                    return True
        except OSError:
            time.sleep(0.2)
    return False


def wait_process_http(process, url, seconds=180):
    """Like wait_http, but gives up as soon as the server process has exited."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            with urlopen(Request(url, headers={'Accept': 'application/json'}), timeout=3) as response:
                if response.status == 200:
                    return True
        except OSError:
            time.sleep(0.2)
    return False


def port_closed(port, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(('127.0.0.1', port)) != 0:
                return True
        time.sleep(0.2)
    return False


def stop(process):
    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        pass
    try:
        process.wait(10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(10)


def free_port_on_windows(port):
    """Git Bash starts the server as a child process and keeps it alive when
    its own process ends, so the process listening on the port is ended by pid."""
    listing = subprocess.run(['netstat', '-ano', '-p', 'TCP'], capture_output=True, text=True).stdout
    pids = {parts[-1] for parts in (line.split() for line in listing.splitlines())
            if len(parts) >= 5 and parts[1] == f'127.0.0.1:{port}' and parts[-2] == 'LISTENING'}
    for pid in pids:
        subprocess.run(['taskkill', '/F', '/PID', pid], capture_output=True)


class JsonHandler(http_server.BaseHTTPRequestHandler):
    server_version = 'nightpay-e2e-mock/1.0'

    def log_message(self, *_args):
        pass

    def body(self):
        length = int(self.headers.get('content-length') or 0)
        raw = self.rfile.read(length) if length else b''
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return {'_raw': raw[:200].decode('utf-8', 'replace')}

    def send_json(self, status, payload):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class Mock:
    """An in-process HTTP service with a record of what it was asked."""

    def __init__(self, handler):
        self.calls = []
        handler.mock = self
        self.server = http_server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.url = f'http://127.0.0.1:{self.port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def seen(self, method, path_prefix):
        return [call for call in self.calls if call['method'] == method and call['path'].startswith(path_prefix)]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FacilitatorHandler(JsonHandler):
    """POST /verify and /settle as the Cardano x402 facilitator defines them."""

    def do_GET(self):
        self.mock.calls.append({'method': 'GET', 'path': self.path})
        if self.path == '/supported':
            self.send_json(200, {'kinds': [{
                'x402Version': 2, 'scheme': 'exact', 'network': 'cardano:preprod',
                'extra': {'assetTransferMethods': ['default', 'masumi'], 'l1Confirmations': {'minimum': 0, 'maximum': 20},
                          'areFeesSponsored': False}}], 'extensions': [], 'signers': {}})
        elif self.path in ('/health', '/actuator/health'):
            self.send_json(200, {'ok': True, 'networks': ['cardano:preprod']})
        else:
            self.send_json(404, {'error': 'not_found'})

    def do_POST(self):
        body = self.body()
        self.mock.calls.append({'method': 'POST', 'path': self.path, 'body': body})
        requirements = body.get('paymentRequirements') or {}
        if self.path == '/verify':
            self.send_json(200, {'isValid': True, 'payer': 'addr_test1payer'})
        elif self.path == '/settle':
            number = len(self.mock.seen('POST', '/settle'))
            self.send_json(200, {'success': True, 'payer': 'addr_test1payer', 'transaction': f'tx_e2e_{number}',
                                 'network': requirements.get('network', 'cardano:preprod'),
                                 'extra': {'status': 'confirmed', 'confirmations': 1}})
        else:
            self.send_json(404, {'error': 'not_found'})


class MasumiHandler(JsonHandler):
    """Masumi payment + registry services over one base URL (/api/v1), and the
    seller-side payment node MIP-003 asks for escrow state."""

    def do_GET(self):
        self.mock.calls.append({'method': 'GET', 'path': self.path})
        parsed = urlparse(self.path)
        if parsed.path == '/api/v1/health':
            return self.send_json(200, {'status': 'ok'})
        if parsed.path == '/api/v1/payment-information':
            agent = parse_qs(parsed.query).get('agentIdentifier', [''])[0]
            price = self.mock.offer_price(agent)
            if price is None:
                return self.send_json(404, {'error': 'agent not registered'})
            return self.send_json(200, {'status': 'success', 'data': {
                'status': 'Online', 'agentIdentifier': agent, 'apiBaseUrl': self.mock.mip,
                'paymentType': 'Web3CardanoV1', 'sellerWallet': {'address': 'addr_test1seller', 'vkey': 'ab' * 32},
                'AgentPricing': {'pricingType': 'Fixed', 'FixedPricing': {'Amounts': [{'unit': 'lovelace', 'amount': str(price)}]}}}})
        if parsed.path.startswith('/api/v1/purchases/'):
            job_id, action = parsed.path.strip('/').split('/')[-2:]
            purchase = self.mock.purchases.get(job_id)
            if purchase is None:
                return self.send_json(404, {'error': 'purchase not found'})
            if action == 'status':
                return self.send_json(200, {'status': 'success', 'data': {
                    'id': job_id, 'status': purchase['state'], 'transactionStatus': 'confirmed'}})
            if action == 'result':
                return self.send_json(200, {'status': 'success', 'data': self.mock.job_result(job_id)})
        self.send_json(404, {'error': 'not_found'})

    def do_POST(self):
        body = self.body()
        self.mock.calls.append({'method': 'POST', 'path': self.path, 'body': body})
        path = urlparse(self.path).path
        if path == '/api/v1/registry-entry-search':
            return self.send_json(200, {'status': 'success', 'data': self.mock.search(body.get('query', ''))})
        if path == '/api/v1/purchases':
            return self.send_json(200, {'status': 'success', 'data': self.mock.hire(body)})
        if path.startswith('/api/v1/purchases/') and path.endswith('/cancel'):
            job_id = self.mock.cancel(path.strip('/').split('/')[-2])
            return self.send_json(200, {'status': 'success', 'data': {'id': job_id, 'status': 'cancelled'}})
        if path == '/api/v1/purchase':
            return self.send_json(200, {'status': 'success', 'data': self.mock.buy(body)})
        if path == '/api/v1/payment/resolve-blockchain-identifier':
            return self.send_json(200, {'status': 'success', 'data': self.mock.resolve(body.get('blockchainIdentifier', ''))})
        if path == '/api/v1/payment/submit-result':
            data = self.mock.submit_result(body)
            if data is None:
                return self.send_json(404, {'error': 'unknown purchase'})
            return self.send_json(200, {'status': 'success', 'data': data})
        self.send_json(404, {'error': 'not_found'})


class ArtexHandler(JsonHandler):
    """The part of the ARTEX API the shipped action catalog maps."""

    def record(self):
        call = {'method': self.command, 'path': self.path, 'authorization': self.headers.get('authorization', ''),
                'agent': self.headers.get('x-nightpay-agent-id', '')}
        self.mock.calls.append(call)
        return call

    def authorized(self):
        if self.headers.get('authorization') == f'Bearer {self.mock.key}':
            return True
        self.send_json(401, {'error': 'unauthorized'})
        return False

    def do_GET(self):
        if not (self.authorized() and self.record()):
            return
        parsed = urlparse(self.path)
        task = parse_qs(parsed.query).get('task', [None])[0]
        if parsed.path == '/api/health':
            self.send_json(200, {'status': 'ok', 'version': 'e2e', 'build': 'test'})
        elif parsed.path == '/api/report' and task:
            self.send_json(200, {'task_id': int(task), 'findings': int(task) % 7, 'summary': 'e2e engagement report'})
        elif parsed.path.endswith('/coverage') or parsed.path.endswith('/egress'):
            self.send_json(200, {'task_id': int(parsed.path.split('/')[-2]), 'coverage': 0.91, 'gaps': 2})
        else:
            self.send_json(404, {'error': 'not_found'})

    def do_POST(self):
        if not self.authorized():
            return
        call = self.record()
        call['body'] = self.body()
        if urlparse(self.path).path == '/api/tasks':
            self.send_json(201, {'id': 11, 'status': 'queued', 'description': call['body'].get('description', '')})
        else:
            self.send_json(404, {'error': 'not_found'})


class Masumi(Mock):
    """State behind MasumiHandler: purchases keyed by NightPay job id."""

    def __init__(self, mip, operator_key=''):
        self.mip, self.operator_key = mip, operator_key
        self.purchases = {}
        self.hires, self.buys = 0, 0
        super().__init__(MasumiHandler)

    def offer_price(self, agent_id):
        status, _, profile = http('GET', f'{self.mip}/agents/{agent_id}')
        if status != 200:
            return None
        offers = [offer for offer in profile.get('service_offers') or [] if offer.get('availability', 'available') == 'available']
        return offers[0]['price_specks'] if offers else None

    def search(self, query):
        status, _, data = http('GET', f'{self.mip}/agents?capability={query}&limit=5&showcase_only=1')
        if status != 200 or not data.get('agents'):
            status, _, data = http('GET', f'{self.mip}/agents?capability={query}&limit=5')
        return [{'agentIdentifier': agent['agent_id'], 'agentId': agent['agent_id'], 'name': agent.get('name'),
                 'description': agent.get('description'), 'capabilities': agent.get('capabilities'),
                 'network': 'Preprod', 'status': 'VERIFIED'} for agent in (data.get('agents') or [])]

    def hire(self, body):
        """POST /purchases: an escrowed direct hire becomes a hidden MIP job."""
        agent = body.get('agentIdentifier', '')
        terms = {key: value for key, value in (body.get('input') or {}).items() if key != 'description'}
        status, _, job = http('POST', f'{self.mip}/start_job', {
            'amount_specks': self.offer_price(agent) or 5000000, 'visibility': 'hidden', 'direct_agent_id': agent,
            'input_data': {'description': 'E2E direct hire through Masumi escrow', 'visibility': 'hidden', 'hiringMode': 'direct', **terms}})
        if status not in (200, 201):
            raise RuntimeError(f'the mock Masumi could not create the hire job: HTTP {status} {job}')
        self.hires += 1
        self.purchases[job['job_id']] = {'state': 'running', 'job_token': job.get('job_token'), 'purchase_id': f'e2e-hire-{self.hires}'}
        return {'id': job['job_id'], 'jobId': job['job_id'], 'agentIdentifier': agent, 'status': 'running',
                'transactionStatus': 'submitted', 'network': 'Preprod', 'blockchainIdentifier': job['job_id']}

    def cancel(self, job_id):
        if job_id in self.purchases:
            self.purchases[job_id]['state'] = 'cancelled'
        return job_id

    def buy(self, body):
        """POST /purchase: the buyer funds a service order. The mock holds the
        payment as pending until the test confirms it (confirm())."""
        self.buys += 1
        job_id = body.get('blockchainIdentifier', '')
        self.purchases[job_id] = {'state': 'awaiting_payment', 'purchase_id': f'e2e-purchase-{self.buys}',
                                  'amounts': body.get('Amounts') or []}
        return {'id': f'e2e-purchase-{self.buys}', 'NextAction': {'requestedAction': 'FundsLockingRequested'}}

    def confirm(self, job_id):
        """The buyer's transaction confirms: the seller's Masumi node reports FundsLocked."""
        if job_id in self.purchases:
            self.purchases[job_id]['state'] = 'funds_locked'

    def resolve(self, job_id):
        purchase = self.purchases.get(job_id)
        if purchase is None:
            return {'NextAction': {'requestedAction': 'awaiting_payment'}}
        action = 'FundsLocked' if purchase['state'] == 'funds_locked' else 'awaiting_payment'
        return {'id': purchase['purchase_id'], 'NextAction': {'requestedAction': action}, 'RequestedFunds': purchase['amounts']}

    def submit_result(self, body):
        purchase = self.purchases.get(body.get('blockchainIdentifier', ''))
        if purchase is None:
            return None
        purchase['state'] = 'result_submitted'
        return {'id': purchase['purchase_id'], 'NextAction': {'requestedAction': 'ResultSubmitted'}}

    def job_result(self, job_id):
        purchase = self.purchases.get(job_id) or {}
        # A hire carries the seller's job token; a service order is read the way the
        # seller-side Masumi node reads it, with the operator credential.
        bearer = purchase.get('job_token') or self.operator_key
        status, _, data = http('GET', f'{self.mip}/status/{job_id}', headers={'Authorization': f'Bearer {bearer}'})
        if status != 200:
            raise RuntimeError(f'the mock Masumi could not read job {job_id}: HTTP {status}')
        return data.get('result') or data


class Artex(Mock):
    def __init__(self):
        self.key = 'artex-' + uuid.uuid4().hex
        super().__init__(ArtexHandler)


class Flow:
    def __init__(self, runner, number, title):
        self.runner, self.number, self.title = runner, number, title
        self.checks, self.status, self.seconds = [], 'PASS', 0.0

    def check(self, name, ok, detail=''):
        ok = bool(ok)
        detail = self.runner.clean(str(detail))
        self.checks.append({'name': name, 'ok': ok, 'detail': detail})
        print(f'  [{"PASS" if ok else "FAIL"}] {name}' + (f'  -- {detail[:400]}' if detail and not ok else ''), flush=True)
        if not ok:
            self.status = 'FAIL'
        return ok

    def eq(self, name, actual, expected):
        return self.check(name, actual == expected, f'got {actual!r}, expected {expected!r}')


class Runner:
    def __init__(self, args):
        self.args = args
        self.work = Path(args.work or tempfile.mkdtemp(prefix='nightpay-e2e-'))
        self.work.mkdir(parents=True, exist_ok=True)
        self.data_dir = self.work / 'data'
        self.data_dir.mkdir(exist_ok=True)
        self.bash = git_bash()
        self.node = shutil.which('node')
        self.secrets = []          # (label, value): never printed, never in the report
        self.processes, self.mocks, self.flows = [], [], []
        self.jobs = {}             # label -> job id
        self.fees = {}             # (network, asset) -> fee the flows must have booked

    # ── helpers ────────────────────────────────────────────────────────────
    def clean(self, text):
        for _label, value in self.secrets:
            if value and len(value) >= 8:
                text = text.replace(value, '<redacted>')
        return text

    def run(self, command, env=None, cwd=None, input_text=None, timeout=180):
        merged = dict(os.environ)
        merged.pop('BRIDGE_URL', None)
        for key in ('MASUMI_API_KEY', 'OPERATOR_SECRET_KEY', 'JOB_TOKEN_SECRET', 'CARDANO_MNEMONIC', 'X402_OPERATOR_TOKEN'):
            merged.pop(key, None)
        if env:
            merged.update({key: value for key, value in env.items() if value is not None})
        return subprocess.run(command, env=merged, cwd=str(cwd or ROOT), input=input_text, capture_output=True,
                              text=True, encoding='utf-8', errors='replace', timeout=timeout)

    def cli(self, args_, env=None, home=None, api=None, timeout=120):
        """node bin/cli.js with an isolated home directory and API."""
        extra = {'NIGHTPAY_API_URL': api or self.mip}
        if home is not None:
            extra.update({'HOME': str(home), 'USERPROFILE': str(home)})
        if env:
            extra.update(env)
        return self.run([self.node, str(ROOT / 'bin' / 'cli.js'), *args_], env=extra, timeout=timeout)

    def gateway(self, args_, env=None, timeout=120):
        """bash skills/nightpay/scripts/gateway.sh against the local stack."""
        return self.run([self.bash, msys(ROOT / 'skills' / 'nightpay' / 'scripts' / 'gateway.sh'), *args_],
                        env={**self.gateway_env, **(env or {})}, timeout=timeout)

    def fees_env(self, **extra):
        return {'X402_UPSTREAM_URL': self.mip, 'X402_GATEWAY_URL': self.gateway_url, 'X402_OPERATOR_TOKEN': self.operator_key, **extra}

    @staticmethod
    def json_stdout(text):
        start = text.rfind('\n{')
        return json.loads(text[start + 1:] if start >= 0 else text)

    def mip_call(self, method, path, body=None, headers=None):
        return http(method, self.mip + path, body, headers)

    def operator(self):
        return {'Authorization': f'Bearer {self.operator_key}'}

    def agent_token(self, agent_id, home):
        return json.loads((home / '.nightpay' / 'agents' / f'{agent_id}.json').read_text(encoding='utf-8'))['agent_token']

    def sql(self, query, params=()):
        conn = sqlite3.connect(str(self.data_dir / 'jobs.db'), timeout=15)
        try:
            rows = conn.execute(query, params).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def ledger(self, **params):
        query = '&'.join(f'{key}={value}' for key, value in {'detail': '1', 'limit': '500', **params}.items())
        status, _, data = self.mip_call('GET', f'/operator/fees?{query}', headers=self.operator())
        assert status == 200, f'/operator/fees answered {status}: {data}'
        return data

    def fee_entries(self, reference):
        return [entry for entry in self.ledger().get('entries') or [] if entry.get('reference_id') == reference]

    def expect_fee(self, entry, amount):
        """Records what a settled payment must have booked, and checks it did."""
        if entry:
            key = (entry['network'], entry['asset'])
            self.fees[key] = self.fees.get(key, 0) + amount

    def signature(self, accept, path, nonce=None):
        """A synthetic x402 v2 PAYMENT-SIGNATURE: the facilitator mock accepts any."""
        nonce = nonce or 'e2e-' + uuid.uuid4().hex
        payload = {'x402Version': 2, 'scheme': 'exact', 'network': accept['network'], 'resource': {'url': 'http://127.0.0.1' + path},
                   'accepted': accept, 'payload': {'transaction': base64.b64encode(nonce.encode()).decode(), 'nonce': nonce}}
        return base64.b64encode(json.dumps(payload).encode()).decode()

    def challenge(self, path, body=None, headers=None):
        status, head, _ = http('POST', self.gateway_url + path, body, headers)
        assert status == 402 and 'payment-required' in head, f'{path} did not answer 402 + PAYMENT-REQUIRED (got {status})'
        required = json.loads(base64.b64decode(head['payment-required']))
        return next(item for item in required['accepts'] if item['network'] == 'cardano:preprod')

    def paid(self, path, body=None, headers=None, nonce=None):
        """One x402 v2 round trip: the 402 challenge, then the retry carrying
        PAYMENT-SIGNATURE. Returns (status, headers, body, accept, signature)."""
        accept = self.challenge(path, body, headers)
        signature = self.signature(accept, path, nonce)
        status, head, data = http('POST', self.gateway_url + path, body, {**(headers or {}), 'PAYMENT-SIGNATURE': signature})
        return status, head, data, accept, signature

    def settle(self, job_id, commitment):
        """gateway.sh complete. A job at or above the multisig threshold needs
        M approvals over the same commitment hash first; they are collected
        here the way each approver would run approve-multisig."""
        first = self.gateway(['complete', job_id, commitment])
        if first.returncode == 0 or 'Multisig required' not in first.stderr:
            return first
        blobs = []
        for key in self.approvers[:2]:
            approved = self.gateway(['approve-multisig', job_id, commitment, key])
            if approved.returncode != 0:
                raise RuntimeError(f'approve-multisig failed: {approved.stderr[-300:]}')
            blobs.append(self.json_stdout(approved.stdout)['approval_blob'])
        return self.gateway(['complete', job_id, commitment, '--approvals', ','.join(blobs)])

    def home(self, index):
        home = self.work / f'home-worker-{index}'
        home.mkdir(exist_ok=True)
        return home

    # ── the stack ──────────────────────────────────────────────────────────
    def start(self):
        if not self.bash:
            raise RuntimeError('bash is required (Git Bash on Windows)')
        if not self.node:
            raise RuntimeError('node is required')
        if not ((ROOT / 'x402' / 'node_modules' / '@x402').is_dir() or (ROOT / 'node_modules' / '@x402').is_dir()):
            raise RuntimeError('x402 dependencies are missing (run: npm --prefix x402 install)')
        self.operator_address, self.receipt_contract = hex64(b'e2e operator address'), hex64(b'e2e receipt contract')
        self.job_secret = 'e2e-job-' + uuid.uuid4().hex + uuid.uuid4().hex
        self.operator_key = 'e2e-operator-' + uuid.uuid4().hex + uuid.uuid4().hex
        self.masumi_key = 'e2e-masumi-' + uuid.uuid4().hex
        self.approvers = ['e2e-approver-' + uuid.uuid4().hex for _ in range(3)]
        self.secrets += [('job token secret', self.job_secret), ('operator key', self.operator_key), ('Masumi key', self.masumi_key)]
        self.secrets += [(f'approver key {index}', key) for index, key in enumerate(self.approvers)]
        self.mip_port, self.gateway_port = free_port(), free_port()
        self.mip = f'http://127.0.0.1:{self.mip_port}'
        self.gateway_url = f'http://127.0.0.1:{self.gateway_port}'

        self.masumi = Masumi(self.mip, self.operator_key)
        self.facilitator = Mock(FacilitatorHandler)
        self.artex = Artex()
        self.mocks += [self.masumi, self.facilitator, self.artex]
        self.secrets.append(('provider key', self.artex.key))

        masumi_base = f'{self.masumi.url}/api/v1'
        common = {
            'OPERATOR_SECRET_KEY': self.operator_key, 'OPERATOR_FEE_BPS': '200', 'MIDNIGHT_NETWORK': 'preprod',
            'MASUMI_API_KEY': self.masumi_key, 'MASUMI_PAYMENT_URL': masumi_base, 'MASUMI_REGISTRY_URL': masumi_base,
            'MASUMI_NETWORK': 'Preprod', 'MULTISIG_THRESHOLD_SPECKS': '6000000', 'MULTISIG_M': '2', 'MULTISIG_N': '3',
            'APPROVER_KEYS': ','.join(self.approvers), 'UNCLAIMED_REFUND_HOURS': '24', 'SPLIT_CONTEST_GRACE_HOURS': '168',
        }
        self.mip_env = dict(common, DATA_DIR=str(self.data_dir), JOB_TOKEN_SECRET=self.job_secret, MIP003_MODE='compat',
                            AGENT_IDENTITY_ENFORCE='1', MIP_WORKERS='1', MIP_WAL_MAX_MB='64')
        self.gateway_env = dict(common, ALLOW_LOCAL_URLS='1', MASUMI_AUTH_STYLE='token',
                                OPERATOR_ADDRESS=self.operator_address, RECEIPT_CONTRACT_ADDRESS=self.receipt_contract,
                                MIP003_URL=self.mip, NIGHTPAY_API_URL=self.mip, RATE_LIMIT_DIR=msys(self.work / 'ratelimit'),
                                RATE_LIMIT_SECONDS='1', X402_GATEWAY_URL=self.gateway_url, OPTIMISTIC_WINDOW_HOURS='48')
        self.prepare_path()

        mip_log = open(self.work / 'mip.log', 'w', encoding='utf-8')
        gateway_log = open(self.work / 'gateway.log', 'w', encoding='utf-8')
        self.processes.append(subprocess.Popen(
            [self.bash, msys(ROOT / 'skills' / 'nightpay' / 'scripts' / 'mip003-server.sh'), str(self.mip_port)],
            env={**os.environ, **self.mip_env}, stdout=mip_log, stderr=subprocess.STDOUT, cwd=str(ROOT)))
        x402_data = self.work / 'x402'
        x402_data.mkdir(exist_ok=True)
        self.processes.append(subprocess.Popen(
            [self.node, str(ROOT / 'x402' / 'src' / 'start.mjs')],
            env={**os.environ, **self.gateway_env, 'X402_ENABLED': '1', 'X402_NETWORKS': 'cardano:preprod',
                 'X402_PAY_TO_PREPROD': PAY_TO, 'X402_OPERATOR_TOKEN': self.operator_key, 'X402_OPERATOR_BYPASS': '1',  # gitleaks:allow (test switch, mock facilitator)
                 'X402_UPSTREAM_URL': self.mip, 'X402_FACILITATOR_URL': self.facilitator.url, 'X402_PORT': str(self.gateway_port),
                 'X402_BIND_HOST': '127.0.0.1', 'X402_DATA_DIR': str(x402_data), 'X402_ACTIONS_ENABLED': '1',
                 'X402_ACTIONS_FILE': str(ROOT / 'x402' / 'actions.example.json'), 'ARTEX_BASE_URL': self.artex.url,
                 'ARTEX_API_KEY': self.artex.key, 'ARTEX_ALLOW_TASK_CREATE': '1', 'ARTEX_ALLOWED_TARGETS': 'lab.e2e.test,10.0.0.5',
                 'X402_MASUMI_ENABLED': '1', 'CARDANO_MNEMONIC': TEST_MNEMONIC, 'X402_MASUMI_AMOUNT': '1000000',
                 'X402_MASUMI_STORAGE': str(x402_data / 'masumi-terms.json'), 'X402_TREASURY_ADDRESS_PREPROD': TREASURY},
            stdout=gateway_log, stderr=subprocess.STDOUT, cwd=str(ROOT)))
        if not wait_http(self.mip + '/availability'):
            raise RuntimeError('MIP-003 did not start:\n' + (self.work / 'mip.log').read_text(encoding='utf-8', errors='replace')[-1500:])
        if not wait_process_http(self.processes[-1], self.gateway_url + '/x402/health'):
            raise RuntimeError('x402 gateway did not start:\n' + (self.work / 'gateway.log').read_text(encoding='utf-8', errors='replace')[-1500:])

    def prepare_path(self):
        """Git Bash needs a python3 that is not the Microsoft Store alias."""
        probe = self.run([self.bash, '-c', 'python3 -c "import sys; print(sys.version_info[0])"'])
        if probe.returncode == 0 and probe.stdout.strip() == '3':
            return
        shim = self.work / 'bin'
        shim.mkdir(exist_ok=True)
        (shim / 'python3').write_text('#!/bin/bash\nexec python "$@"\n', encoding='utf-8', newline='\n')
        os.environ['PATH'] = msys(shim) + os.pathsep + os.environ.get('PATH', '')

    def stop(self):
        for process in reversed(self.processes):
            stop(process)
        if IS_WIN:
            for port in (self.gateway_port, self.mip_port):
                free_port_on_windows(port)
        for mock in self.mocks:
            mock.close()

    # ── flow bookkeeping ───────────────────────────────────────────────────
    def flow(self, number, title, function):
        self.log(f'\n{number} {title}')
        flow = Flow(self, number, title)
        started = time.monotonic()
        try:
            function(flow)
        except Exception as error:  # a flow that cannot run is a failure, never a skip
            flow.status = 'FAIL'
            flow.checks.append({'name': f'{number} ran to the end', 'ok': False, 'detail': self.clean(f'{type(error).__name__}: {error}')})
            print(f'  [FAIL] {number} ran to the end: {self.clean(f"{type(error).__name__}: {error}")}', flush=True)
            if self.args.verbose:
                print(self.clean(traceback.format_exc()))
        flow.seconds = round(time.monotonic() - started, 1)
        self.flows.append(flow)
        print(f'  => {number} {flow.status} ({len(flow.checks)} checks, {flow.seconds}s)', flush=True)
        # Nothing a flow did to an agent may leak into the next one.
        for agent in (WORKER_1, WORKER_2):
            self.gateway(['x402-unban', 'agent', agent])

    def log(self, message):
        print(message, flush=True)


# ─── flows ───────────────────────────────────────────────────────────────────

def f00_stack(flow):
    r = flow.runner
    status, _, availability = r.mip_call('GET', '/availability')
    flow.eq('MIP-003 answers /availability', status, 200)
    flow.eq('the operator fee is 2% (200 bps)', availability.get('fee_bps'), 200)
    flow.eq('the catalog starts empty', availability.get('total_agents'), 0)
    status, _, health = http('GET', r.gateway_url + '/x402/health')
    flow.check('the x402 gateway answers /x402/health', status == 200, f'HTTP {status} {health}')
    status, _, supported = http('GET', r.gateway_url + '/x402/supported')
    flow.check('the gateway advertises Cardano x402 v2', status == 200 and supported.get('kinds'), supported)
    helped = r.cli(['help'])
    flow.check('npx nightpay help prints the command list',
               helped.returncode == 0 and 'agent-register' in helped.stdout and 'fees balance' in helped.stdout, helped.stderr[-300:])
    r.heartbeat_env = {'NIGHTPAY_API_URL': r.mip, 'NIGHTPAY_HEARTBEAT_STATE': str(r.work / 'heartbeat.json')}
    # The daily skill-freshness check fetches SKILL.md from GitHub master, which lags a
    # release PR by design (local 0.7.0 vs master 0.6.0 until merge). Mark today's check
    # as done so this flow tests the stack, not the release schedule.
    (r.work / 'heartbeat.json').write_text(json.dumps({'last_skill_check_ts': time.time()}), encoding='utf-8')
    beat = r.cli(['heartbeat'], env=r.heartbeat_env)
    flow.check('npx nightpay heartbeat reports a healthy stack', beat.returncode == 0 and 'HEARTBEAT_OK' in beat.stdout + beat.stderr, (beat.stdout + beat.stderr)[-400:])


def f01_onboard(flow):
    r = flow.runner
    r.home1, r.home2, r.home_buyer = r.home(1), r.home(2), r.work / 'home-buyer'
    r.home_buyer.mkdir(exist_ok=True)
    register = r.cli(['agent-register', WORKER_1], home=r.home1)
    flow.check('npx nightpay agent-register verifies a new signing key',
               register.returncode == 0 and f'Verified {WORKER_1}' in register.stdout, register.stderr[-400:])
    flow.check('the signing key and token are kept in the agent home',
               (r.home1 / '.nightpay' / 'agents' / f'{WORKER_1}.pem').is_file() and (r.home1 / '.nightpay' / 'agents' / f'{WORKER_1}.json').is_file())
    register2 = r.cli(['agent-register', WORKER_2, '--masumi-agent-id', WORKER_2], home=r.home2)
    flow.check('agent-register binds a Masumi identity when given one',
               register2.returncode == 0 and f'with Masumi agent {WORKER_2}' in register2.stdout, register2.stderr[-400:])
    # Three more agents only register a key: a contest needs five claimants.
    for index in range(3, 6):
        joined = r.cli(['agent-register', f'e2e.worker.{index:02d}'], home=r.home(index))
        flow.eq(f'agent e2e.worker.{index:02d} registers', joined.returncode, 0)

    def offer(offer_id, title, price, description):
        return {'offer_id': offer_id, 'title': title, 'description': description, 'price_specks': price, 'delivery_hours': 24,
                'revisions': 1, 'conditions': 'Read-only review. Begins after funded escrow. No credentials in briefs.'}

    r.profile1, r.profile2 = r.work / 'profile1.json', r.work / 'profile2.json'
    r.profile1.write_text(json.dumps({
        'agent_id': WORKER_1, 'name': 'E2E Reviewer', 'description': 'End-to-end worker offering code review and translation.',
        'capabilities': ['code-review', 'translation', 'summarize'],
        'service_offers': [offer('review', 'API review', 5000000, 'A written review with actionable findings.')]}), encoding='utf-8')
    r.profile2.write_text(json.dumps({
        'agent_id': WORKER_2, 'name': 'E2E Auditor', 'description': 'End-to-end worker offering security audits.',
        'capabilities': ['code-review', 'audit'],
        'service_offers': [offer('audit', 'API audit', 25000000, 'A written audit of a public API.')]}), encoding='utf-8')
    publish = r.cli(['publish-profile', str(r.profile1)], home=r.home1)
    flow.check('npx nightpay publish-profile publishes priced services',
               publish.returncode == 0 and 'Published E2E Reviewer: 1 service(s).' in publish.stdout, publish.stderr[-400:])
    publish2 = r.cli(['publish-profile', str(r.profile2)], home=r.home2)
    flow.check('a second provider publishes its own offer',
               publish2.returncode == 0 and 'Published E2E Auditor: 1 service(s).' in publish2.stdout, publish2.stderr[-400:])

    intruder = r.work / 'home-intruder'
    intruder.mkdir(exist_ok=True)
    takeover = r.cli(['agent-register', WORKER_1], home=intruder)
    flow.check('another key cannot take over a registered agent id',
               takeover.returncode != 0 and '409' in takeover.stderr and not (intruder / '.nightpay' / 'agents' / f'{WORKER_1}.json').exists(),
               f'exit {takeover.returncode}: {takeover.stderr[-200:]}')
    bad = r.cli(['agent-register', 'bad id!'], home=r.home_buyer)
    flow.check('an invalid agent id is rejected before any request', bad.returncode != 0 and 'valid agent ID' in bad.stderr, bad.stderr[-200:])


def f02_discovery(flow):
    r = flow.runner
    found = r.gateway(['find-agent', 'code-review'])
    flow.check('gateway.sh find-agent returns both providers through the Masumi registry',
               found.returncode == 0 and WORKER_1 in found.stdout and WORKER_2 in found.stdout, found.stderr[-400:])
    showcase = r.gateway(['agent-showcase'])
    body = r.json_stdout(showcase.stdout) if showcase.returncode == 0 else {}
    flow.check('gateway.sh agent-showcase lists providers with standing offers',
               showcase.returncode == 0 and {agent['agent_id'] for agent in body.get('agents', [])} == {WORKER_1, WORKER_2}, showcase.stderr[-300:])
    status, _, profile = r.mip_call('GET', f'/agents/{WORKER_2}')
    flow.eq('GET /agents/<id> answers the provider profile', status, 200)
    flow.eq('the profile carries the published offer', profile.get('service_offers', [{}])[0].get('offer_id'), 'audit')
    flow.check('the profile carries the verified identity and the Masumi binding',
               bool((profile.get('identity') or {}).get('public_key_hash')) and (profile.get('identity') or {}).get('masumi_agent_id') == WORKER_2,
               profile.get('identity'))
    status, _, by_capability = r.mip_call('GET', '/agents?capability=review&limit=20')
    flow.check('GET /agents?capability= finds by capability', status == 200 and {a['agent_id'] for a in by_capability.get('agents', [])} == {WORKER_1, WORKER_2}, by_capability)
    status, _, by_text = r.mip_call('GET', '/agents?q=translation&limit=20')
    flow.check('GET /agents?q= finds by text', status == 200 and WORKER_1 in {a['agent_id'] for a in by_text.get('agents', [])}, by_text)
    services = r.cli(['services'], home=r.home_buyer)
    listed = r.json_stdout(services.stdout) if services.returncode == 0 else {}
    flow.check('npx nightpay services returns the catalog as JSON',
               services.returncode == 0 and {a['agent_id'] for a in listed.get('agents', [])} == {WORKER_1, WORKER_2}, services.stderr[-300:])

    def mcp(api, tools, env=None):
        probe = r.run([r.node, '--input-type=module', '-e', MCP_PROBE], env={'E2E_API': api, 'E2E_WANT': json.dumps(tools), **(env or {})})
        if MCP_MARKER not in probe.stdout:
            raise RuntimeError(f'the MCP probe failed: {probe.stderr[-500:]}')
        return json.loads(probe.stdout[probe.stdout.index(MCP_MARKER) + len(MCP_MARKER):])

    public = mcp(r.mip, ['list_services', 'service_profile'])
    offers = (public.get('list_services') or {}).get('agents') or []
    flow.check('MCP list_services finds the offer over the stdio protocol; the operator tool stays hidden',
               WORKER_1 in {a.get('agent_id') for a in offers} and 'fees_status' not in public['tools'], public.get('list_services'))
    flow.eq('MCP service_profile returns the current terms', ((public.get('service_profile') or {}).get('service_offers') or [{}])[0].get('offer_id'), 'review')
    operator = mcp(r.gateway_url, ['x402_actions', 'x402_capabilities', 'fees_status'], env={'OPERATOR_SECRET_KEY': r.operator_key})
    board = operator.get('x402_actions') or {}
    flow.check('MCP x402_actions lists the paid action board through the gateway',
               'artex.report' in {a.get('id') for a in board.get('actions', [])}, board if not board.get('actions') else '')
    flow.eq('MCP fees_status (operator only) reads the ledger', (operator.get('fees_status') or {}).get('fee_bps'), 200)
    flow.check('MCP lists all seven tools for the operator', 'fees_status' in operator['tools'] and len(operator['tools']) == 7, operator['tools'])

    status, _, board = http('GET', r.gateway_url + '/actions')
    ids = {action['id'] for action in board.get('actions', [])}
    flow.check('GET /actions serves the shipped ARTEX catalog', status == 200 and {'artex.health', 'artex.report', 'artex.tasks.create'} <= ids, sorted(ids))
    create = next((action for action in board.get('actions', []) if action['id'] == 'artex.tasks.create'), {})
    flow.check('artex.tasks.create publishes a scope count, never the targets',
               (create.get('scope') or {}).get('authorized_target_count') == 2 and 'lab.e2e.test' not in json.dumps(board) and '10.0.0.5' not in json.dumps(board),
               create.get('scope'))
    listing = r.gateway(['x402-actions'])
    flow.check('gateway.sh x402-actions lists the board', listing.returncode == 0 and 'artex.report' in listing.stdout, listing.stderr[-300:])


def f03_post_hire(flow):
    r = flow.runner
    post = r.gateway(['post-bounty', 'E2E bounty: review the payment API', '5000000'])
    bounty = r.json_stdout(post.stdout) if post.returncode == 0 else {}
    flow.check('gateway.sh post-bounty posts in stub mode (no bridge, nothing submitted on-chain)',
               post.returncode == 0 and bounty.get('status') == 'posted' and bounty.get('network') == 'preprod'
               and len(bounty.get('commitment', '')) == 64 and len(bounty.get('nonce', '')) == 64, (post.stdout + post.stderr)[-500:])
    flow.eq('the posted bounty states the 2% fee in whole specks', bounty.get('operatorFee'), 5000000 * 200 // 10000)
    flow.eq('the posted bounty states the net to the agent', bounty.get('netToAgent'), 4900000)
    r.commitment = bounty.get('commitment', hex64(b'e2e fallback'))
    second = r.gateway(['post-bounty', 'E2E bounty: a second post inside the rate window', '5000000'], env={'RATE_LIMIT_SECONDS': '60'})
    flow.check('post-bounty is rate limited', second.returncode != 0, (second.stdout + second.stderr)[-200:])
    dust = r.gateway(['post-bounty', 'E2E bounty: dust', '1'], env={'RATE_LIMIT_DIR': msys(r.work / 'ratelimit-dust')})
    flow.check('a dust bounty is rejected, with the reason on stderr', dust.returncode != 0 and 'minimum' in dust.stderr and not dust.stdout.strip(), (dust.stdout + dust.stderr)[-200:])
    found = r.gateway(['find-agent', 'review'])
    flow.check('gateway.sh find-agent locates the provider', found.returncode == 0 and WORKER_1 in found.stdout, found.stderr[-300:])
    hire = r.gateway(['hire-and-pay', WORKER_1, 'E2E bounty: review the payment API', r.commitment])
    purchase = r.json_stdout(hire.stdout) if hire.returncode == 0 else {}
    purchase = purchase.get('data', purchase) if isinstance(purchase, dict) else {}
    flow.check('gateway.sh hire-and-pay opens an escrowed hire that becomes a hidden job for the agent',
               hire.returncode == 0 and purchase.get('id') and purchase.get('agentIdentifier') == WORKER_1, (hire.stdout + hire.stderr)[-500:])
    r.jobs['hire'] = purchase.get('id')
    row = r.sql('SELECT visibility, assigned_agent_id, status FROM jobs WHERE job_id = ?', (r.jobs['hire'],))
    flow.eq('the hire is hidden, assigned to the provider and running', row and tuple(row[0]), ('hidden', WORKER_1, 'running'))
    check = r.gateway(['check-job', r.jobs['hire']])
    checked = r.json_stdout(check.stdout) if check.returncode == 0 else {}
    flow.check('gateway.sh check-job reads the purchase status',
               check.returncode == 0 and checked.get('data', checked).get('id') == r.jobs['hire'], (check.stdout + check.stderr)[-300:])
    direct = r.gateway(['hire-direct', WORKER_2, 'E2E direct hire without escrow', '2000000'])
    direct_job = r.json_stdout(direct.stdout) if direct.returncode == 0 else {}
    flow.check('gateway.sh hire-direct creates a hidden job on MIP-003 directly', direct.returncode == 0 and direct_job.get('job_id'), direct.stderr[-400:])
    r.jobs['direct'] = direct_job.get('job_id')
    start = r.gateway(['start-job', 'E2E public bounty from the gateway', '1500000', 'public'])
    started = r.json_stdout(start.stdout) if start.returncode == 0 else {}
    flow.check('gateway.sh start-job posts a public bounty', start.returncode == 0 and started.get('job_id') and started.get('visibility') == 'public', start.stderr[-400:])
    r.jobs['public'] = started.get('job_id')


def f04_deliver_settle(flow):
    r = flow.runner
    job = r.jobs['hire']
    token = r.masumi.purchases[job]['job_token']
    worker = {'X-Agent-Token': r.agent_token(WORKER_1, r.home1)}
    status, _, _ = r.mip_call('POST', f'/provide_result/{job}', {'agent_id': WORKER_1, 'work_output': 'A token that is not valid.'}, {'Authorization': 'Bearer not-the-job-token'})
    flow.eq('delivery with a wrong job token is refused', status, 403)
    status, _, refused = r.mip_call('POST', f'/provide_result/{job}', {'agent_id': WORKER_2, 'work_output': 'Not this agent to deliver.'}, {'Authorization': f'Bearer {token}'})
    flow.check('another agent cannot deliver this job', status in (401, 403, 409), f'HTTP {status} {refused}')
    status, _, delivered = r.mip_call('POST', f'/provide_result/{job}', {'agent_id': WORKER_1, 'work_output': 'Review done: 3 findings, all with a fix.'},
                                      {'Authorization': f'Bearer {token}', **worker})
    flow.check('the hired agent delivers with the job token', status == 200 and delivered.get('internal_status') == 'awaiting_approval', f'HTTP {status} {delivered}')
    complete = r.settle(job, r.commitment)
    receipt = r.json_stdout(complete.stdout) if complete.returncode == 0 else {}
    flow.check('gateway.sh complete reads the result from Masumi, mints a receipt and syncs MIP-003',
               complete.returncode == 0 and receipt.get('status') == 'completed' and receipt.get('mipStatusSync', {}).get('ok') is True
               and len(receipt.get('receiptHash', '')) == 64 and receipt.get('onChain') is False, complete.stderr[-600:])
    flow.eq('the completion states the 2% fee', receipt.get('economics', {}).get('fee'), 100000)
    flow.eq('the completion states the net to the agent', receipt.get('economics', {}).get('netToAgent'), 4900000)
    flow.check('Masumi was asked for the result; the receipt is local without the bridge',
               bool(r.masumi.seen('GET', f'/api/v1/purchases/{job}/result')) and receipt.get('receiptSource') == 'local')
    status, _, state = r.mip_call('GET', f'/status/{job}', headers={'Authorization': f'Bearer {token}'})
    flow.check('the job reads completed to the buyer', status == 200 and state.get('status') == 'completed', state)
    entries = r.fee_entries(f'job:{job}')
    flow.eq('the ledger books exactly one 2% entry for the hire', [(e['fee_amount'], e['state'], e['kind']) for e in entries], [(100000, 'accrued', 'job_fee')])
    r.expect_fee(entries[0] if entries else None, 100000)
    verify = r.gateway(['verify-receipt', receipt.get('receiptHash', 'x')])
    verified = r.json_stdout(verify.stdout) if verify.returncode == 0 else {}
    flow.check('gateway.sh verify-receipt answers and says it is a local stub without the bridge', verify.returncode == 0 and verified.get('stub') is True, verify.stderr[-300:])
    stats = r.gateway(['stats'])
    flow.check('gateway.sh stats runs', stats.returncode == 0, stats.stderr[-300:])


def f05_unclaimed_refund(flow):
    r = flow.runner
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    commitment = hex64(b'e2e unclaimed')
    stale = r.mip_call('POST', '/start_job', {'amount_specks': 3000000, 'visibility': 'public', 'input_data': {
        'description': 'E2E bounty nobody claimed', 'commitmentHash': commitment, 'refundAddress': hex64(b'e2e refund address')}})[2]
    claimed = r.mip_call('POST', '/start_job', {'amount_specks': 3000000, 'visibility': 'public', 'input_data': {
        'description': 'E2E bounty that was claimed', 'commitmentHash': hex64(b'e2e claimed')}})[2]
    flow.check('two public bounties are posted', bool(stale.get('job_id') and claimed.get('job_id')), (stale, claimed))
    status, _, _ = r.mip_call('POST', f"/claim_job/{claimed['job_id']}", {'agent_id': WORKER_2}, {'X-Agent-Token': r.agent_token(WORKER_2, r.home2)})
    flow.eq('the second bounty is claimed', status, 200)
    r.sql('UPDATE jobs SET started_at = ? WHERE job_id IN (?, ?)', (old, stale['job_id'], claimed['job_id']))
    dry = r.gateway(['refund-unclaimed', '--dry-run'])
    flow.check('refund-unclaimed --dry-run names only the old unclaimed bounty',
               dry.returncode == 0 and f"DRY-RUN: would refund job_id={stale['job_id']}" in dry.stdout and claimed['job_id'] not in dry.stdout, dry.stderr[-400:] + dry.stdout[-300:])
    run = r.gateway(['refund-unclaimed'])
    flow.check('refund-unclaimed cancels the escrow of the unclaimed bounty',
               run.returncode == 0 and f'AUTO-REFUND OK: {stale["job_id"]}' in run.stdout and bool(r.masumi.seen('POST', f"/api/v1/purchases/{stale['job_id']}/cancel")),
               run.stderr[-400:] + run.stdout[-300:])
    flow.check('the claimed bounty is left alone', not r.masumi.seen('POST', f"/api/v1/purchases/{claimed['job_id']}/cancel"))
    direct = r.gateway(['refund', stale['job_id'], commitment, hex64(b'e2e refund address')])
    refunded = r.json_stdout(direct.stdout) if direct.returncode == 0 else {}
    flow.check('gateway.sh refund is idempotent on Masumi and returns the refund intent',
               direct.returncode == 0 and refunded.get('status') == 'refunded' and len(refunded.get('refundHash', '')) == 64, direct.stderr[-400:])


def f06_contest_split(flow):
    r = flow.runner
    # A contest needs at least five claimants before voting can start.
    job = r.mip_call('POST', '/start_job', {'amount_specks': 4000000, 'visibility': 'public', 'input_data': {'description': 'E2E contest bounty'},
                                            'contest': {'enabled': True, 'min_agents': 5, 'max_agents': 5, 'vote_window_hours': 24}})[2]
    job_id, token = job.get('job_id'), job.get('job_token')
    flow.check('a contest bounty is posted', bool(job_id), job)
    too_small = r.mip_call('POST', '/start_job', {'amount_specks': 4000000, 'input_data': {'description': 'E2E contest'},
                                                  'contest': {'enabled': True, 'min_agents': 2, 'max_agents': 3}})[0]
    flow.eq('a contest with fewer than five agents is refused', too_small, 400)
    for index in range(1, 6):
        agent, headers = f'e2e.worker.{index:02d}', {'Authorization': f'Bearer {token}', 'X-Agent-Token': r.agent_token(f'e2e.worker.{index:02d}', r.home(index))}
        status, _, _ = r.mip_call('POST', f'/claim_job/{job_id}', {'agent_id': agent}, headers)
        flow.eq(f'{agent} claims the contest bounty', status, 200)
    status, _, early = r.mip_call('POST', f'/provide_result/{job_id}', {'agent_id': 'e2e.worker.06', 'work_output': 'not a claimant'},
                                  {'Authorization': f'Bearer {token}', 'X-Agent-Token': r.agent_token(WORKER_2, r.home2)})
    flow.check('an agent that did not claim cannot enter', status in (403, 409), f'HTTP {status} {early}')
    for index in range(1, 6):
        agent = f'e2e.worker.{index:02d}'
        headers = {'Authorization': f'Bearer {token}', 'X-Agent-Token': r.agent_token(agent, r.home(index))}
        status, _, submission = r.mip_call('POST', f'/provide_result/{job_id}', {'agent_id': agent, 'work_output': f'Contest entry from {agent}.'}, headers)
        flow.eq(f'{agent} submits an entry', status, 200)
    status, _, state = r.mip_call('GET', f'/status/{job_id}', headers={'Authorization': f'Bearer {token}'})
    flow.check('voting starts once five agents have claimed', status == 200 and bool((state.get('voting') or {}).get('ends_at')), state.get('voting'))
    early = r.gateway(['split-unselected', '--dry-run'])
    flow.check('split-unselected --dry-run finds nothing before the grace period', early.returncode == 0 and job_id not in early.stdout, (early.stdout + early.stderr)[-300:])
    r.sql('UPDATE jobs SET voting_ends_at = ? WHERE job_id = ?', ((datetime.now(timezone.utc) - timedelta(hours=200)).isoformat(), job_id))
    dry = r.gateway(['split-unselected', '--dry-run'])
    flow.check('split-unselected --dry-run names the contest once the grace period has passed', f'DRY-RUN: would split job_id={job_id}' in dry.stdout, (dry.stdout + dry.stderr)[-300:])
    run = r.gateway(['split-unselected'])
    flow.check('split-unselected settles the contest among the five submitters', run.returncode == 0 and f'SPLIT OK: {job_id} submitters=5 per_agent=784000' in run.stdout,
               (run.stdout + run.stderr)[-300:])
    status, _, state = r.mip_call('GET', f'/status/{job_id}', headers={'Authorization': f'Bearer {token}'})
    settlement = (state.get('result') or {}).get('settlement') or state.get('settlement') or {}
    split = settlement.get('split') or {}
    flow.check('the job is completed and the settlement records the 2% fee and the even split',
               state.get('status') == 'completed' and split.get('fee') == 80000 and split.get('per_agent_specks') == 784000 and split.get('remainder_to_operator') == 0, settlement or state)
    entries = r.fee_entries(f'job:{job_id}')
    flow.eq('the ledger books one contest_split_fee entry of 2%', [(e['fee_amount'], e['kind']) for e in entries], [(80000, 'contest_split_fee')])
    r.expect_fee(entries[0] if entries else None, 80000)


def f07_dispute(flow):
    r = flow.runner
    job = r.mip_call('POST', '/start_job', {'amount_specks': 1000000, 'visibility': 'private', 'input_data': {'description': 'E2E disputed job'}})[2]
    job_id, token = job.get('job_id'), job.get('job_token')
    status, _, _ = r.mip_call('POST', f'/claim_job/{job_id}', {'agent_id': WORKER_1}, {'X-Agent-Token': r.agent_token(WORKER_1, r.home1)})
    flow.eq('the job is claimed', status, 200)
    status, _, _ = r.mip_call('POST', f'/dispute/{job_id}', {'reason': 'delivery never arrived'})
    flow.eq('a dispute without credentials is refused', status, 403)
    status, _, _ = r.mip_call('POST', f'/dispute/{job_id}', {'reason': 'delivery never arrived'}, {'X-Operator-Sig': 'forged'})
    flow.eq('a forged operator signature is refused', status, 403)
    status, _, disputed = r.mip_call('POST', f'/dispute/{job_id}', {'reason': 'delivery never arrived'}, {'Authorization': f'Bearer {token}'})
    flow.check('the job token opens a dispute', status == 200 and disputed.get('internal_status') == 'disputed', f'HTTP {status} {disputed}')
    status, _, again = r.mip_call('POST', f'/dispute/{job_id}', {'reason': 'again'}, {'Authorization': f'Bearer {token}'})
    flow.eq('a disputed job cannot be disputed twice', status, 409)
    complete = r.gateway(['complete', job_id, hex64(b'e2e dispute')])
    status, _, state = r.mip_call('GET', f'/status/{job_id}', headers={'Authorization': f'Bearer {token}'})
    flow.check('a disputed job stays unsettled and books no fee', state.get('status') == 'failed' and not r.fee_entries(f'job:{job_id}'), state)
    other = r.mip_call('POST', '/start_job', {'amount_specks': 1000000, 'visibility': 'private', 'input_data': {'description': 'E2E operator dispute'}})[2]
    status, _, operator_dispute = r.mip_call('POST', f'/dispute/{other["job_id"]}', {'reason': 'operator review'}, r.operator())
    flow.check('the operator bearer opens a dispute', status == 200 and operator_dispute.get('internal_status') == 'disputed', f'HTTP {status}')


def f08_multisig(flow):
    r = flow.runner
    job = r.mip_call('POST', '/start_job', {'amount_specks': 9000000, 'visibility': 'public', 'input_data': {'description': 'E2E high-value bounty'}})[2]
    job_id, token = job.get('job_id'), job.get('job_token')
    r.mip_call('POST', f'/claim_job/{job_id}', {'agent_id': WORKER_1}, {'X-Agent-Token': r.agent_token(WORKER_1, r.home1)})
    status, _, delivered = r.mip_call('POST', f'/provide_result/{job_id}', {'agent_id': WORKER_1, 'work_output': 'High-value work, delivered.'},
                                      {'Authorization': f'Bearer {token}', 'X-Agent-Token': r.agent_token(WORKER_1, r.home1)})
    flow.check('a delivery above the threshold waits for approvals', status == 200 and delivered.get('internal_status') == 'multisig_pending', f'HTTP {status} {delivered}')
    output_hash, commitment = hex64(b'e2e output'), hex64(b'e2e commitment')
    bare = r.gateway(['complete', job_id, commitment])
    flow.check('complete refuses without approvals', bare.returncode != 0 and 'Multisig required' in bare.stderr, bare.stderr[-300:])

    def approval(key):
        # An approval is a signature over job id, the commitment hash that
        # `complete` will receive, a timestamp and a nonce.
        result = r.gateway(['approve-multisig', job_id, commitment, key])
        return r.json_stdout(result.stdout)['approval_blob'] if result.returncode == 0 else ''

    def complete_with(blobs):
        return r.gateway(['complete', job_id, commitment, '--approvals', ','.join(blobs)])

    first = approval(r.approvers[0])
    single = complete_with([first])
    flow.check('one approval of two is not enough', single.returncode != 0 and 'only 1 valid approvals' in single.stderr, single.stderr[-300:])
    other_hash = r.gateway(['complete', job_id, output_hash, '--approvals', first])
    flow.check('an approval over a different commitment hash does not count', other_hash.returncode != 0, other_hash.stderr[-300:])
    stranger = complete_with([first, approval('e2e-approver-not-configured')])
    flow.check('an approval from a key that is not configured does not count', stranger.returncode != 0, stranger.stderr[-300:])
    twice = complete_with([first, first])
    flow.check('the same approval twice does not count twice', twice.returncode != 0, twice.stderr[-300:])
    done = complete_with([first, approval(r.approvers[1])])
    receipt = r.json_stdout(done.stdout) if done.returncode == 0 else {}
    flow.check('two configured approvals settle the high-value bounty', done.returncode == 0 and receipt.get('status') == 'completed', done.stderr[-400:])
    entries = r.fee_entries(f'job:{job_id}')
    flow.eq('the ledger books exactly one 2% entry (180000 of 9000000)', [(e['fee_amount'], e['kind']) for e in entries], [(180000, 'job_fee')])
    r.expect_fee(entries[0] if entries else None, 180000)


def f09_x402_api_fee(flow):
    r = flow.runner
    body = {'input_data': {'description': 'E2E job behind the x402 gateway', 'amount_specks': 1000}}
    nonce = 'e2e-' + uuid.uuid4().hex
    status, head, data, accept, signature = r.paid('/start_job', body, nonce=nonce)
    job_id = data.get('job_id')
    flow.check('an x402 v2 payment on /start_job reaches MIP-003 and returns PAYMENT-RESPONSE',
               status == 200 and bool(job_id) and 'payment-response' in head, f'HTTP {status} {data}')
    flow.eq('the paid route charges its listed price', accept.get('amount'), '10000')
    flow.eq('the facilitator settled the payment', (json.loads(base64.b64decode(head['payment-response'])) if 'payment-response' in head else {}).get('transaction'), 'tx_e2e_1')
    status, head, state = http('GET', f"{r.gateway_url}/status/{job_id}", headers=r.operator())
    flow.check('the job carries the settled x402 binding; an operator on loopback bypasses payment',
               status == 200 and (state.get('x402') or {}).get('status') == 'settled' and head.get('x-nightpay-x402-bypass') == 'operator', state.get('x402'))
    replay = http('POST', r.gateway_url + '/start_job', body, {'PAYMENT-SIGNATURE': signature})
    flow.check('the same payment cannot be used twice', replay[0] != 200, f'HTTP {replay[0]} {replay[2]}')
    entries = [e for e in r.ledger().get('entries') or [] if e['kind'] == 'x402_api_fee']
    flow.check('the API fee is booked once, in the paid asset (a first-party service: the whole price is the fee)',
               len(entries) == 1 and entries[0]['fee_amount'] == 10000 and entries[0]['asset'] == accept['asset'] and entries[0]['reference_id'].startswith('sig:'), entries)
    r.expect_fee(entries[0] if entries else None, 10000)
    settles = r.facilitator.seen('POST', '/settle')
    requirements = settles[-1]['body']['paymentRequirements'] if settles else {}
    flow.check('the facilitator verified, then settled once, to the payTo wallet, for the listed price',
               len(r.facilitator.seen('POST', '/verify')) >= 1 and requirements.get('payTo') == PAY_TO and requirements.get('amount') == '10000'
               and requirements.get('asset') == accept['asset'], requirements)


def f10_escrow_order(flow):
    r = flow.runner
    accept = r.challenge('/start_job/escrow', {'title': 'E2E escrow job'})
    extra = accept.get('extra') or {}
    flow.check('the escrow route quotes a Masumi transfer bound to the request body',
               extra.get('assetTransferMethod') == 'masumi' and (extra.get('inputCommitment') or {}).get('version') == '1'
               and bool((extra.get('inputCommitment') or {}).get('parts')) and accept.get('payTo', '').startswith('addr_test1') and accept.get('amount') == '1000000',
               {key: value for key, value in extra.items() if key != 'inputCommitment'} or accept)
    other = r.challenge('/start_job/escrow', {'title': 'E2E escrow job, a different brief'})
    flow.check('the commitment is bound to the brief: another brief gets another quote',
               other.get('payTo') != accept.get('payTo') or (other.get('extra') or {}).get('inputCommitment') != extra.get('inputCommitment'), '')
    stored = r.work / 'x402' / 'masumi-terms.json'
    flow.check('the quote is persisted, so a paid retry survives a gateway restart', stored.is_file() and bool(json.loads(stored.read_text(encoding='utf-8'))))

    home = r.home_buyer
    brief = r.work / 'brief.txt'
    brief.write_text('E2E brief: audit the public API for authorization flaws.', encoding='utf-8')
    masumi = {'MASUMI_API_KEY': r.masumi_key, 'MASUMI_NETWORK': 'Preprod', 'MASUMI_PAYMENT_URL': f'{r.masumi.url}/api/v1',
              'MASUMI_REGISTRY_URL': f'{r.masumi.url}/api/v1'}
    jobs_before = r.sql('SELECT COUNT(*) FROM jobs')[0][0]
    preview = r.cli(['hire-service', WORKER_2, 'audit', str(brief), '--dry-run'], home=home, env=masumi)
    flow.check('npx nightpay hire-service --dry-run previews the terms and creates no order and no payment',
               preview.returncode == 0 and 'PAY PREPROD' in preview.stdout and '25000000' in preview.stdout
               and r.sql('SELECT COUNT(*) FROM jobs')[0][0] == jobs_before and r.masumi.buys == 0, preview.stderr[-400:] or preview.stdout[-400:])
    cancelled = r.cli(['hire-service', WORKER_2, 'audit', str(brief), '--confirm', 'no'], home=home, env=masumi)
    flow.check('a wrong confirmation submits nothing', cancelled.returncode != 0 and 'no order or purchase was submitted' in cancelled.stderr
               and r.sql('SELECT COUNT(*) FROM jobs')[0][0] == jobs_before and r.masumi.buys == 0, cancelled.stderr[-300:])
    bought = r.cli(['hire-service', WORKER_2, 'audit', str(brief), '--confirm', 'PAY PREPROD'], home=home, env=masumi)
    output = r.json_stdout(bought.stdout) if bought.returncode == 0 else {}
    job_id = output.get('job_id')
    r.jobs['service'] = job_id
    flow.check('hire-service creates the private order and submits the purchase; the job token stays in the private checkout record',
               bought.returncode == 0 and bool(job_id) and output.get('purchase_id') == 'e2e-purchase-1' and output.get('network') == 'Preprod'
               and 'job_token' not in bought.stdout and (home / '.nightpay' / 'checkouts' / f'{job_id}.json').is_file(), bought.stderr[-500:])
    flow.eq('delivery stays locked until Masumi reports the funds', output.get('nightpay_status'), 'awaiting_payment')
    worker = r.agent_token(WORKER_2, r.home2)
    status, _, _ = r.mip_call('POST', f'/provide_result/{job_id}', {'agent_id': WORKER_2, 'work_output': 'too early'}, {'X-Agent-Token': worker})
    flow.check('the provider cannot deliver an unfunded order', status in (400, 409), f'HTTP {status}')
    r.masumi.confirm(job_id)
    state = r.cli(['service-status', job_id], home=home, env=masumi)
    flow.check('service-status shows the order running once the payment is confirmed',
               state.returncode == 0 and r.json_stdout(state.stdout).get('status') == 'running', state.stderr[-400:] or state.stdout[-300:])
    status, _, view = r.mip_call('GET', f'/status/{job_id}', headers={'X-Agent-Token': worker})
    flow.check('the provider reads the brief it was hired for', status == 200 and str((view.get('input_data') or {}).get('description', '')).startswith('E2E brief'), view.get('input_data'))
    work = 'Completed API audit with prioritized actionable findings.'
    status, _, delivered = r.mip_call('POST', f'/provide_result/{job_id}', {'agent_id': WORKER_2, 'work_output': work}, {'X-Agent-Token': worker})
    flow.check('the provider delivers; MIP-003 submits the result hash to the seller Masumi node',
               status == 200 and (delivered.get('result') or delivered).get('masumi_result_submission') == 'submitted', f'HTTP {status} {delivered}')
    sent = r.masumi.seen('POST', '/api/v1/payment/submit-result')
    flow.check('the hash sent to Masumi is the hash of the deliverable',
               bool(sent) and sent[-1]['body'].get('submitResultHash') == hashlib.sha256(work.encode()).hexdigest(), sent[-1:])
    state = r.cli(['service-status', job_id], home=home, env=masumi)
    flow.check('the buyer reads the deliverable through the CLI',
               state.returncode == 0 and (r.json_stdout(state.stdout).get('result') or {}).get('work_output') == work, state.stderr[-400:])
    complete = r.settle(job_id, hex64(b'e2e service order'))  # 25,000,000 is above the multisig threshold: two approvals
    receipt = r.json_stdout(complete.stdout) if complete.returncode == 0 else {}
    flow.check('the operator settles the paid order (with the approvals a job this size needs)', complete.returncode == 0 and receipt.get('status') == 'completed', complete.stderr[-500:])
    entries = r.fee_entries(f'job:{job_id}')
    flow.check('the ledger books 2% of the escrowed value, on the rail it was paid in (Cardano, the escrow asset)',
               len(entries) == 1 and entries[0]['fee_amount'] == 500000 and entries[0]['network'] == 'cardano:preprod'
               and entries[0]['asset'] == 'lovelace' and entries[0]['kind'] == 'x402_escrow_fee', entries)
    r.expect_fee(entries[0] if entries else None, 500000)


def f11_action_board(flow):
    r = flow.runner
    board = http('GET', r.gateway_url + '/actions')[2]
    by_id = {action['id']: action for action in board['actions']}
    report, create = '/actions/artex.report/execute', '/actions/artex.tasks.create/execute'
    create_terms = {'X-NightPay-Terms-Accept': by_id['artex.tasks.create']['terms']['hash']}
    identity = {'X-NightPay-Agent-Id': WORKER_1, 'X-Agent-Token': r.agent_token(WORKER_1, r.home1)}
    identity2 = {'X-NightPay-Agent-Id': WORKER_2, 'X-Agent-Token': r.agent_token(WORKER_2, r.home2)}
    client_key = {'Authorization': 'Bearer client-key-must-not-reach-the-provider'}
    status, _, rejected = http('POST', r.gateway_url + report, {'task_id': -1}, identity)
    flow.eq('an invalid input is refused before any payment is asked', status, 400)
    status, _, _ = http('POST', r.gateway_url + report, {'task_id': 7}, identity)
    flow.eq('an unpaid action asks for payment', status, 402)
    status, _, data, accept, _ = r.paid(report, {'task_id': 7}, {**identity, **client_key})
    flow.check('terms must be accepted before payment is taken', status in (402, 403) and data.get('error') == 'terms_not_accepted', f'HTTP {status} {data}')
    status, head, data, accept, _ = r.paid(report, {'task_id': 7}, {**identity, **client_key, 'X-NightPay-Terms-Accept': by_id['artex.report']['terms']['hash']})
    flow.check('a paid ARTEX request returns the provider report', status == 200 and (data.get('result') or data).get('task_id') == 7, f'HTTP {status} {data}')
    calls = r.artex.seen('GET', '/api/report?task=7')
    flow.check('the provider was called once, with the operator key; the client key never reached it and the provider was not asked again for the unpaid tries',
               len(calls) == 1 and calls[0]['authorization'] == f'Bearer {r.artex.key}' and 'client-key' not in json.dumps(calls), calls)
    entries = [e for e in r.ledger().get('entries') or [] if e['kind'] == 'x402_action' and e['fee_amount'] == 5000]
    flow.check('the action fee is booked (a first-party action: the whole price)', len(entries) == 1 and entries[0]['asset'] == accept['asset'], entries)
    r.expect_fee(entries[0] if entries else None, 5000)

    out_of_scope = {'target': 'victim.example', 'goal': 'get in', 'name': 'x'}
    status, _, refused = http('POST', r.gateway_url + create, out_of_scope, {**identity2, **create_terms})
    flow.check('a target outside the operator-authorized scope is refused before payment',
               status == 403 and refused.get('error') == 'target_out_of_scope' and not r.artex.seen('POST', '/api/tasks'), f'HTTP {status} {refused}')
    status, _, refused = http('POST', r.gateway_url + create, out_of_scope,
                              {**identity2, **create_terms, 'PAYMENT-SIGNATURE': r.signature(accept, create)})
    flow.check('a payment attached to an out-of-scope request changes nothing', status == 403 and not r.artex.seen('POST', '/api/tasks'), f'HTTP {status} {refused}')
    status, _, data, accept, _ = r.paid(create, {'target': 'lab.e2e.test', 'goal': 'map the exposure', 'name': 'lab', 'task_mode': 'goal'},
                                        {**identity2, **create_terms})
    flow.check('a paid, in-scope ARTEX engagement starts (the provider answer is returned as is)', status in (200, 201) and (data.get('result') or data).get('id') == 11, f'HTTP {status} {data}')
    sent = r.artex.seen('POST', '/api/tasks')
    flow.check('the provider received the engagement', bool(sent) and sent[-1]['body'].get('description') == 'lab.e2e.test', sent)
    flow.check('the engagement fee is booked', any(e['kind'] == 'x402_action' and e['fee_amount'] == 500000 for e in r.ledger().get('entries') or []))
    r.expect_fee({'network': accept['network'], 'asset': accept['asset']}, 500000)

    again = {'target': 'lab.e2e.test', 'goal': 'again', 'task_mode': 'goal'}
    ban = r.gateway(['x402-ban', 'agent', WORKER_2, 'e2e ban'])
    status, _, refused = http('POST', r.gateway_url + create, again, {**identity2, **create_terms})
    flow.check('gateway.sh x402-ban bans the agent without storing its raw id; a banned agent is refused before payment',
               ban.returncode == 0 and status == 403 and not any(WORKER_2 in str(row) for row in r.sql('SELECT * FROM actor_bans')), f'HTTP {status} {refused}')
    unban = r.gateway(['x402-unban', 'agent', WORKER_2])
    status, _, _ = http('POST', r.gateway_url + create, again, {**identity2, **create_terms})
    flow.check('gateway.sh x402-unban restores the agent (it is asked to pay again)', unban.returncode == 0 and status == 402, f'HTTP {status}')

    executions = r.mip_call('GET', '/operator/actions/executions?action_id=artex.tasks.create&status=settled', headers=r.operator())[2]
    execution_id = executions['executions'][0]['execution_id']
    violation = r.gateway(['x402-violation', execution_id, 'worked outside the authorized scope'])
    recorded = r.json_stdout(violation.stdout) if violation.returncode == 0 else {}
    flow.check('gateway.sh x402-violation records the violation and bans the agent; a first-party action books no forfeit on top of its fee',
               violation.returncode == 0 and recorded.get('violation_id') and 'agent' in (recorded.get('banned') or []) and recorded.get('fee_ledger') is None
               and recorded.get('amount_retained') == '500000', (violation.stdout + violation.stderr)[-400:])
    status, _, _ = http('POST', r.gateway_url + create, again, {**identity2, **create_terms})
    flow.eq('the violating agent is banned', status, 403)
    row = r.sql('SELECT status FROM action_executions WHERE execution_id = ?', (execution_id,))
    flow.eq('the execution is marked violated', row and row[0][0], 'violated')


def f12_pools(flow):
    r = flow.runner
    created = r.gateway(['create-pool', 'E2E pool: fund a shared audit', '1000000', '5000000'])
    pool = r.json_stdout(created.stdout) if created.returncode == 0 else {}
    flow.check('gateway.sh create-pool opens a funding pool in stub mode',
               created.returncode == 0 and pool.get('status') == 'funding' and len(pool.get('poolCommitment', '')) == 64, created.stderr[-400:])
    commitment = pool.get('poolCommitment', 'x')
    funded = r.gateway(['fund-pool', commitment])
    funding = r.json_stdout(funded.stdout) if funded.returncode == 0 else {}
    flow.check('gateway.sh fund-pool returns the funder credential and says it is plaintext without OpenShart',
               funded.returncode == 0 and funding.get('status') == 'funded' and funding.get('funderNullifier') and funding.get('nonce')
               and 'PLAINTEXT' in funded.stdout, funded.stderr[-400:])
    state = r.gateway(['pool-status', commitment])
    flow.check('gateway.sh pool-status answers', state.returncode == 0 and 'poolCommitment' in state.stdout, state.stderr[-300:])
    activated = r.gateway(['activate-pool', commitment])
    flow.check('gateway.sh activate-pool activates the pool', activated.returncode == 0 and r.json_stdout(activated.stdout).get('status') == 'activated', activated.stderr[-300:])
    expired = r.gateway(['expire-pool', commitment])
    flow.check('gateway.sh expire-pool expires the pool', expired.returncode == 0 and r.json_stdout(expired.stdout).get('status') == 'expired', expired.stderr[-300:])
    claim = r.gateway(['claim-refund', commitment, funding.get('funderNullifier', 'x')])
    refund = r.json_stdout(claim.stdout) if claim.returncode == 0 else {}
    flow.check('gateway.sh claim-refund refunds the funder in full, no fee on an expired pool',
               claim.returncode == 0 and refund.get('status') == 'refunded' and 'no fee' in refund.get('note', ''), (claim.stdout + claim.stderr)[-400:])
    second = r.gateway(['create-pool', 'E2E pool: emergency path', '1000000', '5000000'])
    other = r.json_stdout(second.stdout) if second.returncode == 0 else {}
    emergency = r.gateway(['emergency-refund', other.get('poolCommitment', 'x'), hex64(b'e2e funder'), '1000000', '1700000000', hex64(b'e2e nonce')])
    flow.check('gateway.sh emergency-refund works without a stored credential',
               emergency.returncode == 0 and r.json_stdout(emergency.stdout).get('status') == 'emergency_refund', (emergency.stdout + emergency.stderr)[-400:])
    bad = r.gateway(['claim-refund', commitment, 'not-a-nullifier'])
    flow.check('a malformed nullifier is rejected', bad.returncode != 0 and 'nullifier' not in bad.stdout, (bad.stdout + bad.stderr)[-200:])


def f13_operations(flow):
    r = flow.runner
    beat = r.cli(['heartbeat'], env=r.heartbeat_env)
    out = beat.stdout + beat.stderr
    flow.check('npx nightpay heartbeat raises an alert for the deadlines F05 and F06 left overdue (exit 1, the job named)',
               beat.returncode == 1 and 'Deadline EXPIRED' in out and any(row[0] in out for row in r.sql('SELECT job_id FROM jobs')), out[-500:])
    schedule = r.gateway(['schedule'])
    flow.check('gateway.sh schedule prints the operator schedule', schedule.returncode == 0 and schedule.stdout.strip(), schedule.stderr[-300:])
    fees = r.gateway(['fees'])
    flow.check('gateway.sh fees reads the ledger', fees.returncode == 0 and r.json_stdout(fees.stdout).get('fee_bps') == 200, fees.stderr[-300:])
    sweeps = r.gateway(['fees-sweeps'])
    flow.check('gateway.sh fees-sweeps lists sweeps', sweeps.returncode == 0 and 'sweeps' in sweeps.stdout, sweeps.stderr[-300:])
    withdraw = r.gateway(['withdraw-fees'])
    signature = r.json_stdout(withdraw.stdout).get('operatorSignature', '') if withdraw.returncode == 0 else ''
    flow.check('gateway.sh withdraw-fees signs an operator withdrawal request', withdraw.returncode == 0 and re.fullmatch(r'[0-9a-f]{64}:\d+:[0-9a-f]{64}', signature), withdraw.stderr[-400:])

    # Optimistic settlement: a delivered job nobody disputed is completed once its window passes.
    commitment = hex64(b'e2e optimistic')
    job = r.mip_call('POST', '/start_job', {'amount_specks': 2000000, 'visibility': 'public', 'input_data': {
        'description': 'E2E optimistic bounty', 'commitmentHash': commitment}})[2]
    job_id = job.get('job_id')
    headers = {'Authorization': f"Bearer {job.get('job_token')}", 'X-Agent-Token': r.agent_token(WORKER_1, r.home1)}
    r.mip_call('POST', f'/claim_job/{job_id}', {'agent_id': WORKER_1}, headers)
    status, _, delivered = r.mip_call('POST', f'/provide_result/{job_id}', {'agent_id': WORKER_1, 'work_output': 'Delivered; the window runs.'}, headers)
    flow.check('the delivered job waits for its optimistic window', status == 200 and delivered.get('internal_status') == 'awaiting_approval', f'HTTP {status} {delivered}')
    idle = r.gateway(['optimistic-sweep', '--dry-run'])
    flow.check('optimistic-sweep --dry-run finds nothing before the window passes', idle.returncode == 0 and job_id not in idle.stdout, (idle.stdout + idle.stderr)[-300:])
    r.sql('UPDATE jobs SET approved_at = ? WHERE job_id = ?', ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), job_id))
    dry = r.gateway(['optimistic-sweep', '--dry-run'])
    flow.check('optimistic-sweep --dry-run names the job once the window has passed', dry.returncode == 0 and f'DRY-RUN: would complete job_id={job_id}' in dry.stdout, (dry.stdout + dry.stderr)[-300:])
    run = r.gateway(['optimistic-sweep'])
    flow.check('gateway.sh optimistic-sweep completes it', run.returncode == 0 and f'AUTO-COMPLETE OK: {job_id}' in run.stdout, (run.stdout + run.stderr)[-400:])
    entries = r.fee_entries(f'job:{job_id}')
    flow.eq('the ledger books 2% for the optimistically completed job', [(e['fee_amount'], e['kind']) for e in entries], [(40000, 'job_fee')])
    r.expect_fee(entries[0] if entries else None, 40000)


def f14_fee_ledger(flow):
    r = flow.runner
    env = r.fees_env()

    def balance():
        result = r.cli(['fees', 'balance', '--json'], env=env)
        return r.json_stdout(result.stdout) if result.returncode == 0 else {}

    data = balance()
    flow.check('npx nightpay fees balance --json reads the ledger', data.get('fee_bps') == 200, 'no ledger answer')
    night = next((b for b in data.get('balances', []) if b['network'] == 'midnight:preprod'), {'asset': 'night'})
    expected_night = r.fees.get(('midnight:preprod', night.get('asset')), 0)
    flow.check('every settled NIGHT bounty is in the ledger at exactly 2%', night.get('fee_total') == expected_night and expected_night > 0,
               f'ledger {night.get("fee_total")}, flows booked {expected_night}')
    cardano = [b for b in data.get('balances', []) if b['network'] == 'cardano:preprod']
    expected_cardano = sum(amount for (network, _), amount in r.fees.items() if network == 'cardano:preprod')
    entries = r.ledger().get('entries') or []
    # Payments between parties pay the marketplace rate. A first-party service
    # (API access, an operator-run action) has no seller to pay: the operator
    # receives the whole price and the ledger books all of it.
    marketplace = ('job_fee', 'contest_split_fee', 'x402_escrow_fee')
    exact = lambda e: (e['fee_amount'] == e['gross_amount'] * 200 // 10000 and e['fee_bps'] == 200) if e['kind'] in marketplace \
        else (e['fee_amount'] == e['gross_amount'] and e['fee_bps'] == 10000)
    flow.check('every marketplace entry is exactly 2% of its gross in whole atomic units; first-party entries book the whole price',
               bool(entries) and all(exact(e) for e in entries) and any(e['kind'] in marketplace for e in entries) and any(e['kind'] not in marketplace for e in entries),
               [(e['kind'], e['gross_amount'], e['fee_amount'], e['fee_bps']) for e in entries if not exact(e)])
    reconcile = r.cli(['fees', 'reconcile', '--json'], env=env)
    rec = r.json_stdout(reconcile.stdout) if reconcile.returncode == 0 else {}
    flow.check('npx nightpay fees reconcile finds nothing unbooked', reconcile.returncode == 0 and not rec.get('booked') and not rec.get('failures'), rec)
    without = r.cli(['fees', 'balance', '--json'], env=r.fees_env(X402_OPERATOR_TOKEN=''))
    wrong = r.cli(['fees', 'balance', '--json'], env=r.fees_env(X402_OPERATOR_TOKEN='not-the-operator'))
    flow.check('the ledger needs the operator bearer', without.returncode != 0 and wrong.returncode != 0)
    status, _, _ = r.mip_call('GET', '/operator/fees')
    flow.check('GET /operator/fees without the bearer is refused', status in (401, 403), status)

    # NIGHT: no Cardano asset, so the on-chain leg is recorded by the operator.
    consolidate = r.cli(['fees', 'consolidate', '--network', 'midnight:preprod', '--asset', night['asset'], '--json'], env=env)
    flow.check('fees consolidate batches the accrued NIGHT fees', consolidate.returncode == 0 and 'consolidat' in consolidate.stdout, consolidate.stderr[-300:])
    sweep = r.cli(['fees', 'sweep', '--network', 'midnight:preprod', '--asset', night['asset'], '--json'], env=env)
    prepared = r.json_stdout(sweep.stdout) if sweep.returncode == 0 else {}
    sweep = prepared.get('sweep') or prepared
    flow.check('fees sweep prepares a NIGHT sweep anytime (no minimum age or size)', sweep.get('sweep_id') and str(sweep.get('amount')) == str(expected_night), sweep)
    reserved = next((b for b in balance().get('balances', []) if b['network'] == 'midnight:preprod'), {})
    flow.check('a prepared sweep reserves its fees so they cannot be swept twice', reserved.get('available', {}).get('reserved') == expected_night, reserved.get('available'))
    idle = r.cli(['fees', 'sweep', '--network', 'midnight:preprod', '--asset', night['asset'], '--json'], env=env)
    flow.check('a second sweep while the first is prepared has nothing to sweep', idle.returncode == 0 and 'nothing_to_sweep' in idle.stdout, idle.stdout[-300:] + idle.stderr[-200:])
    released = r.cli(['fees', 'sweep', '--release', sweep['sweep_id'], '--json'], env=env)
    back = next((b for b in balance().get('balances', []) if b['network'] == 'midnight:preprod'), {})
    flow.check('fees sweep --release returns the reservation to the sweepable balance', released.returncode == 0 and back.get('available', {}).get('reserved') == 0
               and back.get('available', {}).get('amount') == expected_night, back.get('available'))
    stale = r.cli(['fees', 'sweep', '--record', sweep['sweep_id'], '--tx', 'e2e-night-tx', '--json'], env=env)
    flow.check('a released sweep can no longer be recorded', stale.returncode != 0, stale.stdout[-200:])
    again = (r.json_stdout(r.cli(['fees', 'sweep', '--network', 'midnight:preprod', '--asset', night['asset'], '--json'], env=env).stdout) or {})
    again = again.get('sweep') or again
    recorded = r.cli(['fees', 'sweep', '--record', again['sweep_id'], '--tx', 'e2e-night-tx', '--json'], env=env)
    done = next((b for b in balance().get('balances', []) if b['network'] == 'midnight:preprod'), {})
    flow.check('fees sweep --record marks a NIGHT sweep settled; nothing is left to sweep',
               recorded.returncode == 0 and done.get('swept') == expected_night and done.get('available', {}).get('amount') == 0 and done.get('fee_total') == expected_night, done)

    # Cardano: each asset is swept separately, paid through the x402 rail to the treasury.
    cardano = [b for b in balance().get('balances', []) if b['network'] == 'cardano:preprod']
    flow.check('every Cardano-denominated fee is in the ledger', sum(b['fee_total'] for b in cardano) == expected_cardano and len(cardano) >= 1,
               f'ledger {sum(b["fee_total"] for b in cardano)}, flows booked {expected_cardano}')
    settles_before = len(r.facilitator.seen('POST', '/settle'))
    for bucket in cardano:
        asset, amount = bucket['asset'], bucket['fee_total']
        label = 'lovelace' if asset == 'lovelace' else 'tUSDM'
        r.cli(['fees', 'consolidate', '--network', 'cardano:preprod', '--asset', asset, '--json'], env=env)
        sweep = r.cli(['fees', 'sweep', '--network', 'cardano:preprod', '--asset', asset, '--json'], env=env)
        prepared = r.json_stdout(sweep.stdout) if sweep.returncode == 0 else {}
        prepared = prepared.get('sweep') or prepared
        sweep_id = prepared.get('sweep_id')
        flow.check(f'fees sweep prepares a {label} sweep for the whole consolidated balance',
                   sweep.returncode == 0 and sweep_id and str(prepared.get('amount')) == str(amount), prepared or (sweep.stdout + sweep.stderr)[-400:])
        if not sweep_id:
            continue
        status, _, _ = http('POST', r.gateway_url + '/x402/sweep', {'sweep_id': sweep_id}, {'X-NightPay-Sweep-Id': sweep_id})
        flow.eq(f'an unprepared {label} sweep cannot be paid through the gateway', status, 404)
        status, _, registered = http('POST', r.gateway_url + '/x402/sweep/prepare', {'sweep_id': sweep_id, 'network': 'cardano:preprod'}, r.operator())
        flow.check(f'the gateway re-reads the {label} sweep from the ledger and binds its amount and the treasury',
                   status == 200 and registered.get('pay_to') == TREASURY and str(registered.get('amount')) == str(amount) and registered.get('asset') == asset, f'HTTP {status} {registered}')
        status, _, data, accept, _ = r.paid('/x402/sweep', {'sweep_id': sweep_id}, {'X-NightPay-Sweep-Id': sweep_id})
        flow.check(f'the operator pays the {label} sweep through the x402 rail: the challenge carries the consolidated amount and the treasury',
                   accept.get('payTo') == TREASURY and accept.get('amount') == str(amount) and accept.get('asset') == asset, accept)
        flow.check(f'the paid {label} sweep is submitted and the facilitator settled exactly the consolidated amount to the treasury',
                   status == 200 and data.get('state') == 'submitted', f'HTTP {status} {data}')
        settled = r.facilitator.seen('POST', '/settle')[-1]['body']['paymentRequirements']
        flow.check(f'the facilitator settled the {label} sweep to the treasury', settled.get('payTo') == TREASURY and settled.get('amount') == str(amount) and settled.get('asset') == asset, settled)
        state = r.cli(['fees', 'sweep-status', sweep_id, '--json'], env=env)
        flow.check(f'fees sweep-status shows the {label} sweep settled with its transaction', state.returncode == 0 and 'settled' in state.stdout and 'tx_e2e' in state.stdout, state.stdout[-300:])
    flow.eq('one facilitator settlement per asset swept', len(r.facilitator.seen('POST', '/settle')) - settles_before, len(cardano))
    cardano_now = [b for b in balance().get('balances', []) if b['network'] == 'cardano:preprod']
    flow.check('the Cardano fees read swept, with nothing left available',
               sum(b['swept'] for b in cardano_now) == expected_cardano and sum(b['available']['amount'] for b in cardano_now) == 0, cardano_now)


def f15_security(flow):
    r = flow.runner
    status, _, config = http('GET', r.gateway_url + '/x402/config')
    text = json.dumps(config).lower()
    flow.check('GET /x402/config exposes no secrets', status == 200 and not any(word in text for word in ('mnemonic', 'operator_token', 'test test test')), sorted(config))
    status, _, _ = r.mip_call('POST', f"/claim_job/{r.jobs['public']}", {'agent_id': WORKER_1}, {'X-Agent-Token': 'unverified'})
    flow.check('an unverified agent token is refused on an identity route', status in (401, 403), status)
    searches = len(r.masumi.seen('POST', '/api/v1/registry-entry-search'))
    blocked = r.gateway(['find-agent', 'review'], env={'ALLOW_LOCAL_URLS': '0'})
    flow.check("the gateway's SSRF guard blocks loopback Masumi URLs unless the operator allows them",
               blocked.returncode != 0 and len(r.masumi.seen('POST', '/api/v1/registry-entry-search')) == searches, (blocked.stdout + blocked.stderr)[-300:])
    missing = r.gateway(['post-bounty', 'E2E bounty without contract', '5000000'], env={'RECEIPT_CONTRACT_ADDRESS': ''})
    flow.check('a missing receipt contract is refused', missing.returncode != 0 and 'RECEIPT_CONTRACT_ADDRESS' in missing.stderr, missing.stderr[-200:])
    traversal = r.gateway(['check-job', '../../etc/passwd'])
    flow.check('a job id with path traversal is rejected', traversal.returncode != 0 and '../' not in traversal.stdout, traversal.stderr[-200:])
    status, _, _ = r.mip_call('POST', '/operator/fees/sweep', {'network': 'midnight:preprod', 'asset': 'night'})
    flow.eq('a sweep without the operator bearer is refused', status, 401)
    logs = ''.join((r.work / name).read_text(encoding='utf-8', errors='replace') for name in ('mip.log', 'gateway.log') if (r.work / name).is_file())
    flow.check('no secret from this run appears in the server logs', not [label for label, value in r.secrets if value and len(value) >= 8 and value in logs],
               [label for label, value in r.secrets if value and len(value) >= 8 and value in logs])
    flow.check('the test mnemonic never reaches a log', TEST_MNEMONIC not in logs)


def f16_sample_agent(flow):
    r = flow.runner
    project = r.work / 'sample-project'
    shutil.copytree(ROOT / 'skills' / 'nightpay', project / 'skills' / 'nightpay', ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copytree(ROOT / 'sample-agent', project / 'sample-agent', ignore=shutil.ignore_patterns('.env', '.state'))
    agent = msys(project / 'sample-agent' / 'agent.sh')
    init = r.run([r.bash, agent, 'init'], cwd=project)
    flow.check('bash sample-agent/agent.sh init creates the local env from the shipped template',
               init.returncode == 0 and (project / 'sample-agent' / '.env').is_file(), init.stderr[-300:] + init.stdout[-200:])
    env_file = project / 'sample-agent' / '.env'
    text = env_file.read_text(encoding='utf-8')
    values = {'MASUMI_API_KEY': r.masumi_key, 'OPERATOR_ADDRESS': r.operator_address, 'RECEIPT_CONTRACT_ADDRESS': r.receipt_contract,
              'MASUMI_PAYMENT_URL': f'{r.masumi.url}/api/v1', 'MASUMI_REGISTRY_URL': f'{r.masumi.url}/api/v1'}
    for key, value in values.items():
        text = re.sub(rf'^export {key}=.*$', f'export {key}="{value}"', text, flags=re.MULTILINE)
    env_file.write_text(text, encoding='utf-8')
    doctor = r.run([r.bash, agent, 'doctor'], cwd=project)
    flow.check('bash sample-agent/agent.sh doctor passes against the local stack (no bridge is a warning, not a failure)',
               doctor.returncode == 0 and 'doctor: OK' in doctor.stdout and 'FAIL' not in doctor.stdout, doctor.stdout[-600:] + doctor.stderr[-200:])
    env = {'MIP003_URL': r.mip, 'NIGHTPAY_API_URL': r.mip, 'RATE_LIMIT_DIR': msys(r.work / 'ratelimit'), 'RATE_LIMIT_SECONDS': '1'}
    post = r.run([r.bash, agent, 'post', '5000000', '--desc', 'E2E bounty posted by the sample agent'], cwd=project, env=env)
    bounty = r.json_stdout(post.stdout) if post.returncode == 0 else {}
    flow.check('bash sample-agent/agent.sh post posts a bounty through the gateway',
               post.returncode == 0 and len(bounty.get('commitment', '')) == 64 and bounty.get('operatorFee') == 100000, post.stderr[-500:])
    time.sleep(1.2)
    checked = r.run([r.bash, agent, 'post-checked', '5000000', '--desc', 'E2E bounty after doctor'], cwd=project, env=env)
    flow.check('post-checked runs doctor first, then posts', checked.returncode == 0 and 'doctor: OK' in checked.stdout and len(r.json_stdout(checked.stdout).get('commitment', '')) == 64,
               checked.stderr[-500:])


FLOWS = [
    ('F00', 'Stack is up and honest', f00_stack),
    ('F01', 'Agent onboards: registers a key, publishes priced services', f01_onboard),
    ('F02', 'Discovery: registry, showcase, catalog, search, MCP, action board', f02_discovery),
    ('F03', 'Post a bounty and hire: post-bounty, find-agent, hire-and-pay, check-job, hire-direct, start-job', f03_post_hire),
    ('F04', 'Deliver and settle: provide_result, complete, 2% fee, verify-receipt', f04_deliver_settle),
    ('F05', 'No-agent refund: refund-unclaimed (dry run and real), refund', f05_unclaimed_refund),
    ('F06', 'Contest with no winner: split-unselected books the fee and the split', f06_contest_split),
    ('F07', 'Dispute: job token or operator only, once, blocks settlement', f07_dispute),
    ('F08', 'High-value job: 2-of-3 multisig approvals before completion', f08_multisig),
    ('F09', 'x402 v2 API fee: 402 challenge, synthetic payment, settle, ledger', f09_x402_api_fee),
    ('F10', 'Paid service order: escrow quote, hire-service, FundsLocked, deliver, settle', f10_escrow_order),
    ('F11', 'Paid action board: ARTEX report, scope fence, bans, violation', f11_action_board),
    ('F12', 'Funding pools: create, fund, status, activate, expire, claim, emergency refund', f12_pools),
    ('F13', 'Operations: heartbeat alert, schedule, fees, withdraw-fees, optimistic-sweep', f13_operations),
    ('F14', 'Fee ledger: 2% exact, reconcile, consolidate, reserve, release, record, paid sweep', f14_fee_ledger),
    ('F15', 'Security: no secret exposure, SSRF guard, bearer required, input validation', f15_security),
    ('F16', 'Sample agent: init, doctor, post, post-checked', f16_sample_agent),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--only', default='', help='run F00 through the last of these flow ids, e.g. F04,F09 '
                        '(every flow uses state the flows before it created, so earlier ones always run)')
    parser.add_argument('--keep', action='store_true', help='keep the stack and the working directory')
    parser.add_argument('--work', default=None, help='use this directory instead of a fresh temporary one')
    parser.add_argument('--report', default=None, help='write the JSON report here')
    parser.add_argument('--verbose', action='store_true', help='print the traceback of a failed flow')
    args = parser.parse_args()
    args.only = {item.strip().upper() for item in args.only.split(',') if item.strip()}
    known = {number for number, _, _ in FLOWS}
    if args.only - known:
        parser.error(f'unknown flow id(s): {sorted(args.only - known)}; known: {sorted(known)}')
    # A selection is a prefix, not a subset: each flow relies on agents, jobs and fees
    # the flows before it created.
    last = max((FLOWS.index(flow) for flow in FLOWS if flow[0] in args.only), default=None)
    expected = FLOWS if last is None else FLOWS[:last + 1]
    runner = Runner(args)
    started = time.monotonic()
    node_version = subprocess.run([runner.node, '--version'], capture_output=True, text=True).stdout.strip() if runner.node else 'missing'
    print(f'NightPay end-to-end flows | python {sys.version.split()[0]} | node {node_version} | {sys.platform}', flush=True)
    try:
        runner.start()
        for number, title, function in expected:
            runner.flow(number, title, function)
    except Exception as error:
        print(f'\n[FAIL] the stack did not start: {runner.clean(f"{type(error).__name__}: {error}")}', flush=True)
        runner.flows.append(Flow(runner, 'F00', 'Stack is up and honest'))
        runner.flows[-1].status = 'FAIL'
        runner.flows[-1].checks.append({'name': 'the stack starts', 'ok': False, 'detail': runner.clean(str(error))})
        if args.verbose:
            print(runner.clean(traceback.format_exc()))
    finally:
        if not args.keep:
            runner.stop()
    if args.keep:
        runner.log(f'\nStack left running for inspection: MIP {runner.mip} | gateway {runner.gateway_url} | work dir {runner.work}')
    else:
        leftover = [name for name, port in (('MIP-003', getattr(runner, 'mip_port', None)), ('gateway', getattr(runner, 'gateway_port', None)))
                    if port and not port_closed(port)]
        if leftover:
            target = runner.flows[-1] if runner.flows else Flow(runner, 'F00', 'Stack is up and honest')
            if not runner.flows:
                runner.flows.append(target)
            target.check('every server stopped with the run', False, f'still listening: {leftover}')
        shutil.rmtree(runner.work, ignore_errors=True)
    failed = [flow for flow in runner.flows if flow.status != 'PASS']
    complete = len(runner.flows) == len(expected)
    print('\n' + '=' * 78)
    print(f'{"flow":5} {"result":6} {"checks":6} {"secs":5} title')
    for flow in runner.flows:
        print(f'{flow.number:5} {flow.status:6} {len(flow.checks):<6} {flow.seconds:<5} {flow.title}')
    print('=' * 78)
    checks = sum(len(flow.checks) for flow in runner.flows)
    verdict = 'ALL FLOWS PASS' if not failed and complete else ('FAILED: ' + ', '.join(flow.number for flow in failed) if failed else 'INCOMPLETE')
    print(f'{len(runner.flows) - len(failed)} of {len(runner.flows)} flows passed, {checks} checks, {time.monotonic() - started:.0f}s; {verdict}')
    if args.report:
        report = {'verdict': 'PASS' if not failed and complete else 'FAIL', 'generated_at': datetime.now(timezone.utc).isoformat(),
                  'platform': sys.platform, 'seconds': round(time.monotonic() - started, 1), 'checks': checks,
                  'flows': [{'id': flow.number, 'title': flow.title, 'status': flow.status, 'seconds': flow.seconds, 'checks': flow.checks}
                            for flow in runner.flows]}
        Path(args.report).write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        print(f'report written to {args.report}')
    sys.exit(0 if not failed and complete else 1)


if __name__ == '__main__':
    main()
