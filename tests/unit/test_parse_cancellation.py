import asyncio
from types import SimpleNamespace

import httpx
import pytest
from eduagents_api.routers import chat_attachments
from eduagents_core.document_recognition import mineru_client
from fastapi import HTTPException


async def _child(monkeypatch):
    started = asyncio.Event()
    original = asyncio.create_subprocess_exec
    capture = {}

    async def spawn(*args, **kwargs):
        capture["path"] = args[3]
        proc = await original(*args, **kwargs)
        capture["process"] = proc
        started.set()
        return proc

    monkeypatch.setattr(chat_attachments, "_SUBPROCESS_PARSE_CODE", "import time; time.sleep(60)")
    monkeypatch.setattr(chat_attachments.asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(chat_attachments.extract_attachment_document("test.txt", b"hello", 100))
    await started.wait()
    return task, capture


async def test_request_cancellation_terminates_real_child_and_removes_input(monkeypatch):
    from pathlib import Path
    task, capture = await _child(monkeypatch)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert capture["process"].returncode is not None
    assert not Path(capture["path"]).exists()


async def test_parser_timeout_also_terminates_real_child(monkeypatch):
    monkeypatch.setattr(chat_attachments, "get_settings", lambda: SimpleNamespace(pdf_document_timeout_seconds=.01))
    task, capture = await _child(monkeypatch)
    with pytest.raises(HTTPException) as error:
        await task
    assert error.value.status_code == 408
    assert capture["process"].returncode is not None


async def test_spawn_failure_removes_temporary_input(monkeypatch):
    from pathlib import Path
    capture = {}

    async def unavailable(*args, **kwargs):
        capture["path"] = args[3]
        raise OSError("unavailable")

    monkeypatch.setattr(chat_attachments.asyncio, "create_subprocess_exec", unavailable)
    with pytest.raises(HTTPException) as error:
        await chat_attachments.extract_attachment_document("test.txt", b"hello", 100)
    assert error.value.status_code == 503
    assert not Path(capture["path"]).exists()


@pytest.mark.parametrize("cancel", [True, False])
async def test_cancellation_or_timeout_cancels_remote_mineru_task(monkeypatch, cancel):
    waiting = asyncio.Event()
    cancelled = asyncio.Event()

    async def respond(request):
        if request.method == "POST" and request.url.path == "/v1/tasks":
            return httpx.Response(202, json={"task_id": "job", "files": [{"file_id": "f", "status": "pending"}]})
        if request.method == "POST" and request.url.path.endswith("/cancel"):
            cancelled.set()
            return httpx.Response(202, json={"status": "canceled"})
        waiting.set()
        await asyncio.Event().wait()

    original = httpx.AsyncClient
    monkeypatch.setattr(mineru_client.httpx, "AsyncClient", lambda **kw: original(
        **kw, transport=httpx.MockTransport(respond)))
    task = asyncio.create_task(mineru_client.parse_pdf_via_mineru_api(
        b"%PDF-test", api_url="http://mineru", pages=[1], timeout_seconds=1 if cancel else .01))
    await waiting.wait()
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        await task
    assert cancelled.is_set()
