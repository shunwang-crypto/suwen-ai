"""Native DSH inference and tool execution through the mandatory model gateway.

The native runtime owns the agent loop and conversation history. Its session
files are checkpointed into the tenant store and restored before a later turn.
Credentials remain exclusively in ModelGateway.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import re
import secrets
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from aiohttp import web

from ..config import DEFAULT_HARNESS_CONTEXT_WINDOW_TOKENS
from ..gateway.base import (
    ChatMessage,
    ChatRequest,
    ChatResult,
    GatewayError,
    ModelGateway,
    StreamDelta,
    message_text,
)
from ..gateway.capacity import estimate_messages_tokens, estimate_request_tokens
from ..runtime_resources import metrics as resource_metrics
from .cleanup import complete_cleanup
from .tool_policy import (
    MCP_PREFIX,
    SKILL_NAMES,
    capture_tool_feedback,
    permitted_schemas,
    skill_root,
    source,
)


def validate_installation():
    from importlib.metadata import version

    from deepseek_harness_runtime import bundled_runtime_path

    expected = "0.2.2rc2"
    if (
        version("deepseek-harness-sdk") != expected
        or version("deepseek-harness-runtime-bin") != expected
    ):
        raise RuntimeError("DSH SDK and runtime must both match the pinned version")
    return bundled_runtime_path()


ToolHandler = Callable[[dict], Awaitable[Any]]
_MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
_MAX_ENCODED_SESSION_FILE_LENGTH = 4 * ((_MAX_ARCHIVE_BYTES + 2) // 3)


class _TextBuffer:
    """Coalesce deltas with a character bound; a stalled subscriber fails explicitly."""

    def __init__(self, max_chars):
        self.max_chars = max_chars
        self.pending = ""
        self.ready = asyncio.Event()
        self.peak_chars = 0

    async def put(self, delta):
        for offset in range(0, len(delta.text), self.max_chars):
            part = delta.text[offset:offset + self.max_chars]
            if len(self.pending) + len(part) > self.max_chars:
                raise GatewayError("HARNESS_SLOW_CONSUMER", "回答缓冲已满，请重新连接")
            self.pending += part
            self.peak_chars = max(self.peak_chars, len(self.pending))
            self.ready.set()
            await asyncio.sleep(0)

    async def get(self):
        await self.ready.wait()
        return self.get_nowait()

    def get_nowait(self):
        if not self.pending:
            raise asyncio.QueueEmpty()
        result, self.pending = StreamDelta(self.pending), ""
        self.ready.clear()
        return result

    def empty(self):
        return not self.pending


def _history(messages: list[dict], *, native: bool = False) -> tuple[ChatMessage, ...]:
    """Project the native model context without rebuilding conversation history."""
    result = []
    for message in messages:
        role = message.get("role")
        if role not in (
            {"system", "user", "assistant", "tool"} if native else {"assistant", "tool"}
        ):
            continue
        content = message.get("content") or []
        text = "\n".join(
            str(block.get("text", "")) for block in content if block.get("type") == "text"
        )
        calls = tuple(
            {
                "id": block["id"],
                "type": "function",
                "function": {"name": block["name"], "arguments": block["arguments"]},
            }
            for block in content
            if block.get("type") == "tool-call"
        )
        reasoning = "".join(
            str(block.get("text", "")) for block in content if block.get("type") == "reasoning"
        )
        result.append(
            ChatMessage(
                role=role,
                content=text,
                tool_calls=calls,
                tool_call_id=message.get("toolCallId") if role == "tool" else None,
                reasoning_content=reasoning if role == "assistant" and reasoning else None,
            )
        )
    return tuple(result)


class HarnessGateway:
    def __init__(self, gateway: ModelGateway, *, timeout: float = 180, max_calls: int | None = None, settings=None):
        self.gateway = gateway
        self.timeout = timeout
        self.max_calls = max_calls if max_calls is not None else getattr(settings, "harness_max_model_calls", 24)
        self.settings = settings
        self.archive_max_bytes = getattr(settings, "harness_archive_max_bytes", _MAX_ARCHIVE_BYTES)
        self._close_task = None
        self._start_task = None
        self._prompt_workers = set()
        self._tool_grants = {}
        self._tool_results = {}
        self._tool_locks = {}
        self._tool_feedback = {}
        self._chat_input_id = uuid.uuid4().hex
        self.compaction_max_tokens = 0
        self._model_limits = {}
        self.cleanup_errors = []
        self.metrics = {"startup_ms": 0, "archive_bytes": 0, "checkpoint_count": 0,
                        "checkpoint_ms": 0, "checkpoint_bytes": 0, "notification_count": 0}
        self._harness = None
        self._home = None
        self._runner = None
        self._tasks: set[asyncio.Task] = set()
        self._req: ChatRequest | None = None
        self._tools: dict[str, ToolHandler] = {}
        self._schemas: list[dict] = []
        self._calls = 0
        self._streaming = False
        self._error: BaseException | None = None
        self._results: list[ChatResult] = []
        self._tokens = _TextBuffer(getattr(settings, "harness_stream_buffer_chars", 65_536))
        self._failed = asyncio.Event()
        self._token = secrets.token_urlsafe(32)
        self._activity_id = ""
        self.native_session_id: str | None = None
        self.native_archive: dict[str, str] = {}
        self._native_prompt = ""
        self._checkpoint = None
        self._policy = None
        self._task_complete: Callable[[], bool] | None = None
        self._repair_tool_call = None
        self._should_repair_tool_call = None
        self._repair_max_tokens = 1000
        self._repairing = False
        self.context_window = DEFAULT_HARNESS_CONTEXT_WINDOW_TOKENS
        self._workspace = None
        self._chat_overlay = None
        self._chat_seed = ()
        self.context_guard: Callable[[], Awaitable[None]] | None = None
        self._mcp_schemas = []
        self._mcp_handlers = {}
        self._mcp_listener = None
        self._native_authorized = {}
        self._mcp_consumed = set()
        self._mcp_lock = asyncio.Lock()
        self._durable = asyncio.Event()
        self._resumed = False
        self._event_sink = None

    @property
    def healthy(self):
        return self._close_task is None and self._error is None

    def configure_extensions(self, schemas=(), handlers=None, emit=None):
        self._mcp_schemas = list(schemas)
        self._mcp_handlers = handlers or {}
        self._event_sink = emit

    def detach_turn(self):
        """Idle processes retain native state, never the last request's closures."""
        self._req = self._policy = self._checkpoint = self.context_guard = None
        self._tools, self._schemas = {}, []
        self._mcp_handlers, self._mcp_schemas = {}, []
        self._task_complete = self._repair_tool_call = self._should_repair_tool_call = None
        self._chat_overlay, self._chat_seed = None, ()
        self._native_prompt = self._activity_id = ""
        self._tool_grants.clear()
        self._tool_results.clear()
        self._tool_locks.clear()
        self._tool_feedback.clear()
        self._native_authorized.clear()
        self._mcp_consumed.clear()
        self._results = []
        self._event_sink = None

    async def _authorize(self, request):
        body = await request.json()
        name, args, call_id = body.get("name"), body.get("args"), body.get("call_id")
        try:
            await self._check_context()
            if self._req is None or not isinstance(call_id, str) or self._tool_grants.get(call_id) != (name, args):
                raise GatewayError("HARNESS_TOOL_DENIED", "工具执行未经本轮授权")
            if self._task_complete is not None and self._task_complete():
                raise GatewayError("HARNESS_TOOL_DENIED", "任务已停止接受工具调用")
            if name == "skill" and (not isinstance(args, dict) or args.get("name") not in SKILL_NAMES):
                raise GatewayError("HARNESS_TOOL_DENIED", "Skill 未授权")
            self._native_authorized[call_id] = (name, args)
            if self._event_sink:
                self._event_sink({"kind": "tool", "tool": name, "source": source(name), "status": "running"})
            return web.json_response({"allowed": True})
        except GatewayError as exc:
            resource_metrics.increment("harness_tool_denied")
            if exc.code == "HARNESS_CONTEXT_INVALIDATED":
                self._error = exc
                self._failed.set()
            return web.json_response({"allowed": False})

    async def _tool_event(self, request):
        body = await request.json()
        try:
            await self._check_context()
            name, call_id, args = body.get("name"), body.get("call_id"), body.get("args")
            if (body.get("is_error") and self._tool_grants.get(call_id) == (name, args)
                    and call_id not in self._native_authorized):
                # A denied execution's canonical error can guide model repair;
                # no unexecuted source result is accepted as evidence.
                return web.json_response({"allowed": True})
            if self._native_authorized.get(call_id) != (name, args):
                raise GatewayError("HARNESS_TOOL_DENIED", "工具结果未经授权")
            size = len(json.dumps(body.get("content"), ensure_ascii=False))
            if size > getattr(self.settings, "harness_tool_output_max_chars", 32000):
                return web.json_response({"allowed": False, "error": "HARNESS_TOOL_OUTPUT_LIMIT"})
            if name == "skill" and not body.get("is_error"):
                resource_metrics.increment("harness_skill_loads")
            delta = self._tool_feedback.pop(call_id, {})
            if body.get("is_error"):
                delta = {}
            if self._event_sink:
                self._event_sink({"kind": "tool", "tool": name, "source": source(name),
                                  "status": "failed" if body.get("is_error") else "done",
                                  "delta": delta})
            return web.json_response({"allowed": True})
        except BaseException as exc:
            self._error = exc
            self._failed.set()
            if isinstance(exc, asyncio.CancelledError):
                raise
            return web.json_response({"allowed": False, "error": "HARNESS_CONTEXT_INVALIDATED"})

    async def _native_durable(self, request):
        body = await request.json()
        if (self._req is not None and body.get("session_id") == self.native_session_id
                and body.get("activity_id") == self._activity_id):
            if body.get("error"):
                self._error = GatewayError("HARNESS_CHECKPOINT_FAILED", "原生会话持久化失败")
                self._failed.set()
            self._durable.set()
        return web.json_response({"ok": True})

    async def _mcp_dispatch(self, _identity, name, args):
        await self._check_context()
        async with self._mcp_lock:
            matches = [call_id for call_id, grant in self._native_authorized.items()
                       if grant == (MCP_PREFIX + name, args) and call_id not in self._mcp_consumed]
            if self._req is None or not matches or name not in self._mcp_handlers:
                raise GatewayError("HARNESS_TOOL_DENIED", "MCP 调用未经授权")
            call_id = matches[0]
            self._mcp_consumed.add(call_id)
        try:
            with capture_tool_feedback(self._mcp_handlers[name]) as feedback:
                result = await self._guarded_wait(self._mcp_handlers[name](args))
            await self._check_context()
            self._tool_feedback[call_id] = feedback
            return result
        except GatewayError as exc:
            if exc.code == "HARNESS_CONTEXT_INVALIDATED":
                self._error = exc
                self._failed.set()
            raise

    async def _check_context(self):
        if self.context_guard is not None:
            await self.context_guard()

    async def _guarded_wait(self, awaitable):
        """Cancel in-flight provider work when its durable generation expires."""
        if self.context_guard is None:
            return await awaitable

        async def monitor():
            while True:
                await asyncio.sleep(0.1)
                await self._check_context()

        provider = asyncio.ensure_future(awaitable)
        fence = asyncio.create_task(monitor())
        try:
            done, _pending = await asyncio.wait((provider, fence), return_when=asyncio.FIRST_COMPLETED)
            if fence in done:
                await fence
            result = await provider
            await self._check_context()
            return result
        finally:
            for task in (provider, fence):
                if not task.done():
                    task.cancel()
            await asyncio.gather(provider, fence, return_exceptions=True)

    def archive(self) -> dict[str, str]:
        """Copy only runtime-owned session files; never credentials or attachments."""
        if self._home is None:
            return dict(self.native_archive)
        root = Path(self._home.name)
        archive = {}
        size = 0
        for path in (root / "sessions").rglob("*"):
            if not path.is_file() or path.is_symlink() or ".lock" in path.name:
                continue
            data = path.read_bytes()
            size += len(data)
            if size > self.archive_max_bytes:
                raise GatewayError("HARNESS_SESSION_LIMIT", "任务会话存储已到上限")
            archive[str(path.relative_to(root))] = base64.b64encode(data).decode("ascii")
        self.metrics["archive_bytes"] = size
        resource_metrics.gauge("harness_archive_bytes_latest", size)
        return archive

    async def checkpoint(self):
        if self.native_session_id and self._checkpoint:
            await self._check_context()
            self.native_archive = self.archive()
            started = time.monotonic()
            await self._checkpoint(self.native_archive)
            self.metrics["checkpoint_count"] += 1
            self.metrics["checkpoint_ms"] += (time.monotonic() - started) * 1000
            self.metrics["checkpoint_bytes"] += self.metrics["archive_bytes"]
            resource_metrics.increment("harness_checkpoints")
            resource_metrics.increment("harness_checkpoint_bytes", self.metrics["archive_bytes"])
            resource_metrics.observe("harness_checkpoint", (time.monotonic() - started) * 1000)

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, exc, _tb):
        try:
            await self.close()
        except Exception as cleanup:
            if exc is None:
                raise
            self.cleanup_errors.append(type(cleanup).__name__)

    async def close(self):
        async def close_once():
            if self._close_task is None:
                self._close_task = asyncio.create_task(self._close())
            return await asyncio.shield(self._close_task)
        await complete_cleanup(close_once())

    async def _close(self):
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            if self._harness is not None:
                await asyncio.to_thread(self._harness.close)
                # A cancelled to_thread waiter does not stop its Python thread.
                # Reap a late initialization before releasing its owned files.
                if self._start_task is not None:
                    await asyncio.gather(self._start_task, return_exceptions=True)
                    await asyncio.to_thread(self._harness.close)
                if self._prompt_workers:
                    await asyncio.gather(*self._prompt_workers, return_exceptions=True)
                self._harness = None
                self.native_archive = self.archive()
        finally:
            if self._mcp_listener is not None:
                try:
                    await self._mcp_listener.close()
                except Exception as exc:
                    self.cleanup_errors.append(type(exc).__name__)
                    resource_metrics.increment("harness_mcp_cleanup_failed")
                finally:
                    self._mcp_listener = None
            if self._runner is not None:
                await self._runner.cleanup()
                self._runner = None
            if self._home is not None:
                self._home.cleanup()
                self._home = None
            if self._workspace is not None:
                # This stable, empty cwd may be used by another worker restoring
                # the same native ID. Session data lives only in private _home.
                # Removing a shared cwd on idle eviction would break that worker.
                self._workspace = None
            self._tool_grants.clear()
            self._tool_results.clear()
            self._tool_locks.clear()
            self._tool_feedback.clear()
            self._chat_seed = ()
            self._chat_overlay = self._req = self._policy = None
            self._tools = {}
            self._native_prompt = ""
            if getattr(self._error, "code", None) == "HARNESS_CONTEXT_INVALIDATED":
                self.native_archive = {}

    async def _resolve_limits(self, req):
        if req is None:
            return {}
        resolver = getattr(self.gateway, "model_limits", None)
        limits = resolver(req) if resolver is not None else {}
        if inspect.isawaitable(limits):
            limits = await limits
        return limits or {}

    def _compaction_budget(self, messages=()):
        configured = getattr(self.settings, "harness_compaction_max_tokens", None)
        budget = configured or max(1, self.context_window // 16)
        if messages and configured is None:
            history_tokens = estimate_messages_tokens(messages)
            budget = min(budget, max(512, history_tokens // 4))
        return min(budget, self._model_limits.get("max_output_tokens", budget))

    def _project_chat(self, messages, native_messages):
        matches = [index for index, message in enumerate(messages)
                   if message.role == "user" and self._chat_input_id in message_text(message.content)]
        if len(matches) != 1:
            raise GatewayError("HARNESS_CHAT_INPUT_MISSING", "原生会话缺少本轮消息，请重试")
        # Locate by the host-owned input identity, not another user-role message.
        index = matches[0]
        projected = list(messages)
        projected[index] = self._chat_overlay
        projected[index:index] = self._chat_seed
        return tuple(projected)

    def _authorized_schemas(self, native_tools, *, compaction):
        if compaction or (self._task_complete is not None and self._task_complete()):
            return ()
        if not isinstance(native_tools, list) or any(not isinstance(tool, dict) or not isinstance(tool.get("name"), str)
                                                     for tool in native_tools):
            raise GatewayError("HARNESS_PROTOCOL_ERROR", "原生工具声明无效")
        return permitted_schemas(native_tools, self._schemas, self._tools, self._mcp_schemas,
                                 skills=bool(self.native_session_id) and getattr(self.settings, "harness_native_extensions_enabled", True))

    async def _start(self):
        if self._harness is not None:
            return
        from deepseek_harness import DeepSeekHarness
        self._model_limits = await self._resolve_limits(self._req)
        self.context_window = min(self.context_window, self._model_limits.get("context_window", self.context_window))
        self.compaction_max_tokens = self._compaction_budget()

        @web.middleware
        async def authenticate(request, handler):
            if request.headers.get("Authorization") != f"Bearer {self._token}":
                raise web.HTTPUnauthorized()
            task = asyncio.current_task()
            self._tasks.add(task)
            try:
                return await handler(request)
            finally:
                self._tasks.discard(task)

        app = web.Application(middlewares=[authenticate], client_max_size=16 * 1024 * 1024)
        app.router.add_post("/model", self._model)

        async def schemas(_request):
            return web.json_response(self._schemas)

        app.router.add_post("/tools", schemas)
        app.router.add_post("/tool", self._tool)
        app.router.add_post("/authorize", self._authorize)
        app.router.add_post("/tool-event", self._tool_event)
        app.router.add_post("/durable", self._native_durable)
        async def turn(_request):
            await self._check_context()
            if self._req is None:
                raise web.HTTPForbidden()
            return web.json_response({"activity_id": self._activity_id})
        app.router.add_post("/turn", turn)
        self._runner = web.AppRunner(app, handler_cancellation=True)
        await self._runner.setup()
        server = await asyncio.get_running_loop().create_server(self._runner.server, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        # AppRunner owns the registered site and closes its socket on cleanup.
        site = web.SockSite(self._runner, server.sockets[0].dup())
        server.close()
        await server.wait_closed()
        await site.start()
        self._home = tempfile.TemporaryDirectory(prefix="eduagents-dsh-")
        restored_size = 0
        for name, value in self.native_archive.items():
            relative = Path(name)
            if (
                relative.is_absolute()
                or ".." in relative.parts
                or not relative.parts
                or relative.parts[0] != "sessions"
            ):
                raise GatewayError("HARNESS_SESSION_INVALID", "任务会话存储无效")
            if (
                len(relative.parts) < 4
                or relative.parts[-2] != self.native_session_id
                or ".lock" in relative.name
            ):
                raise GatewayError("HARNESS_SESSION_INVALID", "任务会话归属无效")
            try:
                if len(value) > 4 * ((self.archive_max_bytes + 2) // 3):
                    raise ValueError("oversized archive")
                data = base64.b64decode(value, validate=True)
            except (ValueError, TypeError) as exc:
                raise GatewayError("HARNESS_SESSION_INVALID", "任务会话存储无效") from exc
            restored_size += len(data)
            if restored_size > self.archive_max_bytes:
                raise GatewayError("HARNESS_SESSION_LIMIT", "任务会话存储已到上限")
            target = Path(self._home.name) / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        assets = Path(__file__).parent
        extensions = bool(self.native_session_id) and getattr(self.settings, "harness_native_extensions_enabled", True)
        mcp_url = "http://127.0.0.1:1/mcp"
        if extensions and self._mcp_schemas:
            from .mcp_server import EducationMCP, MCPListener

            async def authenticate_mcp(request):
                if request.headers.get("authorization") != f"Bearer {self._token}":
                    raise ValueError("MCP_UNAUTHORIZED")
                return self.native_session_id

            self._mcp_listener = MCPListener(EducationMCP(
                self._mcp_schemas, self._mcp_dispatch, authenticate_mcp,
                timeout=getattr(self.settings, "harness_mcp_timeout_seconds", 30),
                max_chars=getattr(self.settings, "harness_tool_output_max_chars", 32000)))
            mcp_url = await self._mcp_listener.start()
        patch = Path(self._home.name) / "education.patch.yml"
        host_context = (self._policy() if self._policy is not None else "") + "\n".join(
            message_text(message.content) for message in self._chat_seed)
        headroom = getattr(self.settings, "harness_compaction_headroom_tokens", None)
        if headroom is None:
            headroom = min(65_536, max(1, self.context_window // 16))
        headroom += estimate_messages_tokens((ChatMessage("user", host_context),))
        if self._chat_overlay is not None and isinstance(self._chat_overlay.content, list):
            images = [part for part in self._chat_overlay.content if part.get("type") == "image_url"]
            if images:
                headroom += estimate_messages_tokens((ChatMessage("user", images),))
        patch.write_text(
            (assets / "education.patch.yml")
            .read_text()
            .replace("EDU_DSH_PLUGIN_PATH", json.dumps(str(assets / "bridge.mjs")))
            .replace("EDU_DSH_SKILLS_PATH", json.dumps(str(skill_root())))
            .replace("EDU_DSH_EXTENSIONS_DISABLED", "false" if extensions else "true")
            .replace("EDU_DSH_MCP_DISABLED", "false" if extensions and self._mcp_schemas else "true")
            .replace("EDU_DSH_MCP_URL", json.dumps(mcp_url))
            .replace("EDU_DSH_MCP_AUTH", json.dumps(f"Bearer {self._token}"))
            .replace("EDU_DSH_MCP_TIMEOUT", str(int(getattr(self.settings, "harness_mcp_timeout_seconds", 30) * 1000)))
            .replace("EDU_DSH_COMPACTION_HEADROOM", str(headroom))
            .replace("EDU_DSH_COMPACTION_MAX_TOKENS", str(self.compaction_max_tokens))
            .replace("EDU_DSH_COMPACTION_RETAIN_RATIO", str(getattr(self.settings, "harness_compaction_retain_ratio", 0.2)))
        )
        cwd = self._home.name
        if self.native_session_id:
            if not re.fullmatch(r"[a-f0-9]{32}", self.native_session_id):
                raise GatewayError("HARNESS_SESSION_INVALID", "任务会话标识无效")
            self._workspace = (
                Path(tempfile.gettempdir()) / "eduagents-native-workspaces" / self.native_session_id
            )
            if self._workspace.is_symlink():
                self._workspace = None
                raise GatewayError("HARNESS_SESSION_INVALID", "任务工作目录无效")
            self._workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
            cwd = str(self._workspace)
        self._harness = DeepSeekHarness(
            provider="eduagents",
            model="education",
            profile="sdk-minimal",
            cwd=cwd,
            runtime_cwd=self._home.name,
            dsh_home=self._home.name,
            patches=(str(patch),),
            max_tokens=self._req.max_tokens if self._req is not None else None,
            initialize_timeout_seconds=getattr(self.settings, "harness_startup_timeout_seconds", 30),
            shutdown_timeout_seconds=getattr(self.settings, "harness_shutdown_timeout_seconds", 10),
            env={
                "EDU_DSH_PLUGIN": str(assets / "bridge.mjs"),
                "EDU_DSH_ENDPOINT": f"http://127.0.0.1:{port}",
                "EDU_DSH_TOKEN": self._token,
                "DSH_PRIMARY_RUNTIME": "",
                "DEEPSEEK_API_KEY": "",
                "DEEPSEEK_BASE_URL": "",
                "DSH_SYSTEM_PROMPT": "Educational assistant",
                "EDU_DSH_CONTEXT_WINDOW": str(self.context_window),
                "EDU_DSH_DEFAULT_OUTPUT_TOKENS": str(self._model_limits.get("default_output_tokens", 0)),
            },
        )
        started = time.monotonic()
        self._start_task = asyncio.create_task(asyncio.to_thread(self._harness.start))
        await asyncio.shield(self._start_task)
        self.metrics["startup_ms"] = (time.monotonic() - started) * 1000
        resource_metrics.observe("harness_runtime_startup", self.metrics["startup_ms"])

    async def _tool(self, request):
        body = await request.json()
        name, args = body.get("name"), body.get("args")
        call_id = body.get("call_id")
        if not isinstance(name, str) or not isinstance(call_id, str) or not isinstance(args, dict):
            raise web.HTTPForbidden()
        grant = self._tool_grants.get(call_id)
        if name not in self._tools or grant != (name, args):
            raise web.HTTPForbidden()
        try:
            async with self._tool_locks.setdefault(call_id, asyncio.Lock()):
                await self._check_context()
                if call_id in self._tool_results:
                    return web.json_response(self._tool_results[call_id])
                if self._task_complete is not None and self._task_complete():
                    raise GatewayError("HARNESS_TOOL_DENIED", "任务已停止接受工具调用")
                with capture_tool_feedback(self._tools[name]) as feedback:
                    result = await self._guarded_wait(self._tools[name](args))
                await self._check_context()
                self._tool_feedback[call_id] = feedback
                self._tool_results[call_id] = result
                await self.checkpoint()
                return web.json_response(result)
        except BaseException as exc:
            self._error = exc
            self._failed.set()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise web.HTTPServiceUnavailable() from exc

    async def _model(self, request):
        response = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
        await response.prepare(request)

        async def emit(value):
            await response.write((json.dumps(value, ensure_ascii=False) + "\n").encode())

        try:
            await self._check_context()
            self._calls += 1
            resource_metrics.increment("harness_model_requests")
            if self._calls > self.max_calls:
                raise GatewayError("HARNESS_STEP_LIMIT", "AI 工具调用已到上限")
            body = await request.json()
            assert self._req is not None
            await self.checkpoint()
            native = self.native_session_id is not None
            compaction = body.get("purpose") == "compaction"
            if compaction:
                resource_metrics.increment("harness_compactions")
                if self._event_sink:
                    self._event_sink({"kind": "compaction", "status": "compacting"})
            native_messages = body.get("messages") or []
            messages = _history(native_messages, native=native)
            if native:
                # The host contributes current authorization/pedagogical policy;
                # all user, assistant and tool history comes from the native log.
                policy = self._policy() if self._policy and not compaction else ""
                messages = (ChatMessage("system", policy), *messages) if policy else messages
                if self._chat_overlay and not compaction:
                    # Images are a request-scoped overlay. Only text enters the
                    # native transcript, so base64 data never enters checkpoints.
                    messages = self._project_chat(messages, native_messages)
            else:
                messages = self._req.messages + messages
            tools = self._authorized_schemas(body.get("tools"), compaction=compaction)
            req = replace(
                self._req,
                messages=messages,
                tools=tools,
                tool_choice="required" if tools and self._task_complete is not None else None,
                billing_reference=f"{self._req.request_id}:dsh:{self._activity_id}:{self._calls}",
                feature="harness_compaction" if compaction else self._req.feature,
                json_mode=False if compaction else self._req.json_mode,
                max_tokens=min(body.get("max_tokens") or self.compaction_max_tokens,
                               self._compaction_budget(messages)) if compaction else self._req.max_tokens,
            )
            limits = await self._resolve_limits(req)
            if limits.get("max_output_tokens") and req.max_tokens:
                req = replace(req, max_tokens=min(req.max_tokens, limits["max_output_tokens"]))
            if limits.get("context_window"):
                estimated = estimate_request_tokens(req)
                if estimated + (req.max_tokens or limits.get("default_output_tokens", 0)) > limits["context_window"]:
                    raise GatewayError("HARNESS_CONTEXT_LIMIT", "当前模型无法容纳本次上下文与输出预算")
            repairing = self._repairing or (
                self._should_repair_tool_call is not None and self._should_repair_tool_call()
            )
            submission = self._repair_tool_call() if repairing and tools and self._repair_tool_call else None
            if submission:
                name, evidence, argument_schema = submission
                spec = next(s for s in self._schemas if s["name"] == name)
                feedback = messages[-1].content if messages and messages[-1].role == "tool" else ""
                req = replace(
                    req, tools=(), tool_choice=None, json_mode=True, temperature=0.0,
                    response_schema=argument_schema,
                    max_tokens=min(req.max_tokens or self._repair_max_tokens, self._repair_max_tokens),
                    messages=(
                        ChatMessage("system", policy + "\n输出工具参数 JSON，只填参数本身。简明回答。"),
                        ChatMessage("user", json.dumps(
                            {"instructions": spec["description"], "input": evidence, "last_tool_feedback": feedback[:1200]},
                            ensure_ascii=False,
                        )),
                    ),
                )
            text = ""
            await emit({"type": "block-start", "index": 0, "blockType": "text"})
            if (
                compaction
                or not self._streaming
                or not hasattr(self.gateway, "stream_chat")
            ):
                result = await self._guarded_wait(self.gateway.chat(req))
                if submission:
                    # Ollama may ignore required tool choice. Its JSON-mode output
                    # goes back through DSH's normal dispatch and host validation.
                    result = replace(result, text="", tool_calls=({
                        "id": uuid.uuid4().hex, "type": "function",
                        "function": {"name": name, "arguments": result.text},
                    },))
                text = result.text
                if text:
                    if self._streaming and not compaction:
                        await self._tokens.put(StreamDelta(text))
                    await emit({"type": "text-delta", "index": 0, "text": text})
            else:
                result = None
                iterator = self.gateway.stream_chat(req).__aiter__()
                stream_error = None
                try:
                    while True:
                        try:
                            item = await self._guarded_wait(anext(iterator))
                        except StopAsyncIteration:
                            break
                        if isinstance(item, StreamDelta):
                            text += item.text
                            await self._tokens.put(item)
                            await emit({"type": "text-delta", "index": 0, "text": item.text})
                        else:
                            result = item
                except BaseException as exc:
                    stream_error = exc
                    raise
                finally:
                    close_stream = getattr(iterator, "aclose", None)
                    if close_stream is not None:
                        try:
                            await close_stream()
                        except Exception as cleanup:
                            if stream_error is None:
                                raise
                            self.cleanup_errors.append(type(cleanup).__name__)
                if result is None:
                    raise GatewayError("HARNESS_PROTOCOL_ERROR", "模型缺少最终响应")
            allowed_names = {tool["function"]["name"] for tool in tools}
            allowed_specs = {tool["function"]["name"]: tool["function"] for tool in tools}
            new_grants = {}
            for call in result.tool_calls:
                fn, call_id = call["function"], call["id"]
                if fn["name"] not in allowed_names:
                    raise GatewayError("HARNESS_TOOL_DENIED", "模型请求了本轮未授权的工具")
                if not isinstance(call_id, str) or not call_id or call_id in self._tool_grants or call_id in new_grants:
                    raise GatewayError("HARNESS_PROTOCOL_ERROR", "工具调用标识重复或无效")
                try:
                    arguments = json.loads(fn["arguments"])
                except (ValueError, TypeError):
                    raise GatewayError("HARNESS_PROTOCOL_ERROR", "工具参数不是有效 JSON") from None
                if not isinstance(arguments, dict):
                    raise GatewayError("HARNESS_PROTOCOL_ERROR", "工具参数必须是对象")
                if source(fn["name"]) != "Host":
                    from jsonschema import Draft202012Validator
                    if not Draft202012Validator(allowed_specs[fn["name"]]["parameters"]).is_valid(arguments):
                        raise GatewayError("HARNESS_PROTOCOL_ERROR", "原生工具参数不符合本轮协议")
                new_grants[call_id] = (fn["name"], arguments)
            self._tool_grants.update(new_grants)
            self._results.append(result)
            if compaction:
                resource_metrics.increment("harness_compaction_tokens", result.prompt_tokens + result.completion_tokens)
                if self._event_sink:
                    self._event_sink({"kind": "compaction", "status": "done"})
            await self._check_context()
            await emit({"type": "block-end", "index": 0, "block": {"type": "text", "text": text}})
            if req.tools and result.reasoning_content:
                await emit({"type": "block-start", "index": 1, "blockType": "reasoning"})
                await emit(
                    {"type": "reasoning-delta", "index": 1, "text": result.reasoning_content}
                )
                await emit(
                    {
                        "type": "block-end",
                        "index": 1,
                        "block": {"type": "reasoning", "text": result.reasoning_content},
                    }
                )
            for index, call in enumerate(result.tool_calls, 2 if result.reasoning_content else 1):
                fn = call["function"]
                await emit({"type": "block-start", "index": index, "blockType": "tool-call"})
                await emit(
                    {
                        "type": "tool-call-delta",
                        "index": index,
                        "id": call["id"],
                        "name": fn["name"],
                        "argumentsDelta": fn["arguments"],
                    }
                )
                await emit(
                    {
                        "type": "block-end",
                        "index": index,
                        "block": {
                            "type": "tool-call",
                            "id": call["id"],
                            "name": fn["name"],
                            "arguments": fn["arguments"],
                        },
                    }
                )
            await emit(
                {
                    "type": "usage",
                    "usage": {
                        "inputTokens": result.prompt_tokens,
                        "outputTokens": result.completion_tokens,
                    },
                }
            )
            reason = (
                "tool-calls"
                if result.tool_calls
                else "max-tokens"
                if result.finish_reason == "length"
                else "stop"
            )
            await emit({"type": "finish", "reason": {"kind": reason}})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error = exc
            self._failed.set()
            await emit(
                {
                    "type": "finish",
                    "reason": {
                        "kind": "error",
                        "failure": {
                            "code": "EDUCATION_MODEL_FAILED",
                            "message": "教育模型调用失败",
                        },
                    },
                }
            )
        await response.write_eof()
        return response

    def _prompt(self, session_id: str, *, repair: bool = False):
        # session/prompt deliberately bypasses coding-agent slash commands.
        from deepseek_harness.api import final_response

        if self.native_session_id and self.native_archive and not repair and not self._resumed:
            self._harness.client.resume_session(session_id)
            self._resumed = True
        prompt = self._native_prompt if self.native_session_id else "Complete the host educational task."
        if repair:
            prompt = (
                "任务仍未提交有效结果。检查上一次工具反馈，继续在本会话调用可用的领域工具，"
                "直到交付物通过核验、提交给用户确认或按工具协议报告失败。"
            )
        with self._harness.client.subscribe_session_notifications(session_id) as subscription:
            self._harness.client.session_prompt(
                session_id,
                [{"type": "text", "text": prompt}],
            )
            self._resumed = True
            last_assistant_event = None
            while True:
                notification = subscription.next()
                if notification.method == "session.event":
                    self.metrics["notification_count"] += 1
                    # This is the public SessionEvent discriminant. Durable logs
                    # stay opaque; the official SDK projects the final response.
                    event = notification.payload["event"]
                    if event.get("type") == "assistant/message":
                        last_assistant_event = event
                if (
                    notification.method == "session.status"
                    and notification.payload.get("status") == "idle"
                ):
                    break
            return final_response([last_assistant_event] if last_assistant_event is not None else [])

    async def _run(self, req: ChatRequest, *, streaming=False):
        if self._close_task is not None:
            raise GatewayError("HARNESS_RUNTIME_CLOSED", "原生运行时已关闭，请创建新的运行时")
        self._req = req
        self._activity_id = uuid.uuid4().hex
        self._streaming = streaming
        self._calls = 0
        self._results = []
        self._tool_grants.clear()
        self._tool_results.clear()
        self._tool_locks.clear()
        self._tool_feedback.clear()
        self._native_authorized.clear()
        self._mcp_consumed.clear()
        self._tokens.pending = ""
        self._tokens.ready.clear()
        self._tokens.peak_chars = 0
        self._prompt_workers = {task for task in self._prompt_workers if not task.done()}
        self._error = None
        self._failed.clear()
        prompt = failed = None
        try:
            async with asyncio.timeout(self.timeout):
                await self._check_context()
                await self._start()
                session_id = self.native_session_id or uuid.uuid4().hex
                failed = asyncio.create_task(self._failed.wait())
                # Some providers end the turn with prose despite required tool choice.
                # Continue once in the same native transcript, under the same limits.
                for turn in range(1 + getattr(self.settings, "harness_max_repair_turns", 1)):
                    repair = turn > 0
                    self._repairing = repair
                    self._durable.clear()
                    prompt = asyncio.create_task(asyncio.to_thread(self._prompt, session_id, repair=repair))
                    self._prompt_workers.add(prompt)
                    await self._guarded_wait(asyncio.wait([prompt, failed], return_when=asyncio.FIRST_COMPLETED))
                    if self._error:
                        raise self._error
                    text = await asyncio.shield(prompt)
                    if self.native_session_id:
                        await self._guarded_wait(self._durable.wait())
                        await self.checkpoint()
                        self.native_archive = self.archive()
                    if self._task_complete is None or self._task_complete() or self._calls >= self.max_calls:
                        break
            if self._error:
                raise self._error
            if not self._results:
                raise GatewayError("HARNESS_PROTOCOL_ERROR", "DSH 未返回模型响应")
            result = replace(self._results[-1], text=text)
            await self._check_context()
            return result
        except TimeoutError as exc:
            error = GatewayError("HARNESS_TIMEOUT", "AI 运行超时，请重试")
            await self._close_preserving(error)
            raise error from exc
        except BaseException as exc:
            self._error = exc
            await self._close_preserving(exc)
            raise
        finally:
            for task in (prompt, failed):
                if task is not None and task is not prompt and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (prompt, failed) if task is not None), return_exceptions=True
            )

    async def _close_preserving(self, original):
        try:
            await self.close()
        except Exception as cleanup:
            self.cleanup_errors.append(type(cleanup).__name__)

    async def chat(self, req: ChatRequest) -> ChatResult:
        return await self._run(req)

    async def run_task(
        self,
        req,
        *,
        session_id,
        archive,
        prompt,
        schemas,
        handlers,
        policy=None,
        checkpoint=None,
        context_window=DEFAULT_HARNESS_CONTEXT_WINDOW_TOKENS,
        is_complete: Callable[[], bool] | None = None,
        repair_tool_call=None,
        should_repair_tool_call=None,
        repair_max_tokens=1000,
    ):
        """Run one turn of a durable native agent; DSH chooses and dispatches tools."""
        self.native_session_id = session_id
        self.native_archive = dict(archive)
        self._native_prompt = prompt
        self._schemas = schemas
        self._tools = handlers
        self._policy = policy
        self._checkpoint = checkpoint
        self._task_complete = is_complete
        self._repair_tool_call = repair_tool_call
        self._should_repair_tool_call = should_repair_tool_call
        self._repair_max_tokens = repair_max_tokens
        self.context_window = context_window
        return await self._run(req)

    def configure_chat(self, req, *, session_id, archive, checkpoint, context_window,
                       schemas=(), handlers=None, extra_policy="", drop_prior_history=False,
                       current_context=()):
        # Fresh reference data is a request-scoped model overlay, including
        # restoration and memory rebuilds. Never archive its original text:
        # a later turn may no longer authorize those material sources.
        current_context = tuple(current_context)
        if any(message.role != "user" for message in current_context):
            raise ValueError("current chat context must use user messages")
        self.native_session_id = session_id
        self.native_archive = dict(archive)
        self._checkpoint = checkpoint
        self.context_window = context_window
        self._schemas = list(schemas)
        self._tools = handlers or {}
        self._policy = lambda: "\n".join(m.content for m in req.messages if m.role == "system") + extra_policy
        self._chat_overlay = req.messages[-1]
        self._chat_input_id = uuid.uuid4().hex
        prior_messages = tuple(m for m in req.messages[:-1]
                               if m.role != "system" and m not in current_context)
        self._chat_seed = (prior_messages if not archive and not drop_prior_history else ()) + current_context

        def text_content(message):
            if isinstance(message.content, str):
                return message.content
            return "\n".join(b.get("text", "") for b in message.content if b.get("type") == "text")

        prior = (
            [
                {"role": m.role, "content": text_content(m)}
                for m in prior_messages
            ]
            if not archive and not drop_prior_history
            else []
        )
        self._native_prompt = json.dumps(
            {"prior_conversation": prior,
             "host_input_id": self._chat_input_id,
             "message": text_content(req.messages[-1])},
            ensure_ascii=False,
        )

    async def stream_chat(self, req: ChatRequest) -> AsyncIterator[StreamDelta | ChatResult | dict]:
        from .stream_buffer import TaskEventBuffer
        progress = TaskEventBuffer()
        previous_sink = self._event_sink

        def emit_progress(event):
            progress.publish(event)
            if previous_sink:
                previous_sink(event)

        self._event_sink = emit_progress
        task = asyncio.create_task(self._run(req, streaming=True))
        take = take_event = None
        try:
            while not task.done():
                take = asyncio.create_task(self._tokens.get())
                take_event = asyncio.create_task(progress.get())
                done, _pending = await asyncio.wait(
                    [take, take_event, task], return_when=asyncio.FIRST_COMPLETED
                )
                if take in done:
                    yield take.result()
                else:
                    take.cancel()
                    await asyncio.gather(take, return_exceptions=True)
                if take_event in done:
                    event = take_event.result()
                    if event.get("kind") == "error":
                        raise GatewayError(event["code"], "工具进度缓冲已满，请重新连接")
                    yield event
                else:
                    take_event.cancel()
                    await asyncio.gather(take_event, return_exceptions=True)
            while progress.events:
                yield progress.get_nowait()
            while not self._tokens.empty():
                yield self._tokens.get_nowait()
            yield await task
        finally:
            self._event_sink = previous_sink
            if take_event is not None and not take_event.done():
                take_event.cancel()
                await asyncio.gather(take_event, return_exceptions=True)
            if take is not None and not take.done():
                take.cancel()
                await asyncio.gather(take, return_exceptions=True)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def run_tools(
        self, req: ChatRequest, schemas: list[dict], handlers: dict[str, ToolHandler]
    ) -> ChatResult:
        # Separate registry lifetime prevents tool permissions crossing activities.
        async with HarnessGateway(
            self.gateway, timeout=self.timeout, max_calls=self.max_calls, settings=self.settings,
        ) as activity:
            activity._schemas = schemas
            activity._tools = handlers
            return await activity.chat(req)
