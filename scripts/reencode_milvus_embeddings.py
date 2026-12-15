#!/usr/bin/env python3
"""Re-encode a frozen PostgreSQL corpus into a new, verified Milvus collection.

Writers must remain stopped through validation and configuration cutover.
A resumable journal contains only hashes, model identity and migration progress.
Existing points without matching journal entries are re-encoded, never trusted
because their IDs or dimensions happen to match.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import struct
import time
from pathlib import Path

import httpx
from eduagents_api.db import dispose_engine, tenant_session
from eduagents_api.learner_memory import create_learner_memory
from eduagents_api.models import Chunk, Document, KnowledgeBase, LearnerInsight, User
from eduagents_api.vector_reconcile import reconcile_vectors
from eduagents_core.config import get_settings
from eduagents_core.embedding.providers import (
    create_embedder,
    embed_documents_compat,
    embed_queries_compat,
)
from eduagents_core.vectorstore.base import VectorPoint, retrieval_text
from eduagents_core.vectorstore.milvus_store import TEXT_MAX_BYTES, MilvusStore
from sqlalchemy import select

_ADMIN_ANCHOR = "00000000-0000-0000-0000-000000000000"
_JOURNAL_VERSION = 2


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), default=str).encode()).hexdigest()


def vector_digest(vector, dimension):
    if len(vector) != dimension or not all(math.isfinite(float(x)) for x in vector):
        raise ValueError("Invalid migration dense vector")
    return hashlib.sha256(struct.pack(f"<{dimension}f", *vector)).hexdigest()


def save_journal(path, value):
    # No text or dense vectors are retained in this file.
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            os.chmod(temporary, 0o600)
            json.dump(value, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


async def model_identity(settings):
    """Resolve the actual installed model digest without downloading a model."""
    async with httpx.AsyncClient(base_url=settings.ollama_embedding_url,
                                 timeout=15, trust_env=False) as client:
        response = await client.get("/api/tags")
        response.raise_for_status()
        models = response.json().get("models", [])
        selected = next((m for m in models if m.get("name") == settings.embedding_model
                         or m.get("model") == settings.embedding_model), None)
        if not selected or not selected.get("digest"):
            raise ValueError("Install the requested embedding model before migration")
        return {"model": settings.embedding_model, "digest": selected["digest"],
                "dimension": settings.embedding_dim,
                "query_instruction": settings.embedding_query_instruction,
                "document_encoding": "context-prefix-heading-body-v1"}


async def _load_active_chunks():
    # Retained older generations are copied too, matching the existing physical
    # vector audit. Retrieval still authorizes only the published generation.
    async with tenant_session(_ADMIN_ANCHOR, is_admin=True) as session:
        kb_rows = (await session.execute(select(KnowledgeBase.id, KnowledgeBase.tenant_id,
                                                KnowledgeBase.kb_version)
                                         .order_by(KnowledgeBase.id))).all()
    items = []
    for kb_id, tenant_uuid, kb_version in kb_rows:
        async with tenant_session(str(tenant_uuid)) as session:
            statement = (select(Chunk, Document.version, Document.published_version,
                                Document.status, Document.recognition_meta_json)
                         .join(Document, Document.id == Chunk.doc_id)
                         .where(Document.kb_id == kb_id, Document.tenant_id == tenant_uuid,
                                Chunk.tenant_id == tenant_uuid, Chunk.parent_id.isnot(None),
                                Chunk.embedding_status == "done")
                         .order_by(Chunk.doc_id, Chunk.id))
            for chunk, version, published, status, recognition in (await session.execute(statement)).all():
                payload = {
                    "tenant_id": str(tenant_uuid), "kb_id": str(kb_id), "doc_id": str(chunk.doc_id),
                    "text": chunk.text, "parent_id": str(chunk.parent_id),
                    "heading_path": chunk.heading_path, "page_start": chunk.page_start,
                    "page_end": chunk.page_end,
                    "is_table": chunk.text.lstrip().startswith("|") or "<table" in chunk.text.lower(),
                    "context_prefix": chunk.context_prefix,
                    "kc_ids": [str(k) for k in (chunk.kc_ids or [])],
                    "document_version": chunk.document_version,
                    "ingest_job_id": (recognition or {}).get("ingest_job_id", ""),
                }
                if len(retrieval_text(payload).encode()) > TEXT_MAX_BYTES:
                    raise ValueError(f"Chunk {chunk.id} exceeds the Milvus UTF-8 field limit")
                text = "\n".join(filter(None, (chunk.context_prefix, chunk.heading_path, chunk.text)))
                items.append({"id": str(chunk.id), "tenant_id": str(tenant_uuid),
                              "kb_id": str(kb_id), "embedding_text": text, "payload": payload,
                              "source_state": [version, published, status, recognition, kb_version]})
    return items


def scan_rows(client, collection, dimension):
    result = {}
    iterator = client.query_iterator(collection, batch_size=128,
                                     output_fields=["id", "tenant_id", "kb_id", "doc_id", "payload", "dense"],
                                     timeout=120)
    try:
        for _ in range(10000):
            batch = iterator.next()
            if not batch:
                return result
            for row in batch:
                identity = row["id"]
                if identity in result:
                    raise ValueError("Duplicate ID in migration scan")
                if any(row.get(k) != row["payload"].get(k) for k in ("tenant_id", "kb_id", "doc_id")):
                    raise ValueError("Migration point has inconsistent permission metadata")
                result[identity] = {"payload_sha256": digest(row["payload"]),
                                    "vector_sha256": vector_digest(row["dense"], dimension)}
        raise RuntimeError("Migration scan limit exceeded")
    finally:
        iterator.close()


def point_payload(item, identity):
    return {**item["payload"], "_embedding_space": digest(identity),
            "_embedding_input_sha256": digest(item["embedding_text"])}


def entry_matches(item, identity, entry, actual):
    expected_payload = point_payload(item, identity)
    return bool(entry and actual and entry.get("input_sha256") == digest(item["embedding_text"])
                and entry.get("payload_sha256") == digest(expected_payload)
                and entry.get("payload_sha256") == actual["payload_sha256"]
                and entry.get("vector_sha256") == actual["vector_sha256"])


def freeze_from_args(args):
    # Reuse the migration's existing stopped-container/PID protocol.
    try:
        from scripts.migrate_milvus_bm25 import assert_frozen
    except ModuleNotFoundError:
        from migrate_milvus_bm25 import assert_frozen
    return lambda: assert_frozen(args.writer_container, args.writer_pid, args.offline_source)


async def reencode(args, *, freeze_check=None):
    check = freeze_check or freeze_from_args(args)
    await asyncio.to_thread(check)
    base = get_settings()
    targets = {base.milvus_collection, base.milvus_answer_cache_collection, base.milvus_retired_collection}
    if args.target_collection in targets or args.target_collection.endswith("_answers"):
        raise ValueError("Migration target must be a new chunk collection, never an active or retired collection")
    cache_name = args.target_answer_cache or args.target_collection + "_answers"
    if cache_name in targets or cache_name == args.target_collection:
        raise ValueError("Migration answer cache must be independent of current collections")
    journal_name = args.journal or (args.receipt + ".journal" if args.receipt else "")
    if not journal_name:
        raise ValueError("Provide --journal or --receipt for a resumable migration")
    journal_path = Path(journal_name)
    settings = base.model_copy(update={
        "vector_store_backend": "milvus", "milvus_uri": args.milvus_uri or base.milvus_uri,
        "milvus_collection": args.target_collection, "milvus_retired_collection": "",
        "milvus_answer_cache_collection": cache_name, "embedding_mode": "ollama",
        "ollama_embedding_model": args.model, "embedding_model": args.model,
        "embedding_dim": args.dimension,
        **({"ollama_embedding_base_url": args.ollama_url} if args.ollama_url else {}),
    })
    settings.validate_embedding_collection(args.target_collection)
    settings.validate_embedding_collection(cache_name)
    store, cache = MilvusStore(settings), MilvusStore(settings, answer_cache=True)
    try:
        exists = await store.collection_exists()
        if exists and not args.resume:
            raise ValueError("Target already exists; choose a new versioned name or use a trusted journal to resume")
        chunks = await _load_active_chunks()
        if not chunks:
            raise ValueError("No retained child vectors to migrate")
        identities = [c["id"] for c in chunks]
        if len(set(identities)) != len(identities):
            raise ValueError("Duplicate PostgreSQL chunk ID")
        before = digest(chunks)
        identity = await model_identity(settings)
        header = {"version": _JOURNAL_VERSION, "target": args.target_collection,
                  "answer_cache": cache_name, "model_identity": identity, "source_sha256": before}
        if args.resume:
            if not exists or not journal_path.is_file():
                raise ValueError("Resume requires the target collection and its trusted migration journal")
            journal = json.loads(journal_path.read_text())
            if any(journal.get(k) != value for k, value in header.items()):
                raise ValueError("Source corpus or model space changed; resume is unsafe")
        else:
            if journal_path.exists():
                raise ValueError("Journal already exists; choose a fresh journal")
            journal = {**header, "state": "running", "points": {}}
            save_journal(journal_path, journal)
        await store.ensure_ready()
        await cache.ensure_ready()
        actual = await asyncio.to_thread(scan_rows, store._client, store._collection, args.dimension)
        if set(actual) - set(identities):
            raise ValueError("Target contains points absent from the frozen PostgreSQL corpus")
        entries = journal["points"]
        reused = {c["id"] for c in chunks
                  if entry_matches(c, identity, entries.get(c["id"]), actual.get(c["id"]))}
        pending = [c for c in chunks if c["id"] not in reused]
        embedder = create_embedder(settings)
        started = time.monotonic()
        encoded = 0
        size = max(1, min(args.batch_size, 64))
        for offset in range(0, len(pending), size):
            await asyncio.to_thread(check)
            batch = pending[offset:offset + size]
            vectors = await embed_documents_compat(embedder, [c["embedding_text"] for c in batch])
            if len(vectors) != len(batch):
                raise ValueError("Embedding batch count mismatch")
            points = []
            for item, vector in zip(batch, vectors, strict=True):
                payload = point_payload(item, identity)
                entry = {"input_sha256": digest(item["embedding_text"]), "payload_sha256": digest(payload),
                         "vector_sha256": vector_digest(vector, args.dimension)}
                points.append(VectorPoint(item["id"], [float(x) for x in vector], payload=payload))
                entries[item["id"]] = entry
            await store.upsert(points)
            encoded += len(points)
            save_journal(journal_path, journal)
            if args.verbose:
                print(f"[reencode] {len(reused) + encoded}/{len(chunks)} verified-input points", flush=True)
        await asyncio.to_thread(store._client.flush, store._collection, timeout=120)
        actual = await asyncio.to_thread(scan_rows, store._client, store._collection, args.dimension)
        expected = {c["id"]: {"payload_sha256": entries[c["id"]]["payload_sha256"],
                              "vector_sha256": entries[c["id"]]["vector_sha256"]} for c in chunks}
        if actual != expected:
            raise RuntimeError("Target vector or metadata verification failed")
        if digest(await _load_active_chunks()) != before:
            raise RuntimeError("PostgreSQL changed during migration; keep original configuration")
        if await model_identity(settings) != identity:
            raise RuntimeError("Installed embedding model changed during migration")
        await asyncio.to_thread(check)
        sample = chunks[0]
        query = sample["payload"]["heading_path"] or sample["payload"]["text"][:60]
        vector = (await embed_queries_compat(embedder, [query]))[0]
        if (not await store.search_dense(sample["tenant_id"], sample["kb_id"], vector, 5)
                or not await store.search_sparse(sample["tenant_id"], sample["kb_id"], query, 5)):
            raise RuntimeError("Post-migration retrieval smoke failed")
        audit = await reconcile_vectors(store, _ADMIN_ANCHOR)
        if audit.status != "ok":
            raise RuntimeError("Target vector audit failed; keep original configuration")
        memory_count = 0
        memory_results = {}
        if args.reencode_memories:
            memory = await create_learner_memory(settings, embedder)
            async with tenant_session(_ADMIN_ANCHOR, is_admin=True) as session:
                users = (await session.scalars(select(User.id).order_by(User.id))).all()
            for user_id in users:
                async with tenant_session(str(user_id)) as session:
                    rows = (await session.execute(select(LearnerInsight.id, LearnerInsight.revision)
                                                   .where(LearnerInsight.user_id == user_id,
                                                          LearnerInsight.status == "active"))).all()
                for memory_id, revision in rows:
                    await asyncio.to_thread(check)
                    outcome = await memory.precompute_memory(str(user_id), user_id, memory_id, revision)
                    memory_results[outcome] = memory_results.get(outcome, 0) + 1
                    if outcome in {"ready", "cached"}:
                        memory_count += 1
                    elif outcome not in {"inactive", "unavailable"}:
                        raise RuntimeError(f"Memory migration incomplete: {outcome}")
        # Memory work must not hide a corpus change after the vector audit.
        if digest(await _load_active_chunks()) != before:
            raise RuntimeError("PostgreSQL changed before migration completion")
        if await model_identity(settings) != identity:
            raise RuntimeError("Installed embedding model changed before migration completion")
        await asyncio.to_thread(check)
        receipt = {**header, "status": "verified", "chunks_total": len(chunks),
                   "chunks_encoded_this_run": encoded, "chunks_reused": len(reused),
                   "chunk_encode_seconds": round(time.monotonic() - started, 3),
                   "smoke_passed": 1, "drift_status": audit.status,
                   "memories_reencoded": memory_count, "memory_outcomes": memory_results,
                   "points_manifest_sha256": digest(expected)}
        journal["state"] = "verified"
        save_journal(journal_path, journal)
        if args.receipt:
            save_journal(Path(args.receipt), receipt)
        return receipt
    finally:
        store.close()
        cache.close()
        await dispose_engine()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-collection", required=True)
    parser.add_argument("--target-answer-cache", default="")
    parser.add_argument("--model", default="qwen3-embedding:0.6b")
    parser.add_argument("--dimension", type=int, default=1024)
    parser.add_argument("--milvus-uri", default="")
    parser.add_argument("--ollama-url", default="")
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--journal", default="")
    parser.add_argument("--writer-container", action="append", default=[])
    parser.add_argument("--writer-pid", action="append", type=int, default=[])
    parser.add_argument("--offline-source", action="store_true",
                        help="Only for an isolated immutable PostgreSQL copy, never live production")
    parser.add_argument("--no-memories", dest="reencode_memories", action="store_false")
    parser.add_argument("--receipt", default="")
    parser.add_argument("--verbose", action="store_true")
    print(json.dumps(asyncio.run(reencode(parser.parse_args())), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
