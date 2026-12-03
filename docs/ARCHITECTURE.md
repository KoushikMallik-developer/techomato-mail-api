# Techomato Email — Architecture

Techomato Email is Techomato's self-hosted webmail. It is a **modular monolith**: one FastAPI
application (plus Celery workers running the same codebase) in front of the mail
infrastructure that already runs on `mail.techomato.com`. It does not replace that infrastructure.

```
                         ┌───────────────────────────── Vercel ─────────────────────────────┐
  Browser ──HTTPS──────▶ │  email.techomato.com   React + Vite SPA (static)                 │
     │                   └───────────────────────────────────────────────────────────────────┘
     │ HTTPS (fetch, credentials: include) + WSS
     ▼
┌──────────────────────── Oracle Cloud VM  (mail.techomato.com, 137.23.56.81) ────────────────────────┐
│  Traefik (container) api.email.techomato.com :443 ──▶ api:8000                                       │
│                                                                                                      │
│  ┌─────────── docker network "email" (internal) ───────────┐        Existing host services           │
│  │  api (FastAPI/uvicorn)  ─┐                              │        (unchanged, not containerised)   │
│  │  worker (Celery + beat) ─┼─▶ postgres (app data)        │                                         │
│  │                          └─▶ redis (cache/queue/pubsub) │  ──▶  Dovecot IMAP  :993  (TLS)         │
│  └──────────────────────────┴──────────────────────────────┘  ──▶  Postfix submission :587 (SASL)  │
│                                 via gateway 172.30.0.1          ──▶  MariaDB (unix socket, ro mount) │
│                                                                    Postfix ──▶ Brevo relay ──▶ world │
│                                                                    Rspamd, Redis(rspamd), /var/vmail │
└──────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

## 1. Hosting topology

| Piece | Where | Public? |
|---|---|---|
| SPA | Vercel, `https://email.techomato.com` | yes |
| API + WebSocket | VM, behind Traefik (container), `https://api.email.techomato.com` | yes (443, and 80 for redirects) |
| PostgreSQL, Redis (app) | Docker, internal network, no published ports in production | **no** |
| Postfix / Dovecot / MariaDB / Rspamd | host, already existing | as today |

Both hostnames are under `techomato.com`, so the browser treats them as **same-site**.
This lets the API use `SameSite=Lax` HttpOnly cookies while the SPA lives on Vercel.
Hostnames are configuration (`FRONTEND_URL`, `CORS_ORIGINS`, `COOKIE_DOMAIN`), not code.

## 2. Backend module layout

Route handlers only parse input, call a service, and shape output. Business rules live in services,
persistence in repositories.

```
app/
  core/          config (validated at startup), logging (JSON), security (Argon2id, JWT, CSRF),
                 errors (one error envelope), rate limiting (Redis)
  db/            async engine/session, declarative base
  models/        SQLAlchemy models — PostgreSQL only
  repositories/  data access per aggregate (users, sessions, tokens, audit)
  schemas/       Pydantic v2 request/response models
  services/      auth, users, notifications (email enqueue), audit
  api/v1/        routers: auth, users, admin, health
  worker/        Celery app + idempotent tasks (system emails)
  mail/          SMTP client for system mail (Phase 1); IMAP/SMTP user-mail adapters (Phase 3–4)
  provisioning/  (Phase 2) MariaDB/Dovecot mailbox provisioning, isolated behind one interface
```

Logical modules from the brief map onto this as: Authentication, Users, Security/abuse,
Background jobs, Notifications (email) → Phase 1; Provisioning → Phase 2; IMAP, Email, Folders,
Search, Attachments → Phases 3–5; Contacts, Settings → Phase 5; WebSocket notifications and
Administration → Phase 6.

## 3. Data ownership

| Store | Owns | Never holds |
|---|---|---|
| **PostgreSQL** (new, app) | users, profiles, sessions, refresh tokens, one-time tokens, audit log, later contacts/settings/quotas/limits | email messages, folders, flags |
| **MariaDB** (existing) | virtual mailbox records Dovecot/Postfix authenticate against | app accounts, sessions |
| **Dovecot / Maildir** (existing) | every message, folder, flag, special-use attribute — **source of truth for mail** | — |
| **Redis** (app instance) | rate-limit counters, Celery broker/results, pub/sub for WebSocket fan-out, short-lived caches | anything that must survive a flush |

