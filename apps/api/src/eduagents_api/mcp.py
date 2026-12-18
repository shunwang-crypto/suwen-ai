"""Public independently authenticated Streamable HTTP MCP endpoint."""
import asyncio
import time
from collections import OrderedDict

from eduagents_core.education.mcp import capabilities, read_schemas
from eduagents_core.education.toolkit import EducationTools, schema
from eduagents_core.gateway.base import GatewayError
from eduagents_core.harness.mcp_server import EducationMCP
from eduagents_core.harness.task import TaskRecord
from fastapi.security import HTTPAuthorizationCredentials

from .deps import api_rate_limited, current_user
from .learning_data import LearningData


def create_public_mcp(app, settings):
    records = OrderedDict()
    lock = asyncio.Lock()

    async def authenticate(request):
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            raise ValueError("MCP_UNAUTHORIZED")
        return await current_user(request, HTTPAuthorizationCredentials(
            scheme="Bearer", credentials=header[7:]), settings)

    async def dispatch(ctx, name, args):
        runtime = getattr(app.state, "harness", None)
        if runtime is None:
            raise GatewayError("MCP_UNAVAILABLE", "教育服务未启动")
        from starlette.requests import Request
        request = Request({"type": "http", "app": app, "headers": []})
        await api_rate_limited(request, ctx, settings)
        data = LearningData(redis=app.state.redis, settings=settings)
        # Per-client transient evidence registry, not a second durable agent/session.
        key = (str(ctx.user_id), ctx.jti)
        async with lock:
            now = time.monotonic()
            for old in [key for key, value in records.items() if now - value[1] > 300 and not value[2].locked()]:
                records.pop(old)
            if key not in records and len(records) >= 64:
                candidate = next((old for old, value in records.items() if not value[2].locked()), None)
                if candidate is None:
                    raise GatewayError("MCP_CAPACITY", "MCP 客户端容量已满")
                records.pop(candidate)
            record, _, client_lock = records.pop(key, (TaskRecord(status="running"), now, asyncio.Lock()))
            records[key] = (record, now, client_lock)
        async with client_lock:
            record.state.update(user_id=str(ctx.user_id), tenant_id=str(ctx.tenant_id))
            # Refresh the full authorized catalog rather than pinning the first
            # observation forever. Task-bound native scopes remain pinned.
            record.state.pop("kb_ids", None)
            courses, _ = await data.authorized_courses(record.state)
            record.state.update(kb_ids=[str(course.id) for course in courses],
                                owner_ids=list({str(course.tenant_id) for course in courses}))
            deps = runtime.deps
            tools = EducationTools(deps, record, lambda _event: None)
            tools.add_memory_search()
            tools.add_evidence_tools(kb=True, web=False)
            _, handlers = capabilities(tools)
            if name in {item["name"] for item in read_schemas()}:
                result = await data.read(record.state, name, args)
            elif name in handlers:
                result = await handlers[name](args)
            else:
                raise GatewayError("MCP_TOOL_DENIED", "能力当前不可用")
            return result

    schemas = read_schemas() + [
        schema("search_course", "检索本人及已加入机构授权课程，返回可阅读的证据 ID。", {
            "queries": {"type": "array", "items": {"type": "string", "maxLength": 500}, "minItems": 1,
                        "maxItems": settings.retrieval_max_queries_per_call}}, ("queries",)),
        schema("read_course_material", "读取当前 MCP 客户端已授权的检索证据 ID。", {
            "ids": {"type": "array", "items": {"type": "string", "maxLength": 128},
                    "maxItems": settings.retrieval_max_read_chunks}}, ("ids",)),
        schema("search_learning_memories", "按问题检索本人当前有效且启用的学习记忆。", {
            "query": {"type": "string", "maxLength": 500},
            "kc_names": {"type": "array", "items": {"type": "string", "maxLength": 120}, "maxItems": 8},
            "limit": {"type": "integer", "minimum": 1, "maximum": 4}}, ("query",)),
    ]
    return EducationMCP(schemas, dispatch, authenticate, timeout=settings.harness_mcp_timeout_seconds,
                        max_chars=settings.harness_tool_output_max_chars)
