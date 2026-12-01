"""Operator CLI (run inside the api container).

    python -m app.cli set-role <username> <user|admin|super_admin>
"""

import asyncio
import sys

from sqlalchemy import update

from app.db.session import SessionLocal
from app.models import Role, User


async def set_role(username: str, role: str) -> None:
    Role(role)  # validates
    async with SessionLocal() as db:
        result = await db.execute(update(User).where(User.username == username.lower()).values(role=role))
        await db.commit()
    if result.rowcount != 1:
        sys.exit(f"No user named {username!r}")
    print(f"{username} is now {role}")


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["set-role", username, role]:
            asyncio.run(set_role(username, role))
        case _:
            sys.exit(__doc__)
