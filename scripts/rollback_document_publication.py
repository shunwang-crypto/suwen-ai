"""Clean nonpublished chunk vectors before downgrading document publication.

Stop API/ARQ writers, run this script, then downgrade Alembic to 0046 and
restore the prior code. The semantic answer-cache collection is untouched.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from datetime import UTC, datetime

from eduagents_core.config import get_settings
from eduagents_core.vectorstore.milvus_store import MilvusStore
from sqlalchemy import or_, select, update


async def remove_unpublished_vectors(settings):
    from eduagents_api.db import internal_cleanup_session, plain_session, tenant_session
    from eduagents_api.models import Chunk, Document, KnowledgeBase, PendingCleanup

    if settings.vector_store_backend != "milvus":
        raise ValueError("document rollback cleanup requires the configured Milvus chunk collection")
    async with internal_cleanup_session() as session:
        documents = (await session.execute(select(Document.id, Document.tenant_id, Document.kb_id, Document.published_version))).all()
    published = {}
    for identity, tenant, course, generation in documents:
        if generation < 1:
            continue
        async with tenant_session(tenant) as session:
            published.update({str(value): (str(tenant), str(course), str(identity)) for value in await session.scalars(select(Chunk.id).where(
                Chunk.doc_id == identity, Chunk.tenant_id == tenant, Chunk.document_version == generation,
                Chunk.parent_id.isnot(None), Chunk.embedding_status == "done"))})
    store = MilvusStore(settings)
    # Finish the full metadata scan before any delete; an incomplete scan fails.
    refs = await store.scan_point_refs(max_pages=10000)
    retired = [str(ref.point_id) for ref in refs if published.get(str(ref.point_id)) !=
               (str(ref.tenant_id), str(ref.kb_id), str(ref.doc_id))]
    for offset in range(0, len(retired), 128):
        await store.delete_points(retired[offset:offset + 128])
    invalidated = 0
    courses = {(str(tenant), str(course)) for _, tenant, course, _ in documents}
    courses.update((str(ref.tenant_id), str(ref.kb_id)) for ref in refs)
    for tenant, course in courses:
        try:
            owner, identity = uuid.UUID(tenant), uuid.UUID(course)
        except ValueError:
            continue
        async with tenant_session(owner) as session:
            invalidated += (await session.execute(update(KnowledgeBase).where(
                KnowledgeBase.id == identity, KnowledgeBase.tenant_id == owner)
                .values(kb_version=KnowledgeBase.kb_version + 1))).rowcount
    async with plain_session() as session:
        await session.execute(update(PendingCleanup).where(PendingCleanup.kind.in_(("vector_build", "doc_generation")),
            PendingCleanup.done.is_(False),
            or_(PendingCleanup.payload["backend"].astext.is_(None), PendingCleanup.payload["backend"].astext == "milvus"),
            or_(PendingCleanup.payload["collection"].astext.is_(None), PendingCleanup.payload["collection"].astext == settings.milvus_collection))
            .values(done=True, completed_at=datetime.now(UTC), locked_at=None,
            locked_by=None, next_attempt_at=None, progress_json={"phase": "completed", "rollback": "document_publication"}))
    return {"collection": settings.milvus_collection, "kept_published": len(refs) - len(retired),
            "removed_unpublished": len(retired), "cache_epochs_advanced": invalidated,
            "embedding_calls": 0, "model_calls": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--writers-frozen", action="store_true", help="Confirm API/ARQ writers were stopped")
    args = parser.parse_args()
    if not args.writers_frozen:
        parser.error("Stop API/ARQ writers first and pass --writers-frozen")
    print(json.dumps(asyncio.run(remove_unpublished_vectors(get_settings())), ensure_ascii=False))


if __name__ == "__main__":
    main()
