"""Bounded idle runtime cache; callers still hold the durable thread lock/fence."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from ..gateway.base import GatewayError
from ..runtime_resources import metrics
from .gateway import HarnessGateway
from .tool_policy import fingerprint, skill_digest


@dataclass
class Entry:
    runtime: HarnessGateway
    signature: str
    archive_digest: str
    touched: float
    active: bool = False
    context_state: dict | None = None


class RuntimeManager:
    def __init__(self, settings):
        self.settings = settings
        self.entries = {}
        self.lock = asyncio.Lock()
        self.closed = False
        self.reaper = None
        self.validator = None

    def start(self):
        if self.reaper is None:
            self.reaper = asyncio.create_task(self._reap())

    async def _reap(self):
        while True:
            await asyncio.sleep(min(1, self.settings.harness_runtime_idle_seconds))
            async with self.lock:
                stale = [key for key, item in self.entries.items() if not item.active
                         and time.monotonic() - item.touched >= self.settings.harness_runtime_idle_seconds]
                if self.validator:
                    for key, item in list(self.entries.items()):
                        if item.active or key in stale or not item.context_state:
                            continue
                        try:
                            await self.validator(item.context_state)
                        except GatewayError:
                            stale.append(key)
                            item.runtime._error = GatewayError("HARNESS_CONTEXT_INVALIDATED", "上下文已失效")
                            metrics.increment("harness_runtime_context_evictions")
                        except Exception:
                            # A failed authority check makes this idle process unsafe to reuse.
                            stale.append(key)
                            metrics.increment("harness_runtime_validation_failed")
                for key in stale:
                    await self.entries.pop(key).runtime.close()
                    metrics.increment("harness_runtime_idle_evictions")

    @asynccontextmanager
    async def lease(self, *, gateway, record, thread_id, request, schemas, mcp_schemas=(), timeout=None):
        state = record.state
        key = (request.user_id, request.tenant_id, thread_id, record.native_session_id,
               state.get("_context_generation", 0))
        limits = getattr(gateway, "model_limits", lambda _req: {})(request)
        import inspect
        if inspect.isawaitable(limits):
            limits = await limits
        signature = fingerprint((schemas, mcp_schemas, skill_digest(), limits, request.tier.value,
                                 id(gateway), request.max_tokens, request.feature, request.model_override,
                                 state.get("_prompt_bundle"), state.get("owner_ids"), state.get("kb_ids"),
                                 [(Path(__file__).parent / name).read_text() for name in ("bridge.mjs", "education.patch.yml")],
                                 {name: getattr(self.settings, name) for name in (
                                     "harness_context_window_tokens", "harness_compaction_max_tokens",
                                     "harness_compaction_headroom_tokens", "harness_compaction_retain_ratio",
                                     "harness_native_extensions_enabled", "harness_mcp_timeout_seconds",
                                     "harness_tool_output_max_chars", "harness_max_model_calls")}))
        async with self.lock:
            if self.closed:
                raise GatewayError("HARNESS_RUNTIME_CLOSED", "服务正在关闭")
            entry = self.entries.get(key)
            if entry and entry.active:
                raise GatewayError("HARNESS_THREAD_BUSY", "同一会话正在执行")
            # Archive digest catches another worker's intervening successful turn.
            if entry and (entry.signature != signature or entry.archive_digest != fingerprint(record.native_archive)
                          or not entry.runtime.healthy):
                await self.entries.pop(key).runtime.close()
                entry = None
            # A changed generation/native ID must remove the old process as well.
            for old in [k for k, e in self.entries.items() if k[:3] == key[:3] and k != key and not e.active]:
                outdated = self.entries.pop(old).runtime
                outdated._error = GatewayError("HARNESS_CONTEXT_INVALIDATED", "上下文代际已变化")
                await outdated.close()
            if entry is None:
                if len(self.entries) >= self.settings.harness_runtime_max_instances:
                    candidates = [(e.touched, k) for k, e in self.entries.items() if not e.active]
                    if not candidates:
                        raise GatewayError("HARNESS_RUNTIME_CAPACITY", "运行时容量已满，请稍后重试")
                    _, oldest = min(candidates)
                    await self.entries.pop(oldest).runtime.close()
                    metrics.increment("harness_runtime_capacity_evictions")
                entry = Entry(HarnessGateway(gateway, settings=self.settings), signature,
                              fingerprint(record.native_archive), time.monotonic())
                self.entries[key] = entry
                metrics.increment("harness_runtime_created")
            else:
                metrics.increment("harness_runtime_reused")
            entry.runtime.timeout = timeout or self.settings.harness_timeout_seconds
            entry.active = True
            entry.context_state = {key: state[key] for key in (
                "user_id", "tenant_id", "_context_thread_id", "_context_generation", "_thread_lock_owner") if key in state}
        try:
            yield entry.runtime
        except BaseException:
            await entry.runtime.close()
            raise
        finally:
            async with self.lock:
                entry.active = False
                entry.touched = time.monotonic()
                entry.archive_digest = fingerprint(entry.runtime.native_archive)
                entry.runtime.detach_turn()
                if not entry.runtime.healthy:
                    self.entries.pop(key, None)

    async def close(self):
        self.closed = True
        if self.reaper:
            self.reaper.cancel()
            await asyncio.gather(self.reaper, return_exceptions=True)
        async with self.lock:
            entries, self.entries = list(self.entries.values()), {}
        await asyncio.gather(*(item.runtime.close() for item in entries))
