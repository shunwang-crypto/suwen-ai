"""Dense embedding providers (M2).

- StubEmbedder: 确定性哈希向量, 零网络, dev/CI 专用 (embedding_mode=stub)。
- SiliconFlowEmbedder: OpenAI 兼容 /embeddings 端点, embedding_mode=live。
- OllamaEmbedder: 共享 Ollama 服务, 默认 qwen3-embedding:0.6b (1024维),
  按官方规范区分 Query 指令编码与 Document 原文编码。
- create_embedder: 按 settings.embedding_mode 选择实现。
"""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from functools import lru_cache
from typing import Any

import httpx
import jieba
import xxhash

from ..config import Settings
from ..gateway.capacity import estimate_messages_tokens
from ..gateway.provider_quota import get_provider_limiter, settle_provider_reservation
from ..gateway.retry_wait import retry_after_seconds, retry_delay
from ..logging import get_logger
from ..runtime_resources import metrics
from .base import EmbeddingProvider

# --- shared retry helper (embeddings 与 rerank 复用) ---

_MAX_RETRIES = 3
_BACKOFF_BASE_SECONDS = 0.5
_REQUEST_TIMEOUT_SECONDS = 30.0
DEFAULT_QWEN3_RETRIEVAL_INSTRUCTION = (
    "Given a web search query, retrieve relevant passages that answer the query"
)
log = get_logger("embedding_provider")


def is_instruction_aware_embedding_model(model: str) -> bool:
    lowered = (model or "").strip().lower()
    return "qwen3-embedding" in lowered or "qwen3_embedding" in lowered


def format_embedding_query(
    query: str,
    *,
    model: str,
    instruction: str = DEFAULT_QWEN3_RETRIEVAL_INSTRUCTION,
) -> str:
    """Apply official Qwen3-Embedding query instruction prefix (`Instruct: ...\\nQuery:...`).

    Documents must NEVER carry an instruction prefix. Non-instruction models
    (such as BGE-M3) pass raw query text unchanged.
    """
    if not is_instruction_aware_embedding_model(model):
        return query
    task = (instruction or DEFAULT_QWEN3_RETRIEVAL_INSTRUCTION).strip()
    if query.startswith("Instruct: ") and "\nQuery:" in query:
        return query
    return f"Instruct: {task}\nQuery:{query}"


async def embed_documents_compat(embedder: Any, texts: list[str]) -> list[list[float]]:
    method = getattr(embedder, "embed_documents", None)
    if callable(method):
        return await method(texts)
    return await embedder.embed(texts)


async def embed_queries_compat(
    embedder: Any,
    texts: list[str],
    *,
    instruction: str | None = None,
) -> list[list[float]]:
    method = getattr(embedder, "embed_queries", None)
    if callable(method):
        if instruction is not None:
            parameters = inspect.signature(method).parameters.values()
            if any(p.name == "instruction" or p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters):
                return await method(texts, instruction=instruction)
            return await method(texts)
        return await method(texts)
    return await embedder.embed(texts)


async def _settle_reservation(reservation, input_tokens=None):
    await settle_provider_reservation(reservation, input_tokens, 0)


