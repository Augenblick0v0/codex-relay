"""T05：按账户复核期 + 请求唯一 ID 的额度账本（合成数据，不触网）。"""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

from relay import account, guard, ledger, quota, quota_ledger, transport
from relay.store import Store

TZ = account.SHANGHAI_TZ
NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=TZ)


def snap(**kw):
    base = dict(ok=True, authorization_status="active", effective_tier="new",
                observed_at=NOW.isoformat(), amount_cents=50000,
                current_period_balance_cents=40000,
                balance_basis="inherited_lifetime_bound", next_review=5)
    base.update(kw)
    return base


class QuotaLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "store")

    def _session(self, run="run-q", task="task-q"):
        with self.store.tx() as db:
            return ledger.on_claim(db, run, task, 1)

    # ---- snapshot gate / old snapshots -------------------------------------

    def test_old_snapshot_without_money_is_not_usable(self):
        old = dict(ok=True, authorization_status="active",
                   effective_tier="new", observed_at=NOW.isoformat())
        st = quota_ledger.snapshot_status(old, NOW)
        self.assertFalse(st["usable"])
        self.assertEqual(st["reason"], "snapshot_fields_missing")
        self.assertIn("amount_cents", st["missing"])
        decision = quota_ledger.admit(self.store, "r-old", old, 10, now=NOW)
        self.assertFalse(decision["allowed"])

    def test_balance_without_basis_is_ambiguous(self):
        bad = snap(balance_basis=None)
        st = quota_ledger.snapshot_status(bad, NOW)
        self.assertFalse(st["usable"])
        self.assertIn("balance_basis", st["missing"])
        decision = quota_ledger.admit(self.store, "r-amb", bad, 10, now=NOW)
        self.assertFalse(decision["allowed"])
        self.assertEqual(decision["reason"], "snapshot_fields_missing")

    def test_inherited_lifetime_bound_is_a_conservative_ceiling(self):
        s = snap(amount_cents=50000, current_period_balance_cents=47210,
                 balance_basis="inherited_lifetime_bound")
        v = quota_ledger.view(self.store, s, NOW)
        self.assertTrue(v["usable"])
        self.assertEqual(v["available_cents"], 47210)
        d = quota_ledger.admit(self.store, "r-1", s, 1000, now=NOW)
        self.assertTrue(d["allowed"], d)
        v2 = quota_ledger.view(self.store, s, NOW)
        self.assertEqual(v2["open_cents"], 1000)
        self.assertEqual(v2["available_cents"], 46210)
        # 预留不动已消费；超可用即拒绝
        self.assertFalse(quota_ledger.admit(self.store, "r-2", s, 46211, now=NOW)["allowed"])

    def test_unknown_balance_cannot_spend_the_entire_grant(self):
        s = snap(current_period_balance_cents=None, balance_basis=None)
        self.assertFalse(quota_ledger.admit(self.store, 't-1', s, 1, now=NOW)['allowed'])
        self.assertFalse(quota_ledger.dispatch_allowed(self.store,None,NOW))

    def test_settled_debits_and_new_holds_are_not_reused(self):
        s = snap(current_period_balance_cents=600)
        quota_ledger.admit(self.store,'fee',s,500,now=NOW)
        quota_ledger.settle(self.store,'fee',450)
        with self.store.tx() as db:
            db.execute('UPDATE quota_ledger SET updated_at=?',(int(NOW.timestamp()),))
        self.assertFalse(quota_ledger.admit(self.store,'fee',s,500,now=NOW)['allowed'])
        self.assertFalse(quota_ledger.admit(self.store,'next',s,151,now=NOW)['allowed'])
        self.assertEqual(quota_ledger.view(self.store,s,NOW)['available_cents'],150)
        later=NOW+timedelta(seconds=1)
        s.update(observed_at=later.isoformat(),current_period_balance_cents=150)
        self.assertEqual(quota_ledger.view(self.store,s,later)['available_cents'],150)

    def test_explicit_review_and_net_balance(self):
        self.assertFalse(quota_ledger.dispatch_allowed(self.store,snap(review_pending=True),NOW))
        s=snap(balance_basis='platform_net_balance',current_period_balance_cents=500)
        quota_ledger.admit(self.store,'new',s,200,now=NOW)
        self.assertEqual(quota_ledger.view(self.store,s,NOW)['available_cents'],300)
        later=NOW+timedelta(seconds=1)
        s.update(observed_at=later.isoformat(),current_period_balance_cents=300)
        self.assertEqual(quota_ledger.view(self.store,s,later)['available_cents'],300)

    def test_same_request_id_is_idempotent_and_unique(self):
        s = snap()
        first = quota_ledger.admit(self.store, "req-unique-1", s, 500, now=NOW)
        self.assertTrue(first["allowed"])
        self.assertFalse(first.get("reused"))
        again = quota_ledger.admit(self.store, "req-unique-1", s, 500, now=NOW)
        self.assertTrue(again["allowed"])
        self.assertTrue(again["reused"])
        v = quota_ledger.view(self.store, s, NOW)
        self.assertEqual(v["open_cents"], 500)  # 只计一次

    def test_period_does_not_reset_across_midnight(self):
        a = snap(observed_at=NOW.isoformat(), next_review=5)
        b = snap(observed_at=(NOW + timedelta(days=1)).isoformat(), next_review=4)
        self.assertEqual(quota_ledger.period_key(a, NOW),
                         quota_ledger.period_key(b, NOW + timedelta(days=1)))
        quota_ledger.admit(self.store, "p-1", a, 700, now=NOW)
        v = quota_ledger.view(self.store, b, NOW + timedelta(days=1))
        self.assertEqual(v["open_cents"], 700)  # 跨日不清零
        # 跨月也不能清空复核周期
        n1 = snap(observed_at="2027-01-31T12:00:00+08:00", next_review=None)
        n2 = snap(observed_at="2027-02-01T12:00:00+08:00", next_review=None)
        self.assertEqual(quota_ledger.period_key(n1), quota_ledger.period_key(n2))

    def test_review_window_pause_blocks_admission(self):
        s = snap(window_judged=10, window_passed=1)
        st = quota_ledger.snapshot_status(s, NOW)
        self.assertFalse(st["usable"])
        self.assertEqual(st["reason"], "review_paused")
        self.assertFalse(quota_ledger.admit(self.store, "pw-1", s, 10, now=NOW)["allowed"])

    # ---- settlement / release lifecycle ------------------------------------

    def test_settle_is_idempotent_and_release_only_for_not_sent(self):
        s = snap()
        quota_ledger.admit(self.store, "s-1", s, 3000, now=NOW)
        self.assertTrue(quota_ledger.settle(self.store, "s-1", 1200)["changed"])
        # second settle never double-counts
        quota_ledger.settle(self.store, "s-1", 9999)
        v = quota_ledger.view(self.store, s, NOW)
        self.assertEqual(v["settled_cents"], 1200)
        self.assertEqual(v["open_cents"], 0)

        quota_ledger.admit(self.store, "s-2", s, 3000, now=NOW)
        self.assertTrue(quota_ledger.release(self.store, "s-2", "not_sent")["changed"])
        self.assertFalse(quota_ledger.release(self.store, "s-2", "again")["changed"])
        self.assertEqual(quota_ledger.settle(self.store, "s-2", 10)["state"], "released")

    def test_concurrent_admission_only_one_fits(self):
        s = snap(amount_cents=1000, current_period_balance_cents=1000)
        def call(i):
            return quota_ledger.admit(self.store, "c-%d" % i, s, 600, now=NOW)["allowed"]
        with ThreadPoolExecutor(4) as pool:
            got = list(pool.map(call, range(4)))
        self.assertEqual(got.count(True), 1)

    # ---- wiring: guard.budget + ledger.finish_request ---------------------

    def test_waits_for_current_read_only_and_never_grants_from_failure(self):
        from unittest.mock import patch
        self.store.meta('account',{'ok':False})
        self.store.meta('account_sync',{'state':'failed'})
        with patch('time.sleep') as sleeper:
            guard._await_snapshot(self.store)
            sleeper.assert_not_called()
        self.store.meta('account_sync',{'state':'running'})
        with patch('time.sleep',side_effect=lambda _:self.store.meta('account_sync',{'state':'failed'})) as sleeper:
            guard._await_snapshot(self.store)
            sleeper.assert_called_once()
        self.assertFalse(quota_ledger.dispatch_allowed(self.store,self.store.meta('account')))

    def test_guard_budget_enforces_quota_and_ledger_settles(self):
        live = datetime.now(TZ)
        s = snap(observed_at=live.isoformat())
        sid = self._session()
        L = ledger.Ledger(self.store)
        req = L.begin_request(sid, source_id="request:q:1")
        self.store.meta("account", s)
        meta = dict(model="x", max_output=100, estimated_input=1000)
        opts = dict(task_cost_limit_micros=10 ** 9, price_input=1,
                    price_cached=0, price_output=1)
        guard.budget(self.store, ("run-q", "task-q"), meta, opts)
        self.assertTrue(meta["quota_admission"]["allowed"])
        quote_cents = meta["quota_admission"]["estimate_cents"]
        v = quota_ledger.view(self.store, s, live)
        self.assertGreater(v["open_cents"], 0)

        L.mark_request(req, sent=1, meta=meta)
        self.assertEqual(json.loads(L.request(req)["meta"])["quota_admission"]["allowed"], True)
        usage = dict(input_tokens=1000, output_tokens=500,
                     cached_input_tokens=0, total_tokens=1500)
        closed = L.finish_request(req, terminal="complete", usage=usage)
        row = quota_ledger.view(self.store, s, live)
        self.assertEqual(row["open_cents"], 0)
        self.assertGreaterEqual(row["settled_cents"], 1)
        self.assertEqual(closed["terminal"], "complete")
        self.assertEqual(quote_cents, meta["quota_admission"]["estimate_cents"])

    def test_guard_budget_blocks_old_snapshot_without_money(self):
        sid = self._session()
        L = ledger.Ledger(self.store)
        L.begin_request(sid, source_id="request:q:2")
        old = dict(ok=True, authorization_status="active",
                   effective_tier="new", observed_at=NOW.isoformat())
        self.store.meta("account", old)
        meta = dict(model="x", max_output=100, estimated_input=1000)
        opts = dict(task_cost_limit_micros=10 ** 9, price_input=1,
                    price_cached=0, price_output=1)
        with self.assertRaises(ValueError):
            guard.budget(self.store, ("run-q", "task-q"), meta, opts)

    def test_guard_budget_fails_closed_without_request_id(self):
        with self.store.tx() as db:
            ledger.on_claim(db, "run-n", "task-n", 1)
        self.store.meta("account", snap())
        meta = dict(model="x", max_output=100, estimated_input=1000)
        opts = dict(task_cost_limit_micros=10 ** 9, price_input=1,
                    price_cached=0, price_output=1)
        with self.assertRaises(ValueError):
            guard.budget(self.store, ("run-n", "task-n"), meta, opts)

    def test_timeout_keeps_reservation_pending(self):
        s = snap()
        quota_ledger.admit(self.store, "to-1", s, 1000, now=NOW)
        res = quota_ledger.on_request_closed(self.store, dict(
            request_id="to-1", terminal="timeout", sent=1))
        self.assertEqual(res["state"], "pending")
        v = quota_ledger.view(self.store, s, NOW)
        self.assertEqual(v["open_cents"], 1000)
        self.assertEqual(v["settled_cents"], 0)

    # ---- scheduler entry gate ----------------------------------------------

    def test_dispatch_gate_unknown_money_blocks(self):
        self.assertFalse(quota_ledger.dispatch_allowed(
            self.store, dict(ok=True, authorization_status="active")))
        bad = snap(balance_basis=None)
        self.assertFalse(quota_ledger.dispatch_allowed(self.store, bad, NOW))
        self.assertTrue(quota_ledger.dispatch_allowed(self.store, snap(), NOW))


