"""HTTP tests for the operator fee ledger and 100k-agent scale behavior (no network funds)."""
import hashlib
import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
OPERATOR = "operator-fee-test-secret"
ASSET = "e675b46e4d2242c991a8932a99db3044e80515ae14b4c4ccf6b3f4c9.0014df10745553444d"
NIGHT = "midnight:preprod|night"


def load_server(db_path, fee_bps="200", env=None):
    """Exec the embedded server module the same way the other HTTP suites do."""
    source = (ROOT / "skills/nightpay/scripts/mip003-server.sh").read_text(encoding="utf-8")
    code = source.split("<<'PYCODE'\n", 1)[1].split("\nPYCODE", 1)[0].split(
        "httpd = ThreadedHTTPServer", 1
    )[0]
    old_argv, old_env = sys.argv, dict(os.environ)
    sys.argv = [
        "mip-server", "0", db_path, "job-fee-test-secret", OPERATOR,
        "24", "1000000", fee_bps, "86400", "compat",
        str(ROOT / "skills/nightpay/ontology"),
    ]
    os.environ.update(env or {})
    module = {"__file__": str(ROOT / "skills/nightpay/scripts/mip003-server.sh")}
    try:
        exec(compile(code, "mip003-server-embedded.py", "exec"), module)
    finally:
        sys.argv = old_argv
        os.environ.clear()
        os.environ.update(old_env)
    return module


