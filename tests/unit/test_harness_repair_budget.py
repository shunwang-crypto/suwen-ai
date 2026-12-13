from eduagents_core.config import Settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.harness.task import AgentTask, MemoryTaskStore

from eval.capture_plan_memory_messages import COURSE, OWNER, UNITS

from .test_native_agent_tasks import ScriptedModel


async def test_configured_repair_turns_allow_valid_plan_after_two_premature_model_finishes():
    model = ScriptedModel(["premature finish", "premature finish",
                           ("submit_learning_activities", {"units": UNITS}), "finished"])
    settings = Settings(_env_file=None, plan_generation_mode="guided", harness_max_repair_turns=2)
    result = await AgentTask("plan", EducationDeps(settings, model), MemoryTaskStore()).run(
        f"plan:{OWNER}:repair-budget", {"user_id": OWNER, "tenant_id": OWNER,
        "goal": "两天学会导数定义", "request_id": "repair", "kb_id": COURSE,
        "plan_mode": "course_bound", "total_days": 2, "budget_hours_per_day": 0.5})
    assert result.status == "awaiting_confirmation" and result.pending["plan"]
    assert len(model.requests) == 4
    assert result.state["budget_hours_per_day"] == 0.5
