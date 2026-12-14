"""Paired retrieval evaluation on the fixed D2L course, using retained dense vectors.

--prepare copies an offline Qdrant course into two isolated Milvus collections.
The original sparse weights are preserved in the legacy IP baseline. Quality
runs share frozen query embeddings; a separate latency experiment calls the
real BGE-M3 embedder for every sequential/parallel retrieval. No LLM calls.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import platform
import time
from pathlib import Path

from eduagents_core.config import Settings
from eduagents_core.embedding.providers import create_embedder
from eduagents_core.embedding.sparse import Bm25SparseEncoder
from eduagents_core.retrieval.service import RetrievalService
from eduagents_core.vectorstore.base import SearchHit
from eduagents_core.vectorstore.milvus_store import MilvusStore

from scripts.migrate_milvus_bm25 import copy_frozen, create_legacy

from .metrics import ndcg_at_k, recall_at_k
from .qrels import load_qrels

GOLDEN = Path(__file__).parent / "golden_set/deep-learning-course.jsonl"


class LegacyStore(MilvusStore):
    """Evaluation-only adapter for the original IP index."""

    def _search(self, field, query, scope, limit):
        if field == "dense":
            return super()._search(field, query, scope, limit)
        vector = Bm25SparseEncoder().encode_query(query)
        if not vector:
            return []
        (hits,) = self._client.search(
            self._collection,
            data=[vector],
            anns_field="sparse",
            filter=scope,
            limit=limit,
            output_fields=["payload"],
            search_params={"metric_type": "IP", "params": {}},
            timeout=15,
        )
        return [SearchHit(str(h["id"]), h["distance"], h["entity"]["payload"]) for h in hits]


def percentile(values, q):
    values = sorted(values)
    if not values:
        return None
    position = (len(values) - 1) * q
    low, high = int(position), min(int(position) + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def prepare(args, receipt, settings):
    try:
        from qdrant_client import QdrantClient, models
    except ImportError as exc:
        raise RuntimeError("Offline Qdrant preparation requires core[legacy-vector]") from exc
    source = QdrantClient(args.qdrant_uri)
    target = MilvusStore(settings)
    client = target._client
    if any(client.has_collection(name) for name in (args.legacy_collection, args.collection)):
        raise ValueError("Preparation requires new isolated collection names")
    create_legacy(client, args.legacy_collection, settings.embedding_dim)
    flt = models.Filter(
        must=[
            models.FieldCondition(
                key="doc_id", match=models.MatchAny(any=[d["id"] for d in receipt["documents"]])
            )
        ]
    )
    offset, copied, tenant = None, 0, None
    try:
        while True:
            records, offset = source.scroll(
                args.qdrant_collection,
                scroll_filter=flt,
                limit=128,
                offset=offset,
                with_vectors=["dense", "sparse"],
                with_payload=True,
            )
            data = []
            for record in records:
                payload, vector = record.payload, record.vector
                if tenant is not None and tenant != payload["tenant_id"]:
                    raise ValueError("Course has more than one owner")
                tenant = payload["tenant_id"]
                sparse = vector["sparse"]
                data.append(
                    {
                        "id": str(record.id),
                        "dense": vector["dense"],
                        "sparse": dict(zip(sparse.indices, sparse.values, strict=True)) or None,
                        "payload": payload,
                        **{k: payload[k] for k in ("tenant_id", "kb_id", "doc_id")},
                    }
                )
            if data:
                client.upsert(args.legacy_collection, data=data, timeout=args.migration_rpc_timeout)
                copied += len(data)
            if offset is None:
                break
        report = copy_frozen(
            settings, args.legacy_collection, rpc_timeout=args.migration_rpc_timeout
        )
        if report["points"] != copied:
            raise RuntimeError("Prepared corpus counts differ")
        return {
            **report,
            "tenant_id": tenant,
            "source_sparse": "original Qdrant weights",
            "source_collection": args.qdrant_collection,
        }
    finally:
        source.close()


def rank_result(result, case, chapters):
    meta = (result.stages or {})["chunk_meta"]

    def relevant(cid):
        item = meta[cid]
        return (
            chapters.get(item["doc_id"]) == case["chapter"]
            and case["section"] in item["heading_path"]
        )

    ranks = {
        stage: next(
            (i for i, h in enumerate(result.stages[stage], 1) if relevant(h["chunk_id"])), None
        )
        for stage in ("dense", "sparse", "fused", "reranked")
    }
    ranks["final"] = next((i for i, c in enumerate(result.chunks, 1) if relevant(c.chunk_id)), None)
    return ranks


def summarize(rows, final_k):
    ranks = [r["ranks"]["final"] for r in rows if "ranks" in r]
    return {
        "cases": len(rows),
        "successful_cases": len(ranks),
        "hit_at_k": {
            str(k): sum(rank is not None and rank <= k for rank in ranks) / len(rows)
            for k in sorted({1, 3, 5, final_k})
            if k <= final_k
        },
        "mrr": sum(1 / rank for rank in ranks if rank) / len(rows),
        "mrr_cutoff": final_k,
        "stage_misses": {
            stage: (
                None
                if stage in ("dense", "sparse")
                and not any(stage in r.get("enabled_routes", []) for r in rows)
                else sum(r["ranks"].get(stage) is None for r in rows if "ranks" in r)
            )
            for stage in ("dense", "sparse", "fused", "final")
        },
        "p50_query_vector_cached_ms": percentile([r["wall_ms"] for r in rows], 0.5),
        "p95_query_vector_cached_ms": percentile([r["wall_ms"] for r in rows], 0.95),
        "errors": [r for r in rows if r.get("error") or r.get("route_errors")],
        "failures": [r for r in rows if r.get("ranks", {}).get("final") is None],
    }


async def run(args):
    receipt = json.loads(args.receipt.expanduser().read_text())
    source = GOLDEN.read_bytes()
    cases = [
        json.loads(line)
        for line in source.splitlines()
        if line.strip() and "chapter" in json.loads(line)
    ]
    if args.case_id:
        selected = set(args.case_id)
        if selected - {case["id"] for case in cases}:
            raise ValueError("Unknown chapter case ID")
        cases = [case for case in cases if case["id"] in selected]
    chapters = {d["id"]: d["pages"][0].split("/")[0] for d in receipt["documents"]}
    settings = Settings(
        _env_file=None,
        vector_store_backend="milvus",
        milvus_uri=args.uri,
        milvus_collection=args.collection,
        embedding_mode="ollama",
        ollama_embedding_base_url=args.embedding_uri,
        retrieval_enable_rerank=False,
        retrieval_local_evidence=False,
        retrieval_candidate_k=args.candidate_k,
        retrieval_final_k=args.final_k,
        retrieval_timeout_seconds=args.timeout,
    )
    if settings.milvus_collection != args.collection:
        settings = settings.model_copy(update={"milvus_collection": args.collection})
    report = {
        "status": "running",
        "source_revision": receipt["revision"],
        "golden_sha256": hashlib.sha256(source).hexdigest(),
        "num_questions": len(cases),
        "candidate_k": args.candidate_k,
        "final_k": args.final_k,
        "rrf_k": settings.rrf_k,
        "rerank": False,
        "local_evidence": False,
        "embedding_model": settings.embedding_model,
        "query_vector_cached_quality_latency": True,
        "hardware": {"client": platform.platform(), "processor": platform.processor()},
        "profiles": {},
        "latency": {},
        "recall_at_k": None,
        "relevance": "chapter + section labels; complete relevant chunk IDs are unavailable, so Recall@K is not computed",
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)

    def save():
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")

    store, legacy = (
        MilvusStore(settings),
        LegacyStore(settings.model_copy(update={"milvus_collection": args.legacy_collection})),
    )
    try:
        if args.prepare:
            report["preparation"] = await asyncio.to_thread(prepare, args, receipt, settings)
        await store.ensure_ready()
        judgments, metadata = load_qrels(args.qrels) if args.qrels else ({}, {})
        judgments = {qid: labels for qid, labels in judgments.items() if qid in {c["id"] for c in cases}}
        if judgments:
            report["relevance"] = "Chapter/section Hit@K is a proxy. Independent qrels metrics are relative to all labeled positives; partial judgments are not complete corpus Recall."
            report["qrels"] = {"sha256": hashlib.sha256(args.qrels.read_bytes()).hexdigest(),
                "cases": len(judgments), "metadata": metadata,
                "scope": "Recall/nDCG relative to all labeled relevant chunks; complete=false is not full-corpus recall"}
            ids = {cid for labels in judgments.values() for cid in labels}
            actual = {str(r["id"]): r["payload"] for r in store._client.get(args.collection, ids=list(ids), output_fields=["payload"])}
            for qid in judgments:
                if metadata[qid].get("source_revision", receipt["revision"]) != receipt["revision"]:
                    raise ValueError("qrels source revision differs")
                for cid, evidence in metadata[qid].get("evidence", {}).items():
                    if cid not in actual or hashlib.sha256(actual[cid]["text"].encode()).hexdigest() != evidence["text_sha256"]:
                        raise ValueError("qrels chunk identity or content differs from the corpus")
        tenant = args.tenant_id or report.get("preparation", {}).get("tenant_id")
        if not tenant:
            raise ValueError("--tenant-id is required when using an existing prepared corpus")
        report["milvus_server_version"] = store._client.get_server_version()
        report["corpus_points"] = await store.count_by_kb(tenant, receipt["course_id"])
        # One real embedding per query is shared by all quality profiles.
        live = create_embedder(settings)
        vectors = {}
        for case in cases:
            vectors[case["q"]] = (await live.embed([case["q"]]))[0]
        report["query_embedding_calls"] = len(cases)
        report["document_embedding_calls"] = 0

        class FrozenEmbedder:
            async def embed(self, texts):
                return [vectors[text] for text in texts]

        profiles = (
            ("old-sparse", False, True, legacy),
            ("native-bm25", False, True, store),
            ("dense-only", True, False, store),
            ("dense-native-rrf", True, True, store),
        )
        services = {
            name: RetrievalService(
                settings.model_copy(
                    update={"retrieval_enable_dense": dense, "retrieval_enable_sparse": sparse}
                ),
                FrozenEmbedder(),
                None,
                backend,
                None,
            )
            for name, dense, sparse, backend in profiles
        }
        # Prewarm each retrieval profile using the same first query.
        for service in services.values():
            await service.retrieve(tenant, receipt["course_id"], cases[0]["q"])
        report["quality_warmup_queries_per_profile"] = 1
        for index, case in enumerate(cases):
            names = list(services)
            names = names[index % len(names) :] + names[: index % len(names)]
            for name in names:
                started = time.monotonic()
                profile = services[name]._settings
                row = {
                    "id": case["id"],
                    "query": case["q"],
                    "expected_section": case["section"],
                    "enabled_routes": [
                        route
                        for route, enabled in (
                            ("dense", profile.retrieval_enable_dense),
                            ("sparse", profile.retrieval_enable_sparse),
                        )
                        if enabled
                    ],
                }
                try:
                    result = await services[name].retrieve(
                        tenant, receipt["course_id"], case["q"], debug=True
                    )
                    row.update(
                        ranks=rank_result(result, case, chapters),
                        route_errors=result.errors,
                        timings_ms=result.timings_ms,
                        headings=[c.heading_path for c in result.chunks],
                        stages={**{stage: result.stages[stage] for stage in ("dense", "sparse", "fused", "reranked")},
                                "final": [{"chunk_id": c.chunk_id, "score": c.score} for c in result.chunks]},
                        actual_citations=None, final_answer=None, answer_stage="not_run",
                    )
                except Exception as exc:
                    row["error"] = f"{type(exc).__name__}: {exc}"
                row["wall_ms"] = (time.monotonic() - started) * 1000
                report["profiles"].setdefault(name, []).append(row)
                save()
        report["summary"] = {
            name: summarize(rows, args.final_k) for name, rows in report["profiles"].items()
        }
        if judgments:
            report["qrels_metrics"] = {}
            for name, rows in report["profiles"].items():
                report["qrels_metrics"][name] = {}
                for stage in ("dense", "sparse", "fused", "reranked", "final"):
                    enabled = stage in ("fused", "final") or stage in rows[0]["enabled_routes"]
                    rankings = {row["id"]: [h["chunk_id"] for h in row.get("stages", {}).get(stage, [])] for row in rows}
                    report["qrels_metrics"][name][stage] = {"executed": enabled,
                        "recall_at_k": {str(k): recall_at_k(rankings, judgments, k) for k in sorted({1,3,args.final_k,args.candidate_k})} if enabled else None,
                        "ndcg_at_k": {str(k): ndcg_at_k(rankings, judgments, k) for k in sorted({1,3,args.final_k,args.candidate_k})} if enabled else None}
        if args.skip_latency:
            report["latency_status"] = "not_run"
            report["status"] = "complete"
            return
        latency_services = {
            name: RetrievalService(
                settings.model_copy(update={"retrieval_parallel": parallel}),
                live,
                None,
                store,
                None,
            )
            for name, parallel in (("sequential", False), ("parallel", True))
        }
        # Warm the model and both RPC routes for every query before measuring.
        for case in cases:
            await latency_services["parallel"].retrieve(tenant, receipt["course_id"], case["q"])
        report["latency_conditions"] = {
            "warmup_queries": len(cases),
            "repetitions": args.repetitions,
            "request_concurrency": 1,
            "max_route_concurrency": settings.retrieval_max_concurrency,
            "real_embedding_each_request": True,
            "samples_per_mode": len(cases) * args.repetitions,
            "order": "alternate sequential/parallel first per case and repetition",
        }
        for repetition in range(args.repetitions):
            for index, case in enumerate(cases):
                names = (
                    ["sequential", "parallel"]
                    if (index + repetition) % 2 == 0
                    else ["parallel", "sequential"]
                )
                for name in names:
                    started = time.monotonic()
                    row = {"id": case["id"], "repetition": repetition}
                    try:
                        result = await latency_services[name].retrieve(
                            tenant, receipt["course_id"], case["q"]
                        )
                        row.update(timings_ms=result.timings_ms, route_errors=result.errors)
                    except Exception as exc:
                        row["error"] = f"{type(exc).__name__}: {exc}"
                    row["wall_ms"] = (time.monotonic() - started) * 1000
                    report["latency"].setdefault(name, []).append(row)
                    save()
        report["latency_summary"] = {
            name: {
                "samples": len(rows),
                "p50_ms": percentile([r["wall_ms"] for r in rows], 0.5),
                "p95_ms": percentile([r["wall_ms"] for r in rows], 0.95),
                "failed_or_degraded": sum(
                    bool(r.get("error") or r.get("route_errors")) for r in rows
                ),
            }
            for name, rows in report["latency"].items()
        }
        report["status"] = "complete"
    except BaseException:
        report["status"] = "interrupted"
        raise
    finally:
        save()
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--qrels", type=Path)
    parser.add_argument("--case-id", action="append")
    parser.add_argument("--skip-latency", action="store_true")
    parser.add_argument("--uri", default="http://127.0.0.1:19530")
    parser.add_argument("--embedding-uri", default="http://127.0.0.1:11435")
    parser.add_argument("--collection", required=True)
    parser.add_argument("--legacy-collection", required=True)
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--qdrant-uri", default="http://127.0.0.1:6334")
    parser.add_argument("--qdrant-collection", default="eduagents_chunks_ollama_bge_m3_v1")
    parser.add_argument("--tenant-id")
    parser.add_argument("--candidate-k", type=int, default=64)
    parser.add_argument("--final-k", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--migration-rpc-timeout", type=float, default=120)
    parser.add_argument("--repetitions", type=int, default=2)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args()))
