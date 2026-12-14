"""Default planning compiles authored activities and confirms the persisted draft."""

import json
from copy import deepcopy
from dataclasses import replace

import pytest
from eduagents_core.config import Settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.education.guided_plan import GuidedPlanTools, _edited_plan, compile_activities
from eduagents_core.education.plan import _MAX_TASK_INSTRUCTION, _iter_days
from eduagents_core.education.plan_checks import plan_issues
from eduagents_core.education.plan_requirements import requested_requirements, requirement_coverage
from eduagents_core.gateway.base import GatewayError
from eduagents_core.harness.task import AgentTask, MemoryTaskStore, TaskRecord
from eduagents_core.retrieval.base import RetrievalResult, RetrievedChunk

from .test_native_agent_tasks import ScriptedModel

UNITS = [
    {
        "topic": "对照解释",
        "learn": "区分两组观察值并说明只更改一个条件",
        "practice": "设计只更改一个条件的比较",
        "check": "提交两组条件和差异解释",
    },
    {
        "topic": "记录观察",
        "learn": "制作填写观察时间和结果的表格",
        "practice": "按观察顺序记下两条记录",
        "check": "核对表中顺序与原观察一致",
        "resource_ref": 1,
    },
]


def test_long_practice_survives_compilation_and_edited_confirmation():
    practice = "对比两个完整的计时过程：\n".ljust(_MAX_TASK_INSTRUCTION - 7, "示") + "解释同步位置。"
    plan = compile_activities([{**UNITS[0], "practice": practice}], None, {"total_days": 4})
    tasks = {task["learning_phase"]: task for day in _iter_days(_edited_plan(plan)) for task in day["tasks"]}
    assert tasks["practice"]["instructions"][0] == practice
    assert tasks["baseline"]["instructions"][1] == practice
    assert tasks["review"]["instructions"][1] == practice


def test_activities_are_scheduled_in_prerequisite_order_with_real_durations():
    state = {
        "total_days": 12,
        "budget_hours_per_day": 1 / 3,
        "kc_order": ["记录观察", "对照解释"],
        "diagnosis": {"记录观察": {"evidence_state": "observed"}},
    }
    plan = compile_activities(UNITS, "提交一张记录表及比较说明", state)
    assert not plan_issues(plan, state, resources=[{}, {}])
    days = _iter_days(plan)
    assert [day["day"] for day in days] == list(range(1, 13))
    assert all(0 < sum(task["minutes"] for task in day["tasks"]) <= 15 for day in days)
    tasks = [task for day in days for task in day["tasks"]]
    assert [task["step_key"] for task in tasks[:5]] == [
        "learn-1",
        "practice-1",
        "baseline-2",
        "learn-2",
        "practice-2",
    ]
    assert tasks[3]["depends_on"] == ["learn-1", "baseline-2"]
    assert tasks[-1]["step_key"] == "assessment" and tasks[-1]["depends_on"] == [
        "practice-1",
        "practice-2",
    ]
    assert all(task["depends_on"] in (["practice-1"], ["practice-2"]) for task in tasks[5:-1])


@pytest.mark.parametrize(
    "field,value",
    [
        ("minutes", True),
        ("resource_ref", "0"),
        ("completion_criteria", " "),
        ("instructions", ["保留一条", " "]),
        ("kc_names", []),
    ],
)
def test_confirm_edit_rejects_invalid_raw_fields(field, value):
    candidate = compile_activities([UNITS[0]], None, {"total_days": 1})
    _iter_days(candidate)[0]["tasks"][-1][field] = value
    with pytest.raises(GatewayError, match="PLAN_EDIT_INVALID"):
        _edited_plan(candidate)


def test_confirm_edit_rejects_dropped_practice_wrong_day_numbers_and_malformed_extra_task():
    candidate = compile_activities([UNITS[0]], None, {"total_days": 1})
    day = _iter_days(candidate)[0]
    day["tasks"].append(None)
    with pytest.raises(GatewayError, match="PLAN_EDIT_INVALID"):
        _edited_plan(candidate)
    day["tasks"].pop()
    day["day"] = 2
    with pytest.raises(GatewayError, match="PLAN_EDIT_INVALID"):
        _edited_plan(candidate)
    day["day"] = 1
    day["tasks"].pop()
    with pytest.raises(GatewayError, match="PLAN_EDIT_INVALID"):
        _edited_plan(candidate)


