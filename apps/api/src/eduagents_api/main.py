from __future__ import annotations

from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from eduagents_core.config import get_settings
from eduagents_core.gateway import OpenAIGateway
from eduagents_core.logging import configure_logging, get_logger
from eduagents_core.observability import flush_langfuse
from eduagents_core.storage import create_storage
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis

from .db import dispose_engine, get_engine
from .emailer import assert_public_registration_email_config
from .middleware import (
    ContentModerationMiddleware,
    RequestContextMiddleware,
    install_error_handlers,
)
from .model_credentials import resolve_user_credential
from .ratelimit import RateLimiter
from .routers import (
    account,
    admin,
    answer_ratings,
    assessments,
    auth,
    billing,
    chat,
    chat_attachments,
    chat_sessions,
    error_imports,
    evals,
    explanations,
    feedback,
    health,
    kb,
    metacognition,
    next_actions,
    ops,
    orgs,
    plans,
    practice,
    preferences,
    profile,
    public_config,
    quiz,
    reports,
    resources,
    reviews,
    teacher,
    threads,
    tutor,
    tutor_attachments,
)
from .routers import (
    settings as settings_router,
)
from .security import assert_production_secrets
from .usage import persist_usage

log = get_logger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if settings.vector_store_backend != "milvus":
        raise RuntimeError("API requires Milvus; legacy vector tools must run offline")
    # 修正#2: prod 弱/默认 JWT secret 启动即炸, 不给"忘了改"留活路
    assert_production_secrets(settings)
    # 公开注册必须能真正投递邮箱验证码；否则启动失败，不得静默切换到开发替身。
    assert_public_registration_email_config(settings)
    configure_logging(settings.log_level)
    from eduagents_core.gateway.ollama import verify_ollama_gpu

    if gpu_models := await verify_ollama_gpu(settings):
        log.info("ollama_gpu_verified", models=gpu_models)
    app.state.settings = settings
    get_engine()
    app.state.redis = Redis.from_url(settings.redis_url, decode_responses=True)
    from eduagents_core.gateway.provider_quota import configure_provider_limiter

    configure_provider_limiter(app.state.redis, settings)
    app.state.rate_limiter = RateLimiter(app.state.redis)
    # 网关入口预检 (0006): 先钱包 (余额<=0 -> 402) 后预算 (<80% 正常 / 80-100%
    # 降 cheap / ≥100% 拒绝 429) — WalletBudgetGuard 组合两者, 见 wallet.py
    from .wallet import create_billing_guard

    app.state.gateway = OpenAIGateway(
        settings,
        usage_sink=persist_usage,
        budget_guard=create_billing_guard(app.state.redis, settings),
        credential_resolver=lambda req: resolve_user_credential(req, settings),
    )
    app.state.storage = create_storage(settings)
    # 两级语义缓存: L1 Redis 精确 + L2 向量检索
    try:
        from eduagents_core.cache import AnswerCache
        from eduagents_core.embedding.providers import create_embedder

        app.state.answer_cache = AnswerCache(settings, redis=app.state.redis)
        app.state.embedder = create_embedder(settings)
    except Exception:  # noqa: BLE001 — 缓存栈缺失时问答照常 (未命中语义)
        app.state.answer_cache = None
        app.state.embedder = None
        log.exception("answer_cache_unavailable")
    app.state.arq = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    try:
        from eduagents_core.embedding.providers import create_embedder
        from eduagents_core.embedding.rerankers import create_reranker
        from eduagents_core.retrieval.service import RetrievalService
        from eduagents_core.vectorstore import create_vector_store

        from .document_visibility import validate_vector_candidates

        app.state.retrieval = RetrievalService(
            settings,
            create_embedder(settings),
            None,
            create_vector_store(settings),
            create_reranker(settings),
            candidate_validator=validate_vector_candidates,
        )
    except Exception:  # noqa: BLE001 — 检索栈缺失时 API 其余功能照常, kb 问答 503
        app.state.retrieval = None
        log.exception("retrieval_stack_unavailable")
    try:
        from eduagents_core.education.context import EducationDeps
        from eduagents_core.tools.web_search import TavilySearch

        from .harness_runtime import HarnessRuntime, section_sources, validate_evidence
        from .learner_memory import create_learner_memory

        tavily = TavilySearch(settings)

        async def _web_search(
            query: str,
            *,
            required: bool = False,
            search_depth: str = "basic",
            max_results: int = 5,
        ):
            results, from_cache = await tavily.search(
                query,
                max_results=max_results,
                raise_on_failure=required,
                search_depth=search_depth,
            )
            return (results, from_cache) if results else None

        deps = EducationDeps(
            settings=settings,
            gateway=app.state.gateway,
            retrieval=app.state.retrieval,
            web_search=_web_search if tavily.available else None,
            memory=await create_learner_memory(settings, getattr(app.state, "embedder", None)),
            section_sources=section_sources,
            validate_evidence=validate_evidence,
        )
        from starlette.requests import Request

        from .learning_data import LearningData
        deps.learning_data = LearningData()
        deps.learning_data.request = Request({"type": "http", "app": app, "headers": []})
        app.state.harness = HarnessRuntime(settings, deps)
        await app.state.harness.start()
    except Exception:  # noqa: BLE001 — 运行时初始化失败时 AI 接口返回服务不可用
        app.state.harness = None
        log.exception("harness_runtime_unavailable")
    log.info(
        "app_started",
        env=settings.app_env,
        gateway_mode=settings.gateway_mode,
        registration_mode_source=settings.registration_mode_source,
    )
    await app.state.education_mcp.start()
    try:
        yield
    finally:
        await app.state.education_mcp.close()
    # 先停止仍在后台生成的对话，再关闭其依赖的 Harness/Redis/数据库连接。
    await chat.shutdown_chat_runs()
    if getattr(app.state, "harness", None) is not None:
        await app.state.harness.stop()
    await app.state.arq.aclose()
    configure_provider_limiter()
    await app.state.redis.aclose()
    await dispose_engine()
    # M3-D1: Langfuse OTel 后台队列冲干净 (未启用时零操作, 内部 try/except)
    flush_langfuse()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="苏问 AI课堂 API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    # 先 add 的在栈内层: 审核中间件跑在 RequestContext 之内, 拿得到 request_id
    app.add_middleware(ContentModerationMiddleware)
    app.add_middleware(RequestContextMiddleware)
    from .middleware import RequestBodyLimitMiddleware

    app.add_middleware(RequestBodyLimitMiddleware, disabled_paths=(("POST", "/api/resources"),) if settings.max_learning_resource_mb <= 0 else (), max_bytes=(max(settings.max_upload_mb, settings.max_chat_attachment_mb, settings.max_learning_resource_mb) + 1) * 1024 * 1024)
    app.add_middleware(
        CORSMiddleware,
        # The public deployment is same-origin, but keep CORS exact and
        # environment-driven for password-reset/admin tooling. Never use a
        # wildcard with credentials.
        allow_origins=(
            [settings.web_origin]
            if settings.app_env == "prod"
            else ["http://localhost:3000", "http://127.0.0.1:3000", settings.web_origin]
        ),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Chat-Session-ID", "X-Chat-Run-ID", "Retry-After"],
    )
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(chat.router)
    app.include_router(chat_sessions.router)
    app.include_router(chat_attachments.router)
    app.include_router(kb.router)
    app.include_router(explanations.router)  # 0033 按知识点的结构化讲解
    app.include_router(orgs.router)
    app.include_router(threads.router)
    app.include_router(quiz.router)
    app.include_router(practice.router)
    app.include_router(plans.router)
    app.include_router(tutor.router)
    app.include_router(tutor_attachments.router)
    app.include_router(profile.router)
    app.include_router(answer_ratings.router)  # 0031 M2 回答级评分 (画像遥测)
    app.include_router(public_config.router)
    app.include_router(preferences.router)  # P2-3 用户偏好 (讲解风格/兴趣/时长/目标)
    app.include_router(settings_router.router)
    app.include_router(reports.router)
    app.include_router(resources.router)
    app.include_router(resources.questions_router)
    app.include_router(assessments.router)
    app.include_router(ops.router)
    app.include_router(reviews.router)
    app.include_router(reviews.errors_router)  # 错题本 /api/errors (F6)
    app.include_router(error_imports.router)  # 学生上传/手动录入错题
    app.include_router(reviews.appeals_router)  # P2-3 判分申诉
    app.include_router(next_actions.router)  # P2-2/P2-5 可解释推荐 (F8-A2 开场卡数据源)
    app.include_router(metacognition.router)  # 元认知校准与反讲（不写掌握度）
    app.include_router(admin.router)
    app.include_router(evals.router)  # F9 评估看板
    app.include_router(teacher.router)  # U-A4 教师组卷导出
    app.include_router(account.router)  # P0-4 注销 + P1-8 数据导出
    app.include_router(feedback.router)  # P2-1 用户反馈
    app.include_router(feedback.admin_router)
    app.include_router(billing.router)  # 0006 预付额度: 钱包/流水/定价/充值订单
    from .mcp import create_public_mcp
    app.state.education_mcp = create_public_mcp(app, settings)
    app.router.routes.extend(app.state.education_mcp.app.routes)
    return app


app = create_app()
