"""User-visible history must survive without entering a rebuilt model context."""
import json

from eduagents_api.memory_context import _clean_derived_state
from eduagents_core.config import Settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.education.tutor import TutorTools
from eduagents_core.harness.task import TaskRecord


def test_revocation_preserves_display_history_and_excludes_it_from_model_inputs():
    old = {"problem": "求导", "messages": [{"role": "user", "content": "旧学生步骤"},
           {"role": "assistant", "content": "撤销前的个性化回复", "hint_level": 1}],
           "session_summary": {"misconceptions": ["旧误解"], "review_suggestions": ["旧建议"]}}
    clean = _clean_derived_state(old, kind="tutor")
    assert clean["display_messages"] == old["messages"]
    assert clean["display_summary"] == old["session_summary"]
    assert clean["messages"] == [] and "session_summary" not in clean
    tools = TutorTools(EducationDeps(Settings(_env_file=None), None), TaskRecord(clean), lambda _: None)
    for context in (tools.input([]), tools._turn_context()):
        encoded = json.dumps(context, ensure_ascii=False)
        assert not any(text in encoded for text in ("旧学生步骤", "个性化回复", "旧误解", "旧建议"))


def test_multiple_rebuilds_append_new_turns_once_and_keep_the_last_display_summary():
    first = _clean_derived_state({"messages": [{"role": "user", "content": "第一轮"}],
                                  "session_summary": "复盘一"}, kind="tutor")
    empty = _clean_derived_state(first, kind="tutor")
    assert empty["display_messages"] == first["display_messages"]
    second = _clean_derived_state({**empty, "messages": [{"role": "user", "content": "第二轮"}],
                                   "session_summary": "复盘二"}, kind="tutor")
    assert [m["content"] for m in second["display_messages"]] == ["第一轮", "第二轮"]
    assert second["display_summary"] == "复盘二"
    assert "display_messages" not in _clean_derived_state({"messages": []}, kind="chat")
