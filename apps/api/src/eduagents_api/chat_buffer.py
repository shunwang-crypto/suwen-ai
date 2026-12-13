"""A detached SSE subscriber cannot retain an unbounded producer transcript."""

from __future__ import annotations

import asyncio
import io
from collections import deque

import orjson
from eduagents_core.runtime_resources import metrics


class TextAccumulator:
    """Retain the answer without one Python string object per tiny delta."""
    def __init__(self):
        self.buffer = io.StringIO()
        self.characters = 0

    def append(self, value):
        self.buffer.write(value)
        self.characters += len(value)

    def __iter__(self):
        return iter((self.buffer.getvalue(),))

    def __bool__(self):
        return self.characters > 0


class ChatEventBuffer:
    def __init__(self, max_events=128, max_chars=65536):
        self.max_events, self.max_chars = max_events, max_chars
        self.events = deque()
        self.chars = self.peak_chars = self.peak_events = 0
        self.finished = self.detached = False
        self.ready = asyncio.Event()

    @staticmethod
    def _text(event):
        if event.get("event") not in {"token", "delta"}:
            return None
        try:
            value = orjson.loads(event.get("data", ""))
            return value if isinstance(value, dict) and isinstance(value.get("text"), str) else None
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _size(event):
        return len(str(event.get("data", ""))) + len(str(event.get("event", "")))

    def publish(self, event):
        if self.detached or self.finished:
            return
        candidate = event
        replacing = False
        previous_size = 0
        if self.events:
            old, new = self._text(self.events[-1]), self._text(event)
            if old is not None and new is not None and len(old["text"]) + len(new["text"]) <= 16384 and self.events[-1]["event"] == event["event"]:
                if {k: v for k, v in old.items() if k != "text"} == {k: v for k, v in new.items() if k != "text"}:
                    candidate = {**event, "data": orjson.dumps({**new, "text": old["text"] + new["text"]}).decode()}
                    replacing, previous_size = True, self._size(self.events[-1])
        projected = self.chars - previous_size + self._size(candidate)
        count = len(self.events) + (not replacing)
        if projected > self.max_chars or count > self.max_events:
            self.events.clear()
            error = {"event": "error", "data": orjson.dumps({"code": "CHAT_SUBSCRIBER_TOO_SLOW",
                "message": "连接接收过慢，请重新打开会话查看已保存的回答"}).decode()}
            self.events.append(error)
            self.chars = self._size(error)
            self.detached = self.finished = True
            metrics.increment("chat_slow_subscriber")
        else:
            if replacing:
                self.events.pop()
            self.events.append(candidate)
            self.chars = projected
            self.peak_chars = max(self.peak_chars, self.chars)
            self.peak_events = max(self.peak_events, len(self.events))
            metrics.gauge("chat_buffer_last_peak_chars", self.peak_chars)
            metrics.gauge("chat_buffer_last_peak_events", self.peak_events)
        self.ready.set()

    def finish(self):
        self.finished = True
        self.ready.set()

    def detach(self):
        self.detached = True
        self.events.clear()
        self.chars = 0
        self.ready.set()
        metrics.increment("chat_subscriber_disconnected")

    async def subscribe(self):
        try:
            while True:
                if self.events:
                    event = self.events.popleft()
                    self.chars -= self._size(event)
                    yield event
                elif self.finished or self.detached:
                    return
                else:
                    self.ready.clear()
                    await self.ready.wait()
        finally:
            self.detach()
