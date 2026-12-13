"""Real PostgreSQL/Milvus upgrade, streamed backfill and executable rollback."""

import os
import subprocess
import sys
import uuid

import pytest
from eduagents_api.db import dispose_engine, tenant_session
from eduagents_api.document_visibility import validate_vector_candidates
from eduagents_api.models import Chunk, Document, PendingCleanup
from eduagents_core.config import get_settings
from eduagents_core.vectorstore.base import VectorPoint
from eduagents_core.vectorstore.milvus_store import MilvusStore
from sqlalchemy import select, text

from scripts.rollback_document_publication import remove_unpublished_vectors

from .conftest import REPO_ROOT

pytestmark = pytest.mark.skipif(os.getenv("MIGRATION_TESTS") != "1" or not os.getenv("EDUAGENTS_TEST_MILVUS_URI"),
                             reason="requires explicit real PostgreSQL/Milvus migration run")


async def migrate(target):
    await dispose_engine()
    result = subprocess.run([sys.executable, "-m", "alembic", *target], cwd=REPO_ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


async def test_0047_streams_legacy_unpublished_ids_and_rolls_back_without_deleting_published_vectors(monkeypatch):
    settings = get_settings().model_copy(update={"milvus_collection": f"publication_migration_{uuid.uuid4().hex}",
        "embedding_dim": 8, "milvus_uri": os.environ["EDUAGENTS_TEST_MILVUS_URI"], "vector_store_backend": "milvus"})
    monkeypatch.setenv("MILVUS_COLLECTION", settings.milvus_collection)
    monkeypatch.setenv("VECTOR_STORE_BACKEND", "milvus")
    get_settings.cache_clear()
    vector = MilvusStore(settings)
    await vector.ensure_ready()
    owner, course, public_doc, staging_doc, public_parent, staged_parent, public_id = (uuid.uuid4() for _ in range(7))
    staged_ids = [uuid.uuid4() for _ in range(1001)]
    try:
        await migrate(["downgrade", "0046"])
        async with tenant_session(owner) as session:
            await session.execute(text("""INSERT INTO knowledge_bases(id,tenant_id,name,subject,kb_version,config_json,owner_type)
                VALUES(:id,:owner,'Legacy','general',1,'{}','user')"""), {"id": course, "owner": owner})
            for identity, version, status in ((public_doc, 3, "ready"), (staging_doc, 2, "pending")):
                await session.execute(text("""INSERT INTO documents(id,tenant_id,kb_id,filename,content_hash,size_bytes,status,
                    parse_backend,recognition_meta_json,version) VALUES(:id,:owner,:course,'legacy.md','legacy',1,:status,'','{}',:version)"""),
                    {"id": identity, "owner": owner, "course": course, "status": status, "version": version})
            rows = [{"id": public_parent, "doc": public_doc, "parent": None, "body": "published legacy source", "status": "parent"},
                    {"id": staged_parent, "doc": staging_doc, "parent": None, "body": "staged legacy source", "status": "parent"},
                    {"id": public_id, "doc": public_doc, "parent": public_parent, "body": "published legacy source", "status": "done"},
                    *[{"id": value, "doc": staging_doc, "parent": staged_parent, "body": "staged legacy source", "status": "pending"} for value in staged_ids]]
            await session.execute(text("""INSERT INTO chunks(id,tenant_id,doc_id,parent_id,text,heading_path,kc_ids,content_hash,embedding_status)
                VALUES(:id,:owner,:doc,:parent,:body,'Legacy','[]','hash',:status)"""), [{**row, "owner": owner} for row in rows])
        points = [VectorPoint(str(identity), [1.0] + [0.0] * 7, payload={"tenant_id": str(owner), "kb_id": str(course),
            "doc_id": str(doc), "parent_id": str(parent), "text": body, "heading_path": "Legacy", "document_version": version})
            for identity, doc, parent, body, version in ((public_id, public_doc, public_parent, "published legacy source", 3),
                (staged_ids[0], staging_doc, staged_parent, "staged legacy source", 2))]
        await vector.upsert(points)
        await migrate(["upgrade", "0047"])
        async with tenant_session(owner) as session:
            assert (await session.get(Document, public_doc)).published_version == 3
            staged = await session.get(Document, staging_doc)
            assert staged.published_version == 0 and staged.recognition_meta_json["ingest_job_state"] == "queued"
            assert (await session.get(Chunk, public_id)).document_version == 3
            records = (await session.scalars(select(PendingCleanup).where(PendingCleanup.kind == "vector_build"))).all()
            identities = [value for row in records for value in row.payload["ids"]]
            assert len(records) == 8 and len(identities) == 1001 and set(identities) == {str(value) for value in staged_ids}
            assert all(len(row.payload["ids"]) <= 128 for row in records)
        raw = await vector.search_sparse(str(owner), str(course), "legacy", 8)
        valid = await validate_vector_candidates(str(owner), str(course), raw, user_id=str(owner))
        assert [hit.id for hit in valid] == [str(public_id)]
        cleaned = await remove_unpublished_vectors(settings)
        assert cleaned["removed_unpublished"] == 1 and cleaned["kept_published"] == 1
        assert cleaned["model_calls"] == cleaned["embedding_calls"] == 0
        await migrate(["downgrade", "0046"])
        async with tenant_session(owner) as session:
            result = await session.execute(text("SELECT version,status FROM documents WHERE id=:id"), {"id": public_doc})
            assert result.one() == (3, "ready")
            assert await session.scalar(text("SELECT count(*) FROM chunks WHERE doc_id=:id"), {"id": staging_doc}) == 0
        assert {ref.point_id for ref in await vector.scan_point_refs()} == {str(public_id)}
    finally:
        await migrate(["upgrade", "head"])
        await vector.drop_collection()
        vector.close()
