"""Retire unused structures without discarding historical business content.

Freeze old API/worker writers before deployment. All emptiness checks and DDL
share exclusive locks and one PostgreSQL transaction. A populated retired
table/column aborts the migration; there is no CASCADE or automatic row purge.
Only checkpoint_migrations' integer version metadata may contain values.
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None

RETIRED_TABLES = (
    "organizations", "chat_threads", "metacognition_calibrations",
    "checkpoint_writes", "checkpoint_blobs", "checkpoints", "checkpoint_migrations",
)
RETIRED_COLUMNS = {
    "users": ("org_id",), "chat_messages": ("thread_id",),
    "mastery_records": ("stability",), "learner_memory_policies": ("blocked_fingerprints",),
}


def upgrade():
    bind = op.get_bind()
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    # An owner subject to FORCE RLS must fail rather than mistake hidden rows
    # for empty data. The deployment uses the migration/admin role.
    op.execute("SET LOCAL row_security = off")
    tables = set(sa.inspect(bind).get_table_names(schema="public"))
    targets = sorted(tables.intersection((*RETIRED_TABLES, *RETIRED_COLUMNS)))
    if targets:
        op.execute("LOCK TABLE " + ",".join(f'public."{name}"' for name in targets) + " IN ACCESS EXCLUSIVE MODE")
    for name in RETIRED_TABLES:
        if name not in tables or name == "checkpoint_migrations":
            continue
        if bind.execute(sa.text(f'SELECT EXISTS(SELECT 1 FROM public."{name}")')).scalar_one():
            raise RuntimeError(f"SCHEMA_RETIREMENT_BLOCKED: {name} contains historical rows")
    if "checkpoint_migrations" in tables:
        columns = sa.inspect(bind).get_columns("checkpoint_migrations", schema="public")
        if len(columns) != 1 or columns[0]["name"] != "v" or not isinstance(columns[0]["type"], sa.Integer):
            raise RuntimeError("SCHEMA_RETIREMENT_BLOCKED: unknown checkpoint migration metadata")
    present = {}
    for table, names in RETIRED_COLUMNS.items():
        columns = {c["name"] for c in sa.inspect(bind).get_columns(table, schema="public")}
        present[table] = [name for name in names if name in columns]
        for name in present[table]:
            predicate = f'"{name}" IS NOT NULL'
            if name == "blocked_fingerprints":
                predicate += f" AND \"{name}\" NOT IN ('[]'::jsonb,'{{}}'::jsonb,'null'::jsonb)"
            if bind.execute(sa.text(f'SELECT EXISTS(SELECT 1 FROM public."{table}" WHERE {predicate})')).scalar_one():
                raise RuntimeError(f"SCHEMA_RETIREMENT_BLOCKED: {table}.{name} contains historical values")
    # Drop the incoming FK column before its target table, without CASCADE.
    for table, names in present.items():
        for name in names:
            op.drop_column(table, name)
    for name in RETIRED_TABLES:
        if name in tables:
            op.drop_table(name)


def downgrade():
    # Restore the fields required by the 0051 application and the objects owned
    # by older Alembic revisions. Externally-created abandoned tables/columns
    # are not recreated. An offline LangGraph installation can use official setup.
    op.create_table("organizations",
        sa.Column("id", UUID(), primary_key=True), sa.Column("name", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.add_column("users", sa.Column("org_id", UUID(), nullable=True))
    op.create_foreign_key("users_org_id_fkey", "users", "organizations", ["org_id"], ["id"])
    op.add_column("learner_memory_policies", sa.Column("blocked_fingerprints", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")))
    op.execute("GRANT SELECT,INSERT,UPDATE,DELETE ON organizations TO edu_app")
