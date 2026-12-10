"""Review mechanically checkable constraints and prepare evidence for semantic review."""

from .guided_plan import _daily_budget
from .plan import _iter_days
from .plan_checks import plan_issues

RUBRICS = {
    "resources": "对照原文，所引材料是否支持相应教学活动？练习可自拟。材料缺口需如实说明。",
    "outcomes": "对照用户目标，检查起点尝试、教学方法、独立作答条件和最终验收。活动在给定分钟数内是否可行，学习者能否实际检查自己的产物？",
}


def structural_review(draft, state):
    days = _iter_days(draft["plan"])
    totals = [sum(t.get("minutes", 0) for t in d["tasks"]) for d in days]
    budget = _daily_budget(state)
    issues = plan_issues(draft["plan"], state, resources=draft.get("resources") or [])
    for d, total in zip(days, totals, strict=True):
        if total > budget or any(t.get("minutes", 0) <= 0 for t in d["tasks"]):
            issues.append({"code": "DAILY_BUDGET", "message": f"第 {d['day']} 天的活动为 {total} 分钟，每日上限 {budget} 分钟。",
                           "task_keys": [t["step_key"] for t in d["tasks"]], "suggestion": "在当日预算内重新分配有效时长。"})
    has_review = any(t.get("learning_phase") == "review" for d in days for t in d["tasks"])
    findings = {
        "prerequisites": {"status": "pass", "basis": "已逐步校验先修顺序、教学和依赖关系。"},
        "baseline": {"status": "pass", "basis": "已逐知识点核对真实学情、起点尝试与首次教学。"},
        "time_budget": {"status": "pass", "basis": f"每日上限 {budget} 分钟，逐日合计为 {totals}。"},
        "review_timeline": {"status": "pass" if has_review else "not_applicable",
                            "basis": "已验证复习对先前作答的依赖。" if has_review else "没有复习活动。"},
    }
    return findings, issues


def issue_check(code):
    if code.startswith("REVIEW_"):
        return "review_timeline"
    if code.startswith("RESOURCE_"):
        return "resources"
    if code.startswith("BASELINE_"):
        return "baseline"
    if code.startswith("PLAN_DAY_") or code == "DAILY_BUDGET":
        return "time_budget"
    return "prerequisites"


def review_slice(draft, key):
    rows = [t for d in _iter_days(draft["plan"]) for t in d["tasks"]]
    if key == "resources":
        evidence = {e["chunk_id"]: e["text"][:900] for e in draft.get("evidences") or []}
        evidence.update({e["url"]: e.get("content", "")[:900] for e in draft.get("web_results") or []})
        return {"materials": [{"index": i, "title": r["title"], "text": evidence.get(r.get("chunk_id") or r.get("url"), "")}
                              for i, r in enumerate(draft.get("resources") or [])],
                "lessons": [{"text": t["instructions"][0], "resource_index": t["resource_ref"]}
                            for t in rows if t["learning_phase"] == "learn" or t["resource_ref"] is not None]}
    return {"activities": [{"phase": t["learning_phase"], "topics": t["kc_names"], "minutes": t["minutes"],
                            "instructions": t["instructions"], "success": t["completion_criteria"]} for t in rows]}
