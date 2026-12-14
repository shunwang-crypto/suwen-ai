"""Copy the existing chunk index to a new Milvus collection and verify every batch."""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from eduagents_core.config import get_settings
from eduagents_core.vectorstore.base import VectorPoint
from eduagents_core.vectorstore.milvus_store import MilvusStore

if TYPE_CHECKING:
    from qdrant_client import QdrantClient

_PAGE_SIZE = 128
_OWNERSHIP_FIELDS = ("tenant_id", "kb_id", "doc_id")


def _to_point(record, dimension: int) -> VectorPoint:
    vectors = record.vector
    if not isinstance(vectors, dict):
        raise ValueError("source chunk does not have named dense and sparse vectors")
    dense = vectors.get("dense")
    if not isinstance(dense, list) or len(dense) != dimension:
        raise ValueError("source dense vector dimension does not match EMBEDDING_DIM")
    payload = record.payload or {}
    if any(
        not isinstance(payload.get(field), str) or not payload[field] for field in _OWNERSHIP_FIELDS
    ):
        raise ValueError("source chunk is missing tenant, knowledge base, or document metadata")
    return VectorPoint(
        str(record.id), dense, payload=payload
    )


def _verify_batch(target: MilvusStore, collection: str, points: list[VectorPoint]) -> None:
    rows = target._client.get(
        collection,
        ids=[point.id for point in points],
        output_fields=[*_OWNERSHIP_FIELDS],
        timeout=15,
    )
    actual = {row["id"]: tuple(row[key] for key in _OWNERSHIP_FIELDS) for row in rows}
    expected = {
        point.id: tuple(point.payload[key] for key in _OWNERSHIP_FIELDS) for point in points
    }
    if actual != expected:
        raise RuntimeError("Milvus point IDs or ownership metadata differ from the source batch")


async def copy_index(source: QdrantClient, source_collection: str, settings) -> int:
    target = MilvusStore(settings)
    collection = settings.milvus_collection
    if await target.collection_exists():
        raise ValueError("target collection already exists; select a new staging collection")
    expected = (await asyncio.to_thread(source.count, source_collection, exact=True)).count
    await target.ensure_ready()
    offset = None
    copied = 0
    while True:
        records, next_offset = await asyncio.to_thread(
            source.scroll,
            source_collection,
            offset=offset,
            limit=_PAGE_SIZE,
            with_payload=True,
            with_vectors=["dense"],
        )
        points = [_to_point(record, settings.embedding_dim) for record in records]
        if points:
            await target.upsert(points)
            await asyncio.to_thread(_verify_batch, target, collection, points)
            copied += len(points)
        if next_offset is None:
            break
        if next_offset == offset:
            raise RuntimeError("Qdrant returned a repeated scroll offset")
        offset = next_offset

    source_after = (await asyncio.to_thread(source.count, source_collection, exact=True)).count
    rows = await asyncio.to_thread(
        target._client.query, collection, output_fields=["count(*)"], timeout=15
    )
    if not expected == source_after == copied == rows[0]["count(*)"]:
        raise RuntimeError("migration counts differ; keep the existing index active")
    return copied


async def _run(args: argparse.Namespace) -> None:
    settings = get_settings()
    target_uri = args.target_uri or settings.milvus_uri
    endpoint = urlparse(target_uri)
    if endpoint.scheme not in {"http", "https"} or not endpoint.hostname:
        raise ValueError("Milvus requires an explicit http(s) server URI")

    collection = args.target_collection
    if settings.embedding_mode == "ollama" and not collection.endswith("_ollama_bge_m3_v1"):
        collection += "_ollama_bge_m3_v1"
    target = settings.model_copy(
        update={
            "vector_store_backend": "milvus",
            "milvus_uri": target_uri,
            "milvus_collection": collection,
        }
    )
    try:
        from qdrant_client import QdrantClient
    except ImportError as exc:
        raise RuntimeError("Offline source requires core[legacy-vector]") from exc
    source_path = args.source_path or (settings.qdrant_local_path if not args.source_url else "")
    source = (
        QdrantClient(path=source_path)
        if source_path
        else QdrantClient(url=args.source_url or settings.qdrant_url, timeout=20)
    )
    try:
        copied = await copy_index(
            source, args.source_collection or settings.qdrant_collection, target
        )
    finally:
        source.close()
        MilvusStore(target).close()
    print(json.dumps({"status": "verified", "points": copied, "milvus_collection": collection}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--source-url", help="Qdrant server URL")
    source.add_argument("--source-path", help="Path to an offline embedded Qdrant index")
    parser.add_argument(
        "--source-collection", help="Defaults to the configured Qdrant chunk collection"
    )
    parser.add_argument("--target-uri", help="Defaults to MILVUS_URI")
    parser.add_argument(
        "--target-collection", required=True, help="Name of a new Milvus collection"
    )
    asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    main()
