"""Memory heads, source receipts, scoped boundaries and durable ARQ progress."""

import sqlalchemy as sa
from eduagents_api.models import Base

from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None

TABLES = ("learner_memory_heads", "learner_memory_events", "learner_memory_boundaries", "learner_memory_cursors")
FIELDS = ("kb_id", "scope_key", "event_key", "embedding_status", "embedding_error", "embedding_attempts", "embedding_lease", "embedding_lease_until")


def upgrade():
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("learner_insights")}
    for name in FIELDS:
        if name not in existing:
            op.add_column("learner_insights", Base.metadata.tables["learner_insights"].c[name]._copy())
    Base.metadata.create_all(op.get_bind(), tables=[Base.metadata.tables[name] for name in TABLES])
    predicate = "tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid"
    for name in TABLES:
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_isolation ON {name} USING ({predicate}) WITH CHECK ({predicate})")
        op.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON {name} TO edu_app")
    # Only the existing worker cleanup identity may scan durable pending work.
    for name in ("learner_insights", "learner_memory_cursors", "learner_memory_heads"):
        op.execute(f"CREATE POLICY memory_worker_scan ON {name} FOR SELECT USING (current_setting('app.internal_cleanup',true)='true')")
    op.execute("""UPDATE learner_insights i SET kb_id=k.kb_id FROM knowledge_components k WHERE k.id=i.kc_id""")
    op.execute("""UPDATE learner_insights SET scope_key=CASE WHEN kc_id IS NULL THEN 'unlinked:'||id ELSE 'kc:'||kc_id END,
        event_key=source||'|'||COALESCE(source_message_id::text,'legacy:'||id)||'|'||COALESCE(kc_id::text,'unlinked'),
        embedding_status=CASE WHEN embedding IS NULL THEN 'pending' ELSE 'ready' END""")
    # Keep one row per source event, preferring corrected/latest records. Receipts
    # survive subsequent physical deletion and block only that source event.
    op.execute("""DELETE FROM learner_insights i USING learner_insights newer WHERE i.user_id=newer.user_id
        AND i.event_key=newer.event_key AND (i.user_corrected,i.observed_at,i.id)<(newer.user_corrected,newer.observed_at,newer.id)""")
    op.create_index("uq_memory_source_event", "learner_insights", ["user_id", "event_key"], unique=True, postgresql_where=sa.text("event_key IS NOT NULL"))
    op.execute("""INSERT INTO learner_memory_events(user_id,tenant_id,event_key,observed_at)
        SELECT user_id,tenant_id,event_key,COALESCE(observed_at,created_at) FROM learner_insights ON CONFLICT DO NOTHING""")
    op.execute("""INSERT INTO learner_memory_heads(user_id,tenant_id,scope_key,current_id,observed_at,event_key)
        SELECT DISTINCT ON (user_id,scope_key) user_id,tenant_id,scope_key,id,COALESCE(observed_at,created_at),event_key
        FROM learner_insights WHERE kind<>'preference_signal'
        ORDER BY user_id,scope_key,user_corrected DESC,COALESCE(observed_at,created_at) DESC,id DESC""")
    op.execute("""UPDATE learner_memory_heads h SET observation_id=q.id FROM
        (SELECT DISTINCT ON(user_id,scope_key) user_id,scope_key,id FROM learner_insights WHERE NOT user_corrected
        ORDER BY user_id,scope_key,COALESCE(observed_at,created_at) DESC,id DESC) q
        WHERE h.user_id=q.user_id AND h.scope_key=q.scope_key""")
    op.execute("""UPDATE learner_insights i SET status='obsolete' FROM learner_memory_heads h
        WHERE i.user_id=h.user_id AND i.scope_key=h.scope_key AND i.id<>h.current_id AND i.id IS DISTINCT FROM h.observation_id""")
    op.execute("UPDATE learner_memory_policies SET blocked_fingerprints='[]'::jsonb")
    op.create_index("ix_memory_embedding_work", "learner_insights", ["embedding_status", "embedding_attempts"])


def downgrade():
    # Stop API/ARQ before downgrade. Reopening a deleted head would violate the
    # lifecycle contract: preserve only current pointers as active for old code.
    op.execute("""UPDATE learner_insights i SET status='obsolete' WHERE scope_key IS NOT NULL AND kind<>'preference_signal'
        AND NOT EXISTS(SELECT 1 FROM learner_memory_heads h WHERE h.current_id=i.id)""")
    # The legacy extractor has no event receipts/scoped boundaries. A global
    # rollback cutoff prevents it re-importing erased quotes from old chats
    # after these tables are removed. New source messages remain eligible.
    op.execute("UPDATE learner_memory_policies SET extraction_after=now(),revision=revision+1,updated_at=now()")
    op.drop_index("ix_memory_embedding_work", "learner_insights")
    op.drop_index("uq_memory_source_event", "learner_insights")
    for name in ("learner_insights", "learner_memory_cursors", "learner_memory_heads"):
        op.execute(f"DROP POLICY memory_worker_scan ON {name}")
    for name in reversed(TABLES):
        op.drop_table(name)
    for name in reversed(FIELDS):
        op.drop_column("learner_insights", name)
