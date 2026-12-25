#!/usr/bin/env python3
"""100k-agent load test against a real MIP-003 process.

Every request goes over HTTP to a server started from the production wrapper
(`skills/nightpay/scripts/mip003-server.sh`) with production admission
settings. Nothing is written to the database directly: agents register with
their own Ed25519 keys, publish profiles, discover, and run whole job
lifecycles (post, contested claim, deliver, settle). Afterwards the database is
read to prove nothing was lost or written twice.

    python test/load-100k.py                      # full run: 100,000 agents
    python test/load-100k.py --quick              # calibration run, ~1 minute
    python test/load-100k.py --agents 100000 --jobs 5000 --report docs/LOAD_TEST_100K.json

Exit status is 0 only when every correctness check passes and no request
failed unexpectedly.
"""
import argparse
import http.client
import json
import os
import platform
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOST = '127.0.0.1'
OPERATOR = 'load-test-operator-' + 'f' * 49
CAPABILITIES = [
    'summarize', 'translate', 'code-review', 'data-cleaning', 'web-research', 'qa-testing',
    'sql', 'python', 'typescript', 'writing', 'proofreading', 'transcription', 'scraping',
    'classification', 'extraction', 'rerank', 'embedding', 'fact-check', 'citation', 'ocr',
]
TERMS = ['nightpay', 'bounty', 'escrow', 'midnight', 'cardano', 'masumi', 'agent', 'marketplace']


def msys_bash_and_script():
    """Git Bash on Windows needs a POSIX path to the wrapper."""
    script = ROOT / 'skills' / 'nightpay' / 'scripts' / 'mip003-server.sh'
    if os.name != 'nt':
        return 'bash', str(script)
    drive, rest = os.path.splitdrive(str(script))
    return (os.environ.get('BASH_BIN') or r'C:\Program Files\Git\usr\bin\bash.exe',
            '/' + drive[0].lower() + rest.replace('\\', '/'))


def free_port():
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


class Client:
    """One keep-alive HTTP/1.1 connection per thread."""

    def __init__(self, port):
        self.port = port
        self.local = threading.local()

    def _conn(self):
        conn = getattr(self.local, 'conn', None)
        if conn is None:
            conn = self.local.conn = http.client.HTTPConnection(HOST, self.port, timeout=120)
        return conn

    def request(self, method, path, body=None, headers=None):
        head = {'Accept': 'application/json'}
        data = None
        if body is not None:
            head['Content-Type'] = 'application/json'
            data = json.dumps(body).encode()
        head.update(headers or {})
        for attempt in (0, 1):
            conn = self._conn()
            try:
                conn.request(method, path, body=data, headers=head)
                response = conn.getresponse()
                raw = response.read()
                try:
                    payload = json.loads(raw) if raw else {}
                except ValueError:
                    payload = {'_raw': raw[:200].decode('utf-8', 'replace')}
                return response.status, payload
            except (http.client.HTTPException, ConnectionError, socket.timeout, OSError):
                self.local.conn = None
                try:
                    conn.close()
                except OSError:
                    pass
                if attempt:
                    raise
        raise RuntimeError('unreachable')


class Recorder:
    """Per-process latency samples (microseconds) and error counts by kind."""

    def __init__(self):
        self.lat = defaultdict(list)
        self.lock = threading.Lock()
        self.errors = []            # unexpected answers
        self.status = Counter()     # (kind, status) -> n

    def note(self, kind, status, ok, path, detail=None):
        with self.lock:
            self.status[f'{kind}:{status}'] += 1
            if not ok:
                self.errors.append([kind, status, path, str(detail)[:200]])

    def timed(self, kind):
        return _Timed(self, kind)

    def dump(self):
        return {'lat': dict(self.lat), 'errors': self.errors[:200], 'status': dict(self.status),
                'error_count': len(self.errors)}


