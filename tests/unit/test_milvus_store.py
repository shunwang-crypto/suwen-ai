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

        assert [hit.id for hit in await target.search_sparse("a", "shared-id", "原文", 3)] == [
            first.id
        ]
        hits = await target.search_dense("b", "shared-id", dense, 3)
        assert [hit.id for hit in hits] == [second.id]
        assert hits[0].payload == second.payload
        assert await target.search_sparse("b", "shared-id", "原文", 3) == []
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


def point(text, *, tenant="a", kb="kb", doc="doc", heading="教材", point_id=None, **meta):
    return VectorPoint(point_id or str(uuid4()), [1.0] + [0.0] * 7, payload={
        "tenant_id": tenant, "kb_id": kb, "doc_id": doc, "heading_path": heading,
        "text": text, "parent_id": str(uuid4()), "page_start": 3, "page_end": 4, **meta,
    })


async def test_native_function_index_and_jieba(milvus):
    from eduagents_core.vectorstore.milvus_store import BM25_ANALYZER
    from pymilvus import FunctionType

    _, store = milvus
    await store.ensure_ready()
    desc = store._client.describe_collection(store._collection)
    assert desc["functions"][0]["type"] == FunctionType.BM25
    assert desc["functions"][0]["input_field_names"] == ["search_text"]
    index = store._client.describe_index(store._collection, "sparse")
    assert (index["index_type"], index["metric_type"]) == ("SPARSE_INVERTED_INDEX", "BM25")
    tokens = store._client.run_analyzer("机器学习 Adam GPU PyTorch", analyzer_params=BM25_ANALYZER).tokens
    assert "学习" in tokens and "adam" in tokens and "gpu" in tokens and " " not in tokens
    row = store._row(point("原文", context_prefix="模型生成的前缀"))
    assert row["search_text"] == "教材\n原文" and "sparse" not in row
    await store.ensure_ready()  # Existing schema/index validation also runs.
    await store.probe(3)


async def test_chinese_english_mixed_terms_and_scopes(milvus):
    _, store = milvus
    await store.ensure_ready()
    samples = [point("反向传播使用链式法则", heading="自动微分"),
               point("GPU synchronization measures asynchronous computation", doc="english"),
               point("ResNet 残差网络支持 PyTorch Adam 梯度", tenant="b"),
               point("ResNet 残差网络支持 PyTorch Adam 梯度", kb="private")]
    await store.upsert(samples)
    for query in ("反向传播", "自动微分", "GPU synchronization"):
        assert await store.search_sparse("a", "kb", query, 8)
    assert await store.search_sparse("a", "kb", "ResNet", 8) == []
    assert {h.id for h in await store.search_sparse(["a", "b"], ["kb", "private"], "pytorch Adam", 8)} == {s.id for s in samples[2:]}
    assert await store.search_sparse([], "kb", "GPU", 8) == []
    assert await store.search_dense("a", [], samples[0].dense, 8) == []


async def test_actual_idf_and_collection_wide_statistics(milvus):
    _, store = milvus
    await store.ensure_ready()
    target = point("common raretoken", heading="")
    await store.upsert([target, *(point("common filler", heading="") for _ in range(19))])
    rare = (await store.search_sparse("a", "kb", "raretoken", 20))[0].score
    common = next(h.score for h in await store.search_sparse("a", "kb", "common", 20) if h.id == target.id)
    assert rare > common * 2
    # Filtering the other tenant does not create private tenant IDF: the
    # foreign rows change the corpus statistics while remaining inaccessible.
    await store.upsert([point("raretoken filler", tenant="b", heading="") for _ in range(40)])
    scoped = await store.search_sparse("a", "kb", "raretoken", 20)
    assert [h.id for h in scoped] == [target.id]
    assert scoped[0].score < rare


