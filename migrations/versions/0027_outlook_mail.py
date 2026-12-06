"""Outlook mail: message and thread ids from Microsoft Graph are longer than Gmail's.

Revision ID: 0027
Revises: 0026
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (("email_messages", "gmail_id"), ("email_messages", "thread_id"),
           ("email_thread_insights", "thread_id"))


def upgrade() -> None:
    for table, column in COLUMNS:
        op.alter_column(table, column, type_=sa.String(512), existing_type=sa.String(64),
                        existing_nullable=False)


def downgrade() -> None:
    # Outlook rows don't fit the old width; they go first.
    op.execute("DELETE FROM connections WHERE provider = 'microsoft'")
    for table, column in COLUMNS:
        op.alter_column(table, column, type_=sa.String(64), existing_type=sa.String(512),
                        existing_nullable=False)
