#!/bin/bash
# Install the dashboard after the core. Never source local configuration as shell.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
fail() { echo "codex-relay-web: $*" >&2; exit 1; }
[[ $EUID == 0 ]] || fail 'Run from a reviewed clone with sudo.'
version=$(git rev-parse --short=12 HEAD)
changes=$(git status --porcelain --untracked-files=no)
[[ -z $changes && $version =~ ^[0-9a-f]{12,64}$ ]] || fail 'Use a clean Git checkout.'
[[ -f /etc/codex-relay/relay.toml ]] || fail 'Install the core first.'
[[ $(readlink -f /opt/codex-relay/current) == "/opt/codex-relay/releases/$version" ]] || fail 'Core and web versions must match.'
dest=/opt/codex-relay-web/releases/$version
auth=/etc/codex-relay-web
[[ ! -e $dest && ! -L $dest ]] || fail 'This version is installed already.'
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
git archive HEAD relay web deploy/web | tar -x -C "$stage"
cd "$stage"
install -d -m700 "$auth"
for item in listen.env password cert.pem key.pem; do
    [[ ! -L "$auth/$item" ]] || fail "Unexpected symlink in $auth"
done
if [[ ! -e "$auth/listen.env" ]]; then
    printf '%s\n' RELAY_WEB_BIND=127.0.0.1 RELAY_WEB_PORT=18477 RELAY_WEB_ALLOW=127.0.0.1/32 > "$auth/listen.env"
fi
endpoint=$(/usr/bin/python3 -E -s -B - "$auth/listen.env" <<'PY'
import sys
from relay.web import read_listen
address, port, _ = read_listen(sys.argv[1])
print(f'{address}:{port}')
PY
)
address=${endpoint%:*}
if [[ ! -e "$auth/key.pem" && ! -e "$auth/cert.pem" ]]; then
    openssl req -x509 -newkey rsa:3072 -nodes -days 365 -subj "/CN=$address" \
        -addext "subjectAltName=IP:$address" -keyout key.pem -out cert.pem 2>/dev/null
    install -m600 key.pem cert.pem "$auth/"
fi
openssl verify -partial_chain -trusted "$auth/cert.pem" -verify_ip "$address" "$auth/cert.pem" ||
    fail "Provide an unexpired certificate for $address and its key in $auth."
/usr/bin/python3 -I -B - "$auth" <<'PY'
import ssl, sys
from pathlib import Path
directory = Path(sys.argv[1])
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(directory/'cert.pem', directory/'key.pem', password=b'')
PY
if [[ ! -e "$auth/password" ]]; then openssl rand -hex 16 > "$auth/password"; fi
[[ $(wc -c < "$auth/password") -ge 16 ]] || fail 'Invalid dashboard password file.'
chmod 600 "$auth"/{cert.pem,key.pem,password,listen.env}
install -d -m700 /var/backups/codex-relay
backup=$(mktemp -d /var/backups/codex-relay/web-XXXXXXXX)
cp -p /etc/codex-relay/relay.toml "$backup/relay.toml"
for file in /etc/systemd/system/codex-relay-web{,-broker}.service /opt/codex-relay-web/current; do
    if [[ -e "$file" || -L "$file" ]]; then mkdir -p "$backup$(dirname "$file")"; cp -a "$file" "$backup$file"; fi
done
if ! id relay-web >/dev/null 2>&1; then
    useradd -r -U -M -d /nonexistent -s /usr/sbin/nologin relay-web
fi
[[ $(id -u relay-web) != 0 && $(id -gn relay-web) == relay-web ]] || fail 'Expected a dedicated relay-web service account.'
install -d -m755 /opt/codex-relay-web /opt/codex-relay-web/releases "$dest" "$dest/relay" "$dest/web"
install -m644 relay/*.py "$dest/relay/"
install -m644 web/* "$dest/web/"
install -m644 deploy/web/*.service /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/codex-relay-web{,-broker}.service
ln -sfn "$dest" /opt/codex-relay-web/current
systemctl daemon-reload
systemctl enable codex-relay-web.service
systemctl restart codex-relay-web-broker.service
systemctl restart codex-relay-web.service
printf 'Dashboard: https://%s/\nBackup: %s\n' "$endpoint" "$backup"
