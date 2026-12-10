#!/usr/bin/env bash
# Daily backup of the bot, on the host, as root (cron.daily): the PostgreSQL database
# (pg_dump through the local postgres user: no password involved), the settings file,
# the encrypted secrets file (useless without the passphrase) and the paper account.
#
# Each run is one folder /var/backups/ksb/ksb-YYYYMMDD-HHMMSS (UTC), readable by root only;
# folders older than 14 days are deleted. A run that fails leaves nothing behind and
# says so in the system log: journalctl -t ksb-backup
#
# Restore: docs/INSTALL.md, "Ripristinare un backup".
#
# Settings (environment): KSB_BACKUP_DB (default ksb), KSB_BACKUP_DIR (default
# /var/backups/ksb), KSB_BACKUP_KEEP_DAYS (default 14).
set -euo pipefail
umask 077

repo="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
database="${KSB_BACKUP_DB:-ksb}"
destination="${KSB_BACKUP_DIR:-/var/backups/ksb}"
keep_days="${KSB_BACKUP_KEEP_DAYS:-14}"

say() { logger -t ksb-backup -- "$*" 2>/dev/null || true; echo "$*"; }
trap 'say "backup NON riuscito (riga $LINENO)"' ERR

mkdir -p "$destination"
chmod 700 "$destination"
work="$(mktemp -d "$destination/.in-corso-XXXXXX")"
trap 'rm -rf "$work"' EXIT

runuser -u postgres -- pg_dump --format=custom "$database" > "$work/database.dump"
pg_restore --list "$work/database.dump" > /dev/null  # the dump can be read back

for file in config/settings.yaml secrets/ksb.secrets data/paper_exchange.json; do
    if [[ -f "$repo/$file" ]]; then
        cp -p "$repo/$file" "$work/"
    fi
done

target="$destination/ksb-$(date -u +%Y%m%d-%H%M%S)"
mv "$work" "$target"
find "$destination" -mindepth 1 -maxdepth 1 -type d -name 'ksb-*' -mtime "+$keep_days" \
    -exec rm -rf {} +
say "backup riuscito: $target ($(du -sh "$target" | cut -f1))"
