"""News isn't stored: feeds are fetched live and kept in memory. Digests keep only the day
they were sent.

Revision ID: 0028
Revises: 0027
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("news_digests", "story_ids")
    op.drop_table("news_stories")


def downgrade() -> None:
    op.create_table(
        "news_stories",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("cluster_key", sa.String(64), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("summarized_by", sa.String(16), nullable=False),
        sa.Column("summary_source_count", sa.Integer(), nullable=False),
        sa.Column("topic", sa.String(32), nullable=False),
        sa.Column("sources", postgresql.JSONB(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("cluster_key"),
    )
    op.create_index("ix_news_stories_published", "news_stories", ["published_at"])
    op.create_index("ix_news_stories_topic", "news_stories", ["topic"])
    op.add_column("news_digests", sa.Column(
        "story_ids", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False))
