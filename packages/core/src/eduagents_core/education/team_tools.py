"""Educational collaborators with separate contexts and checked handoffs."""

from __future__ import annotations

import copy
import json
from functools import partial

from pydantic import BaseModel, ConfigDict, Field

from ..gateway.base import GatewayError, Tier
from .guided_plan import GuidedPlanTools, _daily_budget, _edited_plan
from .plan import PlanTools, _iter_days, normalize_goal
from .plan_checks import CHECKS, plan_digest, plan_issues
from .review_context import RUBRICS, issue_check, review_slice, structural_review
from .toolkit import STRINGS, TEXT, EducationTools, schema


class ReviewIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=600)
    task_keys: list[str] = Field(default_factory=list, max_length=12)
    suggestion: str = Field(min_length=1, max_length=600)


class ReviewResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    approved: bool
    checks: dict[str, str]
    issues: list[ReviewIssue] = Field(max_length=24)
    summary: str = Field(min_length=1, max_length=1200)


def team_policy(tools, role):
    bundle = tools.prompt_bundle.team_policies
    if bundle is None:
        raise GatewayError("AGENT_PROMPT_REQUIRED", "协作任务需要包含角色策略的提示词版本")
    return "\n".join(getattr(bundle, role)) + "\n" + EducationTools.policy(tools)


def assignment(tools):
    return {"assignment": tools.state.get("assignment"), "inputs": tools.state.get("team_inputs") or []}


class StructuredRole:
    """Keep local tool selection within the next legal domain transition."""

    def add_memory_search(self, *, default_query=""):
        if self.state.get("plan_mode") == "goal_only" or not (
            self.state.get("kb_id") or self.state.get("kb_ids")
        ):
            return
        super().add_memory_search(default_query=default_query)

    def should_repair_tool_call(self):
        return self.record.status == "running"

    def structured(self, name, context):
        spec = next(item for item in self.schemas if item["name"] == name)
        return name, context, copy.deepcopy(spec["parameters"])


class ResearchTools(StructuredRole, EducationTools):
    feature = "agent_researcher"
    tier = Tier.standard

    def __init__(self, deps, record, emit):
        super().__init__(deps, record, emit)
        self.add_learning_context()
        course = self.state.get("plan_mode") == "course_bound"
        self.add_evidence_tools(kb=course, web=not course)
        self.add(schema("submit_research_report", "交付研究摘要和真实资料来源。只摘录可从资料核实的结论。没有真实作答时，起点写待验证。不要在摘要中自行推算数值。",
                        {"summary": TEXT, "source_ids": STRINGS}, ("summary", "source_ids")), self.submit)

    def policy(self):
        return team_policy(self, "researcher")

    def input(self, messages):
        return {**super().input(messages), **assignment(self)}

    def repair_tool_call(self):
        context = self.input([])
        if "search_knowledge_base" in self.handlers and not self.state.get("kb_searched"):
            return self.structured("search_knowledge_base", context)
        if "web_search" in self.handlers and not self.state.get("web_queries"):
            return self.structured("web_search", context)
        sources = {e["chunk_id"]: e["text"][:600] for e in self.state.get("evidences") or []}
        sources.update({e["url"]: e.get("content", "")[:600] for e in self.state.get("web_results") or []})
        name, data, params = self.structured("submit_research_report", {**context, "sources": sources})
        params["properties"]["source_ids"] = {"type": "array", "items": {"type": "string", "enum": list(sources)}} if sources else {"type": "array", "maxItems": 0, "items": TEXT}
        return name, data, params

    async def submit(self, args):
        evidences, web = self.state.get("evidences") or [], self.state.get("web_results") or []
        known = {v["chunk_id"] for v in evidences} | {v["url"] for v in web}
        if not args["summary"].strip() or set(args["source_ids"]) - known:
            return {"accepted": False, "errors": ["摘要不能为空，source_ids 必须来自实际检索结果"]}
        self.state["artifact"] = {
            "summary": args["summary"], "source_ids": args["source_ids"],
            "evidences": evidences, "web_results": web,
        }
        self.record.status = "completed"
        return {"accepted": True, "status": "completed"}


