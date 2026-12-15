"""Real PostgreSQL + Milvus regression; model I/O is deliberately controlled."""

import argparse
import asyncio
import json
import os
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from eduagents_api.db import tenant_session
from eduagents_api.models import Chunk, Document, KnowledgeBase, User
from eduagents_core.config import get_settings
from eduagents_core.embedding.providers import StubEmbedder
from eduagents_core.vectorstore.base import VectorPoint
from eduagents_core.vectorstore.milvus_store import MilvusStore
from sqlalchemy import delete, update

from scripts import reencode_milvus_embeddings as migration
from scripts.delete_retired_milvus_vectors import delete_retired

from .conftest import requires_services

pytestmark = [requires_services, pytest.mark.skipif(not os.getenv("EDUAGENTS_TEST_MILVUS_URI"),
                                                   reason="real Milvus endpoint required")]


@pytest.fixture
async def corpus(monkeypatch, tmp_path):
    tenant, kb, doc, parent, child = [uuid.uuid4() for _ in range(5)]
    async with tenant_session(tenant) as session:
        session.add(User(id=tenant, email=f"migration-{tenant}@example.com", password_hash="unused"))
        session.add(KnowledgeBase(id=kb, tenant_id=tenant, name="migration test"))
        await session.flush()
        session.add(Document(id=doc, tenant_id=tenant, kb_id=kb, filename="source.txt",
                             content_hash="test", status="ready", version=1, published_version=1))
        await session.flush()
        session.add_all([Chunk(id=parent, tenant_id=tenant, doc_id=doc, text="parent", content_hash="p"),
                         Chunk(id=child, tenant_id=tenant, doc_id=doc, parent_id=parent,
                               text="机器学习 PyTorch", heading_path="教材", content_hash="c",
                               embedding_status="done", document_version=1)])
    settings = get_settings()
    model = StubEmbedder(8)
    monkeypatch.setattr(migration, "create_embedder", lambda settings: model)
    monkeypatch.setattr(migration, "model_identity", AsyncMock(return_value={
        "model": "qwen3-embedding:0.6b", "digest": "controlled-encoder", "dimension": 8}))
    args = argparse.Namespace(target_collection=f"eduagents_test_reencode_{uuid.uuid4().hex}",
        target_answer_cache="", model="qwen3-embedding:0.6b", dimension=8, milvus_uri="", ollama_url="",
        resume=False, journal=str(tmp_path / "journal.json"), receipt=str(tmp_path / "receipt.json"),
        batch_size=1, verbose=False, reencode_memories=False)
    try:
        yield SimpleNamespace(args=args, tenant=tenant, kb=kb, doc=doc, child=child,
                              model=model, settings=settings)
    finally:
        for cache in [False, True]:
            store = MilvusStore(settings.model_copy(update={"milvus_collection": args.target_collection,
                "milvus_answer_cache_collection": args.target_collection + "_answers", "embedding_dim": 8}),
                answer_cache=cache)
            if await store.collection_exists():
                await store.drop_collection()
            store.close()
        async with tenant_session(tenant) as session:
            await session.execute(delete(KnowledgeBase).where(KnowledgeBase.id == kb))
            await session.execute(delete(User).where(User.id == tenant))


async def test_real_copy_resume_integrity_bm25_and_scopes(corpus):
    first = await migration.reencode(corpus.args, freeze_check=lambda: None)
    assert first["chunks_total"] == 1 and first["status"] == "verified"
    profile = corpus.settings.model_copy(update={"milvus_collection": corpus.args.target_collection,
                                                 "embedding_dim": 8})
    store = MilvusStore(profile)
    assert (await store.search_sparse(str(corpus.tenant), str(corpus.kb), "PyTorch", 5))[0].id == str(corpus.child)
    assert not await store.search_sparse(str(uuid.uuid4()), str(corpus.kb), "PyTorch", 5)
    assert store._client.describe_index(store._collection, "sparse")["metric_type"] == "BM25"
    corpus.args.resume = True
    second = await migration.reencode(corpus.args, freeze_check=lambda: None)
    assert second["chunks_reused"] == 1 and second["chunks_encoded_this_run"] == 0
    # Same ID and valid shape must not hide a stale/different model vector.
    rows = store._client.query(store._collection, filter=f'id == "{corpus.child}"',
                               output_fields=["id", "tenant_id", "kb_id", "doc_id", "payload", "dense", "search_text"])
    rows[0]["dense"] = [1.] + [0.] * 7
    store._client.upsert(store._collection, rows)
    third = await migration.reencode(corpus.args, freeze_check=lambda: None)
    assert third["chunks_reused"] == 0 and third["chunks_encoded_this_run"] == 1
    store.close()


