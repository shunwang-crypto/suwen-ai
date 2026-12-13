"""Durable confirmation order and recoverable plan publication intents."""

from eduagents_api.models import Base

from alembic import op

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade():
    names = ("plan_publication_heads", "plan_publication_intents")
    Base.metadata.create_all(op.get_bind(), tables=[Base.metadata.tables[name] for name in names])
    # Existing published IDs remain tombstones after a later physical deletion.
    # Their original confirmation order is unknown; do not invent a generation.
    op.execute("""INSERT INTO plan_publication_intents
        (plan_id,tenant_id,user_id,generation,state_json,status)
        SELECT p.id,p.tenant_id,p.user_id,0,'{}'::jsonb,'published' FROM plans p JOIN users u ON u.id=p.user_id
        ON CONFLICT (plan_id) DO NOTHING""")
    # Old completed checkpoints need an explicit fresh confirmation before
    # automatic publication; updated_at cannot reconstruct original intent order.
    op.execute("""INSERT INTO plan_publication_intents
        (plan_id,tenant_id,user_id,generation,thread_id,state_json,status)
        SELECT split_part(thread_id,':',3)::uuid,tenant_id,user_id,0,thread_id,
            jsonb_build_object('goal',state->'goal','plan_mode',state->'plan_mode','kb_id',state->'kb_id',
                'budget_hours_per_day',state->'budget_hours_per_day','plan',state->'plan',
                'resources',state->'resources','goal_analysis',state->'goal_analysis','skill_gaps',state->'skill_gaps'),
            'needs_confirmation'
        FROM harness_sessions WHERE kind='plan' AND status='completed'
            AND state->>'plan_confirmed'='true'
            AND split_part(thread_id,':',2)=user_id::text
            AND split_part(thread_id,':',3) ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
        ON CONFLICT (plan_id) DO NOTHING""")
    predicate = "tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid"
    for name in names:
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant_isolation ON {name} USING ({predicate}) WITH CHECK ({predicate})")
        op.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON {name} TO edu_app")
    op.execute("""CREATE POLICY internal_publication_scan ON plan_publication_intents FOR SELECT
        USING (current_setting('app.internal_cleanup',true) = 'true')""")


def downgrade():
    # Stop the new API/worker first. Existing formal Plan rows stay intact;
    # older code loses the delayed-publication fence and automatic recovery.
    op.drop_table("plan_publication_intents")
    op.drop_table("plan_publication_heads")