class PlannerTools(PlanTools):
    feature = "agent_planner"
    phased_draft = True

    def __init__(self, deps, record, emit):
        super().__init__(deps, record, emit)
        # Each worker sees only explicit deliverables, never another agent's transcript.
        evidences, web = [], []
        for task in self.state.get("team_inputs") or []:
            artifact = task.get("artifact") or {}
            evidences.extend(copy.deepcopy(artifact.get("evidences") or []))
            web.extend(copy.deepcopy(artifact.get("web_results") or []))
        self.state["evidences"] = list({e["chunk_id"]: e for e in evidences}.values())
        self.state["web_results"] = list({e["url"]: e for e in web}.values())
        self.add(schema("read_assignment", "读取研究交付物、已有草案和具体审查问题。", {}), self.read_assignment)

    def policy(self):
        return self.teaching_policy("plan") + team_policy(self, "planner") + (
            "\n按 submit_plan_draft 的结构提交。resource_ref 来自 read_assignment 返回的 resources，下标从 0 开始，无合适资料填 null。"
            "工具返回 issues 时，按 task_keys 定位步骤并处理 suggestion，再提交完整草案。"
        )

    def input(self, messages):
        return {**super().input(messages), "assignment": self.state.get("assignment")}

    async def read_assignment(self, _args):
        self.state["assignment_read"] = True
        return {
            **assignment(self), "resources": self.resources(),
            "total_days": self.state.get("total_days"),
            "daily_minutes": float(self.state.get("budget_hours_per_day") or 1) * 60,
            "kc_order": self.state.get("kc_order") or [],
        }

    async def submit(self, args):
        if not self.state.get("assignment_read"):
            return {"accepted": False, "errors": ["先 read_assignment 阅读研究与审查交付物"]}
        result = await super().submit(args)
        if result["accepted"]:
            self.record.pending, self.record.status = None, "completed"
            self.state["artifact"] = {
                "plan": self.state["plan"], "digest": plan_digest(self.state["plan"]),
                "summary": "草案已完成程序检查，等待独立教学审查",
                "resources": self.state.get("resources") or [],
                "evidences": self.state.get("evidences") or [], "web_results": self.state.get("web_results") or [],
                "goal_analysis": self.state.get("goal_analysis") or {},
                "goal_outline": args.get("goal_outline") or {},
            }
            return {"accepted": True, "status": "completed"}
        return result


class ActivityPlannerTools(GuidedPlanTools):
    feature = "agent_planner"

    def __init__(self, deps, record, emit):
        super().__init__(deps, record, emit)
        reports = [t["artifact"] for t in self.state.get("team_inputs", []) if t["role"] == "researcher"]
        for key, identity in (("evidences", "chunk_id"), ("web_results", "url")):
            self.state[key] = list({r[identity]: r for report in reports for r in report.get(key, [])}.values())

    def should_repair_tool_call(self):
        return self.record.status == "running"

    def input(self, messages):
        # The planner gets the research findings and any rejected draft, never another session's history.
        inputs = []
        for task in self.state.get("team_inputs", []):
            artifact = task["artifact"]
            excerpt = {k: artifact[k] for k in ("summary", "issues") if k in artifact}
            if task["role"] == "planner":
                excerpt["previous_draft"] = artifact.get("learning_activities") or artifact["plan"]
            inputs.append(excerpt)
        return {**super().input(messages), "assignment": self.state.get("assignment"), "deliverables": inputs,
                "teaching_brief": "对每个目标知识点写一个短起点题、具体教学方法和一道可独立作答的练习。给出题目的条件、数值或完整案例，避免引用未提供的图和例题。根据资料的实际支持范围引用编号，不足部分自行给出例子并说明。保留学员指定的验收产物。"}

    def repair_tool_call(self):
        name, data, spec = super().repair_tool_call()
        spec = copy.deepcopy(spec)
        unit = spec["properties"]["units"]["items"]
        unit["required"].extend(["baseline", "resource_ref"])
        unit["properties"]["resource_ref"]["enum"] = [None, *(r["resource_ref"] for r in data["materials"])]
        return name, data, spec

    async def submit_activities(self, args):
        result = await super().submit_activities(args)
        if not result["accepted"]:
            return result
        self.state["artifact"] = {
            **{key: self.state.get(key) for key in ("plan", "resources", "evidences", "web_results", "goal_analysis", "skill_gaps")},
            "digest": plan_digest(self.state["plan"]), "summary": "教学活动已排定，交独立审查",
            "learning_activities": copy.deepcopy(args),
            "goal_outline": {"key_topics": [unit["topic"] for unit in args["units"]]},
        }
        self.record.pending, self.record.status = None, "completed"
        return {"accepted": True, "status": "completed"}


