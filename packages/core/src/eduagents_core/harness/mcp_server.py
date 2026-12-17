"""Standard MCP transport shared by the public API and native runtime bindings.

The MCP SDK owns negotiation, tools/list, tools/call and cancellation. Domain
handlers own authorization, evidence and memory dependencies, before returning.
"""
from __future__ import annotations

import asyncio
import json
import socket
import time
from contextlib import asynccontextmanager, contextmanager

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..runtime_resources import metrics


class EducationMCP:
    def __init__(self, schemas, dispatch, authenticate, *, timeout=30, max_chars=32000, concurrency=4):
        self.schemas = {item["name"]: item for item in schemas}
        self.server = Server("suwen-education")
        self._slots = asyncio.Semaphore(concurrency)

        @self.server.list_tools()
        async def list_tools():
            return [types.Tool(name=name, description=item.get("description", ""),
                               inputSchema=item["parameters"],
                               annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False))
                    for name, item in self.schemas.items()]

        @self.server.call_tool()
        async def call_tool(name, arguments):
            started = time.monotonic()
            metrics.increment("mcp_calls")
            try:
                if name not in self.schemas:
                    raise ValueError("MCP_TOOL_DENIED")
                request = self.server.request_context.request
                identity = await authenticate(request)
                async with asyncio.timeout(timeout), self._slots:
                    result = await dispatch(identity, name, arguments)
                text = json.dumps(result, ensure_ascii=False, default=str)
                if len(text) > max_chars:
                    # Never cut JSON/evidence identities or silently return a partial result.
                    from ..gateway.base import GatewayError
                    raise GatewayError("MCP_OUTPUT_LIMIT", "缩小查询或读取范围")
                return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                            structuredContent=result if isinstance(result, dict) else None)
            except asyncio.CancelledError:
                metrics.increment("mcp_cancelled")
                raise
            except Exception as exc:
                metrics.increment("mcp_failed")
                # SDK errors must not disclose source data, SQL, credentials or provider responses.
                code = getattr(exc, "code", None) or (
                    "MCP_TIMEOUT" if isinstance(exc, TimeoutError) else "MCP_CALL_FAILED")
                return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=code)])
            finally:
                metrics.observe("mcp_call", (time.monotonic() - started) * 1000)

        self.manager = StreamableHTTPSessionManager(self.server, stateless=True, json_response=True,
                                                   max_request_body_size=256000)

        manager = self.manager

        class Endpoint:
            async def __call__(self, scope, receive, send):
                from starlette.requests import Request
                try:
                    await authenticate(Request(scope, receive))
                except Exception:
                    await JSONResponse({"error": "MCP_UNAUTHORIZED"}, status_code=401)(scope, receive, send)
                    return
                await manager.handle_request(scope, receive, send)

        @asynccontextmanager
        async def lifespan(_app):
            async with self.manager.run():
                yield

        self.app = Starlette(routes=[Route("/mcp", endpoint=Endpoint(), methods=["GET", "POST", "DELETE"])],
                             lifespan=lifespan)
        self._service_task = None
        self._stop_service = asyncio.Event()

    async def start(self):
        """Keep the SDK task group in one task even with split ASGI lifespans."""
        ready = asyncio.Event()

        async def serve():
            async with self.manager.run():
                ready.set()
                await self._stop_service.wait()

        self._service_task = asyncio.create_task(serve())
        waiter = asyncio.create_task(ready.wait())
        try:
            await asyncio.wait([waiter, self._service_task], return_when=asyncio.FIRST_COMPLETED)
            if self._service_task.done():
                await self._service_task
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def close(self):
        self._stop_service.set()
        if self._service_task:
            await self._service_task


class MCPListener:
    """A private in-process ASGI listener; no extra service or MCP subprocess."""
    def __init__(self, mcp):
        self.mcp = mcp
        self.server = self.task = self.socket = None

    async def start(self):
        import uvicorn
        self.socket = socket.socket()
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(128)
        self.socket.setblocking(False)
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}/mcp"
        self.server = uvicorn.Server(uvicorn.Config(self.mcp.app, log_level="critical", access_log=False,
                                                  lifespan="on", timeout_graceful_shutdown=5))
        # Hosting must not install process-wide handlers for each runtime.
        self.server.capture_signals = _no_signals
        self.task = asyncio.create_task(self.server.serve(sockets=[self.socket]))
        try:
            async with asyncio.timeout(10):
                while not self.server.started:
                    if self.task.done():
                        await self.task
                        raise RuntimeError("MCP startup failed")
                    await asyncio.sleep(0.01)
        except BaseException:
            await self.close()
            raise
        return self.url

    async def close(self):
        if self.server:
            self.server.should_exit = True
        if self.task:
            try:
                async with asyncio.timeout(10):
                    await asyncio.shield(self.task)
            except TimeoutError:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
        if self.socket:
            self.socket.close()


@contextmanager
def _no_signals():
    yield
