"""Separate document construction from retrieval publication and recovery scans."""

import uuid

import sqlalchemy as sa
from eduagents_api.models import Base
from eduagents_core.config import get_settings

from alembic import op

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    for table, name, default in (("documents", "published_version", "0"), ("chunks", "document_version", "1")):
        existing = {c["name"] for c in sa.inspect(bind).get_columns(table)}
        if name not in existing:
            op.add_column(table, sa.Column(name, sa.Integer(), nullable=False, server_default=default))
    op.execute("UPDATE chunks SET document_version=d.version FROM documents d WHERE chunks.doc_id=d.id")
    op.execute("UPDATE documents SET published_version=version WHERE status IN ('ready','partial_ready','enriched','enriching')")
    op.execute("UPDATE documents SET recognition_meta_json=COALESCE(recognition_meta_json,'{}'::jsonb)||jsonb_build_object('published_status',status) WHERE published_version>0")
    op.execute("CREATE INDEX IF NOT EXISTS ix_chunks_document_version ON chunks(doc_id,document_version)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_pending_vector_build ON pending_cleanup((payload->>'doc_id'),(payload->>'job_id')) WHERE kind='vector_build' AND NOT done")
    # Only internal worker scans set this transaction GUC; HTTP requests do not.
    op.execute("CREATE POLICY document_recovery_scan ON documents FOR SELECT USING (current_setting('app.internal_cleanup',true)='true')")
    # Capture legacy incomplete point IDs before the first new worker replaces
    # their rows. This does not call embedding or alter valid publications.
    settings = get_settings()
    query = sa.text("""SELECT d.id,d.tenant_id,d.version,c.id FROM documents d
        JOIN chunks c ON c.doc_id=d.id WHERE d.published_version=0 AND c.parent_id IS NOT NULL
        ORDER BY d.id,c.id""").execution_options(stream_results=True, yield_per=1000)
    cursor = bind.execute(query)
    current = None
    ids = []

    def record(key, point_ids):
        document, tenant, version = key
        op.bulk_insert(Base.metadata.tables["pending_cleanup"], [{"id": uuid.uuid4(), "kind": "vector_build",
            "payload": {"tenant_id": str(tenant), "doc_id": str(document), "version": version,
                "job_id": f"legacy:{document}:v{version}", "ids": point_ids,
                "backend": settings.vector_store_backend,
                "collection": settings.milvus_collection if settings.vector_store_backend == "milvus" else settings.qdrant_collection},
            "attempts": 0, "done": False}])

    try:
        while rows := cursor.fetchmany(1000):
            for document, tenant, version, identity in rows:
                key = (document, tenant, version)
                if current != key and ids:
                    record(current, ids)
                    ids = []
                current = key
                ids.append(str(identity))
                if len(ids) == 128:
                    record(current, ids)
                    ids = []
        if ids:
            record(current, ids)
    finally:
        cursor.close()
    op.execute("""UPDATE documents SET recognition_meta_json=COALESCE(recognition_meta_json,'{}'::jsonb)||
        jsonb_build_object('ingest_job_id','ingest:'||id::text||':'||'v'||version::text,
            'ingest_document_version',version,'ingest_job_state','queued','source_state','awaiting',
            'ingest_requested_at',extract(epoch from updated_at))
        WHERE status IN ('pending','parsing','recognizing','chunking','embedding')
            AND recognition_meta_json->>'ingest_job_id' IS NULL""")



def downgrade():
    # Old code has one generation only. Keep the published rows and remove
    # uncommitted builds before withdrawing the discriminator.
    pending = op.get_bind().execute(sa.text("SELECT count(*) FROM pending_cleanup WHERE kind IN ('vector_build','doc_generation') AND NOT done")).scalar()
    if pending:
        raise RuntimeError("Run scripts/rollback_document_publication.py with writers frozen before downgrade")
    op.execute("DELETE FROM chunks c USING documents d WHERE c.doc_id=d.id AND c.document_version<>d.published_version")
    op.execute("""UPDATE documents SET version=published_version,
        status=COALESCE(recognition_meta_json->>'published_status','ready'),error_msg=NULL,
        recognition_meta_json=recognition_meta_json-ARRAY['ingest_job_id','ingest_job_state','ingest_document_version',
        'ingest_started_at','ingest_heartbeat_at','ingest_requested_at','ingest_dispatch_after','ingest_delivery_error']
        WHERE published_version>0""")
    op.execute("DROP POLICY document_recovery_scan ON documents")
    op.execute("DROP INDEX IF EXISTS ix_chunks_document_version")
    op.execute("DROP INDEX IF EXISTS ix_pending_vector_build")
    op.drop_column("chunks", "document_version")
    op.drop_column("documents", "published_version")
