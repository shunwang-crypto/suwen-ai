"""Read-only MCP adapter over authoritative educational tables and services."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

from eduagents_core.gateway.base import GatewayError
from sqlalchemy import select

from .db import tenant_session
from .models import (
    AssessmentAnswer,
    AssessmentAttempt,
    Attempt,
    HarnessSession,
    KnowledgeBase,
    KnowledgeComponent,
    LearningResource,
    MasteryRecord,
    OrgMember,
    Plan,
    Question,
    Quiz,
    User,
    UserPreference,
)


class LearningData:
    def __init__(self, *, redis=None, settings=None):
        self.redis, self.settings = redis, settings

    async def authorized_courses(self, state):
        uid, tid = uuid.UUID(state["user_id"]), uuid.UUID(state["tenant_id"])
        if uid != tid:
            raise GatewayError("MCP_FORBIDDEN", "用户身份不匹配")
        async with tenant_session(tid) as session:
            user = await session.get(User, uid)
            if user is None or user.status != "active":
                raise GatewayError("MCP_FORBIDDEN", "用户已停用")
            org_ids = tuple(str(value) for value in (await session.scalars(
                select(OrgMember.org_id).where(OrgMember.user_id == uid))).all())
        async with tenant_session(tid, org_ids=org_ids) as session:
            owners = [uid, *(uuid.UUID(value) for value in org_ids)]
            query = select(KnowledgeBase).where(KnowledgeBase.tenant_id.in_(owners))
            scope = state.get("kb_ids") or ([state["kb_id"]] if state.get("kb_id") else [])
            if scope:
                query = query.where(KnowledgeBase.id.in_([uuid.UUID(value) for value in scope]))
            courses = list((await session.scalars(query.order_by(KnowledgeBase.created_at).limit(100))).all())
            if scope and {str(course.id) for course in courses} != {str(value) for value in scope}:
                raise GatewayError("MCP_FORBIDDEN", "课程授权已变化")
            return courses, org_ids

    async def read(self, state, name, args):
        uid, tid = uuid.UUID(state["user_id"]), uuid.UUID(state["tenant_id"])
        courses, org_ids = await self.authorized_courses(state)
        course_ids = [course.id for course in courses]
        limit = min(20, max(1, int(args.get("limit", 10))))
        async with tenant_session(tid, org_ids=org_ids) as session:
            if name == "list_courses":
                return {"courses": [{"id": str(course.id), "name": course.name, "subject": course.subject,
                                     "version": course.kb_version} for course in courses[:limit]]}
            if name == "get_learning_preferences":
                # Preferences are lifecycle-controlled context, not raw profile copies.
                # Native callers must register this dependency before receiving the fields.
                from .memory_context import register_profile_context
                if state.get("_context_thread_id"):
                    admitted = await register_profile_context(state, used=True)
                    if not admitted:
                        return {"enabled": False, "preferences": {}}
                pref = await session.get(UserPreference, uid)
                if pref is not None and not pref.personalization_enabled:
                    return {"enabled": False, "preferences": {}}
                return {"enabled": True, "preferences": {
                    key: getattr(pref, key) for key in ("explanation_style", "verbosity", "daily_minutes", "goal")
                } if pref else {}}
            if name in {"get_learning_profile", "get_weak_concepts"}:
                query = select(MasteryRecord, KnowledgeComponent).join(
                    KnowledgeComponent, KnowledgeComponent.id == MasteryRecord.kc_id).where(
                    MasteryRecord.user_id == uid, MasteryRecord.tenant_id == tid,
                    KnowledgeComponent.kb_id.in_(course_ids), KnowledgeComponent.superseded_by_id.is_(None))
                if name == "get_weak_concepts":
                    query = query.where(MasteryRecord.p_mastery < 0.6)
                rows = (await session.execute(query.order_by(MasteryRecord.p_mastery).limit(limit))).all()
                return {"basis": "persisted_bkt", "concepts": [
                    {"kc_id": str(kc.id), "kb_id": str(kc.kb_id), "name": kc.canonical_name,
                     "p_mastery": mastery.p_mastery, "confidence": mastery.confidence,
                     "last_seen": mastery.last_seen} for mastery, kc in rows]}
            if name in {"get_recent_mistakes", "get_due_reviews"}:
                # The established review service defines due and course filtering.
                from .deps import AuthContext
                from .routers.reviews import list_errors, today_queue
                ctx = AuthContext(uid, tid, "student", "", org_ids=org_ids)
                if name == "get_due_reviews":
                    # today_queue uses virtual time/Redis; supplied by application binding.
                    if self.redis is None:
                        raise GatewayError("MCP_UNAVAILABLE", "复习时间服务未配置")
                    # The existing read service needs only app.state, not an
                    # HTTP identity. AuthContext above remains authoritative.
                    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
                        redis=self.redis, settings=self.settings)))
                    result = await today_queue(request, ctx=ctx)
                    if state.get("kb_ids") or state.get("kb_id"):
                        result = {**result, "items": [item for item in result["items"]
                            if item.get("kb_id") in {str(v) for v in course_ids}], "total_due": None,
                            "scope": "authorized_course_subset_of_today_queue"}
                    return {**result, "items": result["items"][:limit]}
                # Reuse the real course/error policy and serialization; no alternate scoring.
                scope = course_ids[0] if len(course_ids) == 1 else None
                if state.get("kb_ids") and len(course_ids) != len(state["kb_ids"]):
                    raise GatewayError("MCP_FORBIDDEN", "课程授权已变化")
                result = await list_errors(state="active", cause=None, kc_id=None, kb_id=scope, q=None,
                                           linked=None, page=1, page_size=limit, ctx=ctx)
                # Multi-course tasks cannot receive errors outside their scope.
                if len(course_ids) > 1 and (state.get("kb_ids") or state.get("kb_id")):
                    return {"courses": [await list_errors(state="active", cause=None, kc_id=None, kb_id=course,
                        q=None, linked=None, page=1, page_size=max(1, limit // len(course_ids)), ctx=ctx)
                        for course in course_ids[:limit]]}
                return result
            if name == "get_assessment_results":
                rows = (await session.execute(select(Attempt, Question, Quiz).join(
                    Question, Question.id == Attempt.question_id).join(Quiz, Quiz.id == Question.quiz_id).where(
                    Attempt.user_id == uid, Attempt.tenant_id == tid, Quiz.user_id == uid,
                    Quiz.kb_id.in_(course_ids)).order_by(Attempt.at.desc()).limit(limit))).all()
                assessed = (await session.execute(select(AssessmentAnswer, AssessmentAttempt).join(
                    AssessmentAttempt, AssessmentAttempt.id == AssessmentAnswer.attempt_id).join(
                    LearningResource, LearningResource.id == AssessmentAttempt.resource_id).where(
                    AssessmentAttempt.student_id == uid, AssessmentAttempt.tenant_id == tid,
                    AssessmentAnswer.grading_status.in_(["graded", "verified"]),
                    LearningResource.linked_kb_id.in_(course_ids)).order_by(
                    AssessmentAnswer.created_at.desc()).limit(limit))).all()
                return {"assessment_answers": [{"id": str(answer.id), "attempt_id": str(attempt.id),
                    "score": answer.score, "max_score": answer.max_score, "is_correct": answer.is_correct,
                    "title": attempt.title[:500]} for answer, attempt in assessed],
                    "attempts": [{"id": str(attempt.id), "question_id": str(question.id),
                    "stem": question.stem[:1500], "response": attempt.response[:1500],
                    "is_correct": attempt.is_correct, "score": attempt.llm_score,
                    "at": attempt.at} for attempt, question, _quiz in rows]}
            if name == "list_pending_tasks":
                rows = (await session.scalars(select(HarnessSession).where(
                    HarnessSession.user_id == uid, HarnessSession.tenant_id == tid,
                    HarnessSession.status == "awaiting_confirmation").order_by(
                    HarnessSession.updated_at.desc()).limit(limit))).all()
                return {"tasks": [{"thread_id": row.thread_id, "kind": row.kind, "status": row.status}
                                  for row in rows if not state.get("kb_ids") or
                                  str((row.state or {}).get("kb_id", "")) in {str(v) for v in course_ids}]}
            if name in {"list_learning_plans", "get_plan_progress", "get_study_schedule"}:
                query = select(Plan).where(Plan.user_id == uid, Plan.tenant_id == tid)
                if state.get("kb_ids") or state.get("kb_id"):
                    query = query.where(Plan.kb_id.in_(course_ids))
                if name == "get_plan_progress":
                    query = query.where(Plan.id == uuid.UUID(args["plan_id"]))
                rows = (await session.scalars(query.order_by(Plan.created_at.desc()).limit(limit))).all()
                if name == "get_plan_progress" and not rows:
                    raise GatewayError("MCP_NOT_FOUND", "计划不可访问")
                from .plan_adjust import plan_progress, plan_schedule_snapshot
                schedule = {}
                if name == "get_study_schedule":
                    from . import timectl
                    from .budget import CN_TZ
                    if self.redis is None:
                        raise GatewayError("MCP_UNAVAILABLE", "计划时间服务未配置")
                    today = (await timectl.now(self.redis)).astimezone(CN_TZ).date()
                    schedule = {plan.id: plan_schedule_snapshot(plan.created_at.astimezone(CN_TZ).date(),
                                plan.structure_json, today) for plan in rows}
                return {"plans": [{"id": str(plan.id), "goal": plan.goal[:500], "status": plan.status,
                                   "kb_id": str(plan.kb_id) if plan.kb_id else None,
                                   "version": plan.version, "structure": plan.structure_json,
                                   "progress": plan_progress(plan.structure_json),
                                   **({"schedule": schedule[plan.id]} if schedule else {})} for plan in rows]}
        raise GatewayError("MCP_TOOL_DENIED", "不支持该只读操作")
