"""Bounded local resource behavior; no external providers."""
import asyncio
import io
import time
import zipfile
from types import SimpleNamespace

import httpx
import pytest
from eduagents_api import security
from eduagents_api.evals_ingest import validate_golden_path
from eduagents_api.routers.chat_attachments import validate_attachment_file
from eduagents_api.routers.chat_stream import _cache_write_current
from eduagents_core.config import Settings
from eduagents_core.storage import LocalStorage
from eduagents_core.storage_minio import MinioStorage
from eduagents_core.tools.web_search import TavilySearch, WebSearchInvalidQuery
from fastapi import HTTPException


async def test_search_lru_ttl_and_result_limits(monkeypatch):
    from eduagents_core.tools import web_search

    original_client = httpx.AsyncClient
    requests = []
    def response(request):
        import json
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"results": [{"title": "a"}]})
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original_client(transport=httpx.MockTransport(response), **kw))
    now = 0
    monkeypatch.setattr(web_search.time, "monotonic", lambda: now)
    search = TavilySearch(Settings(_env_file=None, tavily_api_key="test", web_search_cache_entries=3))
    for index in range(20):
        await search.search(str(index), max_results=1000)
    assert len(search._cache) == 3
    assert requests[-1]["max_results"] == 20
    now = 901
    await search.search("new")
    assert len(search._cache) == 1
    with pytest.raises(WebSearchInvalidQuery):
        await search.search("x" * 4001)


@pytest.mark.parametrize("prefix", ["", ".", "../", "/", "a/../b"])
async def test_storage_rejects_unsafe_deletion(tmp_path, prefix):
    storage = LocalStorage(tmp_path)
    await storage.save("a/file", b"retained")
    with pytest.raises(ValueError):
        await storage.delete_prefix(prefix)
    assert await storage.load("a/file") == b"retained"
    remote = MinioStorage.__new__(MinioStorage)
    with pytest.raises(ValueError):
        await remote.delete_prefix(prefix)


async def test_streamed_storage_and_prefix_neighbors(tmp_path):
    storage = LocalStorage(tmp_path / "objects")
    source = tmp_path / "source"
    source.write_bytes(b"x" * (3 * 1024 * 1024))
    await storage.save_file("a/file", source)
    await storage.save("ab/file", b"neighbor")
    blocks = [block async for block in storage.iter_bytes("a/file")]
    assert len(blocks) == 3 and max(map(len, blocks)) <= 1024 * 1024
    await storage.delete_prefix("a")
    assert await storage.load("ab/file") == b"neighbor"
    called = []
    remote = MinioStorage.__new__(MinioStorage)
    remote._bucket = "test"
    remote._client = SimpleNamespace(list_objects=lambda *a, **kw: called.append(kw["prefix"]) or [])
    await remote.delete_prefix("a")
    assert called == ["a/"]


async def test_storage_rejects_symlink_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        await LocalStorage(root).save("link/secret", b"x")


def test_office_bomb_is_rejected_before_attachment_parse():
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "types")
        z.writestr("word/document.xml", "x" * (1024 * 1024))
    with pytest.raises(HTTPException) as rejected:
        validate_attachment_file("source.docx", archive.getvalue(), vision_enabled=False)
    assert rejected.value.detail == "UNSAFE_OFFICE_ARCHIVE"


async def test_password_work_does_not_block_event_loop(monkeypatch):
    def slow(*args):
        time.sleep(.12)
        return "hash"
    monkeypatch.setattr(security, "hash_password", slow)
    task = asyncio.create_task(security.async_hash_password("data"))
    beats = 0
    while not task.done():
        await asyncio.sleep(.01)
        beats += 1
    assert await task == "hash" and beats >= 5


def test_eval_golden_cannot_escape_or_follow_external_symlink(tmp_path, monkeypatch):
    import eduagents_api.evals_ingest as ingest
    monkeypatch.setattr(ingest, "repo_root", lambda: tmp_path)
    (tmp_path / "eval").mkdir()
    (tmp_path / "eval/golden.jsonl").write_text('{}\n')
    assert validate_golden_path("eval/golden.jsonl") == "eval/golden.jsonl"
    for invalid in ("../secret.jsonl", "/etc/passwd", "eval/missing.jsonl"):
        with pytest.raises(ValueError):
            validate_golden_path(invalid)
    (tmp_path / "secret.jsonl").write_text("secret")
    (tmp_path / "eval/link.jsonl").symlink_to(tmp_path / "secret.jsonl")
    with pytest.raises(ValueError):
        validate_golden_path("eval/link.jsonl")


