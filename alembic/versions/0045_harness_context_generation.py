"""Per-context memory dependencies and generation fences, without SDK log parsing."""

import sqlalchemy as sa
from eduagents_api.models import Base

from alembic import op

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade():
    existing = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("harness_sessions")}
    for name in ("context_generation", "memory_dependencies", "dependency_tracking", "context_invalidated"):
        if name not in existing:
            op.add_column("harness_sessions", Base.metadata.tables["harness_sessions"].c[name]._copy())
    # Existing archives have unknown dependencies. Do not infer that absence
    # of host metadata means the opaque native transcript never used memory.
    op.execute("UPDATE harness_sessions SET dependency_tracking=false")
    Base.metadata.create_all(op.get_bind(), tables=[Base.metadata.tables["harness_context_audits"]])
    predicate = "tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid"
    op.execute("ALTER TABLE harness_context_audits ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE harness_context_audits FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY tenant_isolation ON harness_context_audits USING ({predicate}) WITH CHECK ({predicate})")
    op.execute("GRANT SELECT,INSERT,UPDATE,DELETE ON harness_context_audits TO edu_app")
    op.create_index("ix_context_audit_user_created", "harness_context_audits", ["user_id", "created_at"])


def downgrade():
    # Stop API/ARQ before rollback. The old implementation cannot enforce a
    # generation fence, so do not hand it a potentially stale native archive.
    op.execute("UPDATE harness_sessions SET native_archive='{}'::jsonb,native_session_id=''")
    op.drop_table("harness_context_audits")
    for name in ("context_invalidated", "dependency_tracking", "memory_dependencies", "context_generation"):
        op.drop_column("harness_sessions", name)