@pytest.mark.parametrize(("topic", "practice", "missing"), [
    ("二分查找", "用空数组测试退出条件。再用含重复元素的数组查找目标，解释返回位置。", ()),
    ("二分查找", "用空数组测试退出条件，并记录结果。", ("重复值",)),
    ("二分查找：空数组与重复值", "在 [1, 3, 5] 中查找 3，记录每轮左右端点。", ("空输入", "重复值")),
])
async def test_draft_requires_executable_tasks_for_the_named_input_cases(topic, practice, missing):
    state = {
        "goal": "四天学会二分查找。输入可能为空或有重复值，最后要提交能解释边界的验证表。",
        "success_criteria": "验收覆盖两个边界并写出不变量",
        "total_days": 4,
        "budget_hours_per_day": 0.5,
    }
    record = TaskRecord(state=state, status="running")
    tools = GuidedPlanTools(EducationDeps(Settings(_env_file=None), ScriptedModel([])), record, lambda _: None)
    result = await tools.submit_activities({
        "units": [{
            "topic": topic,
            "learn": "理解如何移动边界。",
            "practice": practice,
            "check": "记录每步并核对输出。",
        }],
        "assessment": "提交验证表，并写出区间不变量。",
    })
    if missing:
        assert not result["accepted"]
        assert record.status == "running" and record.pending is None
        assert {message.split("「")[1].split("」")[0] for message in result["errors"]} == set(missing)
        return

    assert result["accepted"] and record.status == "awaiting_confirmation"
    coverage = record.pending["goal_analysis"]["requirement_coverage"]
    assert {row["requirement"]: row["tasks"][0]["step_key"] for row in coverage} == {
        "空输入": "practice-1", "重复值": "practice-1", "验证表": "assessment", "不变量": "assessment",
    }
    edited = deepcopy(record.pending["plan"])
    step = next(task for day in _iter_days(edited) for task in day["tasks"] if task["step_key"] == "practice-1")
    step["instructions"] = ["测试空数组。", "记录结果并核对退出条件。"]
    step["title"] = "练习重复值"
    step["completion_criteria"] = "写出含重复值用例的结果"
    with pytest.raises(GatewayError, match="PLAN_EDIT_INVALID") as error:
        tools.confirm({"approved": True, "plan": edited})
    assert "重复值" in error.value.message
    assert record.status == "awaiting_confirmation"


def test_identifies_named_cases_from_explicit_request_without_promoting_negated_cases():
    requirements = requested_requirements({
        "goal": "要练到空数组和重复值，最后提交一张验证表。不用练习覆盖未找到。",
    })
    assert [(item.text, item.phase) for item in requirements] == [
        ("空数组", "practice"), ("重复值", "practice"), ("验证表", "assessment"),
    ]


def test_missing_draft_has_no_covering_steps():
    assert requirement_coverage(None, {"goal": "练到空数组和重复值。"}) == [
        {"requirement": "空数组", "phase": "practice", "tasks": []},
        {"requirement": "重复值", "phase": "practice", "tasks": []},
    ]


class PlanRetrieval:
    def __init__(self):
        self.calls = []

    async def retrieve(self, owner, kb, query):
        self.calls.append((owner, kb, query))
        return RetrievalResult(
            chunks=[
                RetrievedChunk(
                    chunk_id,
                    excerpt,
                    title,
                    "real-doc",
                    1,
                    1,
                    0.9,
                    "fused",
                    payload={"kb_id": kb_id},
                )
                for chunk_id, excerpt, title, kb_id in (
                    ("other-course", "没有授权的内容", "另一个课程", "other-kb"),
                    ("unused", "不相干的示例", "未引用材料", kb),
                    ("read", "逐条记录，避免事后补写。", "实验记录课程讲义", kb),
                )
            ]
        )


