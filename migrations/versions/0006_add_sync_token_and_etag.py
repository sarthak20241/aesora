"""Add sync_token on calendar_connections and etag on events."""

from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("calendar_connections", sa.Column("sync_token", sa.String(), nullable=True))
    op.add_column("events", sa.Column("etag", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("events", "etag")
    op.drop_column("calendar_connections", "sync_token")
