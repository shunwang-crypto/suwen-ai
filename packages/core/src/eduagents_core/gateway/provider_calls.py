"""One supplier-attempt boundary shared by chat, tools, reviews and streams."""

from __future__ import annotations

import time

from ..logging import get_logger
from ..runtime_resources import metrics
from .accounting import ProviderAttempt, failure_status
from .base import GatewayError
from .capacity import declared_model_limits, validate_completion
from .provider_quota import get_provider_limiter, settle_provider_reservation
from .retry_wait import retry_after_seconds

log = get_logger("provider_admission")


async def _settle(reservation, usage=None):
    await settle_provider_reservation(reservation, getattr(usage, "prompt_tokens", None),
                                      getattr(usage, "completion_tokens", None))


class MeteredStream:
    def __init__(self, stream, reservation, started, accounting=None):
        self.stream, self.reservation, self.started = stream, reservation, started
        self.iterator = stream.__aiter__()
        self.accounting = accounting
        self.usage = None
        self.closed = False
        self.touched = time.perf_counter()

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            chunk = await self.iterator.__anext__()
            if getattr(chunk, "usage", None) is not None:
                self.usage = chunk.usage
            if self.reservation and time.perf_counter() - self.touched >= 10:
                await self.reservation.touch()
                self.touched = time.perf_counter()
            return chunk
        except StopAsyncIteration:
            await self.close()
            metrics.increment("provider_success")
            raise
        except BaseException as exc:
            metrics.increment("provider_stream_failed")
            if getattr(exc, "status_code", None) == 429:
                metrics.increment("provider_429")
                if self.reservation:
                    try:
                        await self.reservation.limiter.cooldown(self.reservation, retry_after_seconds(exc))
                    except Exception as secondary:
                        log.error("provider_cooldown_failed", error_type=type(secondary).__name__)
            try:
                await self.close()
            except BaseException as secondary:
                metrics.increment("provider_stream_cleanup_failed")
                log.error("provider_stream_cleanup_failed", error_type=type(secondary).__name__)
            raise

    async def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            close = getattr(self.stream, "close", None) or getattr(self.stream, "aclose", None)
            if close is not None:
                await close()
        finally:
            if self.accounting is not None:
                await self.accounting.finish("actual" if self.usage is not None else "unknown", self.usage)
            await _settle(self.reservation, self.usage)
            metrics.observe("provider_latency", (time.perf_counter() - self.started) * 1000)
            if self.usage:
                metrics.increment("provider_input_tokens", self.usage.prompt_tokens)
                metrics.increment("provider_output_tokens", self.usage.completion_tokens)

    aclose = close


class ProviderCallsMixin:
    async def _provider_completion(self, client, *, billing_request=None, billing_config=None,
                                   credential_source="platform", provider="platform", free=False, **kwargs):
        if billing_request is not None and billing_request._provider_scope and billing_request._provider_scope.fatal_error:
            raise billing_request._provider_scope.fatal_error
        estimated_input = validate_completion(self._s, kwargs)
        limiter = get_provider_limiter()
        if self._s.provider_rate_limits and limiter is None:
            raise GatewayError("PROVIDER_QUOTA_UNAVAILABLE", "模型共享配额尚未初始化")
        extra = kwargs.get("extra_body", {})
        thinking = extra.get("enable_thinking")
        if isinstance(extra.get("thinking"), dict):
            thinking = extra["thinking"].get("type") != "disabled"
        output_budget = kwargs.get("max_tokens") or declared_model_limits(self._s, kwargs.get("model", ""),
            thinking=thinking)["default_output_tokens"]
        reservation = await limiter.reserve(base_url=str(getattr(client, "base_url", "")),
            api_key=str(getattr(client, "api_key", "")), model=kwargs.get("model", ""),
            input_tokens=estimated_input, max_output_tokens=output_budget) if limiter else None
        started = time.perf_counter()
        accounting = None
        if billing_request is not None and billing_request._provider_scope is not None:
            accounting = ProviderAttempt(self, billing_request, billing_config, model=kwargs.get("model", ""),
                source=credential_source, provider=provider, free=free)
        try:
            if accounting is not None:
                await accounting.begin()
                accounting.sent = True
            metrics.increment("provider_requests")
            response = await client.chat.completions.create(**kwargs)
        except BaseException as exc:
            if getattr(exc, "status_code", None) == 429:
                metrics.increment("provider_429")
                if limiter and reservation:
                    try:
                        await limiter.cooldown(reservation, retry_after_seconds(exc))
                    except Exception:
                        log.exception("provider_cooldown_failed")
            metrics.increment("provider_failed")
            if accounting is not None:
                await accounting.finish(failure_status(exc, accounting.sent))
            await _settle(reservation)
            metrics.observe("provider_latency", (time.perf_counter() - started) * 1000)
            raise
        if kwargs.get("stream"):
            return MeteredStream(response, reservation, started, accounting)
        usage = getattr(response, "usage", None)
        if accounting is not None:
            await accounting.finish("actual" if usage is not None else "unknown", usage)
        await _settle(reservation, usage)
        metrics.increment("provider_success")
        if usage:
            metrics.increment("provider_input_tokens", usage.prompt_tokens)
            metrics.increment("provider_output_tokens", usage.completion_tokens)
        metrics.observe("provider_latency", (time.perf_counter() - started) * 1000)
        return response
