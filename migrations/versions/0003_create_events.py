"""Create events"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("calendar_connection_id", sa.Uuid(), nullable=False),
        sa.Column("google_event_id", sa.String(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("location", sa.Text(), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("starts_on", sa.Date(), nullable=True),
        sa.Column("ends_on", sa.Date(), nullable=True),
        sa.Column("time_zone", sa.String(), nullable=True),
        sa.Column("recurrence", postgresql.ARRAY(sa.Text()), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            """
            (starts_at IS NOT NULL AND ends_at IS NOT NULL AND ends_at > starts_at
                AND starts_on IS NULL AND ends_on IS NULL)
            OR
            (starts_on IS NOT NULL AND ends_on IS NOT NULL AND ends_on > starts_on
                AND starts_at IS NULL AND ends_at IS NULL)
            """,
            name="ck_events_time_range",
        ),
        sa.ForeignKeyConstraint(
            ["calendar_connection_id"],
            ["calendar_connections.id"],
            name="fk_events_calendar_connection_id",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "calendar_connection_id", "google_event_id", name="uq_events_calendar_google_id"
        ),
    )


def downgrade() -> None:
    op.drop_table("events")
