"""Milvus storage for course chunks and the semantic answer cache."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from threading import Lock

from pymilvus import DataType, MilvusClient

from ..config import Settings
from .base import SearchHit, VectorPoint, VectorPointRef

_TIMEOUT = 15
_BATCH_SIZE = 128
_SCOPE_FIELDS = ("tenant_id", "kb_id", "doc_id")
_clients: dict[tuple[str, str], MilvusClient] = {}
_clients_lock = Lock()


def _match(field: str, value: str | list[str] | int) -> str:
    literal = json.dumps(value, ensure_ascii=False)
    operator = "in" if isinstance(value, list) else "=="
    return f"{field} {operator} {literal}"


class MilvusStore:
    def __init__(self, settings: Settings, *, answer_cache: bool = False) -> None:
        self._endpoint = (settings.milvus_uri, settings.milvus_token)
        self._dim = settings.embedding_dim
        self._answer_cache = answer_cache
        self._collection = settings.milvus_collection
        self._retired = settings.retired_chunk_collection
        if answer_cache:
            self._collection += "_answers"
            if self._retired:
                self._retired += "_answers"

    @property
    def _client(self) -> MilvusClient:
        with _clients_lock:
            if self._endpoint not in _clients:
                uri, token = self._endpoint
                _clients[self._endpoint] = MilvusClient(uri=uri, token=token, timeout=5)
            return _clients[self._endpoint]

    def close(self) -> None:
        with _clients_lock:
            client = _clients.pop(self._endpoint, None)
        if client is not None:
            client.close()

    async def probe(self, timeout: float) -> None:
        await asyncio.to_thread(lambda: self._client.list_collections(timeout=timeout))

    async def collection_exists(self) -> bool:
        return await asyncio.to_thread(self._has_collection, self._collection)

    def _has_collection(self, collection: str, timeout: float | None = _TIMEOUT) -> bool:
        return self._client.has_collection(collection, timeout=timeout)

    async def drop_collection(self) -> None:
        await asyncio.to_thread(
            lambda: self._client.drop_collection(self._collection, timeout=_TIMEOUT)
        )

    async def ensure_ready(self) -> None:
        await asyncio.to_thread(self._ensure_ready)

    def _ensure_ready(self) -> None:
        client = self._client
        collection = self._collection
        if not self._has_collection(collection):
            schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
            schema.add_field("id", DataType.VARCHAR, max_length=128, is_primary=True)
            for field in _SCOPE_FIELDS:
                schema.add_field(field, DataType.VARCHAR, max_length=128)
            schema.add_field("payload", DataType.JSON)
            schema.add_field("dense", DataType.FLOAT_VECTOR, dim=self._dim)
            if not self._answer_cache:
                schema.add_field("sparse", DataType.SPARSE_FLOAT_VECTOR, nullable=True)
            client.create_collection(
                collection, schema=schema, consistency_level="Strong", timeout=_TIMEOUT
            )

        fields = {
            field["name"]: field
            for field in client.describe_collection(collection, timeout=_TIMEOUT)["fields"]
        }
        if int(fields.get("dense", {}).get("params", {}).get("dim", 0)) != self._dim:
            raise ValueError("Milvus collection dimension does not match the embedder")
        if not self._answer_cache and "sparse" not in fields:
            raise ValueError("Milvus chunk collection requires a sparse vector field")

        indexed = set(client.list_indexes(collection, timeout=_TIMEOUT))
        indexes = MilvusClient.prepare_index_params()
        if "dense" not in indexed:
            indexes.add_index(
                "dense",
                index_name="dense",
                index_type="HNSW",
                metric_type="COSINE",
                params={"M": 16, "efConstruction": 200},
            )
        if not self._answer_cache and "sparse" not in indexed:
            indexes.add_index(
                "sparse",
                index_name="sparse",
                index_type="SPARSE_INVERTED_INDEX",
                metric_type="IP",
            )
        for field in _SCOPE_FIELDS:
            if field not in indexed:
                indexes.add_index(field, index_name=field, index_type="INVERTED")
        if len(indexes):
            client.create_index(collection, indexes, timeout=60)
        client.load_collection(collection, timeout=60)

    def _row(self, point: VectorPoint) -> dict:
        doc_id = point.payload.get("doc_id", "") if self._answer_cache else point.payload["doc_id"]
        row = {
            "id": point.id,
            "tenant_id": point.payload["tenant_id"],
            "kb_id": point.payload["kb_id"],
            "doc_id": doc_id,
            "payload": point.payload,
            "dense": point.dense,
        }
        if not self._answer_cache:
            row["sparse"] = point.sparse or None
        return row

    async def upsert(self, points: list[VectorPoint]) -> None:
        await asyncio.to_thread(self._upsert, points)

    def _upsert(self, points: list[VectorPoint]) -> None:
        for offset in range(0, len(points), _BATCH_SIZE):
            rows = [self._row(point) for point in points[offset : offset + _BATCH_SIZE]]
            self._client.upsert(self._collection, data=rows, timeout=_TIMEOUT)

    async def delete_by_doc(self, tenant_id: str, doc_id: str) -> None:
        await asyncio.to_thread(
            self._delete, f"{_match('tenant_id', tenant_id)} and {_match('doc_id', doc_id)}"
        )

    async def delete_by_kb(self, tenant_id: str, kb_id: str) -> None:
        await asyncio.to_thread(
            self._delete, f"{_match('tenant_id', tenant_id)} and {_match('kb_id', kb_id)}"
        )

    async def delete_by_tenant(self, tenant_id: str) -> None:
        await asyncio.to_thread(self._delete, _match("tenant_id", tenant_id))

    def _delete(self, filter_expression: str) -> int:
        count = 0
        for collection in (self._collection, self._retired):
            if collection and self._has_collection(collection):
                result = self._client.delete(collection, filter=filter_expression, timeout=_TIMEOUT)
                count += result["delete_count"]
        return count

    async def delete_older_than(self, timestamp: float) -> int:
        return await asyncio.to_thread(self._delete, f'payload["at_ts"] < {timestamp}')

    async def delete_points(self, point_ids: list[str]) -> None:
        if point_ids:
            await asyncio.to_thread(self._delete_points, point_ids)

    def _delete_points(self, point_ids: list[str]) -> None:
        for offset in range(0, len(point_ids), _BATCH_SIZE):
            self._client.delete(
                self._collection, ids=point_ids[offset : offset + _BATCH_SIZE], timeout=_TIMEOUT
            )

    async def count_by_kb(self, tenant_id: str, kb_id: str) -> int:
        return await asyncio.to_thread(self._count_by_kb, tenant_id, kb_id)

    def _count_by_kb(self, tenant_id: str, kb_id: str) -> int:
        if not self._has_collection(self._collection):
            return 0
        rows = self._client.query(
            self._collection,
            filter=f"{_match('tenant_id', tenant_id)} and {_match('kb_id', kb_id)}",
            output_fields=["count(*)"],
            timeout=_TIMEOUT,
        )
        return int(rows[0]["count(*)"])

    async def scan_kb_ids(self) -> dict[tuple[str, str], int]:
        refs = await self.scan_point_refs()
        return dict(Counter((str(ref.tenant_id), str(ref.kb_id)) for ref in refs))

    async def scan_point_refs(
        self,
        *,
        collection: str | None = None,
        page_size: int = 1000,
        max_pages: int = 1000,
        timeout: int | None = 10,
        max_points: int | None = None,
    ) -> list[VectorPointRef]:
        if page_size <= 0 or max_pages <= 0:
            raise ValueError("page_size and max_pages must be positive")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be positive or None")
        if max_points is not None and max_points <= 0:
            raise ValueError("max_points must be positive or None")
        return await asyncio.to_thread(
            self._scan_point_refs,
            collection or self._collection,
            page_size,
            max_pages,
            timeout,
            max_points,
        )

    def _scan_point_refs(self, collection, page_size, max_pages, timeout, max_points):
        if not self._has_collection(collection, timeout):
            return []
        iterator = self._client.query_iterator(
            collection, batch_size=page_size, output_fields=["id", *_SCOPE_FIELDS], timeout=timeout
        )
        refs: list[VectorPointRef] = []
        try:
            for _ in range(max_pages):
                rows = iterator.next()
                if not rows:
                    return refs
                refs.extend(
                    VectorPointRef(row["id"], row["tenant_id"], row["kb_id"], row["doc_id"] or None)
                    for row in rows
                )
                if max_points is not None and len(refs) > max_points:
                    raise RuntimeError("Milvus point scan point limit exceeded")
            if iterator.next():
                raise RuntimeError("Milvus point scan page limit exceeded")
            return refs
        finally:
            iterator.close()

    async def search_dense(
        self,
        tenant_id: str | list[str],
        kb_id: str | list[str],
        vector: list[float],
        limit: int,
        *,
        payload_equals: dict[str, str | int] | None = None,
    ) -> list[SearchHit]:
        if not tenant_id or not kb_id:
            return []
        clauses = [_match("tenant_id", tenant_id), _match("kb_id", kb_id)]
        if payload_equals:
            clauses.extend(
                _match(f"payload[{json.dumps(key)}]", value)
                for key, value in payload_equals.items()
            )
        return await asyncio.to_thread(self._search, "dense", vector, " and ".join(clauses), limit)

    async def search_sparse(
        self,
        tenant_id: str | list[str],
        kb_id: str | list[str],
        sparse: dict[int, float],
        limit: int,
    ) -> list[SearchHit]:
        if not tenant_id or not kb_id or not sparse:
            return []
        scope = f"{_match('tenant_id', tenant_id)} and {_match('kb_id', kb_id)}"
        return await asyncio.to_thread(self._search, "sparse", sparse, scope, limit)

    def _search(self, field, vector, filter_expression, limit) -> list[SearchHit]:
        if not self._has_collection(self._collection):
            return []
        params = {"ef": max(64, limit)} if field == "dense" else {}
        (hits,) = self._client.search(
            self._collection,
            data=[vector],
            anns_field=field,
            filter=filter_expression,
            limit=limit,
            output_fields=["payload"],
            search_params={"params": params},
            timeout=_TIMEOUT,
        )
        return [
            SearchHit(str(hit["id"]), hit["distance"], hit["entity"]["payload"]) for hit in hits
        ]