The app's Redis is a **separate container** from the Redis used by Rspamd; the two never share data.

## 4. How the API talks to the mail stack

The API never touches `/var/vmail` and never runs shell commands on the host.

* **Dovecot (IMAP, Phase 3)** — `IMAPS 993`. Headers/previews are fetched with
  `FETCH (ENVELOPE FLAGS BODYSTRUCTURE BODY.PEEK[HEADER.FIELDS …] BODY.PEEK[1]<0.512>)`, full bodies only
  when a message is opened, attachments streamed part by part. Search uses `UID SEARCH`.
  Connections come from a small per-user pool with idle timeout instead of one permanent
  connection per user.
* **Postfix (SMTP, Phase 4)** — submission `587` + STARTTLS + SMTP AUTH as the user's mailbox.
  Postfix then relays through Brevo, so the path is *React → FastAPI → Postfix → Brevo → recipient*.
  Postfix's `smtpd_sender_login_maps` (to be confirmed) plus an API-side check stop sender spoofing.
  A 250 from Postfix means **queued**, not delivered; status is reported that way.
* **MariaDB (Phase 2, built)** — account `email_provisioner`: SELECT on `virtual_domains` and
  `virtual_aliases`; SELECT/INSERT/DELETE and UPDATE of the `password` column only on `virtual_users`.
  Production connects over the host's unix socket (no TCP listener change). No schema change.
* **Maildir (Phase 2, built)** — Dovecot creates the Maildir itself on the first login. Default folders
  are created over IMAP (`CREATE` + `SUBSCRIBE`), so the API needs no filesystem access.
* **How the API logs into a mailbox** — decided: a Dovecot *master user* (`<mailbox>*<master>`) with
  `allow_nets` limited to the Techomato Email Docker subnet. Proposal: `docs/PHASE2_SERVER_CHANGES.md`
  (not applied until approved).

In production, containers reach host services as `mail.techomato.com`, mapped to `host-gateway`, so
the Let's Encrypt certificate verifies. See `docs/PHASE2_SERVER_CHANGES.md` for networking.

## 5. Registration and mailbox provisioning

Phase 1 (implemented):

1. `GET /auth/availability?username=` — format rules + reserved names + taken check.
2. `POST /auth/register` — invite check, per-IP rate limit, password policy, recovery-email cap,
   Argon2id hash, user row with `status=pending_verification`, `mailbox_status=not_provisioned`.
3. A verification link is emailed (Celery) to the **recovery email** — the new `@techomato.com`
   address cannot receive mail before it exists, so verification has to use an outside address.
4. `POST /auth/verify-email` — single-use hashed token → `status=active`, welcome email queued.

Phase 2 (implemented) — a saga with its state in PostgreSQL (`app/provisioning/`):

```
users.mailbox_status: not_provisioned → pending → ready
                                          ↘ failed (address_conflict | domain_missing |
                                                    password_hash_missing | <error after retries>)
account deleted → disabled (row kept, password set to an unusable hash)
```

* **Mailbox hash.** Whenever Techomato Email sees the plaintext password (register, reset, change), it also
  stores a salted Dovecot hash in `users.mailbox_password_hash`. The default is
  `{SHA512-CRYPT}$6$rounds=100000$…`, matching `default_pass_scheme`. No plaintext is ever stored.
* **Ownership.** A `virtual_users` row is "ours" only if its id equals `users.mailbox_external_id`,
  or if its password equals our salted hash. The second case covers a crash between INSERT and
  recording the id. A row that is not ours is never updated or deleted.

1. After verification the API enqueues `provision_mailbox(user_id)` and returns immediately.
2. The task takes a Redis lock per user, sets `pending`, and looks the address up in MariaDB:
   * Absent: INSERT.
   * Present and ours: continue.
   * Present and not ours: `failed/address_conflict`.
3. It records the row id and syncs the hash if it differs.
4. It logs in over IMAP as the master user, which creates the Maildir, then runs `CREATE`/`SUBSCRIBE`
   for the default folders.