class FeeCapTests(unittest.TestCase):
    def test_fee_above_onchain_cap_is_refused_at_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit):
                load_server(str(Path(tmp) / "jobs.db"), fee_bps="501")

    def test_fee_split_is_exact_integer_math(self):
        with tempfile.TemporaryDirectory() as tmp:
            module = load_server(str(Path(tmp) / "jobs.db"))
        split = module["fee_split"]
        # 2% of every amount, rounded down; the leftover speck stays with the seller.
        self.assertEqual(split(10000, 200), (200, 9800))
        self.assertEqual(split(12345, 200), (246, 12099))
        self.assertEqual(split(49, 200), (0, 49))
        self.assertEqual(split(50, 200), (1, 49))
        self.assertEqual(split(10**15, 200), (2 * 10**13, 10**15 - 2 * 10**13))
        self.assertEqual(split(0, 200), (0, 0))
        # Sum of per-payment floors never exceeds 2% of the consolidated volume.
        amounts = [1, 7, 33, 499, 500, 501, 9999, 12345, 999999, 10**12 + 3] * 400
        fees = sum(split(a, 200)[0] for a in amounts)
        total = sum(amounts)
        self.assertLessEqual(fees, total * 200 // 10000)
        self.assertGreaterEqual(fees, (total * 200 // 10000) - len(amounts))
        for gross, bps in ((-1, 200), (10, -1), (10, 10001), (10**19, 200)):
            with self.assertRaises(ValueError):
                split(gross, bps)


class FeeLedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = str(Path(cls.tmp.name) / "jobs.db")
        cls.module = load_server(cls.db_path, env={"MIP_RATE_LIMIT_RPM": "120", "MIP_RATE_LIMIT_BURST": "5"})
        cls.server = cls.module["ThreadedHTTPServer"](("127.0.0.1", 0), cls.module["MIP003Handler"])
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.module["conn"].close()
        try:
            cls.tmp.cleanup()
        except PermissionError:
            pass

    def request(self, method, path, body=None, auth=True, headers=None):
        head = {"Content-Type": "application/json"}
        if auth:
            head["Authorization"] = f"Bearer {OPERATOR}"
        head.update(headers or {})
        req = Request(
            self.url + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=head,
            method=method,
        )
        try:
            with urlopen(req, timeout=15) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            raw = exc.read().decode("utf-8")
            headers = dict(exc.headers)
            exc.close()
            data = json.loads(raw) if raw else {}
            data["_headers"] = headers
            return exc.code, data

    def sql(self, statement, params=()):
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute(statement, params).fetchall()]
            db.commit()
            return rows

    def make_job(self, amount, contest=None, label="fee ledger bounty"):
        body = {"amount_specks": amount, "input_data": {"description": label}}
        if contest:
            body["contest"] = contest
        status, data = self.request("POST", "/start_job", body, auth=False)
        self.assertEqual(status, 200, data)
        return data["job_id"]

    def complete(self, job_id):
        return self.request("POST", f"/complete_job/{job_id}", {})

    def balances(self):
        status, data = self.request("GET", "/operator/fees")
        self.assertEqual(status, 200, data)
        return {f"{b['network']}|{b['asset']}": b for b in data["balances"]}

    def test_01_ledger_endpoints_require_operator_auth(self):
        for method, path in (("GET", "/operator/fees"), ("POST", "/operator/fees/consolidate"),
                             ("POST", "/operator/fees/sweep"), ("POST", "/operator/fees/accrue")):
            status, _ = self.request(method, path, {} if method == "POST" else None, auth=False)
            self.assertEqual(status, 401, path)

    def test_02_completion_books_exactly_two_percent_once(self):
        job_id = self.make_job(50000)
        status, data = self.complete(job_id)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["economics"], {"amount_specks": 50000, "fee": 1000, "net_to_agent": 49000, "fee_bps": 200})
        self.assertTrue(data["fee_recorded"])
        self.assertEqual(data["fee_ledger"]["kind"], "job_fee")
        self.assertEqual(data["fee_ledger"]["fee_amount"], 1000)
        self.assertEqual(data["fee_ledger"]["seller_amount"], 49000)
        self.assertEqual(data["fee_ledger"]["network"], "midnight:preprod")
        # Re-sending the completion (gateway retry) must not book the fee twice.
        status, again = self.complete(job_id)
        self.assertEqual(status, 200, again)
        self.assertFalse(again["fee_recorded"])
        self.assertEqual(again["fee_ledger"]["entry_id"], data["fee_ledger"]["entry_id"])
        rows = self.sql("SELECT * FROM fee_entries WHERE reference_id = ?", (f"job:{job_id}",))
        self.assertEqual(len(rows), 1)

    def test_03_rollup_matches_entries(self):
        amounts = [12345, 999, 1, 250000, 777777]
        expected = sum(a * 200 // 10000 for a in amounts)
        for amount in amounts:
            self.assertEqual(self.complete(self.make_job(amount))[0], 200)
        night = self.balances()[NIGHT]
        self.assertGreaterEqual(night["available"]["amount"], expected)
        status, data = self.request("GET", "/operator/fees?verify=1")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["rollup_drift"], [])
        self.assertEqual(data["fee_bps"], 200)

    def test_04_consolidate_and_sweep_anytime(self):
        # Settle and immediately sweep: no minimum age, size or lock window.
        for amount in (33333, 44444, 55555):
            self.assertEqual(self.complete(self.make_job(amount))[0], 200)
        before = self.balances()[NIGHT]["available"]["amount"]
        self.assertGreater(before, 0)
        status, data = self.request("POST", "/operator/fees/sweep", {"network": "midnight:preprod", "asset": "night"})
        self.assertEqual(status, 409, data)  # accrued fees must be folded into a batch first

        status, data = self.request("POST", "/operator/fees/consolidate", {})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["count"], 1)
        batch = data["batches"][0]
        self.assertEqual(batch["fee_total"], before)
        self.assertEqual(batch["state"], "open")
        night = data["balances"][0]
        self.assertEqual(night["available"]["accrued"], 0)
        self.assertEqual(night["available"]["consolidated"], before)
        self.assertEqual(len(batch["digest"]), 64)

        status, data = self.request("POST", "/operator/fees/sweep", {
            "network": "midnight:preprod", "asset": "night", "pay_to": "operator-treasury",
        })
        self.assertEqual(status, 200, data)
        sweep = data["sweep"]
        self.assertEqual(sweep["state"], "prepared")
        self.assertEqual(sweep["amount"], before)
        self.assertEqual(sweep["entry_count"], batch["entry_count"])
        # A prepared sweep reserves its fees so the same money is never swept
        # twice; the sweepable balance drops by exactly the reserved amount.
        reserved = data["balances"][0]
        self.assertEqual(reserved["available"]["amount"], 0)
        self.assertEqual(reserved["available"]["reserved"], before)
        self.assertEqual(reserved["prepared_sweeps"], 1)
        status, again = self.request("POST", "/operator/fees/sweep", {"network": "midnight:preprod", "asset": "night"})
        self.assertEqual(status, 409, again)
        self.assertEqual(again["code"], "nothing_to_sweep")
        self.assertEqual(again["prepared_sweeps"], [sweep["sweep_id"]])
        self.assertIn("prepared sweep", again["detail"])
        # Fees reserved by a prepared sweep cannot be reversed out from under it.
        entry = self.sql("SELECT entry_id FROM fee_entries WHERE batch_id = ? LIMIT 1", (batch["batch_id"],))[0]
        status, data = self.request("POST", "/operator/fees/reverse", {"entry_id": entry["entry_id"], "reason": "mid-sweep"})
        self.assertEqual(status, 409, data)

        status, data = self.request("POST", "/operator/fees/sweep/settle", {"sweep_id": sweep["sweep_id"]})
        self.assertEqual(status, 409, data)  # a tx reference is required

        status, data = self.request("POST", "/operator/fees/sweep/settle", {
            "sweep_id": sweep["sweep_id"], "tx_id": "0" * 64,
        })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["sweep"]["state"], "settled")
        night = data["balances"][0]
        self.assertEqual(night["available"]["amount"], 0)
        self.assertEqual(night["available"]["reserved"], 0)
        self.assertEqual(night["prepared_sweeps"], 0)
        self.assertGreaterEqual(night["swept"], before)
        rows = self.sql("SELECT state, sweep_id FROM fee_entries WHERE batch_id = ?", (batch["batch_id"],))
        self.assertEqual({row["state"] for row in rows}, {"swept"})
        self.assertEqual({row["sweep_id"] for row in rows}, {sweep["sweep_id"]})
        # Already swept cannot be swept again.
        status, data = self.request("POST", "/operator/fees/sweep", {"network": "midnight:preprod", "asset": "night"})
        self.assertEqual(status, 409, data)
        self.assertEqual(data["code"], "nothing_to_sweep")
        self.assertEqual(data["prepared_sweeps"], [])

    def test_04b_releasing_a_prepared_sweep_restores_the_balance(self):
        self.assertEqual(self.complete(self.make_job(70000))[0], 200)
        status, data = self.request("POST", "/operator/fees/consolidate", {})
        amount = data["batches"][-1]["fee_total"]
        status, data = self.request("POST", "/operator/fees/sweep", {"network": "midnight:preprod", "asset": "night"})
        self.assertEqual(status, 200, data)
        sweep_id = data["sweep"]["sweep_id"]
        self.assertEqual(data["sweep"]["amount"], amount)
        # Release: the sweep was never paid, so its fees become sweepable again.
        status, data = self.request("POST", "/operator/fees/sweep/settle", {
            "sweep_id": sweep_id, "state": "failed", "note": "never paid",
        })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["sweep"]["state"], "failed")
        self.assertEqual(data["balances"][0]["available"]["amount"], amount)
        self.assertEqual(data["balances"][0]["available"]["reserved"], 0)
        # A released sweep cannot be recorded afterwards; sweep again instead.
        status, data = self.request("POST", "/operator/fees/sweep/settle", {"sweep_id": sweep_id, "tx_id": "1" * 64})
        self.assertEqual(status, 409, data)
        status, data = self.request("POST", "/operator/fees/sweep", {"network": "midnight:preprod", "asset": "night"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["sweep"]["state"], "prepared")
        self.assertEqual(data["sweep"]["amount"], amount)
        self.assertNotEqual(data["sweep"]["sweep_id"], sweep_id)
        status, data = self.request("GET", "/operator/fees?verify=1")
        self.assertEqual(data["rollup_drift"], [])
        status, data = self.request("POST", "/operator/fees/sweep/settle", {
            "sweep_id": data and self.sql("SELECT sweep_id FROM fee_sweeps WHERE state = 'prepared'")[0]["sweep_id"],
            "tx_id": "2" * 64,
        })
        self.assertEqual(status, 200, data)

    def test_04c_unpaid_prepared_sweep_is_released_when_stale(self):
        self.assertEqual(self.complete(self.make_job(80000))[0], 200)
        self.request("POST", "/operator/fees/consolidate", {})
        status, data = self.request("POST", "/operator/fees/sweep", {"network": "midnight:preprod", "asset": "night"})
        self.assertEqual(status, 200, data)
        sweep_id, amount = data["sweep"]["sweep_id"], data["sweep"]["amount"]
        release = self.module["release_stale_fee_sweeps"]
        db = sqlite3.connect(self.db_path)
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        now = self.module["datetime"].now(self.module["timezone"].utc)
        stale_hours = self.module["FEE_SWEEP_STALE_HOURS"]
        # Fresh sweeps keep their reservation.
        self.assertEqual(release(db, now), [])
        db.commit()
        self.assertEqual(self.balances()[NIGHT]["available"]["amount"], 0)
        # Past FEE_SWEEP_STALE_HOURS the batches reopen.
        later = now + self.module["timedelta"](hours=stale_hours + 1)
        self.assertEqual(release(db, later), [sweep_id])
        db.commit()
        night = self.balances()[NIGHT]
        self.assertEqual(night["available"]["amount"], amount)
        self.assertEqual(night["available"]["reserved"], 0)
        self.assertEqual(night["prepared_sweeps"], 0)
        state, note = self.sql("SELECT state, note FROM fee_sweeps WHERE sweep_id = ?", (sweep_id,))[0].values()
        self.assertEqual(state, "failed")
        self.assertIn("released", note)
        # Idempotent: the released sweep is not reported again.
        self.assertEqual(release(db, later), [])
        # 0 disables the automatic release.
        self.module["FEE_SWEEP_STALE_HOURS"] = 0
        try:
            self.request("POST", "/operator/fees/sweep", {"network": "midnight:preprod", "asset": "night"})
            self.assertEqual(release(db, later), [])
            db.commit()
            self.assertEqual(self.balances()[NIGHT]["prepared_sweeps"], 1)
        finally:
            self.module["FEE_SWEEP_STALE_HOURS"] = stale_hours
        # Leave nothing prepared behind for the tests that follow.
        status, data = self.request("GET", "/operator/fees/sweeps?state=prepared")
        for sweep in data["sweeps"]:
            self.request("POST", "/operator/fees/sweep/settle", {"sweep_id": sweep["sweep_id"], "tx_id": "3" * 64})

    def test_05_reverse_rules(self):
        status, data = self.complete(self.make_job(60000))
        entry_id = data["fee_ledger"]["entry_id"]
        status, data = self.request("POST", "/operator/fees/reverse", {"entry_id": entry_id, "reason": "test correction"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["entry"]["state"], "reversed")
        status, data = self.request("POST", "/operator/fees/reverse", {"entry_id": entry_id, "reason": "again"})
        self.assertEqual(status, 409, data)
        swept = self.sql("SELECT entry_id FROM fee_entries WHERE state = 'swept' LIMIT 1")
        self.assertTrue(swept)
        status, data = self.request("POST", "/operator/fees/reverse", {"entry_id": swept[0]["entry_id"], "reason": "too late"})
        self.assertEqual(status, 409, data)
        status, data = self.request("GET", "/operator/fees?verify=1")
        self.assertEqual(data["rollup_drift"], [])

    def test_06_x402_accrue_is_idempotent_and_tracks_seller_payables(self):
        payload = {
            "kind": "x402_action", "source": "x402", "reference_id": "exec-seller-1",
            "network": "cardano:preprod", "asset": ASSET, "gross_amount": "1000000",
            "fee_bps": 200, "seller_id": "provider.artex", "tx_id": "a" * 64,
        }
        status, first = self.request("POST", "/operator/fees/accrue", payload)
        self.assertEqual(status, 200, first)
        self.assertTrue(first["created"])
        self.assertEqual(first["entry"]["fee_amount"], 20000)
        self.assertEqual(first["entry"]["seller_amount"], 980000)
        status, replay = self.request("POST", "/operator/fees/accrue", payload)
        self.assertEqual(status, 200, replay)
        self.assertFalse(replay["created"])
        self.assertEqual(replay["entry"]["entry_id"], first["entry"]["entry_id"])

        # Defaults: API fees and first-party actions are 100% operator.
        status, api = self.request("POST", "/operator/fees/accrue", {
            "kind": "x402_api_fee", "reference_id": "tx-api-1", "network": "cardano:preprod",
            "asset": ASSET, "gross_amount": "10000",
        })
        self.assertEqual(api["entry"]["fee_bps"], 10000)
        self.assertEqual(api["entry"]["seller_amount"], 0)
        status, bad = self.request("POST", "/operator/fees/accrue", {
            "kind": "x402_api_fee", "reference_id": "tx-bad", "network": "cardano:preprod",
            "asset": ASSET, "gross_amount": "5", "fee_bps": 10001,
        })
        self.assertEqual(status, 400, bad)

        key = f"cardano:preprod|{ASSET}"
        night = self.balances()[key]
        self.assertEqual(night["by_kind"]["x402_action"], 20000)
        self.assertEqual(night["by_kind"]["x402_api_fee"], 10000)

        status, data = self.request("GET", "/operator/fees/sellers")
        self.assertEqual(status, 200, data)
        owed = {row["seller_id"]: row["owed"] for row in data["sellers"]}
        self.assertEqual(owed.get("provider.artex"), 980000)

        status, data = self.request("POST", "/operator/fees/payout", {
            "network": "cardano:preprod", "asset": ASSET, "seller_id": "provider.artex", "amount": 980001,
        })
        self.assertEqual(status, 409, data)
        status, data = self.request("POST", "/operator/fees/payout", {
            "network": "cardano:preprod", "asset": ASSET, "seller_id": "provider.artex",
            "amount": 500000, "tx_id": "b" * 64,
        })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["owed_after"], 480000)

        # One consolidated sweep for the Cardano asset, in three assets' worth of flows.
        status, data = self.request("POST", "/operator/fees/consolidate", {"network": "cardano:preprod"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["count"], 1)
        status, data = self.request("POST", "/operator/fees/sweep", {"network": "cardano:preprod", "asset": ASSET})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["sweep"]["amount"], 30000)
        status, data = self.request("POST", "/operator/fees/sweep/settle", {
            "sweep_id": data["sweep"]["sweep_id"], "tx_id": "c" * 64,
        })
        self.assertEqual(status, 200, data)
        self.assertEqual(data["balances"][0]["available"]["amount"], 0)

    def test_07_contest_split_books_fee_and_remainder_separately(self):
        contest = {"enabled": True, "min_agents": 5, "max_agents": 5, "vote_window_hours": 24}
        job_id = self.make_job(100003, contest=contest)
        for index in range(5):
            status, data = self.request("POST", f"/claim_job/{job_id}", {"agent_id": f"split.agent{index}"}, auth=False)
            self.assertEqual(status, 200, data)
        past = "2020-01-01T00:00:00+00:00"
        self.sql("UPDATE jobs SET voting_started_at = ?, voting_ends_at = ? WHERE job_id = ?", (past, past, job_id))
        self.sql(
            "INSERT INTO job_submissions(submission_id, job_id, agent_id, payload, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            ("sub-1", job_id, "split.agent0", "{}", past, past),
        )
        self.sql("INSERT INTO job_submissions(submission_id, job_id, agent_id, payload, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                 ("sub-2", job_id, "split.agent1", "{}", past, past))
        status, data = self.request("POST", f"/split_contest/{job_id}", {})
        self.assertEqual(status, 200, data)
        fee = 100003 * 200 // 10000
        pool_net = 100003 - fee
        remainder = pool_net - (pool_net // 2) * 2
        self.assertEqual(data["economics"]["fee"], fee + remainder)
        self.assertEqual(data["fee_ledger"]["fee"]["kind"], "contest_split_fee")
        self.assertEqual(data["fee_ledger"]["fee"]["fee_amount"], fee)
        self.assertEqual(data["fee_ledger"]["fee"]["fee_bps"], 200)
        if remainder:
            self.assertEqual(data["fee_ledger"]["remainder"]["kind"], "split_remainder")
            self.assertEqual(data["fee_ledger"]["remainder"]["fee_amount"], remainder)
        else:
            self.assertIsNone(data["fee_ledger"]["remainder"])
        rows = self.sql("SELECT kind, fee_amount FROM fee_entries WHERE reference_id = ?", (f"job:{job_id}",))
        self.assertEqual(sum(row["fee_amount"] for row in rows), fee + remainder)
        status, data = self.request("GET", "/operator/fees?verify=1")
        self.assertEqual(data["rollup_drift"], [])

    def _settled_execution(self, execution_id, amount, seller=None):
        now = "2026-12-25T00:00:00+00:00"
        digest = hashlib.sha256(execution_id.encode()).hexdigest()
        self.sql(
            '''INSERT INTO action_executions(execution_id, action_id, signature_digest, nonce, network, asset,
                   amount, terms_hash, ban_policy, status, created_at, updated_at)
               VALUES (?, 'artex.report', ?, ?, 'cardano:preprod', ?, ?, ?, 'forfeit_and_ban', 'settled', ?, ?)''',
            (execution_id, digest, f"{execution_id}#0", ASSET, str(amount), "d" * 64, now, now),
        )
        body = {
            "kind": "x402_action", "reference_id": execution_id, "network": "cardano:preprod",
            "asset": ASSET, "gross_amount": str(amount), "tx_id": execution_id,
        }
        if seller:
            body.update({"fee_bps": 200, "seller_id": seller})
        status, data = self.request("POST", "/operator/fees/accrue", body)
        self.assertEqual(status, 200, data)
        return data["entry"]

    def test_08_forfeit_withholds_the_seller_share_without_double_booking(self):
        # Third-party seller: its 98% payable is withdrawn and booked as forfeited.
        status, before = self.request("GET", "/operator/fees/sellers")
        owed_before = {row["seller_id"]: row["owed"] for row in before["sellers"]}.get("provider.artex", 0)
        original = self._settled_execution("exec-forfeit-seller", 500000, seller="provider.artex")
        self.assertEqual(original["seller_amount"], 490000)
        status, mid = self.request("GET", "/operator/fees/sellers")
        self.assertEqual({row["seller_id"]: row["owed"] for row in mid["sellers"]}.get("provider.artex"), owed_before + 490000)
        status, data = self.request("POST", "/operator/actions/violation", {"execution_id": "exec-forfeit-seller", "reason": "terms violated"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["forfeited"])
        self.assertEqual(data["fee_ledger"]["kind"], "forfeit")
        self.assertEqual(data["fee_ledger"]["fee_amount"], 500000)
        rows = self.sql("SELECT kind, state, fee_amount FROM fee_entries WHERE reference_id = ?", ("exec-forfeit-seller",))
        self.assertEqual(sorted((r["kind"], r["state"]) for r in rows), [("forfeit", "accrued"), ("x402_action", "reversed")])
        status, data = self.request("GET", "/operator/fees/sellers")
        owed = {row["seller_id"]: row["owed"] for row in data["sellers"]}
        self.assertEqual(owed.get("provider.artex", 0), owed_before)

        # First-party action: already booked at 100%; a forfeit adds no second row.
        self._settled_execution("exec-forfeit-firstparty", 250000)
        status, data = self.request("POST", "/operator/actions/violation", {"execution_id": "exec-forfeit-firstparty", "reason": "terms violated"})
        self.assertEqual(status, 200, data)
        self.assertIsNone(data["fee_ledger"])
        rows = self.sql("SELECT kind FROM fee_entries WHERE reference_id = ?", ("exec-forfeit-firstparty",))
        self.assertEqual([r["kind"] for r in rows], ["x402_action"])
        status, data = self.request("GET", "/operator/fees?verify=1")
        self.assertEqual(data["rollup_drift"], [])


class ScaleBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = str(Path(cls.tmp.name) / "jobs.db")
        cls.module = load_server(cls.db_path, env={"MIP_RATE_LIMIT_RPM": "120", "MIP_RATE_LIMIT_BURST": "5"})
        cls.server = cls.module["ThreadedHTTPServer"](("127.0.0.1", 0), cls.module["MIP003Handler"])
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.module["conn"].close()
        try:
            cls.tmp.cleanup()
        except PermissionError:
            pass

    def request(self, path, body=None, headers=None):
        head = {"Content-Type": "application/json"}
        head.update(headers or {})
        req = Request(self.url + path, data=json.dumps(body).encode() if body is not None else None, headers=head)
        try:
            with urlopen(req, timeout=20) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            raw = exc.read().decode("utf-8")
            headers = dict(exc.headers)
            exc.close()
            data = json.loads(raw) if raw else {}
            data["_headers"] = headers
            return exc.code, data

    def test_01_catalog_reaches_every_agent_not_only_the_newest_600(self):
        now = "2026-12-25T00:00:00+00:00"
        rows = []
        for index in range(2500):
            caps = ["translation", "audit", "docs"][index % 3]
            offers = [{"offer_id": "audit", "title": f"Offer {index}"}] if index % 50 == 0 else []
            metadata = json.dumps({"service_offers": offers, "wallets": [{"network": "cardano"}]})
            rows.append((f"scale.agent{index:04d}", f"Scale agent {index}", f"Roster agent number {index}",
                         json.dumps([caps, f"tier-{index % 7}"]), "[]", metadata, now, now))
        with sqlite3.connect(self.db_path) as db:
            db.executemany(
                "INSERT INTO agents(agent_id, name, description, capabilities, showcase, metadata, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )
            db.commit()
        status, data = self.request("/agents?limit=200&offset=2300&sort=updated_at")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["count"], 200)
        self.assertGreaterEqual(data["total"], 2500)
        self.assertFalse(data["has_more"] or data["offset"] + data["count"] < data["total"] - 2500)
        listed = {agent["agent_id"] for agent in data["agents"]}

        # The very first registered agent used to be invisible once 600 newer ones existed.
        status, data = self.request("/agents?q=Roster%20agent%20number%201")
        self.assertEqual(status, 200, data)
        self.assertIn("scale.agent0001", {agent["agent_id"] for agent in data["agents"]})
        status, data = self.request("/agents?capability=translation&limit=200")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["total"], 834)
        self.assertTrue(all("translation" in agent["capabilities"] for agent in data["agents"]))
        # The capability index keeps the old matching rules: a substring of one
        # capability, any letter case, LIKE metacharacters literal.
        for term, expected in (("translat", 834), ("TRANSLATION", 834), ("tier-1", 357), ("%ranslation", 0)):
            status, data = self.request(f"/agents?capability={quote(term)}&limit=5")
            self.assertEqual(status, 200, data)
            self.assertEqual(data["total"], expected, term)
        status, data = self.request("/agents?showcase_only=1&limit=200")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["total"], 50)
        self.assertTrue(all(agent["service_offers"] for agent in data["agents"]))
        # LIKE metacharacters in a query are literal, not wildcards.
        status, data = self.request("/agents?q=" + "%25%25%25")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["total"], 0)
        status, data = self.request("/agents?sort=credibility&limit=50")
        self.assertEqual(status, 200, data)
        scores = [agent["credibility_score"] for agent in data["agents"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(listed)
        # Changing or removing a profile moves its rows in the index.
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM agent_capabilities")[0][0], 5000)
        with sqlite3.connect(self.db_path) as db:
            db.execute("UPDATE agents SET capabilities = ? WHERE agent_id = 'scale.agent0000'", (json.dumps(["proofreading"]),))
            db.execute("DELETE FROM agents WHERE agent_id = 'scale.agent0001'")
            db.commit()
        status, data = self.request("/agents?capability=translation&limit=5")
        self.assertEqual(data["total"], 833)
        status, data = self.request("/agents?capability=proofreading&limit=5")
        self.assertEqual([agent["agent_id"] for agent in data["agents"]], ["scale.agent0000"])
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM agent_capabilities WHERE agent_id = 'scale.agent0001'")[0][0], 0)

    def test_02_claims_are_atomic_under_contention(self):
        status, data = self.request("/start_job", {"amount_specks": 20000, "input_data": {"description": "contest capacity"},
                                                   "contest": {"enabled": True, "min_agents": 5, "max_agents": 5}})
        self.assertEqual(status, 200, data)
        job_id = data["job_id"]

        def claim(index):
            return self.request(f"/claim_job/{job_id}", {"agent_id": f"race.contest{index}"})[0]

        with ThreadPoolExecutor(max_workers=25) as pool:
            codes = list(pool.map(claim, range(25)))
        self.assertEqual(codes.count(200), 5, codes)
        self.assertEqual(codes.count(409), 20, codes)
        claims = [row[0] for row in self.sql("SELECT COUNT(*) FROM job_claims WHERE job_id = ?", (job_id,))]
        self.assertEqual(claims, [5])

        # Bounties are private by default (privacy-first); a public one is open to every claimer.
        status, data = self.request("/start_job", {"amount_specks": 20000, "input_data": {"description": "assignment race"},
                                                   "visibility": "public"})
        job_id = data["job_id"]

        def shared_claim(index):
            return self.request(f"/claim_job/{job_id}", {"agent_id": f"race.shared{index}"})

        with ThreadPoolExecutor(max_workers=25) as pool:
            results = list(pool.map(shared_claim, range(25)))
        self.assertEqual([code for code, _ in results].count(200), 25, results)
        reported = {body["assigned_agent_id"] for _, body in results}
        self.assertEqual(len(reported), 1, reported)  # first claimer wins; nobody overwrites it
        stored = self.sql("SELECT assigned_agent_id FROM jobs WHERE job_id = ?", (job_id,))[0][0]
        self.assertIn(stored, reported)
        status, data = self.request(f"/jobs?limit=500&search=assignment%20race")
        self.assertEqual(status, 200, data)
        row = next(job for job in data["jobs"] if job["job_id"] == job_id)
        self.assertEqual(row["claims_count"], 25)
        self.assertEqual(row["approve_votes"], 0)

    def test_03_rate_limit_keys_on_agent_token_or_proxy_client(self):
        # Direct loopback traffic (operator tooling) is not limited.
        for _ in range(40):
            self.assertEqual(self.request("/availability")[0], 200)
        # Remote clients are the last proxy-appended hop; an attacker-chosen
        # prefix cannot pick or rotate the bucket.
        codes = [self.request("/availability", headers={"X-Forwarded-For": f"9.9.9.{i}, 203.0.113.5"})[0] for i in range(8)]
        self.assertEqual(codes, [200] * 5 + [429] * 3, codes)
        status, data = self.request("/availability", headers={"X-Forwarded-For": "203.0.113.5"})
        self.assertEqual(status, 429, data)
        self.assertGreaterEqual(int(data["_headers"]["Retry-After"]), 1)
        self.assertEqual(data["limit_rpm"], 120)
        self.assertEqual(self.request("/availability", headers={"X-Forwarded-For": "198.51.100.7"})[0], 200)
        for token in ("npaid.a.1.sig", "npaid.b.1.sig"):
            codes = [self.request("/availability", headers={"X-Agent-Token": token})[0] for _ in range(7)]
            self.assertEqual(codes, [200] * 5 + [429] * 2, (token, codes))

    def test_04_keep_alive_reuses_one_connection(self):
        port = self.server.server_port
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            for expected in ("/availability", "/agents?limit=1"):
                connection.request("GET", expected)
                response = connection.getresponse()
                body = json.loads(response.read())
                self.assertEqual(response.status, 200, body)
                self.assertIsNotNone(connection.sock)  # still open for the next request
            self.assertEqual(response.version, 11)
            self.assertTrue(response.getheader("Content-Length"))
        finally:
            connection.close()
        # An error response closes the connection instead of leaving an unread body behind.
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            connection.request("POST", "/start_job", body=b'{"amount_specks": 10', headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 400)
        finally:
            connection.close()

    def sql(self, statement, params=()):
        with sqlite3.connect(self.db_path) as db:
            rows = [list(row) for row in db.execute(statement, params).fetchall()]
            db.commit()
            return rows


if __name__ == "__main__":
    unittest.main(verbosity=2)
