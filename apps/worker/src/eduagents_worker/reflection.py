"""Incremental student observations, with durable ranges and leased progress.

Chat captures an owned source-message target every five rounds. Each cheap
model call handles at most five 2000-character segments; a long message retains
its offset until the remaining text is processed. Source receipts, head updates
and cursor advancement share one user-locked transaction. Failed batches retain
their cursor and stop after three attempts until a new target renews the budget.
The worker never writes BKT/FSRS and stub mode creates no inferred observations.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from eduagents_core.config import get_settings
from eduagents_core.gateway import ChatMessage, ChatRequest, ModelGateway, Tier
from eduagents_core.json_utils import parse_json_object
from eduagents_core.logging import get_logger
from sqlalchemy import select, tuple_

log = get_logger("reflection")

# apps/worker/src/eduagents_worker/reflection.py -> 仓库根 = parents[4]
_PROMPTS_DIR = Path(__file__).resolve().parents[4] / "prompts"

MAX_TURNS = 5  # 每个有界批次最多五条学生消息片段，成功后持久推进
_MAX_INSIGHTS = 5
_MAX_MSG_CHARS = 2000  # 长消息按片段推进，不跳过后续正文
_MAX_VOCAB = 500  # 有界模型输入；先按消息课程和原话选取，不能按创建时间截断
_MIN_KC_MATCH_LEN = 2  # 归一化后过短的 KC 名不参与子串匹配 (防单字误伤)
# Dialogue insights are memory signals only. Keep the policy weight explicit so
# evaluation code cannot accidentally treat them as quiz/review evidence.
CHAT_EVIDENCE_WEIGHT = 0.3


def _load_prompt(name: str) -> str:
    return (_PROMPTS_DIR / name).read_text(encoding="utf-8")


def match_insight_rows(
    insights: list[dict], vocab: list[tuple[str, str, list[str]]]
) -> list[dict]:
    """洞察 -> [{kc_id, kc_name, kind, text}] 待落库行。纯函数, 便于单测。

    匹配规则与 services.apply_tutor_summary 同源: KC canonical/alias 归一化后精确相等,
    或作为子串出现在 kc_name 文本中。同一 KC 只计一次 (先出现者胜)。
    text = 学生原话 evidence (P2-1 长期记忆, 入库前由 persist_learner_insights
    统一截断); kind 直接沿用 signal (confused|understood)。
    """
    from eduagents_core.kc.types import normalize_kc_name

    rows: list[dict] = []
    seen: set[str] = set()
    for item in insights[:_MAX_INSIGHTS]:
        if not isinstance(item, dict):
            continue
        raw_name = item.get("kc_name")
        signal = item.get("signal")
        evidence = item.get("evidence")
        if not isinstance(raw_name, str) or signal not in ("confused", "understood"):
            continue
        if not isinstance(evidence, str) or not evidence.strip():
            continue  # 无学生原话支撑的洞察一律丢弃
        target = normalize_kc_name(raw_name)
        if not target:
            continue
        for kc_id, canonical, aliases in vocab:
            keys = [normalize_kc_name(canonical)] + [
                normalize_kc_name(a) for a in aliases if isinstance(a, str)
            ]
            keys = [k for k in keys if len(k) >= _MIN_KC_MATCH_LEN]
            if not any(k == target or k in target for k in keys):
                continue
            if kc_id in seen:
                break
            seen.add(kc_id)
            rows.append(
                {
                    "kc_id": kc_id,
                    "kc_name": canonical,
                    "kind": signal,
                    "text": evidence.strip(),
                }
            )
            break
    return rows


def match_insights(
    insights: list[dict], vocab: list[tuple[str, str, list[str]]]
) -> tuple[list[str], list[str], dict[str, str]]:
    """洞察 -> (confused kc_ids, understood kc_ids, kc_id->name)。纯函数, 便于单测。

    match_insight_rows 的 BKT 视图 (匹配语义单一出处, 不重复实现)。
    """
    rows = match_insight_rows(insights, vocab)
    confused = [r["kc_id"] for r in rows if r["kind"] == "confused"]
    understood = [r["kc_id"] for r in rows if r["kind"] == "understood"]
    names = {r["kc_id"]: r["kc_name"] for r in rows}
    return confused, understood, names


def grounded_insight_rows(insights, vocab, messages, *, extraction_after=None, kc_scopes=None):
    """Accept only exact quotes from a real, current student source message."""
    from eduagents_core.kc.types import normalize_kc_name

    latest = {}
    for item in insights[:_MAX_INSIGHTS]:
        evidence = item.get("evidence") if isinstance(item, dict) else None
        if not isinstance(evidence, str) or not evidence.strip():
            continue
        evidence = evidence.strip()
        sources = [m for m in messages if m.role == "user"
                   and evidence in m.content[:_MAX_MSG_CHARS]
                   and (extraction_after is None or m.created_at > extraction_after)]
        if not sources:
            continue
        specified = item.get("source_message_id")
        if specified:
            sources = [source for source in sources if str(source.id) == str(specified)]
        if not sources:
            continue
        source = max(sources, key=lambda m: (m.created_at, str(m.id)))
        source_kbs = (getattr(source, "meta_json", None) or {}).get("kb_ids") or []
        source_vocab = [kc for kc in vocab if not source_kbs or kc_scopes is None
                        or kc_scopes.get(kc[0]) in source_kbs]
        target = normalize_kc_name(item.get("kc_name", "")) if isinstance(item.get("kc_name"), str) else ""
        exact = [kc for kc in source_vocab if normalize_kc_name(kc[1]) == target]
        aliases = [kc for kc in source_vocab if any(normalize_kc_name(alias) == target
                   for alias in kc[2] if isinstance(alias, str))]
        # A canonical "工具参数与执行" must not become ambiguous merely because
        # "工具" is another concept. True same-name/alias collisions still fail.
        candidates = exact or aliases or source_vocab
        matches = [row for kc in candidates for row in match_insight_rows([item], [kc])]
        if len(matches) != 1:
            continue  # A same-name KC across courses requires an attributed source.
        row = matches[0]
        row.update(source_message_id=str(source.id), observed_at=source.created_at,
                   source_event_id=getattr(source, "source_event_id", str(source.id)))
        event = (row["kc_id"], row["source_event_id"])
        prior = latest.get(event)
        if prior is None or (row["observed_at"], row["source_message_id"]) > (prior["observed_at"], prior["source_message_id"]):
            latest[event] = row
    return list(latest.values())


def select_model_vocabulary(vocab, messages, kc_scopes):
    """Select bounded input from the already authorized vocabulary.

    Scoped batches use only their attributed courses. Unscoped sources retain
    access to visible concepts, with quoted names/aliases ahead of older unrelated
    concepts. The caller retains the full vocabulary for ambiguity verification.
    """
    from eduagents_core.kc.types import normalize_kc_name

    source_scopes = [set((message.meta_json or {}).get("kb_ids") or []) for message in messages]
    courses = set().union(*source_scopes) if source_scopes else set()
    scoped_only = bool(source_scopes) and all(source_scopes)
    texts = [normalize_kc_name(message.content) for message in messages]
    candidates = [item for item in vocab if not scoped_only or kc_scopes.get(item[0]) in courses]

    def priority(item):
        kc_id, name, aliases = item
        keys = {normalize_kc_name(value) for value in [name, *aliases] if isinstance(value, str)}
        keys = {key for key in keys if len(key) >= _MIN_KC_MATCH_LEN}
        matches = sum(any(key in content for key in keys) for content in texts)
        return (-matches, -int(kc_scopes.get(kc_id) in courses), kc_id)

    return sorted(candidates, key=priority)[:_MAX_VOCAB]


async def _claim_reflection(tenant_id, user_id, session_id):
    from eduagents_api.db import tenant_session
    from eduagents_api.learner_memory import lock_memory
    from eduagents_api.memory_work import request_reflection
    from eduagents_api.models import ChatMessage as Message
    from eduagents_api.models import (
        ChatSession,
        LearnerMemoryCursor,
        LearnerMemoryPolicy,
        OrgMember,
        UserPreference,
    )

    if not await request_reflection(tenant_id, user_id, session_id, extend=False):
        return None
    tid, uid, sid = (uuid.UUID(str(value)) for value in (tenant_id, user_id, session_id))
    now, lease = datetime.now(UTC), uuid.uuid4()
    async with tenant_session(tid) as session:
        await lock_memory(session, uid)
        owner = await session.get(ChatSession, sid)
        cursor = await session.get(LearnerMemoryCursor, sid)
        pref = await session.get(UserPreference, uid)
        if owner is None or owner.user_id != uid or cursor is None or pref and not pref.personalization_enabled:
            return None
        if cursor.status == "done" or cursor.attempts >= 3:
            return None
        if cursor.status == "running" and cursor.lease_until and cursor.lease_until > now:
            return "busy"
        policy = await session.get(LearnerMemoryPolicy, uid)
        stmt = select(Message).where(Message.tenant_id == tid, Message.session_id == sid,
            Message.role == "user", tuple_(Message.created_at, Message.id) <= (cursor.target_at, cursor.target_id))
        if cursor.processed_at is not None:
            position = (cursor.processed_at, cursor.processed_id)
            stmt = stmt.where(tuple_(Message.created_at, Message.id) >= position if cursor.processed_offset
                              else tuple_(Message.created_at, Message.id) > position)
        messages = (await session.scalars(stmt.order_by(Message.created_at, Message.id).limit(MAX_TURNS))).all()
        if not messages:
            cursor.status = "done"
            return None
        segments, progress = [], None
        cutoff = policy.extraction_after if policy else None
        for message in messages:
            offset = cursor.processed_offset if cursor.processed_id == message.id else 0
            end = min(len(message.content), offset + _MAX_MSG_CHARS)
            complete = end >= len(message.content)
            progress = (message.created_at, message.id, 0 if complete else end)
            if cutoff is None or message.created_at > cutoff:
                segments.append(SimpleNamespace(id=message.id, role=message.role,
                    content=message.content[offset:end], created_at=message.created_at, meta_json=message.meta_json,
                    offset=offset, source_event_id=f"{message.id}:{offset}"))
            if not complete:
                break
        cursor.status, cursor.lease, cursor.lease_until = "running", lease, now + timedelta(seconds=90)
        cursor.attempts += 1
        cursor.error = None
        org_ids = tuple(str(v) for v in (await session.scalars(select(OrgMember.org_id).where(OrgMember.user_id == uid))).all())
        return {"lease": lease, "revision": policy.revision if policy else 0,
                "messages": segments, "progress": progress, "org_ids": org_ids}


async def _fail_reflection(tenant_id, user_id, session_id, claim, error):
    from eduagents_api.db import tenant_session
    from eduagents_api.learner_memory import lock_memory
    from eduagents_api.models import LearnerMemoryCursor

    async with tenant_session(tenant_id) as session:
        await lock_memory(session, user_id)
        cursor = await session.get(LearnerMemoryCursor, uuid.UUID(str(session_id)))
        if cursor is not None and cursor.lease == claim["lease"]:
            cursor.status = "failed" if cursor.attempts >= 3 else "pending"
            cursor.error, cursor.lease, cursor.lease_until = error[:512], None, None
    log.warning("memory_extraction_failed", session_id=str(session_id), error=error)


async def reflect_session(ctx: dict, tenant_id: str, user_id: str, session_id: str,
                          gateway: ModelGateway | None = None) -> str:
    """Process one leased source range; only a successful transaction advances."""
    from eduagents_api.db import tenant_session
    from eduagents_api.deps import AuthContext
    from eduagents_api.learner_memory import lock_memory
    from eduagents_api.memory_work import request_reflection
    from eduagents_api.models import (
        ChatSession,
        KnowledgeComponent,
        LearnerMemoryCursor,
        LearnerMemoryPolicy,
        OrgMember,
        UserPreference,
    )
    from eduagents_api.services import persist_learner_insights

    from .enrichment import get_worker_gateway

    settings = get_settings()
    if gateway is None:
        if settings.gateway_mode == "stub":
            return "skipped"
        gateway = get_worker_gateway(settings)
    claim = await _claim_reflection(tenant_id, user_id, session_id)
    if claim is None:
        return "recorded:0"
    if claim == "busy":
        return "busy"
    messages = claim["messages"]
    async with tenant_session(tenant_id, org_ids=claim["org_ids"]) as session:
        kc_rows = (await session.scalars(select(KnowledgeComponent).where(
            KnowledgeComponent.superseded_by_id.is_(None)).order_by(KnowledgeComponent.created_at))).all()
        vocab = [(str(r.id), r.canonical_name, list(r.aliases or [])) for r in kc_rows]
        scopes = {str(r.id): str(r.kb_id) for r in kc_rows}
    insight_rows, outcome = [], "no_match" if vocab else "no_vocab"
    if messages and vocab:
        # Keep full metadata for cross-course ambiguity checks, even when the
        # bounded model vocabulary cannot list every visible course concept.
        payload = {
            "knowledge_components": [
                {"kc_id": kc_id, "kc_name": name, "aliases": aliases, "kb_id": scopes[kc_id]}
                for kc_id, name, aliases in select_model_vocabulary(vocab, messages, scopes)
            ],
            "messages": [
                {"source_message_id": str(message.id),
                 "kb_ids": (message.meta_json or {}).get("kb_ids") or [],
                 "offset": message.offset, "content": message.content}
                for message in messages
            ],
        }
        try:
            async with asyncio.timeout(60):
                result = await gateway.chat(ChatRequest(messages=(
                    ChatMessage(role="system", content=_load_prompt("chat_reflect.md")),
                    ChatMessage(role="user", content=json.dumps(payload, ensure_ascii=False)),
                ),
                    tier=Tier.cheap, temperature=0.0, json_mode=True, feature="chat_reflect",
                    tenant_id=str(tenant_id), user_id=str(user_id)))
            data = parse_json_object(result.text)
            insights = data.get("insights") if isinstance(data, dict) else None
            if not isinstance(insights, list):
                await _fail_reflection(tenant_id, user_id, session_id, claim, "invalid_response")
                return "parse_failed"
            # A partially fabricated response is an unsuccessful batch. Do not
            # advance past valid source messages merely because the matcher
            # safely dropped unsupported quotes from the model output.
            ungrounded = any(
                isinstance(item, dict) and isinstance(item.get("evidence"), str)
                and item["evidence"].strip() and not any(
                    item["evidence"].strip() in message.content
                    and (not item.get("source_message_id")
                         or str(message.id) == str(item["source_message_id"]))
                    for message in messages)
                for item in insights[:_MAX_INSIGHTS]
            )
            if ungrounded:
                await _fail_reflection(tenant_id, user_id, session_id, claim, "ungrounded_response")
                return "ungrounded_response"
            insight_rows = grounded_insight_rows(insights, vocab, messages, kc_scopes=scopes)
        except BaseException as exc:
            await _fail_reflection(tenant_id, user_id, session_id, claim, type(exc).__name__)
            if not isinstance(exc, Exception):
                raise
            return "model_failed"
    uid = uuid.UUID(str(user_id))
    auth = AuthContext(user_id=uid, tenant_id=uuid.UUID(str(tenant_id)), role="student", jti="")
    report = {}
    try:
        async with tenant_session(tenant_id) as session:
            await lock_memory(session, uid)
            owner = await session.get(ChatSession, uuid.UUID(str(session_id)))
            cursor = await session.get(LearnerMemoryCursor, uuid.UUID(str(session_id)))
            if owner is None or owner.user_id != uid or cursor is None:
                return "no_messages"
            if cursor.lease != claim["lease"]:
                return "stale"
            policy = await session.get(LearnerMemoryPolicy, uid)
            pref = await session.get(UserPreference, uid)
            if (policy.revision if policy else 0) != claim["revision"] or pref and not pref.personalization_enabled:
                cursor.status, cursor.lease, cursor.lease_until = "pending", None, None
                cursor.error = "memory_revision_changed"
                return "recorded:0"
            # Requery memberships inside the commit transaction before validating
            # source/course attribution; extraction never supplies its own grant.
            current_orgs = tuple(str(v) for v in (await session.scalars(select(OrgMember.org_id).where(OrgMember.user_id == uid))).all())
            if current_orgs:
                from sqlalchemy import text
                await session.execute(text("SELECT set_config('app.org_ids', :oids, true)"), {"oids": ",".join(current_orgs)})
            auth = AuthContext(user_id=uid, tenant_id=uuid.UUID(str(tenant_id)), role="student", jti="", org_ids=current_orgs)
            await persist_learner_insights(session, auth, insight_rows, source="chat_reflection",
                session_id=session_id, memory_revision=claim["revision"], report=report)
            if report.get("stale_revision"):
                cursor.status, cursor.lease, cursor.lease_until = "pending", None, None
                cursor.error = "memory_revision_changed"
                return "recorded:0"
            cursor.processed_at, cursor.processed_id, cursor.processed_offset = claim["progress"]
            cursor.status = "done" if (cursor.processed_at, cursor.processed_id) >= (cursor.target_at, cursor.target_id) and not cursor.processed_offset else "pending"
            cursor.attempts, cursor.error, cursor.lease, cursor.lease_until = 0, None, None, None
    except Exception as exc:
        await _fail_reflection(tenant_id, user_id, session_id, claim, type(exc).__name__)
        raise
    pool = ctx.get("redis") or ctx.get("arq")
    if pool is not None:
        try:
            await request_reflection(tenant_id, user_id, session_id, pool, extend=False)
        except Exception as exc:
            log.warning("memory_extraction_enqueue_failed", error=type(exc).__name__)
    log.info("reflect_done", session_id=str(session_id), insights=report.get("inserted", 0),
             rejected=report.get("rejected", 0))
    return f"recorded:{report.get('inserted', 0)}" if insight_rows else outcome
