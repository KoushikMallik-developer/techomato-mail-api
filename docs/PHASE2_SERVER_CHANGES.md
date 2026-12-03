# Phase 2 — proposed mail-server changes (NOT APPLIED)

Status: **proposal for review**. Nothing here has been run on `mail.techomato.com`. Each change is
small and additive, and each one has a rollback.

## What does not change

* **Postfix:** `main.cf`, `master.cf` and the Brevo relay. Techomato Email sends through the existing 587.
* **Rspamd:** untouched.
* **`mailserver` schema:** no new tables or columns. Techomato Email tracks ownership in its own PostgreSQL.
* **Existing data:** existing mailboxes, aliases, domains and Maildir content stay as they are. Techomato Email
  never deletes a `virtual_users` row it did not create, and it never touches the filesystem.
* **MariaDB listener:** the TCP bind address stays as it is. Techomato Email uses the existing unix socket.
* **Dovecot auth for existing users:** `default_pass_scheme`, the SQL queries and the existing
  passdb/userdb are not modified. One master passdb is added in front.

## Before anything: please run these and send me the output

```bash
doveadm pw -l                         # lists supported schemes (is ARGON2-ID there?)
mariadb --version
ls -l /run/mysqld/                    # socket path and permissions
ss -ltnp | grep -E ':(993|587|3306)\b'
sudo iptables -S INPUT | head -30     # Oracle images ship a REJECT rule at the end of INPUT
grep -n "auth-master\|auth_master_user_separator" /etc/dovecot/conf.d/10-auth.conf
docker --version; docker compose version
```

---

## 1. MariaDB: a least-privilege account for Techomato Email

```sql
-- Generate the password with: openssl rand -base64 36
CREATE USER 'tmail_provisioner'@'localhost' IDENTIFIED BY '<random-48-chars>';
GRANT SELECT ON mailserver.virtual_domains TO 'tmail_provisioner'@'localhost';
GRANT SELECT ON mailserver.virtual_aliases TO 'tmail_provisioner'@'localhost';
GRANT SELECT, INSERT, DELETE, UPDATE (password) ON mailserver.virtual_users TO 'tmail_provisioner'@'localhost';
```

* **No schema or admin rights.** No DROP, ALTER or GRANT, and no access to other databases.
  UPDATE covers the `password` column only, so Techomato Email cannot rename a mailbox or move it to another
  domain.
* **DELETE** is used in one case only: rolling back a row that Techomato Email itself just inserted, after
  provisioning failed. That is checked by the row id Techomato Email recorded, or by the row holding Techomato Email's
  own salted hash. Account deletion never deletes; it overwrites the hash with
  `{CRYPT}!disabled-by-tmail`. If you prefer, drop DELETE: failed provisions would then be left as
  rows for you to remove by hand.
* **`@'localhost'`** means the account only works over the unix socket. It is unusable over TCP,
  even if 3306 were ever exposed.

How the containers reach it (Phase 7 compose, shown here so you can review the whole picture):

```yaml
volumes:
  - /run/mysqld:/run/mysqld        # the directory, not the socket file: it survives MariaDB restarts
environment:
  MARIADB_URL: mysql+aiomysql://tmail_provisioner:<pw>@localhost/mailserver?unix_socket=/run/mysqld/mysqld.sock
```

**Rollback:** `DROP USER 'tmail_provisioner'@'localhost';`

The exact same grants run in the dev/test MariaDB (`docker/mariadb-dev-init.sql`), so the test suite
already proves Techomato Email works with nothing more than this.

## 2. Dovecot: a master user restricted to the Techomato Email containers

**Why it's needed.**
* A new mailbox only gets its Maildir and default folders (Drafts, Sent, Junk, Trash, Archive)
  when someone logs in over IMAP.
* From Phase 3 the API reads mail on the user's behalf. A master user does both without Techomato Email ever
  keeping user passwords.

**How it's restricted.**
* **Network:** the account only works from the Techomato Email Docker subnet (`allow_nets`), so it is useless
  from the internet even if the password leaks.
* **Service:** IMAP (reading) and SMTP (sending through 587). The trick (below) makes it fail for
  POP3 and everything else.
* **Login format:** it only applies when the login contains the separator, as in
  `user@techomato.com*tmail-master`. Normal logins never consult it.
* **Target must exist:** `pass = yes` still requires the target mailbox to exist in the normal
  passdb, so a disabled Techomato Email account cannot be entered.
* **Storage:** the password is a 48-char random secret, kept hashed in a root-only file on the
  server and in Techomato Email's `.env`. It is never in git.

### 2a. `/etc/dovecot/conf.d/10-auth.conf`

```
auth_master_user_separator = *
!include auth-master.conf.ext      # uncomment the existing line; it sits above the auth-sql include
```

