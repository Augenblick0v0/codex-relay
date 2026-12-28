"""Compatibility fixture for the offline ReleaseStore tests. Production uses relay.updater."""
from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from relay.release import (  # noqa: E402
    Candidate, DEFAULT_ROOT, ReleaseError, ReleaseStore, VerificationError,
    download_candidate, fetch_json, load_policy, select_candidate,
)

RELEASES_URL = 'https://api.github.com/repos/openai/codex/releases?per_page=30'


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _emit(value):
    print(json.dumps(value, ensure_ascii=True, sort_keys=True))


def _load_json_source(source):
    """Load JSON from a local path or an https URL (never plain http)."""
    if source == '-':
        return json.load(sys.stdin)
    text = str(source)
    if text.startswith('https://'):
        return fetch_json(text)
    if '://' in text:
        raise ReleaseError('only https URLs or local files are accepted')
    with open(text, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def _load_attestation(source):
    value = _load_json_source(source)
    if isinstance(value, dict) and isinstance(value.get('attestation'), dict):
        value = value['attestation']
    return value


def _audit(root, action, result, **fields):
    """Append one small operational record; it never contains secrets."""
    record = {'at': _now(), 'action': action, 'result': result}
    record.update(fields)
    path = Path(root) / 'update-events.jsonl'
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, ensure_ascii=True, sort_keys=True) + '\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(path, 0o600)
    except OSError:
        pass


def _store(args, need_policy=True):
    policy = None
    if args.policy:
        policy = load_policy(args.policy)
    elif need_policy:
        candidate = Path(args.root) / 'policy.json'
        if candidate.is_file():
            policy = load_policy(candidate)
    if need_policy and not policy:
        raise ReleaseError('a release policy is required (--policy or $RELAY_RELEASE_POLICY)')
    return ReleaseStore(args.root, policy)


def _state_payload(store):
    state = store.state()
    return {
        'summary': store.summary(),
        'usage': store.usage(),
        'history': state.get('history', [])[-20:],
        'releases': sorted(state.get('releases', {}).keys()),
    }


def cmd_check(args):
    store = _store(args, need_policy=False)
    document = _load_json_source(args.releases)
    state = store.state()
    policy = store.policy or {}
    candidate = select_candidate(
        document, current_version=state.get('current'), policy=policy,
        paused=state.get('paused', {}).keys(),
    )
    result = {
        'checked_at': _now(),
        'current': state.get('current'),
        'candidate': candidate.__dict__ if candidate is not None else None,
        'paused': sorted(state.get('paused', {})),
    }
    _audit(args.root, 'check', 'candidate' if candidate else 'none',
           current=state.get('current'), candidate=candidate.version if candidate else None)
    _emit(result)
    return 0


def _download_artifact(candidate):
    directory = tempfile.mkdtemp(prefix='codex-relay-update-')
    target = Path(directory) / candidate.asset
    download_candidate(candidate, target)
    return target


def cmd_apply(args):
    store = _store(args, need_policy=True)
    document = _load_json_source(args.releases)
    state = store.state()
    candidate = select_candidate(
        document, current_version=state.get('current'), policy=store.policy,
        paused=state.get('paused', {}).keys(),
    )
    if candidate is None:
        result = {'applied': False, 'reason': 'no eligible newer stable release',
                  'current': state.get('current')}
        _audit(args.root, 'apply', 'no-op', current=state.get('current'))
        _emit(result)
        return 0
    if not args.attestation and not candidate.attestation_url:
        raise VerificationError('release has no attestation; refusing to promote')
    if not args.runtime_image:
        raise ReleaseError('--runtime-image (sha256 digest) is required for apply')
    if args.artifact:
        artifact = Path(args.artifact) if '://' not in args.artifact else None
        if artifact is None:
            raise ReleaseError('--artifact must be a local file (use the official URL by omitting it)')
    else:
        artifact = _download_artifact(candidate)
    if args.attestation:
        attestation = _load_attestation(args.attestation)
    else:
        attestation = _load_attestation(candidate.attestation_url)
    try:
        prepared = store.prepare(
            candidate, source=artifact, attestation=attestation,
            runtime_image=args.runtime_image, bridge_source=args.bridge,
        )
        state = store.promote(prepared)
        result = {
            'applied': True,
            'current': state.get('current'),
            'previous': state.get('previous'),
            'generation': state.get('generation'),
            'version': candidate.version,
            'sha256': candidate.sha256,
        }
        _audit(args.root, 'apply', 'promoted', version=candidate.version,
               sha256=candidate.sha256, generation=state.get('generation'))
        _emit(result)
        return 0
    except Exception as exc:
        _audit(args.root, 'apply', 'error', version=candidate.version,
               error=type(exc).__name__, detail=str(exc)[:500])
        raise


