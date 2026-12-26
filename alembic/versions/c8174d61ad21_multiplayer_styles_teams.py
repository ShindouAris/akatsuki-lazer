"""Keep freestyle and the starting teams with each playlist item."""
import sqlalchemy as sa

from alembic import op

revision = "c8174d61ad21"
down_revision = "b7319c38f001"
table = "multiplayer_playlist_items"


def upgrade() -> None:
    op.add_column(table, sa.Column("freestyle", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column(table, sa.Column("teams", sa.Text(), nullable=False, server_default="{}"))


def downgrade() -> None:
    op.drop_column(table, "teams")
    op.drop_column(table, "freestyle")
