# Techomato Email — Roadmap

Every phase is built and tested locally against Dovecot 2.3.21, MariaDB with the production grants,
and Mailpit. **Nothing has run on the real server yet.** That waits on the server changes in
`PHASE2_SERVER_CHANGES.md` and `PHASE4_SERVER_CHANGES.md`. Status as of 2026-11-30.

## Phase 1 — Foundation and authentication (done)
Repos, config validation, JSON logging, Postgres + Alembic, Redis rate limits, Celery, registration
with availability check and recovery-email cap, email verification, login/refresh rotation
with reuse detection, sessions, password reset/change, login history, profile, RBAC, Gmail-style
frontend shell.

## Phase 2 — Mailbox provisioning (code done; server changes awaiting approval)
MariaDB schema inspected, provisioning saga with compensation, SHA512-CRYPT hashes, IMAP master login,
default folders, password sync, disable on delete or suspend, stuck-job re-queue. Tested against a
MariaDB copy with the production grants.

## Phase 3 — Inbox and IMAP (done)
Per-user IMAP pool, folders with special-use roles, UID paging, previews, sanitised reader in a
sandboxed iframe, attachments, read/star/archive/spam/move/delete.

## Phase 4 — SMTP and composer (done; Postfix listener awaiting approval)
Composer windows (up to 3, minimise/maximise), recipient chips with contact autocomplete, rich text,
attachments (upload and drag-and-drop), drafts autosaved via IMAP APPEND, reply/reply-all/forward with
Gmail's rules, signatures, send with an undo window (`UNDO_SEND_SECONDS`, default 5 s), sending status pushed live, daily limits,
Sent copy filing, `\Answered` on replies, re-queue of sends lost by the broker.
Known limits: reopening a draft loses its In-Reply-To; the address parser doesn't handle a comma
inside a quoted display name.

## Phase 5 — Full experience (done)
Search across folders with operators (`from: to: subject: has:attachment is:unread is:starred
in:`), Starred across all folders, labels (create/rename/delete), empty Trash/Spam, contacts, page
size, signature editor, storage meter.

## Phase 6 — Real-time and administration (done)
IMAP IDLE watcher per connected user → Redis pub/sub → WebSocket (origin-checked, session re-checked
every 60 s). Admin console: overview, users (suspend, roles, quota, send limit, disable sending,
retry provisioning, revoke sessions), audit log, abuse view.
Known limits: IDLE watches Inbox only (other folders refresh on navigation); quota is shown, not
enforced by Dovecot.

## Phase 7 — Production hardening (done; not yet deployed)
Production compose with Traefik (ACME, file provider, no Docker socket), hardened containers,
readiness probe, backups/restore scripts, CI for both repos, dependency audits clean, docs:
`DEPLOYMENT.md`, `OPERATIONS.md`, `SECURITY_REVIEW.md`.

## Launch controls (done)
Accounts are created by admins only (Admin console → Users → New user); the employee sets a password from an
emailed setup link. Self sign-up, invites and REGISTRATION_MODE were removed. The `invites` and `site_settings`
tables are no longer used; drop them in a later migration.

## Next (not started)
2FA (TOTP), Dovecot quota enforcement (server change), adding a recovery email to accounts linked
from an existing mailbox, threaded conversation view, a modern editor in place of
`execCommand`.
