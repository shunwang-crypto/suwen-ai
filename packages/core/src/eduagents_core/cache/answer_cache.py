"""两级语义答案缓存 (Wave1-包B, ACTION_PLAN 技术决策表"语义缓存")。

- L1 精确: Redis, key = anscache:sha256(tenant|kb_id|kb_version|归一化query),
  value = JSON {answer, citations, followups, model, tier, completion_tokens, at},
  TTL 24h。tier/completion_tokens 是在 payload 规格之上补充的字段: 命中时主线写
  usage_log(mode='cache', cost_cny=0, cached_tokens=completion_tokens, tier=原 tier),
  ops 面板按 tier 输出单价聚合估算"缓存节省"。
- L2 语义: Milvus 独立答案 collection (dense only, dim=settings.embedding_dim),
  payload = L1 value + query 原文 + tenant_id/kb_id/kb_version + at_ts (unix 秒, 供清理)。
  查询: 同租户同库同版本 filter + 余弦 ≥0.95, 命中后数字/否定词正则复核, 不一致拒用。
  kb_version 进 filter -> 重新摄取后旧缓存天然失效, 无需主动删。
- 只应缓存自省环通过后的最终答案, 且不缓存混入学情个性化上下文的回答 (调用方约束)。
- 本模块不依赖 FastAPI; redis 为可选注入 (None 时只走 L2, 供 worker 清理任务复用)。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from weakref import WeakValueDictionary

from ..config import Settings
from ..education.prompts import load_prompt_bundle
from ..embedding.base import EmbeddingProvider
from ..embedding.providers import embed_queries_compat
from ..logging import get_logger
from ..vectorstore.base import VectorPoint

log = get_logger("answer_cache")

COLLECTION = "answer_cache"
L1_TTL_SECONDS = 24 * 3600
SCORE_THRESHOLD = 0.95
CLEANUP_MAX_AGE_DAYS = 7

# Only fold presentation in ordinary Chinese prose. Code, formulae and identifiers
# need case, spacing, grouping, decimal points and operators to remain significant.
_SYNTAX = re.compile(r"[A-Za-z0-9_()（）<>≤≥≠≈×÷±∫∑∏√=+*/^\\{}\[\]`$|%−-]")

# 数字序列: ASCII 数字 (NFKC 后全角已折叠) + 中文数字 ("牛顿第一/第三定律"不互相命中)
_NUM_RE = re.compile(r"[0-9]+|[〇零一二三四五六七八九十百千万亿两]+")
_NEG_WORDS = ("不", "没", "非", "无", "别")


def normalize_query(query: str) -> str:
    if _SYNTAX.search(query):
        return query if "\n" in query or query.startswith((" ", "\t")) else query.rstrip()
    return unicodedata.normalize("NFKC", query).strip().rstrip("。!?！？").rstrip()


def guard_consistent(query_a: str, query_b: str) -> bool:
    """语义命中后的正则复核: 数字序列不等, 或否定词只出现在一边 -> 拒用 (False)。

    BGE-M3 对中文短 query 的 0.95 阈值偏松, "牛顿第一定律" vs "牛顿第三定律"
    可能超阈值, 这道复核是最后防线。
    """
    norm_a, norm_b = normalize_query(query_a), normalize_query(query_b)
    if _SYNTAX.search(query_a) or _SYNTAX.search(query_b):
        return norm_a == norm_b
    if _NUM_RE.findall(norm_a) != _NUM_RE.findall(norm_b):
        return False
    for word in _NEG_WORDS:
        if (word in norm_a) != (word in norm_b):
            return False
    return True


@dataclass
class CacheHit:
    answer: str
    citations: list[dict] = field(default_factory=list)
    followups: list[str] = field(default_factory=list)
    model: str = ""
    tier: str = "standard"
    completion_tokens: int = 0
    token_count_kind: str = "unknown"
    at: str = ""  # 原答案写入时刻 (ISO)
    source: str = "exact"  # exact (L1) | semantic (L2)
    matched_query: str = ""  # L2 命中时 = 缓存里的原 query; L1 = 本次 query
    score: float = 1.0


def _key_material(tenant_id: str, kb_id: str, kb_version: int, normalized: str) -> str:
    return hashlib.sha256(
        f"{tenant_id}|{kb_id}|{kb_version}|{normalized}".encode()
    ).hexdigest()


class AnswerCache:
    """接口不依赖 FastAPI; redis=None 时跳过 L1 (仅清理任务需要)。"""

    def __init__(self, settings: Settings, redis: Any = None) -> None:
        self._s = settings
        self._redis = redis
        self._space = settings.embedding_mode if settings.embedding_mode == "stub" else hashlib.sha256(
            f"kb-source-review-v4:{load_prompt_bundle(settings.education_prompt_version).identity['sha256']}:"
            f"{settings.embedding_mode}:{settings.embedding_model}:"
            f"{settings.embedding_query_instruction}:"
            f"{settings.embedding_dim}:{settings.standard_model}".encode()
        ).hexdigest()[:16]
        self._dim = settings.embedding_dim
        if settings.vector_store_backend != "milvus":
            raise ValueError("Application answer caching requires Milvus; old Qdrant collections stay offline")
        from ..vectorstore.milvus_store import MilvusStore
        self._milvus = MilvusStore(settings, answer_cache=True)
        self._ready = False
        self._fills: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def close(self) -> None:
        """Close the shared Milvus connection at shutdown, after owned work finishes."""
        self._milvus.close()

    # ---------- keys ----------

    @staticmethod
    def l1_key(tenant_id: str, kb_id: str, kb_version: int, query: str, *, space: str = "stub") -> str:
        return f"anscache:v2:{space}:" + _key_material(
            tenant_id, kb_id, int(kb_version), normalize_query(query)
        )

    @asynccontextmanager
    async def filling(self, owner, kb, version, query):
        # One event loop per API process. Waiters keep a strong reference to the
        # lock; a weak map releases the entry after the last waiter leaves.
        key = self.l1_key(owner, kb, version, query, space=self._space)
        lock = self._fills.setdefault(key, asyncio.Lock())
        async with lock:
            yield

    # ---------- schema ----------

    async def ensure_ready(self) -> None:
        if self._ready:
            return
        await self._milvus.ensure_ready()
        self._ready = True

    # ---------- read ----------

    async def get(
        self,
        tenant_id: str,
        kb_id: str,
        kb_version: int,
        query: str,
        embedder: EmbeddingProvider,
        *,
        semantic_timeout_seconds: float | None = None,
    ) -> CacheHit | None:
        """Read the exact cache first, then optionally bound the semantic lookup.

        ``semantic_timeout_seconds`` deliberately applies only to L2. Exact Redis
        hits remain available to latency-sensitive callers without putting the
        remote embedding and vector search round trips on their critical path forever.
        A timed-out L2 read is a normal cache miss; it never changes cache data.
        """
        kb_version = int(kb_version)
        # L1 精确命中: 不触发向量化
        if self._redis is not None:
            raw = await self._redis.get(self.l1_key(tenant_id, kb_id, kb_version, query, space=self._space))
            if raw:
                try:
                    data = json.loads(raw)
                except (TypeError, ValueError):
                    data = None
                if isinstance(data, dict):
                    return self._to_hit(data, source="exact", matched_query=query)

        if semantic_timeout_seconds is None:
            return await self._get_semantic(
                tenant_id, kb_id, kb_version, query, embedder
            )
        if semantic_timeout_seconds <= 0:
            return None
        try:
            async with asyncio.timeout(semantic_timeout_seconds):
                return await self._get_semantic(
                    tenant_id, kb_id, kb_version, query, embedder
                )
        except TimeoutError:
            log.info(
                "answer_cache_semantic_timeout",
                timeout_seconds=semantic_timeout_seconds,
            )
            return None

    async def _get_semantic(
        self,
        tenant_id: str,
        kb_id: str,
        kb_version: int,
        query: str,
        embedder: EmbeddingProvider,
    ) -> CacheHit | None:
        # L2 语义命中: 同租户同库同版本 filter + 余弦阈值 + 数字/否定词复核
        [vector] = await embed_queries_compat(embedder, [normalize_query(query)])
        await self.ensure_ready()
        points = await self._milvus.search_dense(
            tenant_id, kb_id, vector, 3,
            payload_equals={"kb_version": kb_version, "cache_space": self._space},
        )
        for point in points:
            if point.score < SCORE_THRESHOLD:
                continue
            payload = point.payload or {}
            cached_query = str(payload.get("query", ""))
            if payload.get("cache_space") != self._space or not guard_consistent(query, cached_query):
                log.info("answer_cache_guard_rejected", query=query, cached=cached_query)
                continue
            return self._to_hit(
                payload, source="semantic", matched_query=cached_query, score=point.score
            )
        return None

    @staticmethod
    def _to_hit(
        data: dict, source: str, matched_query: str, score: float = 1.0
    ) -> CacheHit:
        return CacheHit(
            answer=str(data.get("answer", "")),
            citations=list(data.get("citations") or []),
            followups=list(data.get("followups") or []),
            model=str(data.get("model", "")),
            tier=str(data.get("tier", "standard")),
            completion_tokens=int(data.get("completion_tokens", 0)),
            token_count_kind=str(data.get("token_count_kind", "unknown")),
            at=str(data.get("at", "")),
            source=source,
            matched_query=matched_query,
            score=float(score),
        )

    # ---------- write ----------

    async def put(
        self,
        tenant_id: str,
        kb_id: str,
        kb_version: int,
        query: str,
        embedder: EmbeddingProvider,
        *,
        answer: str,
        citations: list[dict] | None = None,
        followups: list[str] | None = None,
        model: str = "",
        tier: str = "standard",
        completion_tokens: int = 0,
        token_count_kind: str = "unknown",
        at: datetime | None = None,
    ) -> None:
        """写入 L1+L2。只应传入自省环通过后的最终答案 (无个性化上下文)。"""
        kb_version = int(kb_version)
        at = at or datetime.now(UTC)
        value = {
            "answer": answer,
            "citations": citations or [],
            "followups": followups or [],
            "model": model,
            "tier": tier,
            "completion_tokens": int(completion_tokens),
            "token_count_kind": token_count_kind,
            "at": at.isoformat(),
        }
        if self._redis is not None:
            await self._redis.set(
                self.l1_key(tenant_id, kb_id, kb_version, query, space=self._space),
                json.dumps(value, ensure_ascii=False),
                ex=L1_TTL_SECONDS,
            )
        normalized = normalize_query(query)
        [vector] = await embed_queries_compat(embedder, [normalized])
        await self.ensure_ready()
        # 同一租户、知识库版本和归一化问题使用相同 ID。
        point_id = str(
            uuid.uuid5(uuid.NAMESPACE_URL, _key_material(tenant_id, kb_id, kb_version, normalized))
        )
        payload = {
            **value,
            "cache_space": self._space,
            "query": query,
            "tenant_id": tenant_id,
            "kb_id": kb_id,
            "kb_version": kb_version,
            "at_ts": at.timestamp(),
        }
        await self._milvus.upsert([VectorPoint(point_id, vector, payload=payload)])

    # ---------- cleanup ----------

    async def delete_by_kb(self, tenant_id: str, kb_id: str) -> None:
        """删除该 (tenant, kb) 的全部 L2 点位 — 删库路径调用 (P0-3)。

        L1 (Redis) 不在此清理: 键是 sha256 不可枚举, 且问答路径查缓存前有 PG
        可见性校验 (库已删 -> 404 到不了缓存), 24h TTL 自净; 删文档路径靠
        kb_version 自增让 L1 键与 L2 filter 同时落空。
        """
        tenant_id, kb_id = str(tenant_id), str(kb_id)
        await self._milvus.delete_by_kb(tenant_id, kb_id)

    async def delete_by_tenant(self, tenant_id: str) -> None:
        await self._milvus.delete_by_tenant(tenant_id)

    async def cleanup_older_than(self, cutoff: datetime) -> int:
        """删除 at 早于 cutoff 的 L2 点位, 返回删除数量 (L1 有 24h TTL 自净)。"""
        return await self._milvus.delete_older_than(cutoff.timestamp())


async def cleanup_answer_cache(ctx: dict) -> int:
    """ARQ 任务: 清理 7 天前写入的缓存点位 (worker main 注册每日 cron)。

    以系统 UTC 时间为准 (缓存新鲜度是运维口径, 不跟随演示虚拟时钟)。
    """
    from ..config import get_settings

    settings: Settings = ctx.get("settings") or get_settings()
    cache = AnswerCache(settings)
    cutoff = datetime.now(UTC) - timedelta(days=CLEANUP_MAX_AGE_DAYS)
    deleted = await cache.cleanup_older_than(cutoff)
    log.info("answer_cache_cleanup", deleted=deleted, cutoff=cutoff.isoformat())
    return deleted
