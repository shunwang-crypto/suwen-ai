"""RetrievalService 单元测试: 三协议 + VectorStore 全部用内存 fake。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from eduagents_core.config import Settings
from eduagents_core.retrieval.evidence import EvidenceSelection, _pick, select_evidence
from eduagents_core.retrieval.service import RetrievalService
from eduagents_core.vectorstore.base import SearchHit


class FakeEmbedder:
    dim = 4

    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]


class FakeSparseEncoder:
    def __init__(self) -> None:
        self.query_calls = 0

    def encode_document(self, text: str) -> dict[int, float]:
        return {1: 1.0}

    def encode_query(self, text: str) -> dict[int, float]:
        self.query_calls += 1
        return {1: 1.0, 2: 0.5}


class FakeStore:
    """内存 fake: 按预置顺序返回 SearchHit, 记录收到的 limit 与调用次数。"""

    def __init__(self, dense: list[SearchHit], sparse: list[SearchHit]) -> None:
        self.dense = dense
        self.sparse = sparse
        self.dense_limit: int | None = None
        self.sparse_limit: int | None = None
        self.sparse_calls = 0

    async def ensure_ready(self) -> None:
        pass

    async def upsert(self, points: list) -> None:
        pass

    async def delete_by_doc(self, tenant_id: str, doc_id: str) -> None:
        pass

    async def delete_by_kb(self, tenant_id: str, kb_id: str) -> None:
        pass

    async def search_dense(
        self, tenant_id: str, kb_id: str, vector: list[float], limit: int
    ) -> list[SearchHit]:
        self.dense_limit = limit
        return self.dense[:limit]

    async def search_sparse(
        self, tenant_id: str, kb_id: str, sparse: dict[int, float], limit: int
    ) -> list[SearchHit]:
        self.sparse_calls += 1
        self.sparse_limit = limit
        return self.sparse[:limit]


class FakeReranker:
    def __init__(self, scores_by_text: dict[str, float]) -> None:
        self.scores_by_text = scores_by_text
        self.calls = 0

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        self.calls += 1
        return [self.scores_by_text.get(doc, 0.0) for doc in documents]


def hit(chunk_id: str, score: float) -> SearchHit:
    return SearchHit(
        id=chunk_id,
        score=score,
        payload={
            "text": f"text-{chunk_id}",
            "heading_path": f"讲义 > 第一章 > {chunk_id}",
            "doc_id": "doc-1",
            "page_start": 3,
            "page_end": 4,
        },
    )


def make_settings(**overrides) -> Settings:
    base: dict = {
        "retrieval_candidate_k": 10,
        "retrieval_final_k": 3,
        "rrf_k": 60,
        "retrieval_enable_sparse": True,
        "retrieval_enable_rerank": True,
        "retrieval_confidence_threshold": 0.35,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


def make_service(settings: Settings, store: FakeStore, reranker: FakeReranker | None = None):
    reranker = reranker or FakeReranker({})
    sparse = FakeSparseEncoder()
    service = RetrievalService(settings, FakeEmbedder(), sparse, store, reranker)
    return service, sparse, reranker


async def test_quotation_is_attributed_to_its_actual_passage_and_must_be_verbatim():
    answer = {"index": 1, "quote": "真实依据出现在第二段。", "support": "direct"}
    passages = ["无关的第一段。", "在这里，真实依据出现在第二段。"]
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"message": {"content": json.dumps(answer)}}))
    async with httpx.AsyncClient(base_url="http://test", transport=transport) as client:
        assert await _pick(client, "local", "问题", passages) == (1, answer["quote"], "direct")
        answer["quote"] = "模型自行补上的句子。"
        assert await _pick(client, "local", "问题", passages) is None


async def test_malformed_later_batch_preserves_an_already_verified_quote(monkeypatch):
    responses = iter([json.dumps({"index": 4, "support": "direct", "quote": "原文给出了直接依据。"}), "{"])
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"message": {"content": next(responses)}}))
    original = httpx.AsyncClient
    monkeypatch.setattr("eduagents_core.retrieval.evidence.httpx.AsyncClient",
                        lambda **options: original(transport=transport, **options))
    chunks = [SimpleNamespace(heading_path="小节", text=f"其他段落 {i}") for i in range(12)]
    chunks[3].text = "原文给出了直接依据。"
    selected = await select_evidence(make_settings(ollama_chat_model="local"), "问题", chunks)
    assert selected.matches == [(3, "原文给出了直接依据。")]
    assert selected.model_calls == 2


async def test_evidence_counts_each_batch_and_the_comparison(monkeypatch):
    replies = iter([*(f"直接证据 {n}" for n in range(0, 32, 8)), "直接证据 0"])
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={
        "message": {"content": json.dumps({"index": 1, "support": "direct", "quote": next(replies)})},
    }))
    original = httpx.AsyncClient
    monkeypatch.setattr("eduagents_core.retrieval.evidence.httpx.AsyncClient",
                        lambda **options: original(transport=transport, **options))
    chunks = [SimpleNamespace(heading_path="小节", text=f"直接证据 {n}") for n in range(32)]
    selected = await select_evidence(make_settings(ollama_chat_model="local"), "问题", chunks)
    assert selected.model_calls == 5
    assert [index for index, _ in selected.matches] == [0, 8, 16, 24]


async def test_local_evidence_preserves_hybrid_leader_and_does_not_open_confidence_gate(monkeypatch):
    async def select(_settings, _query, chunks):
        return EvidenceSelection([(next(i for i, chunk in enumerate(chunks) if chunk.chunk_id == "C"), "text-C")], 1, 20)

    monkeypatch.setattr("eduagents_core.retrieval.service.select_evidence", select)
    settings = make_settings(ollama_chat_model="local", retrieval_local_evidence=True, retrieval_enable_rerank=False)
    dense = [hit(key, 1) for key in "ABDC"]
    store = FakeStore(dense, [hit(key, 1) for key in "BADC"])
    service, _, _ = make_service(settings, store)
    result = await service.retrieve("tenant", "kb", "问题", debug=True)
    ids = [c.chunk_id for c in result.chunks]
    assert ids == ["A", "C", "B"] and result.used_rerank and not result.confident
    assert result.chunks[1].payload["matched_quote"] == "text-C"
    assert (result.evidence_model_calls, result.evidence_wall_ms) == (1, 20)
    assert [r["chunk_id"] for r in result.stages["reranked"]] == ids
    store.sparse = dense
    result = await service.retrieve("tenant", "kb", "问题")
    assert not result.used_rerank and [c.chunk_id for c in result.chunks] == ["A", "B", "D"]
    assert result.evidence_model_calls == 0


async def test_sparse_off_uses_dense_order_only():
    store = FakeStore(
        dense=[hit("A", 0.9), hit("B", 0.8), hit("C", 0.7)],
        sparse=[hit("C", 5.0), hit("D", 4.0)],
    )
    settings = make_settings(retrieval_enable_sparse=False, retrieval_enable_rerank=False)
    service, sparse, _ = make_service(settings, store)

    result = await service.retrieve("t1", "kb1", "问题")

    assert [c.chunk_id for c in result.chunks] == ["A", "B", "C"]
    assert result.used_sparse is False
    assert result.sparse_hits == 0
    assert result.dense_hits == 3
    assert store.sparse_calls == 0  # 开关关 -> sparse 通道完全不触发
    assert sparse.query_calls == 0
    assert all(c.source == "dense" for c in result.chunks)


async def test_sparse_on_changes_result_and_flags():
    store = FakeStore(
        dense=[hit("A", 0.9), hit("B", 0.8), hit("C", 0.7)],
        sparse=[hit("C", 5.0), hit("D", 4.0)],
    )
    settings = make_settings(retrieval_enable_sparse=True, retrieval_enable_rerank=False)
    service, sparse, _ = make_service(settings, store)

    result = await service.retrieve("t1", "kb1", "问题")

    # RRF: C 同时命中两路 -> 排第一; 与 sparse-off 的 [A,B,C] 不同
    assert [c.chunk_id for c in result.chunks] == ["C", "A", "B"]
    assert result.used_sparse is True
    assert result.sparse_hits == 2
    assert store.sparse_calls == 1
    assert sparse.query_calls == 0  # Raw text goes directly to the backend.
    assert result.chunks[0].source == "fused"
    assert result.chunks[1].source == "dense"


async def test_rrf_ranks_dual_route_id_first():
    store = FakeStore(
        dense=[hit("X", 0.5), hit("A", 0.4), hit("B", 0.3)],
        sparse=[hit("X", 9.0), hit("C", 8.0)],
    )
    settings = make_settings(retrieval_enable_rerank=False)
    service, _, _ = make_service(settings, store)

    result = await service.retrieve("t1", "kb1", "问题")

    assert result.chunks[0].chunk_id == "X"
    assert result.chunks[0].source == "fused"
    # 只出现在单路的 id 排在 X 之后
    assert {c.chunk_id for c in result.chunks[1:]} <= {"A", "B", "C"}


async def test_rerank_toggle_changes_order():
    store = FakeStore(
        dense=[hit("A", 0.9), hit("B", 0.8), hit("C", 0.7)],
        sparse=[],
    )
    reranker = FakeReranker({"text-B": 0.9, "text-A": 0.5, "text-C": 0.1})

    # rerank 开: B 被精排提到第一
    settings_on = make_settings(
        retrieval_enable_sparse=False, retrieval_enable_rerank=True, retrieval_final_k=2
    )
    service, _, _ = make_service(settings_on, store, reranker)
    result_on = await service.retrieve("t1", "kb1", "问题")
    assert [c.chunk_id for c in result_on.chunks] == ["B", "A"]
    assert result_on.used_rerank is True
    assert [c.rerank_score for c in result_on.chunks] == [0.9, 0.5]
    assert reranker.calls == 1

    # rerank 关: 按融合分截断, reranker 不被调用
    reranker_off = FakeReranker({"text-B": 0.9})
    settings_off = make_settings(
        retrieval_enable_sparse=False, retrieval_enable_rerank=False, retrieval_final_k=2
    )
    service_off, _, _ = make_service(settings_off, store, reranker_off)
    result_off = await service_off.retrieve("t1", "kb1", "问题")
    assert [c.chunk_id for c in result_off.chunks] == ["A", "B"]
    assert result_off.used_rerank is False
    assert all(c.rerank_score is None for c in result_off.chunks)
    assert reranker_off.calls == 0


async def test_final_k_truncation_and_candidate_k_passed():
    dense = [hit(f"D{i}", 1.0 - i * 0.1) for i in range(6)]
    store = FakeStore(dense=dense, sparse=[])
    settings = make_settings(
        retrieval_enable_sparse=False,
        retrieval_enable_rerank=False,
        retrieval_candidate_k=4,
        retrieval_final_k=2,
    )
    service, _, _ = make_service(settings, store)

    result = await service.retrieve("t1", "kb1", "问题")

    assert store.dense_limit == 4  # candidate_k 传给召回层
    assert len(result.chunks) == 2  # final_k 截断
    assert [c.chunk_id for c in result.chunks] == ["D0", "D1"]


async def test_confident_true_when_all_top_above_threshold():
    store = FakeStore(dense=[hit("A", 0.9), hit("B", 0.8)], sparse=[])
    reranker = FakeReranker({"text-A": 0.9, "text-B": 0.4})
    settings = make_settings(
        retrieval_enable_sparse=False,
        retrieval_confidence_threshold=0.35,
        retrieval_final_k=2,
    )
    service, _, _ = make_service(settings, store, reranker)

    result = await service.retrieve("t1", "kb1", "问题")
    assert result.confident is True


async def test_confident_false_when_any_top_below_threshold():
    store = FakeStore(dense=[hit("A", 0.9), hit("B", 0.8)], sparse=[])
    reranker = FakeReranker({"text-A": 0.9, "text-B": 0.2})
    settings = make_settings(
        retrieval_enable_sparse=False,
        retrieval_confidence_threshold=0.35,
        retrieval_final_k=2,
    )
    service, _, _ = make_service(settings, store, reranker)

    result = await service.retrieve("t1", "kb1", "问题")
    assert result.confident is False


async def test_confident_always_false_when_rerank_off():
    store = FakeStore(dense=[hit("A", 0.99)], sparse=[])
    settings = make_settings(retrieval_enable_sparse=False, retrieval_enable_rerank=False)
    service, _, _ = make_service(settings, store)

    result = await service.retrieve("t1", "kb1", "问题")
    assert result.confident is False


async def test_confident_false_when_no_chunks():
    store = FakeStore(dense=[], sparse=[])
    settings = make_settings(retrieval_enable_sparse=False, retrieval_enable_rerank=True)
    service, _, reranker = make_service(settings, store)

    result = await service.retrieve("t1", "kb1", "问题")
    assert result.chunks == []
    assert result.confident is False
    assert reranker.calls == 0


async def test_debug_off_by_default_no_stages():
    store = FakeStore(dense=[hit("A", 0.9)], sparse=[])
    settings = make_settings(retrieval_enable_sparse=False, retrieval_enable_rerank=False)
    service, _, _ = make_service(settings, store)

    result = await service.retrieve("t1", "kb1", "问题")
    assert result.stages is None  # 常规路径零额外开销


async def test_debug_stages_capture_four_phases():
    """debug=True: dense/sparse 原始召回序、RRF 融合序、rerank 终排序全部可核对。"""
    store = FakeStore(
        dense=[hit("A", 0.9), hit("B", 0.8), hit("C", 0.7)],
        sparse=[hit("C", 5.0), hit("D", 4.0)],
    )
    reranker = FakeReranker({"text-A": 0.95, "text-C": 0.5, "text-B": 0.2, "text-D": 0.1})
    settings = make_settings(retrieval_final_k=3)
    service, _, _ = make_service(settings, store, reranker)

    result = await service.retrieve("t1", "kb1", "问题", debug=True)

    st = result.stages
    assert st is not None
    assert [e["chunk_id"] for e in st["dense"]] == ["A", "B", "C"]
    assert [e["chunk_id"] for e in st["sparse"]] == ["C", "D"]
    # RRF: C 双路命中排第一; B/D 同分时 dense 插入序稳定在前
    assert [e["chunk_id"] for e in st["fused"]] == ["C", "A", "B", "D"]
    # rerank 把 A 从融合第 2 提到终排第 1 (排名变化箭头的数据来源)
    assert [e["chunk_id"] for e in st["reranked"]] == ["A", "C", "B"]
    assert [e["score"] for e in st["reranked"]] == [0.95, 0.5, 0.2]
    assert [c.chunk_id for c in result.chunks] == ["A", "C", "B"]  # 终排与 chunks 一致
    assert st["chunk_meta"]["A"]["text"] == "text-A"
    assert st["chunk_meta"]["D"]["heading_path"] == "讲义 > 第一章 > D"


async def test_debug_stages_rerank_off_reranked_empty():
    store = FakeStore(dense=[hit("A", 0.9), hit("B", 0.8)], sparse=[])
    settings = make_settings(retrieval_enable_sparse=False, retrieval_enable_rerank=False)
    service, _, _ = make_service(settings, store)

    result = await service.retrieve("t1", "kb1", "问题", debug=True)
    st = result.stages
    assert st is not None
    assert st["sparse"] == []
    assert st["reranked"] == []
    assert [e["chunk_id"] for e in st["fused"]] == ["A", "B"]


async def test_payload_mapped_to_chunk_fields():
    store = FakeStore(dense=[hit("A", 0.9)], sparse=[])
    settings = make_settings(retrieval_enable_sparse=False, retrieval_enable_rerank=False)
    service, _, _ = make_service(settings, store)

    result = await service.retrieve("t1", "kb1", "问题")
    chunk = result.chunks[0]
    assert chunk.text == "text-A"
    assert chunk.heading_path == "讲义 > 第一章 > A"
    assert chunk.doc_id == "doc-1"
    assert chunk.page_start == 3
    assert chunk.page_end == 4
    assert chunk.payload["text"] == "text-A"


async def test_sparse_starts_while_embedding_is_in_progress():
    embedding_started, sparse_started = asyncio.Event(), asyncio.Event()

    class Embedder(FakeEmbedder):
        async def embed(self, texts):
            embedding_started.set()
            await asyncio.wait_for(sparse_started.wait(), 1)
            return [[1.0] * self.dim]

    class Store(FakeStore):
        async def search_sparse(self, tenant_id, kb_id, query, limit):
            await embedding_started.wait()
            assert query == "原始 Query 中文"
            sparse_started.set()
            return self.sparse

    store = Store([hit("A", 1)], [hit("B", 2)])
    service = RetrievalService(make_settings(retrieval_enable_rerank=False), Embedder(), None, store, None)
    result = await service.retrieve("t", "kb", "原始 Query 中文", debug=True)
    assert result.dense_hits == result.sparse_hits == 1
    assert result.errors == {} and result.timings_ms["embedding"] >= 0


@pytest.mark.parametrize("failed", ["dense", "sparse"])
async def test_route_failure_is_observable_and_can_degrade(failed):
    from eduagents_core.retrieval.service import RetrievalError

    class Store(FakeStore):
        async def search_dense(self, *args):
            if failed == "dense":
                raise RuntimeError("dense unavailable")
            return self.dense

        async def search_sparse(self, *args):
            if failed == "sparse":
                raise RuntimeError("sparse unavailable")
            return self.sparse

    store = Store([hit("A", 1)], [hit("B", 1)])
    service, _, _ = make_service(make_settings(retrieval_enable_rerank=False), store)
    result = await service.retrieve("t", "kb", "query", debug=True)
    assert len(result.chunks) == 1
    assert failed in result.errors and result.stages["errors"] == result.errors
    strict, _, _ = make_service(make_settings(retrieval_allow_degraded=False), store)
    with pytest.raises(RetrievalError):
        await strict.retrieve("t", "kb", "query")


async def test_all_route_failures_raise_with_both_errors():
    from eduagents_core.retrieval.service import RetrievalError

    class Store(FakeStore):
        async def search_dense(self, *args):
            raise RuntimeError("dense down")

        async def search_sparse(self, *args):
            raise ValueError("sparse down")

    service, _, _ = make_service(make_settings(), Store([], []))
    with pytest.raises(RetrievalError) as error:
        await service.retrieve("t", "kb", "query")
    assert set(error.value.errors) == {"dense", "sparse"}


async def test_timeout_degrades_and_caller_cancellation_cleans_both_routes():
    canceled = []
    both_started = asyncio.Event()
    active = []

    class Store(FakeStore):
        async def slow(self, name):
            active.append(name)
            if len(active) == 2:
                both_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                canceled.append(name)

        async def search_dense(self, *args):
            return await self.slow("dense")

        async def search_sparse(self, *args):
            return await self.slow("sparse")

    service, _, _ = make_service(make_settings(retrieval_timeout_seconds=1), Store([], []))
    task = asyncio.create_task(service.retrieve("t", "kb", "q"))
    await both_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set(canceled) == {"dense", "sparse"}

    class Partial(Store):
        async def search_dense(self, *args):
            return [hit("A", 1)]

    service, _, _ = make_service(make_settings(retrieval_timeout_seconds=0.02), Partial([], []))
    result = await service.retrieve("t", "kb", "q")
    assert "TimeoutError" in result.errors["sparse"] and result.chunks[0].chunk_id == "A"


async def test_bm25_only_and_shared_concurrency_limit():
    active = peak = 0

    class Store(FakeStore):
        async def search_sparse(self, *args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return [hit("B", 1)]

    settings = make_settings(retrieval_enable_dense=False, retrieval_enable_rerank=False, retrieval_max_concurrency=2)
    service, _, _ = make_service(settings, Store([], []))
    results = await asyncio.gather(*(service.retrieve("t", "kb", "q") for _ in range(8)))
    assert peak == 2 and all(r.chunks[0].source == "sparse" for r in results)
    assert service._embedder.calls == 0
