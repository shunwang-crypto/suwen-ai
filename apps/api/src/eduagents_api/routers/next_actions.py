"""The single server-owned decision source for the Today page.

GET /api/next-actions: 确定性聚合 (零 LLM), 每一条推荐都能回答"为什么推它":
- review: FSRS 今日到期错题数 —— 口径 = reviews.today_queue (活跃态 + is_due,
  含 §9 虚拟时钟, 空卡视为到期), 常量直接 import reviews 保持单一出处;
- resume_insight (F8-A2 核心): learner_insights 最近的 confused/misconception 条目,
  "上次你在『X』卡住了" —— confused 是对话反思里的学生原话, 链回 /chat?q= 续问;
  misconception 是辅导小结记录的易错点, 链到 /tutor 换题重练;
- weak_practice: 复用 profile_summary.weak_point_kcs 的 top 薄弱 KC, 理由沿用
  difficulty_rationale 的 zone/reason 定性词 (P2-7), 链到 /quiz?weak=1 定向出题卡;
- plan_task: active plan's current task with exact plan/task attribution;
- cold start: one diagnostic action while evidence is absent and a real course
  scope is ready; users without any material receive an empty action list so
  Today can offer upload or a goal-only plan instead of a dead Quiz link.

优先级 到期复习 > 上次卡点 > 有充分证据的薄弱点 > active 计划当前任务 > 冷启动，最多 5 条。
脱敏口径 (P2-7): 理由只用定性词 (zone_label 两档等), 不带掌握度小数;
resume_insight 的学生原话只经本鉴权接口回给本人, 续问 q 也只进其本人的 prompt。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from urllib.parse import quote as quote_url
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from .. import timectl
from ..db import tenant_session
from ..deps import AuthContext, api_rate_limited
from ..learner_memory import insight_payload
from ..models import KnowledgeBase, KnowledgeComponent, LearnerInsight, LearnerMemoryHead
from ..plan_adjust import (
    active_plan,
    iter_tasks,
    plan_schedule_snapshot,
    task_identity,
    task_status,
)
from ..profile_summary import weak_point_kcs
from ..reason_codes import ZONE_VALUES, ReasonCode, reason_payload
from ..services import quiz_kc_readiness

# B3 到期数同源: 与 /api/reviews/today 的 total_due 调同一个函数 (唯一出处),
# 开场卡与复习页的"到期数"不再各查各的 (此前 5 vs 37 打架)
from .reviews import due_error_items

router = APIRouter(prefix="/api/next-actions", tags=["next-actions"])

MAX_ITEMS = 5
_WEAK_TOP = 2  # weak_practice 最多取 2 个薄弱 KC (review/resume/plan 各 1 时恰好凑满 5)
_RESUME_KINDS = ("confused", "misconception")  # understood 不是卡点, 不进开场卡
_RESUME_QUOTE_MAX = 60  # 理由里引用的学生原话截断长度
_RESUME_Q_MAX = 200  # /chat?q= 续问里带的原话截断长度 (进本人 prompt, 不出境他人)
_TITLE_LABEL_MAX = 12  # 无 KC 名时标题里原话片段的截断长度
_GOAL_MAX = 20  # plan_task 理由里计划目标的截断长度


def _ellipsis(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def plan_today_snapshot(
    goal: str,
    plan_id: str,
    kb_id: str | None,
    created: date,
    structure: dict | None,
    today: date,
) -> dict | None:
    """活跃计划"截至今天"的未完成任务快照; 无未完成任务返回 None (不推)。

    第 N 天 = 自创建日起算 (创建当天为第 1 天); 任务的日程号取 day.day (int),
    缺失时保守视为已到期 (宁可多提醒, 不静默漏任务)。全部完成 -> 不打扰。
    """
    snapshot = plan_schedule_snapshot(created, structure, today)
    due_keys = set(snapshot["today_tasks"]) | set(snapshot["overdue_tasks"])
    due_tasks = [
        task
        for _si, _di, _ti, _stage, _day, task in iter_tasks(structure)
        if task_identity(task) in due_keys and task_status(task) == "pending"
    ]
    undone = len(due_tasks)
    if undone == 0:
        return None
    first = due_tasks[0]
    first_id = task_identity(first)
    if first_id is None:
        return None
    return {
        "goal": goal,
        "plan_id": plan_id,
        "kb_id": kb_id,
        "task_id": first_id,
        "title": str(first.get("title") or first.get("objective") or "继续当前任务")[:120],
        "action_type": str(first.get("action_type") or "tutor"),
        "topic": str((first.get("kc_names") or [first.get("title") or goal])[0])[:120],
        "count": first.get("practice_count") or 3,
        "difficulty": first.get("difficulty") or "mid",
        "day_no": snapshot["current_day"],
        "undone": undone,
    }


def _resume_item(insight: dict) -> dict:
    """resume_insight 条目: 标题点名卡点, 理由引用记忆出处, 链接按 kind 分流。

    confused = 对话反思存的学生原话 -> /chat?q= 带原话续问 (chat 页 ?q= 自动发问,
    点击即"继续上次的疑问"); misconception = 辅导小结的易错点描述 -> /tutor 重练。
    原话是用户自己的话, 只进其本人的 prompt (P2-7 口径允许)。
    """
    kc_name = (insight.get("kc_name") or "").strip()
    kind = insight.get("kind") or ""
    text = (insight.get("text") or "").strip()
    label = kc_name or _ellipsis(text, _TITLE_LABEL_MAX)
    quote = _ellipsis(text, _RESUME_QUOTE_MAX)
    if kind == "misconception":
        reason = f"辅导小结记录过这个易错点：“{quote}”"
        payload = reason_payload(
            ReasonCode.RESUME_MISCONCEPTION, quote=quote, kc_name=kc_name or None
        )
        href = "/tutor"
    else:
        reason = f"长期记忆里记着你当时的原话：“{quote}”"
        payload = reason_payload(
            ReasonCode.RESUME_CONFUSED, quote=quote, kc_name=kc_name or None
        )
        topic = f"学「{kc_name}」时" if kc_name else ""
        question = f"上次{topic}我有个疑问：{_ellipsis(text, _RESUME_Q_MAX)} —— 请接着帮我讲清楚。"
        href = "/chat?q=" + quote_url(question)
    return {
        "type": "resume_insight",
        "title": f"上次你在『{label}』卡住了，要继续吗",
        "reason": reason,
        **payload,
        "href": href,
    }


def compose_next_actions(
    *,
    due_count: int,
    insight: dict | None,
    weak_points: list[dict],
    plan: dict | None,
    can_start_diagnostic: bool = True,
) -> list[dict]:
    """确定性拼装推荐条目 (纯函数, 单测入口): 优先级排布 + ≤5 条 + 冷启动兜底。

    入参均为已加载的快照: due_count 到期错题数; insight 最近卡点条目
    {kc_name, kind, text}; weak_points 为 weak_point_kcs 输出 (理由用其 reason/zone
    定性字段, 不触碰 p_mastery 小数); plan 为 plan_today_snapshot 输出。
    """
    items: list[dict] = []
    if due_count > 0:
        items.append(
            {
                "type": "review",
                "title": f"{due_count} 道错题到期了",
                "reason": "FSRS 间隔复习排程：这些错题今天到了最佳复习时点，现在重练巩固效果最好",
                **reason_payload(ReasonCode.REVIEW_DUE, count=due_count),
                "href": "/reviews",
            }
        )
    if insight is not None and (insight.get("text") or "").strip():
        items.append(_resume_item(insight))
    for wp in weak_points[:_WEAK_TOP]:
        # reason 沿用 difficulty_rationale 的定性话术 (zone 两档词, 无掌握度小数)。
        # 稳定码直接透传 weak_point_kcs 已产出的 MASTERY_ZONE payload —— 参数在
        # difficulty_rationale 一处组装, 这里不重算, 免得两边漂。
        zone = wp.get("zone") if wp.get("zone") in ZONE_VALUES else "待巩固"
        if wp.get("reason_code") and isinstance(wp.get("reason_params"), dict):
            reason = wp.get("reason") or f"掌握度{zone}，定向练习最见效"
            payload = {
                "reason_code": wp["reason_code"],
                "reason_params": dict(wp["reason_params"]),
            }
        else:
            reason = wp.get("reason") or f"掌握度{zone}，定向练习最见效"
            payload = reason_payload(ReasonCode.WEAK_KC_GENERIC, zone=zone)
        items.append(
            {
                "type": "weak_practice",
                "title": f"练一练薄弱点『{wp.get('name', '')}』",
                "reason": reason,
                **payload,
                "href": "/quiz?weak=1",
            }
        )
    if plan is not None:
        items.append(
            {
                "type": "plan_task",
                "title": f"继续：{_ellipsis(plan['title'], 60)}",
                "reason": (
                    f"计划《{_ellipsis(plan['goal'], _GOAL_MAX)}》进行到第 {plan['day_no']} 天，"
                    f"按日程还有 {plan['undone']} 个任务没完成"
                ),
                **reason_payload(
                    ReasonCode.PLAN_TASK_PROGRESS,
                    goal=_ellipsis(plan["goal"], _GOAL_MAX),
                    day_no=int(plan["day_no"]),
                    undone=int(plan["undone"]),
                ),
                "href": _plan_task_href(plan),
            }
        )
    if not items and can_start_diagnostic:
        items = [
            {
                "type": "cold_start",
                "title": "先做一次摸底练习",
                "reason": "还没有足够的真实作答证据，先用几道题建立起点，再决定接下来怎么学",
                **reason_payload(ReasonCode.COLD_START_NO_EVIDENCE),
                "href": "/quiz",
            }
        ]
    return items[:MAX_ITEMS]


def _plan_task_href(plan: dict) -> str:
    """Build an execution URL that cannot lose plan/task attribution."""
    action_type = plan.get("action_type")
    path = "/quiz" if action_type in {"practice", "mixed"} else "/tutor"
    if action_type == "review_errors":
        path = "/reviews"
    params = {"plan_id": plan["plan_id"], "task_id": plan["task_id"]}
    if path == "/quiz":
        params.update(
            {
                "topic": plan["topic"],
                "count": str(plan["count"]),
                "difficulty": plan["difficulty"],
            }
        )
    if plan.get("kb_id"):
        params["kb"] = plan["kb_id"]
    return f"{path}?{urlencode(params)}"


async def _load_snapshots(
    ctx: AuthContext, now_dt: datetime, *, gateway_mode: str
) -> tuple[int, dict | None, dict | None, bool]:
    """Load the deterministic recommendation snapshots in one transaction."""
    async with tenant_session(ctx.tenant_id, org_ids=ctx.org_ids) as session:
        # 到期数 = len(全量到期集合), 与 reviews.today 的 total_due 同一函数 (B3)
        due_count = len(await due_error_items(session, ctx.user_id, now_dt))

        insight_rows = (
            await session.execute(
                select(LearnerInsight, KnowledgeComponent.canonical_name, LearnerMemoryHead.current_id)
                .outerjoin(KnowledgeComponent, KnowledgeComponent.id == LearnerInsight.kc_id)
                .outerjoin(LearnerMemoryHead, (LearnerMemoryHead.user_id == LearnerInsight.user_id)
                           & (LearnerMemoryHead.scope_key == LearnerInsight.scope_key))
                .where(
                    LearnerInsight.user_id == ctx.user_id,
                )
                .order_by(LearnerInsight.created_at.desc(), LearnerInsight.id.desc())
                .limit(100)
            )
        ).all()
        insight = None
        from eduagents_core.education.memory import effective_status, latest_observations

        current = latest_observations([
            {**insight_payload(row, name), **({"head_current": current_id == row.id} if row.scope_key else {})}
            for row, name, current_id in insight_rows
        ])
        eligible = [item for item in current if item["kind"] in _RESUME_KINDS and effective_status(item, now_dt) == "active"]
        if eligible:
            chosen = max(eligible, key=lambda item: (item["observed_at"] or item["created_at"], item["id"]))
            insight = {key: chosen[key] for key in ("kc_name", "kind", "text")}

        plan_row = await active_plan(session, uuid.UUID(str(ctx.tenant_id)), uuid.UUID(str(ctx.user_id)))
        plan = (
            plan_today_snapshot(
                plan_row.goal,
                str(plan_row.id),
                str(plan_row.kb_id) if plan_row.kb_id else None,
                plan_row.created_at.date(),
                plan_row.structure_json,
                now_dt.date(),
            )
            if plan_row is not None
            else None
        )
        # A raw KC row is not enough to start a diagnostic: it may belong to a
        # still-processing/empty course, or be a superseded enrichment record.
        # Reuse the same KB/document/KC barrier as quiz creation so Today never
        # links to a dead `/quiz` entry point.  In stub mode this intentionally
        # accepts chapter-fallback KCs, matching the local demo gateway policy.
        visible_kbs = (
            await session.scalars(
                select(KnowledgeBase).order_by(KnowledgeBase.created_at)
            )
        ).all()
        can_start_diagnostic = False
        for kb in visible_kbs:
            readiness = await quiz_kc_readiness(
                session,
                tenant_id=ctx.tenant_id,
                kb_id=kb.id,
                gateway_mode=gateway_mode,
                org_ids=ctx.org_ids,
            )
            if readiness.status == "ready":
                can_start_diagnostic = True
                break
    return due_count, insight, plan, can_start_diagnostic


@router.get("")
async def next_actions(request: Request, ctx: AuthContext = Depends(api_rate_limited)):
    """可解释的"下一步"推荐 (G13): 全部确定性聚合, 逐条自带"为什么"。"""
    now_dt = await timectl.now(request.app.state.redis)
    settings = getattr(request.app.state, "settings", None)
    gateway_mode = getattr(settings, "gateway_mode", None)
    if not isinstance(gateway_mode, str) or not gateway_mode:
        from eduagents_core.config import get_settings

        gateway_mode = get_settings().gateway_mode
    due_count, insight, plan, can_start_diagnostic = await _load_snapshots(
        ctx, now_dt, gateway_mode=gateway_mode
    )
    # 薄弱点走既有共用函数 (自开事务); kb 不限定 —— 开场卡是全局视角
    weak = await weak_point_kcs(
        ctx.tenant_id,
        ctx.user_id,
        [],
        org_ids=ctx.org_ids,
    )
    items = compose_next_actions(
        due_count=due_count,
        insight=insight,
        weak_points=weak,
        plan=plan,
        can_start_diagnostic=can_start_diagnostic,
    )
    return {"items": items}
