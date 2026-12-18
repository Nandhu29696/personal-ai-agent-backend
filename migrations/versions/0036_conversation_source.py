"""Mark whether a conversation was typed or spoken.

Revision ID: 0036
Revises: 0035
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("conversations",
                  sa.Column("source", sa.String(10), nullable=False, server_default="chat"))


def downgrade() -> None:
    op.drop_column("conversations", "source")
