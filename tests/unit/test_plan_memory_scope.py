"""Team role memory tools require a host-owned course scope."""

import pytest
from eduagents_core.config import Settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.education.team_tools import (
    ActivityPlannerTools,
    PlanCoordinatorTools,
    PlannerTools,
    PlanReviewerTools,
    ResearchTools,
)
from eduagents_core.harness.collaboration import AgentCollaboration
from eduagents_core.harness.task import MemoryTaskStore, TaskRecord

ROLES = (ResearchTools, PlannerTools, ActivityPlannerTools, PlanReviewerTools, PlanCoordinatorTools)
OWNER, COURSE = "current-user", "current-course"


class Memory:
    def __init__(self):
        self.searches = []

    async def search(self, state, query, names, limit):
        self.searches.append((state["user_id"], state["tenant_id"], state.get("kb_id"), state.get("kb_ids"), query, names, limit))
        return {"memories": [{"id": "owned-observation", "text": "导数定义曾经需要帮助", "kb_id": COURSE}]}


def tools_for(role, mode, scope):
    memory = Memory()
    state = {"user_id": OWNER, "tenant_id": OWNER, "goal": "学习导数定义", "plan_mode": mode,
             "total_days": 2, "budget_hours_per_day": 0.5, **scope,
             "team_inputs": [{"role": "planner", "artifact": {"plan": {"stages": []}}}]}
    record = TaskRecord(state=state, status="running")
    deps = EducationDeps(Settings(_env_file=None, education_prompt_version="edu-v2", plan_generation_mode="team"),
                         object(), memory=memory)
    if role is PlanCoordinatorTools:
        collaboration = AgentCollaboration(deps, MemoryTaskStore(), record, "plan:owner:scope", lambda _: None)
        return role(deps, record, lambda _: None, collaboration), memory
    return role(deps, record, lambda _: None), memory


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("scope", ({"kb_id": COURSE}, {"kb_ids": [COURSE]}))
def test_goal_only_team_roles_do_not_expose_memory_even_with_a_stale_course(role, scope):
    tools, memory = tools_for(role, "goal_only", scope)
    assert "search_learning_memories" not in tools.handlers
    assert all(spec["name"] != "search_learning_memories" for spec in tools.schemas)
    assert not memory.searches


@pytest.mark.parametrize("role", ROLES)
def test_course_bound_team_roles_without_a_course_do_not_expose_memory(role):
    tools, memory = tools_for(role, "course_bound", {})
    assert "search_learning_memories" not in tools.handlers
    assert all(spec["name"] != "search_learning_memories" for spec in tools.schemas)
    assert not memory.searches


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("scope", ({"kb_id": COURSE}, {"kb_ids": [COURSE]}))
async def test_course_bound_team_memory_uses_host_identity_and_rejects_grant_overrides(role, scope):
    tools, memory = tools_for(role, "course_bound", scope)
    spec = next(spec for spec in tools.schemas if spec["name"] == "search_learning_memories")
    assert not {"user_id", "tenant_id", "kb_id", "kb_ids"}.intersection(spec["parameters"]["properties"])
    handler = tools.handlers["search_learning_memories"]
    denied = await handler({"query": "导数定义", "user_id": "foreign-user", "kb_ids": ["foreign-course"]})
    assert not denied["accepted"] and not memory.searches
    assert not (await handler({"limit": 5}))["accepted"] and not memory.searches
    result = await handler({"query": "导数定义", "kc_names": ["导数定义"], "limit": 2})
    assert [item["id"] for item in result["memories"]] == ["owned-observation"]
    assert memory.searches == [(OWNER, OWNER, scope.get("kb_id"), scope.get("kb_ids"), "导数定义", ["导数定义"], 2)]
