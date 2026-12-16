"""Scope calendar connections to their owner."""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(
        "calendar_connections_google_calendar_id_key", "calendar_connections", type_="unique"
    )
    op.create_unique_constraint(
        "uq_calendar_connections_user_google_id",
        "calendar_connections",
        ["user_id", "google_calendar_id"],
    )


def downgrade() -> None:
    op.create_unique_constraint(
        "calendar_connections_google_calendar_id_key", "calendar_connections", ["google_calendar_id"]
    )
    op.drop_constraint(
        "uq_calendar_connections_user_google_id", "calendar_connections", type_="unique"
    )
