"""Copy a frozen Milvus chunk index to a versioned BM25 or rollback IP index.

Never drops a collection or calls an embedder. Freeze API, worker, cron and
maintenance writers before calling this script, and keep them stopped through
validation and configuration cutover. Counts alone cannot prove a consistent
copy: every ID, scope, payload and dense vector is verified as well.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import struct
import subprocess
from pathlib import Path

from eduagents_core.config import get_settings
from eduagents_core.vectorstore.base import VectorPoint, retrieval_text
from eduagents_core.vectorstore.milvus_store import MilvusStore
from pymilvus import DataType, MilvusClient

FIELDS = ["id", "tenant_id", "kb_id", "doc_id", "payload", "dense"]
BATCH_SIZE = 128
MAX_PAGES = 10000
DEFAULT_RPC_TIMEOUT = 120.0


def rows(client, collection, *, rpc_timeout=DEFAULT_RPC_TIMEOUT):
    iterator = client.query_iterator(
        collection, batch_size=BATCH_SIZE, output_fields=FIELDS, timeout=rpc_timeout
    )
    try:
        for _ in range(MAX_PAGES):
            batch = iterator.next()
            if not batch:
                return
            yield batch
        raise RuntimeError("Migration scan limit exceeded")
    finally:
        iterator.close()


def identity(row):
    # Milvus persists float32. Compare that representation without rounding
    # text, formulas, metadata, versions or arbitrary payload properties.
    vector = [float(v) for v in row["dense"]]
    data = json.dumps(
        [row[k] for k in FIELDS[:-1]], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(data + struct.pack(f"<{len(vector)}f", *vector)).hexdigest()


def manifest(client, collection, *, rpc_timeout=DEFAULT_RPC_TIMEOUT):
    result = {}
    for batch in rows(client, collection, rpc_timeout=rpc_timeout):
        for row in batch:
            if row["id"] in result:
                raise RuntimeError("Duplicate ID in migration scan")
            result[row["id"]] = identity(row)
    return result


def create_legacy(client, collection, dimension, *, answer_cache=False):
    """Create the rollback IP schema or its independent dense-only cache."""
    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("id", DataType.VARCHAR, max_length=128, is_primary=True)
    for field in FIELDS[1:4]:
        schema.add_field(field, DataType.VARCHAR, max_length=128)
    schema.add_field("payload", DataType.JSON)
    schema.add_field("dense", DataType.FLOAT_VECTOR, dim=dimension)
    if not answer_cache:
        schema.add_field("sparse", DataType.SPARSE_FLOAT_VECTOR, nullable=True)
    indexes = MilvusClient.prepare_index_params()
    indexes.add_index(
        "dense",
        index_name="dense",
        index_type="HNSW",
        metric_type="COSINE",
        params={"M": 16, "efConstruction": 200},
    )
    if not answer_cache:
        indexes.add_index(
            "sparse", index_name="sparse", index_type="SPARSE_INVERTED_INDEX", metric_type="IP"
        )
    for field in FIELDS[1:4]:
        indexes.add_index(field, index_name=field, index_type="INVERTED")
    client.create_collection(collection, schema=schema, consistency_level="Strong", timeout=30)
    client.create_index(collection, indexes, timeout=60)
    client.load_collection(collection, timeout=60)


def copy_answer_cache(client, source, destination, dimension, *, rpc_timeout=DEFAULT_RPC_TIMEOUT):
    """Preserve a dense-only answer cache for code that derives its name."""
    if not client.has_collection(source) or client.has_collection(destination):
        raise ValueError("Answer cache source must exist and destination must be new")
    description = client.describe_collection(source)
    fields = {f["name"]: f for f in description["fields"]}
    if (
        description.get("functions")
        or "sparse" in fields
        or int(fields["dense"]["params"]["dim"]) != dimension
    ):
        raise ValueError("Expected an independent dense-only answer cache with the same dimension")
    client.load_collection(source, timeout=60)
    before = manifest(client, source, rpc_timeout=rpc_timeout)
    create_legacy(client, destination, dimension, answer_cache=True)
    for batch in rows(client, source, rpc_timeout=rpc_timeout):
        client.upsert(destination, data=batch, timeout=rpc_timeout)
    if (
        manifest(client, destination, rpc_timeout=rpc_timeout) != before
        or manifest(client, source, rpc_timeout=rpc_timeout) != before
    ):
        raise RuntimeError("Answer cache copy differs; keep writers stopped")
    return {"source": source, "target": destination, "points": len(before), "metric": "COSINE"}


def copy_frozen(
    settings,
    source_collection,
    *,
    rollback=False,
    freeze_check=lambda: None,
    rpc_timeout=DEFAULT_RPC_TIMEOUT,
):
    if not math.isfinite(rpc_timeout) or rpc_timeout <= 0:
        raise ValueError("Migration RPC timeout must be finite and positive")
    target = MilvusStore(settings)
    client, destination = target._client, target._collection
    if source_collection.endswith("_answers") or destination.endswith("_answers"):
        raise ValueError("Semantic answer cache collections must not be migrated as chunks")
    if source_collection == destination or client.has_collection(destination):
        raise ValueError("Choose a new versioned destination collection")
    if not client.has_collection(source_collection):
        raise ValueError("Source collection does not exist")
    description = client.describe_collection(source_collection)
    fields = {f["name"]: f for f in description["fields"]}
    if not set(FIELDS) <= fields.keys() or "sparse" not in fields:
        raise ValueError("Source is not a chunk collection")
    if int(fields["dense"]["params"]["dim"]) != settings.embedding_dim:
        raise ValueError(
            "Dense dimension differs; reuse requires the same model and embedding space"
        )
    freeze_check()
    client.load_collection(source_collection, timeout=60)
    client.flush(source_collection, timeout=60)
    # Build the fingerprint and preflight in one scan, avoiding a second full
    # transfer of dense vectors across a remote Milvus connection.
    before = {}
    max_text_bytes = 0
    for batch in rows(client, source_collection, rpc_timeout=rpc_timeout):
        for row in batch:
            if row["id"] in before:
                raise RuntimeError("Duplicate ID in migration scan")
            before[row["id"]] = identity(row)
            payload = row["payload"]
            if any(row[k] != payload.get(k) or not row[k] for k in FIELDS[1:4]):
                raise ValueError(f"Chunk {row['id']} has inconsistent scope metadata")
            if not all(math.isfinite(float(v)) for v in row["dense"]):
                raise ValueError(f"Chunk {row['id']} has invalid dense vector")
            max_text_bytes = max(max_text_bytes, len(retrieval_text(payload).encode()))
            if not rollback:
                target._row(VectorPoint(row["id"], row["dense"], payload=payload))
    if rollback:
        from eduagents_core.embedding.sparse import Bm25SparseEncoder

        encoder = Bm25SparseEncoder()
        create_legacy(client, destination, settings.embedding_dim)
    else:
        target._ensure_ready()
    for batch in rows(client, source_collection, rpc_timeout=rpc_timeout):
        freeze_check()
        data = []
        for row in batch:
            if identity(row) != before.get(row["id"]):
                raise RuntimeError("Source changed during migration; keep writers stopped")
            if rollback:
                text = "\n".join(
                    str(row["payload"].get(k) or "")
                    for k in ("context_prefix", "heading_path", "text")
                )
                data.append({**row, "sparse": encoder.encode_document(text) or None})
            else:
                data.append(
                    target._row(VectorPoint(row["id"], row["dense"], payload=row["payload"]))
                )
        client.upsert(destination, data=data, timeout=rpc_timeout)
    client.flush(destination, timeout=60)
    actual = manifest(client, destination, rpc_timeout=rpc_timeout)
    freeze_check()
    if actual != before or manifest(client, source_collection, rpc_timeout=rpc_timeout) != before:
        raise RuntimeError(
            "Source or destination differs; keep original configuration and writers stopped"
        )
    digest = hashlib.sha256(json.dumps(sorted(before.items())).encode()).hexdigest()
    return {
        "status": "verified",
        "source": source_collection,
        "target": destination,
        "points": len(before),
        "manifest_sha256": digest,
        "max_search_text_bytes": max_text_bytes,
        "dense_embedding_calls": 0,
        "mode": "rollback-ip" if rollback else "native-bm25",
        "rpc_timeout_seconds": rpc_timeout,
    }


def assert_frozen(containers, pids, offline):
    if not containers and not pids and not offline:
        raise ValueError(
            "Provide stopped writer containers/PIDs, or --offline-source for an isolated immutable copy"
        )
    for name in containers:
        running = subprocess.check_output(
            ["docker", "inspect", "--format", "{{.State.Running}}", name], text=True
        ).strip()
        if running != "false":
            raise RuntimeError(f"Writer container {name} is still running")
    for pid in pids:
        if pid <= 0:
            raise ValueError("Writer PIDs must be positive")
        if os.path.exists(f"/proc/{pid}"):
            raise RuntimeError(f"Writer process {pid} still exists")


async def run(args):
    if args.answer_cache_source and not args.rollback:
        raise ValueError(
            "Forward migration pins the existing answer cache; copying is only needed for old-code rollback"
        )
    settings = get_settings().model_copy(
        update={
            "vector_store_backend": "milvus",
            "milvus_uri": args.uri,
            "milvus_collection": args.target,
            "milvus_retired_collection": "",
            "embedding_dim": args.dimension,
        }
    )

    def check():
        assert_frozen(args.writer_container, args.writer_pid, args.offline_source)

    try:
        report = await asyncio.to_thread(
            copy_frozen,
            settings,
            args.source,
            rollback=args.rollback,
            freeze_check=check,
            rpc_timeout=args.rpc_timeout,
        )
        if args.answer_cache_source:
            check()
            report["answer_cache"] = await asyncio.to_thread(
                copy_answer_cache,
                MilvusStore(settings)._client,
                args.answer_cache_source,
                args.target + "_answers",
                args.dimension,
                rpc_timeout=args.rpc_timeout,
            )
            check()
        args.receipt.parent.mkdir(parents=True, exist_ok=True)
        args.receipt.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(report, ensure_ascii=False))
    finally:
        MilvusStore(settings).close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uri", default="http://127.0.0.1:19530")
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--dimension", type=int, default=1024)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument(
        "--rpc-timeout",
        type=float,
        default=DEFAULT_RPC_TIMEOUT,
        help="Per batch scan/upsert RPC timeout in seconds (default: 120)",
    )
    parser.add_argument(
        "--rollback",
        action="store_true",
        help="Copy current data into a new legacy IP collection before reverting code",
    )
    parser.add_argument(
        "--answer-cache-source",
        help="During rollback, copy the dense-only cache to TARGET_answers for the old code",
    )
    parser.add_argument("--writer-container", action="append", default=[])
    parser.add_argument("--writer-pid", type=int, action="append", default=[])
    parser.add_argument(
        "--offline-source",
        action="store_true",
        help="Source is an isolated immutable copy with no attached application writers",
    )
    asyncio.run(run(parser.parse_args()))
