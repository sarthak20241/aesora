"""Add paused_at and last_error to sync job tables."""

from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("account_discovery_jobs", "calendar_sync_jobs"):
        op.add_column(table, sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column(table, sa.Column("last_error", sa.Text(), nullable=True))


def downgrade() -> None:
    for table in ("calendar_sync_jobs", "account_discovery_jobs"):
        op.drop_column(table, "last_error")
        op.drop_column(table, "paused_at")
