"""Authenticator-app second step and the admin's per-user switch.

Revision ID: 0030
Revises: 0029
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("totp_secret_enc", sa.String(300), nullable=True))
    op.add_column("users", sa.Column("totp_enabled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("totp_last_step", sa.Integer(), nullable=True))
    op.add_column("users", sa.Column("mfa_override", sa.Boolean(), nullable=True))
    op.add_column("users", sa.Column("failed_mfa_attempts", sa.Integer(), nullable=False,
                                     server_default="0"))


def downgrade() -> None:
    for column in ("failed_mfa_attempts", "mfa_override", "totp_last_step",
                   "totp_enabled_at", "totp_secret_enc"):
        op.drop_column("users", column)
