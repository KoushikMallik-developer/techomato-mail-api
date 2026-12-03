"""mailbox_preexisting: accounts linked to a mailbox created outside Techomato Email

Revision ID: a1c4e7d2b9f0
Revises: f8dd3076be7c
Create Date: 2026-12-01 00:00:00
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'a1c4e7d2b9f0'
down_revision: str | None = 'f8dd3076be7c'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('users', sa.Column('mailbox_preexisting', sa.Boolean(), server_default='false', nullable=False))


def downgrade() -> None:
    op.drop_column('users', 'mailbox_preexisting')