class QuotaPrereviewTests(unittest.TestCase):
    def test_reference_windows_and_boundaries_never_grant_access(self):
        for tier,judged,passed,expected in [('new',5,5,4),('new',10,10,8),('new',10,9,2),
            ('B',10,5,2),('B',10,6,4),('B',10,7,4),('B',10,8,8),('C',10,10,1),
            ('A',20,17,None),('A',20,18,16),('A',20,19,32),('S',20,18,None),('S',20,19,32)]:
            ref=quota.quality_reference(tier,judged,passed)
            self.assertEqual(ref['limit'],expected)
            self.assertFalse(ref['grants_authorization'])
        self.assertIsNone(quota.quality_reference('new',21,20,inherited=True)['limit'])
        self.assertEqual(quota.quality_reference('new',4,4)['allowance_cents'],12000)
        self.assertEqual(quota.quality_reference('new',10,8)['allowance_cents'],20000)
        sample=[dict(task_id=str(i),passed=True) for i in range(51)]
        self.assertFalse(quota.quality_window(sample[:20]*3)['complete'])
        self.assertEqual(quota.quality_window(sample)['visible'],50)

    def test_pre_review_80_percent(self):
        self.assertTrue(quota.pre_review_gate(40000, 50000)["due"])
        self.assertFalse(quota.pre_review_gate(39999, 50000)["due"])
        self.assertFalse(quota.pre_review_gate(None, 50000)["due"])
        g = quota.pre_review_gate(45000, 50000)
        self.assertTrue(g["advisory"])
        self.assertFalse(g["grants_authorization"])

    def test_tier_quota_keeps_review_step_and_first_grant_separate(self):
        b = quota.tier_quota_cents("B")
        self.assertEqual(b["first_grant_cents"], 60000)
        self.assertEqual(b["review_step_cents"], 30000)
        self.assertIsNone(quota.tier_quota_cents("Z"))


if __name__ == "__main__":
    unittest.main()
