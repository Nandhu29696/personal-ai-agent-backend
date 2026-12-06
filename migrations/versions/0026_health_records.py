"""Health records (vitals, medical profile, medicine and appointment details), private
health alerts by default, and a per-user inbox window.

Revision ID: 0026
Revises: 0025
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("health_profiles", sa.Column(
        "alert_details", sa.Boolean(), server_default=sa.text("false"), nullable=False))
    op.add_column("profiles", sa.Column("email_sync_days", sa.Integer(), nullable=True))
    for column in ("purpose_enc", "prescriber_enc", "instructions_enc"):
        op.add_column("medications", sa.Column(column, sa.Text(), nullable=True))
    for column in ("doctor_enc", "specialty_enc", "phone_enc"):
        op.add_column("appointments", sa.Column(column, sa.Text(), nullable=True))
    op.add_column("appointments", sa.Column(
        "kind", sa.String(16), server_default=sa.text("'other'"), nullable=False))
    op.create_table(
        "medical_profiles",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("data_enc", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )


def downgrade() -> None:
    op.drop_table("medical_profiles")
    op.drop_column("appointments", "kind")
    for column in ("doctor_enc", "specialty_enc", "phone_enc"):
        op.drop_column("appointments", column)
    for column in ("purpose_enc", "prescriber_enc", "instructions_enc"):
        op.drop_column("medications", column)
    op.drop_column("profiles", "email_sync_days")
    op.drop_column("health_profiles", "alert_details")
