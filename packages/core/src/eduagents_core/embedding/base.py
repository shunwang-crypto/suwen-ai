from __future__ import annotations

from typing import Protocol


class EmbeddingProvider(Protocol):
    """dense 向量提供者。ollama=本地 qwen3-embedding:0.6b; live=OpenAI 兼容端点; stub=确定性哈希向量。
    实现见 embedding/providers.py, 按 settings.embedding_mode 由工厂选择。"""

    dim: int

    async def embed(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_queries(self, texts: list[str]) -> list[list[float]]: ...


class SparseEncoder(Protocol):
    """Legacy Qdrant encoder. Milvus full-text retrieval takes raw text."""

    def encode_document(self, text: str) -> dict[int, float]: ...

    def encode_query(self, text: str) -> dict[int, float]: ...


class Reranker(Protocol):
    """精排。live=SiliconFlow bge-reranker-v2-m3; stub=确定性词面重合分。
    返回与 documents 等长的分数列表 (越大越相关)。"""

    async def rerank(self, query: str, documents: list[str]) -> list[float]: ...