async def test_real_postgres_change_during_embedding_rejects_completion(corpus, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(texts):
        started.set()
        await release.wait()
        return await corpus.model.embed(texts)

    monkeypatch.setattr(migration, "create_embedder", lambda settings: SimpleNamespace(
        embed_documents=delayed, embed_queries=corpus.model.embed_queries))
    task = asyncio.create_task(migration.reencode(corpus.args, freeze_check=lambda: None))
    try:
        await asyncio.wait_for(started.wait(), 10)
        async with tenant_session(corpus.tenant) as session:
            await session.execute(update(Chunk).where(Chunk.id == corpus.child).values(text="changed during migration"))
        release.set()
        with pytest.raises(RuntimeError, match="PostgreSQL changed"):
            await task
        assert not os.path.exists(corpus.args.receipt)
        assert json.loads(open(corpus.args.journal).read())["state"] != "verified"
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_real_interrupted_copy_resumes_without_assuming_ids_are_valid(corpus, monkeypatch):
    started = asyncio.Event()

    async def blocked(texts):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(migration, "create_embedder", lambda settings: SimpleNamespace(embed_documents=blocked))
    task = asyncio.create_task(migration.reencode(corpus.args, freeze_check=lambda: None))
    await asyncio.wait_for(started.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    corpus.args.resume = True
    monkeypatch.setattr(migration, "create_embedder", lambda settings: corpus.model)
    receipt = await migration.reencode(corpus.args, freeze_check=lambda: None)
    assert receipt["status"] == "verified" and receipt["chunks_encoded_this_run"] == 1


async def test_real_retired_deletion_preserves_current_data_and_protects_alias(corpus):
    await migration.reencode(corpus.args, freeze_check=lambda: None)
    profile = corpus.settings.model_copy(update={"milvus_collection": corpus.args.target_collection,
        "milvus_answer_cache_collection": corpus.args.target_collection + "_answers", "embedding_dim": 8})
    current = MilvusStore(profile)
    old_name = corpus.args.target_collection + "_obsolete"
    old = MilvusStore(profile.model_copy(update={"milvus_collection": old_name}))
    alias = "eduagents_test_alias_" + uuid.uuid4().hex
    try:
        await old.ensure_ready()
        row = current._client.query(current._collection, output_fields=["id", "dense", "payload"], limit=1)[0]
        await old.upsert([VectorPoint(row["id"], row["dense"], payload=row["payload"])])
        current._client.create_alias(current._collection, alias)
        if current._client.has_collection(alias):
            with pytest.raises(ValueError, match="alias resolves"):
                await delete_retired(profile, [alias], profile.milvus_collection, freeze_check=lambda: None)
        with pytest.raises(ValueError, match="protected"):
            await delete_retired(profile, [profile.milvus_collection], profile.milvus_collection,
                                 freeze_check=lambda: None)
        receipt = await delete_retired(profile, [old_name], profile.milvus_collection,
                                       freeze_check=lambda: None)
        assert receipt["status"] == "verified"
        assert not current._client.has_collection(old_name)
        assert receipt["current_collections"][profile.milvus_collection]["points"] == 1
    finally:
        current._client.drop_alias(alias)
        if current._client.has_collection(old_name):
            current._client.drop_collection(old_name)
        current.close()
