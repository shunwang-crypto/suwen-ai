from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from eduagents_core.config import Settings
from eduagents_core.embedding.providers import embed_queries_compat
from eduagents_core.vectorstore.milvus_store import MilvusStore

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_env_example_loads_cleanly_in_default_and_ollama_modes(monkeypatch):
    env_example = REPO_ROOT / ".env.example"
    for key in (
        "EMBEDDING_MODE",
        "EMBEDDING_MODEL",
        "OLLAMA_EMBEDDING_MODEL",
        "MILVUS_COLLECTION",
        "MILVUS_ANSWER_CACHE_COLLECTION",
    ):
        monkeypatch.delenv(key, raising=False)

    stub_settings = Settings(_env_file=env_example)
    assert stub_settings.embedding_mode == "stub"
    assert stub_settings.embedding_model == "Qwen/Qwen3-Embedding-0.6B"
    assert stub_settings.ollama_embedding_model == "qwen3-embedding:0.6b"

    ollama_settings = Settings(_env_file=env_example, embedding_mode="ollama")
    assert ollama_settings.embedding_mode == "ollama"
    assert ollama_settings.ollama_embedding_model == "qwen3-embedding:0.6b"
    assert ollama_settings.embedding_model == "qwen3-embedding:0.6b"
    assert ollama_settings.embedding_dim == 1024
    assert (
        ollama_settings.milvus_collection
        == "eduagents_chunks_bm25_v2_ollama_qwen3_emb_06b_v1"
    )


def test_qwen_rejects_bge_chunk_or_cache_collection():
    for field in ("milvus_collection", "milvus_answer_cache_collection"):
        with pytest.raises(ValueError, match="different vector spaces"):
            Settings(_env_file=None, embedding_mode="ollama", **{field: "course_ollama_bge_m3_v1"})


def test_conflicting_explicit_embedding_models_fail_instead_of_overriding_rollback():
    with pytest.raises(ValueError, match="conflicts"):
        Settings(_env_file=None, embedding_mode="ollama", embedding_model="qwen3-embedding:0.6b",
                 ollama_embedding_model="bge-m3:latest")


def test_explicit_model_and_versioned_collection_match():
    settings = Settings(_env_file=None, embedding_mode="ollama", embedding_model="bge-m3:latest",
                        milvus_collection="course_ollama_bge_m3_v2")
    assert settings.embedding_model == "bge-m3:latest"
    assert settings.milvus_collection == "course_ollama_bge_m3_v2"


def test_model_copy_cannot_bypass_milvus_space_guard():
    settings = Settings(_env_file=None, embedding_mode="ollama")
    store = MilvusStore(settings.model_copy(update={"milvus_collection": "course_ollama_bge_m3_v1"}))
    with pytest.raises(ValueError, match="different vector spaces"):
        store._ensure_ready()
    with pytest.raises(ValueError, match="different vector spaces"):
        store._search("dense", [0.] * 1024, "", 1)


def test_empty_retired_setting_does_not_derive_old_milvus_collection():
    settings = Settings(_env_file=None, embedding_mode="ollama", milvus_retired_collection="")
    assert settings.retired_chunk_collection is None


async def test_compat_does_not_repeat_a_request_after_internal_type_error():
    method = AsyncMock(side_effect=TypeError("error after provider call"))
    with pytest.raises(TypeError):
        await embed_queries_compat(SimpleNamespace(embed_queries=method), ["query"], instruction="task")
    method.assert_awaited_once()
