"""Finite retries honor Retry-After and add jitter to exponential delays."""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime


def retry_after_seconds(error):
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {}) or {}
    value = headers.get("retry-after") or headers.get("Retry-After")
    if not value:
        return 0.0
    try:
        number = float(value)
        return max(0.0, number) if math.isfinite(number) else 0.0
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(value)
            return max(0.0, (date - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0


def retry_delay(attempt, error=None, *, jitter=0.25):
    return max(retry_after_seconds(error), min(8.0, 0.5 * (2 ** (attempt - 1)))) + random.uniform(0, jitter)


def retry_wait(settings):
    def wait(state):
        error = state.outcome.exception() if state.outcome and state.outcome.failed else None
        if retry_after_seconds(error) > settings.gateway_request_timeout_seconds:
            from .base import GatewayError

            result = GatewayError("UPSTREAM_RATE_LIMITED", "供应商要求稍后重试")
            result.retry_after_seconds = math.ceil(retry_after_seconds(error))
            raise result
        return retry_delay(state.attempt_number, error, jitter=settings.gateway_retry_jitter_seconds)
    return wait
