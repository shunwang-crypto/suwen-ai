"""Task lifecycle around native DSH sessions, without a host step interpreter."""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace

from ..gateway.base import BudgetExceeded, ChatRequest, GatewayError, Tier
from .cleanup import complete_cleanup
from .gateway import HarnessGateway


@dataclass
class TaskRecord:
    state: dict = field(default_factory=dict)
    status: str = "idle"
    pending: dict | None = None
    native_session_id: str = ""
    native_archive: dict[str, str] = field(default_factory=dict)


class MemoryTaskStore:
    def __init__(self):
        self.records = {}
        self.locks = {}

    async def load(self, thread_id):
        return copy.deepcopy(self.records.get(thread_id, TaskRecord()))

    async def save(self, thread_id, record):
        self.records[thread_id] = copy.deepcopy(record)

    @asynccontextmanager
    async def lock(self, thread_id):
        async with self.locks.setdefault(thread_id, asyncio.Lock()):
            yield


async def refresh_memory_context(deps, record, *, context=None, optional_snapshot=False):
    service = deps.memory or context
    if service is None or (deps.memory is None and not hasattr(service, "ensure_context")):
        return False
    admission = getattr(service, "ensure_context", None)
    context = await admission(record.state) if admission is not None else {}
    current = {}
    if deps.memory is not None:
        try:
            if optional_snapshot:
                async with asyncio.timeout(4):
                    current = await deps.memory.snapshot(record.state)
            else:
                current = await deps.memory.snapshot(record.state)
        except BudgetExceeded:
            raise
        except GatewayError as exc:
            if not optional_snapshot or exc.code == "HARNESS_CONTEXT_INVALIDATED":
                raise
            current = {"unavailable": True, "error": exc.code}
        except Exception as exc:
            if not optional_snapshot:
                raise
            current = {"unavailable": True, "error": type(exc).__name__}
    previous = record.state.get("_memory_context") or {}
    # Global policy revision only invalidates stale extraction workers. The
    # persisted per-session generation decides whether native context changes.
    changed = bool(context.get("rebuilt")) or (
        bool(previous) and previous.get("generation") != context.get("generation")
        and "generation" in previous and "generation" in context
    )
    if changed:
        record.native_archive = {}
        record.native_session_id = uuid.uuid4().hex
        record.state["_memory_context_rebuild"] = True
    record.state["_memory_context"] = {**current, **context}
    return changed


