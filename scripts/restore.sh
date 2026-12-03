#!/usr/bin/env bash
# shellcheck disable=SC2016  # $VARS in single quotes expand inside the container, on purpose
# Restores Techomato Email's PostgreSQL database from a scripts/backup.sh dump. REPLACES the current Techomato Email data
# (accounts, sessions, audit log, contacts). Mail in Dovecot/MariaDB is not touched.
#
#   sudo scripts/restore.sh /var/backups/email/email-20261130-031500.dump
set -euo pipefail

dump="${1:?usage: scripts/restore.sh <file.dump>}"
COMPOSE=(docker compose -f docker-compose.prod.yml --env-file .env.production)

[[ -f "$dump" ]] || { echo "no such file: $dump" >&2; exit 1; }
if [[ -f "$dump.sha256" ]]; then sha256sum -c "$dump.sha256"; fi

read -r -p "This replaces all Techomato Email account data with $dump. Type 'restore' to continue: " answer
[[ "$answer" == "restore" ]] || { echo "aborted"; exit 1; }

# Nothing may write while the data is swapped out.
"${COMPOSE[@]}" stop api worker
"${COMPOSE[@]}" exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --single-transaction' < "$dump"
# Queued jobs refer to rows that may no longer exist; sessions in Redis rate limits are harmless.
"${COMPOSE[@]}" exec -T redis sh -c 'redis-cli -a "$REDIS_PASSWORD" --no-auth-warning FLUSHDB'
"${COMPOSE[@]}" up -d migrate api worker
echo "restored $dump. Everyone must sign in again if the dump predates their session."
echo "If accounts were created after this dump, their mailboxes still exist in MariaDB; see OPERATIONS.md."
