"""Optional historical context reaches the first native plan request as data."""

import asyncio
import json

import pytest
from eduagents_core.config import Settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.education.guided_plan import GuidedPlanTools
from eduagents_core.education.plan import _iter_days
from eduagents_core.gateway.base import GatewayError
from eduagents_core.harness.task import (
    AgentTask,
    MemoryTaskStore,
    TaskRecord,
    refresh_memory_context,
)

from eval.capture_plan_memory_messages import (
    COURSE,
    MEMORY,
    OWNER,
    TEXT,
    UNITS,
    CaptureModel,
    MemoryFixture,
)


def payload():
    return {"user_id": OWNER, "tenant_id": OWNER, "goal": "两天学会导数定义", "request_id": "first",
            "kb_id": COURSE, "plan_mode": "course_bound", "total_days": 2, "budget_hours_per_day": 0.5}


async def run(memory):
    model = CaptureModel()
    deps = EducationDeps(Settings(_env_file=None, gateway_mode="stub", plan_generation_mode="guided"), model, memory=memory)
    result = await AgentTask("plan", deps, MemoryTaskStore()).run(f"plan:{OWNER}:prefetch-test", payload())
    return result, model


async def test_first_request_contains_memory_as_data_without_overriding_budget_or_mastery():
    memory = MemoryFixture()
    result, model = await run(memory)
    request = model.requests[0]
    user = next(json.loads(message.content) for message in request.messages if message.role == "user")
    assert user["input"]["historical_memories"][0]["id"] == MEMORY
    assert user["input"]["historical_memories"][0]["text"] == TEXT
    assert all(TEXT not in message.content for message in request.messages if message.role == "system")
    assert memory.registered == [MEMORY] and len(memory.searches) == 1
    assert result.state["budget_hours_per_day"] == user["input"]["budget_hours_per_day"] == 0.5
    assert all(sum(task["minutes"] for task in day["tasks"]) <= 30 for day in _iter_days(result.pending["plan"]))
    assert any(task["learning_phase"] == "baseline" for day in _iter_days(result.pending["plan"]) for task in day["tasks"])


async def test_disabled_memory_and_failed_search_do_not_prevent_the_basic_plan():
    for memory in (MemoryFixture(enabled=False), MemoryFixture(failed=True)):
        result, model = await run(memory)
        user = next(json.loads(message.content) for message in model.requests[0].messages if message.role == "user")
        assert result.status == "awaiting_confirmation" and not user["input"]["historical_memories"]
        assert TEXT not in json.dumps([message.content for message in model.requests[0].messages], ensure_ascii=False)
        assert not memory.registered
    assert any(item.get("status") == "unavailable" for item in result.state["trace"])


async def test_same_query_reuses_prefetch_without_repeating_text_and_explicit_read_refreshes():
    memory = MemoryFixture()
    deps = EducationDeps(Settings(_env_file=None), CaptureModel(), memory=memory)
    tools = GuidedPlanTools(deps, TaskRecord(payload(), "running"), lambda _: None)
    await tools.prepare_context()
    reused = await tools.handlers["search_learning_memories"]({"query": payload()["goal"]})
    assert reused["memories"] == [] and reused["already_in_historical_memories"] == [MEMORY]
    assert len(memory.searches) == 1 and TEXT not in json.dumps(reused, ensure_ascii=False)
    fresh = await tools.handlers["search_learning_memories"]({"query": payload()["goal"], "limit": 4})
    assert fresh["memories"][0]["text"] == TEXT and len(memory.searches) == 2


async def test_memory_search_tool_failure_also_degrades_for_planning():
    memory = MemoryFixture(failed=True)
    tools = GuidedPlanTools(EducationDeps(Settings(_env_file=None), CaptureModel(), memory=memory), TaskRecord(payload(), "running"), lambda _: None)
    result = await tools.handlers["search_learning_memories"]({"query": "新的查询"})
    assert result == {"memories": [], "unavailable": True}
    assert (await tools.submit_activities({"units": UNITS}))["accepted"]


async def test_snapshot_failure_before_prefetch_does_not_prevent_the_basic_plan():
    class Unavailable(MemoryFixture):
        async def snapshot(self, _state):
            raise ConnectionError("snapshot unavailable")

    result, model = await run(Unavailable())
    data = next(json.loads(message.content)["input"] for message in model.requests[0].messages if message.role == "user")
    assert result.status == "awaiting_confirmation" and len(model.requests) == 2
    assert data["historical_memories"] == [] and data["historical_memory_status"] == "unavailable"
    assert any(item.get("phase") == "admission" and item.get("error") == "ConnectionError"
               for item in result.state["trace"])


