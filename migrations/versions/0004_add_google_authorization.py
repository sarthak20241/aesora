"""Add Google authorization to user profiles."""

from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("google_subject", sa.String(), nullable=True))
    op.add_column("users", sa.Column("google_refresh_token_encrypted", sa.Text(), nullable=True))
    op.create_unique_constraint("users_google_subject_key", "users", ["google_subject"])


def downgrade() -> None:
    op.drop_constraint("users_google_subject_key", "users", type_="unique")
    op.drop_column("users", "google_refresh_token_encrypted")
    op.drop_column("users", "google_subject")
