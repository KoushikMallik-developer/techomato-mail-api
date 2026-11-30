# TMail — API

FastAPI backend for TMail, Techomato's webmail. Runs next to the existing Postfix / Dovecot / MariaDB /
Rspamd stack on `mail.techomato.com` and never replaces it.

- Architecture, data ownership, security model, open questions: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Phases and status: [docs/ROADMAP.md](docs/ROADMAP.md)
- Every environment variable is documented in [.env.example](.env.example)
- Interactive API docs (dev only): http://127.0.0.1:8000/docs

## Run locally (Docker)

```bash
cp .env.example .env                 # dev defaults work as-is
docker compose up -d --build         # api, worker (with beat), postgres, redis, mailpit
docker compose ps                    # all services should be Up
curl http://127.0.0.1:8000/api/v1/health/ready
```

The `api` container runs `alembic upgrade head` on start. Every system email (verification, welcome,
reset) lands in Mailpit: http://localhost:8025 — nothing leaves your machine.

| Task | Command |
|---|---|
| Apply migrations | `docker compose run --rm api alembic upgrade head` |
| New migration | `docker compose run --rm api alembic revision --autogenerate -m "message"` |
| Tests (separate `tmail_test` DB, `mailserver_test` MariaDB, Redis DB 15, fake outbox/jobs) | `docker compose run --rm --no-deps api pytest -q` (not `exec`: the running api container's 512 MB limit is too small for both) |
| Lint | `docker compose run --rm --no-deps api ruff check .` |
| Dependency audit | `docker compose run --rm --no-deps api pip-audit -r requirements.txt` |
| Make someone admin | `docker compose run --rm api python -m app.cli set-role <username> admin` |
| Sign-up invite link (when `REGISTRATION_MODE=invite`, the default) | `docker compose exec api python -m app.cli create-invite "note"` |
| Logs | `docker compose logs -f api worker` |
| Stop | `docker compose down` (add `-v` to wipe Postgres/Redis data) |

> If `api` stays in `Created` after a failed first start, run `docker compose up -d --force-recreate api`.

## API surface — base `/api/v1`

The full list is in the OpenAPI docs (`/docs` in dev). In short:

* **Auth:** `/auth/*` (register, verify, login, refresh, logout, password reset/change, sessions, login history).
* **Users:** `/users/me`.
* **Mail:** `/mail/folders`, `/mail/messages`, `/mail/search`, `/mail/drafts`, `/mail/attachments`, `/mail/send`, `/mail/outbox`, `/mail/limits`.
* **Contacts:** `/contacts`.
* **Real-time:** `WS /ws`.
* **Admin:** `/admin/*` (stats, users, audit, abuse).
* **Health:** `/health/live`, `/health/ready`.

Every write needs `X-Requested-With: TMail`; signed-in writes also need `X-CSRF-Token` (returned by
login/refresh/session). Errors are always `{"error": {"code", "message", "details"}}`.

## Production

* [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): `docker-compose.prod.yml` with Traefik, and the server changes that must be approved first.
* [docs/OPERATIONS.md](docs/OPERATIONS.md): backups (`scripts/backup.sh`), restore, monitoring, rotating secrets, incidents.
* [docs/SECURITY_REVIEW.md](docs/SECURITY_REVIEW.md): the controls in place and the known limits.

## Dev mailboxes

`docker compose up` also starts `dovecot-dev` / `dovecot-test`: Ubuntu 24.04 + Dovecot 2.3.21 with the
production SQL auth and the master user proposed in `docs/PHASE2_SERVER_CHANGES.md`. Dev only:
production uses the host's existing Dovecot. Register and verify an account (Mailpit link), then fill
its mailbox with sample mail (APPENDed over IMAP, nothing is sent):

    docker compose exec api python -m scripts.seed_dev_mail <user>@techomato.com
