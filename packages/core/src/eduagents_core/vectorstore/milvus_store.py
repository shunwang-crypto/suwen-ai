"""Milvus storage for course chunks and the semantic answer cache."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from threading import Lock

from pymilvus import DataType, Function, FunctionType, MilvusClient

from ..config import Settings
from ..logging import get_logger
from .base import SearchHit, VectorPoint, VectorPointRef, retrieval_text

_TIMEOUT = 15
_BATCH_SIZE = 128
_SCOPE_FIELDS = ("tenant_id", "kb_id", "doc_id")
_clients: dict[tuple[str, str], MilvusClient] = {}
_clients_lock = Lock()
TEXT_MAX_BYTES = 65535
BM25_ANALYZER = {
    "tokenizer": {"type": "jieba"},
    "filter": ["lowercase", {"type": "stop", "stop_words": [" ", "\n", "\t", "\r"]}],
}
log = get_logger("milvus")


def _match(field: str, value: str | list[str] | int) -> str:
    literal = json.dumps(value, ensure_ascii=False)
    operator = "in" if isinstance(value, list) else "=="
    return f"{field} {operator} {literal}"


class MilvusStore:
    def __init__(self, settings: Settings, *, answer_cache: bool = False) -> None:
        self._settings = settings
        self._endpoint = (settings.milvus_uri, settings.milvus_token)
        self._dim = settings.embedding_dim
        self._answer_cache = answer_cache
        self._collection = settings.milvus_collection
        self._retired = settings.retired_chunk_collection
        self._search_slots = asyncio.Semaphore(settings.retrieval_max_concurrency)
        if answer_cache:
            self._collection = settings.milvus_answer_cache_collection or self._collection + "_answers"
            if self._retired:
                self._retired += "_answers"
            if settings.milvus_answer_cache_collection:
                self._retired = None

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
        await asyncio.to_thread(self._probe, timeout)

    def _probe(self, timeout: float) -> None:
        self._settings.validate_embedding_collection(self._collection)
        client = self._client
        if self._collection in client.list_collections(timeout=timeout):
            self._validate_schema(client.describe_collection(self._collection, timeout=timeout))
            if not self._answer_cache:
                index = client.describe_index(self._collection, "sparse", timeout=timeout)
                if index.get("metric_type") != "BM25" or index.get("index_type") != "SPARSE_INVERTED_INDEX":
                    raise ValueError("Milvus sparse index must use native BM25")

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
        self._settings.validate_embedding_collection(self._collection)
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
                schema.add_field(
                    "search_text", DataType.VARCHAR, max_length=TEXT_MAX_BYTES,
                    enable_analyzer=True, analyzer_params=BM25_ANALYZER,
                )
                schema.add_field("sparse", DataType.SPARSE_FLOAT_VECTOR)
                schema.add_function(Function(
                    name="chunk_bm25", function_type=FunctionType.BM25,
                    input_field_names=["search_text"], output_field_names=["sparse"],
                ))
            client.create_collection(
                collection, schema=schema, consistency_level="Strong", timeout=_TIMEOUT
            )

        self._validate_schema(client.describe_collection(collection, timeout=_TIMEOUT))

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
                metric_type="BM25",
                params={"bm25_k1": 1.5, "bm25_b": 0.75},
            )
        elif not self._answer_cache:
            index = client.describe_index(collection, "sparse", timeout=_TIMEOUT)
            if index.get("metric_type") != "BM25" or index.get("index_type") != "SPARSE_INVERTED_INDEX":
                raise ValueError("Milvus sparse index must use native BM25")
        for field in _SCOPE_FIELDS:
            if field not in indexed:
                indexes.add_index(field, index_name=field, index_type="INVERTED")
        if len(indexes):
            client.create_index(collection, indexes, timeout=60)
        client.load_collection(collection, timeout=60)

    def _validate_schema(self, description: dict) -> None:
        fields = {
            field["name"]: field
            for field in description["fields"]
        }
        if int(fields.get("dense", {}).get("params", {}).get("dim", 0)) != self._dim:
            raise ValueError("Milvus collection dimension does not match the embedder")
        if not self._answer_cache:
            functions = description.get("functions", [])
            if "search_text" not in fields or not any(
                f.get("type") == FunctionType.BM25
                and f.get("input_field_names") == ["search_text"]
                and f.get("output_field_names") == ["sparse"] for f in functions
            ):
                raise ValueError("Legacy Milvus schema: migrate to a new native BM25 collection")
            analyzer = fields["search_text"].get("params", {}).get("analyzer_params")
            if isinstance(analyzer, str):
                analyzer = json.loads(analyzer)
            if analyzer != BM25_ANALYZER:
                raise ValueError("Milvus analyzer differs; use a versioned collection migration")

    def _row(self, point: VectorPoint) -> dict:
        self._settings.validate_embedding_collection(self._collection)
        if len(point.dense) != self._dim:
            raise ValueError(f"Chunk {point.id} dense dimension does not match the collection")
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
            text = retrieval_text(point.payload)
            size = len(text.encode("utf-8"))
            if size > TEXT_MAX_BYTES:
                raise ValueError(f"Chunk {point.id} search_text is {size} bytes; limit {TEXT_MAX_BYTES}. Split the source chunk before ingestion")
            row["search_text"] = text
        return row

    async def upsert(self, points: list[VectorPoint]) -> None:
        await asyncio.to_thread(self._upsert, points)

    def _upsert(self, points: list[VectorPoint]) -> None:
        for offset in range(0, len(points), _BATCH_SIZE):
            rows = [self._row(point) for point in points[offset : offset + _BATCH_SIZE]]
            result = self._client.upsert(self._collection, data=rows, timeout=_TIMEOUT)
            if result.get("upsert_count") != len(rows):
                raise RuntimeError("Milvus did not acknowledge the complete vector batch")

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
        if not self._has_collection(self._collection):
            return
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
        return await self._bounded_search("dense", vector, " and ".join(clauses), limit)

    async def search_sparse(
        self,
        tenant_id: str | list[str],
        kb_id: str | list[str],
        query: str,
        limit: int,
    ) -> list[SearchHit]:
        if not tenant_id or not kb_id or not query.strip():
            return []
        if self._answer_cache:
            raise ValueError("The semantic answer cache has no BM25 index")
        scope = f"{_match('tenant_id', tenant_id)} and {_match('kb_id', kb_id)}"
        return await self._bounded_search("sparse", query, scope, limit)

    async def _bounded_search(self, field, query, scope, limit):
        # A canceled to_thread call keeps running until its RPC timeout. Hold
        # the slot until the thread really exits so cancellations cannot
        # create an unbounded RPC queue.
        await self._search_slots.acquire()
        task = asyncio.create_task(asyncio.to_thread(self._search, field, query, scope, limit))
        detached = False

        def finished(done):
            self._search_slots.release()
            if not done.cancelled():
                error = done.exception()
                if detached and error is not None:
                    log.warning("canceled_milvus_rpc_failed", route=field, error_type=type(error).__name__, error=str(error))

        task.add_done_callback(finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            detached = True
            raise

    def _search(self, field, vector, filter_expression, limit) -> list[SearchHit]:
        self._settings.validate_embedding_collection(self._collection)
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
            search_params={"metric_type": "COSINE" if field == "dense" else "BM25", "params": params},
            timeout=_TIMEOUT,
        )
        return [
            SearchHit(str(hit["id"]), hit["distance"], hit["entity"]["payload"]) for hit in hits
        ]
