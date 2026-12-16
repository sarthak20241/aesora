"""Add outbound_operations table for write recovery and idempotency."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "outbound_operations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("calendar_connection_id", sa.Uuid(), nullable=False),
        sa.Column("operation_type", sa.String(), nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=True),
        sa.Column("request_hash", sa.String(), nullable=False),
        sa.Column("target_event_id", sa.Uuid(), nullable=True),
        sa.Column("google_event_id", sa.String(), nullable=False),
        sa.Column("expected_etag", sa.String(), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("response_body", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["calendar_connection_id"],
            ["calendar_connections.id"],
            name="fk_outbound_operations_calendar_connection_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_outbound_operations_user_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "idempotency_key", name="uq_outbound_operations_user_idempotency"
        ),
    )
    op.create_index(
        op.f("ix_outbound_operations_calendar_connection_id"),
        "outbound_operations",
        ["calendar_connection_id"],
    )
    op.create_index(
        op.f("ix_outbound_operations_user_id"), "outbound_operations", ["user_id"]
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_outbound_operations_user_id"), table_name="outbound_operations")
    op.drop_index(
        op.f("ix_outbound_operations_calendar_connection_id"),
        table_name="outbound_operations",
    )
    op.drop_table("outbound_operations")
