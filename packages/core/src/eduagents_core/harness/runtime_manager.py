"""Bounded idle runtime cache; callers still hold the durable thread lock/fence."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from ..gateway.base import GatewayError
from ..logging import get_logger
from ..runtime_resources import metrics
from .cleanup import complete_cleanup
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
        # Retiring processes still occupy an instance slot until shutdown
        # finishes. Their I/O never runs while holding the registry mutex.
        self.closing = {}

    def start(self):
        if self.reaper is None:
            self.reaper = asyncio.create_task(self._reap())

    async def _reap(self):
        while True:
            await asyncio.sleep(min(1, self.settings.harness_runtime_idle_seconds))
            await self._reap_idle()

    def _retire(self, key, entry):
        """Called under lock after removing the exact registry entry."""
        task = asyncio.create_task(self._close_entry(key, entry))
        self.closing[key] = task
        return task

    async def _close_entry(self, key, entry):
        try:
            await entry.runtime.close()
        except BaseException as exc:
            metrics.increment("harness_runtime_close_failed")
            get_logger("harness_runtime").error("runtime_close_failed", error_type=type(exc).__name__)
            # A failed shutdown retains its slot; do not assume the process died.
            raise
        else:
            async with self.lock:
                if self.closing.get(key) is asyncio.current_task():
                    self.closing.pop(key)

    async def _reap_idle(self):
        async with self.lock:
            candidates = [(key, entry, entry.touched, dict(entry.context_state or {}))
                          for key, entry in self.entries.items() if not entry.active]
        retiring = []
        for key, entry, touched, context in candidates:
            reason = "idle" if time.monotonic() - touched >= self.settings.harness_runtime_idle_seconds else None
            if reason is None and self.validator and context:
                try:
                    await self.validator(context)
                except GatewayError:
                    reason = "context"
                except Exception as exc:
                    reason = "validation_failed"
                    get_logger("harness_runtime").warning("runtime_validation_failed", error_type=type(exc).__name__)
            if reason is None:
                continue
            async with self.lock:
                # Validation/shutdown can overlap a lease. Never evict a reused
                # entry, its replacement, or a newly rebound context.
                if self.entries.get(key) is not entry or entry.active or entry.touched != touched:
                    continue
                self.entries.pop(key)
                if reason == "context":
                    entry.runtime._error = GatewayError("HARNESS_CONTEXT_INVALIDATED", "上下文已失效")
                retiring.append(self._retire(key, entry))
                metrics.increment({"idle": "harness_runtime_idle_evictions",
                                   "context": "harness_runtime_context_evictions",
                                   "validation_failed": "harness_runtime_validation_failed"}[reason])
        # close() owns and observes these tasks even if the reaper is cancelled.
        await asyncio.gather(*(asyncio.shield(task) for task in retiring), return_exceptions=True)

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
        archive_digest = fingerprint(record.native_archive)
        while True:
            async with self.lock:
                if self.closed:
                    raise GatewayError("HARNESS_RUNTIME_CLOSED", "服务正在关闭")
                # The same business thread waits for its old process to exit;
                # unrelated healthy entries remain available during shutdown.
                pending = [task for old, task in self.closing.items() if old[:3] == key[:3]]
                entry = self.entries.get(key)
                if entry and entry.active:
                    raise GatewayError("HARNESS_THREAD_BUSY", "同一会话正在执行")
                if entry and (entry.signature != signature or entry.archive_digest != archive_digest
                              or not entry.runtime.healthy):
                    self.entries.pop(key)
                    pending.append(self._retire(key, entry))
                    entry = None
                for old in [k for k, e in self.entries.items() if k[:3] == key[:3] and k != key and not e.active]:
                    outdated = self.entries.pop(old)
                    outdated.runtime._error = GatewayError("HARNESS_CONTEXT_INVALIDATED", "上下文代际已变化")
                    pending.append(self._retire(old, outdated))
                if not pending and entry is None:
                    if len(self.entries) + len(self.closing) >= self.settings.harness_runtime_max_instances:
                        candidates = [(e.touched, k) for k, e in self.entries.items() if not e.active]
                        if candidates:
                            _, oldest = min(candidates)
                            pending.append(self._retire(oldest, self.entries.pop(oldest)))
                            metrics.increment("harness_runtime_capacity_evictions")
                        elif self.closing:
                            pending.append(next(iter(self.closing.values())))
                        else:
                            raise GatewayError("HARNESS_RUNTIME_CAPACITY", "运行时容量已满，请稍后重试")
                    else:
                        entry = Entry(HarnessGateway(gateway, settings=self.settings), signature,
                                      archive_digest, time.monotonic())
                        self.entries[key] = entry
                        metrics.increment("harness_runtime_created")
                elif not pending:
                    metrics.increment("harness_runtime_reused")
                if not pending:
                    entry.runtime.timeout = timeout or self.settings.harness_timeout_seconds
                    entry.active = True
                    entry.context_state = {field: state[field] for field in (
                        "user_id", "tenant_id", "_context_thread_id", "_context_generation", "_thread_lock_owner") if field in state}
                    break
            await asyncio.gather(*(asyncio.shield(task) for task in pending))
        try:
            yield entry.runtime
        except BaseException:
            try:
                await complete_cleanup(entry.runtime.close())
            except Exception as exc:
                metrics.increment("harness_runtime_close_failed")
                get_logger("harness_runtime").error("runtime_close_failed", error_type=type(exc).__name__)
            raise
        finally:
            async def release():
                async with self.lock:
                    entry.active = False
                    entry.touched = time.monotonic()
                    entry.archive_digest = fingerprint(entry.runtime.native_archive)
                    entry.runtime.detach_turn()
                    if not entry.runtime.healthy and self.entries.get(key) is entry:
                        self.entries.pop(key, None)
                        closing = getattr(entry.runtime, "_close_task", None)
                        if closing is not None and not closing.done():
                            self._retire(key, entry)
            await complete_cleanup(release())

    async def close(self):
        async with self.lock:
            self.closed = True
        if self.reaper:
            self.reaper.cancel()
            await asyncio.gather(self.reaper, return_exceptions=True)
        async with self.lock:
            for key, entry in list(self.entries.items()):
                self._retire(key, entry)
            self.entries.clear()
            pending = list(self.closing.values())
        results = await asyncio.gather(*(asyncio.shield(task) for task in pending), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
