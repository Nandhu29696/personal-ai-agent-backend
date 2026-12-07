"""Email isn't stored: mail is read live from Gmail or Outlook. Drop the stored messages and
thread summaries, and the sync cursors. Only when a mailbox was last checked is kept.

Revision ID: 0031
Revises: 0030
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("email_thread_insights")
    op.drop_table("email_messages")
    op.drop_column("email_sync_state", "history_id")
    op.drop_column("email_sync_state", "last_full_sync_at")


def downgrade() -> None:
    op.add_column("email_sync_state", sa.Column("last_full_sync_at", sa.DateTime(timezone=True)))
    op.add_column("email_sync_state", sa.Column("history_id", sa.String(32)))
    op.create_table(
        "email_messages",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("gmail_id", sa.String(512), nullable=False),
        sa.Column("thread_id", sa.String(512), nullable=False),
        sa.Column("from_name", sa.String(200)),
        sa.Column("from_addr", sa.String(320)),
        sa.Column("subject", sa.String(500), nullable=False),
        sa.Column("snippet", sa.String(500), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("label_ids", postgresql.JSONB(), nullable=False),
        sa.Column("category", sa.String(20), nullable=False),
        sa.Column("is_unread", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["connection_id"], ["connections.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("connection_id", "gmail_id"),
    )
    op.create_index("ix_email_messages_owner_received", "email_messages",
                    ["owner_user_id", "received_at"])
    op.create_index("ix_email_messages_thread_id", "email_messages", ["thread_id"])
    op.create_table(
        "email_thread_insights",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("thread_id", sa.String(512), nullable=False),
        sa.Column("message_count", sa.Integer(), nullable=False),
        sa.Column("summary", postgresql.JSONB(), nullable=False),
        sa.Column("action_items", postgresql.JSONB(), nullable=False),
        sa.Column("needs_reply", sa.Boolean(), nullable=False),
        sa.Column("generated_by", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["connection_id"], ["connections.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("connection_id", "thread_id"),
    )
    op.create_index("ix_email_thread_insights_owner_user_id", "email_thread_insights",
                    ["owner_user_id"])
