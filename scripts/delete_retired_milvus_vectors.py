"""Delete explicitly named retired collections while protecting current data.

Stop all application/maintenance writers before execution. There is no implicit
collection discovery or backup. Only the names supplied by the operator are removed.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from eduagents_core.config import get_settings
from eduagents_core.vectorstore.milvus_store import MilvusStore

try:
    from scripts.migrate_milvus_bm25 import assert_frozen, manifest
except ModuleNotFoundError:
    from migrate_milvus_bm25 import assert_frozen, manifest


async def delete_retired(settings, collections, confirmation, *, freeze_check):
    if confirmation != settings.milvus_collection:
        raise ValueError("Confirm the exact current collection before removing retired data")
    current = MilvusStore(settings)
    cache = MilvusStore(settings, answer_cache=True)
    protected = {current._collection, cache._collection}
    if not collections or protected.intersection(collections):
        raise ValueError("Only explicit retired names are allowed; current chunks/cache are protected")
    try:
        await asyncio.to_thread(freeze_check)
        if not await current.collection_exists():
            raise ValueError("Current collection must exist before deleting old vectors")
        await current.ensure_ready()
        client = current._client
        descriptions = [client.describe_collection(n) for n in protected if client.has_collection(n)]
        for name in collections:
            if client.has_collection(name):
                description = client.describe_collection(name)
                if description.get("collection_id") is None and not description.get("collection_name"):
                    raise ValueError("Cannot identify retired collection safely")
                if any(description.get("collection_id") is not None
                       and description.get("collection_id") == p.get("collection_id")
                       or description.get("collection_name") in protected for p in descriptions):
                    raise ValueError("An alias resolves to protected current data")
        before = {n: await asyncio.to_thread(manifest, client, n) for n in protected
                  if client.has_collection(n)}
        removed = []
        for name in dict.fromkeys(collections):
            await asyncio.to_thread(freeze_check)
            if client.has_collection(name):
                stats = client.get_collection_stats(name)
                await asyncio.to_thread(client.drop_collection, name, timeout=120)
                removed.append({"collection": name, "reported_rows_before": stats.get("row_count")})
            if client.has_collection(name):
                raise RuntimeError("Retired collection still exists after removal")
        after = {n: await asyncio.to_thread(manifest, client, n) for n in before}
        if before != after:
            raise RuntimeError("Current collection changed during cleanup; investigate before restarting writers")
        await asyncio.to_thread(freeze_check)
        return {"status": "verified", "removed": removed,
                "current_collections": {n: {"points": len(rows), "manifest_sha256": hashlib.sha256(
                    json.dumps(sorted(rows.items())).encode()).hexdigest()} for n, rows in after.items()},
                "backup_created": False}
    finally:
        current.close()
        cache.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", action="append", required=True)
    parser.add_argument("--confirm-current-collection", required=True)
    parser.add_argument("--writer-container", action="append", required=True)
    parser.add_argument("--writer-pid", action="append", type=int, default=[])
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    def check():
        assert_frozen(args.writer_container, args.writer_pid, False)
    receipt = asyncio.run(delete_retired(get_settings(), args.collection,
        args.confirm_current_collection, freeze_check=check))
    args.receipt.parent.mkdir(parents=True, exist_ok=True)
    args.receipt.write_text(json.dumps(receipt, indent=2))
    print(json.dumps(receipt))


if __name__ == "__main__":
    main()
