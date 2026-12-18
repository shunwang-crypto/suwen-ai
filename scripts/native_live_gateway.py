"""Opt-in metadata timing for live native smoke; never log model content/keys.

Wrap the existing ModelGateway during an isolated canary. All credentials,
budget checks, provider retries and usage settlement stay in that gateway.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections import Counter

from eduagents_core.gateway.base import ChatResult, StreamDelta
from eduagents_core.gateway.capacity import estimate_request_tokens


class ObservedGateway:
    def __init__(self, gateway, emit):
        self.gateway, self.emit = gateway, emit
        self.calls = Counter()

    def __getattr__(self, name):
        return getattr(self.gateway, name)

    def _begin(self, req, streaming):
        self.calls[req.request_id] += 1
        identity = {"request_id": req.request_id, "call_index": self.calls[req.request_id], "feature": req.feature}
        schemas = json.dumps(req.tools, sort_keys=True, ensure_ascii=False)
        self.emit({**identity, "stage": "model_dispatch", "streaming": streaming,
                   "message_count": len(req.messages), "estimated_input_tokens": estimate_request_tokens(req),
                   "max_tokens": req.max_tokens, "tool_count": len(req.tools),
                   "tool_names": [item["function"]["name"] for item in req.tools],
                   "schema_chars": len(schemas), "schema_sha256": hashlib.sha256(schemas.encode()).hexdigest()})
        return identity, time.monotonic()

    def _finish(self, identity, started, result):
        self.emit({**identity, "stage": "model_result", "elapsed_ms": round((time.monotonic()-started)*1000),
                   "model": result.model, "mode": result.mode, "finish_reason": result.finish_reason,
                   "prompt_tokens": result.prompt_tokens, "completion_tokens": result.completion_tokens,
                   "cost_cny": result.cost_cny, "provider_latency_ms": result.latency_ms,
                   "tool_calls": [item["function"]["name"] for item in result.tool_calls]})

    def _failure(self, identity, started, error):
        self.emit({**identity, "stage": "model_failure", "elapsed_ms": round((time.monotonic()-started)*1000),
                   "error_type": type(error).__name__, "error_code": getattr(error, "code", None),
                   "http_status": getattr(error, "status_code", None),
                   "provider_attempts": getattr(error, "provider_attempts", ())})

    async def chat(self, req):
        identity, started = self._begin(req, False)
        try:
            result = await self.gateway.chat(req)
        except BaseException as error:
            self._failure(identity, started, error)
            raise
        self._finish(identity, started, result)
        return result

    async def stream_chat(self, req):
        identity, started = self._begin(req, True)
        first = True
        iterator = self.gateway.stream_chat(req)
        primary_error = None
        try:
            async for item in iterator:
                if first:
                    self.emit({**identity, "stage": "model_first_item", "elapsed_ms": round((time.monotonic()-started)*1000)})
                    first = False
                if isinstance(item, ChatResult):
                    self._finish(identity, started, item)
                elif not isinstance(item, StreamDelta):
                    raise TypeError("Unexpected model stream item")
                yield item
        except BaseException as error:
            primary_error = error
            self._failure(identity, started, error)
            raise
        finally:
            try:
                await iterator.aclose()
            except BaseException as error:
                self.emit({**identity, "stage": "model_cleanup_failure", "error_type": type(error).__name__})
                if primary_error is None:
                    raise
