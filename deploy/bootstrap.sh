#!/usr/bin/env bash
set -euo pipefail
if [[ ${EUID} -ne 0 || $# -ne 1 ]]; then
    echo 'Usage: sudo bash deploy/bootstrap.sh mcp.your-domain.com' >&2
    exit 2
fi
domain=$1
if [[ ! $domain =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}$ || $domain == *..* ]]; then
    echo 'Supply a real DNS hostname, not a URL.' >&2; exit 2
fi
if [[ -e /etc/mve/mve.env ]]; then
    echo 'MVE is already initialized. Use the release command for updates.' >&2; exit 2
fi
source /etc/os-release
if [[ $ID != ubuntu || $VERSION_ID != 24.04 ]]; then
    echo 'This bootstrap targets Ubuntu Server 24.04 LTS.' >&2; exit 2
fi
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y python3.12-venv python3-pip caddy curl rsync sqlite3
# OCR for PDF legislation without a text layer (Cumhurbaşkanı Kararları since 2023).
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-tur
id mve >/dev/null 2>&1 || useradd --system --home-dir /var/lib/mve --shell /usr/sbin/nologin mve
install -d -m 0755 /opt/mve/releases /opt/mve/ops /etc/caddy/Caddyfile.d
install -d -m 0750 -o root -g mve /etc/mve
install -d -m 0700 -o mve -g mve /var/lib/mve
install -d -m 0700 /var/backups/mve
python3.12 -m venv /opt/mve/uv
/opt/mve/uv/bin/pip install 'uv==0.11.2'
install -m 0755 "$script_dir/manage.py" /opt/mve/ops/manage.py
install -m 0644 "$script_dir/mve.service" "$script_dir/mve-backup.service" "$script_dir/mve-backup.timer" "$script_dir/mve-nobetci.service" "$script_dir/mve-nobetci.timer" "$script_dir/mve-resmigazete.service" "$script_dir/mve-resmigazete.timer" /etc/systemd/system/
umask 077
cat > /etc/mve/mve.env <<EOF
HUKUKI_DATA_DIR=/var/lib/mve
HUKUKI_ARSIV_DIR=/var/lib/mve/parquet-not-required
MVE_PUBLIC_URL=https://$domain
MVE_OWNER_KEY_FILE=/var/lib/mve/mve-owner-key.txt
MVE_PORT=8766
MVE_MAX_CONCURRENCY=2
MVE_MAX_REQUESTS_PER_MINUTE=180
MVE_RELEASE_KEEP=4
MVE_DISABLED_SOURCES=
EOF
chown root:mve /etc/mve/mve.env
chmod 0640 /etc/mve/mve.env
if [[ ! -e /var/lib/mve/mve-owner-key.txt ]]; then
    python3.12 -c 'import secrets; from pathlib import Path; Path("/var/lib/mve/mve-owner-key.txt").write_text(secrets.token_urlsafe(32))'
    chown mve:mve /var/lib/mve/mve-owner-key.txt
    chmod 0600 /var/lib/mve/mve-owner-key.txt
fi
sed "s/@DOMAIN@/$domain/g" "$script_dir/Caddyfile.template" > /etc/caddy/Caddyfile.d/mve.caddy
chmod 0644 /etc/caddy/Caddyfile.d/mve.caddy
if ! grep -Fq 'import /etc/caddy/Caddyfile.d/*.caddy' /etc/caddy/Caddyfile; then
    cp -p /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.before-mve-$(date +%s)"
    printf '\nimport /etc/caddy/Caddyfile.d/*.caddy\n' >> /etc/caddy/Caddyfile
fi
caddy validate --config /etc/caddy/Caddyfile
systemctl daemon-reload
systemctl enable --now caddy
systemctl reload caddy
echo 'Bootstrap ready. Upload/import the data snapshot, then run manage.py release.'
echo 'Allow your SSH port and public TCP 80/443 in the provider firewall. Do not expose 8766.'
echo 'Owner key is on the VPS: /var/lib/mve/mve-owner-key.txt (do not paste into chats).'