@pytest.mark.parametrize("change", ["memory", "dependency", "profile", "grant", "unchanged"])
async def test_cache_write_rechecks_context_and_grants(monkeypatch, change):
    import eduagents_api.routers.chat_stream as stream
    snapshot = {"enabled": True, "has_memories": False, "revision": 1}
    async def memory_snapshot(identity):
        return {**snapshot, "has_memories": change == "memory"}
    async def grants(*args, **kwargs):
        return change != "grant"
    monkeypatch.setattr(stream, "cache_sources_current", grants)
    c = SimpleNamespace(settings=Settings(_env_file=None), ctx=SimpleNamespace(user_id="user", tenant_id="user"),
        runtime=SimpleNamespace(deps=SimpleNamespace(memory=SimpleNamespace(snapshot=memory_snapshot))),
        kb_ids=["kb"], kb_versions={"kb": 1}, owner_ids=["user"])
    state = {"_memory_dependencies": {"id": 1}} if change == "dependency" else {"profile_summary": "data"} if change == "profile" else {}
    from eduagents_core.education.prompts import load_prompt_bundle
    state["_prompt_bundle"] = load_prompt_bundle(c.settings.education_prompt_version).identity
    assert await _cache_write_current(c, state, [], snapshot) == (change == "unchanged")


def test_cache_space_fences_old_and_changed_policies(monkeypatch):
    import hashlib

    import eduagents_core.cache.answer_cache as cache

    settings = Settings(_env_file=None, embedding_mode="live")
    old = hashlib.sha256(f"kb-source-review-v3:{settings.embedding_mode}:{settings.embedding_model}:{settings.embedding_dim}:{settings.standard_model}".encode()).hexdigest()[:16]
    first = cache.AnswerCache(settings)._space
    assert first != old
    monkeypatch.setattr(cache, "load_prompt_bundle", lambda _: SimpleNamespace(identity={"sha256":"changed-policy"}))
    assert cache.AnswerCache(settings)._space != first


@pytest.mark.parametrize('transfer', ['length', 'chunked_json', 'chunked_multipart'])
async def test_request_body_limit_precedes_decoding_and_spooling(transfer):
    from eduagents_api.middleware import RequestBodyLimitMiddleware, RequestContextMiddleware
    from fastapi import FastAPI, Request

    app = FastAPI()
    completed = []
    @app.post('/upload')
    async def upload(request: Request):
        if request.headers.get('content-type', '').startswith('multipart/'):
            async with request.form() as form:
                data = await form['file'].read()
        else:
            data = await request.body()
        completed.append(len(data))
        return {'bytes':len(data)}
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(RequestBodyLimitMiddleware, max_bytes=512)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        assert (await client.post('/upload', content=b'normal')).status_code == 200
        if transfer == 'length':
            response = await client.post('/upload', content=b'x' * 600)
        else:
            data = b'x' * 700
            headers = {}
            if transfer == 'chunked_multipart':
                data = b'--test\r\nContent-Disposition: form-data; name="file"; filename="large.txt"\r\n\r\n' + data + b'\r\n--test--\r\n'
                headers = {'content-type':'multipart/form-data; boundary=test'}
            async def blocks():
                yield data[:300]
                yield data[300:]
            response = await client.post('/upload', content=blocks(), headers=headers)
        assert response.status_code == 413 and response.json()['code'] == 'REQUEST_TOO_LARGE'
        assert completed == [6]


def test_production_disallows_explicit_unlimited_resource_uploads():
    with pytest.raises(RuntimeError, match="finite positive limit"):
        security.assert_production_secrets(Settings(_env_file=None, app_env="prod", jwt_secret="x"*48, gateway_mode="live", max_learning_resource_mb=0))
