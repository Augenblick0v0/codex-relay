"""Offline black-box lifecycle tests for relay.retention.

Uses temporary stores, integer clock values and mocked Docker probe/remove
functions only: no real container, service, credential or user data.
"""
from pathlib import Path
from unittest.mock import patch

from relay import retention
from relay.store import Store
from tests.test_core import Fixture

DAY = 86400
T0 = 1_800_000_000
CID = "a" * 64


class RetentionLifecycle(Fixture):
    def setUp(self):
        super().setUp()
        self.removed = []
        # Simulate Docker from registration onwards, including the first
        # inspection on finish. A unit test must never invoke the host CLI.
        self.containers = {}
        self.docker(self.containers)

    def new_session(self, register=True, finish_at=T0, ident=CID):
        self.submit()
        key = self.db.claim()
        sid = self.db.ledger.current_session(*key)["session_id"]
        info = retention.register(self.db, sid) if register else None
        if info:
            (info['live'].parent / 'container.id').write_text(ident)
            self.containers[info['name']] = self.container(info, sid, ident=ident)
        if finish_at is not None:
            self.db.finish(key, "blocked", "synthetic")
            retention.finish(self.db, sid, now=finish_at)
        return key, sid, info

    def state(self, sid, now):
        return retention.public_status(self.db.root, sid, now=now)["state"]

    def docker(self, containers, remove=None):
        def default_remove(container_id):
            self.removed.append(container_id)
        for patcher in (
            patch.object(retention, "_inspect", side_effect=containers.get),
            patch.object(retention, "_remove", side_effect=remove or default_remove),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def container(info, sid, running=False, ident=CID):
        return {"id": ident, "name": info["name"],
                "session_id": sid, "running": running}

    def test_retained_before_24h_then_exact_boundary_cleanup_is_idempotent(self):
        key, sid, info = self.new_session()
        self.assertIsInstance(info["live"], Path)
        self.assertTrue(info["name"])
        status = retention.public_status(self.db.root, sid, now=T0)
        self.assertEqual(status["state"], "retained")
        self.assertEqual(status["expires_at"], T0 + DAY)
        self.assertIs(status["has_history"], False)
        legacy = self.new_session(register=False, finish_at=None)[1]
        self.assertIsNone(retention.public_status(self.db.root, legacy, now=T0))

        self.docker({info["name"]: self.container(info, sid)})
        retention.expire(self.db, now=T0 + DAY - 1)
        self.assertEqual(self.removed, [])
        self.assertEqual(self.state(sid, T0 + DAY - 1), "retained")
        retention.expire(self.db, now=T0 + DAY)
        self.assertEqual(self.removed, [CID])
        self.assertEqual(self.state(sid, T0 + DAY), "expired")
        retention.expire(self.db, now=T0 + DAY)
        self.assertEqual(self.removed, [CID])

    def test_expire_only_removes_the_expired_sessions_own_container(self):
        _, a_sid, a_info = self.new_session()
        _, b_sid, b_info = self.new_session(finish_at=T0 + 1000, ident="b" * 64)
        _, c_sid, c_info = self.new_session(finish_at=None, ident="c" * 64)
        a_id, b_id = "a" * 64, "b" * 64
        containers = {
            a_info["name"]: self.container(a_info, a_sid, ident=a_id),
            b_info["name"]: self.container(b_info, b_sid, ident=b_id),
            c_info["name"]: self.container(c_info, c_sid, running=True, ident="c" * 64),
        }
        self.docker(containers)
        retention.expire(self.db, now=T0 + DAY)
        self.assertEqual(self.removed, [a_id])
        self.assertEqual(self.state(b_sid, T0 + DAY), "retained")
        self.assertEqual(self.state(c_sid, T0 + DAY), "active")
        retention.expire(self.db, now=T0 + 1000 + DAY)
        self.assertCountEqual(self.removed, [a_id, b_id])
        self.assertNotIn("c" * 64, self.removed)

    def test_running_container_is_protected_until_it_stops(self):
        _, sid, info = self.new_session()
        containers = {info["name"]: self.container(info, sid, running=True)}
        self.docker(containers)
        retention.expire(self.db, now=T0 + DAY)
        self.assertEqual(self.removed, [])
        self.assertNotEqual(self.state(sid, T0 + DAY), "expired")
        containers[info["name"]]["running"] = False
        retention.expire(self.db, now=T0 + DAY + 1)
        self.assertEqual(self.removed, [CID])

    def test_same_named_foreign_container_is_not_removed(self):
        _, sid, info = self.new_session()
        foreign = self.container(info, "ses_foreign", ident="f" * 64)
        self.docker({info["name"]: foreign})
        retention.expire(self.db, now=T0 + DAY)
        self.assertEqual(self.removed, [])
        self.assertNotEqual(self.state(sid, T0 + DAY), "expired")

    def test_missing_container_is_treated_as_already_expired(self):
        _, sid, info = self.new_session()
        self.docker({})
        retention.expire(self.db, now=T0 + DAY)
        self.assertEqual(self.removed, [])
        self.assertEqual(self.state(sid, T0 + DAY), "expired")

    def test_store_reopen_does_not_extend_the_deadline(self):
        _, sid, info = self.new_session()
        before = retention.public_status(self.db.root, sid, now=T0)["expires_at"]
        self.db = Store(self.root / "store")
        self.assertEqual(
            retention.public_status(self.db.root, sid, now=T0 + DAY - 1)["expires_at"],
            before,
        )
        self.docker({info["name"]: self.container(info, sid)})
        retention.expire(self.db, now=T0 + DAY - 1)
        self.assertEqual(self.removed, [])
        retention.expire(self.db, now=T0 + DAY)
        self.assertEqual(self.removed, [CID])

    def test_expiry_leaves_work_files_and_ledger_alone(self):
        key, sid, info = self.new_session()
        # This is the task's work directory. live/ is the disposable HOME.
        session = self.db.root / key[0] / key[1] / 's1'
        work = session / 'work' / 'note.txt'
        work.parent.mkdir(parents=True)
        work.write_text("synthetic work\n", encoding="utf-8")
        for name in ('candidate.patch', 'HANDOFF.md'):
            (session / name).write_text(name)
        ledger_session = self.db.ledger.session(sid)
        ledger_events = self.db.ledger.events(sid, limit=1000)
        job = self.db.get(key)
        self.docker({info["name"]: self.container(info, sid)})
        retention.expire(self.db, now=T0 + DAY)
        self.assertEqual(self.removed, [CID])
        self.assertEqual(work.read_text(encoding="utf-8"), "synthetic work\n")
        self.assertFalse(info['live'].parent.exists())
        for name in ('candidate.patch', 'HANDOFF.md'):
            self.assertEqual((session / name).read_text(), name)
        self.assertEqual(self.db.ledger.session(sid), ledger_session)
        self.assertEqual(self.db.ledger.events(sid, limit=1000), ledger_events)
        self.assertEqual(self.db.get(key), job)

    def test_failed_cleanup_is_recorded_and_retryable(self):
        _, sid, info = self.new_session()
        attempts = []

        def flaky_remove(container_id):
            attempts.append(container_id)
            if len(attempts) == 1:
                raise OSError("synthetic cleanup failure")

        self.docker({info["name"]: self.container(info, sid)}, remove=flaky_remove)
        retention.expire(self.db, now=T0 + DAY)
        self.assertEqual(attempts, [CID])
        self.assertEqual(self.state(sid, T0 + DAY), "cleanup_pending")
        retention.expire(self.db, now=T0 + DAY)
        self.assertEqual(attempts, [CID, CID])
        self.assertEqual(self.state(sid, T0 + DAY), "expired")
        retention.expire(self.db, now=T0 + DAY + 1)
        self.assertEqual(attempts, [CID, CID])
