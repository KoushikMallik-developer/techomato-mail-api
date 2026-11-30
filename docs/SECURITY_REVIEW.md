# TMail security review

Scope: `techomato-mail-api`, `techomato-mail-app`, and the proposed server changes (Phase 2 and Phase 4
docs). Status as of the end of Phase 7. "Tested" means an automated test covers it. Anything that
can only be checked on the real server is listed in [Not verified](#not-verified).

## What we protect, and from whom

| Asset | Threat |
|---|---|
| Other people's mail | A signed-in user reading or sending as another mailbox. A web attacker (XSS, CSRF). |
| The mail server's reputation (Brevo account, IP) | A signed-up spammer. Stolen accounts. |
| The mail server itself | The API being used as a path into Postfix, Dovecot or MariaDB. |
| Account credentials | Credential stuffing, session theft, leaked dumps. |

## Controls

### Sessions and CSRF
* HttpOnly, Secure, SameSite=Lax cookies (`tmail_access` 15 min, `tmail_refresh` 30 days, path-scoped). No token is ever readable by JavaScript. *Tested.*
* The refresh token rotates on every use. Reusing an old one revokes the whole session and is audited. *Tested.*
* Requests that change state need `X-Requested-With: TMail` and a double-submit `X-CSRF-Token`. CORS allows only the configured origins, with credentials. *Tested.*
* WebSocket: browsers don't apply CORS to WebSockets, so the `Origin` header must match `CORS_ORIGINS` (otherwise close code 4403). The session is checked again every 60 s, so a revoked session is closed (4401). *Tested.*

### Passwords and accounts
* Argon2id for TMail passwords. The mailbox password is stored only as Dovecot SHA512-CRYPT. No plaintext passwords anywhere, in either database. *Tested.*
* Login rate limits per IP and per account (5 failures per 15 min). Limits on registration, availability checks, forgotten-password and verification-resend. No CAPTCHA. Production starts invite-only (it refuses `REGISTRATION_MODE=open` in .env); a super admin can open sign-up from the Admin console, which is audited, and while open each IP gets `REGISTER_RATE_LIMIT` sign-ups per day and the site at most 20 per hour. `closed` in .env always wins. *Tested.*
* Sign-up is invite-only by default (`REGISTRATION_MODE`). Invites are single-use, expire, and can
  be revoked, and only their SHA-256 is stored. The invite is locked while the account is created,
  so two people can't share one link, and a failed sign-up doesn't use it up. `closed` stops all sign-ups. *Tested.*
* Usernames: reserved names (postmaster, abuse, admin, …) are refused, and so are addresses that already exist in MariaDB, including aliases. Nobody can sign up as an existing mailbox. *Tested.*
* Deleted accounts keep their address reserved, so nobody inherits someone else's mail.

### Mail access (the Dovecot master user)
* The master user (`tmail-master`) is the API's only way into IMAP. The proposed restrictions are in the Phase 2 doc: a separate `passdb` with `pass=yes` and `master=yes`, `allow_nets=172.30.0.0/24`, IMAP only, TLS required.
* The API logs in only as `<the signed-in user's own address>*tmail-master`. The address comes from the server-side session, never from the request. *Tested: a user cannot open another user's mail.*
* The master password lives only in `.env.production` (mode 600) and in the API and worker containers. It is never sent to the browser.

### Sending
* The API builds every message itself. `From` is always the signed-in user's own address, and the
  request has no From field. Recipients, size and attachment count are checked. Bcc is never written into the headers. *Tested.*
* Postfix (Phase 4 proposal) is the second line of defence. The listener accepts only from
  `172.30.0.0/24`, only with TLS, only `@techomato.com` senders that exist (`reject_unlisted_sender`), and doesn't
  relay for anyone else. Mail still goes through Rspamd and the Brevo relay.
* Daily send limits (per user, adjustable by admins), a per-message recipient limit, an admin switch to
  disable sending, and an abuse view (top senders, failed logins, failed sends). *Tested.*
* Uploads are capped at 250 MB per user per day, because they sit in Postgres on the same disk as `/var/vmail`. *Tested.*
* Tests never send real mail: the test SMTP is Mailpit.

### Rendering untrusted mail
* HTML is sanitised on the server with nh3 (allow-list) and shown in a sandboxed iframe with no
  scripts or same-origin access. Remote images are blocked until the user allows them. *Tested.*
* Reply and forward quotes are sanitised again on the client before they go into the editor. *Tested.*
* The CSP in `vercel.json` limits scripts to self, and `connect-src` to the API.

### MariaDB provisioning
* A separate account `tmail_provisioner@localhost`, over the unix socket only. Grants: SELECT on
  domains and aliases; SELECT, INSERT, DELETE and UPDATE (password column only) on `virtual_users`. No
  schema rights. The code deletes or changes only rows it owns (ownership check); the grants alone
  don't enforce that. See the Phase 2 doc. *Tested against MariaDB with the same grants.*
* MariaDB is not exposed: there is no TCP grant and no published port.

### Containers and network
* Only Traefik publishes ports (80 and 443). Postgres, Redis and the API are on the internal network only. Redis requires a password.
* The app containers run with a read-only root filesystem, as a non-root user (uid 10001), with `cap_drop: ALL` and `no-new-privileges`. *Checked on the built image.*
* Traefik uses the file provider. It has no Docker socket mounted.
* Uvicorn trusts `X-Forwarded-For` only from Traefik's fixed IP, so rate limits see the real client IP.
* `/health/ready` reports which dependency is down. Traefik answers 403 for it from the internet; only `/health/live` is public.

### Secrets and supply chain
* All secrets come from the environment, and the API refuses to start in production with placeholder or short secrets.
* `.env*` files are git-ignored and docker-ignored, except the two example files.
* Pinned dependencies. `pip-audit` and `npm audit` are clean as of this review, and CI runs both.
* The audit log records sign-ins, failures, password changes, provisioning, admin actions and session revocation.

## Known limitations

1. **Mailbox quota is advisory.** TMail shows usage and stores a quota, but Dovecot doesn't enforce it
   unless the quota plugin is configured. Enforcing it is a server change; not proposed yet.
2. **The master user is a powerful credential.** Anyone who has it and can connect from `172.30.0.0/24` can read every mailbox. That is the trade-off of the design you approved; `allow_nets` and the firewall limit it to the containers. Rotate it as described in OPERATIONS.md.
3. **No 2FA.** It isn't built yet. It is the most valuable next security feature.
4. **No per-message spam scoring on send.** Rspamd scores outbound mail at Postfix. TMail doesn't see the score, so a failed send shows a generic error.
5. **No antivirus scanning of attachments** in TMail. It is only scanned if Rspamd is configured to scan.
6. **The rich-text editor uses `execCommand`.** It works in current browsers but is deprecated. Output is sanitised on the server anyway.
7. **Sessions in other browsers** are listed and can be revoked, but they aren't bound to device or IP.

## Not verified

These can only be verified on the real server, after approval:

* The Dovecot master-user restrictions (`allow_nets`, TLS) as configured on the host.
* A master login to 587 from outside 172.30.0.0/24 is refused (`master-users-smtp`, `allow_nets`).
* The iptables rules and the Oracle security list.
* Traefik ACME issuance, the TLS settings, and HSTS behaviour.
* End-to-end delivery through Rspamd and Brevo (SPF/DKIM/DMARC alignment of TMail mail).