async def test_length_normalization_and_insert_delete_reingest(milvus):
    _, store = milvus
    await store.ensure_ready()
    short = point("needle filler", heading="", document_version=1)
    long = point("needle " + "filler " * 200, heading="")
    await store.upsert([long, short])
    hits = await store.search_sparse("a", "kb", "needle", 10)
    assert hits[0].id == short.id and hits[0].score > hits[1].score
    await store.delete_points([short.id])
    assert [h.id for h in await store.search_sparse("a", "kb", "needle", 10)] == [long.id]
    short.payload.update(text="replacement term", document_version=2)
    await store.upsert([short])
    assert [h.id for h in await store.search_sparse("a", "kb", "replacement", 10)] == [short.id]
    assert [h.id for h in await store.search_sparse("a", "kb", "needle", 10)] == [long.id]
    await store.delete_by_doc("a", "doc")
    assert await store.count_by_kb("a", "kb") == 0


async def test_utf8_limit_preserves_large_table_and_formula(milvus):
    _, store = milvus
    await store.ensure_ready()
    table = point("|中文|公式|\n" + "|梯度|$x^2$|\n" * 1500, is_table=True)
    await store.upsert([table])
    hit = (await store.search_sparse("a", "kb", "梯度", 1))[0]
    assert hit.payload == table.payload
    with pytest.raises(ValueError, match="Split the source chunk"):
        await store.upsert([point("中" * 22000)])


async def test_native_dense_only_bm25_only_rrf_and_cache_schema(milvus):
    from eduagents_core.retrieval.service import RetrievalService
    from eduagents_core.vectorstore.milvus_store import MilvusStore

    settings, store = milvus
    await store.ensure_ready()
    sample = point("原生 BM25 机器学习教材")
    await store.upsert([sample])
    for dense, sparse in ((True, False), (False, True), (True, True)):
        profile = settings.model_copy(update={"retrieval_enable_dense": dense, "retrieval_enable_sparse": sparse, "retrieval_enable_rerank": False})
        service = RetrievalService(profile, StubEmbedder(8), None, store, None)
        result = await service.retrieve("a", "kb", "机器学习", debug=True)
        assert result.chunks[0].chunk_id == sample.id
        assert bool(result.dense_hits) == dense and bool(result.sparse_hits) == sparse
        assert result.errors == {}
    cache = MilvusStore(settings, answer_cache=True)
    await cache.ensure_ready()
    description = cache._client.describe_collection(cache._collection)
    assert not description["functions"] and "sparse" not in {f["name"] for f in description["fields"]}


async def test_legacy_migration_and_current_data_rollback(milvus):
    import asyncio

    from eduagents_core.embedding.sparse import Bm25SparseEncoder
    from eduagents_core.vectorstore.milvus_store import MilvusStore

    from scripts.migrate_milvus_bm25 import copy_frozen, create_legacy, manifest

    settings, target = milvus
    source, rollback = target._collection + "_legacy", target._collection + "_rollback"
    client = target._client
    try:
        create_legacy(client, source, 8)
        sample = point("旧索引 rareterm", document_version=7)
        row = {k: v for k, v in target._row(sample).items() if k != "search_text"}
        row["sparse"] = Bm25SparseEncoder().encode_document(sample.payload["text"])
        client.upsert(source, [row])
        bad = MilvusStore(settings.model_copy(update={"milvus_collection": source}))
        with pytest.raises(ValueError, match="migrate"):
            await bad.ensure_ready()
        with pytest.raises(ValueError, match="migrate"):
            await bad.probe(3)
        report = await asyncio.to_thread(copy_frozen, settings, source)
        assert report["points"] == 1 and report["dense_embedding_calls"] == 0
        assert client.describe_index(source, "sparse")["metric_type"] == "IP"
        assert (await target.search_sparse("a", "kb", "rareterm", 10))[0].payload == sample.payload
        # Account for new/changed/deleted documents after cutover when rolling
        # back; never blindly point the old code at the stale original index.
        added = point("新增 rollbackterm", document_version=8)
        await target.upsert([added])
        await target.delete_points([sample.id])
        rollback_settings = settings.model_copy(update={"milvus_collection": rollback})
        rolled = await asyncio.to_thread(copy_frozen, rollback_settings, target._collection, rollback=True)
        assert rolled["points"] == 1 and manifest(client, rollback) == manifest(client, target._collection)
        assert client.describe_index(rollback, "sparse")["metric_type"] == "IP"
        with pytest.raises(ValueError, match="answer cache"):
            await asyncio.to_thread(copy_frozen, settings, source + "_answers")
    finally:
        for name in (source, rollback):
            if client.has_collection(name):
                client.drop_collection(name)