### 2b. `/etc/dovecot/conf.d/auth-master.conf.ext` (replace the shipped template)

```
passdb {
  driver = passwd-file
  # %s = service. Only master-users-imap and -smtp exist, so master logins fail for pop3, sieve, etc.
  args = scheme=SHA512-CRYPT /etc/dovecot/master-users-%s
  master = yes
  pass = yes
}
```

### 2c. `/etc/dovecot/master-users-imap` and `master-users-smtp`

```bash
HASH=$(doveadm pw -s SHA512-CRYPT -p '<random-48-chars>')
echo "tmail-master:${HASH}::::::allow_nets=172.30.0.0/24" | sudo tee /etc/dovecot/master-users-imap
# Postfix 587 asks Dovecot with service=smtp: same entry, so Techomato Email can send as the signed-in user.
sudo cp /etc/dovecot/master-users-imap /etc/dovecot/master-users-smtp
sudo chown root:dovecot /etc/dovecot/master-users-{imap,smtp} && sudo chmod 640 /etc/dovecot/master-users-{imap,smtp}
sudo doveconf -n >/dev/null && sudo systemctl reload dovecot
```

`172.30.0.0/24` is the fixed subnet Techomato Email's compose network will use (Phase 7), chosen to avoid
Docker's default 172.17–172.29 ranges. Tell me if it clashes with anything on the VM.

### 2d. Checks after applying

```bash
# must succeed (from a container on 172.30.0.0/24, or simulate the remote IP):
doveadm auth test -x service=imap -x rip=172.30.0.10 'koushik.mallik@techomato.com*tmail-master' '<pw>'
# must FAIL: wrong network
doveadm auth test -x service=imap -x rip=203.0.113.5 'koushik.mallik@techomato.com*tmail-master' '<pw>'
# must succeed: Postfix 587 SASL, from the Techomato Email network
doveadm auth test -x service=smtp -x rip=172.30.0.10 'koushik.mallik@techomato.com*tmail-master' '<pw>'
# must FAIL: wrong service
doveadm auth test -x service=pop3 -x rip=172.30.0.10 'koushik.mallik@techomato.com*tmail-master' '<pw>'
# normal logins unchanged:
doveadm auth test -x service=imap 'koushik.mallik@techomato.com' '<your normal password>'
```

Expect one log line per failed master check in `journalctl -u dovecot`. Normal logins are not
affected, because master passdbs are only consulted for logins that contain `*`.

**Rollback:** comment out the `!include auth-master.conf.ext` line, then `systemctl reload dovecot`.

## 3. Networking: containers → host Dovecot

* Compose maps `mail.techomato.com` to `172.30.0.1`, the Techomato Email network's gateway, which is the host
  itself (`extra_hosts`). The API connects to `mail.techomato.com:993`, so the Let's Encrypt
  certificate verifies normally. Sending uses `mail.techomato.com:587` the same way.
* 993 and 587 are already public (runbook), so no firewall change is needed.

## 4. Optional

* **Archive folder as special-use.** Add to `15-mailboxes.conf` inside `namespace inbox`:
  ```
  mailbox Archive {
    special_use = \Archive
  }
  ```
  This lets IMAP clients (Thunderbird, iOS) recognise Techomato Email's Archive folder. Without it, Archive
  still works as a normal folder.
* **Quota enforcement.** Techomato Email stores a per-user quota (default 1024 MB) but cannot enforce it.
  Enforcing it needs Dovecot's `quota` plugin (`mail_plugins = $mail_plugins quota`, `imap_quota`
  for IMAP, plus a `quota` user field from SQL). That would change `user_query`, so I'd propose it
  separately, in Phase 3 or later, with its own review.
* **ARGON2ID mailbox hashes.** Stronger than SHA512-CRYPT. Switch `MAILBOX_PASSWORD_SCHEME` only if
  `doveadm pw -l` lists `ARGON2ID`. Existing hashes keep working because each hash names its own
  scheme.

## 5. Phase 4 note (SMTP)

Sending needs no Postfix change: the API logs in to the existing 587 as
`user@techomato.com*tmail-master`, which Dovecot accepts only through `master-users-smtp` (§2c) and only
from `172.30.0.0/24`. See `docs/PHASE4_SERVER_CHANGES.md`.

## 6. Order of operations once approved

1. You run the read-only commands at the top and send me the output.
2. You apply §1 (MariaDB user) and §2 (master user) and run the §2d checks.
3. Phase 7 deploys Techomato Email with the socket mount, subnet and `extra_hosts`.
4. Smoke test: register a test account, then check `virtual_users`, that the Maildir and folders
   exist under `/var/vmail/techomato.com/<user>/Maildir`, and that IMAP login works with its
   password. Then delete the test account through Techomato Email; the row stays, with a disabled hash.
