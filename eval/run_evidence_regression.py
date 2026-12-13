"""Controlled real-Milvus evidence lifecycle and complete-qrels regression.

The corpus has three child chunks with exhaustive relevance labels. Dense
embedding and answer verification are deterministic stubs: results verify
host evidence management and metrics, not live model answer quality.
"""

import argparse
import asyncio
import json
import time
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from eduagents_core.config import Settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.education.qa import QuestionAnswerTools
from eduagents_core.embedding.providers import StubEmbedder
from eduagents_core.gateway.base import ChatResult
from eduagents_core.harness.task import TaskRecord
from eduagents_core.retrieval.service import RetrievalService
from eduagents_core.vectorstore.base import VectorPoint
from eduagents_core.vectorstore.milvus_store import MilvusStore

from .metrics import ndcg_at_k, recall_at_k
from .qrels import load_qrels

CORPUS = Path(__file__).parent / "golden_set/evidence-regression-corpus.jsonl"
QRELS = Path(__file__).parent / "golden_set/evidence-regression-qrels.jsonl"


class Verifier:
    def __init__(self):
        self.results = []

    async def chat(self, request):
        result = ChatResult(
            text='{"supported":true,"unsupported_claims":[]}',
            model="deterministic-verifier",
            tier=request.tier.value,
            prompt_tokens=0,
            completion_tokens=0,
            cost_cny=0,
            latency_ms=0,
            mode="stub",
        )
        self.results.append(result)
        return result


async def run(uri):
    corpus = [json.loads(line) for line in CORPUS.read_text().splitlines()]
    qrels, metadata = load_qrels(QRELS)
    tenant, kb = (str(uuid5(NAMESPACE_URL, "evidence-test:" + value)) for value in ("tenant", "kb"))
    settings = Settings(
        _env_file=None,
        vector_store_backend="milvus",
        milvus_uri=uri,
        milvus_collection="eduagents_test_" + uuid4().hex,
        embedding_mode="stub",
        embedding_dim=32,
        retrieval_candidate_k=3,
        retrieval_final_k=2,
        retrieval_enable_rerank=False,
        retrieval_enable_dense=False,
        retrieval_max_evidence_chunks=1,
    )
    store, embedder = MilvusStore(settings), StubEmbedder(32)
    try:
        await store.ensure_ready()
        vectors = await embedder.embed([row["heading_path"] + "\n" + row["text"] for row in corpus])
        await store.upsert(
            [
                VectorPoint(
                    row["chunk_id"], vector, payload={**row, "tenant_id": tenant, "kb_id": kb}
                )
                for row, vector in zip(corpus, vectors, strict=True)
            ]
        )
        service = RetrievalService(settings, embedder, None, store, None)
        verifier = Verifier()
        record = TaskRecord(
            {
                "tenant_id": tenant,
                "user_id": tenant,
                "kb_id": kb,
                "query": metadata["gpu-timing"]["question"],
                "requested_route": "kb",
            },
            "running",
        )
        tools = QuestionAnswerTools(
            EducationDeps(settings, verifier, retrieval=service), record, lambda _: None
        )
        tools.prepare_turn()
        started = time.monotonic()
        first = await tools.search_kb({"queries": ["前端"]})
        old_id = first["sources"][0]["id"]
        second = await tools.search_kb({"queries": ["synchronize"]})
        active_id = second["sources"][0]["id"]
        assert active_id != old_id and len(record.state["evidences"]) == 1
        assert (await tools.read_material({"ids": [old_id]}))["sources"][0]["chunk_id"] == old_id
        submission = await tools.submit(
            {"answer": corpus[0]["text"] + " [来源 1]", "source_ids": [old_id]}
        )
        assert submission["accepted"] and record.state["source_ids"] == [old_id]
        rankings = {"gpu-timing": [old_id]}
        recall = recall_at_k(rankings, qrels, 2)
        assert recall == 0.5  # Both positive documents remain in the denominator.
        result = {
            "status": "passed",
            "milvus_version": store._client.get_server_version(),
            "corpus_documents": 3,
            "complete_qrels": True,
            "model_mode": "stub; not live answer quality",
            "active_capacity": 1,
            "registered_ids": list(record.state["_evidence_registry"]),
            "final_active_id": active_id,
            "actual_citations": record.state["source_ids"],
            "final_answer": record.state["answer"],
            "refused": record.state["refused"],
            "retrieval_trace": [
                event for event in record.state["trace"] if event["type"] == "retrieval"
            ],
            "qrels_recall_at_2_for_one_returned_positive": recall,
            "qrels_ndcg_at_2_for_one_returned_positive": ndcg_at_k(rankings, qrels, 2),
            "model_calls": len(verifier.results),
            "model_latency_ms": sum(r.latency_ms for r in verifier.results),
            "cost_cny": sum(r.cost_cny for r in verifier.results),
            "wall_ms": round((time.monotonic() - started) * 1000),
        }
        return result
    finally:
        if await store.collection_exists():
            await store.drop_collection()
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uri", default="http://127.0.0.1:19530")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(run(args.uri))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            {k: v for k, v in result.items() if k not in {"retrieval_trace", "final_answer"}}
        )
    )
