from __future__ import annotations

import uuid

from eduagents_core.gateway import GatewayError, UsageEvent
from eduagents_core.logging import get_logger
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from .auth_lifecycle import lock_auth_user
from .db import tenant_session
from .models import UsageLog, User

log = get_logger("usage")


async def persist_usage(event: UsageEvent) -> bool:
    """Gateway usage sink -> usage_log row. 每次 LLM 调用都可按 user/feature/model
    三维归因 (F10-A1 / M1-D4)。失败只记日志, 不打断业务链路。

    0006 预付额度: 钱包扣费挂在**同一事务**内 (不新开事务) —— usage_log 行与
    wallet_ledger/wallet_accounts 一起提交/一起回滚, 不出现"记了用量没扣钱"或
    反之的单边落账。cost_cny <= 0 (stub/replay/缓存命中/失败返还) 零成本直接跳过;
    余额允许扣到负值 (进行中调用不打断), 拦截在下一次请求的网关入口 precheck
    (wallet.WalletBudgetGuard -> 402 INSUFFICIENT_CREDITS)。
    """
    if not event.tenant_id:
        log.warning("usage_event_without_tenant", feature=event.feature)
        return False
    try:
        async with tenant_session(event.tenant_id) as session:
            await lock_auth_user(session, event.user_id)
            user = await session.get(User, uuid.UUID(event.user_id))
            if user is None or user.status in {"deleted", "deleting"}:
                # A late callback cannot resurrect erased personal usage. The
                # provider's external invoice remains outside this deletion.
                if event.usage_status == "pending":
                    raise GatewayError("ACCOUNT_DISABLED", "账号已不可用")
                return True
            if event.usage_status == "pending" and user.status != "active":
                raise GatewayError("ACCOUNT_DISABLED", "账号已不可用")
            status = event.usage_status
            if status == "legacy":
                status = "actual" if event.mode == "live" else "known_zero"
            identity = uuid.UUID(event.settlement_id) if event.settlement_id else uuid.uuid4()
            existing = await session.scalar(select(UsageLog).where(UsageLog.id == identity).with_for_update())
            if existing is not None and existing.usage_status == "unknown" and status == "pending":
                return True
            if existing is not None and existing.usage_status in {"actual", "known_zero", "not_sent", "legacy"}:
                if status in {"pending", "unknown"}:
                    return True
                if (existing.user_id != uuid.UUID(event.user_id) or existing.model != event.model
                    or existing.cost_cny != event.cost_cny):
                    log.error("usage_settlement_conflict", settlement_id=str(identity))
                    return False
                return True
            stmt = (
                insert(UsageLog)
                .values(
                    id=identity,
                    tenant_id=uuid.UUID(event.tenant_id),
                    request_id=event.request_id or "",
                    user_id=uuid.UUID(event.user_id),
                    feature=event.feature,
                    model=event.model,
                    tier=event.tier,
                    prompt_tokens=event.prompt_tokens,
                    completion_tokens=event.completion_tokens,
                    cached_tokens=event.cached_tokens,
                    cost_cny=event.cost_cny,
                    latency_ms=event.latency_ms,
                    mode=event.mode,
                    usage_status=status, provider_attempt_number=event.provider_attempt_number,
                    credential_source=event.credential_source,
                    provider=event.provider or event.credential_source,
                    platform_billed_cost_cny=event.platform_billed_cost_cny,
                )
                .on_conflict_do_nothing(index_elements=[UsageLog.id])
                .returning(UsageLog.id)
            )
            if existing is not None:
                for key, value in {
                    "prompt_tokens": event.prompt_tokens, "completion_tokens": event.completion_tokens,
                    "cached_tokens": event.cached_tokens, "cost_cny": event.cost_cny,
                    "platform_billed_cost_cny": event.platform_billed_cost_cny,
                    "latency_ms": event.latency_ms, "mode": event.mode, "usage_status": status,
                    "provider_attempt_number": event.provider_attempt_number,
                }.items():
                    setattr(existing, key, value)
            elif await session.scalar(stmt) is None:
                # A cross-tenant ID collision must never be acknowledged as a
                # successful replay of this caller's event.
                return False
            if (
                status == "actual"
                and event.user_id
                and event.credential_source == "platform"
                and event.platform_billed_cost_cny > 0
            ):
                from .wallet import get_wallet_service

                await get_wallet_service().consume(
                    session,
                    user_id=uuid.UUID(event.user_id),
                    cost_cny=event.platform_billed_cost_cny,
                    request_id=event.billing_reference or event.request_id,
                    feature=event.feature,
                )
        return True
    except GatewayError:
        raise
    except Exception as exc:
        log.error("usage_persist_failed", error_type=type(exc).__name__, settlement_id=event.settlement_id)
        return False
