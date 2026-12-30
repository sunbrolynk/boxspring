"""The library index: app_library_item, one row per gallery whose cbz is in the library;
nothing else is touched.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-30
"""

# Third party
import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "app_library_item",
        sa.Column("gallery_id", sa.Integer, primary_key=True, autoincrement=False),
        sa.Column("relpath", sa.Text, nullable=False),
        sa.Column("bytes", sa.Integer, nullable=False),
        sa.Column("mtime_ns", sa.Integer, nullable=False),
        sa.Column("saved_run_id", sa.Integer, nullable=True),
        sa.Column("saved_at", sa.Text, nullable=False),
    )


def downgrade() -> None:
    raise NotImplementedError("The library index is kept; there is no way back.")
