"""Distinguish provider attempts and unknown usage without inventing old labels."""
from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE usage_log ADD COLUMN IF NOT EXISTS usage_status VARCHAR(16) NOT NULL DEFAULT 'legacy'")
    op.execute("ALTER TABLE usage_log ADD COLUMN IF NOT EXISTS provider_attempt_number INTEGER NOT NULL DEFAULT 0")


def downgrade():
    op.drop_column("usage_log", "provider_attempt_number")
    op.drop_column("usage_log", "usage_status")
