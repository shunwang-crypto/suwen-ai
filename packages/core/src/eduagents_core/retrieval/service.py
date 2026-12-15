from __future__ import annotations

import asyncio
import time

from eduagents_core.config import Settings
from eduagents_core.embedding.base import EmbeddingProvider, Reranker, SparseEncoder
from eduagents_core.embedding.providers import embed_queries_compat
from eduagents_core.logging import get_logger
from eduagents_core.retrieval.base import RetrievalResult, RetrievedChunk, rrf_fuse
from eduagents_core.retrieval.evidence import select_evidence
from eduagents_core.vectorstore.base import SearchHit, VectorStore

log = get_logger("retrieval")


class RetrievalError(RuntimeError):
    def __init__(self, errors: dict[str, str]) -> None:
        self.errors = errors
        super().__init__("Retrieval failed: " + ", ".join(f"{route}: {error}" for route, error in errors.items()))


class RetrievalService:
    """混合检索: dense + (可选) sparse -> RRF 融合 -> (可选) rerank -> top final_k。

    每个策略开关 (settings.retrieval_enable_sparse / retrieval_enable_rerank)
    独立、真实生效, 供 M2-D5 消融实验对比。过程字段全部回填到
    RetrievalResult (dense_hits/sparse_hits/used_sparse/used_rerank/confident)。
    """

    def __init__(
        self,
        settings: Settings,
        embedder: EmbeddingProvider,
        sparse: SparseEncoder | None,
        store: VectorStore,
        reranker: Reranker,
        *,
        candidate_validator=None,
    ) -> None:
        self._settings = settings
        self._embedder = embedder
        self._store = store
        self._reranker = reranker
        self._candidate_validator = candidate_validator
        self._slots = asyncio.Semaphore(settings.retrieval_max_concurrency)
        from ..runtime_resources import TaskAdmission

        self._admission = TaskAdmission(settings.retrieval_max_concurrency, settings.retrieval_max_waiting_requests,
                                        settings.retrieval_timeout_seconds, name="retrieval")

    async def retrieve(
        self, tenant_id: str | list[str], kb_ids: str | list[str], query: str, *, debug: bool = False,
        user_id: str | None = None,
    ) -> RetrievalResult:
        async with self._admission.slot():
            return await self._retrieve(tenant_id, kb_ids, query, debug=debug, user_id=user_id)

    async def _retrieve(
        self,
        tenant_id: str | list[str],
        kb_ids: str | list[str],
        query: str,
        *,
        debug: bool = False,
        user_id: str | None = None,
    ) -> RetrievalResult:
        """debug=True 时额外回填 stages 四阶段中间列表 (命中测试页); 默认关, 不影响常规路径。

        联合检索: kb_ids/tenant_id 接受单值或列表 — 查询带相同的权限过滤
        单次查询 (所有库同 collection 同嵌入, 分数同尺度, 全局 top-K 严格优于逐库
        RRF, 见 brief-2 §3)。tenant_id 列表 = 可见 owner 集 (个人 + 成员机构),
        属纵深防御; 授权来源是 PG 侧可见性校验, 不是这里。
        """
        s = self._settings
        candidate_k = s.retrieval_candidate_k
        final_k = s.retrieval_final_k

        used_sparse = s.retrieval_enable_sparse
        errors: dict[str, str] = {}
        timings: dict[str, float] = {}

        async def validated_search(search):
            hits = []
            limit = candidate_k
            for _round in range(1 + s.retrieval_validation_rounds if self._candidate_validator else 1):
                candidates = await search(limit)
                hits = (await self._candidate_validator(tenant_id, kb_ids, candidates, user_id=user_id)
                        if self._candidate_validator else candidates)
                if len(hits) >= candidate_k or len(candidates) < limit:
                    break
                next_limit = min(limit * 2, candidate_k * s.retrieval_candidate_overfetch_factor)
                if next_limit == limit:
                    break
                limit = next_limit
            return hits[:candidate_k]

        async def dense():
            started = time.monotonic()
            vector = (await embed_queries_compat(self._embedder, [query]))[0]
            timings["embedding"] = (time.monotonic() - started) * 1000
            started = time.monotonic()
            hits = await validated_search(lambda limit: self._store.search_dense(tenant_id, kb_ids, vector, limit))
            timings["dense_search"] = (time.monotonic() - started) * 1000
            return hits

        async def sparse_route():
            return await validated_search(lambda limit: self._store.search_sparse(tenant_id, kb_ids, query, limit))

        async def route(name, call):
            started = time.monotonic()
            try:
                # Includes waiting for a slot. Each request creates at most two tasks.
                async with asyncio.timeout(s.retrieval_timeout_seconds):
                    async with self._slots:
                        return await call()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors[name] = f"{type(exc).__name__}: {exc}"
                log.exception("retrieval_route_failed", route=name, error_type=type(exc).__name__)
                return []
            finally:
                timings[name] = (time.monotonic() - started) * 1000

        calls = []
        if s.retrieval_enable_dense:
            calls.append(("dense", dense))
        if used_sparse:
            calls.append(("sparse", sparse_route))
        if not calls:
            raise ValueError("At least one retrieval route must be enabled")
        if s.retrieval_parallel and len(calls) == 2:
            tasks = [asyncio.create_task(route(name, call)) for name, call in calls]
            try:
                results = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        else:
            results = [await route(name, call) for name, call in calls]
        by_route = dict(zip((name for name, _ in calls), results, strict=True))
        if errors and (not s.retrieval_allow_degraded or len(errors) == len(calls)):
            raise RetrievalError(errors)
        dense_hits = by_route.get("dense", [])
        sparse_hits = by_route.get("sparse", [])

        hit_by_id: dict[str, SearchHit] = {}
        in_dense: set[str] = set()
        in_sparse: set[str] = set()
        for hit in dense_hits:
            hit_by_id.setdefault(hit.id, hit)
            in_dense.add(hit.id)
        for hit in sparse_hits:
            hit_by_id.setdefault(hit.id, hit)
            in_sparse.add(hit.id)

        # c) RRF 融合两路有序 id; 只有一路时直接沿用该路排序与原始分
        if used_sparse:
            fused = rrf_fuse(
                [[h.id for h in dense_hits], [h.id for h in sparse_hits]],
                k=s.rrf_k,
            )
            # sorted 稳定: 同分时保持 dense 优先的插入序, 结果确定性
            ordered = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)
        else:
            ordered = [(h.id, h.score) for h in dense_hits]
        ordered = ordered[:candidate_k]

        # debug 模式: 记录 dense/sparse/fused 三阶段快照 (rerank 阶段在重排后补)
        stages: dict | None = None
        if debug:
            stages = {
                "dense": [{"chunk_id": h.id, "score": h.score} for h in dense_hits],
                "sparse": [{"chunk_id": h.id, "score": h.score} for h in sparse_hits],
                "fused": [{"chunk_id": cid, "score": score} for cid, score in ordered],
                "reranked": [],
                "errors": errors,
                "timings_ms": timings,
                "chunk_meta": {
                    cid: {
                        "text": (h.payload or {}).get("text", ""),
                        "heading_path": (h.payload or {}).get("heading_path", ""),
                        "doc_id": (h.payload or {}).get("doc_id", ""),
                        "page_start": (h.payload or {}).get("page_start"),
                    }
                    for cid, h in hit_by_id.items()
                },
            }

        chunks: list[RetrievedChunk] = []
        for chunk_id, score in ordered:
            hit = hit_by_id[chunk_id]
            payload = hit.payload or {}
            if chunk_id in in_dense and chunk_id in in_sparse:
                source = "fused"
            elif chunk_id in in_sparse:
                source = "sparse"
            else:
                source = "dense"
            chunks.append(
                RetrievedChunk(
                    chunk_id=chunk_id,
                    text=payload.get("text", ""),
                    heading_path=payload.get("heading_path", ""),
                    doc_id=payload.get("doc_id", ""),
                    page_start=payload.get("page_start"),
                    page_end=payload.get("page_end"),
                    score=score,
                    source=source,
                    payload=payload,
                )
            )

        # d) rerank (开) 重排取 final_k; (关) 按融合分截断 final_k
        used_rerank = s.retrieval_enable_rerank
        confident = False
        evidence_model_calls = evidence_wall_ms = 0
        if used_rerank and chunks:
            scores = await self._reranker.rerank(query, [c.text for c in chunks])
            for chunk, rerank_score in zip(chunks, scores, strict=True):
                chunk.rerank_score = rerank_score
            chunks.sort(key=lambda c: c.rerank_score or 0.0, reverse=True)
            top = chunks[:final_k]
            if stages is not None:
                stages["reranked"] = [
                    {"chunk_id": c.chunk_id, "score": c.rerank_score} for c in top
                ]
            # e) confident 门控: top final_k 的 rerank_score 均 >= 阈值 (§5.3 快路径)
            confident = bool(top) and all(
                c.rerank_score is not None
                and c.rerank_score >= s.retrieval_confidence_threshold
                for c in top
            )
        else:
            # On channel disagreement, reserve two results for passages with a verified supporting
            # quotation. The original hybrid leader remains visible, including when evidence is thin.
            if (s.retrieval_local_evidence and s.ollama_chat_model and final_k >= 2
                    and len(chunks) > 2 and dense_hits and sparse_hits):
                dense, sparse = dense_hits[0], sparse_hits[0]
                same_section = (dense.payload.get("heading_path")
                                and dense.payload.get("doc_id") == sparse.payload.get("doc_id")
                                and dense.payload["heading_path"] == sparse.payload.get("heading_path"))
                if dense.id != sparse.id and not same_section:
                    selection = await select_evidence(s, query, chunks)
                    evidence_model_calls = selection.model_calls
                    evidence_wall_ms = selection.wall_ms
                    selected = selection.matches
                    if selected:
                        for i, quote in selected:
                            chunks[i].payload = {**chunks[i].payload, "matched_quote": quote}
                        promoted = [i for i, _ in selected if i != 0][:min(2, final_k - 1)]
                        chunks = [chunks[0], *(chunks[i] for i in promoted),
                                  *(c for i, c in enumerate(chunks) if i and i not in promoted)]
                        used_rerank = True
                        if stages is not None:
                            stages["reranked"] = [{"chunk_id": c.chunk_id, "score": c.score} for c in chunks[:final_k]]
            top = chunks[:final_k]
            # rerank 关闭时无可信度依据, 恒 False

        if self._candidate_validator and hit_by_id:
            surviving = await self._candidate_validator(tenant_id, kb_ids,
                list(hit_by_id.values()), user_id=user_id)
            valid_ids = {hit.id for hit in surviving}
            top = [chunk for chunk in chunks if chunk.chunk_id in valid_ids][:final_k]
            confident = confident and bool(top) and all(
                chunk.rerank_score is not None and chunk.rerank_score >= s.retrieval_confidence_threshold for chunk in top)
            dense_hits = [hit for hit in dense_hits if hit.id in valid_ids]
            sparse_hits = [hit for hit in sparse_hits if hit.id in valid_ids]
            if stages is not None:
                stages["chunk_meta"] = {key: value for key, value in stages["chunk_meta"].items() if key in valid_ids}
                for stage in ("dense", "sparse", "fused", "reranked"):
                    stages[stage] = [item for item in stages[stage] if item["chunk_id"] in valid_ids]
        return RetrievalResult(
            chunks=top,
            dense_hits=len(dense_hits),
            sparse_hits=len(sparse_hits),
            used_sparse=used_sparse,
            used_rerank=used_rerank,
            confident=confident,
            evidence_model_calls=evidence_model_calls,
            evidence_wall_ms=evidence_wall_ms,
            stages=stages,
            errors=errors,
            timings_ms=timings,
        )
