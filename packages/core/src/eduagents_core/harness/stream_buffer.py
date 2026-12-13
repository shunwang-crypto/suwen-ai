"""Bounded task-progress transport; PostgreSQL task state remains authoritative."""

from __future__ import annotations

import asyncio
import json
from collections import deque

from ..runtime_resources import metrics


class TaskEventBuffer:
    def __init__(self, max_events=128, max_bytes=4 * 1024 * 1024):
        if max_events < 1 or max_bytes < 64:
            raise ValueError("task stream needs at least one event and 64 control-event bytes")
        self.max_events, self.max_bytes = max_events, max_bytes
        self.events = deque()
        self.bytes = self.peak_bytes = self.peak_events = 0
        self.overflowed = False
        self.ready = asyncio.Event()

    @staticmethod
    def _key(event):
        kind = event.get("kind")
        state = event.get("state") if isinstance(event.get("state"), dict) else {}
        attempt = event.get("attempt_id") or event.get("request_id") or state.get("_active_request") or state.get("request_id")
        if attempt is None or kind not in {"state", "progress", "tool"}:
            return None
        return (kind, str(attempt), event.get("thread_id") or state.get("_context_thread_id"),
                event.get("agent_name") or state.get("_agent_name"),
                event.get("tool"), event.get("status"))

    def _fail(self, code):
        self.events.clear()
        control = {"kind": "error", "code": code, "message": "进度已停止，请读取任务状态。"}
        error = json.dumps(control, ensure_ascii=False, separators=(",", ":")).encode()
        if len(error) > self.max_bytes:
            control.pop("message")
            error = json.dumps(control, separators=(",", ":")).encode()
        # The control event replaces progress and has a fixed, small size.
        self.events.append((error, None))
        self.bytes = len(error)
        self.overflowed = True
        metrics.increment("task_stream_overflow")
        self.ready.set()

    def publish(self, event):
        if self.overflowed:
            return
        if not isinstance(event, dict):
            self._fail("HARNESS_STREAM_EVENT_INVALID")
            return
        try:
            # Freeze nested mutable state and retain encoded bytes, rather than
            # a second graph of all evidence/plan dictionaries per progress event.
            encoded = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()
            key = self._key(event)
        except (TypeError, ValueError):
            self._fail("HARNESS_STREAM_EVENT_INVALID")
            return
        replacing = bool(key is not None and self.events and self.events[-1][1] == key)
        previous = len(self.events[-1][0]) if replacing else 0
        size = self.bytes - previous + len(encoded)
        count = len(self.events) + (not replacing)
        if size > self.max_bytes or count > self.max_events:
            self._fail("HARNESS_STREAM_OVERFLOW")
            return
        if replacing:
            self.events.pop()
            metrics.increment("task_stream_coalesced")
        self.events.append((encoded, key))
        self.bytes = size
        self.peak_bytes, self.peak_events = max(self.peak_bytes, size), max(self.peak_events, len(self.events))
        metrics.gauge("task_stream_buffer_peak_bytes_latest", self.peak_bytes)
        self.ready.set()

    async def get(self):
        await self.ready.wait()
        return self.get_nowait()

    def get_nowait(self):
        if not self.events:
            raise asyncio.QueueEmpty()
        encoded, _key = self.events.popleft()
        self.bytes -= len(encoded)
        if not self.events:
            self.ready.clear()
        return json.loads(encoded)

    def empty(self):
        return not self.events
