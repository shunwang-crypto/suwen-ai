"""Explicit offline source migration, using real Milvus and old local Qdrant."""
import os
from uuid import uuid4

import pytest
from eduagents_core.vectorstore.base import VectorPoint

if os.getenv("LEGACY_TESTS") != "1":
    pytest.skip("Explicit offline compatibility tests only", allow_module_level=True)
pytest.importorskip("qdrant_client")
from eduagents_core.vectorstore.qdrant_store import QdrantStore

from ..unit.test_milvus_store import milvus as milvus

pytestmark = pytest.mark.skipif(not os.getenv("EDUAGENTS_TEST_MILVUS_URI"), reason="explicit real Milvus URI required")


async def test_copy_existing_chunks_preserves_search_and_identity(milvus, tmp_path):
    from scripts.migrate_qdrant_to_milvus import copy_index

    settings, target = milvus
    source = QdrantStore(settings.model_copy(update={"vector_store_backend": "qdrant", "qdrant_local_path": str(tmp_path / "qdrant")}))
    dense = [1.0] + [0.0] * 7
    term = {4_000_000_000: 1.0}
    first = VectorPoint(
        str(uuid4()),
        dense,
        term,
        {
            "tenant_id": "a",
            "kb_id": "shared-id",
            "doc_id": "one",
            "text": "原文",
        },
    )
    second = VectorPoint(
        str(uuid4()),
        dense,
        {},
        {
            "tenant_id": "b",
            "kb_id": "shared-id",
            "doc_id": "two",
            "text": "另一租户",
        },
    )
    try:
        await source.ensure_ready()
        await source.upsert([first, second])
        assert await copy_index(source._client, settings.qdrant_collection, settings) == 2
        assert await source.count_by_kb("a", "shared-id") == 1
        with pytest.raises(ValueError, match="already exists"):
            await copy_index(source._client, settings.qdrant_collection, settings)

        assert [hit.id for hit in await target.search_sparse("a", "shared-id", "原文", 3)] == [
            first.id
        ]
        hits = await target.search_dense("b", "shared-id", dense, 3)
        assert [hit.id for hit in hits] == [second.id]
        assert hits[0].payload == second.payload
        assert await target.search_sparse("b", "shared-id", "原文", 3) == []
        assert {ref.point_id for ref in await target.scan_point_refs(page_size=1)} == {
            first.id,
            second.id,
        }

        await target.delete_by_doc("a", "one")
        assert await target.count_by_kb("a", "shared-id") == 0
        assert await target.count_by_kb("b", "shared-id") == 1
        await target.delete_by_tenant("b")
        assert await target.scan_point_refs() == []
    finally:
        source.close()