def cmd_status(args):
    store = _store(args, need_policy=False)
    payload = _state_payload(store)
    payload['root'] = str(Path(args.root))
    _emit(payload)
    return 0


def cmd_pause(args):
    store = _store(args, need_policy=False)
    state = store.pause(args.version, args.reason)
    _audit(args.root, 'pause', 'ok', version=args.version, reason=args.reason)
    _emit({'paused': sorted(state.get('paused', {})), 'current': state.get('current')})
    return 0


def cmd_resume(args):
    store = _store(args, need_policy=False)
    state = store.resume(args.version)
    _audit(args.root, 'resume', 'ok', version=args.version)
    _emit({'paused': sorted(state.get('paused', {})), 'current': state.get('current')})
    return 0


def cmd_rollback(args):
    store = _store(args, need_policy=False)
    before = store.state().get('current')
    state = store.rollback(args.version, reason=args.reason)
    _audit(args.root, 'rollback', 'ok', to=state.get('current'),
           from_version=before, reason=args.reason)
    _emit({'current': state.get('current'), 'previous': state.get('previous'),
           'generation': state.get('generation')})
    return 0


def cmd_cleanup(args):
    store = _store(args, need_policy=False)
    report = store.cleanup()
    removed = sum(len(report.get(key, ())) for key in
                  ('removed_packages', 'removed_artifacts', 'removed_staging'))
    _audit(args.root, 'cleanup', 'ok', removed=removed)
    _emit(report)
    return 0


def cmd_recover(args):
    store = _store(args, need_policy=False)
    report = store.recover()
    _audit(args.root, 'recover', 'ok',
           recovered=report.get('manifest_restored_from_backup', False))
    _emit(report)
    return 0


def cmd_claim(args):
    store = _store(args, need_policy=False)
    record = store.claim(args.run_id)
    _audit(args.root, 'claim', 'ok', run_id=args.run_id,
           version=record.get('codex_version'))
    _emit(record)
    return 0


def cmd_runs(args):
    store = _store(args, need_policy=False)
    _emit(store.runs())
    return 0


def cmd_verify_run(args):
    store = _store(args, need_policy=False)
    report = store.verify_run(args.run_id)
    _emit(report)
    return 0 if report.get('ok') else 1


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--root', default=os.environ.get('RELAY_RELEASE_ROOT', str(DEFAULT_ROOT)),
                        help='release manifest root (default: %(default)s)')
    common.add_argument('--policy', default=os.environ.get('RELAY_RELEASE_POLICY'),
                        help='trusted release policy JSON')
    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    sub = parser.add_subparsers(dest='command', required=True)

    check = sub.add_parser('check',
                           help='show the best eligible official stable candidate')
    check.add_argument('--releases', default=RELEASES_URL)
    check.set_defaults(func=cmd_check)

    apply = sub.add_parser('apply',
                           help='download, verify and promote one candidate')
    apply.add_argument('--releases', default=RELEASES_URL)
    apply.add_argument('--artifact', help='local artifact file (default: download the official URL)')
    apply.add_argument('--attestation', help='local attestation JSON (default: official URL)')
    apply.add_argument('--runtime-image', default=os.environ.get('RELAY_RUNTIME_IMAGE', ''),
                       help='sha256:... id of the clean runtime image')
    apply.add_argument('--bridge', default=str(Path(__file__).with_name('bridge.py')))
    apply.set_defaults(func=cmd_apply)

    status = sub.add_parser('status')
    status.set_defaults(func=cmd_status)

    pause = sub.add_parser('pause')
    pause.add_argument('version')
    pause.add_argument('--reason', default='')
    pause.set_defaults(func=cmd_pause)

    resume = sub.add_parser('resume')
    resume.add_argument('version')
    resume.set_defaults(func=cmd_resume)

    rollback = sub.add_parser('rollback')
    rollback.add_argument('version', nargs='?', default=None)
    rollback.add_argument('--reason', default='')
    rollback.set_defaults(func=cmd_rollback)

    cleanup = sub.add_parser('cleanup')
    cleanup.set_defaults(func=cmd_cleanup)

    recover = sub.add_parser('recover')
    recover.set_defaults(func=cmd_recover)

    claim = sub.add_parser('claim',
                            help='pin the current release on first use by a run')
    claim.add_argument('run_id')
    claim.set_defaults(func=cmd_claim)

    runs = sub.add_parser('runs')
    runs.set_defaults(func=cmd_runs)

    verify_run = sub.add_parser('verify-run')
    verify_run.add_argument('run_id')
    verify_run.set_defaults(func=cmd_verify_run)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ReleaseError as exc:
        _emit({'error': type(exc).__name__, 'detail': str(exc)})
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
