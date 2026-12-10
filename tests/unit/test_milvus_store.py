from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from eduagents_core.cache import AnswerCache
from eduagents_core.config import Settings
from eduagents_core.embedding.providers import StubEmbedder
from eduagents_core.vectorstore.base import VectorPoint
from eduagents_core.vectorstore.qdrant_store import QdrantStore

MILVUS_URI = os.getenv("EDUAGENTS_TEST_MILVUS_URI")
pytestmark = pytest.mark.skipif(not MILVUS_URI, reason="requires a Milvus test endpoint")


@pytest.fixture
async def milvus(tmp_path):
    from eduagents_core.vectorstore.milvus_store import MilvusStore

    settings = Settings(
        _env_file=None,
        vector_store_backend="milvus",
        milvus_uri=MILVUS_URI,
        milvus_token=os.getenv("EDUAGENTS_TEST_MILVUS_TOKEN", ""),
        milvus_collection=f"eduagents_test_{uuid4().hex}",
        qdrant_local_path=str(tmp_path / "qdrant"),
        embedding_dim=8,
    )
    store = MilvusStore(settings)
    yield settings, store
    for test_store in (store, MilvusStore(settings, answer_cache=True)):
        if await test_store.collection_exists():
            await test_store.drop_collection()
    store.close()


async def test_copy_existing_chunks_preserves_search_and_identity(milvus):
    from scripts.migrate_qdrant_to_milvus import copy_index

    settings, target = milvus
    source = QdrantStore(settings.model_copy(update={"vector_store_backend": "qdrant"}))
    dense = [1.0] + [0.0] * 7
    term = {4_000_000_000: 1.0}
    first = VectorPoint(
        str(uuid4()),
        dense,
        term,
        {
            "tenant_id": "a",
            "kb_id": "shared-id",
            "doc_id": "one",
            "text": "原文",
        },
    )
    second = VectorPoint(
        str(uuid4()),
        dense,
        {},
        {
            "tenant_id": "b",
            "kb_id": "shared-id",
            "doc_id": "two",
            "text": "另一租户",
        },
    )
    try:
        await source.ensure_ready()
        await source.upsert([first, second])
        assert await copy_index(source._client, settings.qdrant_collection, settings) == 2
        assert await source.count_by_kb("a", "shared-id") == 1
        with pytest.raises(ValueError, match="already exists"):
            await copy_index(source._client, settings.qdrant_collection, settings)

        assert [hit.id for hit in await target.search_sparse("a", "shared-id", term, 3)] == [
            first.id
        ]
        hits = await target.search_dense("b", "shared-id", dense, 3)
        assert [hit.id for hit in hits] == [second.id]
        assert hits[0].payload == second.payload
        assert await target.search_sparse("b", "shared-id", term, 3) == []
        assert {ref.point_id for ref in await target.scan_point_refs(page_size=1)} == {
            first.id,
            second.id,
        }

        await target.delete_by_doc("a", "one")
        assert await target.count_by_kb("a", "shared-id") == 0
        assert await target.count_by_kb("b", "shared-id") == 1
        await target.delete_by_tenant("b")
        assert await target.scan_point_refs() == []
    finally:
        source.close()


async def test_milvus_semantic_cache_filters_by_owner_and_version(milvus):
    settings, _ = milvus
    cache = AnswerCache(settings)
    embedder = StubEmbedder(settings.embedding_dim)
    now = datetime.now(UTC)
    await cache.put(
        "a", "kb", 1, "课程例题", embedder, answer="教材引用", at=now - timedelta(days=8)
    )
    hit = await cache.get("a", "kb", 1, "课程例题", embedder)
    assert hit is not None and hit.answer == "教材引用"
    assert await cache.get("a", "kb", 2, "课程例题", embedder) is None
    assert await cache.get("b", "kb", 1, "课程例题", embedder) is None
    assert await cache.cleanup_older_than(now - timedelta(days=7)) == 1
    assert await cache.get("a", "kb", 1, "课程例题", embedder) is None
