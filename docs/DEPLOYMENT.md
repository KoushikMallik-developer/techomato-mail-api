# Deploying Techomato Email

| Part | Where | URL |
|---|---|---|
| Web app (`techomato-mail-app`) | Vercel | `https://email.techomato.com` |
| API, worker (with beat), Postgres, Redis, Traefik (`techomato-mail-api`) | the mail server (Oracle Cloud, Ubuntu 24.04), Docker Compose | `https://api.email.techomato.com` |
| Postfix, Dovecot, Rspamd, MariaDB | the mail server, **unchanged**, on the host | — |

The browser talks only to Vercel and to the API. The API is the only thing that talks to the mail
services, and it reaches them only from the private Docker network `172.30.0.0/24`.

```
browser ──https──▶ Vercel (static SPA)
   │
   └─https/wss──▶ Traefik :443 ──▶ api:8000 ──▶ Postgres, Redis   (containers, internal network)
                                      │  └─▶ worker (Celery, beat built in)
                                      ├─ IMAP 993  ──▶ host Dovecot        (master user, allow_nets 172.30.0.0/24)
                                      ├─ SMTP 587   ─▶ host Postfix ─▶ Rspamd ─▶ Brevo  (SASL: user*master)
                                      └─ unix socket ▶ host MariaDB `mailserver` (email_provisioner@localhost)
```

## 0. Questions for you before deploying

I won't guess these:

1. **Ports 80/443 (settled by the mail server runbook).** Certbot renews the mail certificate in
   `--standalone` mode on port 80, so Traefik binds **443 only** and gets its own certificate over 443
   (TLS-ALPN). Port 443 is already open in the host firewall and nothing listens on it. Confirm that before the first
   start: `sudo ss -ltnp '( sport = :443 )'` should print nothing.
2. **DNS:** create `api.email.techomato.com A 137.23.56.81`, and `email.techomato.com` as Vercel instructs
   (CNAME `cname.vercel-dns.com`).
3. **Oracle security list / iptables:** 443 must be open to the internet. 993 and 587 are already
   public, so nothing else changes.
4. **Memory (1 GB VM).** Techomato Email runs as one API process, one worker process (two threads, with the
   scheduler built in), a small Postgres, Redis and Traefik. Idle measurements in dev:

   | Service | Idle | Limit |
   |---|---|---|
   | api | ~115 MB | 320 MB (uploads peak ~210 MB) |
   | worker + beat | ~115 MB | 384 MB (two 25 MB-attachment sends at once peaked at ~350 MB) |
   | postgres | ~25 MB, growing to ~60–80 MB in use | 192 MB |
   | redis | ~5 MB | 64 MB |
   | traefik | ~20 MB in dev, ~90 MB on the VM | 192 MB |

   That is about 280 MB idle, on top of Postfix, Dovecot, MariaDB and Rspamd. Before deploying, send me
   `free -m` and `swapon --show`. If there is no swap, I suggest a 1 GB swapfile so a busy moment slows
   down instead of the kernel killing a mail process. It's a host change, so it's yours to approve:

   ```bash
   sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
   echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
   sudo sysctl vm.swappiness=10 && echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-swappiness.conf
   ```

## 1. Approved server changes first

Apply, in order, after your approval. Each has its own verification and rollback.

1. `docs/PHASE2_SERVER_CHANGES.md`: MariaDB account and the Dovecot master user (IMAP and SMTP files).
2. Create an ordinary `no-reply@techomato.com` mailbox (runbook A4) for verification and reset emails.
   Postfix needs no change (`docs/PHASE4_SERVER_CHANGES.md`).

## 2. Install

```bash
sudo mkdir -p /opt/email && cd /opt/email
sudo git clone <techomato-mail-api repo URL> && cd techomato-mail-api
sudo cp .env.production.example .env.production
sudo chmod 600 .env.production
sudoedit .env.production   # fill every <...>; generate secrets with: openssl rand -base64 48 | tr -d '/+=' | cut -c1-48
```

