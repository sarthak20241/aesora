"""Add user profiles"""

from alembic import op
import sqlalchemy as sa


revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("display_name", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )
    op.add_column("calendar_connections", sa.Column("user_id", sa.Uuid(), nullable=False))
    op.create_index(op.f("ix_calendar_connections_user_id"), "calendar_connections", ["user_id"])
    op.create_foreign_key(
        "fk_calendar_connections_user_id",
        "calendar_connections",
        "users",
        ["user_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_calendar_connections_user_id", "calendar_connections", type_="foreignkey"
    )
    op.drop_index(op.f("ix_calendar_connections_user_id"), table_name="calendar_connections")
    op.drop_column("calendar_connections", "user_id")
    op.drop_table("users")
