#!/usr/bin/env python3
"""Re-encode all active PG child chunks and active learner memories to a new embedding model.

Never mutates or drops the source Milvus collection, and never mixes vectors from
two different embedding models inside the same collection.

Workflow:
1. Build a brand-new versioned Milvus BM25+Dense collection (`--target-collection`)
   from PostgreSQL authoritative published child chunks using `embed_documents`
   (raw document text without query instruction prefixes).
2. Verify 1:1 point count, IDs, tenant/kb/doc scopes, float32 finite vectors,
   and run both Dense (with `embed_queries` instruction prefix) and native BM25
   smoke queries.
3. Re-encode active `LearnerInsight` rows in PostgreSQL so semantic memory recall
   uses the exact same embedding namespace without stale-model vector mixing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
import uuid
from pathlib import Path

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
from eduagents_core.vectorstore.base import VectorPoint
from eduagents_core.vectorstore.milvus_store import TEXT_MAX_BYTES, MilvusStore
from sqlalchemy import select, update

_ADMIN_ANCHOR = "00000000-0000-0000-0000-000000000000"


async def _load_active_chunks() -> list[dict]:
    async with tenant_session(_ADMIN_ANCHOR, is_admin=True) as session:
        kb_rows = (
            await session.execute(
                select(KnowledgeBase.id, KnowledgeBase.tenant_id).order_by(KnowledgeBase.id)
            )
        ).all()
    items: list[dict] = []
    for kb_id, tenant_uuid in kb_rows:
        tid = str(tenant_uuid)
        async with tenant_session(tid) as session:
            stmt = (
                select(Chunk, Document.published_version)
                .join(Document, Document.id == Chunk.doc_id)
                .where(
                    Document.kb_id == kb_id,
                    Document.tenant_id == tenant_uuid,
                    Chunk.tenant_id == tenant_uuid,
                    Chunk.parent_id.isnot(None),
                    Chunk.embedding_status == "done",
                )
                .order_by(Chunk.doc_id, Chunk.id)
            )
            for chunk, pub_version in (await session.execute(stmt)).all():
                search_text = f"{chunk.heading_path}\n{chunk.text}"
                if len(search_text.encode("utf-8")) > TEXT_MAX_BYTES:
                    raise ValueError(
                        f"Chunk {chunk.id} exceeds Milvus {TEXT_MAX_BYTES} UTF-8 byte limit"
                    )
                prefix_part = f"{chunk.context_prefix}\n" if chunk.context_prefix else ""
                emb_text = f"{prefix_part}{chunk.heading_path}\n{chunk.text}"
                items.append(
                    {
                        "id": str(chunk.id),
                        "tenant_id": tid,
                        "kb_id": str(kb_id),
                        "doc_id": str(chunk.doc_id),
                        "embedding_text": emb_text,
                        "payload": {
                            "tenant_id": tid,
                            "kb_id": str(kb_id),
                            "doc_id": str(chunk.doc_id),
                            "text": chunk.text,
                            "parent_id": str(chunk.parent_id),
                            "heading_path": chunk.heading_path,
                            "page_start": chunk.page_start,
                            "page_end": chunk.page_end,
                            "is_table": chunk.text.lstrip().startswith("|"),
                            "context_prefix": chunk.context_prefix,
                            "kc_ids": [str(k) for k in (chunk.kc_ids or [])],
                            "document_version": int(chunk.document_version or pub_version or 1),
                        },
                    }
                )
    return items


async def reencode(args: argparse.Namespace) -> dict:
    base_settings = get_settings()
    settings = base_settings.model_copy(
        update={
            "vector_store_backend": "milvus",
            "milvus_uri": args.milvus_uri or base_settings.milvus_uri,
            "milvus_collection": args.target_collection,
            "milvus_answer_cache_collection": args.target_answer_cache
            or f"{args.target_collection}_answers",
            "embedding_mode": "ollama",
            "ollama_embedding_model": args.model,
            "embedding_model": args.model,
            "embedding_dim": args.dimension,
            **(
                {"ollama_embedding_base_url": args.ollama_url}
                if args.ollama_url
                else {}
            ),
        }
    )
    store = MilvusStore(settings)
    cache_store = MilvusStore(settings, answer_cache=True)
    try:
        if not args.resume and await store.collection_exists():
            raise ValueError(
                f"Target collection {args.target_collection!r} already exists; use a new versioned name or --resume"
            )
        chunks = await _load_active_chunks()
        embedder = create_embedder(settings)

        await store.ensure_ready()
        await cache_store.ensure_ready()

        existing_ids: set[str] = set()
        if args.resume:
            refs = await store.scan_point_refs()
            existing_ids = {ref.point_id for ref in refs}
            if args.verbose and existing_ids:
                print(f"[reencode] resuming: {len(existing_ids)} points already present", flush=True)
        pending_chunks = [c for c in chunks if c["id"] not in existing_ids]

        started = time.perf_counter()
        encoded = len(existing_ids)
        batch_size = max(1, min(args.batch_size, 64))
        for start in range(0, len(pending_chunks), batch_size):
            batch = pending_chunks[start : start + batch_size]
            texts = [item["embedding_text"] for item in batch]
            vectors = await embed_documents_compat(embedder, texts)
            if len(vectors) != len(batch):
                raise RuntimeError("Embedding batch count mismatch")
            points = []
            for item, vec in zip(batch, vectors, strict=True):
                if len(vec) != args.dimension or not all(math.isfinite(x) for x in vec):
                    raise RuntimeError(f"Invalid vector produced for chunk {item['id']}")
                points.append(
                    VectorPoint(
                        id=item["id"],
                        dense=[float(x) for x in vec],
                        payload=item["payload"],
                    )
                )
            await store.upsert(points)
            encoded += len(points)
            if args.verbose and (encoded % 256 == 0 or encoded == len(chunks)):
                elapsed = time.perf_counter() - started
                print(
                    f"[reencode] {encoded}/{len(chunks)} chunks ({elapsed:.1f}s, {encoded / max(elapsed, 1e-6):.1f} chunks/s)",
                    flush=True,
                )

        chunk_elapsed = time.perf_counter() - started

        # Smoke query using asymmetric query instruction encoding + native BM25
        smoke_passed = 0
        if chunks:
            sample = chunks[0]
            q_text = sample["payload"]["heading_path"] or sample["payload"]["text"][:60]
            [q_vec] = await embed_queries_compat(embedder, [q_text])
            d_hits = await store.search_dense(sample["tenant_id"], sample["kb_id"], q_vec, 5)
            s_hits = await store.search_sparse(sample["tenant_id"], sample["kb_id"], q_text, 5)
            if not d_hits or not s_hits:
                raise RuntimeError("Post-reencode smoke retrieval returned empty hits")
            smoke_passed = 1

        # Exact drift audit between PostgreSQL and the newly populated target collection
        drift_report = await reconcile_vectors(
            store, chunks[0]["tenant_id"] if chunks else "00000000-0000-0000-0000-000000000000"
        )
        if drift_report.status != "ok":
            raise RuntimeError(f"Vector drift detected on target collection: {drift_report.as_dict(include_all=True)}")

        # Re-encode active learner memories in PostgreSQL under the new namespace
        memory_service = await create_learner_memory(settings, embedder)
        memories_reencoded = 0
        if args.reencode_memories:
            async with tenant_session(_ADMIN_ANCHOR, is_admin=True) as session:
                user_rows = (
                    await session.execute(select(User.id).order_by(User.id))
                ).scalars().all()
            for uid in user_rows:
                tid = str(uid)
                async with tenant_session(tid) as session:
                    active_memories = (
                        await session.execute(
                            select(LearnerInsight.id, LearnerInsight.revision).where(
                                LearnerInsight.user_id == uid,
                                LearnerInsight.status == "active",
                            )
                        )
                    ).all()
                for mid, rev in active_memories:
                    async with tenant_session(tid) as session:
                        await session.execute(
                            update(LearnerInsight)
                            .where(LearnerInsight.id == uuid.UUID(str(mid)))
                            .values(
                                embedding_attempts=0,
                                embedding_status="pending",
                                embedding_error=None,
                            )
                        )
                    outcome = await memory_service.precompute_memory(tid, uid, mid, rev)
                    if outcome in {"ready", "cached"}:
                        memories_reencoded += 1

        receipt = {
            "model": args.model,
            "dimension": args.dimension,
            "query_instruction": settings.embedding_query_instruction,
            "target_collection": args.target_collection,
            "target_answer_cache_collection": cache_store._collection,
            "chunks_total": len(chunks),
            "chunks_encoded": encoded,
            "chunk_encode_seconds": round(chunk_elapsed, 3),
            "chunks_per_second": round(encoded / max(chunk_elapsed, 1e-6), 2),
            "smoke_passed": smoke_passed,
            "drift_status": drift_report.status,
            "memories_reencoded": memories_reencoded,
        }
        if args.receipt:
            out = Path(args.receipt)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        return receipt
    finally:
        store.close()
        cache_store.close()
        await dispose_engine()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-collection", required=True)
    parser.add_argument("--target-answer-cache", default="")
    parser.add_argument("--model", default="qwen3-embedding:0.6b")
    parser.add_argument("--dimension", type=int, default=1024)
    parser.add_argument("--milvus-uri", default="")
    parser.add_argument("--ollama-url", default="")
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--no-memories", dest="reencode_memories", action="store_false")
    parser.add_argument("--receipt", default="")
    parser.add_argument("--verbose", action="store_true")
    report = asyncio.run(reencode(parser.parse_args()))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
