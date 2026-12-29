"""Two-factor sign-in: authenticator columns on app_user and app_recovery_code; nothing else is
touched, and every existing account starts with two-factor off.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-29
"""

# Third party
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("app_user", sa.Column("totp_secret", sa.Text, nullable=True))
    op.add_column("app_user", sa.Column("totp_pending_secret", sa.Text, nullable=True))
    op.add_column("app_user", sa.Column("totp_last_step", sa.Integer, nullable=True))
    op.add_column(
        "app_user",
        sa.Column("totp_failures", sa.Integer, nullable=False, server_default="0"),
    )
    op.create_table(
        "app_recovery_code",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.Integer, nullable=False),
        sa.Column("code_hash", sa.Text, nullable=False, unique=True),
        sa.Column("created_at", sa.Text, nullable=False),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_app_recovery_code_user_id", "app_recovery_code", ["user_id"])


def downgrade() -> None:
    raise NotImplementedError("Two-factor settings are kept; there is no way back.")