class AgentTask:
    """Submit one task turn to DSH; domain tools decide which results are valid."""

    def __init__(self, kind, deps, store=None, *, parent_thread_id="", agent_name="", inherited_memory_dependencies=None):
        self.kind, self.deps = kind, deps
        self.store = store or MemoryTaskStore()
        self.parent_thread_id, self.agent_name = parent_thread_id, agent_name
        self.inherited_memory_dependencies = dict(inherited_memory_dependencies or {})

    async def run(self, thread_id, payload=None, *, resume=None, emit=None, retry=False):
        from ..education.tools import create_tools

        emit = emit or (lambda _event: None)
        async with self.store.lock(thread_id):
            record = await self.store.load(thread_id)
            if retry:
                if record.status not in {"failed", "cancelled"}:
                    raise GatewayError("TASK_NOT_FAILED", "任务当前不需要重试")
                record.status = "failed"
                for child in (record.state.get("team_tasks") or {}).values():
                    if child["status"] in {"failed", "cancelled"}:
                        child["status"] = "queued"
            incoming = dict(payload or {})
            if any(key in incoming for key in ("_prompt_bundle", "_parent_thread_id", "_agent_name", "_architecture")):
                raise GatewayError("HARNESS_PROMPT_OVERRIDE_DENIED", "请求不能修改教学提示词版本")
            if any(key in incoming for key in ("_evidence_registry", "_evidence_rankings", "_evidence_scope",
                                               "_retrieval_queries", "_retrieval_budget", "_context_thread_id",
                                               "_context_generation", "_memory_dependencies", "_memory_context_rebuild",
                                               "_thread_lock_owner", "_profile_context_used")):
                raise GatewayError("HARNESS_STATE_OVERRIDE_DENIED", "请求不能覆盖授权证据和检索预算")
            old_owner = record.state.get("user_id")
            if old_owner and incoming.get("user_id", old_owner) != old_owner:
                raise GatewayError("HARNESS_OWNER_MISMATCH", "任务归属不匹配")
            if resume is not None:
                if record.status in {"completed", "cancelled"}:
                    return record
                if record.status == "failed" and record.state.get("failure_code") == "HARNESS_INTERRUPTED":
                    if record.pending is not None:
                        record.status = "awaiting_confirmation"
                    else:
                        raise GatewayError("HARNESS_INTERRUPTED", "上次执行已中断，请重试该任务；已确认结果不会重复提交")
                if record.status != "awaiting_confirmation" or record.pending is None:
                    raise GatewayError("HARNESS_NOT_PAUSED", "该任务没有等待确认的内容")
            elif record.pending is not None:
                raise GatewayError("HARNESS_CONFIRMATION_REQUIRED", "请先确认当前任务")
            elif self.kind not in {"qa", "tutor", "chat"} and record.status == "completed":
                return record

            if record.status == "failed" or (resume is not None and record.state.get("failure_code") == "HARNESS_INTERRUPTED"):
                record.state.pop("failure_code", None)
                record.state.pop("failure_message", None)

            request_id = incoming.get("request_id")
            if request_id is None and (retry or resume is not None):
                request_id = record.state.get("_active_request")
            duplicate = bool(request_id and request_id == record.state.get("_active_request"))
            if duplicate and self.kind in {"qa", "tutor"}:
                def scope(state):
                    return (state.get("tenant_id"), sorted(state.get("owner_ids") or [state.get("tenant_id")]),
                            sorted(state.get("kb_ids") or ([state["kb_id"]] if state.get("kb_id") else [])))
                if scope(record.state) != scope({**record.state, **incoming}):
                    raise GatewayError("HARNESS_SCOPE_MISMATCH", "同一请求不能改变课程或授权范围")
            messages = incoming.pop("messages", [])
            record.state.update(incoming)
            record.state["_context_thread_id"] = thread_id
            if await refresh_memory_context(self.deps, record, context=self.store,
                                            optional_snapshot=self.kind in {"plan", "planner", "researcher", "reviewer"}):
                duplicate = False
            register_profile = getattr(self.store, "register_profile_context", None)
            if register_profile is not None:
                await register_profile(record.state)
            emit({"kind": "context", "state": {key: record.state[key] for key in
                  ("_context_thread_id", "_context_generation", "_thread_lock_owner", "user_id", "tenant_id")
                  if key in record.state}})
            register = getattr(self.deps.memory, "register_dependencies", None)
            if register is not None and self.inherited_memory_dependencies:
                await register(record.state, {"memories": [{"id": key, "revision": value}
                                                          for key, value in self.inherited_memory_dependencies.items()]})
            if duplicate and record.status in {"completed", "cancelled"} and resume is None:
                return record
            if messages and not duplicate:
                record.state["messages"] = [*(record.state.get("messages") or []), *messages]
            record.state["_active_request"] = (
                request_id or uuid.uuid4().hex if not duplicate else record.state["_active_request"]
            )
            record.state["trace"] = []
            if (record.state.get("_memory_context") or {}).get("unavailable"):
                record.state["trace"].append({"type": "memory_prefetch", "phase": "admission", "status": "unavailable",
                                              "error": record.state["_memory_context"]["error"], "count": 0})
            record.native_session_id = (
                record.native_session_id
                or uuid.uuid5(uuid.NAMESPACE_URL, f"eduagents:{thread_id}").hex
            )
            if self.parent_thread_id:
                if record.state.get("_parent_thread_id", self.parent_thread_id) != self.parent_thread_id:
                    raise GatewayError("HARNESS_OWNER_MISMATCH", "子任务归属不匹配")
                record.state.update(_parent_thread_id=self.parent_thread_id, _agent_name=self.agent_name)
            from ..education.prompts import pin_prompt_bundle
            bundle = pin_prompt_bundle(record, self.deps.settings, self.deps.prompt_bundle)
            legacy_plan = self.kind == "plan" and record.state.get("_architecture") in {None, "single"} and (
                record.pending is not None or record.state.get("plan_confirmed")) and bool(record.state.get("plan")) and not record.state.get("team_tasks")
            if legacy_plan and resume is not None and self.deps.settings.plan_generation_mode != "single":
                from ..education.plan import PlanTools

                # An existing artifact is confirmed deterministically. Do not
                # infer an old model execution mode from opaque archive bytes.
                tools = PlanTools(self.deps, record, emit)
                decision = dict(resume) if isinstance(resume, dict) else {}
                if decision.get("approved") is True and "plan" not in decision:
                    decision["plan"] = record.state["plan"]
                tools.confirm(decision)
                if record.state.get("plan_confirmed"):
                    await tools.publish({})
                record.state.update(_architecture="guided", _legacy_plan_delivery=True)
                await self.store.save(thread_id, record)
                return record
            if self.kind == "plan" and "_architecture" not in record.state:
                architecture = self.deps.settings.plan_generation_mode
                if record.state.get("team_tasks"):
                    architecture = "team"
                elif record.native_archive:
                    # Unknown old context is rebuilt with a public new session;
                    # legal business state and the pinned prompt remain intact.
                    record.native_archive = {}
                    record.native_session_id = uuid.uuid4().hex
                if architecture == "team" and (
                    not self.deps.settings.agent_collaboration_enabled or bundle.team_policies is None
                ):
                    raise GatewayError("AGENT_COLLABORATION_UNAVAILABLE", "团队计划需要启用协作并使用包含角色策略的提示词")
                record.state["_architecture"] = architecture
            collaboration = None
            run_deps = self.deps
            if self.kind == "plan" and record.state.get("_architecture") == "team":
                from .collaboration import AgentCollaboration
                collaboration = AgentCollaboration(replace(self.deps, prompt_bundle=bundle), self.store, record, thread_id, emit)
                run_deps = collaboration.deps
            tools = create_tools(self.kind, run_deps, record, emit, collaboration)
            if resume is not None:
                tools.confirm(resume)
                if record.status in {"cancelled", "completed"}:
                    await self.store.save(thread_id, record)
                    return record
                tools = create_tools(self.kind, run_deps, record, emit, collaboration)
            if not duplicate:
                tools.prepare_turn()
                record.state.pop("_accepted_tool", None)
                record.state.pop("result", None)
            record.status = "running"
            await self.store.save(thread_id, record)

            async def checkpoint(archive):
                record.native_archive = archive
                await self.store.save(thread_id, record)

            role = tools.feature
            request = ChatRequest(
                messages=(),
                tier=tools.tier,
                feature=role,
                tenant_id=record.state.get("tenant_id", ""),
                user_id=record.state.get("user_id", ""),
                request_id=record.state.get("request_id", ""),
                max_tokens=tools.max_tokens,
                json_mode=False,
                allow_tier_fallback=tools.tier != Tier.strong,
            )
            runtime = HarnessGateway(
                run_deps.gateway,
                settings=self.deps.settings,
                timeout=(self.deps.settings.agent_collaboration_timeout_seconds if collaboration is not None
                         else self.deps.settings.harness_timeout_seconds),
                max_calls=self.deps.settings.harness_max_model_calls,
            )
            check = getattr(run_deps.memory, "check_context", None) or getattr(self.store, "check_context", None)
            if check is not None:
                runtime.context_guard = lambda: check(record.state)
            try:
                if self.kind == "plan" and record.state.get("_architecture") == "guided":
                    await tools.prepare_context()
                elif self.kind == "qa":
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + runtime.timeout
                    try:
                        async with asyncio.timeout_at(deadline):
                            await tools.prepare_context()
                    except TimeoutError as exc:
                        raise GatewayError("HARNESS_TIMEOUT", "AI 运行超时，请重试") from exc
                    runtime.timeout = max(0.0, deadline - loop.time())
                prompt = json.dumps(
                    {"task": self.kind, "input": tools.input(messages), "confirmation": resume},
                    ensure_ascii=False,
                )
                repair_enabled = bool(self.deps.settings.ollama_chat_model) or (
                    self.kind == "qa" and tools.repair_failed_submission
                )
                from ..education.mcp import capabilities
                mcp_schemas, mcp_handlers = capabilities(tools)
                runtime_context = runtime
                if run_deps.runtime_manager is not None:
                    runtime_context = run_deps.runtime_manager.lease(
                        gateway=run_deps.gateway, record=record, thread_id=thread_id,
                        request=request, schemas=tools.schemas, mcp_schemas=mcp_schemas, timeout=runtime.timeout)
                async with runtime_context as runtime:
                    if check is not None:
                        runtime.context_guard = lambda: check(record.state)
                    runtime.configure_extensions(mcp_schemas, mcp_handlers, emit)
                    await runtime.run_task(
                        request,
                        session_id=record.native_session_id,
                        archive=record.native_archive,
                        prompt=prompt,
                        schemas=tools.schemas,
                        handlers=tools.handlers,
                        policy=tools.policy,
                        checkpoint=checkpoint,
                        context_window=self.deps.settings.harness_context_window_tokens,
                        is_complete=lambda: record.status != "running",
                        repair_tool_call=(
                            getattr(tools, "repair_tool_call", None)
                            if repair_enabled else None
                        ),
                        should_repair_tool_call=(
                            getattr(tools, "should_repair_tool_call", None)
                            if repair_enabled else None
                        ),
                        repair_max_tokens=getattr(tools, "repair_max_tokens", 1000),
                    )
                if record.status == "running":
                    raise GatewayError("HARNESS_RESULT_REQUIRED", "AI 未提交经过校验的任务结果")
            except BaseException as exc:
                if isinstance(exc, GatewayError) and exc.code == "HARNESS_CONTEXT_INVALIDATED":
                    # A revoked runtime must fail even if an in-memory submit
                    # already changed its status. Persisted accepted artifacts
                    # are owned by the newer generation and remain untouched.
                    if record.status == "running":
                        record.status = "failed"
                        record.state.update(failure_code=exc.code, failure_message=exc.message)
                    raise
                terminal = record.status in {"completed", "awaiting_confirmation"} or (
                    record.status == "failed" and bool(record.state.get("failure_code"))
                )
                if record.status == "running":
                    record.status = "failed"
                    if isinstance(exc, asyncio.CancelledError):
                        record.state.update(failure_code="HARNESS_INTERRUPTED", failure_message="执行连接已中断，请恢复任务")
                    if isinstance(exc, GatewayError):
                        record.state.update(failure_code=exc.code, failure_message=exc.message)
                # A checked artifact is durable even if the final model
                # acknowledgment fails. Cancellation still stops the caller.
                if isinstance(exc, asyncio.CancelledError) or not terminal:
                    raise
            finally:
                async def save_terminal():
                    try:
                        if collaboration is not None:
                            await collaboration.close()
                    finally:
                        record.native_archive = runtime.native_archive or record.native_archive
                        await self.store.save(thread_id, record)
                await complete_cleanup(save_terminal())
            return record

    async def stream(self, thread_id, payload=None, *, resume=None, retry=False):
        from .stream_buffer import TaskEventBuffer

        queue = TaskEventBuffer(getattr(self.deps.settings, "task_stream_max_events", 128),
                                getattr(self.deps.settings, "task_stream_max_bytes", 4 * 1024 * 1024))
        task = asyncio.create_task(
            self.run(thread_id, payload, resume=resume, emit=queue.publish, retry=retry)
        )
        take = None
        try:
            while not task.done():
                take = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait([task, take], return_when=asyncio.FIRST_COMPLETED)
                if take in done:
                    yield take.result()
                    if queue.overflowed:
                        # Progress overflow must not cancel an accepted draft or
                        # release the enclosing execution admission prematurely.
                        await task
                        return
                else:
                    take.cancel()
                    await asyncio.gather(take, return_exceptions=True)
            while not queue.empty():
                yield queue.get_nowait()
            if queue.overflowed:
                await task
                return
            record = await task
            if record.pending is not None:
                yield {"kind": "interrupt", "payload": record.pending}
            else:
                yield {"kind": "end", "state": record.state}
        finally:
            for pending in (take, task):
                if pending is not None and not pending.done():
                    pending.cancel()
            async def reap():
                await asyncio.gather(*(p for p in (take, task) if p is not None), return_exceptions=True)
            await complete_cleanup(reap())
