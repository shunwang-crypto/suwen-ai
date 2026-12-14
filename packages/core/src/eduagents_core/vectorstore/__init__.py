from __future__ import annotations

from ..config import Settings
from .base import VectorStore


def create_vector_store(settings: Settings) -> VectorStore:
    if settings.vector_store_backend == "milvus":
        from .milvus_store import MilvusStore

        return MilvusStore(settings)

    raise ValueError("The application vector backend must be Milvus; use explicit offline tools for legacy Qdrant data")