@pytest.mark.parametrize("local_model", [False, True])
async def test_native_default_draft_and_edited_confirmation_use_trusted_resources_only(
    monkeypatch, local_model
):
    monkeypatch.delenv("PLAN_GENERATION_MODE", raising=False)
    monkeypatch.delenv("OLLAMA_CHAT_MODEL", raising=False)
    units = deepcopy(UNITS)
    if local_model:
        units[0]["practice"] += "\n" + "\n".join(
            f"记录第 {sample} 次运行时是否同步，以及记录时间的位置。" for sample in range(24)
        )
    content = {"units": units}
    submission = (
        json.dumps(content, ensure_ascii=False)
        if local_model
        else ("submit_learning_activities", content)
    )
    model = ScriptedModel([submission, "finished"])
    retrieval, store = PlanRetrieval(), MemoryTaskStore()
    settings = Settings(_env_file=None, ollama_chat_model="local-test" if local_model else "")
    deps = EducationDeps(settings, model, retrieval=retrieval)
    task = AgentTask("plan", deps, store)
    thread = "plan:owner:guided"
    payload = {
        "goal": "记录并比较两次观察",
        "total_days": 2,
        "budget_hours_per_day": 0.5,
        "user_id": "owner",
        "tenant_id": "tenant",
        "kb_id": "authorized-kb",
        "plan_mode": "course_bound",
        "kc_order": ["记录观察", "对照解释"],
    }
    draft = await task.run(thread, payload)
    assert draft.state["_architecture"] == "guided" and draft.status == "awaiting_confirmation"
    assert retrieval.calls == [("tenant", "authorized-kb", payload["goal"])]
    first = model.requests[0]
    if local_model:
        assert not first.tools and first.json_mode and first.response_schema["required"] == ["units"]
    else:
        assert first.tools and first.response_schema is None
    context = " ".join(message.content for message in first.messages)
    assert "逐条记录，避免事后补写。" in context and "没有授权的内容" not in context
    assert [resource["chunk_id"] for resource in draft.pending["resources"]] == ["read"]
    assert not draft.state.get("plan_confirmed")
    assert not draft.pending.get("review")
    days = _iter_days(draft.pending["plan"])
    lesson = next(work for work in days[0]["tasks"] if work["learning_phase"] == "learn")
    assert lesson["resource_ref"] == 0 and lesson["action_type"] == "read"
    practice = next(work for day in days for work in day["tasks"] if work["step_key"] == "practice-2")
    assert practice["instructions"][0] == units[0]["practice"]

    invalid = deepcopy(draft.pending["plan"])
    _iter_days(invalid)[0]["tasks"][0]["minutes"] = 31
    with pytest.raises(GatewayError, match="PLAN_EDIT_INVALID"):
        await task.run(thread, resume={"approved": True, "plan": invalid})
    assert (await store.load(thread)).status == "awaiting_confirmation"

    edited = deepcopy(draft.pending["plan"])
    _iter_days(edited)[0]["tasks"][0]["title"] = "编辑起点题标题"
    resume_model = ScriptedModel([])
    team_settings = deps.settings.model_copy(update={"plan_generation_mode": "team"})
    resume = AgentTask("plan", replace(deps, settings=team_settings, gateway=resume_model), store)
    confirmed = await resume.run(thread, resume={"approved": True, "plan": edited})
    assert confirmed.status == "completed" and confirmed.state["plan_confirmed"]
    assert confirmed.state["_architecture"] == "guided"
    assert not resume_model.requests
    assert _iter_days(confirmed.state["plan"])[0]["tasks"][0]["title"] == "编辑起点题标题"


async def test_native_legacy_checkpoint_is_confirmed_without_old_tool_execution():
    store = MemoryTaskStore()
    original = ScriptedModel(
        [
            (
                "submit_plan_draft",
                {
                    "plan": {
                        "stages": [{"days": [{"tasks": [{"title": "尝试旧练习", "minutes": 15}]}]}],
                    }
                },
            ),
            "finished",
        ]
    )
    settings = Settings(_env_file=None, plan_generation_mode="single")
    thread = "plan:owner:legacy"
    first = await AgentTask("plan", EducationDeps(settings, original), store).run(
        thread,
        {"goal": "说明实验记录", "budget_hours_per_day": 0.25, "total_days": 1},
    )
    assert first.status == "awaiting_confirmation"
    del first.state["_architecture"]
    await store.save(thread, first)
    upgraded = ScriptedModel([])
    new_settings = settings.model_copy(update={"plan_generation_mode": "guided"})
    confirmed = await AgentTask("plan", EducationDeps(new_settings, upgraded), store).run(
        thread,
        resume={"approved": True},
    )
    assert (
        confirmed.status == "completed"
        and "step_key" not in _iter_days(confirmed.state["plan"])[0]["tasks"][0]
    )
    assert confirmed.state["_architecture"] == "guided" and confirmed.state["_legacy_plan_delivery"]
    assert not upgraded.requests


async def test_local_model_prose_gets_schema_repair_and_normal_tool_validation():
    content = {"units": [UNITS[0]]}
    model = ScriptedModel(["以下是教学活动。", json.dumps(content, ensure_ascii=False), "finished"])
    settings = Settings(
        _env_file=None, plan_generation_mode="guided", ollama_chat_model="local-test"
    )
    task = AgentTask("plan", EducationDeps(settings, model))
    draft = await task.run(
        "plan:owner:repair",
        {
            "goal": "解释一项对照实验",
            "budget_hours_per_day": 0.5,
            "total_days": 1,
        },
    )
    assert draft.status == "awaiting_confirmation"
    first, repaired, _ = model.requests
    assert first.tools and first.response_schema is None
    assert (
        not repaired.tools
        and repaired.json_mode
        and repaired.response_schema["required"] == ["units"]
    )
    tasks = _iter_days(draft.pending["plan"])[0]["tasks"]
    assert [item["learning_phase"] for item in tasks] == ["baseline", "learn", "practice"]
    assert tasks[-1]["completion_criteria"] == UNITS[0]["check"]
