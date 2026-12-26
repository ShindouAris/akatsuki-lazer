"""Add report queues, moderation audit log, and account verification state."""

import sqlalchemy as sa

from alembic import op

revision = "c9642fd73b15"
down_revision = "53ac71df8209"


def upgrade() -> None:
    op.add_column("users", sa.Column("is_moderator", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("users", sa.Column("silenced_until", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("email_verified_at", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("email_verification_digest", sa.String(64)))
    op.add_column("users", sa.Column("email_verification_expires_at", sa.DateTime(timezone=True)))
    op.create_index("ix_users_email_verification_digest", "users", ["email_verification_digest"], unique=True)
    op.create_table(
        "player_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("reporter_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("subject_type", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(80), nullable=False),
        sa.Column("details", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column("reviewer_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.UniqueConstraint("reporter_id", "subject_type", "subject_id", name="uq_player_report_subject"),
    )
    op.create_index("ix_player_reports_reviewed_at", "player_reports", ["reviewed_at"])
    op.create_table(
        "moderation_actions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("moderator_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("until", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_moderation_actions_user_id", "moderation_actions", ["user_id"])


def downgrade() -> None:
    op.drop_table("moderation_actions")
    op.drop_table("player_reports")
    op.drop_index("ix_users_email_verification_digest", table_name="users")
    for column in ("email_verification_expires_at", "email_verification_digest", "email_verified_at",
                   "silenced_until", "is_moderator"):
        op.drop_column("users", column)
