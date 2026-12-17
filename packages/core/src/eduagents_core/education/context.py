from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict

from ..config import Settings
from ..gateway.base import ModelGateway
from .prompts import PromptBundle


@dataclass
class EducationDeps:
    """任务外部依赖注入 (闭包捕获, 不进 state — state 必须可序列化为快照)。

    web_search: async (query, required, search_depth, max_results)
        -> list[{title, url, content}] | (list, from_cache) | None
    retrieval:  RetrievalService | None (未配置知识库栈时 None)
    """

    settings: Settings
    gateway: ModelGateway
    retrieval: Any = None
    web_search: Callable[..., Any] | None = None
    # Offline evaluation can inject a candidate without changing deployment.
    prompt_bundle: PromptBundle | None = None
    # Host service: snapshot(state), search(state, query, kc_names, limit).
    memory: Any = None
    section_sources: Callable[..., Any] | None = None
    # Revalidate retrieved identities, content, permissions and document versions.
    validate_evidence: Callable[..., Any] | None = None
    runtime_manager: Any = None
    # Authenticated, read-only business data; identities are supplied by the host.
    learning_data: Any = None


class QaState(TypedDict, total=False):
    """qa 任务状态 (§5.3 Agentic RAG 自省环)。trace 事件由 API 层转发为 SSE trace_event。"""

    messages: list[dict]
    query: str
    tenant_id: str
    user_id: str
    request_id: str
    kb_id: str  # 空串 = 未绑定知识库 (联合检索时为 kb_ids[0], 路由判定用)
    kb_ids: list[str]  # Wave3 联合检索: 多库列表 (个人+机构), 检索层 MatchAny
    owner_ids: list[str]  # 上述授权库的 owner_id 集 (向量检索纵深过滤)
    requested_route: str  # 用户显式选择: web | kb；空串时仍由规则/LLM 自动路由
    response_mode: str  # fast | think | research；fast+kb 跳过首轮查询规划以降低首 token 延迟
    answer_tier: str  # standard | strong；strong 的网页路径会启用深度检索
    route: str  # kb | web | direct
    route_reason: str
    evidences: list[
        dict
    ]  # RetrievedChunk 序列化: chunk_id/doc_id/text/heading_path/page_start/score
    web_results: list[dict]
    retry_count: int
    confident: bool
    kb_search_status: str  # not_started | running | success | empty | failed
    grade_passed: bool
    answer: str
    refused: bool
    refusal_reason: str
    followups: list[str]  # 末节点追问建议 (至多 3 条, 失败降级为空; API 层发 followups 事件)
    profile_summary: str  # 学生画像摘要 (≤300 字, API 层 profile_summary.py 产出; 空=无画像)
    profile_weak_points: list[str]  # 上述摘要中的薄弱 KC 名 (进 trace, 供前端可见)
    minor: bool  # 未成年模式 (P0-5): generate 追加安全约束段, web 结果过审用 strict 阈值
    trace: list[dict]


class QuizState(TypedDict, total=False):
    """quiz 任务 (§5.4): blueprint → interrupt 确认 → 生成 → schema 校验重试 → 入库。"""

    tenant_id: str
    user_id: str
    request_id: str
    thread_id: str
    confirmation_mode: str  # auto | required
    plan_id: str  # safe plan attribution; never contains task/problem content
    task_id: str
    evidence_policy: str  # mastery_eligible | calibration_only
    plan_mode: str  # standalone | course_bound | goal_only; latter two describe plan scope
    kb_id: str
    topic: str
    num_questions: int
    difficulty_mix: dict  # {"easy": n, "mid": n, "hard": n}
    kc_names: list[str]  # 定向薄弱点 (M4 画像接入后自动填充)
    blueprint: dict  # {items: [{kc_name, type, difficulty}], summary}
    blueprint_confirmed: bool
    questions: list[dict]  # 严格 schema 见 quiz.QUESTION_SCHEMA
    validation_errors: list[str]
    retry_count: int
    terminal_outcome: str  # succeeded | cancelled_by_user | generation_failed | validation_failed
    generation_status: str  # ok | empty | invalid_json | invalid_shape
    ever_generated_nonempty: bool
    failure_code: str
    trace: list[dict]


class PlanState(TypedDict, total=False):
    """planner 任务: 目标解析 → (摸底题由 quiz 复用) → 检索资源 → 生成计划 → interrupt 确认。"""

    tenant_id: str
    user_id: str
    request_id: str
    plan_mode: str  # course_bound | goal_only
    kb_id: str
    goal: str
    current_level: str  # 用户自报的当前基础；空串=未提供
    target_outcome: str  # 用户希望达到的可观察成果；空串=未提供
    success_criteria: str  # 用户自定的验收标准；空串=未提供
    budget_hours_per_day: float
    total_days: int
    diagnosis: dict  # {kc_name: {evidence_state, mastery_band?}}; never model-estimated
    baseline_topics: list[str]  # 目标中尚未验证或证据不足的主题
    profile_summary: str  # 脱敏后的 plan 角色画像切片；只含定性标签和偏好
    profile_weak_points: list[str]
    resources: list[dict]  # 知识库分块 / 安全 web 资源 (确认后持久化为 PlanResource)
    plan: (
        dict  # executable tasks; resource_ref is transient until finalize_plan assigns resource_id
    )
    plan_confirmed: bool
    trace: list[dict]


class TutorState(TypedDict, total=False):
    """tutor 任务 (F4 苏格拉底): 三层提示状态机, hint_level 0..3, 3 之前禁止完整答案。"""

    messages: list[dict]
    tenant_id: str
    user_id: str
    request_id: str
    plan_id: str  # safe plan attribution, bound when the thread is first created
    task_id: str
    problem: str
    # Safe identifiers only. Source bytes and image data never enter checkpoints.
    tutor_draft_id: str
    attachment_id: str
    problem_page_no: int | None
    hint_level: int  # 0=开场提问 1=方向性 2=关键步骤 3=展开讲解(完整解答)
    # 题目命中 KC 的掌握度定性档 (mastered/near/reinforce/weak/""), 由路由层按
    # p_mastery 算好注入 —— 任务内不查库 (EducationDeps 无 session)。只用于决定**起始**
    # hint_level: 已经会的人不该从第 0 层开场提问慢慢爬。空串=无画像, 保持原行为。
    mastery_band: str
    answer_requests: int  # 学生索要答案次数: 第1次温和坚持, 第2次给答案
    stuck_type: str  # concept | calculation | misread | unknown
    reply: str
    session_summary: str  # 辅导小结 (写入画像, M4)
    trace: list[dict]
