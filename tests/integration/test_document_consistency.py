"""Real PG + native Milvus visibility, generation and delivery regression."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import xxhash
from eduagents_api.db import tenant_session
from eduagents_api.document_ingest import queued_ingestion
from eduagents_api.document_visibility import cache_sources_current, validate_vector_candidates
from eduagents_api.models import Chunk, Document, KnowledgeBase, OrgMember
from eduagents_core.config import get_settings
from eduagents_core.embedding.rerankers import StubReranker
from eduagents_core.retrieval.service import RetrievalService
from eduagents_core.storage import create_storage
from eduagents_core.vectorstore.base import VectorPoint
from eduagents_core.vectorstore.milvus_store import MilvusStore
from eduagents_worker import ingestion
from eduagents_worker.document_recovery import reconcile_document_ingestion
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .conftest import requires_services
from .test_org_kb import _register_login

pytestmark = requires_services
URI = os.getenv("EDUAGENTS_TEST_MILVUS_URI")
requires_milvus = pytest.mark.skipif(not URI, reason="requires a real Milvus endpoint")


class QueryEmbedder:
    def __init__(self):
        self.calls = 0

    async def embed(self, texts):
        self.calls += 1
        return [[1.0] + [0.0] * 7 for _ in texts]


class Queue:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.jobs = []

    async def enqueue_job(self, name, *args, **kwargs):
        if self.fail:
            raise ConnectionError("queue offline")
        self.jobs.append((name, args, kwargs))
        return SimpleNamespace(job_id=kwargs["_job_id"])


@pytest.fixture
async def store():
    settings = get_settings().model_copy(update={"milvus_uri": URI or "http://127.0.0.1:19530",
        "milvus_collection": f"document_consistency_{uuid.uuid4().hex}", "embedding_dim": 8,
        "retrieval_candidate_k": 4, "retrieval_final_k": 2, "retrieval_enable_rerank": False,
        "retrieval_enable_sparse": False, "retrieval_candidate_overfetch_factor": 4,
        "retrieval_validation_rounds": 2, "vector_store_backend": "milvus", "chunk_child_chars": 250,
        "chunk_parent_chars": 700, "chunk_overlap_chars": 25})
    vector = MilvusStore(settings)
    await vector.ensure_ready()
    try:
        yield settings, vector
    finally:
        if await vector.collection_exists():
            await vector.drop_collection()
        vector.close()


async def seed(tenant, *, text="needle legitimate source", version=1, published=1, count=2, kb_id=None):
    tid = uuid.UUID(tenant)
    async with tenant_session(tenant) as session:
        kb = KnowledgeBase(tenant_id=tid, name="原生检索课程") if kb_id is None else await session.get(KnowledgeBase, uuid.UUID(kb_id))
        session.add(kb)
        await session.flush()
        doc = Document(tenant_id=tid, kb_id=kb.id, filename="source.md", content_hash=uuid.uuid4().hex,
                       status="ready", version=version, published_version=published)
        session.add(doc)
        await session.flush()
        parent = Chunk(tenant_id=tid, doc_id=doc.id, text=text, heading_path="教材", content_hash="parent",
                       embedding_status="parent", document_version=version)
        session.add(parent)
        await session.flush()
        points = []
        for index in range(count):
            child = Chunk(tenant_id=tid, doc_id=doc.id, parent_id=parent.id, text=f"{text} {index}",
                          heading_path="教材", content_hash=str(index), embedding_status="done", document_version=version)
            session.add(child)
            await session.flush()
            points.append(VectorPoint(str(child.id), [0.9, 0.1] + [0.0] * 6, payload={
                "tenant_id": tenant, "kb_id": str(kb.id), "doc_id": str(doc.id), "parent_id": str(parent.id),
                "text": child.text, "heading_path": child.heading_path, "document_version": version}))
        return str(kb.id), str(doc.id), points


@requires_milvus
async def test_deleted_vectors_do_not_leak_and_bounded_refill_reuses_query_embedding(store):
    settings, vector = store
    tenant = str(uuid.uuid4())
    kb, live_doc, live = await seed(tenant)
    _, deleted_doc, dead = await seed(tenant, text="needle deleted source", count=8, kb_id=kb)
    for point in dead:
        point.dense = [1.0] + [0.0] * 7
    await vector.upsert([*dead, *live])
    async with tenant_session(tenant) as session:
        await session.execute(delete(Document).where(Document.id == uuid.UUID(deleted_doc)))
    raw = await vector.search_dense(tenant, kb, dead[0].dense, 4)
    assert raw and all(hit.payload["doc_id"] == deleted_doc for hit in raw)
    baseline = None
    baseline_latency = None
    if os.getenv("DOCUMENT_BASELINE") == "1":
        source = subprocess.check_output(["git", "show", "8ebaceb:packages/core/src/eduagents_core/retrieval/service.py"], text=True)
        namespace = {"__name__": "document_baseline"}
        exec(compile(source, "baseline/retrieval/service.py", "exec"), namespace)
        started = time.perf_counter()
        baseline = await namespace["RetrievalService"](settings, QueryEmbedder(), None, vector, StubReranker()).retrieve(tenant, kb, "needle")
        baseline_latency = (time.perf_counter() - started) * 1000
        assert baseline.chunks and all(chunk.doc_id == deleted_doc for chunk in baseline.chunks)
    embedder = QueryEmbedder()
    limits = []
    original = vector.search_dense

    async def measured(*args):
        limits.append(args[-1])
        return await original(*args)

    vector.search_dense = measured
    started = time.perf_counter()
    result = await RetrievalService(settings, embedder, None, vector, StubReranker(),
        candidate_validator=validate_vector_candidates).retrieve(tenant, kb, "needle", user_id=tenant, debug=True)
    latency = (time.perf_counter() - started) * 1000
    assert len(result.chunks) == 2 and all(chunk.doc_id == live_doc for chunk in result.chunks)
    assert limits == [4, 8, 16] and embedder.calls == 1
    primary_limits = list(limits)
    assert "deleted source" not in json.dumps(result.stages)
    for route in ((False, True), (True, True)):
        mode = settings.model_copy(update={"retrieval_enable_dense": route[0], "retrieval_enable_sparse": route[1]})
        hits = await RetrievalService(mode, QueryEmbedder(), None, vector, StubReranker(),
            candidate_validator=validate_vector_candidates).retrieve(tenant, kb, "needle", user_id=tenant)
        assert hits.chunks and all(chunk.doc_id == live_doc for chunk in hits.chunks)
    if destination := os.getenv("DOCUMENT_CONSISTENCY_CAPTURE"):
        Path(destination).write_text(json.dumps({"actual_postgresql": True, "actual_milvus": True,
            "baseline_commit": "8ebaceb", "baseline_deleted_results": len(baseline.chunks) if baseline else None,
            "final_deleted_results": 0, "valid_results": len(result.chunks), "dense_search_limits": primary_limits,
            "query_embedding_calls": embedder.calls, "live_model_calls": 0,
            "latency_ms": {"baseline": baseline_latency, "final": latency, "sample_count": 1},
            "measurement": {"concurrency": 1, "warmup": "one raw dense query", "embedding": "fixed query vector",
                "cpu": next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines() if line.startswith("model name")), "unknown"),
                "logical_cpus": len(os.sched_getaffinity(0)), "other_team_tests_may_share_host": True},
            "performance_claim": "single correctness sample; cannot establish P50/P95 or production performance"}, indent=2) + "\n")


@requires_milvus
async def test_published_version_and_user_course_filters_reject_staged_and_corrupt_points(store):
    _, vector = store
    tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
    kb, _, live = await seed(tenant)
    _, staged_doc, staged = await seed(tenant, version=2, published=1, kb_id=kb)
    foreign_kb, _, foreign = await seed(tenant)
    wrong = VectorPoint(foreign[0].id, foreign[0].dense, payload={**foreign[0].payload, "kb_id": kb})
    await vector.upsert([*live, *staged, wrong])
    hits = await vector.search_dense(tenant, kb, live[0].dense, 20)
    valid = await validate_vector_candidates(tenant, kb, hits, user_id=tenant)
    assert {hit.id for hit in valid} == {point.id for point in live}
    assert await validate_vector_candidates(tenant, kb, hits, user_id=other) == []
    assert foreign_kb != kb and staged_doc not in {hit.payload["doc_id"] for hit in valid}


@requires_milvus
async def test_partial_upsert_does_not_replace_old_publication_and_retired_cleanup_is_scoped(client, store, monkeypatch):
    settings, vector = store
    user, headers, _ = await _register_login(client, "doc-generation")
    kb = (await client.post("/api/kb", headers=headers, json={"name": "生成版本课程"})).json()["id"]
    body = "# Calculus\n\n" + "\n\n".join(f"## Chapter {index}\n\nneedle derivative definition " + "x squared " * 60 for index in range(3))
    response = await client.post(f"/api/kb/{kb}/documents", headers=headers,
        files={"file": ("generation.md", body.encode(), "text/markdown")})
    assert response.status_code == 201, response.text
    doc_id = response.json()["id"]
    monkeypatch.setattr(ingestion, "get_settings", lambda: settings)
    assert await ingestion.ingest_document({}, user, doc_id) == "ready"
    async with tenant_session(user) as session:
        old_ids = set(await session.scalars(select(Chunk.id).where(Chunk.doc_id == uuid.UUID(doc_id), Chunk.parent_id.isnot(None))))
    assert (await client.post(f"/api/kb/{kb}/documents/{doc_id}/reindex", headers=headers)).status_code == 202
    partial = []

    class Broken:
        async def ensure_ready(self):
            await vector.ensure_ready()

        async def upsert(self, points):
            assert len(points) > 1
            partial.extend(points[:1])
            await vector.upsert(points[:1])
            raise ConnectionError("partial vector write")

        async def delete_points(self, _ids):
            raise ConnectionError("cleanup offline")

    with monkeypatch.context() as fault:
        fault.setattr("eduagents_core.vectorstore.create_vector_store", lambda _settings: Broken())
        assert await ingestion.ingest_document({}, user, doc_id) == "failed"
    async with tenant_session(user) as session:
        doc = await session.get(Document, uuid.UUID(doc_id))
        assert doc.version == 2 and doc.published_version == 1 and doc.status == "failed"
        assert old_ids.issubset(set(await session.scalars(select(Chunk.id).where(Chunk.doc_id == doc.id))))
    assert partial and uuid.UUID(partial[0].id) not in old_ids
    raw = await vector.search_sparse(user, kb, "needle", 100)
    assert partial[0].id in {hit.id for hit in raw}
    valid = await validate_vector_candidates(user, kb, raw, user_id=user)
    assert valid and {uuid.UUID(hit.id) for hit in valid} <= old_ids
    assert (await client.post(f"/api/kb/{kb}/documents/{doc_id}/reindex", headers=headers)).status_code == 202
    assert await ingestion.ingest_document({}, user, doc_id) == "ready"
    async with tenant_session(user) as session:
        assert (await session.get(Document, uuid.UUID(doc_id))).published_version == 3
    await ingestion.cleanup_document_generation({"settings": settings}, user, kb, doc_id, 1)
    current = await vector.search_sparse(user, kb, "needle", 100)
    valid = await validate_vector_candidates(user, kb, current, user_id=user)
    assert valid and all(hit.payload["document_version"] == 3 for hit in valid)
    await ingestion.cleanup_vector_build({"settings": settings}, user, doc_id, 2, partial[0].payload["ingest_job_id"], [partial[0].id])
    assert partial[0].id not in {hit.id for hit in await vector.search_sparse(user, kb, "needle", 100)}


async def test_delivery_failure_is_durable_and_pg_reconciliation_recovers_without_watch(client, monkeypatch):
    user, headers, _ = await _register_login(client, "doc-delivery")
    kb = (await client.post("/api/kb", headers=headers, json={"name": "可靠投递"})).json()["id"]
    broken = Queue(fail=True)
    app = client._transport.app
    original = app.state.arq
    app.state.arq = broken
    try:
        response = await client.post(f"/api/kb/{kb}/documents", headers=headers,
            files={"file": ("ready.md", b"# Ready\nsource data", "text/markdown")})
    finally:
        app.state.arq = original
    assert response.status_code == 201, response.text
    identity = uuid.UUID(response.json()["id"])
    async with tenant_session(user) as session:
        doc = await session.get(Document, identity, with_for_update=True)
        meta = dict(doc.recognition_meta_json)
        assert doc.status == "pending" and meta["source_state"] == "ready" and meta["ingest_job_id"]
        meta["ingest_dispatch_after"] = 0
        doc.recognition_meta_json = meta
    queue = Queue()
    result = await reconcile_document_ingestion({"redis": queue})
    assert result["dispatched"] >= 1 and any(job[1][1] == str(identity) for job in queue.jobs)


async def test_source_write_and_claim_windows_recover_from_postgresql(client):
    user, _, _ = await _register_login(client, "doc-windows")
    tid = uuid.UUID(user)
    data = b"# Crash recovery\nsource data"
    async with tenant_session(user) as session:
        kb = KnowledgeBase(tenant_id=tid, name="恢复窗口")
        session.add(kb)
        await session.flush()
        doc = Document(tenant_id=tid, kb_id=kb.id, filename="window.md", content_hash=xxhash.xxh64_hexdigest(data), size_bytes=len(data), status="pending")
        session.add(doc)
        await session.flush()
        doc.recognition_meta_json = queued_ingestion(doc)
        identity, course = doc.id, kb.id
    # File write completed, but source-ready transaction and Redis delivery did not.
    await create_storage(get_settings()).save(f"{user}/{course}/{identity}/window.md", data)
    queue = Queue()
    result = await reconcile_document_ingestion({"redis": queue})
    assert result["source_recovered"] >= 1 and result["dispatched"] >= 1
    async with tenant_session(user) as session:
        doc = await session.get(Document, identity, with_for_update=True)
        meta = dict(doc.recognition_meta_json)
        old_job = meta["ingest_job_id"]
        meta.update(ingest_job_state="running", ingest_started_at=time.time() - 4000)
        meta.pop("ingest_heartbeat_at", None)
        doc.recognition_meta_json = meta
    # No ingest:watch exists: PG alone owns recovery.
    reclaimed = await reconcile_document_ingestion({"redis": queue})
    assert reclaimed["reclaimed"] >= 1
    async with tenant_session(user) as session:
        doc = await session.get(Document, identity)
        assert doc.recognition_meta_json["ingest_job_id"] != old_job
        assert doc.recognition_meta_json["ingest_job_state"] == "queued"
    assert await ingestion.ingest_document({}, user, str(identity), old_job) == "stale_job"


@pytest.mark.parametrize("renewal", ["worker_claim", "heartbeat"])
async def test_recovery_rechecks_a_claim_renewed_after_its_snapshot(monkeypatch, renewal):
    tenant = str(uuid.uuid4())
    _, doc_id, _ = await seed(tenant)
    identity = uuid.UUID(doc_id)
    settings = get_settings().model_copy(update={"ingest_claim_timeout_seconds": 60})
    async with tenant_session(tenant) as session:
        doc = await session.get(Document, identity, with_for_update=True)
        meta = queued_ingestion(doc, source_ready=True)
        job_id = meta["ingest_job_id"]
        meta["ingest_last_dispatched_at"] = time.time() - 3600
        if renewal == "heartbeat":
            meta.update(ingest_job_state="running", ingest_started_at=time.time() - 3600)
        doc.recognition_meta_json = meta
        doc.status = "embedding" if renewal == "heartbeat" else "pending"

    scanned, resume_recovery = asyncio.Event(), asyncio.Event()
    claimed, resume_worker = asyncio.Event(), asyncio.Event()
    original_get = AsyncSession.get
    original_status = ingestion._set_status_checked
    recovery_task = worker_task = None

    async def pause_recovery_get(session, entity, ident, **kwargs):
        if (asyncio.current_task() is recovery_task and entity is Document and ident == identity
                and kwargs.get("with_for_update")):
            # Recovery has calculated expiry from its unlocked snapshot, but
            # has not acquired the row lock that authorizes reclaim yet.
            scanned.set()
            await resume_recovery.wait()
        return await original_get(session, entity, ident, **kwargs)

    async def pause_claimed_worker(current_doc, current_tenant, status, *args, **kwargs):
        if current_doc == doc_id and status == "parsing":
            # The real worker's queued -> running claim has committed. Keep
            # parsing stopped so recovery can race only with that claim.
            claimed.set()
            await resume_worker.wait()
        return await original_status(current_doc, current_tenant, status, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "get", pause_recovery_get)
    monkeypatch.setattr(ingestion, "_set_status_checked", pause_claimed_worker)
    queue = Queue()
    recovery_task = asyncio.create_task(reconcile_document_ingestion({"redis": queue, "settings": settings}))
    try:
        await asyncio.wait_for(scanned.wait(), timeout=10)
        if renewal == "worker_claim":
            worker_task = asyncio.create_task(ingestion.ingest_document({}, tenant, doc_id, job_id))
            await asyncio.wait_for(claimed.wait(), timeout=10)
        else:
            # Use the heartbeat writer's row-lock protocol on real PG after
            # recovery has read the old heartbeat from its earlier snapshot.
            async with tenant_session(tenant) as session:
                doc = await session.get(Document, identity, with_for_update=True)
                meta = dict(doc.recognition_meta_json)
                meta["ingest_heartbeat_at"] = time.time()
                doc.recognition_meta_json = meta
        resume_recovery.set()
        await asyncio.wait_for(recovery_task, timeout=10)
        async with tenant_session(tenant) as session:
            doc = await session.get(Document, identity)
            assert doc.recognition_meta_json["ingest_job_id"] == job_id
            assert doc.recognition_meta_json["ingest_job_state"] == "running"
            assert "ingest_execution_retries" not in doc.recognition_meta_json
            assert "ingest_delivery_replays" not in doc.recognition_meta_json
        assert not any(job[1][1] == doc_id for job in queue.jobs)
    finally:
        resume_recovery.set()
        for task in (recovery_task, worker_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (recovery_task, worker_task) if task is not None),
                             return_exceptions=True)


async def test_recovery_does_not_fail_a_source_marked_ready_after_its_load_started():
    from eduagents_api.document_ingest import source_ready

    tenant = str(uuid.uuid4())
    _, doc_id, _ = await seed(tenant)
    identity = uuid.UUID(doc_id)
    async with tenant_session(tenant) as session:
        doc = await session.get(Document, identity, with_for_update=True)
        meta = queued_ingestion(doc)
        meta["ingest_requested_at"] = time.time() - 3600
        job_id = meta["ingest_job_id"]
        doc.recognition_meta_json, doc.status = meta, "pending"
    loading, fail_load = asyncio.Event(), asyncio.Event()

    class StaleSourceRead:
        async def load(self, _key):
            loading.set()
            await fail_load.wait()
            raise FileNotFoundError("source was absent when this read began")

    recovery = asyncio.create_task(reconcile_document_ingestion({"storage": StaleSourceRead(), "redis": Queue()}))
    try:
        await asyncio.wait_for(loading.wait(), timeout=10)
        assert await source_ready(tenant, doc_id, job_id)
        fail_load.set()
        await asyncio.wait_for(recovery, timeout=10)
        async with tenant_session(tenant) as session:
            doc = await session.get(Document, identity)
            assert doc.recognition_meta_json["source_state"] == "ready"
            assert doc.recognition_meta_json["ingest_job_id"] == job_id
            assert doc.status == "pending" and doc.error_msg is None
    finally:
        fail_load.set()
        if not recovery.done():
            recovery.cancel()
        await asyncio.gather(recovery, return_exceptions=True)


async def test_missing_source_is_explicit_failure_and_same_upload_can_repair_it(client):
    user, headers, _ = await _register_login(client, "doc-missing")
    tid = uuid.UUID(user)
    data = b"# Repair\nvalid source"
    async with tenant_session(user) as session:
        kb = KnowledgeBase(tenant_id=tid, name="原文件恢复")
        session.add(kb)
        await session.flush()
        doc = Document(tenant_id=tid, kb_id=kb.id, filename="repair.md", content_hash=xxhash.xxh64_hexdigest(data), size_bytes=len(data), status="pending")
        session.add(doc)
        await session.flush()
        meta = queued_ingestion(doc)
        meta["ingest_requested_at"] = time.time() - 4000
        doc.recognition_meta_json = meta
        identity, course = doc.id, kb.id
    result = await reconcile_document_ingestion({"redis": Queue()})
    assert result["failed"] >= 1
    async with tenant_session(user) as session:
        assert (await session.get(Document, identity)).status == "failed"
    response = await client.post(f"/api/kb/{course}/documents", headers=headers,
        files={"file": ("repair.md", data, "text/markdown")})
    assert response.status_code == 201 and response.json()["id"] == str(identity)
    assert response.json()["version"] == 2


async def test_cache_epoch_and_citation_sources_are_revalidated_before_serving(client):
    user, headers, _ = await _register_login(client, "doc-cache-epoch")
    course, identity, points = await seed(user)
    async with tenant_session(user) as session:
        version = (await session.get(KnowledgeBase, uuid.UUID(course))).kb_version
    citations = [{"chunk_id": points[0].id, "doc_id": identity}]
    assert await cache_sources_current(user, course, version, citations)
    assert (await client.delete(f"/api/kb/{course}/documents/{identity}", headers=headers)).status_code == 204
    # The same stale request version must fail, even before physical cleanup.
    assert not await cache_sources_current(user, course, version, citations)


async def _shared_document(client):
    _, admin_headers, _ = await _register_login(client, "citation-admin")
    user, headers, _ = await _register_login(client, "citation-member")
    response = await client.post("/api/orgs", headers=admin_headers, json={"name": "引用授权"})
    assert response.status_code == 201, response.text
    org = response.json()
    response = await client.post("/api/orgs/join", headers=headers, json={"invite_code": org["invite_code"]})
    assert response.status_code == 200, response.text
    response = await client.post(f"/api/orgs/{org['id']}/kb", headers=admin_headers, json={"name": "共享引用"})
    assert response.status_code == 201, response.text
    course, doc_id, points = await seed(org["id"], kb_id=response.json()["id"])
    return user, headers, org["id"], course, doc_id, points


async def test_citation_reads_recheck_membership_with_a_stale_cached_scope(client):
    user, headers, org_id, course, doc_id, points = await _shared_document(client)
    paths = [f"/api/kb/{course}/documents/{doc_id}/chunks",
             f"/api/kb/{course}/chunks/{points[0].id}/context"]
    for path in paths:
        assert (await client.get(path, headers=headers)).status_code == 200
    async with tenant_session(user) as session:
        await session.execute(delete(OrgMember).where(OrgMember.user_id == uuid.UUID(user),
                                                      OrgMember.org_id == uuid.UUID(org_id)))
    # Model an already admitted request or a lost cache invalidation: the RLS
    # read scope still lists the org, while PG has revoked its current grant.
    await client._transport.app.state.redis.setex(f"orgs:{user}", 60, json.dumps([[org_id, "member"]]))
    responses = [await client.get(path, headers=headers) for path in paths]
    assert [response.status_code for response in responses] == [404, 404]


@pytest.mark.parametrize("drift", ["parent_document", "parent_version", "siblings"])
async def test_citation_context_excludes_unrelated_or_staged_parent_and_siblings(client, drift):
    user, headers, _ = await _register_login(client, "citation-drift")
    course, doc_id, points = await seed(user, count=1)
    _, foreign_doc, foreign = await seed(user, text="secret unrelated course", count=1)
    async with tenant_session(user) as session:
        target = await session.get(Chunk, uuid.UUID(points[0].id))
        other = await session.get(Chunk, uuid.UUID(foreign[0].id))
        if drift == "parent_document":
            target.parent_id = other.parent_id
        elif drift == "parent_version":
            staged = Chunk(tenant_id=uuid.UUID(user), doc_id=uuid.UUID(doc_id), document_version=2,
                           text="secret unpublished parent", heading_path="staged", content_hash="staged",
                           embedding_status="parent")
            session.add(staged)
            await session.flush()
            target.parent_id = staged.id
        else:
            other.parent_id = target.parent_id
            session.add(Chunk(tenant_id=uuid.UUID(user), doc_id=uuid.UUID(doc_id), document_version=2,
                              parent_id=target.parent_id, text="secret unpublished sibling", heading_path="staged",
                              content_hash="staged", embedding_status="done"))
    response = await client.get(f"/api/kb/{course}/chunks/{points[0].id}/context?window=5", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["doc_id"] == doc_id and foreign_doc != doc_id
    assert "secret" not in response.text
    if drift != "siblings":
        assert response.json()["parent_text"] is None


async def test_citation_reads_reject_chunk_tenant_drift_within_an_open_scope(client):
    user, headers, _, course, doc_id, points = await _shared_document(client)
    async with tenant_session(user) as session:
        corrupt = Chunk(tenant_id=uuid.UUID(user), doc_id=uuid.UUID(doc_id), document_version=1,
                        parent_id=uuid.UUID(points[0].payload["parent_id"]), text="secret wrong chunk tenant",
                        heading_path="corrupt", content_hash="corrupt", embedding_status="done")
        session.add(corrupt)
        await session.flush()
        corrupt_id = str(corrupt.id)
    preview = await client.get(f"/api/kb/{course}/documents/{doc_id}/chunks", headers=headers)
    context = await client.get(f"/api/kb/{course}/chunks/{corrupt_id}/context", headers=headers)
    assert preview.status_code == 200, preview.text
    assert corrupt_id not in {chunk["id"] for chunk in preview.json()}
    assert context.status_code == 404, context.text


async def test_citation_reads_keep_the_old_generation_until_the_new_one_is_published(client):
    user, headers, _ = await _register_login(client, "citation-publication")
    course, doc_id, old = await seed(user, count=1)
    async with tenant_session(user) as session:
        doc = await session.get(Document, uuid.UUID(doc_id), with_for_update=True)
        doc.version, doc.status = 2, "embedding"
        parent = Chunk(tenant_id=uuid.UUID(user), doc_id=doc.id, document_version=2,
                       text="new parent source", heading_path="new", content_hash="new-parent",
                       embedding_status="parent")
        session.add(parent)
        await session.flush()
        child = Chunk(tenant_id=uuid.UUID(user), doc_id=doc.id, document_version=2, parent_id=parent.id,
                      text="new child source", heading_path="new", content_hash="new-child", embedding_status="done")
        session.add(child)
        await session.flush()
        new_id = str(child.id)
    for published, visible, hidden in ((1, old[0].id, new_id), (2, new_id, old[0].id)):
        async with tenant_session(user) as session:
            doc = await session.get(Document, uuid.UUID(doc_id), with_for_update=True)
            doc.published_version = published
        preview = await client.get(f"/api/kb/{course}/documents/{doc_id}/chunks", headers=headers)
        assert preview.status_code == 200, preview.text
        preview_ids = {chunk["id"] for chunk in preview.json()}
        assert visible in preview_ids and hidden not in preview_ids
        assert (await client.get(f"/api/kb/{course}/chunks/{visible}/context", headers=headers)).status_code == 200
        assert (await client.get(f"/api/kb/{course}/chunks/{hidden}/context", headers=headers)).status_code == 404


@requires_milvus
async def test_rollback_helper_preserves_published_vectors_and_answer_cache(store):
    from scripts.rollback_document_publication import remove_unpublished_vectors

    settings, vector = store
    tenant = str(uuid.uuid4())
    course, _, published = await seed(tenant)
    _, _, staged = await seed(tenant, version=2, published=1, kb_id=course)
    await vector.upsert([*published, *staged])
    cache = MilvusStore(settings, answer_cache=True)
    await cache.ensure_ready()
    await cache.upsert([VectorPoint(str(uuid.uuid4()), [1.0] + [0.0] * 7,
        payload={"tenant_id": tenant, "kb_id": course, "answer": "cached business answer"})])
    try:
        result = await remove_unpublished_vectors(settings)
        assert result["removed_unpublished"] == 2 and result["kept_published"] == 2
        assert result["model_calls"] == result["embedding_calls"] == 0
        assert {ref.point_id for ref in await vector.scan_point_refs()} == {point.id for point in published}
        assert await cache.count_by_kb(tenant, course) == 1
    finally:
        await cache.drop_collection()
