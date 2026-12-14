"""用户数据导出 (P1-8, 个保法第 45 条可携带权)。

export_user_data(ctx, tenant_id): RLS 租户会话逐表 dump (业务表 JSON,
含个性化记忆/偏好、学情报告快照与聊天附件 — 均属可携带权范围) +
chunk 文本 + 上传文件清单, 打 ZIP 存对象存储 exports/{uid}/{ts}.zip,
完成后写 Redis export:{uid}=path (24h TTL)。下载经 API 流式转发
(routers/account.py, LocalStorage 无预签名概念)。

接线 (主线): worker/main.py functions 注册 export_user_data。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from eduagents_core.config import get_settings
from eduagents_core.logging import get_logger
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select

log = get_logger("export")

EXPORT_TTL_SECONDS = 24 * 3600


def _json_safe(value):
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _row_dict(obj) -> dict:
    return {
        attr.key: _json_safe(getattr(obj, attr.key))
        for attr in sa_inspect(obj).mapper.column_attrs
        if attr.columns[0].info.get("export", True)
    }


def _dumps(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def _safe_zip_filename(value: str | None) -> str:
    """只保留一个 ZIP 文件名组件，防止旧数据中的目录穿越。"""
    name = str(value or "source").replace("\\", "/").rsplit("/", 1)[-1]
    name = name.replace("\x00", "").replace("\r", "").replace("\n", "").strip()
    if name in {"", ".", ".."}:
        return "source"
    return name[:255]


def _error_import_zip_path(import_id: str, filename: str | None) -> str:
    try:
        safe_import_id = str(uuid.UUID(str(import_id)))
    except (ValueError, TypeError, AttributeError):
        safe_import_id = "unknown"
    return f"uploads/error_imports/{safe_import_id}/{_safe_zip_filename(filename)}"


def _resource_zip_path(resource_id: str, filename: str | None) -> str:
    try:
        safe_resource_id = str(uuid.UUID(str(resource_id)))
    except (ValueError, TypeError, AttributeError):
        safe_resource_id = "unknown"
    return f"uploads/resources/{safe_resource_id}/{_safe_zip_filename(filename)}"


async def export_user_data(ctx: dict, tenant_id: str) -> str:
    settings = ctx.get("settings") or get_settings()
    slots = ctx.setdefault("export_slots", asyncio.Semaphore(settings.export_max_concurrency))
    async with slots:
        return await _export_user_data(ctx, tenant_id)


async def _export_user_data(ctx: dict, tenant_id: str) -> str:
    from eduagents_api.db import plain_session, tenant_session
    from eduagents_api.models import (
        AnswerRating,
        AssessmentAnswer,
        AssessmentAttempt,
        AssessmentSubmission,
        Attempt,
        ChatAttachment,
        ChatMessage,
        ChatSession,
        Chunk,
        Document,
        ErrorImport,
        ErrorItem,
        ExplainBack,
        FsrsParams,
        FsrsReviewEvent,
        HarnessContextAudit,
        HarnessSession,
        KcExplanation,
        KnowledgeBase,
        LearnerInsight,
        LearnerMemoryBoundary,
        LearnerMemoryCursor,
        LearnerMemoryEvent,
        LearnerMemoryHead,
        LearnerMemoryPolicy,
        LearningEvent,
        LearningReportSnapshot,
        LearningResource,
        MasteryLog,
        MasteryRecord,
        MetacognitionPrediction,
        Plan,
        PlanAdjustment,
        PlanPublicationHead,
        PlanPublicationIntent,
        Question,
        Quiz,
        ResourceQuestion,
        TutorProblemDraft,
        TutorTurnReceipt,
        User,
        UserModelCredential,
        UserPreference,
    )
    from eduagents_core.storage import create_storage

    settings = ctx.get("settings") or get_settings()
    tenant_id = str(tenant_id)

    async def active_owner():
        async with plain_session() as session:
            return await session.scalar(select(User.status).where(User.id == uuid.UUID(tenant_id))) == "active"

    if not await active_owner():
        raise RuntimeError("EXPORT_ACCOUNT_INACTIVE")

    # RLS 租户会话天然只见本人行，不越权。
    tables = {
        "knowledge_bases": KnowledgeBase,
        "documents": Document,
        "chat_sessions": ChatSession,
        "chat_messages": ChatMessage,
        "chat_attachments": ChatAttachment,
        "quizzes": Quiz,
        "questions": Question,
        "attempts": Attempt,
        "assessment_submissions": AssessmentSubmission,
        "harness_sessions": HarnessSession,
        "harness_context_audits": HarnessContextAudit,
        "error_items": ErrorItem,
        "error_imports": ErrorImport,
        "learning_resources": LearningResource,
        "resource_questions": ResourceQuestion,
        "tutor_problem_drafts": TutorProblemDraft,
        "tutor_turn_receipts": TutorTurnReceipt,
        "assessment_attempts": AssessmentAttempt,
        "assessment_answers": AssessmentAnswer,
        "plans": Plan,
        "plan_adjustments": PlanAdjustment,
        "plan_publication_heads": PlanPublicationHead,
        "plan_publication_intents": PlanPublicationIntent,
        "mastery_records": MasteryRecord,
        "mastery_log": MasteryLog,
        "fsrs_review_events": FsrsReviewEvent,
        "fsrs_params": FsrsParams,
        "learning_events": LearningEvent,
        "metacognition_predictions": MetacognitionPrediction,
        "explain_backs": ExplainBack,
        # 0005 (P2-1): 长期记忆与偏好 — 个性化数据同属个保法可携带权范围
        "learner_insights": LearnerInsight,
        "learner_memory_policies": LearnerMemoryPolicy,
        "learner_memory_heads": LearnerMemoryHead,
        "learner_memory_events": LearnerMemoryEvent,
        "learner_memory_boundaries": LearnerMemoryBoundary,
        "learner_memory_cursors": LearnerMemoryCursor,
        "user_preferences": UserPreference,
        # 0031: 回答评分遥测 (含画像指纹) 同属可携带范围
        "answer_ratings": AnswerRating,
        "learning_report_snapshots": LearningReportSnapshot,
        # 0033: 按知识点的结构化讲解 (由本人资料生成并按掌握档适配, 同属可携带范围)
        "kc_explanations": KcExplanation,
    }
    dumped: dict[str, list[dict]] = {}
    metadata_bytes = 0
    async with tenant_session(tenant_id) as session:
        for name, model in tables.items():
            dumped[name] = []
            async for row in await session.stream_scalars(select(model).execution_options(yield_per=100)):
                value = _row_dict(row)
                metadata_bytes += len(_dumps(value).encode())
                if metadata_bytes > settings.export_metadata_max_bytes:
                    raise RuntimeError("EXPORT_METADATA_LIMIT")
                dumped[name].append(value)
        chunk_rows = []
        async for c in await session.stream_scalars(select(Chunk).execution_options(yield_per=100)):
            value = {"doc_id": str(c.doc_id), "heading_path": c.heading_path, "page_start": c.page_start,
                     "page_end": c.page_end, "text": c.text}
            metadata_bytes += len(_dumps(value).encode())
            if metadata_bytes > settings.export_metadata_max_bytes:
                raise RuntimeError("EXPORT_METADATA_LIMIT")
            chunk_rows.append(value)
        credential = await session.scalar(
            select(UserModelCredential).where(
                UserModelCredential.user_id == uuid.UUID(tenant_id),
                UserModelCredential.provider == "deepseek",
            )
        )
        dumped["model_credentials"] = (
            [
                {
                    "provider": credential.provider,
                    "enabled": credential.enabled,
                    "fallback_to_platform": credential.fallback_to_platform,
                    "key_last_four": credential.key_last_four,
                    "normal_model": credential.normal_model,
                    "reasoning_model": credential.reasoning_model,
                    "last_validated_at": _json_safe(credential.last_validated_at),
                    "last_validation_status": credential.last_validation_status,
                }
            ]
            if credential is not None
            else []
        )

    profile: dict = {}
    async with plain_session() as session:
        user = await session.get(User, uuid.UUID(tenant_id))
        if user is not None:
            profile = {
                "id": str(user.id),
                "email": user.email,
                "role": user.role,
                "plan": user.plan,
                "created_at": user.created_at.isoformat(),
            }

    # 上传文件清单 (原始文件本体留在对象存储, 清单给出 key 便于按需取回)
    uploads = [
        {
            "doc_id": d["id"],
            "filename": d["filename"],
            "size_bytes": d["size_bytes"],
            "status": d["status"],
            "storage_key": f"{tenant_id}/{d['kb_id']}/{d['id']}/{d['filename']}",
        }
        for d in dumped["documents"]
    ]
    uploads.extend(
        {
            "attachment_id": attachment["id"],
            "filename": attachment["filename"],
            "size_bytes": attachment["size_bytes"],
            "kind": attachment["kind"],
            "storage_key": attachment["storage_key"],
        }
        for attachment in dumped["chat_attachments"]
    )
    storage = create_storage(settings)
    ts = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    operation_prefix = f"exports/{tenant_id}/{uuid.uuid4().hex}/"
    path = f"{operation_prefix}{ts}.zip"
    total_bytes = metadata_bytes
    # ZIP and source spool reside in an operation-owned temporary directory.
    # A failed export is never published as a misleading partial archive.
    with tempfile.TemporaryDirectory(prefix="suwen-export-") as directory:
        archive_path = Path(directory) / "export.zip"
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("profile.json", _dumps(profile))
            for name, rows in dumped.items():
                zf.writestr(f"tables/{name}.json", _dumps(rows))
            zf.writestr("chunks.json", _dumps(chunk_rows))
            for kind, rows in (("resource", dumped["learning_resources"]), ("error_import", dumped["error_imports"])):
                for row in rows:
                    filename = row.get("source_filename") if kind == "resource" else row.get("filename")
                    zip_path = (_resource_zip_path if kind == "resource" else _error_import_zip_path)(row["id"], filename)
                    entry = {f"{kind}_id": row["id"], "filename": filename, "size_bytes": row.get("size_bytes", 0),
                             "storage_key": row.get("storage_key"), "zip_path": zip_path, "available": False}
                    uploads.append(entry)
                    if not row.get("storage_key"):
                        entry["error"] = "SOURCE_NOT_FOUND"
                        continue
                    if not await active_owner():
                        raise RuntimeError("EXPORT_ACCOUNT_INACTIVE")
                    source_path = Path(directory) / "source"
                    try:
                        with source_path.open("wb") as source:
                            async for block in storage.iter_bytes(row["storage_key"]):
                                total_bytes += len(block)
                                if total_bytes > settings.export_max_bytes:
                                    raise RuntimeError("EXPORT_SIZE_LIMIT")
                                source.write(block)
                    except FileNotFoundError:
                        entry["error"] = "SOURCE_NOT_FOUND"
                    else:
                        zf.write(source_path, zip_path)
                        entry["available"] = True
                    finally:
                        source_path.unlink(missing_ok=True)
            zf.writestr("uploads_manifest.json", _dumps(uploads))
        zip_bytes = archive_path.stat().st_size
        if zip_bytes > settings.export_max_bytes:
            raise RuntimeError("EXPORT_SIZE_LIMIT")
        if not await active_owner():
            raise RuntimeError("EXPORT_ACCOUNT_INACTIVE")
        try:
            await storage.save_file(path, archive_path)
            if not await active_owner():
                raise RuntimeError("EXPORT_ACCOUNT_INACTIVE")
        except BaseException:
            await storage.delete_prefix(operation_prefix)
            raise

    redis = ctx.get("redis")
    owns_redis = False
    if redis is None:
        from redis.asyncio import Redis

        redis = Redis.from_url(settings.redis_url)
        owns_redis = True
    try:
        await redis.setex(f"export:{tenant_id}", EXPORT_TTL_SECONDS, path)
        await redis.delete(f"export:pending:{tenant_id}")
    except BaseException:
        await storage.delete_prefix(operation_prefix)
        raise
    finally:
        if owns_redis:
            await redis.aclose()

    log.info(
        "export_done",
        tenant_id=tenant_id,
        path=path,
        zip_bytes=zip_bytes,
        tables={k: len(v) for k, v in dumped.items()},
    )
    return path