async def _post_json_with_retry(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> dict[str, Any]:
    """POST JSON; 429/5xx 与网络错误指数退避重试 _MAX_RETRIES 次, 其余 4xx 立即抛。"""
    last_exc: Exception = RuntimeError("unreachable")
    for attempt in range(_MAX_RETRIES + 1):
        limiter = get_provider_limiter()
        text = payload.get("input") or payload.get("documents") or []
        text = [text] if isinstance(text, str) else text
        estimated = estimate_messages_tokens([{"content": value} for value in text]) if isinstance(text, list) else 0
        if payload.get("query"):
            estimated += estimate_messages_tokens([{"content": payload["query"]}])
        reservation = await limiter.reserve(base_url=url, api_key=headers.get("Authorization", "").removeprefix("Bearer "),
            model=payload.get("model", ""), input_tokens=estimated, max_output_tokens=0) if limiter else None
        metrics.increment("provider_requests")
        started = time.perf_counter()
        tokens = None
        succeeded = False
        try:
            try:
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.TransportError as exc:
                last_exc = exc
            else:
                if resp.status_code < 400:
                    data = resp.json()
                    if not isinstance(data, dict):
                        raise ValueError("Embedding/rerank response must be a JSON object")
                    usage = data.get("usage")
                    if isinstance(usage, dict):
                        tokens = usage.get("prompt_tokens", usage.get("total_tokens"))
                    succeeded = True
                    metrics.increment("provider_success")
                    metrics.increment("provider_input_tokens" if tokens is not None else "provider_estimated_input_tokens", tokens if tokens is not None else estimated)
                    return data
                if resp.status_code == 429:
                    metrics.increment("provider_429")
                if resp.status_code != 429 and resp.status_code < 500:
                    resp.raise_for_status()  # 非 429 的 4xx: 不可重试
                last_exc = httpx.HTTPStatusError(
                    f"retryable status {resp.status_code} from {url}",
                    request=resp.request,
                    response=resp,
                )
                if limiter and reservation and resp.status_code == 429:
                    try:
                        await limiter.cooldown(reservation, retry_after_seconds(last_exc))
                    except Exception as exc:
                        metrics.increment("provider_cooldown_failed")
                        log.error("provider_cooldown_failed", error_type=type(exc).__name__)
        finally:
            await _settle_reservation(reservation, tokens)
            if not succeeded:
                metrics.increment("provider_failed")
            metrics.observe("provider_latency", (time.perf_counter() - started) * 1000)
        if attempt < _MAX_RETRIES:
            await asyncio.sleep(retry_delay(attempt + 1, last_exc))
    raise last_exc


# --- stub embedder ---

# PCG 论文里的标准 64 位 LCG 常数; 用 token 的 xxhash 值播种,
# 完全无 random 全局态, 同 token 恒同向量, 跨进程可复现。
_LCG_MULT = 6364136223846793005
_LCG_INC = 1442695040888963407
_MASK64 = (1 << 64) - 1


@lru_cache(maxsize=8192)
def _token_vector(token: str, dim: int) -> tuple[float, ...]:
    """token -> dim 维伪随机向量, 值域 [-1, 1), xxhash 播种的 LCG 展开。"""
    state = xxhash.xxh64_intdigest(token.encode())
    out: list[float] = []
    for _ in range(dim):
        state = (state * _LCG_MULT + _LCG_INC) & _MASK64
        # 取高 53 位映射到 [-1, 1)
        out.append((state >> 11) / float(1 << 52) - 1.0)
    return tuple(out)


class StubEmbedder:
    """确定性哈希向量 (dev/CI): jieba 分词, 逐 token 伪随机向量求和后 L2 归一化。

    同文本必然同向量; 有词重叠的文本因共享 token 向量而有非零相似度;
    空文本 (无有效 token) 返回全零向量, 避免除零。
    """

    def __init__(self, dim: int) -> None:
        self.dim = dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self.embed(texts)

    async def embed_queries(
        self, texts: list[str], *, instruction: str | None = None
    ) -> list[list[float]]:
        return await self.embed(texts)

    def _embed_one(self, text: str) -> list[float]:
        acc = [0.0] * self.dim
        for token in jieba.lcut(text):
            token = token.strip()
            if not token:
                continue
            vec = _token_vector(token, self.dim)
            for i in range(self.dim):
                acc[i] += vec[i]
        norm = math.sqrt(sum(x * x for x in acc))
        if norm == 0.0:
            return acc
        return [x / norm for x in acc]


# --- live embedder ---


class SiliconFlowEmbedder:
    """OpenAI 兼容 POST {base_url}/embeddings。

    批量 ≤32 一批; 429/5xx 指数退避重试 3 次; 响应按 data[].index 排序,
    保证返回向量与输入文本一一对应。
    """

    _BATCH_SIZE = 32

    def __init__(self, settings: Settings) -> None:
        self.dim = settings.embedding_dim
        self._model = settings.embedding_model
        self._instruction = settings.embedding_query_instruction
        self._url = settings.embedding_base_url.rstrip("/") + "/embeddings"
        self._headers = {"Authorization": f"Bearer {settings.embedding_api_key}"}

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors: list[list[float]] = []
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT_SECONDS) as client:
            for start in range(0, len(texts), self._BATCH_SIZE):
                batch = texts[start : start + self._BATCH_SIZE]
                data = await _post_json_with_retry(
                    client,
                    self._url,
                    self._headers,
                    {"model": self._model, "input": batch},
                )
                items = sorted(data["data"], key=lambda item: item["index"])
                vectors.extend([float(x) for x in item["embedding"]] for item in items)
        return vectors

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self.embed(texts)

    async def embed_queries(
        self, texts: list[str], *, instruction: str | None = None
    ) -> list[list[float]]:
        task = instruction if instruction is not None else self._instruction
        formatted = [
            format_embedding_query(text, model=self._model, instruction=task) for text in texts
        ]
        return await self.embed(formatted)


class OllamaEmbedder:
    """Small serial batches sent to the configured Ollama embedding server."""

    def __init__(self, settings: Settings):
        self.dim = settings.embedding_dim
        self.model = settings.embedding_model
        self._instruction = settings.embedding_query_instruction
        self.url = settings.ollama_embedding_url + "/api/embed"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        if not texts:
            return vectors
        async with httpx.AsyncClient(timeout=90.0) as client:
            for start in range(0, len(texts), 4):
                batch = texts[start : start + 4]
                data = await _post_json_with_retry(
                    client,
                    self.url,
                    {},
                    {
                        "model": self.model,
                        "input": batch,
                        "keep_alive": "5m",
                    },
                )
                values = data["embeddings"]
                if len(values) != len(batch) or any(
                    len(vector) != self.dim or not all(math.isfinite(x) for x in vector)
                    for vector in values
                ):
                    raise ValueError("Unexpected Ollama embedding count, dimension or value")
                vectors.extend(values)
        return vectors

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self.embed(texts)

    async def embed_queries(
        self, texts: list[str], *, instruction: str | None = None
    ) -> list[list[float]]:
        task = instruction if instruction is not None else self._instruction
        formatted = [
            format_embedding_query(text, model=self.model, instruction=task) for text in texts
        ]
        return await self.embed(formatted)


def create_embedder(settings: Settings) -> EmbeddingProvider:
    if settings.embedding_mode == "stub":
        return StubEmbedder(settings.embedding_dim)
    if settings.embedding_mode == "ollama":
        return OllamaEmbedder(settings)
    return SiliconFlowEmbedder(settings)
