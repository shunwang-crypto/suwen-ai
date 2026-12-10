"""健康检查 (P1-2): liveness / readiness 拆分。

- /api/health/live  — 进程存活探针: 恒 200, 不探任何依赖 (供重启判定)。
- /api/health/ready — 就绪探针: PG / Redis / Qdrant / 生产 Harness 任一挂 → 503 (供反代摘流量,
  compose healthcheck 打这里)。worker 心跳缺失只降级 (degraded, 仍 200):
  worker 挂不影响同步 API 流量, 不应让反代摘掉 api 实例。
- /api/health       — 旧路径兼容: 响应体形状不变, 但 PG/Redis 挂时返 503
  (修复"依赖挂掉仍 200, 探针永远绿"的问题)。
"""

from __future__ import annotations

import asyncio

import httpx
from eduagents_core.logging import get_logger
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text

from ..db import get_sessionmaker
from ..vector_audit import load_audit_summary

router = APIRouter(tags=["health"])
log = get_logger("health")

# arq 默认队列的健康键: worker 每 health_check_interval 写入, 自带过期。
# worker 侧未自定义 queue_name (apps/worker/main.py), 故为默认值。
_ARQ_HEALTH_KEY = "arq:queue:health-check"
_PROBE_TIMEOUT = 3.0
_LEGACY_HEALTH_HEADERS = {
    "Deprecation": "true",
    "Link": '</api/health/ready>; rel="successor-version"',
}
_LEGACY_HEALTH_OPENAPI_HEADERS = {
    "Deprecation": {
        "description": "This compatibility endpoint is deprecated.",
        "schema": {"type": "string", "example": "true"},
    },
    "Link": {
        "description": "Successor endpoint.",
        "schema": {"type": "string"},
    },
}


async def _check_postgres() -> str:
    try:
        async with get_sessionmaker()() as session:
            await session.execute(text("SELECT 1"))
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}"


async def _check_redis(request: Request) -> str:
    try:
        await request.app.state.redis.ping()
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}"


async def _check_qdrant(request: Request) -> str:
    settings = request.app.state.settings
    if settings.qdrant_local_path:
        return "ok"  # 本地嵌入模式: 无服务端依赖
    try:
        async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT) as client:
            resp = await client.get(f"{settings.qdrant_url.rstrip('/')}/healthz")
        return "ok" if resp.status_code == 200 else f"error: HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}"


async def _check_vector_store(request: Request) -> str:
    settings = request.app.state.settings
    if settings.vector_store_backend == "qdrant":
        return await _check_qdrant(request)
    try:
        from eduagents_core.vectorstore.milvus_store import MilvusStore

        await asyncio.wait_for(MilvusStore(settings).probe(_PROBE_TIMEOUT), _PROBE_TIMEOUT)
        return "ok"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}"


async def _check_worker(request: Request) -> str:
    """arq worker 心跳: Redis 里的 health key 存在即视为活着。"""
    try:
        exists = await request.app.state.redis.exists(_ARQ_HEALTH_KEY)
        return "ok" if exists else "missing"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}"


def _check_harness(request: Request) -> str:
    return "ok" if getattr(request.app.state, "harness", None) is not None else "unavailable"


@router.get("/api/health/live")
async def live():
    """Liveness: 进程能应答即 200, 永不探依赖。"""
    return {"status": "ok"}


@router.get("/api/health/ready")
async def ready(request: Request):
    """Readiness: 硬依赖 (PG/Redis/向量库) 任一 fail → 503; worker 缺席只降级。"""
    backend = request.app.state.settings.vector_store_backend
    checks = {
        "postgres": await _check_postgres(),
        "redis": await _check_redis(request),
        backend: await _check_vector_store(request),
        "worker": await _check_worker(request),
    }
    if request.app.state.settings.app_env == "prod":
        checks["harness"] = _check_harness(request)
    hard_keys = ("postgres", "redis", backend)
    if "harness" in checks:
        hard_keys += ("harness",)
    hard_ok = all(checks[k] == "ok" for k in hard_keys)
    vector_audit = await load_audit_summary(request.app.state.redis)
    checks["vector_audit"] = vector_audit["status"]
    audit_ok = vector_audit["status"] == "ok"
    status = "ok" if hard_ok and checks["worker"] == "ok" and audit_ok else (
        "degraded" if hard_ok else "down"
    )
    body = {
        "status": status,
        "gateway_mode": request.app.state.settings.gateway_mode,
        "checks": checks,
        "vector_audit": vector_audit,
    }
    if not hard_ok:
        return JSONResponse(body, status_code=503)
    return body


@router.get(
    "/api/health",
    deprecated=True,
    responses={
        200: {"headers": _LEGACY_HEALTH_OPENAPI_HEADERS},
        503: {"headers": _LEGACY_HEALTH_OPENAPI_HEADERS},
    },
)
async def health(request: Request, response: Response):
    """旧路径兼容: 只探 PG/Redis (原有语义), 但依赖挂时如实返 503。"""
    response.headers.update(_LEGACY_HEALTH_HEADERS)
    log.info(
        "legacy_health_compat_used",
        replacement="/api/health/ready",
        metric="eduagents_legacy_health_calls_total",
        increment=1,
    )
    checks = {
        "postgres": await _check_postgres(),
        "redis": await _check_redis(request),
    }
    healthy = all(v == "ok" for v in checks.values())
    body = {
        "status": "ok" if healthy else "degraded",
        "gateway_mode": request.app.state.settings.gateway_mode,
        "checks": checks,
    }
    if not healthy:
        return JSONResponse(body, status_code=503, headers=_LEGACY_HEALTH_HEADERS)
    return body