async def test_pinned_answer_cache_survives_chunk_collection_change(milvus):
    from eduagents_core.vectorstore.milvus_store import MilvusStore

    from scripts.migrate_milvus_bm25 import copy_answer_cache

    settings, _ = milvus
    original = AnswerCache(settings)
    embedder = StubEmbedder(8)
    await original.put("a", "kb", 3, "缓存问题", embedder, answer="缓存答案")
    changed = settings.model_copy(update={"milvus_collection": settings.milvus_collection + "_v2",
        "milvus_answer_cache_collection": settings.milvus_collection + "_answers"})
    retained = AnswerCache(changed)
    assert (await retained.get("a", "kb", 3, "缓存问题", embedder)).answer == "缓存答案"
    assert await retained.get("a", "kb", 4, "缓存问题", embedder) is None
    store = MilvusStore(changed, answer_cache=True)
    assert not store._client.describe_collection(store._collection)["functions"]
    copied_name = settings.milvus_collection + "_rollback_answers"
    try:
        report = copy_answer_cache(store._client, store._collection, copied_name, 8)
        assert report["points"] == 1 and report["metric"] == "COSINE"
        assert not store._client.describe_collection(copied_name)["functions"]
    finally:
        if store._client.has_collection(copied_name):
            store._client.drop_collection(copied_name)


async def test_canceled_rpc_retains_slot_until_thread_exits(milvus):
    import asyncio
    import threading

    _, store = milvus
    store._search_slots = asyncio.Semaphore(2)
    release, started = threading.Event(), threading.Event()
    mutex = threading.Lock()
    calls = 0

    def blocking(*args):
        nonlocal calls
        with mutex:
            calls += 1
            if calls == 2:
                started.set()
        release.wait(2)
        return []

    store._search = blocking
    first = [asyncio.create_task(store.search_sparse("a", "kb", "q", 1)) for _ in range(2)]
    try:
        assert await asyncio.to_thread(started.wait, 1)
        for task in first:
            task.cancel()
        await asyncio.gather(*first, return_exceptions=True)
        third = asyncio.create_task(store.search_sparse("a", "kb", "q", 1))
        await asyncio.sleep(.02)
        assert calls == 2
        release.set()
        await third
        assert calls == 3
    finally:
        release.set()


async def test_missing_vector_repair_uses_native_bm25(milvus):
    from scripts.repair_missing_vectors import RepairCandidate, estimate_plan, execute_plan

    settings, store = milvus
    candidate = RepairCandidate(chunk_id=str(uuid4()), tenant_id=str(uuid4()),
        kb_id=str(uuid4()), doc_id=str(uuid4()), text="修复机器学习 PyTorch 索引",
        heading_path="课程", context_prefix=None, parent_id=str(uuid4()),
        page_start=3, page_end=4, kc_ids=[])
    plan = estimate_plan([candidate], batch_size=1, price_per_million_tokens=1.0,
        missing_point_count=1, skipped_missing_text=0, truncated=False)
    assert await execute_plan(plan, settings, batch_size=1, concurrency=1, max_cost_cny=1) == 1
    hit = (await store.search_sparse(candidate.tenant_id, candidate.kb_id, "PyTorch", 1))[0]
    assert hit.id == candidate.chunk_id and hit.payload["parent_id"] == candidate.parent_id
    assert hit.payload["page_start"] == 3
