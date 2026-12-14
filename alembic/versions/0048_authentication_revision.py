"""Fence old access credentials and distinguish recent rotation conflicts."""

from alembic import op

revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None


def upgrade():
    # Initial schema imports current ORM metadata. Existing installations need
    # these additions; new installations may already have the same columns.
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS auth_revision INTEGER NOT NULL DEFAULT 1")
    op.execute("UPDATE users SET auth_revision=GREATEST(auth_revision,2) WHERE status <> 'active'")
    op.execute("ALTER TABLE refresh_tokens ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ")
    op.execute("ALTER TABLE refresh_tokens ADD COLUMN IF NOT EXISTS revocation_reason VARCHAR(16)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_refresh_tokens_rotated_from ON refresh_tokens(rotated_from)")


def downgrade():
    # Writers must be stopped before reverting credential enforcement. No user
    # or token row is deleted; older code loses revision-based access revocation.
    op.execute("DROP INDEX IF EXISTS ix_refresh_tokens_rotated_from")
    op.drop_column("refresh_tokens", "revocation_reason")
    op.drop_column("refresh_tokens", "revoked_at")
    op.drop_column("users", "auth_revision")
