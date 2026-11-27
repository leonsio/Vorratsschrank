#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
install -m 644 admin.py /opt/barcode-vorrat/
install -m 644 barcode-admin.service barcode-admin-apply.path barcode-admin-apply.service /etc/systemd/system/
install -d -m 750 -o barcode-vorrat -g barcode-vorrat /var/lib/barcode-admin

password_file=/etc/barcode-vorrat/admin-password
if [ ! -e "$password_file" ]; then
  (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > "$password_file")
fi
chown root:barcode-vorrat "$password_file"
chmod 640 "$password_file"

settings_file=/var/lib/barcode-admin/settings.json
if [ ! -e "$settings_file" ]; then
  (umask 077; printf '{}\n' > "$settings_file")
  chown barcode-vorrat:barcode-vorrat "$settings_file"
fi

systemctl daemon-reload
systemctl enable --now barcode-admin-apply.path
systemctl enable barcode-admin.service
systemctl restart barcode-admin.service
printf '\nWebverwaltung: http://<Pi-IP>:8080 · Benutzer: admin\nPasswort anzeigen: sudo cat %s\n' "$password_file"
