"""Durable ingestion intent in the document transaction, independent of Redis."""

from __future__ import annotations

import time
import uuid

from eduagents_core.logging import get_logger

from .db import tenant_session
from .models import Document, PendingCleanup

log = get_logger("document_ingest")


def queued_ingestion(doc, *, source_ready=False):
    return {"ingest_job_id": f"ingest:{doc.id}:v{doc.version}",
            "ingest_document_version": int(doc.version), "ingest_job_state": "queued",
            "ingest_requested_at": time.time(), "source_state": "ready" if source_ready else "awaiting"}


async def source_ready(tenant_id, doc_id, job_id):
    async with tenant_session(tenant_id) as session:
        doc = await session.get(Document, uuid.UUID(str(doc_id)), with_for_update=True)
        if doc is None:
            return False
        meta = dict(doc.recognition_meta_json or {})
        if meta.get("ingest_job_id") != job_id or meta.get("ingest_document_version") != doc.version:
            return False
        meta["source_state"] = "ready"
        if meta.get("ingest_job_state") == "queued":
            doc.status, doc.error_msg = "pending", None
        doc.recognition_meta_json = meta
        return True


async def dispatch_ingestion(redis, tenant_id, doc_id, job_id):
    """Reserve a bounded delivery attempt before the external queue write.

    A crash on either side is retried from PostgreSQL. ARQ's stable ID avoids
    duplicate messages; the worker's document/job fence owns business writes.
    """
    now = time.time()
    async with tenant_session(tenant_id) as session:
        doc = await session.get(Document, uuid.UUID(str(doc_id)), with_for_update=True)
        if doc is None:
            return False
        meta = dict(doc.recognition_meta_json or {})
        if (meta.get("ingest_job_id") != job_id or meta.get("ingest_document_version") != doc.version
                or meta.get("ingest_job_state") != "queued" or meta.get("source_state", "ready") != "ready"
                or float(meta.get("ingest_dispatch_after") or 0) > now):
            return False
        failures = int(meta.get("ingest_dispatch_failures") or 0)
        meta["ingest_dispatch_after"] = now + min(3600, 60 * 2 ** min(failures, 6))
        doc.recognition_meta_json = meta
    try:
        if redis is None:
            raise ConnectionError("ingestion queue unavailable")
        # None means this stable delivery ID already exists, not lost intent.
        await redis.enqueue_job("ingest_document", str(tenant_id), str(doc_id), job_id, _job_id=job_id)
    except Exception as exc:
        async with tenant_session(tenant_id) as session:
            doc = await session.get(Document, uuid.UUID(str(doc_id)), with_for_update=True)
            meta = dict(doc.recognition_meta_json or {}) if doc else {}
            if doc and meta.get("ingest_job_id") == job_id and meta.get("ingest_job_state") == "queued":
                meta["ingest_dispatch_failures"] = failures + 1
                meta["ingest_delivery_error"] = "BACKGROUND_JOB_UNAVAILABLE"
                doc.recognition_meta_json = meta
                doc.error_msg = "文档已保存，后台任务等待恢复"
        log.warning("ingestion_dispatch_deferred", doc_id=str(doc_id), error_type=type(exc).__name__)
        return False
    async with tenant_session(tenant_id) as session:
        doc = await session.get(Document, uuid.UUID(str(doc_id)), with_for_update=True)
        meta = dict(doc.recognition_meta_json or {}) if doc else {}
        if doc and meta.get("ingest_job_id") == job_id and meta.get("ingest_job_state") == "queued":
            meta["ingest_last_dispatched_at"] = time.time()
            meta["ingest_dispatch_failures"] = 0
            meta.pop("ingest_delivery_error", None)
            doc.recognition_meta_json = meta
            doc.error_msg = None
    return True


async def store_document_source(storage, redis, tenant_id, kb_id, doc_id, filename, data, job_id):
    prefix = f"{tenant_id}/{kb_id}/{doc_id}"
    await storage.save(f"{prefix}/{filename}", data)
    if not await source_ready(tenant_id, doc_id, job_id):
        # Deletion may have completed physical cleanup before this upload.
        # A second idempotent cleanup intent closes the ordinary late-write gap.
        async with tenant_session(tenant_id) as session:
            if await session.get(Document, uuid.UUID(str(doc_id))) is None:
                session.add(PendingCleanup(kind="object_prefix", payload={"prefix": prefix}))
        return False
    await dispatch_ingestion(redis, tenant_id, doc_id, job_id)
    return True
