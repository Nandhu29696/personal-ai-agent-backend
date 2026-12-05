"""Calendar sync backoff: a calendar that fails to sync waits before it is tried again.

Revision ID: 0021
Revises: 0020
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("connections", sa.Column("sync_retry_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("connections", "sync_retry_at")
