"""Per-message model usage for the assistant (model, tokens, time), for the admin page.

Revision ID: 0020
Revises: 0019
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("assistant_messages", sa.Column("model", sa.String(120)))
    for name in ("prompt_tokens", "completion_tokens", "latency_ms"):
        op.add_column("assistant_messages",
                      sa.Column(name, sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    for name in ("latency_ms", "completion_tokens", "prompt_tokens", "model"):
        op.drop_column("assistant_messages", name)
