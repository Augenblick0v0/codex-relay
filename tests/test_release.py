"""Offline release-manager tests for the official Codex CLI updater.

No network, Docker, real Codex binary or upstream endpoint is used.  A tiny
shell script stands in for ``codex --version`` and every signature is made
with a throw-away test key that this file generates deterministically.
"""
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import threading
import unittest

from relay import release


def write_tar(path, entries):
    """Create a tar.gz from {arcname: (bytes, mode)} entries."""
    with tarfile.open(path, 'w:gz') as tar:
        for name, (data, mode) in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            import io as _io
            tar.addfile(info, _io.BytesIO(data))


def make_package_archive(directory, version, reported=None, tag=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    tag = tag or 'codex-%s' % version
    reported = reported or version
    script = ('#!/bin/sh\n'
              'if [ "$1" = "--version" ]; then\n'
              '  echo "codex-cli %s"\n'
              '  exit 0\n'
              'fi\n'
              'echo usage >&2\n'
              'exit 2\n' % reported)
    archive = directory / ('%s.tar.gz' % tag)
    write_tar(archive, {
        tag + '/bin/codex': (script.encode('utf-8'), 0o755),
        tag + '/README.txt': (b'release fixture\n', 0o644),
    })
    return archive


def release_document_entry(version, *, digest=None, size=100, prerelease=False,
                           draft=False, asset=release.ASSET, tag=None,
                           url=None):
    tag = tag or release.TAG_PREFIX + version
    digest = digest or ('a' * 64)
    url = url or ('https://github.com/openai/codex/releases/download/%s/%s' % (tag, asset))
    return {
        'tag_name': tag,
        'draft': draft,
        'prerelease': prerelease,
        'assets': [{
            'name': asset,
            'digest': 'sha256:' + digest,
            'size': size,
            'browser_download_url': url,
        }],
    }


class Fixture(unittest.TestCase):
    """Build real archives and signed attestations entirely in temp dirs."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)
        self.seed = hashlib.sha256(b'codex-relay-offline-test-key').digest()
        self.public = release.ed25519_public_key(self.seed).hex()
        self.policy = {
            'repository': 'openai/codex',
            'asset': release.ASSET,
            'tag_prefix': release.TAG_PREFIX,
            'issuer': 'https://token.actions.githubusercontent.com',
            'identity_template': 'https://github.com/openai/codex/.github/workflows/release.yml@refs/tags/rust-v{version}',
            'keys': [{
                'keyid': 'offline-test-key',
                'algorithm': 'ed25519',
                'public_key': self.public,
            }],
        }
        self.root = self.tmp / 'store'
        self.store = release.ReleaseStore(self.root, self.policy)
        self.bridge = self.tmp / 'bridge.py'
        self.bridge.write_text('# offline bridge fixture\n', encoding='utf-8')
        self.runtime = 'sha256:' + ('b' * 64)
        self.counter = 0

    def candidate_fixture(self, version, *, reported=None):
        self.counter += 1
        archive = make_package_archive(
            self.tmp / ('input-%d' % self.counter), version, reported=reported,
            tag='codex-%s-%d' % (version, self.counter),
        )
        digest = release.sha256_file(archive)
        size = archive.stat().st_size
        tag = release.TAG_PREFIX + version
        candidate = release.Candidate(
            version=version, tag=tag, asset=release.ASSET,
            url='https://github.com/openai/codex/releases/download/%s/%s' % (tag, release.ASSET),
            sha256=digest, size=size,
            attestation_url='https://github.com/openai/codex/releases/download/%s/%s.sigstore' % (tag, release.ASSET),
        )
        attestation = self.attestation_for(candidate)
        return candidate, attestation, archive

    def attestation_for(self, candidate, **overrides):
        value = {
            'schema': release.ATTESTATION_SCHEMA,
            'repository': 'openai/codex',
            'issuer': self.policy['issuer'],
            'identity': self.policy['identity_template'].format(version=candidate.version, tag=candidate.tag),
            'version': candidate.version,
            'tag': candidate.tag,
            'asset': candidate.asset,
            'sha256': candidate.sha256,
            'size': candidate.size,
            'keyid': 'offline-test-key',
        }
        value.update(overrides)
        signature = release.ed25519_sign(self.seed, release.attestation_bytes(value))
        value['signature'] = base64.b64encode(signature).decode('ascii')
        return value

    def prepare(self, candidate, attestation, archive):
        return self.store.prepare(
            candidate, source=archive, attestation=attestation,
            runtime_image=self.runtime, bridge_source=self.bridge,
        )

    def promote_version(self, version):
        candidate, attestation, archive = self.candidate_fixture(version)
        prepared = self.prepare(candidate, attestation, archive)
        self.store.promote(prepared)
        return prepared


class Ed25519Test(unittest.TestCase):
    def test_rfc8032_vector_one(self):
        seed = bytes.fromhex('9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60')
        public = bytes.fromhex('d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a')
        signature = bytes.fromhex(
            'e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155'
            '5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b')
        self.assertEqual(release.ed25519_public_key(seed), public)
        self.assertEqual(release.ed25519_sign(seed, b''), signature)
        self.assertTrue(release.ed25519_verify(public, b'', signature))
        self.assertFalse(release.ed25519_verify(public, b'x', signature))
        self.assertFalse(release.ed25519_verify(public, b'', signature[:-1] + b'\x00'))


class SelectionTest(unittest.TestCase):
    def test_selects_newest_stable_official_only(self):
        document = [
            release_document_entry('0.179.0'),
            release_document_entry('0.180.0'),
            release_document_entry('0.181.0', prerelease=True),
            release_document_entry('0.182.0', draft=True),
            release_document_entry('0.183.0', asset='other.tar.gz'),
            release_document_entry('0.184.0', digest='not-a-sha'),
            release_document_entry('0.185.0', url='https://example.invalid/codex.tar.gz'),
        ]
        chosen = release.select_candidate(document, current_version='0.179.0')
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.version, '0.180.0')
        self.assertEqual(chosen.tag, 'rust-v0.180.0')

    def test_current_and_downgrades_are_never_selected(self):
        document = [release_document_entry('0.178.0'), release_document_entry('0.180.0')]
        self.assertIsNone(release.select_candidate(document, current_version='0.180.0'))
        self.assertIsNone(release.select_candidate(document, current_version='0.181.0'))

    def test_paused_version_is_skipped(self):
        document = [release_document_entry('0.179.0'), release_document_entry('0.180.0')]
        chosen = release.select_candidate(document, current_version='0.178.0', paused=['0.180.0'])
        self.assertEqual(chosen.version, '0.179.0')

    def test_validate_candidate_rejects_foreign_url(self):
        candidate = release.Candidate(
            '0.180.0', 'rust-v0.180.0', release.ASSET,
            'https://evil.example/codex.tar.gz', 'a' * 64, 1,
        )
        with self.assertRaises(release.VerificationError):
            release.validate_candidate(candidate)


class AttestationTest(Fixture):
    def test_good_attestation_verifies(self):
        candidate, attestation, _ = self.candidate_fixture('0.180.0')
        release.verify_attestation(attestation, candidate, self.policy)

    def test_wrong_identity_is_rejected(self):
        candidate, attestation, _ = self.candidate_fixture('0.180.0')
        attestation['identity'] = 'https://github.com/attacker/repo/.github/workflows/release.yml@refs/tags/rust-v0.180.0'
        attestation['signature'] = base64.b64encode(
            release.ed25519_sign(self.seed, release.attestation_bytes(attestation))).decode()
        with self.assertRaises(release.VerificationError):
            release.verify_attestation(attestation, candidate, self.policy)

    def test_other_version_digest_and_key_are_rejected(self):
        candidate, attestation, _ = self.candidate_fixture('0.180.0')
        for key, value in [('version', '0.181.0'), ('sha256', 'c' * 64),
                           ('keyid', 'unknown'), ('issuer', 'https://example.invalid')]:
            changed = dict(attestation)
            changed[key] = value
            with self.subTest(key=key), self.assertRaises(release.VerificationError):
                release.verify_attestation(changed, candidate, self.policy)

    def test_tampered_signature_is_rejected(self):
        candidate, attestation, _ = self.candidate_fixture('0.180.0')
        raw = bytearray(base64.b64decode(attestation['signature']))
        raw[0] ^= 1
        attestation['signature'] = base64.b64encode(bytes(raw)).decode()
        with self.assertRaises(release.VerificationError):
            release.verify_attestation(attestation, candidate, self.policy)

    def test_policy_key_mismatch_is_rejected(self):
        candidate, attestation, _ = self.candidate_fixture('0.180.0')
        other = dict(self.policy)
        other['keys'] = [dict(self.policy['keys'][0], public_key='00' * 32)]
        with self.assertRaises(release.VerificationError):
            release.verify_attestation(attestation, candidate, other)


class StoreTest(Fixture):
    def test_prepare_records_verification_and_does_not_promote(self):
        candidate, attestation, archive = self.candidate_fixture('0.180.0')
        prepared = self.prepare(candidate, attestation, archive)
        self.assertTrue(prepared['verification']['ok'])
        self.assertEqual(prepared['verification']['checks'], ['layout', 'version'])
        self.assertEqual(prepared['release']['version'], '0.180.0')
        self.assertIsNone(self.store.state()['current'])
        self.assertEqual(self.store.state()['generation'], 0)

    def test_duplicate_update_is_idempotent(self):
        candidate, attestation, archive = self.candidate_fixture('0.180.0')
        prepared = self.prepare(candidate, attestation, archive)
        first = self.store.promote(prepared)
        generation = first['generation']
        again = self.store.promote(prepared)
        self.assertEqual(again['generation'], generation)
        self.assertEqual(again['current'], '0.180.0')
        self.assertEqual(len(again['history']), 1)

    def test_unverified_prepared_token_cannot_be_promoted(self):
        candidate, attestation, archive = self.candidate_fixture('0.180.0')
        prepared = self.prepare(candidate, attestation, archive)
        path = self.root / 'prepared' / (prepared['prepared_id'] + '.json')
        poisoned = json.loads(path.read_text())
        poisoned['verification']['ok'] = False
        path.write_text(json.dumps(poisoned))
        with self.assertRaises(release.StateError):
            self.store.promote(prepared)
        self.assertIsNone(self.store.state()['current'])
        with self.assertRaises(release.StateError):
            self.store.promote({'prepared_id': 'missing-token'})

    def test_corrupt_artifact_is_not_promoted(self):
        candidate, attestation, archive = self.candidate_fixture('0.180.0')
        broken = self.tmp / 'broken.tar.gz'
        broken.write_bytes(archive.read_bytes()[:100] + b'x')
        with self.assertRaises(release.VerificationError):
            self.prepare(candidate, attestation, broken)
        self.assertIsNone(self.store.state()['current'])
        self.assertEqual(self.store.state()['releases'], {})

    def test_package_reporting_other_version_is_not_promoted(self):
        candidate, attestation, archive = self.candidate_fixture('0.180.0', reported='0.179.0')
        with self.assertRaises(release.VerificationError):
            self.prepare(candidate, attestation, archive)
        self.assertIsNone(self.store.state()['current'])

    def test_path_traversal_archive_is_rejected(self):
        archive = self.tmp / 'evil.tar.gz'
        write_tar(archive, {'../escape': (b'bad', 0o644), 'bin/codex': (b'#!/bin/sh\n', 0o755)})
        digest = release.sha256_file(archive)
        candidate = release.Candidate(
            '0.180.0', 'rust-v0.180.0', release.ASSET,
            'https://github.com/openai/codex/releases/download/rust-v0.180.0/' + release.ASSET,
            digest, archive.stat().st_size,
        )
        attestation = self.attestation_for(candidate)
        with self.assertRaises(release.VerificationError):
            self.prepare(candidate, attestation, archive)
        self.assertIsNone(self.store.state()['current'])

    def test_downgrade_is_refused(self):
        self.promote_version('0.181.0')
        candidate, attestation, archive = self.candidate_fixture('0.180.0')
        prepared = self.prepare(candidate, attestation, archive)
        with self.assertRaises(release.StateError):
            self.store.promote(prepared)
        self.assertEqual(self.store.state()['current'], '0.181.0')

    def test_rollback_pauses_current_and_uses_previous(self):
        first = self.promote_version('0.180.0')
        second = self.promote_version('0.181.0')
        self.assertEqual(self.store.state()['previous'], '0.180.0')
        state = self.store.rollback(reason='compatibility fault')
        self.assertEqual(state['current'], '0.180.0')
        self.assertIn('0.181.0', state['paused'])
        self.assertEqual(state['history'][-1]['action'], 'rollback')
        self.assertEqual(state['history'][-1]['to'], '0.180.0')
        self.assertEqual(first['release']['version'], '0.180.0')
        self.assertEqual(second['release']['version'], '0.181.0')

    def test_pause_resume_controls_new_claims_only(self):
        self.promote_version('0.180.0')
        old = self.store.claim('run-old')
        self.store.pause('0.180.0', 'hold')
        with self.assertRaises(release.StateError):
            self.store.claim('run-new')
        self.store.resume('0.180.0')
        new = self.store.claim('run-new')
        self.assertEqual(new['codex_version'], '0.180.0')
        self.assertEqual(old['codex_version'], new['codex_version'])

    def test_parallel_runs_do_not_drift_when_new_version_is_promoted(self):
        self.promote_version('0.180.0')
        old = self.store.claim('run-old')
        self.assertEqual(old['codex_version'], '0.180.0')
        self.promote_version('0.181.0')
        new = self.store.claim('run-new')
        self.assertEqual(new['codex_version'], '0.181.0')
        self.assertNotEqual(old['codex_sha256'], new['codex_sha256'])
        again = self.store.claim('run-old')
        self.assertEqual(again, old)
        self.assertEqual(self.store.verify_run('run-old')['codex_version'], '0.180.0')
        self.assertEqual(self.store.verify_run('run-new')['codex_version'], '0.181.0')
        self.assertEqual(self.store.usage(), {'0.180.0': 1, '0.181.0': 1})

    def test_threaded_claims_all_pin_one_generation(self):
        self.promote_version('0.180.0')
        results = []
        errors = []

        def worker(index):
            try:
                results.append(self.store.claim('parallel-%d' % index))
            except Exception as exc:  # pragma: no cover - diagnostic path
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual({row['codex_version'] for row in results}, {'0.180.0'})
        self.assertEqual(len({row['manifest_id'] for row in results}), 1)

    def test_cleanup_protects_pinned_and_previous_versions(self):
        self.promote_version('0.178.0')
        self.store.claim('run-pinned')
        self.promote_version('0.180.0')
        self.promote_version('0.181.0')
        report = self.store.cleanup()
        packages = [Path(name).name for name in report['removed_packages']]
        self.assertFalse(any('0.178.0' in name for name in packages))
        self.assertIn('0.178.0', report['protected_versions'])
        self.assertIn('0.181.0', report['protected_versions'])
        self.assertIn('0.180.0', report['protected_versions'])
        self.assertIn('0.178.0', self.store.state()['releases'])

    def test_recover_restores_backup_after_torn_manifest(self):
        self.promote_version('0.180.0')
        self.promote_version('0.181.0')
        self.store.manifest_path.write_text('{broken')
        (self.root / 'staging' / 'leftover').mkdir()
        (self.root / '.manifest.json.x.tmp').write_text('junk')
        report = self.store.recover()
        self.assertTrue(report['manifest_restored_from_backup'])
        self.assertTrue((self.root / 'manifest.json.corrupt').exists())
        self.assertIn('0.180.0', self.store.state()['releases'])
        self.assertEqual(report['removed_staging'], ['leftover'])
        self.assertEqual(report['removed_temporary_files'], ['.manifest.json.x.tmp'])
        self.assertFalse((self.root / 'staging' / 'leftover').exists())

    def test_recover_initialises_missing_manifest(self):
        missing = self.tmp / 'empty-store'
        store = release.ReleaseStore(missing, self.policy)
        report = store.recover()
        self.assertFalse(report['manifest_restored_from_backup'])
        self.assertEqual(store.state()['generation'], 0)
        self.assertIsNone(store.state()['current'])

    def test_adapter_upgrade_preserves_existing_pins_and_rejects_changed_paths(self):
        self.promote_version('0.180.0')
        old = self.store.claim('original')
        state = self.store.state()
        state['releases'][old['codex_version']]['source'] = 'official-sigstore'
        self.store._write_manifest(state)
        new = self.store.claim('upgraded')
        self.assertNotEqual(new['bridge_sha256'], old['bridge_sha256'])
        self.assertEqual(self.store.claim('original'), old)
        for pin in (old, new):
            result = self.store.verify_run(pin['run_id'])
            self.assertEqual(result['bridge_path'], pin['bridge_path'])
        path = self.store._pin_path('upgraded')
        path.write_text(json.dumps(dict(new, bridge_path=old['bridge_path'])))
        with self.assertRaises(release.StateError):
            self.store.verify_run('upgraded')

    def test_verify_run_detects_changed_package_file(self):
        self.promote_version('0.180.0')
        pin = self.store.claim('run-x')
        target = Path(pin['codex_dir']) / 'README.txt'
        target.write_text('mutated')
        with self.assertRaises(release.StateError):
            self.store.verify_run('run-x')


class UpdateCliTest(Fixture):
    def _write_inputs(self, version):
        candidate, attestation, archive = self.candidate_fixture(version)
        doc = {'releases': [{
            'tag_name': candidate.tag,
            'draft': False,
            'prerelease': False,
            'assets': [{
                'name': candidate.asset,
                'digest': 'sha256:' + candidate.sha256,
                'size': candidate.size,
                'browser_download_url': candidate.url,
            }],
        }]}
        doc_path = self.tmp / 'releases.json'
        doc_path.write_text(json.dumps(doc))
        att_path = self.tmp / 'attestation.json'
        att_path.write_text(json.dumps(attestation))
        policy_path = self.tmp / 'policy.json'
        policy_path.write_text(json.dumps(self.policy))
        return candidate, archive, doc_path, att_path, policy_path

    def test_cli_check_and_apply(self):
        from tests import release_fixture as update
        candidate, archive, doc_path, att_path, policy_path = self._write_inputs('0.180.0')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = update.main(['--root', str(self.root), '--policy', str(policy_path),
                                'check', '--releases', str(doc_path)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue().strip())['candidate']['version'], '0.180.0')

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = update.main(['--root', str(self.root), '--policy', str(policy_path),
                                'apply', '--releases', str(doc_path),
                                '--artifact', str(archive), '--attestation', str(att_path),
                                '--runtime-image', self.runtime, '--bridge', str(self.bridge)])
        self.assertEqual(code, 0)
        result = json.loads(out.getvalue().strip())
        self.assertTrue(result['applied'])
        self.assertEqual(self.store.state()['current'], '0.180.0')


if __name__ == '__main__':
    unittest.main()
