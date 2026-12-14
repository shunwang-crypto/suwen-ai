"""Classified privacy cleanup works with absent or partial historical SQL tables."""

import uuid

from eduagents_api.legacy_cleanup import LEGACY_CHECKPOINT_TABLES, cleanup_legacy_checkpoints
from eduagents_core.config import get_settings
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from .conftest import requires_services

pytestmark = requires_services


async def test_historical_cleanup_is_scoped_and_preserves_unknown_rows_and_metadata():
    settings = get_settings()
    assert make_url(settings.database_url).database.startswith("eduagents_test_")
    owner, other, session_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    engine = create_async_engine(settings.migration_database_url)
    try:
        # Roll back table creation and fixture rows too: never change the
        # schema seen by subsequent tests in the disposable database.
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                assert await cleanup_legacy_checkpoints(connection, owner) == {}
                await connection.execute(text("CREATE TABLE checkpoints(thread_id text)"))
                await connection.execute(text("CREATE TABLE checkpoint_migrations(v integer)"))
                await connection.execute(text("INSERT INTO checkpoint_migrations VALUES(42)"))
                rows = [f"qa:{owner}:{session_id}", f"qa:{owner}:{session_id}:turn", f"chat:{owner}:{session_id}", f"plan:{owner}:draft", f"chat:{other}:session", f"unknown:{owner}:keep"]
                for identity in rows:
                    await connection.execute(text("INSERT INTO checkpoints VALUES(:id)"), {"id": identity})
                assert await cleanup_legacy_checkpoints(connection, owner, session_id=session_id) == {"checkpoints": 3}
                assert await cleanup_legacy_checkpoints(connection, owner) == {"checkpoints": 1}
                assert (await connection.execute(text("SELECT thread_id FROM checkpoints ORDER BY thread_id"))).scalars().all() == sorted(rows[-2:])
                for table in LEGACY_CHECKPOINT_TABLES[:2]:
                    await connection.execute(text(f"CREATE TABLE {table}(thread_id text)"))
                    await connection.execute(text(f"INSERT INTO {table} VALUES(:id)"), {"id": f"quiz:{owner}:old"})
                assert await cleanup_legacy_checkpoints(connection, owner) == {"checkpoint_writes": 1, "checkpoint_blobs": 1, "checkpoints": 0}
                assert await connection.scalar(text("SELECT v FROM checkpoint_migrations")) == 42
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


async def test_real_milvus_diagnostic_counts_cache_only_in_tenant_purge():
    import os

    import pytest
    from eduagents_core.vectorstore.base import VectorPoint
    from eduagents_core.vectorstore.milvus_store import MilvusStore

    from scripts.diagnose_pending_cleanup import _scan_vector

    if not os.getenv("EDUAGENTS_TEST_MILVUS_URI"):
        pytest.skip("Explicit real Milvus URI required")
    settings = get_settings().model_copy(update={"embedding_dim": 4, "milvus_collection": f"eduagents_test_diagnostic_{uuid.uuid4().hex}", "milvus_answer_cache_collection": ""})
    owner, kb, doc = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    chunks, cache = MilvusStore(settings), MilvusStore(settings, answer_cache=True)
    try:
        await chunks.ensure_ready()
        await cache.ensure_ready()
        await chunks.upsert([VectorPoint(str(uuid.uuid4()), [1, 0, 0, 0], payload={"tenant_id": owner, "kb_id": kb, "doc_id": doc, "text": "中文 Java 教材"})])
        await cache.upsert([VectorPoint(str(uuid.uuid4()), [1, 0, 0, 0], payload={"tenant_id": owner, "kb_id": kb})])
        index = await _scan_vector(settings, page_size=10, max_pages=10, max_points=100)
        assert index.available and not index.error_code
        assert index.tenant_points[owner] == 2
        assert index.kb_points[(owner, kb)] == 1
        assert index.doc_points[(owner, kb, doc)] == 1
        assert index.scanned_points == 2
    finally:
        for store in (chunks, cache):
            if await store.collection_exists():
                await store.drop_collection()
        chunks.close()