class PlanReviewerTools(StructuredRole, EducationTools):
    feature = "agent_reviewer"
    tier = Tier.strong
    max_tokens = 4000
    repair_max_tokens = 1800

    def __init__(self, deps, record, emit):
        super().__init__(deps, record, emit)
        drafts = [v for v in self.state.get("team_inputs") or [] if v.get("role") in {"planner", "user"}]
        if len(drafts) != 1:
            raise GatewayError("AGENT_REVIEW_INPUT_REQUIRED", "独立审查需要一个确定的草案")
        self.draft = drafts[0]["artifact"]
        self.state["evidences"] = copy.deepcopy(self.draft.get("evidences") or [])
        self.state["web_results"] = copy.deepcopy(self.draft.get("web_results") or [])
        self.add_learning_context()
        course = self.state.get("plan_mode") == "course_bound"
        self.add_evidence_tools(kb=course, web=not course)
        self.add(schema("read_review_context", "读取待审草案、原始目标、预算和程序检查问题。", {}), self.read)
        if deps.settings.ollama_chat_model:
            for key in RUBRICS:
                self.add(schema(f"assess_{key}", "根据当前提供的证据回答核对问题。写一句简短中文说明，引用实际步骤或内容；需要退回时指出具体修改办法。",
                                {"meets": {"type": "boolean"}, "basis": {"type": "string", "minLength": 6, "maxLength": 360}},
                                ("meets", "basis")), partial(self.finding, key))
        self.add(schema("submit_plan_review", "交付六项审查结论与可执行修订建议。", {
            "approved": {"type": "boolean"},
            "checks": {"type": "object", "additionalProperties": False, "required": list(CHECKS),
                       "properties": {key: {"type": "string", "enum": ["pass", "fail", "not_applicable"]} for key in CHECKS}},
            "issues": {"type": "array", "maxItems": 24, "items": {
                "type": "object", "additionalProperties": False,
                "properties": {"code": {"type": "string", "maxLength": 80},
                               "message": {"type": "string", "maxLength": 600},
                               "task_keys": {"type": "array", "items": {"type": "string"}, "maxItems": 12},
                               "suggestion": {"type": "string", "maxLength": 600}},
                "required": ["code", "message", "task_keys", "suggestion"],
            }}, "summary": {"type": "string", "maxLength": 1200},
        }, ("approved", "checks", "issues", "summary")), self.submit)

    def policy(self):
        policy = team_policy(self, "reviewer")
        if self.deps.settings.ollama_chat_model:
            policy += "\n本轮逐项审查。程序复核顺序、起点、分钟和复习依赖。你独立判断教材是否支持学习活动、教学和练习能否实现用户目标。每次只评当前问题。"
        return policy

    def input(self, messages):
        return {**super().input(messages), "assignment": self.state.get("assignment")}

    def repair_tool_call(self):
        if not self.state.get("review_context_read"):
            return self.structured("read_review_context", self.input([]))
        key = next(k for k in RUBRICS if k not in self.state.get("review_findings", {}))
        data = {"goal": self.state.get("goal"), "target_outcome": self.state.get("target_outcome"),
                "success_criteria": self.state.get("success_criteria"), "criterion": key,
                "question": RUBRICS[key], "evidence": review_slice(self.draft, key)}
        return self.structured(f"assess_{key}", data)

    async def finding(self, key, args):
        if not self.state.get("review_context_read"):
            return {"accepted": False, "errors": ["审查前必须读取草案"]}
        findings = self.state.setdefault("review_findings", {})
        if key != next((k for k in RUBRICS if k not in findings), None):
            return {"accepted": False, "errors": ["请核对当前尚未审查的项目"]}
        findings[key] = {"status": "pass" if args["meets"] else "fail", "basis": args["basis"]}
        if any(k not in findings for k in RUBRICS):
            return {"accepted": True, "continue": True}
        structural, issues = structural_review(self.draft, self.state)
        combined = {**structural, **findings}
        checks = {k: v["status"] for k, v in combined.items()}
        for item in issues:
            key = issue_check(item["code"])
            checks[key] = "fail"
            combined[key] = {"status": "fail", "basis": item["message"]}
        issues.extend({"code": k, "message": v["basis"], "suggestion": v["basis"], "task_keys": []}
                      for k, v in findings.items() if v["status"] == "fail")
        result = await self.submit({"approved": not issues, "checks": checks, "issues": issues,
                                    "summary": "；".join(v["basis"] for v in combined.values())[:1200]})
        if result["accepted"]:
            self.state["artifact"]["check_evidence"] = copy.deepcopy(combined)
        return result

    async def read(self, _args):
        self.state["review_context_read"] = True
        if self.deps.settings.ollama_chat_model:
            return {"draft_digest": plan_digest(self.draft["plan"]), "required_checks": CHECKS,
                    "program_issues": self.program_issues()}
        return self.review_context()

    def review_context(self):
        return {
            "input": super().input([]), "diagnosis": self.state.get("diagnosis") or {},
            "kc_order": self.state.get("kc_order") or [], "draft": self.draft,
            "program_issues": self.program_issues(), "required_checks": CHECKS,
        }

    def program_issues(self):
        return plan_issues(self.draft["plan"], self.state, resources=self.draft.get("resources") or [])

    async def submit(self, args):
        if not self.state.get("review_context_read"):
            return {"accepted": False, "errors": ["先 read_review_context 独立核对原始目标与草案"]}
        try:
            review = ReviewResult.model_validate(args)
        except ValueError:
            return {"accepted": False, "errors": ["审查结果需要 approved、checks、issues、summary；每条问题需 code/message/task_keys/suggestion"]}
        if set(review.checks) != set(CHECKS) or any(v not in {"pass", "fail", "not_applicable"} for v in review.checks.values()):
            return {"accepted": False, "errors": ["必须逐项返回六项检查，结果为 pass/fail/not_applicable"]}
        if any(review.checks[key] == "not_applicable" for key in ("prerequisites", "baseline", "time_budget", "outcomes")):
            return {"accepted": False, "errors": ["先修、基线、时间与目标覆盖必须实际检查，不能标记为不适用"]}
        if self.draft.get("resources") and review.checks["resources"] == "not_applicable":
            return {"accepted": False, "errors": ["草案引用了资料，必须核验资源依据"]}
        program = self.program_issues()
        if review.approved and (review.issues or program or "fail" in review.checks.values()):
            return {"accepted": False, "errors": ["存在程序问题、审查问题或 fail 时不能批准"], "program_issues": program}
        if not review.approved and not review.issues:
            return {"accepted": False, "errors": ["拒绝草案时必须给出具体可修订的问题"]}
        if not review.approved and "fail" not in review.checks.values():
            return {"accepted": False, "errors": ["拒绝草案时应指出至少一项 fail 检查"]}
        self.state["artifact"] = {**review.model_dump(), "draft_digest": plan_digest(self.draft["plan"])}
        self.record.status = "completed"
        return {"accepted": True, "status": "completed"}


