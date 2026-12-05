"""Safer clean-up of unconfirmed accounts, and a lifetime cap on wrong email codes.

users.unconfirmed_delete_after: only accounts given a deadline (a code was actually emailed at
sign-up from now on) can be removed; accounts from before email verification never are.
email_codes.failed_total: wrong guesses across every code, not reset by a resend.

Revision ID: 0023
Revises: 0022
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("unconfirmed_delete_after", sa.DateTime(timezone=True)))
    op.add_column("email_codes", sa.Column("failed_total", sa.Integer(), nullable=False,
                                           server_default="0"))


def downgrade() -> None:
    op.drop_column("email_codes", "failed_total")
    op.drop_column("users", "unconfirmed_delete_after")
