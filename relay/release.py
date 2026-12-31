"""Verified, pinned Codex releases for the host-side relay updater.

This module is deliberately offline and file based.  Network access belongs to
the production updater (``relay.updater``); everything here can be
exercised with local metadata, a local tarball and a local attestation.

The safety rules are:

* only a stable official release for this architecture is selectable; drafts,
  prereleases and downgrades are ignored;
* an artifact is never trusted because of its URL.  Its byte length and SHA-256
  must match the metadata, an attestation signed by a policy key must name the
  same version/asset/digest and the GitHub workflow identity for that tag;
* a prepared release is only promotable after its package layout and the
  ``codex --version`` probe were recorded as successful;
* the manifest is replaced atomically and the previous manifest is kept as
  ``manifest.json.bak``.  ``recover()`` puts it back after a torn write;
* a run pins the whole environment on first claim.  Pins are append-only:
  later promotions, rollbacks, pauses, restarts and handoffs never change a
  pinned run;
* rollback and pause only influence new claims.  ``cleanup()`` never removes
  the current, previous, paused or pinned versions.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Iterable, Mapping

__all__ = [
    'SCHEMA', 'ATTESTATION_SCHEMA', 'REPOSITORY', 'ASSET', 'TAG_PREFIX',
    'CONFIG_VERSION', 'DEFAULT_ROOT', 'ReleaseError', 'VerificationError',
    'StateError', 'Candidate', 'ReleaseStore', 'parse_version',
    'select_candidate', 'validate_candidate', 'verify_attestation',
    'load_policy', 'validate_policy', 'ed25519_public_key', 'ed25519_sign',
    'ed25519_verify', 'attestation_bytes', 'sha256_file',
]

SCHEMA = 1
ATTESTATION_SCHEMA = 'codex-relay-release-attestation/v1'
COMPAT_SCHEMA = 'codex-relay-compat/v1'
REPOSITORY = 'openai/codex'
ASSET = 'codex-package-x86_64-unknown-linux-musl.tar.gz'
TAG_PREFIX = 'rust-v'
CONFIG_VERSION = 1
DEFAULT_ROOT = Path('/var/lib/codex-relay/releases')

MAX_ARTIFACT_BYTES = 512 * 1024 * 1024
MAX_MEMBERS = 20000
MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_IMAGE_RE = re.compile(r'^sha256:[0-9a-f]{64}$')
_RUN_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_VERSION_RE = re.compile(r'^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$')


class ReleaseError(Exception):
    """Base class for release-manager failures."""


class VerificationError(ReleaseError):
    """The candidate, its bytes, or its attestation did not verify."""


class StateError(ReleaseError):
    """The release manifest or a run pin is not in a valid state."""


def _now(now=None):
    if now is not None:
        if isinstance(now, str):
            return now
        if isinstance(now, datetime.datetime):
            value = now
        else:
            raise TypeError('now must be ISO text or datetime')
    else:
        value = datetime.datetime.now(datetime.timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('utf-8')


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


# Detached signature fixtures use the system cryptography library.
# Production updates use the official Sigstore bundle via relay.updater.
def ed25519_public_key(seed):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    return Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(Encoding.Raw,PublicFormat.Raw)

def ed25519_sign(seed,message):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    return Ed25519PrivateKey.from_private_bytes(seed).sign(message)

def ed25519_verify(public_key,message,signature):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature,message)
        return True
    except (InvalidSignature,ValueError):
        return False


# --- release metadata --------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Candidate:
    version: str
    tag: str
    asset: str
    url: str
    sha256: str
    size: int
    attestation_url: str | None = None

    def as_dict(self):
        return dataclasses.asdict(self)


def parse_version(text: str) -> tuple[int, int, int]:
    if not isinstance(text, str) or not _VERSION_RE.match(text):
        raise ValueError('release version must be X.Y.Z: %r' % (text,))
    return tuple(int(part) for part in text.split('.'))


def _policy_value(policy, key, default):
    value = policy.get(key, default) if policy else default
    if not isinstance(value, str) or not value:
        raise ReleaseError('release policy field %s is missing' % key)
    return value


def validate_policy(policy: Mapping) -> None:
    if not isinstance(policy, Mapping):
        raise ReleaseError('policy must be an object')
    keys = policy.get('keys')
    if not isinstance(keys, list) or not keys:
        raise ReleaseError('policy has no trusted release keys')
    for entry in keys:
        if not isinstance(entry, Mapping):
            raise ReleaseError('policy key entry must be an object')
        if not isinstance(entry.get('keyid'), str) or not entry['keyid']:
            raise ReleaseError('policy key needs keyid')
        if entry.get('algorithm') != 'ed25519':
            raise ReleaseError('only ed25519 release keys are supported')
        raw = entry.get('public_key')
        try:
            if not isinstance(raw, str) or len(bytes.fromhex(raw)) != 32:
                raise ValueError
        except ValueError:
            raise ReleaseError('policy key public_key must be 32 bytes of hex')
    for field in ('repository', 'issuer', 'identity_template'):
        _policy_value(policy, field, None)


def load_policy(path) -> dict:
    with open(path, 'r', encoding='utf-8') as handle:
        policy = json.load(handle)
    validate_policy(policy)
    return policy


def validate_candidate(candidate: Candidate, policy: Mapping | None = None) -> None:
    policy = policy or {}
    repository = _policy_value(policy, 'repository', REPOSITORY)
    asset_name = _policy_value(policy, 'asset', ASSET)
    tag_prefix = _policy_value(policy, 'tag_prefix', TAG_PREFIX)
    try:
        parse_version(candidate.version)
    except ValueError as exc:
        raise VerificationError(str(exc)) from exc
    if candidate.tag != tag_prefix + candidate.version:
        raise VerificationError('release tag does not match the version')
    if candidate.asset != asset_name:
        raise VerificationError('unexpected release asset name')
    expected = ('https://github.com/%s/releases/download/%s/%s'
                % (repository, candidate.tag, candidate.asset))
    if candidate.url != expected:
        raise VerificationError('release URL is not the official GitHub asset URL')
    if not isinstance(candidate.sha256, str) or not _SHA256_RE.match(candidate.sha256):
        raise VerificationError('release metadata has no valid sha256 digest')
    if not isinstance(candidate.size, int) or isinstance(candidate.size, bool) or candidate.size <= 0:
        raise VerificationError('release metadata has an invalid size')
    if candidate.size > MAX_ARTIFACT_BYTES:
        raise VerificationError('release artifact is larger than the allowed maximum')
    if candidate.attestation_url is not None:
        prefix = 'https://github.com/%s/releases/download/%s/' % (repository, candidate.tag)
        if not str(candidate.attestation_url).startswith(prefix):
            raise VerificationError('attestation URL is not the official release URL')


def _asset_digest(asset):
    digest = asset.get('digest')
    if isinstance(digest, str) and digest.startswith('sha256:'):
        digest = digest[7:]
    elif isinstance(asset.get('sha256'), str):
        digest = asset['sha256']
    else:
        return None
    digest = str(digest).lower()
    return digest if _SHA256_RE.match(digest) else None


def _candidate_from_release(release, policy):
    if not isinstance(release, Mapping):
        return None
    if release.get('draft') is True or release.get('prerelease') is True:
        return None
    tag = release.get('tag_name')
    if not isinstance(tag, str):
        return None
    tag_prefix = _policy_value(policy, 'tag_prefix', TAG_PREFIX)
    if not tag.startswith(tag_prefix):
        return None
    version = tag[len(tag_prefix):]
    try:
        parse_version(version)
    except ValueError:
        return None
    asset_name = _policy_value(policy, 'asset', ASSET)
    assets = release.get('assets')
    if not isinstance(assets, list):
        return None
    wanted = None
    attestation = None
    for asset in assets:
        if not isinstance(asset, Mapping):
            continue
        name = asset.get('name')
        if name == asset_name:
            wanted = asset
        if name in (asset_name + '.sigstore', asset_name + '.attestation.json'):
            attestation = asset.get('browser_download_url')
    if wanted is None:
        return None
    digest = _asset_digest(wanted)
    url = wanted.get('browser_download_url')
    size = wanted.get('size')
    if digest is None or not isinstance(url, str) or not isinstance(size, int):
        return None
    candidate = Candidate(version=version, tag=tag, asset=asset_name, url=url,
                          sha256=digest, size=size,
                          attestation_url=attestation if isinstance(attestation, str) else None)
    try:
        validate_candidate(candidate, policy)
    except VerificationError:
        return None
    return candidate


def _release_items(document):
    if isinstance(document, Mapping):
        if isinstance(document.get('releases'), list):
            return document['releases']
        if 'tag_name' in document:
            return [document]
    if isinstance(document, list):
        return document
    raise ReleaseError('release metadata must be a list or an object with releases')


def select_candidate(document, current_version: str | None = None,
                     policy: Mapping | None = None,
                     paused: Iterable[str] = ()) -> Candidate | None:
    """Return the newest safe stable candidate, or None.

    Drafts, prereleases, malformed assets, non-official URLs, the current
    version, older versions and paused versions are never returned.
    """
    policy = policy or {}
    blocked = set(paused or ())
    current_key = parse_version(current_version) if current_version else None
    chosen = None
    chosen_key = None
    for release in _release_items(document):
        candidate = _candidate_from_release(release, policy)
        if candidate is None or candidate.version in blocked:
            continue
        key = parse_version(candidate.version)
        if current_key is not None and key <= current_key:
            continue
        if chosen_key is None or key > chosen_key:
            chosen, chosen_key = candidate, key
    return chosen


# --- attestations ------------------------------------------------------------

def attestation_bytes(attestation: Mapping) -> bytes:
    """The exact bytes covered by an attestation signature."""
    unsigned = {key: value for key, value in dict(attestation).items() if key != 'signature'}
    return _canonical(unsigned)


def _find_key(policy, keyid):
    for entry in policy.get('keys', []):
        if entry.get('keyid') == keyid:
            return entry
    return None


def verify_attestation(attestation: Mapping, candidate: Candidate,
                       policy: Mapping) -> None:
    """Verify a detached attestation against policy and candidate.

    Raises VerificationError on any mismatch.  The signature is checked last so
    that diagnostic messages name the failed claim first.
    """
    validate_policy(policy)
    validate_candidate(candidate, policy)
    if not isinstance(attestation, Mapping):
        raise VerificationError('attestation must be an object')
    if attestation.get('schema') != ATTESTATION_SCHEMA:
        raise VerificationError('unknown attestation schema')
    if attestation.get('repository') != _policy_value(policy, 'repository', REPOSITORY):
        raise VerificationError('attestation names another repository')
    if attestation.get('issuer') != _policy_value(policy, 'issuer', ''):
        raise VerificationError('attestation issuer is not trusted')
    template = _policy_value(policy, 'identity_template', '')
    try:
        expected_identity = template.format(version=candidate.version, tag=candidate.tag)
    except (KeyError, IndexError) as exc:
        raise VerificationError('policy identity template is invalid') from exc
    if attestation.get('identity') != expected_identity:
        raise VerificationError('attestation identity is not the trusted release workflow')
    if attestation.get('version') != candidate.version:
        raise VerificationError('attestation is for another version')
    if attestation.get('tag') != candidate.tag:
        raise VerificationError('attestation is for another tag')
    if attestation.get('asset') != candidate.asset:
        raise VerificationError('attestation is for another asset')
    if str(attestation.get('sha256', '')).lower() != candidate.sha256:
        raise VerificationError('attestation is for another artifact digest')
    if attestation.get('size') != candidate.size:
        raise VerificationError('attestation is for another artifact size')
    key = _find_key(policy, attestation.get('keyid'))
    if key is None:
        raise VerificationError('attestation key is not trusted')
    try:
        import base64
        signature = base64.b64decode(str(attestation.get('signature', '')), validate=True)
    except Exception as exc:
        raise VerificationError('attestation signature is not valid base64') from exc
    if not ed25519_verify(bytes.fromhex(key['public_key']), attestation_bytes(attestation), signature):
        raise VerificationError('attestation signature is invalid')


# --- safe package handling ---------------------------------------------------

def _safe_member(name: str) -> str:
    if not isinstance(name, str) or not name or name.startswith('/') or name.startswith('\\'):
        raise VerificationError('package has an absolute or empty member path')
    parts = [part for part in name.replace('\\', '/').split('/') if part != '']
    if '..' in parts:
        raise VerificationError('package has a path traversal member')
    return '/'.join(part for part in parts if part not in ('', '.'))


def _extract_archive(archive, destination: Path) -> Path:
    """Extract a gzip tar safely into a fresh directory and return its root.

    Links, devices and paths outside the target are rejected.  Extraction is
    done in a sibling temp directory and renamed only after every member
    passed, so a crash never leaves a half package at the final path.
    """
    import tarfile

    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise StateError('package directory already exists: %s' % destination)
    staging = Path(tempfile.mkdtemp(prefix='.extract-', dir=destination.parent))
    try:
        with tarfile.open(archive, 'r:gz') as tar:
            members = tar.getmembers()
            if len(members) > MAX_MEMBERS:
                raise VerificationError('package has too many members')
            total = 0
            for member in members:
                name = _safe_member(member.name)
                if member.isdir():
                    (staging / name).mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    raise VerificationError('package contains a link or special file')
                total += member.size
                if total > MAX_EXTRACTED_BYTES:
                    raise VerificationError('package expands beyond the allowed size')
                target = staging / name
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise VerificationError('package member has no data')
                with source, open(target, 'wb') as sink:
                    shutil.copyfileobj(source, sink, 1024 * 1024)
                os.chmod(target, (member.mode & 0o777) or 0o644)
            # Look for the package root: a direct bin/codex or one top-level dir.
        root = _find_package_root(staging)
        if root != staging:
            # Normalise both archive shapes to the same layout: the destination
            # itself always contains bin/codex.  Keeping a nested root here
            # would make record['package'] disagree with package_files.
            for child in list(root.iterdir()):
                target = staging / child.name
                if target.exists():
                    raise VerificationError('package root conflicts with staging entries')
                os.replace(child, target)
            root.rmdir()
        os.replace(staging, destination)
        return destination
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _find_package_root(root: Path) -> Path:
    root = Path(root)
    if (root / 'bin' / 'codex').is_file():
        return root
    children = [child for child in root.iterdir() if child.is_dir()]
    if len(children) == 1 and (children[0] / 'bin' / 'codex').is_file():
        return children[0]
    raise VerificationError('package has no bin/codex')


def _package_files(package_root: Path) -> dict[str, str]:
    root = Path(package_root)
    files = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise VerificationError('package contains a symlink: %s' % path)
        if path.is_dir():
            continue
        if not path.is_file():
            raise VerificationError('package contains a special file: %s' % path)
        rel = path.relative_to(root).as_posix()
        files[rel] = sha256_file(path)
    return files


def _minimal_env(home: Path) -> dict:
    return {
        'PATH': '/usr/local/bin:/usr/bin:/bin',
        'HOME': str(home),
        'CODEX_HOME': str(Path(home) / '.codex'),
        'TMPDIR': str(home),
        'LANG': 'C.UTF-8',
        'LC_ALL': 'C.UTF-8',
        'NO_COLOR': '1',
    }


def check_compatibility(package_root: Path, version: str, now=None) -> dict:
    """Offline compatibility probe: layout and exact ``codex --version``.

    No task data, model endpoint or host credentials are involved.  Only a
    small, fixed environment and a temporary HOME are handed to the probe.
    """
    root = Path(package_root)
    files = _package_files(root)
    codex = root / 'bin' / 'codex'
    if not codex.is_file() or codex.is_symlink() or not os.access(codex, os.X_OK):
        raise VerificationError('package bin/codex is missing or not executable')
    with tempfile.TemporaryDirectory(prefix='relay-probe-') as home:
        try:
            proc = subprocess.run(
                [str(codex), '--version'], cwd=str(root), env=_minimal_env(Path(home)),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VerificationError('codex --version could not run: %s' % exc) from exc
    output = (proc.stdout or '').strip()
    match = re.search(r'\b(\d+\.\d+\.\d+)\b', output)
    if proc.returncode != 0 or match is None:
        raise VerificationError('codex --version did not report a version')
    reported = match.group(1)
    if reported != version:
        raise VerificationError('codex package reports %s, expected %s' % (reported, version))
    return {
        'ok': True,
        'schema': COMPAT_SCHEMA,
        'checked_at': _now(now),
        'version': version,
        'version_output': output[:200],
        'files_checked': len(files),
        'checks': ['layout', 'version'],
    }


# --- store -------------------------------------------------------------------

def _initial_manifest():
    return {
        'schema': SCHEMA,
        'generation': 0,
        'current': None,
        'previous': None,
        'paused': {},
        'releases': {},
        'history': [],
    }


class ReleaseStore:
    """Durable, file-based release manifest plus per-run pins."""

    def __init__(self, root=None, policy=None):
        self.root = Path(root) if root is not None else DEFAULT_ROOT
        self.policy = dict(policy) if policy else None
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / 'pins').mkdir(exist_ok=True)
        (self.root / 'packages').mkdir(exist_ok=True)
        (self.root / 'artifacts').mkdir(exist_ok=True)
        (self.root / 'bridge').mkdir(exist_ok=True)
        (self.root / 'prepared').mkdir(exist_ok=True)
        (self.root / 'staging').mkdir(exist_ok=True)
        self._lock_path = self.root / 'lock'

    # -- locking and document helpers
    @contextlib.contextmanager
    def _locked(self):
        import fcntl
        with open(self._lock_path, 'a+') as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @property
    def manifest_path(self) -> Path:
        return self.root / 'manifest.json'

    @property
    def backup_path(self) -> Path:
        return self.root / 'manifest.json.bak'

    def _read_manifest_file(self, path: Path):
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
        if not isinstance(data, dict) or data.get('schema') != SCHEMA:
            raise ValueError('unsupported manifest')
        if not isinstance(data.get('releases'), dict) or not isinstance(data.get('history'), list):
            raise ValueError('malformed manifest')
        return data

    def _load(self):
        if not self.manifest_path.exists():
            return _initial_manifest()
        try:
            return self._read_manifest_file(self.manifest_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise StateError('release manifest is damaged; run recover(): %s' % exc) from exc

    def _write_bytes_atomic(self, path: Path, data: bytes):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp', dir=str(path.parent))
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            try:
                directory = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _write_manifest(self, manifest):
        data = json.dumps(manifest, ensure_ascii=True, sort_keys=True, indent=2).encode('utf-8')
        if self.manifest_path.exists():
            try:
                old = self.manifest_path.read_bytes()
                self._write_bytes_atomic(self.backup_path, old)
            except OSError:
                pass
        self._write_bytes_atomic(self.manifest_path, data + b'\n')

    def _save(self, manifest, action, version=None, reason=None, now=None,
              from_version=None, to_version=None):
        manifest['generation'] = int(manifest.get('generation', 0)) + 1
        entry = {
            'generation': manifest['generation'],
            'at': _now(now),
            'action': action,
        }
        if version is not None:
            entry['version'] = version
        if reason:
            entry['reason'] = reason
        if from_version is not None:
            entry['from'] = from_version
        if to_version is not None:
            entry['to'] = to_version
        manifest['history'].append(entry)
        self._write_manifest(manifest)
        return manifest

    # -- inspection
    def state(self):
        with self._locked():
            return json.loads(json.dumps(self._load()))

    def current(self):
        state = self.state()
        version = state.get('current')
        return state['releases'].get(version) if version else None

    def summary(self):
        state = self.state()
        return {
            'generation': state['generation'],
            'current': state.get('current'),
            'previous': state.get('previous'),
            'paused': sorted(state.get('paused', {})),
            'release_count': len(state.get('releases', {})),
        }

    def usage(self):
        counts = {}
        for pin in self.runs():
            version = pin.get('codex_version')
            counts[version] = counts.get(version, 0) + 1
        return counts

    # -- prepare / promote
    def _require_policy(self):
        if not self.policy:
            raise StateError('ReleaseStore has no verification policy')
        validate_policy(self.policy)
        return self.policy

    def prepare(self, candidate: Candidate, *, source, attestation,
                runtime_image: str, bridge_source, now=None) -> dict:
        """Verify bytes + attestation + compatibility and return a prepared token.

        Nothing is promoted yet.  A failure leaves the live manifest and the
        current release untouched.
        """
        policy = self._require_policy()
        validate_candidate(candidate, policy)
        if not isinstance(runtime_image, str) or not _IMAGE_RE.match(runtime_image):
            raise VerificationError('runtime_image must be a sha256 image id')
        if isinstance(source, (str, os.PathLike)):
            with open(source, 'rb') as handle:
                data = handle.read()
        elif isinstance(source, (bytes, bytearray)):
            data = bytes(source)
        else:
            raise TypeError('source must be a path or bytes')
        if len(data) > MAX_ARTIFACT_BYTES:
            raise VerificationError('release artifact is larger than the allowed maximum')
        if len(data) != candidate.size:
            raise VerificationError('artifact size does not match release metadata')
        digest = hashlib.sha256(data).hexdigest()
        if digest != candidate.sha256:
            raise VerificationError('artifact sha256 does not match release metadata')
        verify_attestation(attestation, candidate, policy)

        prepared_id = '%s-%s' % (candidate.version, digest[:12])
        staging_dir = self.root / 'staging' / prepared_id
        staging_dir.mkdir(parents=True, exist_ok=True)
        try:
            archive = staging_dir / candidate.asset
            archive.write_bytes(data)
            artifact = self.root / 'artifacts' / (digest + '.tar.gz')
            if not artifact.exists():
                self._write_bytes_atomic(artifact, data)
            elif sha256_file(artifact) != digest:
                self._write_bytes_atomic(artifact, data)

            package = self.root / 'packages' / prepared_id
            if package.exists():
                package_root = _find_package_root(package)
            else:
                package_root = _extract_archive(archive, package)
            files = _package_files(package_root)
            compatibility = check_compatibility(package_root, candidate.version, now=now)

            bridge_sha = self.install_bridge(bridge_source)
            record = {
                'version': candidate.version,
                'tag': candidate.tag,
                'asset': candidate.asset,
                'sha256': candidate.sha256,
                'size': candidate.size,
                'artifact': 'artifacts/%s.tar.gz' % digest,
                'package': 'packages/%s' % prepared_id,
                'package_files': files,
                'compatibility': compatibility,
                'runtime_image': runtime_image,
                'bridge_sha256': bridge_sha,
                'bridge': 'bridge/%s.py' % bridge_sha,
                'config_version': CONFIG_VERSION,
                'verified_at': _now(now),
            }
            prepared = {
                'prepared_id': prepared_id,
                'prepared_at': _now(now),
                'release': record,
                'verification': compatibility,
            }
            self._write_bytes_atomic(
                self.root / 'prepared' / (prepared_id + '.json'),
                (json.dumps(prepared, sort_keys=True, indent=2) + '\n').encode('utf-8'),
            )
            return prepared
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    def install_bridge(self, source) -> str:
        if isinstance(source, (str, os.PathLike)):
            data = Path(source).read_bytes()
        elif isinstance(source, (bytes, bytearray)):
            data = bytes(source)
        else:
            raise TypeError('bridge_source must be a path or bytes')
        digest = hashlib.sha256(data).hexdigest()
        destination = self.root / 'bridge' / (digest + '.py')
        if not destination.exists() or sha256_file(destination) != digest:
            self._write_bytes_atomic(destination, data)
            os.chmod(destination, 0o444)
        return digest

    def _load_prepared(self, prepared):
        if isinstance(prepared, Mapping):
            prepared_id = prepared.get('prepared_id')
        else:
            prepared_id = prepared
        if not isinstance(prepared_id, str) or not re.match(r'^[0-9A-Za-z._-]+$', prepared_id):
            raise StateError('invalid prepared release id')
        path = self.root / 'prepared' / (prepared_id + '.json')
        if not path.exists():
            raise StateError('prepared release token does not exist')
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            raise StateError('prepared release token is damaged') from exc
        release = data.get('release') if isinstance(data, dict) else None
        if not isinstance(release, dict) or data.get('verification', {}).get('ok') is not True:
            raise StateError('prepared release was not verified')
        for field in ('version', 'sha256', 'runtime_image', 'bridge_sha256'):
            if field not in release:
                raise StateError('prepared release is incomplete')
        if not (self.root / release.get('artifact', '')).is_file():
            raise StateError('prepared artifact is missing')
        if not (self.root / release.get('package', '')).is_dir():
            raise StateError('prepared package is missing')
        return data

    def promote(self, prepared, now=None):
        """Atomically make a verified prepared release current (idempotent)."""
        prepared_data = self._load_prepared(prepared)
        release = prepared_data['release']
        if release.get('compatibility', {}).get('ok') is not True:
            raise StateError('prepared release has no successful compatibility record')
        with self._locked():
            state = self._load()
            current = state.get('current')
            if current == release['version'] and state['releases'][current]['sha256'] == release['sha256']:
                return state
            if current and parse_version(release['version']) < parse_version(current):
                raise StateError('refusing to promote a downgrade')
            if release['version'] in state.get('paused', {}):
                raise StateError('release is paused; resume it before promotion')
            previous = current
            state['releases'][release['version']] = release
            state['current'] = release['version']
            if previous and previous != release['version']:
                state['previous'] = previous
            elif previous == release['version']:
                pass
            self._save(state, 'promote', version=release['version'],
                       from_version=previous, to_version=release['version'], now=now)
            return state

    # -- pause / rollback
    def pause(self, version: str, reason: str = '', now=None):
        with self._locked():
            state = self._load()
            if version not in state['releases']:
                raise StateError('unknown release version: %s' % version)
            if version in state.get('paused', {}):
                return state
            state.setdefault('paused', {})[version] = {
                'reason': reason or 'paused',
                'at': _now(now),
            }
            self._save(state, 'pause', version=version, reason=reason, now=now)
            return state

    def resume(self, version: str, now=None):
        with self._locked():
            state = self._load()
            if version not in state.get('paused', {}):
                return state
            del state['paused'][version]
            self._save(state, 'resume', version=version, now=now)
            return state

    def rollback(self, to_version: str | None = None, reason: str = '', now=None):
        """Stop new runs from using current and fall back to the previous verified one."""
        with self._locked():
            state = self._load()
            current = state.get('current')
            if not current:
                raise StateError('there is no current release to roll back')
            target = to_version or state.get('previous')
            if not target or target not in state['releases']:
                raise StateError('no verified rollback target is recorded')
            if target == current:
                raise StateError('rollback target is already current')
            state.setdefault('paused', {})[current] = {
                'reason': reason or 'rolled back',
                'at': _now(now),
            }
            state['current'] = target
            # Keep a usable previous if an older unpaused release remains.
            older = []
            for version in state['releases']:
                if version == target or version in state.get('paused', {}):
                    continue
                if parse_version(version) < parse_version(target):
                    older.append(version)
            state['previous'] = max(older, key=parse_version) if older else None
            self._save(state, 'rollback', version=current, reason=reason,
                       from_version=current, to_version=target, now=now)
            return state

    # -- run pins
    def _pin_path(self, run_id):
        if not isinstance(run_id, str) or not _RUN_RE.match(run_id) or '..' in run_id:
            raise StateError('invalid run id')
        return self.root / 'pins' / (run_id + '.json')

    def _new_run_record(self, state):
        candidates = [state.get('current'), state.get('previous')]
        for version in candidates:
            if not version:
                continue
            if version in state.get('paused', {}):
                continue
            if version in state.get('releases', {}):
                return state['releases'][version]
        raise StateError('no usable verified release is available')

    def claim(self, run_id: str, now=None) -> dict:
        """Pin the full run environment on first claim; later claims reuse it."""
        path = self._pin_path(run_id)
        with self._locked():
            if path.exists():
                try:
                    return json.loads(path.read_text(encoding='utf-8'))
                except (OSError, json.JSONDecodeError) as exc:
                    raise StateError('run pin is damaged') from exc
            state = self._load()
            record = self._new_run_record(state)
            # Track reviewed adapters separately from the signed binary and its original bridge.
            digest = record['bridge_sha256']
            if record.get('source') == 'official-sigstore':
                source = Path(__file__).resolve().parents[1] / 'deploy' / 'bridge.py'
                if source.is_symlink() or not source.is_file():
                    raise StateError('missing local adapter')
                digest = self.install_bridge(source)
                if digest != record['bridge_sha256'] and digest not in record.get('adapters', []):
                    record.setdefault('adapters', []).append(digest)
                    self._save(state, 'register-adapter', version=record['version'], now=now)
            env = {
                'run_id': run_id,
                'manifest_id': 'gen-%d-%s' % (state['generation'], record['sha256'][:12]),
                'generation': state['generation'],
                'pinned_at': _now(now),
                'codex_version': record['version'],
                'codex_sha256': record['sha256'],
                'codex_dir': str((self.root / record['package']).resolve()),
                'codex_bin': '/opt/codex/bin/codex',
                'runtime_image': record['runtime_image'],
                'bridge_sha256': digest,
                'bridge_path': str((self.root / 'bridge' / (digest + '.py')).absolute()),
                'bridge_target': '/opt/relay/bridge.py',
                'config_version': record.get('config_version', CONFIG_VERSION),
            }
            self._write_bytes_atomic(
                path, (json.dumps(env, sort_keys=True, indent=2) + '\n').encode('utf-8')
            )
            return env

    def runs(self):
        result = []
        for path in sorted((self.root / 'pins').glob('*.json')):
            try:
                result.append(json.loads(path.read_text(encoding='utf-8')))
            except (OSError, json.JSONDecodeError):
                continue
        return result

    def verify_run(self, run_id: str):
        """Re-check a pinned run against the files it was pinned to."""
        path = self._pin_path(run_id)
        if not path.exists():
            raise StateError('unknown run: %s' % run_id)
        pin = json.loads(path.read_text(encoding='utf-8'))
        state = self.state()
        record = state['releases'].get(pin.get('codex_version'))
        if not record or record['sha256'] != pin.get('codex_sha256'):
            raise StateError('run pin does not match a recorded release')
        package = self.root / record['package']
        if not package.is_dir():
            raise StateError('pinned package is missing')
        for rel, expected in record.get('package_files', {}).items():
            path = package / rel
            if not path.is_file() or sha256_file(path) != expected:
                raise StateError('pinned package file changed: %s' % rel)
        digest = pin.get('bridge_sha256')
        if (pin.get('run_id') != run_id or not isinstance(digest, str)
                or not re.fullmatch('[0-9a-f]{64}', digest)
                or digest not in [record['bridge_sha256'], *record.get('adapters', [])]):
            raise StateError('unrecognized pinned bridge')
        bridge = self.root / 'bridge' / (digest + '.py')
        if (pin.get('bridge_path') != str(bridge.absolute()) or bridge.is_symlink()
                or not bridge.is_file() or sha256_file(bridge) != digest):
            raise StateError('pinned bridge is missing or changed')
        return {'ok': True, 'run_id': run_id, 'codex_version': record['version'],
                'codex_sha256': record['sha256'], 'manifest_generation': pin.get('generation'),
                'bridge_sha256': digest, 'bridge_path': str(bridge.absolute())}

    # -- cleanup and recovery
    def cleanup(self):
        """Remove release files that are neither current, previous, paused nor pinned."""
        with self._locked():
            state = self._load()
            protected_versions = set()
            for key in ('current', 'previous'):
                if state.get(key):
                    protected_versions.add(state[key])
            protected_versions.update(state.get('paused', {}))
            for pin in self.runs():
                if pin.get('codex_version'):
                    protected_versions.add(pin['codex_version'])
            protected_packages = set()
            protected_artifacts = set()
            for version in protected_versions:
                record = state['releases'].get(version)
                if record:
                    protected_packages.add(Path(record['package']).name)
                    protected_artifacts.add(Path(record['artifact']).name)
            removed_packages = []
            for path in sorted((self.root / 'packages').iterdir()):
                if path.name not in protected_packages:
                    removed_packages.append(path.name)
                    if path.is_dir():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
            removed_artifacts = []
            for path in sorted((self.root / 'artifacts').iterdir()):
                if path.name not in protected_artifacts:
                    removed_artifacts.append(path.name)
                    if path.is_dir():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
            for version in list(state['releases']):
                if version not in protected_versions:
                    del state['releases'][version]
            removed_staging = []
            for path in sorted((self.root / 'staging').iterdir()):
                removed_staging.append(path.name)
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            if removed_packages or removed_artifacts:
                self._write_manifest(state)
            return {
                'removed_packages': removed_packages,
                'removed_artifacts': removed_artifacts,
                'removed_staging': removed_staging,
                'protected_versions': sorted(protected_versions),
            }

    def recover(self):
        """Repair a torn manifest write and clear incomplete staging work."""
        report = {'manifest_restored_from_backup': False,
                  'removed_temporary_files': [], 'removed_staging': []}
        with self._locked():
            good = None
            broken = None
            if self.manifest_path.exists():
                try:
                    good = self._read_manifest_file(self.manifest_path)
                except (OSError, ValueError, json.JSONDecodeError):
                    broken = True
            if good is None and self.backup_path.exists():
                try:
                    good = self._read_manifest_file(self.backup_path)
                    report['manifest_restored_from_backup'] = True
                except (OSError, ValueError, json.JSONDecodeError):
                    good = None
            if good is None:
                good = _initial_manifest()
            # Any temp file from an interrupted atomic write is never a manifest.
            for path in list(self.root.glob('.*.tmp')):
                report['removed_temporary_files'].append(path.name)
                with contextlib.suppress(OSError):
                    path.unlink()
            for path in list((self.root / 'staging').iterdir()):
                report['removed_staging'].append(path.name)
                with contextlib.suppress(OSError):
                    if path.is_dir():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
            if report['manifest_restored_from_backup']:
                # Keep the damaged copy aside, then install the backup as live.
                if self.manifest_path.exists():
                    os.replace(self.manifest_path, self.root / 'manifest.json.corrupt')
                data = json.dumps(good, ensure_ascii=True, sort_keys=True, indent=2).encode('utf-8')
                self._write_bytes_atomic(self.manifest_path, data + b'\n')
            elif not self.manifest_path.exists():
                data = json.dumps(good, ensure_ascii=True, sort_keys=True, indent=2).encode('utf-8')
                self._write_bytes_atomic(self.manifest_path, data + b'\n')
        return report


# --- network helpers (used only by the host update entry point) --------------

def fetch_json(url: str, timeout: float = 30.0, limit: int = 8 * 1024 * 1024):
    """Fetch a small HTTPS JSON document.  No other schemes are accepted."""
    import urllib.request
    if not isinstance(url, str) or not url.startswith('https://'):
        raise ReleaseError('only https URLs are accepted')
    request = urllib.request.Request(url, headers={'User-Agent': 'codex-relay-update/1'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ReleaseError('metadata response is too large')
    return json.loads(data.decode('utf-8'))


def download_candidate(candidate: Candidate, destination, *, timeout: float = 120.0) -> str:
    """Download an already-validated candidate and verify its size and digest."""
    import urllib.request
    validate_candidate(candidate, {'repository': REPOSITORY, 'asset': ASSET,
                                    'tag_prefix': TAG_PREFIX})
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total = 0
    request = urllib.request.Request(candidate.url,
                                     headers={'User-Agent': 'codex-relay-update/1'})
    fd, temporary = tempfile.mkstemp(prefix='.' + destination.name + '.', suffix='.part',
                                     dir=str(destination.parent))
    try:
        with os.fdopen(fd, 'wb') as sink, urllib.request.urlopen(request, timeout=timeout) as response:
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                total += len(block)
                if total > candidate.size:
                    raise VerificationError('download exceeded the announced size')
                digest.update(block)
                sink.write(block)
            sink.flush()
            os.fsync(sink.fileno())
        if total != candidate.size:
            raise VerificationError('download size does not match release metadata')
        if digest.hexdigest() != candidate.sha256:
            raise VerificationError('download sha256 does not match release metadata')
        os.replace(temporary, destination)
        return str(destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
