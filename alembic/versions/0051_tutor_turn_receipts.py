"""Durable turn identity and result; Redis is a delivery channel."""
from alembic import op

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE tutor_turn_receipts (
        user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        turn_id UUID NOT NULL, tenant_id UUID NOT NULL,
        thread_local_id UUID NOT NULL, fingerprint VARCHAR(64) NOT NULL,
        status VARCHAR(16) NOT NULL DEFAULT 'pending', claim_token UUID,
        started_at TIMESTAMPTZ, result JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (user_id, turn_id))""")
    op.execute("ALTER TABLE tutor_turn_receipts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE tutor_turn_receipts FORCE ROW LEVEL SECURITY")
    op.execute("""CREATE POLICY tutor_turn_owner ON tutor_turn_receipts USING (
        tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
        OR current_setting('app.is_admin', true) = 'true') WITH CHECK (
        tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid
        OR current_setting('app.is_admin', true) = 'true')""")


def downgrade():
    op.drop_table("tutor_turn_receipts")
