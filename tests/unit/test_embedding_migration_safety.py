import argparse
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from eduagents_core.config import Settings

from scripts import reencode_milvus_embeddings as migration


@pytest.fixture
def harness(monkeypatch, tmp_path):
    source = [{"id": "child", "tenant_id": "tenant", "kb_id": "kb", "embedding_text": "current text",
               "payload": {"tenant_id": "tenant", "kb_id": "kb", "doc_id": "doc",
                           "parent_id": "parent", "heading_path": "Title", "text": "current text"}}]
    data = {}

    class Iterator:
        def __init__(self, rows):
            self.rows = rows

        def next(self):
            rows, self.rows = self.rows, []
            return rows

        def close(self):
            pass

    class Client:
        def query_iterator(self, collection, **kwargs):
            return Iterator(list(data.get(collection, {}).values()))

        def flush(self, *args, **kwargs):
            pass

    class Store:
        def __init__(self, settings, answer_cache=False):
            self._collection = settings.milvus_answer_cache_collection if answer_cache else settings.milvus_collection
            self._client = Client()

        async def collection_exists(self):
            return self._collection in data

        async def ensure_ready(self):
            data.setdefault(self._collection, {})

        async def upsert(self, points):
            for point in points:
                data[self._collection][point.id] = {"id": point.id, "payload": point.payload,
                    "dense": point.dense, **{k: point.payload[k] for k in ("tenant_id", "kb_id", "doc_id")}}

        async def search_dense(self, *args):
            return [SimpleNamespace(id="child")]

        async def search_sparse(self, *args):
            return [SimpleNamespace(id="child")]

        def close(self):
            pass

    embeddings = AsyncMock(return_value=[[0., 1.]])
    identity = {"model": "qwen3-embedding:0.6b", "digest": "installed-model", "dimension": 2}
    monkeypatch.setattr(migration, "get_settings", lambda: Settings(_env_file=None, milvus_collection="active"))
    monkeypatch.setattr(migration, "MilvusStore", Store)
    monkeypatch.setattr(migration, "_load_active_chunks", AsyncMock(side_effect=lambda: deepcopy(source)))
    monkeypatch.setattr(migration, "model_identity", AsyncMock(return_value=identity))
    monkeypatch.setattr(migration, "create_embedder", lambda settings: SimpleNamespace(
        embed_documents=embeddings, embed_queries=AsyncMock(return_value=[[0., 1.]])))
    monkeypatch.setattr(migration, "reconcile_vectors", AsyncMock(return_value=SimpleNamespace(status="ok")))
    monkeypatch.setattr(migration, "dispose_engine", AsyncMock())
    args = argparse.Namespace(target_collection="target", target_answer_cache="", model="qwen3-embedding:0.6b",
        dimension=2, milvus_uri="", ollama_url="", resume=False, journal=str(tmp_path / "journal.json"),
        receipt=str(tmp_path / "receipt.json"), batch_size=16, verbose=False, reencode_memories=False)
    return SimpleNamespace(args=args, data=data, source=source, embeddings=embeddings, identity=identity)


async def test_resume_without_journal_rejects_old_vector_ids(harness):
    harness.data["target"] = {}
    harness.args.resume = True
    with pytest.raises(ValueError, match="trusted migration journal"):
        await migration.reencode(harness.args, freeze_check=lambda: None)
    harness.embeddings.assert_not_awaited()


async def test_resume_tampered_vector_is_reencoded_and_verified(harness):
    await migration.reencode(harness.args, freeze_check=lambda: None)
    harness.data["target"]["child"]["dense"] = [1., 0.]  # valid dimensions, wrong vector
    harness.args.resume = True
    receipt = await migration.reencode(harness.args, freeze_check=lambda: None)
    assert receipt["chunks_encoded_this_run"] == 1 and receipt["chunks_reused"] == 0
    assert harness.data["target"]["child"]["dense"] == [0., 1.]


async def test_resume_verified_vectors_avoids_unnecessary_embedding(harness):
    await migration.reencode(harness.args, freeze_check=lambda: None)
    harness.args.resume = True
    harness.embeddings.reset_mock()
    receipt = await migration.reencode(harness.args, freeze_check=lambda: None)
    assert receipt["chunks_reused"] == 1
    harness.embeddings.assert_not_awaited()


async def test_resume_rejects_model_digest_or_source_changes(harness):
    await migration.reencode(harness.args, freeze_check=lambda: None)
    harness.args.resume = True
    harness.identity["digest"] = "different-weight-version"
    with pytest.raises(ValueError, match="Source corpus or model space changed"):
        await migration.reencode(harness.args, freeze_check=lambda: None)


async def test_source_change_after_embedding_never_gets_verified_receipt(harness, monkeypatch):
    changed = deepcopy(harness.source)
    changed[0]["embedding_text"] = "new message"
    monkeypatch.setattr(migration, "_load_active_chunks", AsyncMock(side_effect=[harness.source, changed]))
    with pytest.raises(RuntimeError, match="PostgreSQL changed"):
        await migration.reencode(harness.args, freeze_check=lambda: None)
    assert json.loads(open(harness.args.journal).read())["state"] != "verified"


async def test_running_writer_stops_migration_before_any_write(harness):
    def not_frozen():
        raise RuntimeError("Writer running")
    with pytest.raises(RuntimeError, match="Writer running"):
        await migration.reencode(harness.args, freeze_check=not_frozen)
    assert not harness.data


async def test_active_collection_cannot_be_migration_destination(harness):
    harness.args.target_collection = "active"
    with pytest.raises(ValueError, match="new chunk collection"):
        await migration.reencode(harness.args, freeze_check=lambda: None)
    assert not harness.data
