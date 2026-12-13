"""Transactional memory admission, explicit heads and scoped forgetting.

All callers hold the existing user advisory lock. No model or embedding call
occurs here; receipts and heads are committed with the business write.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime

from eduagents_core.education.memory import MEMORY_TTL, effective_status
from sqlalchemy import delete, select

from .models import (
    ChatMessage,
    ChatSession,
    KnowledgeBase,
    KnowledgeComponent,
    LearnerInsight,
    LearnerMemoryBoundary,
    LearnerMemoryEvent,
    LearnerMemoryHead,
    LearnerMemoryPolicy,
    UserPreference,
)

TEXT_LIMIT = 600
CAPACITY = {"corrected": 20, "current": 60, "history": 17, "preference": 3}


def scope_key(kc_id, event_key):
    return f"kc:{kc_id}" if kc_id else "unlinked:" + hashlib.sha256(event_key.encode()).hexdigest()


def _event_order(key):
    event = key.split("|")[1] if "|" in key else key
    if len(event) > 37 and event[36] == ":" and event[37:].isdigit():
        try:
            return str(uuid.UUID(event[:36])), int(event[37:])
        except ValueError:
            pass
    return event, 0


async def retract_source(session, ctx, row):
    """A user control or pruning invalidates this source message/concept pair.

    A segment offset is a processing position, not permission to replay a
    revoked message. Other messages and concepts keep independent admission.
    """
    if row.source_message_id is None:
        event = (row.event_key or "").split("|")
        if len(event) != 3 or not event[1].startswith("business:"):
            return
        key = f"{row.source}|retracted:{event[1]}|*"
    else:
        concept = str(row.kc_id) if row.kc_id else (row.scope_key[3:] if row.scope_key and row.scope_key.startswith("kc:") else "unlinked")
        key = f"{row.source}|retracted:{row.source_message_id}|{concept}"
    if await session.get(LearnerMemoryEvent, (ctx.user_id, key)) is None:
        session.add(LearnerMemoryEvent(user_id=ctx.user_id, tenant_id=ctx.tenant_id, event_key=key,
            observed_at=row.observed_at or row.created_at))


async def _canonical_source(session, ctx, row, source, session_id):
    """Validate host provenance and replace caller time/course with PG values."""
    text = str(row.get("text") or "").strip()[:TEXT_LIMIT]
    if not text or row.get("kind") not in {"confused", "understood", "misconception", "preference_signal"}:
        return None
    try:
        kc_id = uuid.UUID(str(row["kc_id"])) if row.get("kc_id") else None
        kb_id = uuid.UUID(str(row["kb_id"])) if row.get("kb_id") else None
        msg_id = uuid.UUID(str(row["source_message_id"])) if row.get("source_message_id") else None
        sid = uuid.UUID(str(session_id)) if session_id else None
    except (ValueError, TypeError):
        return None
    if kc_id:
        kc = await session.get(KnowledgeComponent, kc_id)
        if kc is None or kc.superseded_by_id is not None or (kb_id and kb_id != kc.kb_id):
            return None
        kb_id = kc.kb_id
    elif kb_id and await session.get(KnowledgeBase, kb_id) is None:
        return None
    observed = row.get("observed_at")
    event = row.get("source_event_id")
    if msg_id:
        message = await session.get(ChatMessage, msg_id)
        owner = await session.get(ChatSession, message.session_id) if message else None
        if (message is None or owner is None or owner.user_id != ctx.user_id
                or message.tenant_id != ctx.tenant_id or message.role != "user"
                or (sid and message.session_id != sid) or text not in message.content):
            return None
        courses = (message.meta_json or {}).get("kb_ids") or []
        if courses and kb_id and str(kb_id) not in courses:
            return None
        observed, sid = message.created_at, message.session_id
        event = event or str(msg_id)
        if event != str(msg_id):
            prefix = f"{msg_id}:"
            if not isinstance(event, str) or len(event) > 160 or not event.startswith(prefix) or not event[len(prefix):].isdigit():
                return None
            offset = int(event[len(prefix):])
            if offset > len(message.content) or text not in message.content[offset:]:
                return None
            event = str(msg_id) if offset == 0 else f"{msg_id}:{offset}"
    elif source == "chat_reflection":
        return None
    if not isinstance(event, str) or not event or len(event) > 160 or any(c in event for c in "\n\r\0|"):
        return None
    if msg_id is None:
        event = "business:" + hashlib.sha256(event.encode()).hexdigest()
    if observed is None:
        observed = datetime.now(UTC)
    if not isinstance(observed, datetime) or observed.tzinfo is None:
        return None
    key = f"{source}|{event}|{kc_id or 'unlinked'}"
    if len(key) > 255:
        return None
    return dict(text=text, kc_id=kc_id, kb_id=kb_id, source_message_id=msg_id,
                session_id=sid, observed_at=observed, event_key=key,
                scope_key=scope_key(kc_id, key), kind=row["kind"])


async def _advance_head(session, ctx, item):
    head = await session.get(LearnerMemoryHead, (ctx.user_id, item.scope_key))
    if head is None:
        head = LearnerMemoryHead(user_id=ctx.user_id, tenant_id=ctx.tenant_id,
            scope_key=item.scope_key, observed_at=item.observed_at, event_key=item.event_key)
        session.add(head)
    newer = (item.observed_at, _event_order(item.event_key)) >= (head.observed_at, _event_order(head.event_key))
    if not newer:
        item.status = "obsolete"
        return
    current = await session.get(LearnerInsight, head.current_id) if head.current_id else None
    prior_observation = await session.get(LearnerInsight, head.observation_id) if head.observation_id else None
    if prior_observation and prior_observation.id != head.current_id:
        prior_observation.status = "obsolete"
    head.observation_id, head.observed_at, head.event_key = item.id, item.observed_at, item.event_key
    if current and current.user_corrected and effective_status({
        "status": current.status, "suppressed": current.suppressed, "user_corrected": True,
        "created_at": current.created_at,
    }, datetime.now(UTC)) == "active":
        return  # Keep the explicit correction; the latest observation can signal conflict.
    if current:
        from .learner_memory import revise_memory

        await revise_memory(session, ctx, memory_ids=[current.id])
        current.status = "obsolete"
    head.current_id = item.id


async def persist_events(session, ctx, rows, *, source, session_id=None, memory_revision=None, report=None):
    from .learner_memory import lock_memory

    details = dict(inserted=0, kc_ids=[], stale_revision=False, rejected=0, duplicates=0, disabled=False)
    if report is not None:
        report.update(details)
        details = report
    await lock_memory(session, ctx.user_id)
    policy = await session.get(LearnerMemoryPolicy, ctx.user_id)
    if memory_revision is not None and memory_revision != (policy.revision if policy else 0):
        details["stale_revision"] = True
        return 0
    pref = await session.get(UserPreference, ctx.user_id)
    if pref is not None and not pref.personalization_enabled:
        details["disabled"] = True
        return 0
    boundaries = {b.scope_key: b.extraction_after for b in (await session.scalars(
        select(LearnerMemoryBoundary).where(LearnerMemoryBoundary.user_id == ctx.user_id))).all()}
    for value in rows:
        data = await _canonical_source(session, ctx, value, source, session_id)
        if data is None:
            details["rejected"] += 1
            continue
        if data["observed_at"] + MEMORY_TTL <= datetime.now(UTC):
            details["rejected"] += 1
            continue
        scopes = ["user", data["scope_key"]]
        if data["kb_id"]:
            scopes.append(f"kb:{data['kb_id']}")
        cutoffs = [boundaries[key] for key in scopes if key in boundaries]
        if policy and policy.extraction_after:
            cutoffs.append(policy.extraction_after)
        if cutoffs and data["observed_at"] <= max(cutoffs):
            details["rejected"] += 1
            continue
        if await session.get(LearnerMemoryEvent, (ctx.user_id, data["event_key"])):
            details["duplicates"] += 1
            continue
        retracted = (f"{source}|retracted:{data['source_message_id']}|{data['kc_id'] or 'unlinked'}"
                     if data["source_message_id"] else f"{source}|retracted:{data['event_key'].split('|')[1]}|*")
        if await session.get(LearnerMemoryEvent, (ctx.user_id, retracted)):
            details["rejected"] += 1
            continue
        session.add(LearnerMemoryEvent(user_id=ctx.user_id, tenant_id=ctx.tenant_id,
            event_key=data["event_key"], observed_at=data["observed_at"]))
        item = LearnerInsight(id=uuid.uuid4(), user_id=ctx.user_id, tenant_id=ctx.tenant_id,
            source=source, expires_at=data["observed_at"] + MEMORY_TTL, **data)
        session.add(item)
        await session.flush()
        if item.kind != "preference_signal":
            await _advance_head(session, ctx, item)
        details["inserted"] += 1
        if item.kc_id:
            details["kc_ids"].append(str(item.kc_id))
    await session.flush()
    return await prune_memories(session, ctx)


async def prune_memories(session, ctx):
    """Protect explicit corrections; retain current auto observations before history."""
    now = datetime.now(UTC)
    # A discarded old receipt cannot resurrect an automatic observation: the
    # admission TTL independently rejects every source at or before this cutoff.
    cutoff = now - MEMORY_TTL
    await session.execute(delete(LearnerMemoryEvent).where(
        LearnerMemoryEvent.user_id == ctx.user_id, LearnerMemoryEvent.observed_at <= cutoff))
    await session.execute(delete(LearnerMemoryHead).where(
        LearnerMemoryHead.user_id == ctx.user_id, LearnerMemoryHead.current_id.is_(None),
        LearnerMemoryHead.observation_id.is_(None), LearnerMemoryHead.observed_at <= cutoff))
    rows = (await session.scalars(select(LearnerInsight).where(
        LearnerInsight.user_id == ctx.user_id).order_by(
        LearnerInsight.observed_at.desc().nullslast(), LearnerInsight.created_at.desc(), LearnerInsight.id.desc()))).all()
    heads = (await session.scalars(select(LearnerMemoryHead).where(LearnerMemoryHead.user_id == ctx.user_id))).all()
    current_ids = {head.current_id for head in heads if head.current_id}
    buckets = {key: [] for key in CAPACITY}
    for row in rows:
        active = row.status == "active" and not row.suppressed and (row.user_corrected or row.expires_at is None or row.expires_at > now)
        category = ("corrected" if row.user_corrected else "preference" if row.kind == "preference_signal"
                    else "current" if row.id in current_ids and active else "history")
        buckets[category].append(row)
    stale = []
    for category, records in buckets.items():
        if category == "corrected":
            continue  # Correction admission enforces its cap; ordinary trimming never erases one.
        if category == "history":
            records.sort(key=lambda r: (r.status != "obsolete" and not r.suppressed and (r.expires_at is None or r.expires_at > now), r.observed_at or r.created_at, str(r.id)), reverse=True)
        stale.extend(record.id for record in records[CAPACITY[category]:])
    if stale:
        from .learner_memory import revise_memory

        for row in rows:
            if row.id in stale and row.id in current_ids:
                await retract_source(session, ctx, row)
        await revise_memory(session, ctx, memory_ids=stale)
        await session.execute(delete(LearnerInsight).where(LearnerInsight.user_id == ctx.user_id, LearnerInsight.id.in_(stale)))
    return len(stale)


async def update_head_for_correction(session, ctx, row, *, enforce_capacity=True):
    """An explicit edit may promote a historical card; ordinary reads never do."""
    if not row.scope_key:
        row.scope_key = scope_key(row.kc_id, row.event_key or str(row.id))
    existing = await session.scalar(select(LearnerInsight.id).where(
        LearnerInsight.user_id == ctx.user_id, LearnerInsight.user_corrected.is_(True), LearnerInsight.id != row.id).offset(CAPACITY["corrected"] - 1).limit(1))
    if enforce_capacity and existing is not None and not row.user_corrected:
        raise ValueError("MEMORY_CORRECTION_CAPACITY")
    head = await session.get(LearnerMemoryHead, (ctx.user_id, row.scope_key))
    if head is None:
        head = LearnerMemoryHead(user_id=ctx.user_id, tenant_id=ctx.tenant_id, scope_key=row.scope_key,
            observed_at=row.observed_at or row.created_at, event_key=row.event_key or str(row.id))
        session.add(head)
    old = await session.get(LearnerInsight, head.current_id) if head.current_id and head.current_id != row.id else None
    if old:
        from .learner_memory import revise_memory

        await revise_memory(session, ctx, memory_ids=[old.id])
        if not old.user_corrected:
            old.status = "obsolete"
    head.current_id = row.id
    head.observed_at = row.observed_at or row.created_at
    head.event_key = row.event_key or str(row.id)


async def ensure_managed_scope(session, ctx, row):
    """Upgrade rows imported by a legacy writer before a user control operation."""
    if row.scope_key:
        return
    records = (await session.scalars(select(LearnerInsight).where(
        LearnerInsight.user_id == ctx.user_id, LearnerInsight.kc_id == row.kc_id))).all() if row.kc_id else [row]
    for item in records:
        item.event_key = item.event_key or f"{item.source}|{item.source_message_id or 'legacy:' + str(item.id)}|{item.kc_id or 'unlinked'}"
        item.scope_key = scope_key(item.kc_id, item.event_key)
        if item.kc_id and not item.kb_id:
            kc = await session.get(KnowledgeComponent, item.kc_id)
            item.kb_id = kc.kb_id if kc else None
        if await session.get(LearnerMemoryEvent, (ctx.user_id, item.event_key)) is None:
            session.add(LearnerMemoryEvent(user_id=ctx.user_id, tenant_id=ctx.tenant_id,
                event_key=item.event_key, observed_at=item.observed_at or item.created_at))
    head = await session.get(LearnerMemoryHead, (ctx.user_id, row.scope_key))
    if head is None:
        current = max(records, key=lambda i: (i.user_corrected, i.observed_at or i.created_at, str(i.id)))
        observation = max((i for i in records if not i.user_corrected),
            key=lambda i: (i.observed_at or i.created_at, str(i.id)), default=None)
        session.add(LearnerMemoryHead(user_id=ctx.user_id, tenant_id=ctx.tenant_id, scope_key=row.scope_key,
            current_id=current.id, observation_id=observation.id if observation else None,
            observed_at=current.observed_at or current.created_at, event_key=current.event_key))
    await session.flush()


async def clear_memory_scope(session, ctx, *, kb_id=None, kc_id=None):
    """Forget retained history plus earlier extraction sources in precisely one scope."""
    from .learner_memory import revise_memory

    key = f"kc:{kc_id}" if kc_id else f"kb:{kb_id}" if kb_id else "user"
    now = datetime.now(UTC)
    boundary = await session.get(LearnerMemoryBoundary, (ctx.user_id, key))
    if boundary is None:
        session.add(LearnerMemoryBoundary(user_id=ctx.user_id, tenant_id=ctx.tenant_id, scope_key=key, extraction_after=now))
    else:
        boundary.extraction_after = now
    statement = select(LearnerInsight.id).where(LearnerInsight.user_id == ctx.user_id)
    if kc_id:
        statement = statement.where((LearnerInsight.kc_id == kc_id) | (LearnerInsight.scope_key == f"kc:{kc_id}"))
    elif kb_id:
        statement = statement.where(LearnerInsight.kb_id == kb_id)
    ids = (await session.scalars(statement)).all()
    await revise_memory(session, ctx, memory_ids=ids, all_memory=key == "user", stop_old_extraction=key == "user")
    if ids:
        await session.execute(delete(LearnerInsight).where(LearnerInsight.user_id == ctx.user_id, LearnerInsight.id.in_(ids)))
    if key == "user":
        await session.execute(delete(LearnerMemoryHead).where(LearnerMemoryHead.user_id == ctx.user_id))
        await session.execute(delete(LearnerMemoryEvent).where(LearnerMemoryEvent.user_id == ctx.user_id))
    return len(ids)
