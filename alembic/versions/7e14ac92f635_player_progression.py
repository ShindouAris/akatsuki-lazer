"""Persist profile pins, badge awards, and ranked season schedules."""

import sqlalchemy as sa

from alembic import op

revision = "7e14ac92f635"
down_revision = "c8174d61ad21"


def upgrade() -> None:
    op.add_column("scores", sa.Column("pinned_at", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("pinned_badge", sa.String(255)))
    op.create_table(
        "user_badges",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("image", sa.String(255), primary_key=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("image_url", sa.Text(), nullable=False),
        sa.Column("image_url_2x", sa.Text()),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("awarded_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "ranked_seasons",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("pool_id", sa.Integer(), sa.ForeignKey("matchmaking_pools.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_ranked_seasons_pool_id", "ranked_seasons", ["pool_id"])


def downgrade() -> None:
    op.drop_table("ranked_seasons")
    op.drop_table("user_badges")
    op.drop_column("users", "pinned_badge")
    op.drop_column("scores", "pinned_at")
