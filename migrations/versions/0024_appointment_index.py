"""Index for the appointment reminder sweep, which runs every worker tick.

Revision ID: 0024
Revises: 0023
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_appointments_status_starts_at", "appointments", ["status", "starts_at"])


def downgrade() -> None:
    op.drop_index("ix_appointments_status_starts_at", table_name="appointments")
