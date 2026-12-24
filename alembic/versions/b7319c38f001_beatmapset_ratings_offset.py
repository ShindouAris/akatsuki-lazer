"""Store beatmapset ratings and online timing offsets."""

import sqlalchemy as sa

from alembic import op

revision = "b7319c38f001"
down_revision = "f6c2e8b4d013"


def upgrade() -> None:
    op.add_column("beatmapsets", sa.Column("offset", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "user_beatmap_ratings",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("beatmapset_id", sa.Integer(), sa.ForeignKey("beatmapsets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("rating", sa.Integer(), nullable=False),
    )
    op.create_index("ix_user_beatmap_ratings_beatmapset_id", "user_beatmap_ratings", ["beatmapset_id"])


def downgrade() -> None:
    op.drop_table("user_beatmap_ratings")
    op.drop_column("beatmapsets", "offset")
