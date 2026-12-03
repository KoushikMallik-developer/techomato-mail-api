#!/usr/bin/env bash
# shellcheck disable=SC2016  # $VARS in single quotes expand inside the container, on purpose
# Backs up Techomato Email's own PostgreSQL database (accounts, sessions, audit log, contacts, send queue).
# Mail itself (Maildir + MariaDB `mailserver`) is NOT Techomato Email's data: keep your existing server backups for it.
#
#   sudo scripts/backup.sh                # → /var/backups/tmail/tmail-YYYYmmdd-HHMMSS.dump
#   BACKUP_DIR=/mnt/b KEEP_DAYS=30 sudo scripts/backup.sh
#
# Cron (daily 03:15):  15 3 * * * cd /opt/tmail/techomato-mail-api && scripts/backup.sh >> /var/log/tmail-backup.log 2>&1
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/tmail}"
KEEP_DAYS="${KEEP_DAYS:-14}"
COMPOSE=(docker compose -f docker-compose.prod.yml --env-file .env.production)
stamp="$(date -u +%Y%m%d-%H%M%S)"
target="$BACKUP_DIR/tmail-$stamp.dump"

umask 077  # dumps contain password hashes and personal data
mkdir -p "$BACKUP_DIR"

# Custom format: compressed, and pg_restore can restore selectively.
"${COMPOSE[@]}" exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --no-owner' > "$target.partial"
mv "$target.partial" "$target"

# A dump that pg_restore cannot list is not a backup.
"${COMPOSE[@]}" exec -T postgres pg_restore --list < "$target" > /dev/null
sha256sum "$target" > "$target.sha256"

find "$BACKUP_DIR" -name 'tmail-*.dump*' -mtime +"$KEEP_DAYS" -delete
echo "$(date -u +%FT%TZ) backup ok: $target ($(du -h "$target" | cut -f1))"
# Copy $BACKUP_DIR off this server (e.g. rclone/restic to object storage): a backup on the same disk
# does not survive the loss of the VM.
