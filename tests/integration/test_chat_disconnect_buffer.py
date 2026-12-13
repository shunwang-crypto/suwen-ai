import asyncio
import socket
import uuid

import httpx
import uvicorn
from eduagents_api.db import tenant_session
from eduagents_api.models import ChatMessage
from eduagents_core.gateway.base import ChatResult, StreamDelta
from sqlalchemy import select

from .conftest import requires_services
from .test_insights_flow import _register_login

pytestmark = requires_services


async def test_browser_tcp_disconnect_keeps_bounded_producer_and_persists_answer(client):
    app = client._transport.app
    user, headers = await _register_login(client, "bounded-chat-disconnect")
    started, finished = asyncio.Event(), asyncio.Event()
    text = "受控模型回答。" * 4000

    class Model:
        async def stream_chat(self, request):
            started.set()
            for offset in range(0, len(text), 1000):
                await asyncio.sleep(0.003)
                yield StreamDelta(text[offset:offset + 1000])
            yield ChatResult(text, "controlled-model", request.tier.value, 10, 20, 0, 0, "stub")
            finished.set()

    original = app.state.gateway
    app.state.gateway = Model()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_level="error"))
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as browser:
            async with browser.stream("POST", "/api/chat", headers=headers,
                                      json={"message": "解释导数定义", "mode": "fast"}) as response:
                assert response.status_code == 200
                session_id = uuid.UUID(response.headers["X-Chat-Session-ID"])
                await asyncio.wait_for(started.wait(), 10)
            # Close the real TCP subscriber before the controlled model ends.
            await asyncio.wait_for(finished.wait(), 10)
        for _ in range(100):
            async with tenant_session(user) as session:
                answer = await session.scalar(select(ChatMessage.content).where(
                    ChatMessage.session_id == session_id, ChatMessage.role == "assistant"))
            if answer is not None:
                break
            await asyncio.sleep(0.02)
        assert answer == text
    finally:
        app.state.gateway = original
        server.should_exit = True
        await asyncio.wait_for(serving, 10)
        sock.close()
