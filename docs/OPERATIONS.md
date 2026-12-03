# Running Techomato Email

All commands run from `/opt/email/techomato-mail-api`. To keep them short:

```bash
alias tm='sudo docker compose -f docker-compose.prod.yml --env-file .env.production'
```

## What Techomato Email owns, and what it doesn't

| Data | Owner | Backed up by |
|---|---|---|
| Accounts, sessions, audit log, contacts, send queue (Postgres `pgdata`) | Techomato Email | `scripts/backup.sh` |
| Rate-limit counters, send quotas, Celery queue (Redis) | Techomato Email | Not needed. It is disposable. |
| Mail (Maildir `/var/vmail`) and mailboxes (MariaDB `mailserver`) | The mail server | **Your existing server backups.** Techomato Email never deletes mail data. |
| TLS certificates for the API (`letsencrypt` volume) | Traefik | Not needed. They are re-issued automatically. |

## Backups

```bash
sudo crontab -e
15 3 * * * cd /opt/email/techomato-mail-api && scripts/backup.sh >> /var/log/email-backup.log 2>&1
```

* Dumps go to `/var/backups/email` (mode 600) and are kept for 14 days (`KEEP_DAYS`). Each dump is checked with `pg_restore --list` and gets a `.sha256` file.
* **Copy them off the VM.** A backup on the same disk doesn't survive losing the VM. For example, use rclone to Oracle Object Storage after the dump:
  `rclone copy /var/backups/email oci:email-backups --max-age 25h`.
* Test a restore every quarter into a scratch database:
  `tm exec -T postgres sh -c 'createdb -U "$POSTGRES_USER" scratch && pg_restore -U "$POSTGRES_USER" -d scratch --no-owner' < <dump>`. Drop `scratch` afterwards.

## Restore and disaster recovery

* **Bad data or a bad migration:** run `sudo scripts/restore.sh /var/backups/email/<file>.dump`. It asks for confirmation, stops the app, restores in one transaction and flushes Redis. Everyone has to sign in again.
* **Lost VM:** first rebuild the mail server from its own backups. Then follow DEPLOYMENT.md, restore the latest Techomato Email dump, and start.
* **After restoring an older dump:** accounts registered after the dump still have mailboxes in
  MariaDB, but Techomato Email no longer knows them. Their addresses stay unavailable for sign-up (Techomato Email checks
  MariaDB), so nobody can take them over. Mail in those mailboxes is untouched. Re-creating those
  Techomato Email accounts is a manual job. Ask the people affected first.

## Monitoring

| Check | How | Alert when |
|---|---|---|
| The API is up | external monitor (e.g. UptimeRobot) on `https://api.email.techomato.com/api/v1/health/live` | not 200 for 2 minutes |
| Dependencies | `tm exec api python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8000/api/v1/health/ready').read())"` | any `down` |
| Containers | `tm ps` | anything not `running (healthy)` |
| Backups | `tail /var/log/email-backup.log` | no `backup ok` today |
| Sending | the admin console's **Abuse** tab: failed sends, top senders | a spike in failures, or one sender far above the rest |
| Disk | `df -h /var/lib/docker /var/vmail` | above 80% |

Logs: run `tm logs -f api worker` for the app (JSON lines) and `tm logs traefik` for access logs. Request headers are dropped, so cookies never reach the logs. Docker rotates each container's log at 20 MB × 5 files.

Techomato Email mail goes through the normal 587 service; its SASL logins name the master user:
`journalctl -u postfix --since today | grep email-master`.

## Updating

```bash
sudo git pull && sudo scripts/backup.sh && tm up -d --build
```

Migrations run automatically (the `migrate` service). To pick up base-image security fixes, run `tm build --pull && tm up -d` monthly.

## Accounts

Nobody can sign up. Techomato Email is for Techomato employees, and only admins create accounts:
**Admin console → Users → New user** with the employee's name, their @techomato.com address and a personal
recovery email. Techomato Email emails that address: the account is ready, with a link to verify it and choose a
password. The link works once and expires after `EMAIL_VERIFICATION_TTL_HOURS` (24 by default). The mailbox
is created in MariaDB only when the employee sets the password. If the link expired, open the user and click
**Resend setup email**; the old link stops working.

Addresses that already have a mailbox on the mail server can't be created again. Those employees sign in
with their existing mailbox password, and Techomato Email links the account at first sign-in.

The first admin: sign in with an existing mailbox, then
`docker compose run --rm api python -m app.cli set-role <username> super_admin`.

## Rotating secrets

Edit `.env.production`, then run `tm up -d` (containers are recreated with the new values).

| Secret | Side effects |
|---|---|
| `SECRET_KEY` | Every session ends. Everyone signs in again. |
| `POSTGRES_PASSWORD` | Change it inside Postgres first: `tm exec postgres psql -U email -c "ALTER USER email PASSWORD '...'"`. Then update the env and recreate. |
| `REDIS_PASSWORD` | Queued sends survive in Postgres. The undo window may be lost for messages in flight. |
| `DOVECOT_MASTER_PASSWORD` | Generate a new hash with `doveadm pw -s SHA512-CRYPT` and put it in `/etc/dovecot/master-users-imap`. Update the env and run `tm up -d`. Dovecot reads that file on each login, so there is no reload. Rotate it if anyone who saw it leaves. |
| MariaDB `email_provisioner` password | `sudo mariadb -e "ALTER USER 'email_provisioner'@'localhost' IDENTIFIED BY '...'"`. Then update the password in `MARIADB_URL` and run `tm up -d`. Provisioning retries cover the few seconds in between. |

## Incidents

**Spam is being sent from an account** (a Brevo complaint, a spike in the Abuse view):

1. Open the admin console, find the user, and turn on **Disable sending**. It takes effect at once. Messages still in their undo window are checked again when they go out, and they fail.
2. If the account is compromised, **Suspend** it. That revokes all sessions and disables the mailbox in MariaDB. Mail is kept.
3. Check the audit log for the account: sign-ins, IPs, password changes.
4. If several accounts are involved, suspend each one; new accounts can only come from admins, so check the audit log for `admin.user_created`.
5. Tell Brevo what was done, if they asked.

**Sign-in brute force:** the Abuse view lists failed logins by IP and account. Per-account and per-IP limits are already in place. For a persistent source, block it at the Oracle security list.

**Mail isn't arriving in Techomato Email** but other clients see it: the IMAP IDLE watcher may be reconnecting. Check `tm logs api | grep idle`. A page reload always shows the current state.

**Sends stuck in "queued":** run `tm logs worker` and `tm ps worker`. The outbox holds the message, and it is sent when the worker comes back.

**Undo after a mistaken admin action:** every admin change is in the audit log with its old value.
Reverse it in the console. There is no bulk undo.

## Removing Techomato Email

`tm down` stops everything and keeps the volumes. `tm down -v` also deletes Techomato Email's Postgres data, so back it up first. Then revert the Phase 4 and Phase 2 server changes, using the rollback sections of those docs. Mail and mailboxes are not affected.