@pytest.mark.parametrize("failure", [GatewayError("HARNESS_CONTEXT_INVALIDATED", "revoked"), asyncio.CancelledError()])
async def test_optional_snapshot_never_swallows_revocation_or_cancellation(failure):
    class Revoked(MemoryFixture):
        async def snapshot(self, _state):
            raise failure

    deps = EducationDeps(Settings(_env_file=None), CaptureModel(), memory=Revoked())
    with pytest.raises(type(failure)):
        await refresh_memory_context(deps, TaskRecord(payload()), optional_snapshot=True)


async def test_optional_snapshot_does_not_degrade_a_failed_generation_check():
    class Revoked(MemoryFixture):
        async def ensure_context(self, _state):
            raise GatewayError("HARNESS_CONTEXT_INVALIDATED", "revoked")

    deps = EducationDeps(Settings(_env_file=None), CaptureModel(), memory=Revoked())
    with pytest.raises(GatewayError, match="HARNESS_CONTEXT_INVALIDATED"):
        await refresh_memory_context(deps, TaskRecord(payload()), optional_snapshot=True)


async def test_historical_context_obeys_existing_count_and_json_character_budget():
    class Large(MemoryFixture):
        async def search(self, *_args):
            return {"memories": [{"id": str(i), "revision": 1, "text": "原话" * 10000} for i in range(20)]}

    tools = GuidedPlanTools(EducationDeps(Settings(_env_file=None), CaptureModel(), memory=Large()), TaskRecord(payload(), "running"), lambda _: None)
    await tools.prepare_context()
    assert len(tools.historical_memories) <= 2
    assert all(len(item["text"]) <= 600 for item in tools.historical_memories)
    assert len(json.dumps(tools.historical_memories, ensure_ascii=False)) <= 6000


async def test_goal_only_never_prefetches_course_memory_or_exposes_a_memory_tool():
    class ForbiddenMemory(MemoryFixture):
        async def snapshot(self, _state):
            raise AssertionError("goal-only prepare_context must not inspect memory")

        async def search(self, *_args):
            raise AssertionError("goal-only planning must not query course memory")

    state = {**payload(), "plan_mode": "goal_only", "kb_id": ""}
    tools = GuidedPlanTools(EducationDeps(Settings(_env_file=None), CaptureModel(), memory=ForbiddenMemory()),
                            TaskRecord(state, "running"), lambda _: None)
    await tools.prepare_context()
    assert "search_learning_memories" not in tools.handlers
    assert all(spec["name"] != "search_learning_memories" for spec in tools.schemas)
    assert tools.input([])["historical_memories"] == []
    assert tools.input([])["historical_memory_status"] == "not_applicable"


async def test_legacy_plan_with_a_course_still_prefetches_and_unscoped_plan_does_not():
    for course, expected in ((COURSE, True), ("", False)):
        memory = MemoryFixture()
        state = {key: value for key, value in payload().items() if key != "plan_mode"}
        state["kb_id"] = course
        tools = GuidedPlanTools(EducationDeps(Settings(_env_file=None), CaptureModel(), memory=memory),
                                TaskRecord(state, "running"), lambda _: None)
        await tools.prepare_context()
        assert bool(memory.searches) is expected
        assert ("search_learning_memories" in tools.handlers) is expected


async def test_goal_only_first_sdk_request_contains_no_course_memory_or_memory_tool():
    memory, model = MemoryFixture(), CaptureModel()
    state = {**payload(), "plan_mode": "goal_only", "kb_id": ""}
    result = await AgentTask("plan", EducationDeps(Settings(_env_file=None, plan_generation_mode="guided"),
        model, memory=memory), MemoryTaskStore()).run(f"plan:{OWNER}:goal-only", state)
    data = next(json.loads(message.content)["input"] for message in model.requests[0].messages if message.role == "user")
    assert result.status == "awaiting_confirmation"
    assert data["historical_memories"] == [] and data["historical_memory_status"] == "not_applicable"
    assert not memory.searches and not memory.registered
    assert all(tool["function"]["name"] != "search_learning_memories" for tool in model.requests[0].tools)
