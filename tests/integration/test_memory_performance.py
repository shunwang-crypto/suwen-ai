"""Repeatable PostgreSQL/service timings with an explicitly synthetic embedder."""

import json
import os
import platform
import time
import uuid
from pathlib import Path

import pytest
from eduagents_api.db import tenant_session
from eduagents_api.learner_memory import LearnerMemoryService
from eduagents_api.models import LearnerInsight
from sqlalchemy import select, update

from .conftest import requires_services
from .test_insights_flow import _register_login

pytestmark = [requires_services, pytest.mark.skipif(not os.getenv("MEMORY_BENCHMARK_OUTPUT"), reason="explicit performance run")]


class EmbeddingFixture:
    def __init__(self):
        self.batches = []

    async def embed(self, texts):
        self.batches.append(len(texts))
        return [[1.0, 0.0] for _ in texts]


async def test_memory_cold_and_hot_queries(client):
    user, _ = await _register_login(client, "memory-perf")
    uid = uuid.UUID(user)
    async with tenant_session(user) as session:
        session.add_all(LearnerInsight(tenant_id=uid, user_id=uid, source="chat_reflection", kind="confused", text=f"第 {i} 个学习观察") for i in range(100))
    state = {"tenant_id": user, "user_id": user}
    cold, warm, calls = [], [], []
    for _ in range(5):
        async with tenant_session(user) as session:
            await session.execute(update(LearnerInsight).where(LearnerInsight.user_id == uid).values(embedding_key=None, embedding=None))
        embedder = EmbeddingFixture()
        service = LearnerMemoryService(embedder, semantic_enabled=True)
        started = time.perf_counter()
        result = await service.search(state, "学习观察", [], 4)
        cold.append((time.perf_counter() - started) * 1000)
        calls.append({"phase": "cold", "calls": len(embedder.batches), "texts": sum(embedder.batches)})
        for _ in range(6):
            before = len(embedder.batches)
            started = time.perf_counter()
            result = await service.search(state, "学习观察", [], 4)
            warm.append((time.perf_counter() - started) * 1000)
            calls.append({"phase": "warm", "calls": len(embedder.batches)-before, "texts": sum(embedder.batches[before:])})
        assert result["memories"]

    # Separate deferred work from query latency. The first repeated phase can
    # still contain bounded repairs; this phase starts with every vector stored.
    from eduagents_worker.memory_work import embed_learner_memory

    async with tenant_session(user) as session:
        ids = (await session.scalars(select(LearnerInsight.id).where(LearnerInsight.user_id == uid))).all()
    precompute_embedder = EmbeddingFixture()
    precompute_service = LearnerMemoryService(precompute_embedder, semantic_enabled=True)
    started = time.perf_counter()
    for memory_id in ids:
        await embed_learner_memory({"memory_embedding_service": precompute_service}, user, user, str(memory_id))
    background_ms = (time.perf_counter() - started) * 1000
    precomputed_warm = []
    fully_warm_embedder = EmbeddingFixture()
    fully_warm_service = LearnerMemoryService(fully_warm_embedder, semantic_enabled=True)
    for _ in range(30):
        before = len(fully_warm_embedder.batches)
        started = time.perf_counter()
        assert (await fully_warm_service.search(state, "学习观察", [], 4))["memories"]
        precomputed_warm.append((time.perf_counter() - started) * 1000)
        calls.append({"phase": "precomputed_warm", "calls": len(fully_warm_embedder.batches)-before,
                      "texts": sum(fully_warm_embedder.batches[before:])})

    def stats(values):
        ordered = sorted(values)
        return {"samples": len(values), "p50_ms": ordered[len(ordered)//2], "p95_ms": ordered[min(len(ordered)-1, int(len(ordered)*0.95))], "values_ms": values}

    report = {"synthetic_embedding": True, "live_model": False, "generation_calls": 0, "api_cost_cny": 0,
              "hardware": platform.platform(), "concurrency": 1, "memories": 100,
              "cold": stats(cold), "warm": stats(warm), "precomputed_warm": stats(precomputed_warm), "embedding_calls": calls,
              "background_precompute": {"calls": len(precompute_embedder.batches), "texts": sum(precompute_embedder.batches), "wall_ms": background_ms},
              "warmup": "no initial prewarm; six repeated queries after each cold query; additional 30 queries after all memory vectors are persisted",
              "limitations": "Measures real PostgreSQL/service overhead with zero-latency fixed vectors; not production model latency or semantic recall quality."}
    Path(os.environ["MEMORY_BENCHMARK_OUTPUT"]).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