5. It sets `ready`, `provisioned_at` and the quota, and writes an audit entry.
6. Failures retry with backoff (30 s doubling, capped at 30 min, `PROVISIONING_MAX_RETRIES`).
   After the last retry, compensation deletes **only our row** and marks the mailbox `failed`.
   Maildir is never touched.
7. Beat re-queues mailboxes stuck in `pending` every 10 minutes.

Password change and reset enqueue `sync_mailbox_password`. Account deletion enqueues
`disable_mailbox`, which overwrites the hash with `{CRYPT}!disabled-by-email` and never deletes the
row or the mail. Availability checks include existing `virtual_users` and alias sources.

## 6. Authentication model

* **Passwords**: Argon2id (`argon2-cffi`, OWASP parameters). Policy: 10–128 chars, a letter and a
  digit, not containing the username, not on a common-password list.
* **Access token**: JWT HS256, 15 min, claims `sub sid role typ`. HttpOnly cookie `techomato_access`.
  Every request re-checks the session row, so revocation is immediate.
* **Refresh token**: 256-bit random, stored as SHA-256, 30 days, HttpOnly cookie `techomato_refresh`
  scoped to `/api/v1/auth`. Rotated on every use; re-use of a rotated token revokes the whole
  session (theft signal) unless it happens within a short grace window (parallel tabs).
* **CSRF**: (1) every unsafe request must carry `X-Requested-With: Techomato Email`, which forces a CORS
  preflight that only `CORS_ORIGINS` pass; (2) authenticated unsafe requests also carry
  `X-CSRF-Token = HMAC(secret, session_id)`, returned by login/refresh/session endpoints.
* **RBAC**: `user | admin | super_admin`, enforced only on the backend (`require_role`).
* **Sessions**: one row per device login (IP, user agent, last seen); list / revoke one / revoke
  others. Login successes and failures go to the audit log (= login history).

## 7. Security risks and mitigations

| Risk | Mitigation |
|---|---|
| Mass account creation | Invite-only sign-up (production refuses open mode), per-IP registration limit, recovery-email verification, accounts-per-recovery-email cap, reserved names |
| Credential stuffing / brute force | per-IP and per-account login throttles in Redis, constant-time dummy hash for unknown users, generic error messages, audit log |
| Token theft | HttpOnly+Secure cookies, short access TTL, refresh rotation with re-use detection, session revocation |
| CSRF | custom header + strict CORS allowlist + per-session HMAC token |
| XSS in mail bodies (Phase 3) | server-side sanitisation, rendering in a sandboxed `iframe` (`sandbox` without `allow-scripts`, `srcdoc`, CSP `default-src 'none'`), remote images blocked by default |
| Sender spoofing / open relay (Phase 4) | From must equal the authenticated mailbox; SMTP AUTH as that mailbox; Postfix sender login maps; daily send quotas |
| Mailbox IDOR | mailbox identity always derived from the session, never from request input |
| SSRF | the API never fetches user-supplied URLs; remote images are proxied (later) via an allowlist-free fetcher that rejects private ranges |
| Dangerous uploads (Phase 4) | size/type limits, content sniffing, streamed to a controlled store, ClamAV hook |
| Infra exposure | Postgres/Redis unpublished in production, MariaDB account least-privilege, no shell/SQL in admin API |
| Secrets | env vars only, validated at startup, production refuses weak/default secrets |

## 8. Open questions

1. Final hostnames — assumed `email.techomato.com` (SPA) and `api.email.techomato.com` (API).
2. Is anything already on ports 80/443 (nginx, certbot `--standalone`)? See DEPLOYMENT.md §0. **Open.**
3. ~~Dovecot/MariaDB details~~ — received 2026-11-30.
4. ~~Master user vs session password~~ — master user.
5. `postconf -n`, `postconf -M`, `postconf -P`, `ip -4 addr` — needed to finalise PHASE4_SERVER_CHANGES.md. **Open.**
6. ~~System mailbox~~ — `no-reply@techomato.com`.
8. ~~Reverse proxy~~ — Traefik, in `docker-compose.prod.yml`.
7. Note: "Email verification" in the brief is done against a **recovery email**, which is added to
   registration. Password reset also goes there.
