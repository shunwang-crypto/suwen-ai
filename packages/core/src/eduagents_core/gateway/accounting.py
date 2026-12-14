"""Provider-attempt accounting metadata, independent of native Agent sessions."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from time import perf_counter
from uuid import uuid4

import httpx

from ..logging import get_logger
from .base import BudgetExceeded, BudgetReservation, CredentialSource, GatewayError, UsageEvent

log = get_logger("provider_accounting")


@dataclass
class ProviderScope:
    tickets: deque = field(default_factory=deque)
    handled_tickets: set = field(default_factory=set)
    attempts: list = field(default_factory=list)
    fatal_error: Exception | None = None

    def summary(self):
        return tuple({"id": attempt.id, "status": attempt.status, "model": attempt.model,
                      "credential_source": attempt.source, "cost_cny": attempt.cost, "invoked": attempt.sent,
                      "prompt_tokens": attempt.input_tokens, "completion_tokens": attempt.output_tokens}
                     for attempt in self.attempts)


def ticket_key(ticket):
    return ticket.id if isinstance(ticket, BudgetReservation) else str(ticket)


def failure_status(exc, sent):
    if not sent:
        return "not_sent"
    cause = exc
    while cause is not None:
        if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
            return "not_sent"
        cause = cause.__cause__
    if getattr(exc, "status_code", None) in {400, 401, 403, 404, 422, 429}:
        return "known_zero"
    return "unknown"


class ProviderAttempt:
    def __init__(self, gateway, request, config, *, model, source, provider, free=False):
        self.gateway, self.request = gateway, request
        self.scope = request._provider_scope
        self.model, self.source, self.provider = model, source, provider
        self.free = free or source != CredentialSource.platform.value
        self.prices = (getattr(config, "input_price_per_m", 0), getattr(config, "output_price_per_m", 0))
        self.ticket = None
        self.id, self.started = uuid4().hex, perf_counter()
        self.status, self.cost = "pending", 0.0
        self.input_tokens = self.output_tokens = 0
        self.sent = self.finished = False

    def event(self):
        return UsageEvent(request_id=self.request.request_id, tenant_id=self.request.tenant_id,
            user_id=self.request.user_id, feature=self.request.feature, model=self.model,
            tier=self.request.tier.value, prompt_tokens=self.input_tokens,
            completion_tokens=self.output_tokens, cached_tokens=0, cost_cny=self.cost,
            latency_ms=int((perf_counter()-self.started)*1000),
            mode="live" if self.status == "actual" else "usage_unknown" if self.status == "unknown" else "pending" if self.status == "pending" else "error",
            credential_source=self.source, provider=self.provider,
            platform_billed_cost_cny=self.cost if not self.free else 0,
            billing_reference=f"attempt:{self.id}", settlement_id=self.id,
            usage_status=self.status, provider_attempt_number=len(self.scope.attempts))

    async def begin(self):
        guard = self.gateway._guard
        if not self.free:
            if self.scope.tickets:
                self.ticket = self.scope.tickets.popleft()
            elif guard is not None and hasattr(guard, "reserve"):
                try:
                    _, self.ticket = await guard.reserve(self.request.tenant_id, self.request.user_id,
                        self.request.tier.value, self.request.billing_reference or self.request.request_id)
                except GatewayError as exc:
                    if isinstance(exc, BudgetExceeded) or exc.code in {"INSUFFICIENT_CREDITS", "ACCOUNT_DISABLED"}:
                        self.scope.fatal_error = exc
                        raise
                    log.error("provider_reservation_failed", error_type=type(exc).__name__)
                except Exception as exc:  # noqa: BLE001 - PG may still record a soft-budget attempt
                    log.error("provider_reservation_failed", error_type=type(exc).__name__)
            if self.ticket is not None:
                self.scope.handled_tickets.add(ticket_key(self.ticket))
            if isinstance(self.ticket, BudgetReservation):
                self.id = self.ticket.id
        self.scope.attempts.append(self)
        recorded = await self.emit("pending")
        if not recorded and not self.free and self.request.user_id and self.request.tenant_id and (guard is not None or self.gateway._sink is not None):
            self.scope.fatal_error = GatewayError("BILLING_UNAVAILABLE", "费用记录服务暂不可用，请稍后重试")
            raise self.scope.fatal_error

    async def emit(self, phase):
        event, guard = self.event(), self.gateway._guard
        recorded = phase == "pending" and self.ticket is not None and not isinstance(self.ticket, BudgetReservation)
        if guard is not None and self.ticket is not None:
            operation = getattr(guard, "note_attempt", None) if phase == "pending" else getattr(guard, "mark_unknown", None) if self.status == "unknown" else guard.settle
            if operation is not None:
                try:
                    recorded = await operation(event, self.ticket) is not False
                except Exception as exc:  # noqa: BLE001 - keep replay metadata/errors observable
                    log.error("provider_budget_record_failed", attempt_id=self.id, status=self.status,
                              error_type=type(exc).__name__)
        if self.gateway._sink is not None:
            try:
                persisted = await self.gateway._sink(event) is not False
                recorded = recorded or persisted
                if persisted and phase != "pending" and guard is not None and hasattr(guard, "ack_usage"):
                    await guard.ack_usage(event)
                if not persisted:
                    log.error("provider_usage_sink_rejected", attempt_id=self.id, status=self.status)
            except GatewayError as exc:
                if phase == "pending" and exc.code == "ACCOUNT_DISABLED":
                    self.scope.fatal_error = exc
                    raise
                log.error("provider_usage_record_failed", attempt_id=self.id, status=self.status,
                          error_type=type(exc).__name__)
            except Exception as exc:  # noqa: BLE001 - Redis outbox retries persistence
                log.error("provider_usage_record_failed", attempt_id=self.id, status=self.status,
                          error_type=type(exc).__name__)

        return recorded

    async def finish(self, status, usage=None):
        if self.finished:
            return
        self.finished = True
        self.status = status
        if usage is not None:
            self.input_tokens = getattr(usage, "prompt_tokens", 0) or 0
            self.output_tokens = getattr(usage, "completion_tokens", 0) or 0
            if not self.free:
                self.cost = (self.input_tokens*self.prices[0] + self.output_tokens*self.prices[1])/1_000_000
        async def record():
            async with asyncio.timeout(10):
                await self.emit("finished")
        task = asyncio.create_task(record())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # The independent record task remains bounded by its deadline.
                task.add_done_callback(_record_error)
            raise
        except Exception as exc:  # noqa: BLE001 - preserve the provider outcome
            log.error("provider_accounting_failed", attempt_id=self.id, error_type=type(exc).__name__)


def _record_error(task):
    if not task.cancelled() and task.exception() is not None:
        log.error("provider_accounting_failed", error_type=type(task.exception()).__name__)