class _Timed:
    def __init__(self, recorder, kind):
        self.recorder, self.kind = recorder, kind

    def __enter__(self):
        self.start = time.perf_counter()
        return self

    def __exit__(self, *exc):
        micros = int((time.perf_counter() - self.start) * 1_000_000)
        if exc[0] is None:
            with self.recorder.lock:
                self.recorder.lat[self.kind].append(micros)
        return False


def agent_id(index):
    return f'load.agent.{index:06d}'


# ─── worker entry points ─────────────────────────────────────────────────────

def worker_register(args):
    plan = json.loads(Path(args.plan).read_text())
    client, rec = Client(args.port), Recorder()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    tokens = {}
    started = time.perf_counter()
    for index in range(plan['start'], plan['end']):
        aid = agent_id(index)
        key = Ed25519PrivateKey.generate()
        public = key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        with rec.timed('agent_challenge') as t:
            status, challenge = client.request('POST', '/agent/challenge', {'agent_id': aid})
        ok = status == 200 and 'challenge' in challenge
        rec.note('agent_challenge', status, ok, aid, challenge)
        if not ok:
            continue
        signature = key.sign(challenge['challenge'].encode()).hex()
        with rec.timed('agent_verify') as t:
            status, verified = client.request('POST', '/agent/verify', {
                'challenge_id': challenge['challenge_id'], 'agent_id': aid,
                'public_key_hex': public, 'signature_hex': signature})
        ok = status == 200 and verified.get('verified') is True and verified.get('agent_token')
        rec.note('agent_verify', status, ok, aid, verified)
        if not ok:
            continue
        token = verified['agent_token']
        caps = CAPABILITIES[index % len(CAPABILITIES):index % len(CAPABILITIES) + 3] or CAPABILITIES[:3]
        with rec.timed('agent_profile') as t:
            status, profile = client.request('POST', '/agent/profile', {
                'agent_id': aid, 'name': f'Agent {index:06d}',
                'description': f'Load-test agent {index:06d} offering {", ".join(caps)} on NightPay.',
                'capabilities': caps}, headers={'X-Agent-Token': token})
        rec.note('agent_profile', status, status == 200 and profile.get('agent_id') == aid, aid, profile)
        if index < plan['token_need']:
            tokens[aid] = token
    Path(args.out).write_text(json.dumps({
        **rec.dump(), 'tokens': tokens, 'seconds': time.perf_counter() - started,
        'registered': plan['end'] - plan['start']}))


