"""Local-only fixtures. Do not run Docker or open an actual model transport."""
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch
from uuid import uuid4

from relay import cli, container, engine, media, release, retention
from relay.store import Store
from tests.test_core import Fixture


class RetainedHistory(Fixture):
    def setUp(self):
        super().setUp()
        self.submit()
        self.key = self.db.claim()
        self.sid = self.db.ledger.current_session(*self.key)['session_id']
        self.thread = str(uuid4())
        self.db.ledger.update_session(self.sid, thread_id=self.thread)
        self.registered = retention.register(self.db, self.sid)
        self.live = self.registered['live']
        self.archive = self.live.parent / 'history.enc'
        self.keyfile = retention._key_path(self.db.root, self.sid)
        self.relative = Path('sessions/2026/12/27') / f'rollout-2026-12-27T10-10-00-{self.thread}.jsonl'
        self.path = self.live / 'relay-session-fixture/home/.codex' / self.relative
        self.path.parent.mkdir(parents=True)
        self.cid = 'c' * 64
        (self.live.parent / 'container.id').write_text(self.cid)
        self.info = dict(id=self.cid, name=self.registered['name'], session_id=self.sid,
                         running=False, finished_at=1800000000)
        self.deadline = self.info['finished_at'] + 86400
        self.data = (json.dumps(dict(type='session_meta', payload=dict(id=self.thread))) +
                     '\n{"type":"event_msg","payload":{"text":"ORIGINAL_INPUT_SENTINEL"}}\n').encode()
        self.path.write_bytes(self.data)
        inspect = patch.object(retention, '_inspect', return_value=self.info)
        self.inspect = inspect.start()
        self.addCleanup(inspect.stop)
        remove = patch.object(retention, '_remove')
        self.remove = remove.start()
        self.addCleanup(remove.stop)

    def status(self):
        return retention.public_status(self.db.root, self.sid, now=self.deadline - 1)

    def finish(self):
        self.db.finish(self.key, 'blocked', 'fixture')
        retention.close_worker(self.db, self.sid)

    def test_seal_rollout_only_and_reopen_before_expiry(self):
        (self.live / 'unrelated').write_text('other private data')
        self.finish()
        self.assertFalse(self.live.exists())
        self.assertNotIn(self.keyfile.parent, self.archive.parents)
        for path in (self.archive, self.keyfile):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertNotIn(b'ORIGINAL_INPUT_SENTINEL', path.read_bytes())
        self.assertEqual(self.status(), dict(state='retained', expires_at=self.deadline, has_history=True))
        self.db = Store(self.db.root)
        retention.finish(self.db, self.sid, now=self.deadline - 1)
        self.assertEqual(retention.history(self.db.root, self.sid, now=self.deadline - 1),
                         (self.relative, self.data))
        with self.assertRaisesRegex(ValueError, 'history_unavailable'):
            retention.history(self.db.root, self.sid, now=self.deadline)
        self.remove.assert_not_called()
        self.assertEqual(retention.public_status(self.db.root, self.sid, now=self.deadline),
                         dict(state='cleanup_pending', expires_at=self.deadline, has_history=False))

    def test_tampering_or_missing_key_is_not_readable(self):
        self.finish()
        original = self.archive.read_bytes()
        self.archive.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, 'invalid_rollout'):
            retention.history(self.db.root, self.sid, now=self.deadline - 1)
        self.keyfile.unlink()
        self.assertFalse(self.status()['has_history'])

    def test_wrong_thread_metadata_is_never_kept(self):
        self.path.write_bytes(self.data.replace(self.thread.encode(), str(uuid4()).encode()))
        self.finish()
        self.assertFalse(self.status()['has_history'])
        self.assertFalse(self.archive.exists())

    def test_symlink_and_outside_path_ignored(self):
        outside = self.root / 'outside'
        self.path.rename(outside)
        self.path.symlink_to(outside)
        self.finish()
        self.assertFalse(self.status()['has_history'])
        self.assertEqual(outside.read_bytes(), self.data)
        self.assertIsNone(retention.public_status(self.db.root, '../' + self.sid))
        with self.assertRaises(ValueError):
            retention.history(self.db.root, str(outside))

    def test_hardlink_never_archived(self):
        outside = self.root / 'outside'
        os.link(self.path, outside)
        self.finish()
        self.assertFalse(self.status()['has_history'])
        self.assertEqual(outside.read_bytes(), self.data)

    def test_recovery_after_transient_disk_error_uses_first_deadline(self):
        with patch.object(retention, '_delete_tree', side_effect=OSError):
            self.finish()
        self.assertTrue(self.archive.exists())
        self.assertEqual(self.status()['state'], 'unavailable')
        self.info['finished_at'] += 123
        self.archive.write_bytes(b'incomplete archive')
        retention.expire(Store(self.db.root), now=self.deadline - 1)
        self.assertEqual(self.status()['expires_at'], self.deadline)
        self.assertEqual(retention.history(self.db.root, self.sid, now=self.deadline - 1)[1], self.data)
        self.assertFalse(self.live.exists())

    def test_lost_docker_at_expiry_erases_key_and_retries_later(self):
        self.finish()
        self.inspect.side_effect = OSError('offline')
        retention.expire(self.db, now=self.deadline)
        self.remove.assert_not_called()
        self.assertFalse(self.keyfile.exists())
        self.assertFalse(self.status()['has_history'])
        self.inspect.side_effect = None
        retention.expire(self.db, now=self.deadline + 60)
        self.remove.assert_called_once_with(self.cid)
        self.assertFalse(self.live.parent.exists())

    def test_cancel_with_failed_stop_then_restart_does_not_touch_live_contents(self):
        self.db.cancel(self.key[0])
        self.info['running'] = True
        with patch.object(retention, '_stop', side_effect=OSError):
            retention.close_worker(self.db, self.sid)
        self.assertTrue(self.path.is_file())
        self.assertFalse(self.archive.exists())
        self.assertEqual(self.status()['state'], 'unavailable')
        with patch.object(retention, '_stop', side_effect=lambda i: i.update(running=False)) as stop:
            retention.expire(Store(self.db.root), now=self.deadline - 1)
        stop.assert_called_once()
        self.assertTrue(self.status()['has_history'])
        self.assertEqual(self.db.get(self.key)['state'], 'cancelled')
        self.remove.assert_not_called()

    def test_changed_id_cannot_stop_or_delete_replacement_container(self):
        self.info.update(id='a' * 64, running=True)
        with patch.object(retention, '_stop') as stop:
            retention.close_worker(self.db, self.sid)
            stop.assert_not_called()
        self.assertTrue(self.path.is_file())
        self.info.update(id=self.cid, running=False)
        self.finish()
        self.info.update(id='a' * 64)
        retention.expire(self.db, now=self.deadline)
        self.remove.assert_not_called()

    def test_daemon_restart_seals_and_reaps_even_when_dispatch_is_disabled(self):
        def one_cycle(now):
            with patch.object(engine, 'Store', return_value=Store(self.db.root)), \
                 patch.object(engine, 'config', return_value={'enabled': False}), \
                 patch.object(engine.account_sync, 'tick'), patch.object(media, 'expire'), \
                 patch.object(engine.time, 'time', return_value=now), \
                 patch.object(engine.time, 'sleep', side_effect=StopIteration), \
                 patch.object(container, 'stop') as legacy_stop, \
                 patch.object(engine, 'key_material') as key_material:
                with self.assertRaises(StopIteration):
                    engine.daemon()
                key_material.assert_not_called()
                return legacy_stop

        self.db.change(self.key, state='waiting', question='fixture')
        first = one_cycle(self.deadline - 1)
        first.assert_called_once_with((self.key[0] + '-verify', self.key[1]))
        self.assertEqual(self.db.get(self.key)['state'], 'blocked')
        self.assertTrue(self.status()['has_history'])
        self.remove.assert_not_called()
        one_cycle(self.deadline).assert_not_called()
        self.remove.assert_called_once_with(self.cid)
        self.assertEqual(self.status()['state'], 'expired')
        self.assertFalse(self.db.ledger.requests(self.sid))

    def test_handoff_does_not_overwrite_or_expire_the_successor(self):
        retention.close_worker(self.db, self.sid)
        self.db.finish(self.key, 'queued', 'handoff')
        self.assertEqual(self.db.claim(), self.key)
        successor = self.db.ledger.current_session(*self.key)
        self.assertEqual(successor['predecessor_id'], self.sid)
        second = retention.register(self.db, successor['session_id'])
        self.assertNotEqual(self.registered['name'], second['name'])
        self.assertTrue(self.status()['has_history'])
        retention.expire(self.db, now=self.deadline)
        self.remove.assert_called_once_with(self.cid)
        self.assertTrue(second['live'].is_dir())
        self.assertEqual(retention.public_status(self.db.root, successor['session_id']),
                         dict(state='active', expires_at=None, has_history=False))
        self.assertEqual(self.db.ledger.current_session(*self.key), successor)

    def test_only_real_workers_survive_container_exit(self):
        cfg = dict(self.cfg, pin=dict(runtime_image='img', codex_dir='/fixture',
                                      bridge_path='/bridge', codex_version='fixture'))
        worker = container.flags(self.key, self.repo, 'img', self.root / 'gate', cfg,
                                 retained=self.registered)
        verify = container.flags(self.key, self.repo, 'img', cfg=cfg)
        self.assertNotIn('--rm', worker)
        self.assertIn('--restart=no', worker)
        self.assertIn(retention.LABEL + '=' + self.sid, worker)
        self.assertIn('RELAY_STATE_ROOT=/relay-state', worker)
        self.assertIn(str(self.live.parent / 'container.id'), worker)
        self.assertNotIn(str(self.keyfile), ' '.join(worker))
        self.assertIn('--rm', verify)
        self.assertNotIn('/relay-state', ' '.join(verify))
        for cmd in (worker, verify):
            self.assertEqual(cmd[cmd.index('--network') + 1], 'none')

    def test_resume_check_is_isolated_read_only_and_not_an_mcp_tool(self):
        self.finish()
        session = self.db.ledger.session(self.sid)
        self.assertNotIn('check-resume', cli.COMMANDS)
        with patch('relay.retention.time.time', return_value=self.deadline - 1), \
             patch.object(release, 'ReleaseStore') as versions, \
             patch.object(release, '_package_files', return_value={'bin/codex': 'ok'}), \
             patch.object(release, 'sha256_file', return_value='bridge'), \
             patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'2\n')) as run:
            instance = versions.return_value
            instance.root = self.root
            instance.verify_run.return_value = dict(codex_version='v', codex_sha256='ok',
                bridge_path=str(self.root/'bridge'), bridge_sha256='bridge')
            instance.state.return_value = dict(paused={}, releases={'v': dict(
                package='package', source='official-sigstore', sha256='ok', runtime_image='img',
                bridge='bridge', bridge_sha256='bridge', package_files={'bin/codex': 'ok'})})
            result = container.check_resume(self.db, self.sid, self.cfg)
            instance.claim.assert_not_called()
            instance.verify_run.assert_called_once_with(self.key[0])
        self.assertEqual(result, dict(same_thread=True, turns=2, expires_at=self.deadline))
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index('--network') + 1], 'none')
        self.assertIn('--rm', cmd)
        self.assertIn('thread/resume', cmd[-1])
        for forbidden in ('thread/start', 'turn/start', 'ORIGINAL_INPUT_SENTINEL', 'dst=/gate', 'dst=/work'):
            self.assertNotIn(forbidden, ' '.join(cmd))
        self.assertTrue(run.call_args.kwargs['input'].endswith(self.data))
        self.assertEqual(self.db.ledger.session(self.sid), session)
        self.assertFalse(self.db.ledger.requests(self.sid))
