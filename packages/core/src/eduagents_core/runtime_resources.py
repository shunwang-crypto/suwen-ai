"""Bounded process admission and diagnostic samples, independent of Agent loops."""

from __future__ import annotations

import asyncio
import math
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager


class ResourceMetrics:
    def __init__(self, samples=1024):
        self.counters = defaultdict(int)
        self.gauges = defaultdict(int)
        self.timings = defaultdict(lambda: deque(maxlen=samples))

    def increment(self, name, value=1):
        self.counters[name] += value

    def gauge(self, name, value):
        self.gauges[name] = value

    def observe(self, name, value):
        self.timings[name].append(float(value))

    def snapshot(self):
        timings = {}
        for name, samples in self.timings.items():
            values = sorted(samples)
            timings[name] = {"samples": len(values), **{
                f"p{percentile}": values[max(0, math.ceil(len(values) * percentile / 100) - 1)]
                for percentile in (50, 95, 99)
            }}
        requests = self.counters.get("provider_requests", 0)
        return {"scope": "process", "counters": dict(self.counters), "gauges": dict(self.gauges),
                "timings_ms": timings, "provider_429_ratio": self.counters.get("provider_429", 0) / requests if requests else 0,
                "provider_success_ratio": self.counters.get("provider_success", 0) / requests if requests else 0}


metrics = ResourceMetrics()


class TaskAdmission:
    def __init__(self, capacity, max_waiters, timeout, *, name="harness", observer=None):
        self.capacity, self.max_waiters, self.timeout = capacity, max_waiters, timeout
        self.name, self.metrics = name, observer or metrics
        self._semaphore = asyncio.Semaphore(capacity)
        self.admitted = self.active = self.waiting = 0

    def _observe(self):
        self.metrics.gauge(f"{self.name}_active", self.active)
        self.metrics.gauge(f"{self.name}_waiting", self.waiting)

    @asynccontextmanager
    async def slot(self):
        from .gateway.base import GatewayError

        prefix = "MODEL" if self.name == "model" else "RETRIEVAL" if self.name == "retrieval" else "HARNESS"
        if self.admitted >= self.capacity + self.max_waiters:
            self.metrics.increment(f"{self.name}_rejected")
            error = GatewayError(prefix + "_OVERLOADED", "任务队列已满，请稍后重试")
            error.retry_after_seconds = 1
            raise error
        self.admitted += 1
        self.waiting += 1
        self._observe()
        acquired = False
        started = time.perf_counter()
        try:
            try:
                async with asyncio.timeout(self.timeout):
                    await self._semaphore.acquire()
                acquired = True
            except TimeoutError as exc:
                self.metrics.increment(f"{self.name}_wait_timeout")
                raise GatewayError(prefix + "_QUEUE_TIMEOUT", "任务等待超时，请稍后重试") from exc
            finally:
                self.waiting -= 1
                self.metrics.observe(f"{self.name}_queue_wait", (time.perf_counter() - started) * 1000)
                self._observe()
            self.active += 1
            self._observe()
            run_started = time.perf_counter()
            try:
                yield
            finally:
                self.metrics.observe(f"{self.name}_end_to_end", (time.perf_counter() - started) * 1000)
                self.metrics.observe(f"{self.name}_execution", (time.perf_counter() - run_started) * 1000)
                self.active -= 1
        finally:
            self.admitted -= 1
            if acquired:
                self._semaphore.release()
            self._observe()