def worker_workload(args):
    plan = json.loads(Path(args.plan).read_text())
    tokens = json.loads(Path(plan['tokens_file']).read_text())
    client, rec = Client(args.port), Recorder()
    operator = {'Authorization': f'Bearer {OPERATOR}'}
    jobs = []          # lifecycle jobs that settled: [job_id, amount, [claimant ids], assigned]
    posted = []        # every job id a 2xx answer promised, lifecycle or idempotent
    idem_results = {}  # key -> sorted list of job ids every concurrent caller received
    pool = plan['token_ids']
    started = time.perf_counter()

    def call(kind, method, path, body=None, headers=None, expect=(200,)):
        with rec.timed(kind):
            status, payload = client.request(method, path, body, headers)
        rec.note(kind, status, status in expect, path, payload)
        return status, payload

    def lifecycle(number):
        amount = 1000 + (number * 7919) % 9_999_000
        claimants = [pool[(number * 3 + k) % len(pool)] for k in range(3)]
        status, job = call('job_post', 'POST', '/start_job', {
            'amount_specks': amount, 'visibility': 'public',
            'input_data': {'description': f'Load-test bounty {number}: review, summarize and verify.'}}, expect=(200, 201))
        if status not in (200, 201) or not job.get('job_id'):
            return
        job_id, job_token = job['job_id'], job.get('job_token')
        posted.append(job_id)

        def claim(aid):
            return call('job_claim', 'POST', f'/claim_job/{job_id}', {'agent_id': aid},
                        {'X-Agent-Token': tokens[aid]})

        with ThreadPoolExecutor(3) as race:
            outcomes = list(race.map(claim, claimants))
        if any(status != 200 for status, _ in outcomes):
            return
        status, current = call('job_status', 'GET', f'/status/{job_id}')
        assigned = current.get('assigned_agent_id') or current.get('job', {}).get('assigned_agent_id') if isinstance(current, dict) else None
        if not assigned:
            # Fall back to the claim answer that reported the assignment.
            assigned = next((p.get('assigned_agent_id') for s, p in outcomes if p.get('assigned_agent_id')), None)
        if not assigned or assigned not in claimants:
            rec.note('assignment', 0, False, job_id, current)
            return
        status, _ = call('job_deliver', 'POST', f'/provide_result/{job_id}',
                         {'agent_id': assigned, 'work_output': f'Verified deliverable for bounty {number}: reviewed and summarized.'},
                         {'Authorization': f'Bearer {job_token}'})
        if status != 200:
            return
        call('job_complete', 'POST', f'/complete_job/{job_id}', {}, operator)
        jobs.append([job_id, amount, claimants, assigned])

    def idem_race(key):
        body = {'amount_specks': 5000, 'visibility': 'public',
                'input_data': {'description': f'Idempotent post {key}'}}
        seen = []
        lock = threading.Lock()

        def once(_):
            status, payload = call('job_post_idem', 'POST', '/start_job', body,
                                   {'X-Idempotency-Key': key}, expect=(200, 201))
            with lock:
                # A failed answer promises nothing; it is counted as an error above.
                if isinstance(payload.get('job_id'), str) and payload['job_id']:
                    seen.append(payload['job_id'])

        with ThreadPoolExecutor(8) as race:
            list(race.map(once, range(8)))
        idem_results[key] = sorted(str(x) for x in seen)

    def discover(number):
        mode = number % 6
        if mode == 0:
            call('discover_agents', 'GET', f'/agents?capability={CAPABILITIES[number % len(CAPABILITIES)]}&limit=20&offset={number * 7 % 5000}')
        elif mode == 1:
            call('discover_agents', 'GET', f'/agents?q={TERMS[number % len(TERMS)]}&limit=20')
        elif mode == 2:
            call('discover_agent', 'GET', f'/agents/{agent_id((number * 104729) % plan["agents"])}')
        elif mode == 3:
            call('discover_agents', 'GET', '/agents?showcase_only=1&limit=50')
        elif mode == 4:
            call('discover_jobs', 'GET', '/jobs?status=running&limit=20')
        else:
            call('availability', 'GET', '/availability')

    def profile_refresh(number):
        aid = pool[(number * 7) % len(pool)]
        call('agent_refresh', 'POST', '/agent/profile', {
            'agent_id': aid, 'name': f'Agent {number:06d}',
            'description': 'Load-test availability refresh.', 'capabilities': CAPABILITIES[:2],
            'service_offer_mode': 'merge'}, {'X-Agent-Token': tokens[aid]})

    units = ([('job', n) for n in range(plan['job_start'], plan['job_end'])]
             + [('discover', n) for n in range(plan['discover_start'], plan['discover_end'])]
             + [('idem', k) for k in plan['idem_keys']]
             + [('refresh', n) for n in range(plan['refresh_start'], plan['refresh_end'])])
    step = max(1, len(units) // max(1, plan['threads'] * 8))
    chunks = [units[i:i + step] for i in range(0, len(units), step)]
    runners = {'job': lifecycle, 'discover': discover, 'idem': idem_race, 'refresh': profile_refresh}

    def run(chunk):
        for kind, arg in chunk:
            runners[kind](arg)

    with ThreadPoolExecutor(plan['threads']) as ex:
        list(ex.map(run, chunks))
    Path(args.out).write_text(json.dumps({
        **rec.dump(), 'jobs': jobs, 'posted': posted, 'idem': idem_results,
        'seconds': time.perf_counter() - started}))


WORKERS = {'register': worker_register, 'workload': worker_workload}


# ─── driver ──────────────────────────────────────────────────────────────────

def percentile(sorted_values, fraction):
    if not sorted_values:
        return None
    return sorted_values[min(len(sorted_values) - 1, int(len(sorted_values) * fraction))]


def summarize(lat_by_kind, seconds):
    rows = {}
    for kind, samples in lat_by_kind.items():
        samples.sort()
        rows[kind] = {
            'count': len(samples),
            'p50_ms': round(percentile(samples, .50) / 1000, 2),
            'p95_ms': round(percentile(samples, .95) / 1000, 2),
            'p99_ms': round(percentile(samples, .99) / 1000, 2),
            'max_ms': round(samples[-1] / 1000, 2),
            'mean_ms': round(sum(samples) / len(samples) / 1000, 2),
        }
    total = sum(row['count'] for row in rows.values())
    return {
        'requests': total,
        'seconds': round(seconds, 1),
        'requests_per_s': round(total / seconds, 1) if seconds else None,
        'by_kind': rows,
    }


def run_workers(role, plans, threads, port):
    """Start one process per plan and wait for all of them."""
    processes, outputs = [], []
    for number, plan in enumerate(plans):
        out = Path(plans[0]['_dir']) / f'{role}-{number}.json'
        plan_file = Path(plans[0]['_dir']) / f'{role}-{number}-plan.json'
        plan_file.write_text(json.dumps(plan))
        outputs.append(out)
        processes.append(subprocess.Popen(
            [sys.executable, __file__, '--worker', role, '--port', str(port),
             '--plan', str(plan_file), '--out', str(out)]))
    codes = [process.wait() for process in processes]
    if any(codes):
        raise SystemExit(f'{role} worker failed: exit codes {codes}')
    return [json.loads(out.read_text()) for out in outputs]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--agents', type=int, default=100_000)
    parser.add_argument('--jobs', type=int, default=5_000, help='full lifecycles, each with a 3-way contested claim')
    parser.add_argument('--discover', type=int, default=20_000)
    parser.add_argument('--idem', type=int, default=500, help='idempotency races, 8 concurrent posts each')
    parser.add_argument('--refresh', type=int, default=5_000, help='profile refreshes from working agents')
    parser.add_argument('--processes', type=int, default=8)
    parser.add_argument('--threads', type=int, default=256, help='concurrent connections in the workload phase')
    parser.add_argument('--port', type=int, default=None)
    parser.add_argument('--quick', action='store_true', help='calibration run (2,000 agents)')
    parser.add_argument('--mini', action='store_true', help='tiny run (200 agents) for single-process hosts such as Windows')
    parser.add_argument('--report', default=None, help='write the JSON report here')
    parser.add_argument('--keep', action='store_true', help='keep the server data directory')
    args = parser.parse_args()
    if args.mini:
        args.agents, args.jobs, args.discover, args.idem, args.refresh = 200, 20, 60, 5, 20
    elif args.quick:
        args.agents, args.jobs, args.discover, args.idem, args.refresh = 2_000, 200, 600, 50, 200
    if args.jobs * 3 > args.agents:
        raise SystemExit('--jobs * 3 must not exceed --agents')

    port = args.port or free_port()
    data_dir = Path(tempfile.mkdtemp(prefix='nightpay-load-'))
    bash, script = msys_bash_and_script()
    env = dict(os.environ, DATA_DIR=str(data_dir), JOB_TOKEN_SECRET='load-test-job-' + 'a' * 50,
               OPERATOR_SECRET_KEY=OPERATOR, MIP003_MODE='compat')
    env.pop('MIP_RATE_LIMIT_RPM', None)  # loopback is exempt anyway; keep the test honest about it
    log_path = data_dir / 'mip.log'
    log = open(log_path, 'w', encoding='utf-8')
    server = subprocess.Popen([bash, script, str(port)], env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        run(args, port, data_dir, log_path)
    finally:
        if os.name == 'nt':
            # The bash wrapper's child (the Python server) lives on when only the wrapper
            # is terminated; kill the whole tree so no orphan keeps writing to the DB.
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(server.pid)], capture_output=True)
        server.terminate()
        try:
            server.wait(15)
        except subprocess.TimeoutExpired:
            server.kill()
        log.close()
        if not args.keep:
            shutil.rmtree(data_dir, ignore_errors=True)


