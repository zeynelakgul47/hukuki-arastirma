#!/usr/bin/env bash
# One-time SSH/firewall hardening for the MVE VPS.
#
# Run once as root:   sudo bash deploy/harden-vps.sh
# It keeps a copy of every file it touches under /root/mve-geri-donus-<date>/.
#
# Before it disables password logins it verifies that a public key is already
# installed for root, and it validates sshd_config before reloading, so a broken
# edit cannot lock the server out.
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
    echo 'Run this with sudo.' >&2
    exit 2
fi

backup=/root/mve-geri-donus-$(date +%Y%m%d-%H%M%S)
install -d -m 0700 "$backup"

if ! grep -qE '^(ssh-|ecdsa-)' /root/.ssh/authorized_keys 2>/dev/null; then
    echo 'No public key in /root/.ssh/authorized_keys; aborting so you are not locked out.' >&2
    exit 2
fi

cp -a /etc/ssh/sshd_config "$backup/sshd_config.bak"
if [[ -f /etc/ssh/sshd_config.d/50-cloud-init.conf ]]; then
    cp -a /etc/ssh/sshd_config.d/50-cloud-init.conf "$backup/50-cloud-init.conf.bak"
fi

# sshd keeps the FIRST value it reads, and the Include line comes before the
# rest of sshd_config, so the drop-in file must carry the final value.
printf 'PasswordAuthentication no\n' > /etc/ssh/sshd_config.d/50-cloud-init.conf
sed -i -E 's/^[[:space:]]*PermitRootLogin[[:space:]]+.*/PermitRootLogin prohibit-password/' /etc/ssh/sshd_config
sshd -t
systemctl reload ssh

DEBIAN_FRONTEND=noninteractive apt-get install -y -qq fail2ban
owner_ip=${MVE_ADMIN_IP:-}
{
    printf '[DEFAULT]\nignoreip = 127.0.0.1/8 ::1 %s\nbantime = 2h\nfindtime = 10m\nmaxretry = 4\nbackend = systemd\n\n[sshd]\nenabled = true\nmode = aggressive\n' "$owner_ip"
} > /etc/fail2ban/jail.local
systemctl enable --now fail2ban

ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp comment SSH
ufw allow 80/tcp comment HTTP
ufw allow 443/tcp comment HTTPS
ufw --force enable

echo 'Hardening applied. Backups:'
ls -la "$backup"
sshd -T | grep -E '^(passwordauthentication|permitrootlogin|pubkeyauthentication)'
ufw status verbose | head -5
