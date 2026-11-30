"""Operator CLI (run inside the api container).

    python -m app.cli set-role <username> <user|admin|super_admin>
    python -m app.cli create-invite [note]      # the first invite, before any admin exists
"""

import asyncio
import sys
from datetime import timedelta

from sqlalchemy import update

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.models import Role, User
from app.repositories.audit import AuditRepository
from app.repositories.invites import InviteRepository


async def set_role(username: str, role: str) -> None:
    Role(role)  # validates
    async with SessionLocal() as db:
        result = await db.execute(update(User).where(User.username == username.lower()).values(role=role))
        await db.commit()
    if result.rowcount != 1:
        sys.exit(f"No user named {username!r}")
    print(f"{username} is now {role}")


async def create_invite(note: str) -> None:
    settings = get_settings()
    async with SessionLocal() as db:
        invite, raw = InviteRepository(db).create(None, note[:120], timedelta(days=settings.invite_ttl_days))
        await db.flush()
        AuditRepository(db).record("cli.invite_created", target_type="invite", target_id=str(invite.id),
                                   note=invite.note)
        await db.commit()
    print(f"{settings.frontend_url}/signup?invite={raw}")
    print(f"Single use, expires in {settings.invite_ttl_days} days. It is not stored and won't be shown again.")


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["set-role", username, role]:
            asyncio.run(set_role(username, role))
        case ["create-invite", *note]:
            asyncio.run(create_invite(" ".join(note)))
        case _:
            sys.exit(__doc__)