class PlanCoordinatorTools(StructuredRole, PlanTools):
    feature = "agent_plan_coordinator"
    phased_draft = True

    def resources(self):
        # A review approves a particular resource table as well as the tasks that index it.
        return super().resources(include_discovered=False)

    def __init__(self, deps, record, emit, collaboration):
        EducationTools.__init__(self, deps, record, emit)
        self.collaboration = collaboration
        self.add_learning_context()
        if deps.settings.ollama_chat_model:
            self.add(schema("coordinate_plan_review", "按学习目标组织资料研究、活动规划和独立审查；用户确认后核验确认版本。",
                            {}), self.coordinate)
        self.add(schema("delegate_agents", "先委派并收集 researcher，再用研究任务的 name 委派 planner，收集草案后用草案的 name 委派 reviewer。同一批仅可并行无依赖子任务。", {
            "tasks": {"type": "array", "minItems": 1, "maxItems": 3, "items": {
                "type": "object", "additionalProperties": False,
                "properties": {"role": {"type": "string", "enum": ["researcher", "planner", "reviewer"]},
                               "name": {"type": "string", "maxLength": 64}, "instructions": TEXT,
                               "input_task_ids": {**STRINGS, "description": "已收集任务的简短 name（也支持 id）。规划引用研究，审查引用一个草案。有多份上游交付物或正在执行时，应明确指定。返工时指定使用的草案和审查。"}}, "required": ["role", "name", "instructions"]}},
        }, ("tasks",)), collaboration.delegate)
        self.add(schema("collect_agent_results", "等待指定子任务结束并读取交付物。", {
            "task_ids": {**STRINGS, "description": "子任务的简短 name 列表，也支持 id。"},
        }, ("task_ids",)), collaboration.collect)
        self.add(schema("report_team_failure", "有限返工仍不能得到合格成果时如实结束任务。", {"message": TEXT}, ("message",)), self.failure)
        if self.state.get("plan_confirmed"):
            collaboration.confirmed_input()
            self.add(schema("publish_plan", "发布用户确认且对应审查通过的版本。", {
                "review_task_id": {"type": "string", "description": "如有多份符合条件的审查，必填选定 reviewer 的 name 或 id。"},
            }), self.publish)
        else:
            self.add(schema("submit_reviewed_plan", "引用已完成规划和审查任务，提交同一版本合格草案等待用户确认。", {
                "draft_task_id": {"type": "string", "description": "选定 planner 的简短 name，也支持 id。"},
                "review_task_id": {"type": "string", "description": "审核该草案并批准的 reviewer 的简短 name，也支持 id。"},
            }, ("draft_task_id", "review_task_id")), self.submit_reviewed)

    def policy(self):
        roster = [self.collaboration.public(task) for task in self.collaboration.tasks.values()]
        return team_policy(self, "coordinator") + json.dumps({
            "tasks": roster, "confirmed": bool(self.state.get("plan_confirmed")),
            "confirmed_plan_task_id": self.state.get("confirmed_plan_task_id"),
            "instruction": "所有任务引用参数（包括名称含 id 的参数）优先用返回的短 name。确认后不能修改计划；若用户编辑使版本变化，委派 reviewer 审查 confirmed-plan，收集结果后再 publish_plan。",
        }, ensure_ascii=False)

    def repair_tool_call(self):
        return self.structured("coordinate_plan_review", EducationTools.input(self, []))

    async def worker(self, role, name, instructions, inputs):
        admitted = await self.collaboration.delegate({"tasks": [{
            "role": role, "name": name, "instructions": instructions, "input_task_ids": inputs,
        }]})
        if not admitted["accepted"]:
            raise GatewayError("PLAN_HANDOFF_FAILED", " ".join(admitted["errors"]))
        task_id = admitted["tasks"][0]["id"]
        result = await self.collaboration.collect({"task_ids": [task_id]})
        task = result["tasks"][0]
        if task["status"] != "completed":
            raise GatewayError(task.get("error_code") or "PLAN_HANDOFF_FAILED", f"{role} 未能完成交付")
        return task

    async def coordinate(self, _args):
        review_brief = "核对目标、先修、起点、预算、资料与可验证的学习成果。发现具体问题时退回并指出修改方法。"
        try:
            if self.state.get("plan_confirmed"):
                digest = plan_digest(self.state["plan"])
                if digest == self.state.get("approved_plan_digest"):
                    return await self.publish({})
                review = await self.worker("reviewer", "confirm-" + digest[:32], review_brief,
                                           [self.state["confirmed_plan_task_id"]])
                if review["artifact"]["approved"]:
                    return await self.publish({"review_task_id": review["id"]})
                return await self.failure({"message": review["artifact"]["summary"]})
            research = await self.worker("researcher", "course-research", "查阅可用资料并说明教学依据、学习者起点与资料缺口。", [])
            inputs = [research["id"]]
            for revision in range(self.deps.settings.agent_collaboration_max_revisions + 1):
                draft = await self.worker("planner", f"teaching-{revision}", "根据学习目标和研究依据设计教学活动。有审查意见时修订旧草案。", inputs)
                review = await self.worker("reviewer", f"review-{revision}", review_brief, [draft["id"]])
                if review["artifact"]["approved"]:
                    return await self.submit_reviewed({"draft_task_id": draft["id"], "review_task_id": review["id"]})
                inputs = [research["id"], draft["id"], review["id"]]
            return await self.failure({"message": review["artifact"]["summary"]})
        except GatewayError as exc:
            return await self.failure({"message": f"{exc.code}：{exc.message}"})

    async def submit_reviewed(self, args):
        try:
            draft = self.collaboration.resolve(args["draft_task_id"])
            review = self.collaboration.resolve(args["review_task_id"])
        except GatewayError as exc:
            return self.collaboration.handoff_error(exc.message)
        artifact, verdict = draft.get("artifact") or {}, review.get("artifact") or {}
        if draft["role"] != "planner" or review["role"] != "reviewer" or not verdict.get("approved") or verdict.get("draft_digest") != artifact.get("digest"):
            return self.collaboration.handoff_error("必须引用同一版本已通过独立审查的规划草案")
        plan = copy.deepcopy(artifact["plan"])
        resources = copy.deepcopy(artifact.get("resources") or [])
        if plan_digest(plan) != verdict["draft_digest"]:
            return self.collaboration.handoff_error("草案内容与已审查版本不一致")
        allowed, _ = self.scope_resources(resources)
        if len(allowed) != len(resources):
            return self.collaboration.handoff_error("审核资料超出当前课程权限")
        issues = plan_issues(plan, self.state, resources=resources)
        if issues:
            return {"accepted": False, "errors": [v["message"] for v in issues]}
        self.state.update({k: copy.deepcopy(artifact.get(k) or []) for k in ("evidences", "web_results")})
        outline = normalize_goal(self.state, artifact.get("goal_outline") or {})
        self.state.update(plan=plan, resources=resources, parsed_goal=outline["parsed_goal"],
                          goal_analysis=outline["goal_analysis"], skill_gaps=outline["skill_gaps"],
                          approved_plan_digest=verdict["draft_digest"], plan_review=copy.deepcopy(verdict))
        self.record.pending = {
            "kind": "plan_confirm", "plan": plan, "resources": resources, "review": copy.deepcopy(verdict),
            "goal_analysis": outline["goal_analysis"], "skill_gaps": outline["skill_gaps"],
            "plan_mode": self.state.get("plan_mode") or "goal_only",
            "agents": [self.collaboration.public(t) for t in self.collaboration.tasks.values()],
        }
        self.record.status = "awaiting_confirmation"
        self.trace(node="draft_plan", event="drafted", plan_generation_mode="team")
        return {"accepted": True, "status": "awaiting_confirmation"}

    def confirm(self, decision):
        if not isinstance(decision, dict) or decision.get("approved") is not True:
            return super().confirm(decision)
        edited = decision.get("plan")
        if edited is not None:
            plan = _edited_plan(edited)
            issues = plan_issues(plan, self.state, resources=self.state.get("resources") or [])
            if issues or any(sum(t["minutes"] for t in day["tasks"]) > _daily_budget(self.state) for day in _iter_days(plan)):
                raise GatewayError("PLAN_EDIT_INVALID", "请检查编辑后的步骤、资料和每日时长。")
            self.state["plan"] = plan
        self.state["plan_confirmed"] = True
        self.record.pending = None

    async def publish(self, args):
        digest = plan_digest(self.state["plan"])
        if digest != self.state.get("approved_plan_digest"):
            reviews = [task for task in self.collaboration.tasks.values()
                       if task["role"] == "reviewer" and task["status"] == "completed"
                       and (task.get("artifact") or {}).get("approved")
                       and (task.get("artifact") or {}).get("draft_digest") == digest]
            if not reviews:
                return {"accepted": False, "errors": ["用户编辑后的确认版本尚未通过独立审查，请先委派 reviewer"]}
            reference = args.get("review_task_id")
            if reference:
                try:
                    selected = self.collaboration.resolve(reference)
                except GatewayError as exc:
                    return self.collaboration.handoff_error(exc.message)
                if selected not in reviews:
                    return self.collaboration.handoff_error("选定的审查未批准当前确认版本")
            elif len(reviews) == 1:
                selected = reviews[0]
            else:
                return {"accepted": False, "errors": ["请通过 review_task_id 指定一份已通过的审查"],
                        "reviews": [self.collaboration.public(task) for task in reviews]}
            self.state["approved_plan_digest"], self.state["plan_review"] = digest, selected["artifact"]
        return await PlanTools.publish(self, args)

    async def failure(self, args):
        if self.state.get("plan_confirmed"):
            self.state["plan_confirmed"] = False
            self.record.status = "awaiting_confirmation"
            self.record.pending = {"kind": "plan_confirm", "plan": self.state["plan"],
                                   "resources": self.state.get("resources") or [],
                                   "plan_mode": self.state.get("plan_mode"),
                                   "review": {"approved": False, "summary": args["message"][:1200]}}
            return {"accepted": True, "status": "awaiting_confirmation"}
        self.record.status = "failed"
        self.state.update(failure_code="PLAN_COLLABORATION_FAILED", failure_message=args["message"][:1200])
        return {"accepted": True, "status": "failed"}
