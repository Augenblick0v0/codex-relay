#!/bin/bash
# Initial install of the scheduler and updater. No network fetch or model call.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
fail() { echo "codex-relay: $*" >&2; exit 1; }
check=false
if [[ ${1:-} == --check ]]; then check=true; shift; fi
[[ $# -ge 1 && $# -le 2 ]] || fail "Usage: $0 [--check] /path/to/cosign-linux-amd64 [runtime-tag]"
cosign=$(realpath -e -- "$1")
runtime=${2:-codex-relay-runtime:python3.11-slim}
[[ $EUID == 0 ]] || fail 'Run from a reviewed clone with sudo.'
[[ $(uname -m) == x86_64 && -d /run/systemd/system ]] || fail 'Requires x86_64 Linux with systemd.'
for program in git tar docker sha256sum systemctl systemd-run systemd-analyze openssl \
               google-chrome dbus-run-session Xvfb xauth xdpyinfo xdotool mcookie x11vnc pgrep; do
  command -v "$program" >/dev/null || fail "Missing command: $program"
done
/usr/bin/python3 -I -B -c 'import tomllib, tkinter, cryptography, PIL.ImageGrab, PIL.ImageOps'
changes=$(git status --porcelain --untracked-files=no)
[[ -z $changes ]] || fail 'Commit or revert tracked changes first.'
version=$(git rev-parse --short=12 HEAD)
[[ $version =~ ^[0-9a-f]{12,64}$ ]] || fail 'Invalid revision.'
target=/opt/codex-relay/releases/$version
image=$(docker image inspect --format '{{.Id}}' "$runtime")
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'Build the runtime first.'
[[ $(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image") == linux/amd64 ]] || fail 'Wrong image architecture.'
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
git archive HEAD relay deploy skill README.md | tar -x -C "$stage"
install -m700 "$cosign" "$stage/cosign"
cd "$stage"
/usr/bin/python3 -E -s -B - "$image" <<'PY'
import hashlib, json, sys, tomllib
from pathlib import Path
from relay import settings, engine, web, updater
entries = json.loads(Path('deploy/update-components.json').read_text())['components']
expected = next(e['sha256'] for e in entries if e['id'] == 'cosign')
with open('cosign', 'rb') as f:
    if hashlib.file_digest(f, 'sha256').hexdigest() != expected:
        raise SystemExit('Unexpected Cosign digest.')
template = Path('deploy/relay.toml').read_text()
original = tomllib.loads(template)
settings.validate(settings.extract(original))
if original['enabled'] or original['auto_start'] or original['public_repositories']:
    raise SystemExit('Refusing non-default deployment settings.')
rendered = template.replace('sha256:' + '0'*64, sys.argv[1])
if tomllib.loads(rendered) != dict(original, image=sys.argv[1]):
    raise SystemExit('Invalid runtime image configuration.')
Path('relay.toml').write_text(rendered)
PY
printf 'Verified version %s, Cosign and runtime %s\n' "$version" "$image"
if $check; then exit 0; fi
for dest in /opt/codex-relay /etc/codex-relay /var/lib/codex-relay /usr/local/bin/codex-relay \
            /usr/local/sbin/pirten-browser-status /etc/systemd/system/codex-relay{,-update}.service \
            /etc/systemd/system/codex-relay-update.timer; do
  if [[ -e $dest || -L $dest ]]; then fail "Already installed or path occupied: $dest"; fi
done
install -d -m700 /opt/codex-relay /opt/codex-relay/{tools,releases} "$target" /etc/codex-relay /var/lib/codex-relay
cp -a relay deploy skill README.md "$target/"
install -m600 relay.toml /etc/codex-relay/relay.toml
printf '%s\n' "$image" > /etc/codex-relay/runtime-image
install -m755 cosign /opt/codex-relay/tools/cosign
ln -s "$target" /opt/codex-relay/current
install -Dm755 deploy/codex-relay /usr/local/bin/codex-relay
install -Dm700 deploy/pirten-browser-status /usr/local/sbin/pirten-browser-status
install -m644 deploy/codex-relay{,-update}.service deploy/codex-relay-update.timer /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/codex-relay{,-update}.service /etc/systemd/system/codex-relay-update.timer
systemctl daemon-reload
systemctl enable --now codex-relay.service codex-relay-update.timer
systemctl is-active --quiet codex-relay.service
systemctl is-active --quiet codex-relay-update.timer
echo 'Core installed with dispatch disabled. Next run sudo bash deploy/web/install.sh.'