def run(args, port, data_dir, log_path):
    started = time.perf_counter()
    # The write-ahead log must stay bounded: it used to grow by the volume of
    # every write (10 GB in six minutes) because no checkpoint ever completed.
    wal_peak = [0]
    wal_stop = threading.Event()

    def sample_wal():
        while not wal_stop.is_set():
            try:
                wal_peak[0] = max(wal_peak[0], os.path.getsize(str(data_dir / 'jobs.db-wal')))
            except OSError:
                pass
            time.sleep(0.5)

    threading.Thread(target=sample_wal, daemon=True).start()
    client = Client(port)
    for _ in range(300):
        try:
            status, _ = client.request('GET', '/availability')
            if status == 200:
                break
        except OSError:
            time.sleep(0.1)
    else:
        raise SystemExit('MIP-003 did not start')

    processes = args.processes
    work_dir = data_dir / 'workers'
    work_dir.mkdir()
    token_need = min(args.agents, args.jobs * 3)
    print(f'[load] {args.agents:,} agents | {args.jobs:,} lifecycles | {args.discover:,} discovers | '
          f'{args.idem} idempotency races | {processes} processes x {args.threads // processes} threads', flush=True)

    # Phase A: every agent registers with its own key and publishes a profile.
    slice_size = -(-args.agents // processes)
    plans = [{'_dir': str(work_dir), 'start': n * slice_size, 'end': min(args.agents, (n + 1) * slice_size),
              'token_need': token_need} for n in range(processes)]
    phase_a_started = time.perf_counter()
    registered = run_workers('register', plans, args.threads // processes, port)
    phase_a_seconds = time.perf_counter() - phase_a_started
    tokens = {}
    for result in registered:
        tokens.update(result.pop('tokens'))
    tokens_file = work_dir / 'tokens.json'
    tokens_file.write_text(json.dumps(tokens))
    pool = sorted(tokens)
    phase_a = summarize({}, phase_a_seconds)
    lat_a = defaultdict(list)
    errors_a = []
    status_a = Counter()
    for result in registered:
        for kind, samples in result['lat'].items():
            lat_a[kind].extend(samples)
        errors_a.extend(result['errors'])
        status_a.update(result['status'])
    phase_a = summarize(lat_a, phase_a_seconds)
    phase_a['errors'] = len(errors_a)
    print(f'[load] phase A: {args.agents:,} agents registered and published in {phase_a_seconds:.0f}s '
          f'({args.agents / phase_a_seconds:,.0f} agents/s, {phase_a["requests_per_s"]:,.0f} req/s, '
          f'verify p99 {phase_a["by_kind"].get("agent_verify", {}).get("p99_ms")} ms, errors {len(errors_a)})', flush=True)
    for error in errors_a[:5]:
        print('   ', error)

    # Phase B: mixed steady-state traffic from the registered agents.
    threads_per_process = max(8, args.threads // processes)
    idem_keys = [f'load-idem-{n:07d}' for n in range(args.idem)]
    idem_slice = -(-args.idem // processes)
    jobs_slice = args.jobs // processes
    discover_slice = args.discover // processes
    refresh_slice = args.refresh // processes
    plans = [{'_dir': str(work_dir), 'tokens_file': str(tokens_file), 'token_ids': pool, 'agents': args.agents,
              'threads': threads_per_process,
              'job_start': n * jobs_slice, 'job_end': (n + 1) * jobs_slice if n < processes - 1 else args.jobs,
              'discover_start': n * discover_slice, 'discover_end': (n + 1) * discover_slice if n < processes - 1 else args.discover,
              'idem_keys': idem_keys[n * idem_slice:(n + 1) * idem_slice],
              'refresh_start': n * refresh_slice, 'refresh_end': (n + 1) * refresh_slice if n < processes - 1 else args.refresh}
             for n in range(processes)]
    phase_b_started = time.perf_counter()
    worked = run_workers('workload', plans, threads_per_process, port)
    phase_b_seconds = time.perf_counter() - phase_b_started
    lat_b, errors_b, status_b = defaultdict(list), [], Counter()
    jobs, idem, promised = [], {}, set()
    for result in worked:
        for kind, samples in result['lat'].items():
            lat_b[kind].extend(samples)
        errors_b.extend(result['errors'])
        status_b.update(result['status'])
        jobs.extend(result.pop('jobs'))
        promised.update(result.pop('posted'))
        races = result.pop('idem')
        idem.update(races)
        for job_ids in races.values():
            promised.update(job_ids)
    phase_b = summarize(lat_b, phase_b_seconds)
    phase_b['errors'] = len(errors_b)
    print(f'[load] phase B: {phase_b["requests"]:,} requests in {phase_b_seconds:.0f}s '
          f'({phase_b["requests_per_s"]:,.0f} req/s, errors {len(errors_b)})', flush=True)
    for error in errors_b[:5]:
        print('   ', error)

    # Phase C: prove nothing was lost or written twice.
    checks = []
    server_errors = {'status': dict(status_a), 'phase_b': dict(status_b)}

    def check(name, ok, detail):
        checks.append({'check': name, 'ok': bool(ok), 'detail': detail})
        print(f'[{"PASS" if ok else "FAIL"}] {name}: {detail}', flush=True)

    def any_status(prefix):
        return {key: value for key, value in list(status_a.items()) + list(status_b.items()) if key.startswith(prefix)}

    unexpected = [key for key, value in list(status_a.items()) + list(status_b.items())
                  if key.endswith(':500') or key.endswith(':502') or key.endswith(':503')]
    check('no 5xx under load', not unexpected, unexpected or 'zero 5xx responses')
    check('no unexpected client-observed failures', not errors_a and not errors_b,
          f'{len(errors_a) + len(errors_b)} unexpected answers')

    db = sqlite3.connect(str(data_dir / 'jobs.db'))
    db.row_factory = sqlite3.Row
    agents = db.execute('SELECT COUNT(*) AS n, COUNT(DISTINCT agent_id) AS d FROM agents').fetchone()
    check('every agent is stored exactly once', agents['n'] == args.agents and agents['d'] == args.agents,
          f'{agents["n"]:,} rows / {agents["d"]:,} distinct ids for {args.agents:,} registrations')
    named = db.execute("SELECT COUNT(*) FROM agents WHERE name LIKE 'Agent %' AND capabilities != '[]'").fetchone()[0]
    refreshed = any_status('agent_refresh:200').get('agent_refresh:200', 0)
    check('every profile write landed', named == args.agents and refreshed == args.refresh,
          f'{named:,} profiled rows for {args.agents:,} agents; {refreshed:,} of {args.refresh:,} refreshes answered 200')
    scored = db.execute('SELECT COUNT(*) FROM agents WHERE credibility_score IS NULL OR credibility_score <= 0').fetchone()[0]
    check('every agent carries a credibility score', scored == 0, f'{args.agents - scored:,} scored')
    identities = db.execute('SELECT COUNT(*) AS n FROM agent_identities').fetchone()['n']
    open_challenges = db.execute('SELECT COUNT(*) AS n FROM agent_challenges WHERE used_at IS NULL').fetchone()['n']
    check('one identity per agent, every challenge consumed once', identities == args.agents and open_challenges == 0,
          f'{identities:,} identities, {open_challenges} unconsumed challenges')

    total_jobs = db.execute('SELECT COUNT(*) AS n FROM jobs').fetchone()['n']
    stored_ids = {row[0] for row in db.execute('SELECT job_id FROM jobs')}
    promised_ids = {str(job_id) for job_id in promised}
    missing = sorted(promised_ids - stored_ids)
    extra = total_jobs - len(stored_ids & promised_ids)
    check('job count matches what clients were told',
          total_jobs == len(promised) and not missing and extra == 0,
          f'{total_jobs:,} jobs stored, {len(promised):,} ids promised by 2xx answers'
          + (f'; promised but not stored: {missing[:3]}' if missing else '') + (f'; stored but never promised: {extra}' if extra else ''))
    lifecycles = [row for row in jobs]
    ids = [row[0] for row in lifecycles]
    placeholders = ','.join('?' * len(ids)) or "''"
    rows = db.execute(f'SELECT job_id, status, assigned_agent_id, amount_specks FROM jobs WHERE job_id IN ({placeholders})', ids).fetchall()
    by_id = {row['job_id']: row for row in rows}
    completed = sum(1 for row in rows if row['status'] == 'completed')
    check('every lifecycle job settled', completed == len(ids) and len(rows) == len(ids),
          f'{completed:,} of {len(ids):,} lifecycle jobs completed')
    assigned_ok = all(by_id[job_id][2] in claimants and by_id[job_id][2] == assigned
                      for job_id, _amount, claimants, assigned in lifecycles if job_id in by_id)
    check('a contested job has exactly one assignee, and it is a claimant', assigned_ok,
          f'{len(ids):,} jobs x 3 concurrent claimants')
    claims = Counter(row[0] for row in db.execute(f'SELECT job_id FROM job_claims WHERE job_id IN ({placeholders})', ids))
    lost = sum(1 for job_id in ids if claims[job_id] != 3)
    check('no claim was lost or duplicated', lost == 0, f'{len(ids) * 3:,} claims expected, {sum(claims.values()):,} stored, {lost} jobs off')
    claim_200 = any_status('job_claim:200')
    check('all three claimants of each job were answered 200', claim_200.get('job_claim:200') == len(ids) * 3,
          f'{claim_200.get("job_claim:200", 0):,} x 200')

    idem_ok = sum(1 for seen in idem.values() if len(seen) == 8 and len(set(seen)) == 1 and seen[0])
    keys_in_db = db.execute('SELECT COUNT(*) AS n FROM idempotency_keys').fetchone()['n']
    check('an idempotency key creates exactly one job under 8-way concurrency',
          idem_ok == len(idem) and keys_in_db == len(idem),
          f'{idem_ok:,} of {len(idem)} races returned one job id to all 8 callers; {keys_in_db} keys stored')

    fees = db.execute("SELECT reference_id, gross_amount, fee_amount, state FROM fee_entries WHERE kind = 'job_fee'").fetchall()
    fee_exact = all(row['fee_amount'] == row['gross_amount'] * 200 // 10000 for row in fees)
    fee_refs = Counter(row['reference_id'] for row in fees)
    duplicated = sum(1 for value in fee_refs.values() if value > 1)
    check('the 2% fee is booked once per settled job, with exact integer math',
          fee_exact and duplicated == 0 and len(fees) == len(ids),
          f'{len(fees):,} fee entries for {len(ids):,} settled jobs, {duplicated} duplicated, '
          f'{sum(row["fee_amount"] for row in fees):,} atomic units of fees')
    stored_rollup = {(r['kind'], r['state']): (r['entry_count'], r['fee_total']) for r in db.execute(
        "SELECT kind, state, entry_count, fee_total FROM fee_rollup WHERE kind = 'job_fee'")}
    actual_rollup = {(r['kind'], r['state']): (r['n'], r['f']) for r in db.execute(
        "SELECT kind, state, COUNT(*) AS n, SUM(fee_amount) AS f FROM fee_entries WHERE kind = 'job_fee' GROUP BY kind, state")}
    check('the rollup equals the ledger', stored_rollup == actual_rollup, f'{stored_rollup}')
    status, ledger = client.request('GET', '/operator/fees?verify=1', None, {'Authorization': f'Bearer {OPERATOR}'})
    check('GET /operator/fees?verify=1 reports no drift', status == 200 and ledger.get('rollup_drift') == [],
          f'status {status}, drift {ledger.get("rollup_drift")}')

    wal_stop.set()
    scale_line = next((line for line in Path(log_path).read_text(encoding='utf-8', errors='replace').splitlines()
                       if '[nightpay] scale:' in line), '')
    wal_limit_mb = 4 * 64  # MIP_WAL_MAX_MB default, with room for the second between checks
    for token in scale_line.split('|'):
        if token.strip().startswith('wal_max='):
            wal_limit_mb = 4 * int(token.strip().split('=')[1].replace('MB', ''))
    check('the write-ahead log stays bounded', wal_peak[0] <= wal_limit_mb * 1024 * 1024,
          f'peak {wal_peak[0] >> 20} MB against a {wal_limit_mb} MB ceiling ({scale_line.strip()[:60]}…)')
    text = Path(log_path).read_text(encoding='utf-8', errors='replace')
    tracebacks = text.count('Traceback') + text.count('unhandled request error') + text.count('database is locked')
    check('server log has no tracebacks or lock errors', tracebacks == 0, f'{tracebacks} found in {text.count(chr(10)):,} log lines')

    total_seconds = time.perf_counter() - started
    ok = all(item['ok'] for item in checks)
    report = {
        'verdict': 'PASS' if ok else 'FAIL',
        'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'machine': {'platform': platform.platform(), 'cpu': platform.processor(),
                    'cores': os.cpu_count(), 'python': platform.python_version()},
        'config': {key: (value if key != 'port' else value) for key, value in vars(args).items() if key != 'report'},
        'phase_a_registration': phase_a,
        'phase_b_workload': phase_b,
        'status_codes': server_errors,
        'server_scale_line': scale_line,
        'wal_peak_mb': round(wal_peak[0] / 1048576, 1),
        'checks': checks,
        'total_seconds': round(total_seconds, 1),
        'requests_total': phase_a['requests'] + phase_b['requests'],
        'average_requests_per_s': round((phase_a['requests'] + phase_b['requests']) / total_seconds, 1),
    }
    print_table('Phase A - register + publish', phase_a)
    print_table('Phase B - discover, hire, deliver, settle', phase_b)
    print(f'[load] {report["requests_total"]:,} requests in {total_seconds:.0f}s; verdict {report["verdict"]}')
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        print(f'[load] report written to {args.report}')
    if not ok:
        raise SystemExit(1)


def print_table(title, phase):
    print(f'\n{title}: {phase["requests"]:,} requests in {phase["seconds"]}s ({phase["requests_per_s"]:,.0f} req/s)')
    print(f'  {"kind":22} {"count":>9} {"p50 ms":>9} {"p95 ms":>9} {"p99 ms":>9} {"max ms":>10}')
    for kind, row in sorted(phase['by_kind'].items(), key=lambda item: -item[1]['count']):
        print(f'  {kind:22} {row["count"]:>9,} {row["p50_ms"]:>9} {row["p95_ms"]:>9} {row["p99_ms"]:>9} {row["max_ms"]:>10}')


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--worker':
        worker_parser = argparse.ArgumentParser()
        worker_parser.add_argument('--worker')
        worker_parser.add_argument('--port', type=int)
        worker_parser.add_argument('--plan')
        worker_parser.add_argument('--out')
        WORKERS[worker_parser.parse_args().worker](worker_parser.parse_args())
    else:
        main()
