"""Recover document delivery and worker claims from PostgreSQL, not Redis watches."""

from __future__ import annotations

import asyncio
import time

import xxhash
from eduagents_core.config import get_settings
from eduagents_core.logging import get_logger
from eduagents_core.storage import create_storage
from sqlalchemy import select

from .ingestion import REAP_MAX_RETRIES, REAP_STALE_SECONDS

log = get_logger("document_recovery")


async def reconcile_document_ingestion(ctx):
    from eduagents_api.db import internal_cleanup_session, tenant_session
    from eduagents_api.document_ingest import dispatch_ingestion, source_ready
    from eduagents_api.models import Document

    settings = ctx.get("settings") or get_settings()
    storage = ctx.get("storage") or create_storage(settings)
    redis = ctx.get("redis")
    result = {"examined": 0, "source_recovered": 0, "dispatched": 0, "reclaimed": 0, "failed": 0}
    async with internal_cleanup_session() as session:
        identities = (await session.execute(select(Document.id, Document.tenant_id).where(
            Document.recognition_meta_json["ingest_job_id"].astext.isnot(None)
        ).order_by(Document.updated_at, Document.id).limit(getattr(settings, "ingest_recovery_batch_size", 100)))).all()
    for identity, tenant in identities:
        try:
            async with tenant_session(tenant) as session:
                doc = await session.get(Document, identity)
                if doc is None:
                    continue
                meta = dict(doc.recognition_meta_json or {})
                version, job = doc.version, meta.get("ingest_job_id")
                key = f"{tenant}/{doc.kb_id}/{doc.id}/{doc.filename}"
                expected_size, expected_hash = doc.size_bytes, doc.content_hash
                updated = doc.updated_at.timestamp()
            if not job or meta.get("ingest_document_version") != version:
                continue
            result["examined"] += 1
            now = time.time()
            if meta.get("source_state", "ready") != "ready":
                try:
                    async with asyncio.timeout(30):
                        data = await storage.load(key)
                    if len(data) != expected_size or xxhash.xxh64_hexdigest(data) != expected_hash:
                        raise ValueError("source integrity mismatch")
                    if not await source_ready(str(tenant), str(identity), job):
                        continue
                    meta["source_state"] = "ready"
                    result["source_recovered"] += 1
                except Exception as exc:
                    if now - float(meta.get("ingest_requested_at") or updated) >= REAP_STALE_SECONDS:
                        async with tenant_session(tenant) as session:
                            current = await session.get(Document, identity, with_for_update=True)
                            current_meta = dict(current.recognition_meta_json or {}) if current else {}
                            if (current and current.version == version and current_meta.get("ingest_job_id") == job
                                    and current_meta.get("source_state", "ready") != "ready"
                                    and time.time() - float(current_meta.get("ingest_requested_at")
                                                            or current.updated_at.timestamp()) >= REAP_STALE_SECONDS):
                                current_meta["source_state"] = "missing"
                                current.recognition_meta_json = current_meta
                                current.status, current.error_msg = "failed", "SOURCE_NOT_READY: 原文件未完成保存，请重新上传"
                                result["failed"] += 1
                    log.warning("document_source_not_ready", doc_id=str(identity), error_type=type(exc).__name__)
                    continue
            state = meta.get("ingest_job_state")
            started = max(float(meta.get("ingest_started_at") or updated), float(meta.get("ingest_heartbeat_at") or 0))
            dispatched = float(meta.get("ingest_last_dispatched_at") or now)
            lease_seconds = getattr(settings, "ingest_claim_timeout_seconds", REAP_STALE_SECONDS)
            stale = state == "running" and now - started >= lease_seconds
            unclaimed = state == "queued" and now - dispatched >= lease_seconds
            if stale or unclaimed:
                async with tenant_session(tenant) as session:
                    current = await session.get(Document, identity, with_for_update=True)
                    current_meta = dict(current.recognition_meta_json or {}) if current else {}
                    if not current or current.version != version or current_meta.get("ingest_job_id") != job:
                        continue
                    # A worker may claim queued work or renew its heartbeat
                    # after our unlocked snapshot. Only the row-locked current
                    # state can authorize replacing its job identity.
                    now = time.time()
                    current_state = current_meta.get("ingest_job_state")
                    current_started = max(float(current_meta.get("ingest_started_at") or current.updated_at.timestamp()),
                                          float(current_meta.get("ingest_heartbeat_at") or 0))
                    current_dispatched = float(current_meta.get("ingest_last_dispatched_at") or now)
                    stale = current_state == "running" and now - current_started >= lease_seconds
                    unclaimed = current_state == "queued" and now - current_dispatched >= lease_seconds
                    if not (stale or unclaimed):
                        continue
                    if stale:
                        attempts = int(current_meta.get("ingest_execution_retries") or 0) + 1
                        current_meta["ingest_execution_retries"] = attempts
                        suffix = f"retry:{attempts}"
                        if attempts > REAP_MAX_RETRIES:
                            current_meta.pop("ingest_job_id", None)
                            current.status, current.error_msg = "failed", "INGESTION_RETRY_EXHAUSTED: 请检查原文件后重试"
                            current.recognition_meta_json = current_meta
                            result["failed"] += 1
                            continue
                    else:
                        attempts = int(current_meta.get("ingest_delivery_replays") or 0) + 1
                        current_meta["ingest_delivery_replays"] = attempts
                        suffix = f"delivery:{attempts}"
                    job = f"ingest:{identity}:v{version}:{suffix}"
                    current_meta.update(ingest_job_id=job, ingest_job_state="queued", ingest_requested_at=now,
                                        ingest_dispatch_after=0)
                    current_meta.pop("ingest_started_at", None)
                    current_meta.pop("ingest_heartbeat_at", None)
                    current_meta.pop("ingest_last_dispatched_at", None)
                    current.recognition_meta_json = current_meta
                    current.status, current.error_msg = "pending", "任务中断，等待恢复"
                    result["reclaimed"] += 1
            if state == "queued" or stale or unclaimed:
                result["dispatched"] += int(await dispatch_ingestion(redis, str(tenant), str(identity), job))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("document_recovery_failed", doc_id=str(identity))
    return result
