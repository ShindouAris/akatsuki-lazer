"""Store community comments, votes, and local news."""

import sqlalchemy as sa

from alembic import op

revision = "53ac71df8209"
down_revision = "7e14ac92f635"


def upgrade() -> None:
    op.create_table(
        "news_posts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(160), nullable=False, unique=True),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("author", sa.String(120), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("first_image", sa.Text()),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_news_posts_published_at", "news_posts", ["published_at"])
    op.create_table(
        "community_comments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("target_type", sa.String(20), nullable=False),
        sa.Column("target_id", sa.Integer(), nullable=False),
        sa.Column("parent_id", sa.Integer(), sa.ForeignKey("community_comments.id", ondelete="CASCADE")),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_community_comment_thread", "community_comments", ["target_type", "target_id", "parent_id", "id"])
    op.create_table(
        "community_comment_votes",
        sa.Column("comment_id", sa.Integer(), sa.ForeignKey("community_comments.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    )

    op.create_table(
        "community_teams",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("short_name", sa.String(8), nullable=False, unique=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("leader_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("default_ruleset_id", sa.Integer(), nullable=False),
        sa.Column("is_open", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "community_team_members",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("community_teams.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_community_team_members_team_id", "community_team_members", ["team_id"])

    op.create_table(
        "playlist_participants",
        sa.Column("room_id", sa.Integer(), sa.ForeignKey("multiplayer_rooms.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    )
    op.execute(sa.text(
        "INSERT INTO playlist_participants (room_id, user_id) "
        "SELECT id, host_id FROM multiplayer_rooms WHERE type = 'playlists' AND status <> 'closed' AND host_id IS NOT NULL"
    ))
    op.execute(sa.text(
        "UPDATE multiplayer_rooms SET participant_count = "
        "(SELECT count(*) FROM playlist_participants WHERE room_id = multiplayer_rooms.id) WHERE type = 'playlists'"
    ))


def downgrade() -> None:
    op.drop_table("playlist_participants")
    op.drop_table("community_team_members")
    op.drop_table("community_teams")
    op.drop_table("community_comment_votes")
    op.drop_table("community_comments")
    op.drop_table("news_posts")