The Dovecot master password in `.env.production` must match the SHA512-CRYPT hash in
`/etc/dovecot/master-users-imap` and `master-users-smtp`:

```bash
doveadm pw -s SHA512-CRYPT     # paste the same password; put the output in both files
```

```bash
sudo docker compose -f docker-compose.prod.yml --env-file .env.production up -d --build
sudo docker compose -f docker-compose.prod.yml --env-file .env.production ps
```

The first start creates the `172.30.0.0/24` network.

## 3. Verify

```bash
curl -s https://api.email.techomato.com/api/v1/health/live      # {"status":"ok"}
# Readiness checks Postgres, Redis, IMAP and MariaDB. Traefik returns 403 for it from outside; run it from inside:
sudo docker compose -f docker-compose.prod.yml exec api python -c \
  "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health/ready').read().decode())"
```

Then, in the browser:

1. In Admin → Users, create a test account and open the setup link it emails to the recovery address.
2. Its mailbox should reach "ready" within about 30 s. Check with `doveadm user <name>@techomato.com`.
3. Send a message to an external address and to an existing `@techomato.com` mailbox.
4. On the server, `journalctl -u postfix | grep 'email-master'` shows the SASL login; the same queue
   id should end with `status=sent` via Brevo.
5. The message arrives in Thunderbird or any IMAP client too. The Sent copy is in Sent.
6. Reply from an external account. The new mail appears in Techomato Email without reloading (IMAP IDLE →
   WebSocket).

## 4. Frontend on Vercel

Import `techomato-mail-app`, framework *Vite*. Set these environment variables (they are public):

```
VITE_API_BASE_URL=https://api.email.techomato.com/api/v1
VITE_MAIL_DOMAIN=techomato.com
```

`vercel.json` already sets the CSP, which allows `connect-src https://api.email.techomato.com
wss://api.email.techomato.com`. If you change the API domain, change it there too.

## 5. Make yourself an admin

Existing mailboxes sign in to Techomato Email with their current mailbox password, with no invite needed. On the
first sign-in, Techomato Email checks the password against the `virtual_users` hash (read-only) and links a Techomato Email
account to that row. Sign in with your own mailbox, then promote it:

```bash
sudo docker compose -f docker-compose.prod.yml --env-file .env.production exec api \
  python -m app.cli set-role koushik.mallik super_admin
```

What linked accounts should know:

* **Password changes:** changing the password in Techomato Email also changes the mailbox password (Thunderbird
  etc.). A password changed by hand in MariaDB is **not** picked up by Techomato Email.
* **Suspend only closes Techomato Email.** For linked accounts it never touches the MariaDB row, so Thunderbird
  and 587 keep working. Linked accounts can't delete themselves in Techomato Email (they would be locked out of
  Techomato Email for good while the mailbox lives on). To block the mailbox itself (e.g. it is sending spam), change its
  password in MariaDB (runbook) **and** suspend it in Techomato Email. Unsuspending later keeps your new password.
* **No recovery email:** they start without one, so "forgot password" can't email them. Reset their
  mailbox the usual way (runbook).

New people get their account from an admin: **Admin console → Users → New user**. They receive a setup link at their
recovery email and choose their own password (see OPERATIONS.md, "Accounts").

## 6. Updating

```bash
cd /opt/email/techomato-mail-api && sudo git pull
sudo scripts/backup.sh
sudo docker compose -f docker-compose.prod.yml --env-file .env.production up -d --build
```

`migrate` runs `alembic upgrade head` before the API starts. Migrations are additive. Roll back by
checking out the previous tag and restoring the backup taken just before.

## 7. What this deployment does not touch

`/etc/postfix/main.cf`, Rspamd, the MariaDB schema, Maildir contents, existing mailboxes, and the
mail TLS certificates. Removing Techomato Email completely:
`docker compose -f docker-compose.prod.yml down`, then revert the two approved server changes. Mail
keeps flowing throughout.
