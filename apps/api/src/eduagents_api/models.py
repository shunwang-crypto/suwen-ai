from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, REAL, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _tenant_col() -> Mapped[uuid.UUID]:
    # 租户语义 (Wave3 泛化, decisions.md D14): tenant_id = owner_id —
    # knowledge_bases.owner_type='user' 时为 user_id, ='org' 时为 org_id;
    # 下游 documents/chunks 沿用其所属 kb 的 owner_id。列名保持 tenant_id 不改。
    return mapped_column(UUID(as_uuid=True), nullable=False, index=True)


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# user_id 外键 (0003, P0-4 注销可执行): attempts/chat_sessions/error_items/mastery_log/
# mastery_records/plans/quizzes/org_members 的 user_id 在 DB 层有 FK(users.id)
# ON DELETE CASCADE; usage_log 为 ON DELETE SET NULL (审计留档, 决策见 0003 迁移头注释)。
# ORM 列保持裸 UUID 不声明 ForeignKey: 0001 从零重放用 create_all(当前元数据),
# 若在 ORM 声明会在 0001 就建出约束, 与 0003 的 create_foreign_key 重复。

# RLS 生效表清单 (owner_id 语义): 迁移脚本据此启用 ENABLE + FORCE ROW LEVEL SECURITY。
# orgs/org_members 也启用 RLS, 但策略形状不同 (无 tenant_id 列), 由 0002 单独建。
# 注意: 本清单被 0001 迭代建策略, 0001 之后新建的租户表 (feedback/learner_insights/
# user_preferences) **不得**追加进来 —— 从零重放时 0001 执行会撞"表不存在";
# 它们的 ENABLE+FORCE+策略由各自迁移 (0004/0005) 按同一 GUC 口径单独建。
TENANT_TABLES = [
    "knowledge_bases",
    "documents",
    "chunks",
    "knowledge_components",
    "kc_edges",
    "mastery_records",
    "mastery_log",
    "quizzes",
    "questions",
    "attempts",
    "error_items",
    "plans",
    "plan_adjustments",
    "chat_sessions",
    "chat_messages",
    "usage_log",
]


class Organization(Base):
    """M0 遗留占位表 (users.org_id 的 FK 目标), 已被 Wave3 的 Org/OrgMember 取代。
    保留仅为不动 users 表结构; 无任何读写路径, 见 decisions.md D14。"""

    __tablename__ = "organizations"
    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = _created_at()


class Org(Base):
    """机构 (企业后台共享知识库的所有者主体, Wave3)。

    id 直接作为机构库的 owner_id 落在 knowledge_bases.tenant_id 上 (owner_type='org'),
    因此 documents/chunks/Milvus payload 的 tenant_id 传播链一行不改。
    """

    __tablename__ = "orgs"
    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # 8 位免混淆大写字母+数字; 邀请即凭码 join (无邮件邀请, P1)
    invite_code: Mapped[str] = mapped_column(String(16), unique=True, nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    storage_quota_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=512)
    created_at: Mapped[datetime] = _created_at()


class OrgMember(Base):
    """机构成员。入会即挂载机构库 (无 mount 表): 成员可读, 仅 admin 可写。"""

    __tablename__ = "org_members"
    org_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orgs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="member")
    joined_at: Mapped[datetime] = _created_at()


class User(Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    # 0013: 新注册用户在邮箱验证码消费成功的同一事务中写入；历史用户由迁移
    # 按兼容策略回填为 created_at，避免现有账号被突然锁在登录外。
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    password_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    auth_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="student")
    org_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id"), nullable=True
    )
    # 账号生命周期 (0003, P1-3 封禁): active|disabled; 非 active 一律 403 ACCOUNT_DISABLED
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    # 未成年人保护 (0003, P0-5 未成年线消费): 出生年份声明 + 监护人同意
    birth_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    guardian_consent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # 套餐骨架 (0003, P2-14 预算线消费): free|pilot|...; override 非空时覆盖全局日预算
    plan: Mapped[str] = mapped_column(
        String(16), nullable=False, default="free", server_default="free"
    )
    daily_budget_cny_override: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = _created_at()


class UserModelCredential(Base):
    """Encrypted, user-owned provider credential (0017).

    Only ciphertext, nonce, key version and a four-character display hint are
    persisted.  The plaintext is decrypted by the request-scoped gateway
    resolver and is never part of an API schema, job payload or trace.
    """

    __tablename__ = "user_model_credentials"
    __table_args__ = (
        UniqueConstraint("user_id", "provider", name="uq_user_model_credentials_provider"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The tenant column makes the RLS boundary explicit even for future org
    # membership changes; personal credentials currently use user_id here.
    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="deepseek")
    encrypted_api_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    encryption_nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    encryption_key_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    key_last_four: Mapped[str] = mapped_column(String(4), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    fallback_to_platform: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    normal_model: Mapped[str] = mapped_column(String(128), nullable=False)
    reasoning_model: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    last_validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_validation_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class RegistrationInvite(Base):
    """Hashed platform invite; plaintext is intentionally never a model field."""

    __tablename__ = "registration_invites"
    id: Mapped[uuid.UUID] = _uuid_pk()
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active", index=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    max_uses: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    used_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = _created_at()
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    used_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revocation_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    rotated_from: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = _created_at()


class PasswordResetToken(Base):
    """密码找回 token (原文只进邮件链接, 库里只存 sha256, 同 refresh_tokens 口径)。

    协调约定 (计费线 x 认证线, 全仓唯一定义在此): 表由计费线迁移 0006 以
    ORM 子集 create_all 建出, 本定义即建表结构; 认证线 (routers/auth.py) 只
    import 使用, 不写迁移。0001 的建表清单已冻结 (_TABLES_AT_0001), 从零重放
    不会提前建出本表; 新表可直接声明 FK (同 learner_insights, 见 0003 头注释)。

    RLS (0006): ENABLE+FORCE, 仅服务层策略 prt_service_all — 读写都要求事务内
    set_config('app.billing_service', 'true', true); 用户侧无任何直读路径。
    单次性: used_at 非空即作废; 同用户重新申请时旧未用行直接删除。
    """

    __tablename__ = "password_reset_tokens"
    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _created_at()


class KnowledgeBase(Base):
    __tablename__ = "knowledge_bases"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()  # owner_id
    # 判别列: 'user' -> tenant_id 是 user_id; 'org' -> tenant_id 是 orgs.id
    owner_type: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default="user", default="user"
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(64), nullable=False, default="general")
    kb_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    config_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    kb_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # 两阶段状态机: pending→parsing→chunking→embedding→ready→enriching→enriched | failed
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    parse_backend: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Bounded page-level facts only: method/status/counts/error codes.  Never
    # stores PDF text, rendered images, model responses or credentials.
    recognition_meta_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # 最小审计 (机构库演示"谁传的"); 存量行为 NULL, 不回填
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Building a later version must not hide the last complete publication.
    published_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class Chunk(Base):
    __tablename__ = "chunks"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    doc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    document_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    parent_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    context_prefix: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    heading_path: Mapped[str] = mapped_column(Text, nullable=False, default="")
    kc_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding_status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = _created_at()


class KnowledgeComponent(Base):
    __tablename__ = "knowledge_components"
    __table_args__ = (
        CheckConstraint(
            "source_kind IN ('enrichment', 'chapter_fallback')",
            name="ck_knowledge_components_source_kind",
        ),
        Index(
            "uq_knowledge_components_kb_stable_key",
            "kb_id",
            "stable_key",
            unique=True,
            postgresql_where=text("stable_key IS NOT NULL"),
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    kb_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    canonical_name: Mapped[str] = mapped_column(String(255), nullable=False)
    aliases: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    source_kind: Mapped[str] = mapped_column(
        String(32), nullable=False, default="enrichment", server_default="enrichment"
    )
    stable_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    superseded_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "knowledge_components.id",
            name="fk_knowledge_components_superseded_by_id",
            ondelete="SET NULL",
        ),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = _created_at()


class KcEdge(Base):
    __tablename__ = "kc_edges"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    from_kc: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_components.id", ondelete="CASCADE")
    )
    to_kc: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_components.id", ondelete="CASCADE")
    )
    type: Mapped[str] = mapped_column(String(24), nullable=False, default="prerequisite")


class MasteryRecord(Base):
    __tablename__ = "mastery_records"
    __table_args__ = (UniqueConstraint("user_id", "kc_id", name="uq_mastery_user_kc"),)
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    kc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_components.id", ondelete="CASCADE")
    )
    p_mastery: Mapped[float] = mapped_column(Float, nullable=False, default=0.3)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    fsrs_card_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class MasteryLog(Base):
    __tablename__ = "mastery_log"
    __table_args__ = (
        Index(
            "uq_mastery_log_evidence",
            "tenant_id",
            "user_id",
            "kc_id",
            "evidence_type",
            "evidence_id",
            unique=True,
            postgresql_where=text("evidence_id IS NOT NULL"),
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    kc_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    old_p: Mapped[float] = mapped_column(Float, nullable=False)
    new_p: Mapped[float] = mapped_column(Float, nullable=False)
    event_order: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False)
    is_correct: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    params_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    evidence_type: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    weight: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    at: Mapped[datetime] = _created_at()


class Quiz(Base):
    __tablename__ = "quizzes"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    kb_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    blueprint_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    created_at: Mapped[datetime] = _created_at()


ERROR_IMPORT_QUIZ_KIND = "error_import"


class Question(Base):
    __tablename__ = "questions"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    # 正式智能练习题仍属于 Quiz；题目资料中的题通过 ResourceQuestion 关联，
    # 因而不再需要为每道导入题伪造一个隐藏 Quiz。
    quiz_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("quizzes.id", ondelete="SET NULL"), nullable=True, index=True
    )
    type: Mapped[str] = mapped_column(String(16), nullable=False)  # single/multi/blank/short
    stem: Mapped[str] = mapped_column(Text, nullable=False)
    options_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    explanation: Mapped[str] = mapped_column(Text, nullable=False, default="")
    kc_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    source_chunk_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # generated/manual/image/document; source_meta_json 保留导入文件和原始草稿追溯信息。
    source_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="generated", server_default="generated"
    )
    source_meta_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    difficulty: Mapped[str] = mapped_column(String(8), nullable=False, default="mid")


class AssessmentSubmission(Base):
    """Durable request identity and recoverable grading, owned by one learner."""

    __tablename__ = "assessment_submissions"
    __table_args__ = (
        UniqueConstraint("user_id", "kind", "idempotency_key", name="uq_assessment_submission_key"),
        CheckConstraint(
            "(kind = 'quiz' AND quiz_id IS NOT NULL AND error_item_id IS NULL) OR "
            "(kind = 'review' AND error_item_id IS NOT NULL AND quiz_id IS NULL)",
            name="ck_assessment_submission_source",
        ),
        CheckConstraint("grading_attempts BETWEEN 1 AND 3", name="ck_assessment_grading_attempts"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    quiz_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("quizzes.id", ondelete="CASCADE"), index=True
    )
    error_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("error_items.id", ondelete="CASCADE"), index=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    request_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    result_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    grading_context: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    grading_claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    grading_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    grading_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    submitted_at: Mapped[datetime] = _created_at()
    created_at: Mapped[datetime] = _created_at()


class Attempt(Base):
    __tablename__ = "attempts"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    question_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("questions.id", ondelete="CASCADE")
    )
    response: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_correct: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    llm_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    scored_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    at: Mapped[datetime] = _created_at()


class ErrorItem(Base):
    __tablename__ = "error_items"
    __table_args__ = (
        UniqueConstraint(
            "source_attempt_id", name="uq_error_items_source_attempt_id"
        ),
        CheckConstraint(
            "confidence_at_error IS NULL OR confidence_at_error BETWEEN 1 AND 5",
            name="ck_error_items_confidence_at_error",
        ),
        CheckConstraint(
            "confidence_probability_at_error IS NULL OR "
            "confidence_probability_at_error BETWEEN 0 AND 1",
            name="ck_error_items_confidence_probability_at_error",
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    question_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("questions.id", ondelete="CASCADE")
    )
    kc_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # 错因五分类: concept_confusion/formula_error/calc_slip/misread/knowledge_gap
    cause: Mapped[str] = mapped_column(String(32), nullable=False, default="knowledge_gap")
    # 状态机: new→reviewing→mastered→archived
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="new")
    variant_of: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # 待核验题不进入复习、变式或掌握度链路，避免模型猜测答案污染学习画像。
    verification_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="verified", server_default="verified"
    )
    source_import_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    resource_question_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    assessment_answer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    # B2: only quiz-created errors with a real Attempt may populate these
    # immutable source/confidence snapshots.  Assessment/import/manual paths
    # intentionally leave them NULL because their confidence scale is not
    # comparable to the quiz's five-point prediction scale.
    source_attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attempts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    confidence_at_error: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    confidence_probability_at_error: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence_scale_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 导入时用户在原题上写下的答案；它不是平台作答证据，不进入 Attempt/学情统计。
    original_response: Mapped[str | None] = mapped_column(Text, nullable=True)
    fsrs_card_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class FsrsReviewEvent(Base):
    """Immutable replay input/output for one verified ErrorItem review.

    ``error_item_id`` is the business card identity.  The serialized py-fsrs
    card keeps a deterministic integer derived from that UUID for library
    compatibility, while ``review_log_json`` preserves the library's exact
    ReviewLog instead of reconstructing it from mutable current state.
    """

    __tablename__ = "fsrs_review_events"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_fsrs_review_events_user_idempotency"),
        CheckConstraint("rating BETWEEN 1 AND 4", name="ck_fsrs_review_events_rating"),
        CheckConstraint(
            "review_duration_ms IS NULL OR review_duration_ms >= 0",
            name="ck_fsrs_review_events_duration",
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    error_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("error_items.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    correct: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    review_duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    card_before_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    card_after_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    review_log_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    params_version: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = _created_at()


# Keep the acronym-spelled import available to integrations while the class
# follows the repository's existing CamelCase naming convention.
FSRSReviewEvent = FsrsReviewEvent


class PlanConcept(Base):
    """计划里的临时概念（0034）—— **不是知识点**。

    计划任务的 kc_names 里匹配不到正式 KC 的那些自然语言概念落在这里：可以用于
    计划展示与将来的归并候选，但绝不进入掌握度 / BKT / 证据 / 推荐 / 报告路径。
    可空 ``kc_id`` 只保存资料到位后的映射，不把这张计划审计表变成掌握度来源。

    ``kc_id`` 只记录资料归并/用户确认后的真实锚点；它不改变本表的临时概念边界，
    也不会让该行进入掌握度、BKT、证据或推荐路径。状态仍保留 ``promoted`` 作为
    展示审计，但只有存在 ``kc_id`` 时才代表一个可追溯的正式 KC 归并。
    """

    __tablename__ = "plan_concepts"
    __table_args__ = (
        UniqueConstraint("plan_id", "normalized_name", name="uq_plan_concepts_plan_name"),
        CheckConstraint(
            "status IN ('provisional', 'promoted', 'dismissed')",
            name="ck_plan_concepts_status",
        ),
        CheckConstraint("ordinal >= 0", name="ck_plan_concepts_ordinal"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("plans.id", ondelete="CASCADE"), nullable=False
    )
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: 计划里首次出现的顺序（created_at 在批量插入时相同，排不出教学顺序）
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="provisional", server_default="provisional"
    )
    # 事后资料归并的持久锚点；nullable 保留无资料/未匹配的临时概念。
    # 该列由后续增量迁移加入，不能把临时概念强制写成正式 KC。
    kc_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_components.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = _created_at()


class KcExplanation(Base):
    """按知识点的结构化讲解 (0033)，绑定学生本人资料里的真实 chunk。

    唯一键含 ``band``：讲法随"会不会"变（掌握档来自 mastery_band / evidence_state），
    所以同一个 KC 在不同档位下是不同的讲解。缓存失效由 ``generator_version``
    （教学契约变更）与 ``context_hash``（资料/上下文变更）共同决定；读接口据此如实
    标记 stale，不静默把旧内容当新内容。

    生成失败不写行：保留已有内容，由接口报错让界面显示"暂不可用"——
    一次失败不允许清空学生正在读的讲解。
    """

    __tablename__ = "kc_explanations"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "kb_id", "kc_id", "band", name="uq_kc_explanations_scope"
        ),
        CheckConstraint(
            "band IN ('unobserved', 'weak', 'reinforce', 'near', 'mastered')",
            name="ck_kc_explanations_band",
        ),
        CheckConstraint(
            "jsonb_typeof(blocks_json) = 'array' AND jsonb_array_length(blocks_json) > 0",
            name="ck_kc_explanations_blocks_non_empty",
        ),
        CheckConstraint(
            "jsonb_typeof(source_refs_json) = 'array'",
            name="ck_kc_explanations_source_refs_array",
        ),
        Index("ix_kc_explanations_kb_kc", "kb_id", "kc_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    kb_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False
    )
    kc_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_components.id", ondelete="CASCADE"),
        nullable=False,
    )
    band: Mapped[str] = mapped_column(String(16), nullable=False)
    generator_version: Mapped[str] = mapped_column(String(64), nullable=False)
    context_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    blocks_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    source_refs_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _created_at()


class FsrsParams(Base):
    """Versioned, user-scoped FSRS-6 parameter artifact.

    Fit artifacts are immutable after creation in application code.  Status
    transitions (shadow -> active -> retired) are performed by the offline
    activation service inside one transaction with card replay; the default
    API flag keeps this table observation-only until explicitly enabled.
    """

    __tablename__ = "fsrs_params"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "params_version", name="uq_fsrs_params_user_version"
        ),
        CheckConstraint(
            "algorithm = 'fsrs-6'", name="ck_fsrs_params_algorithm"
        ),
        CheckConstraint(
            "jsonb_typeof(params_json) = 'array' AND jsonb_array_length(params_json) = 21",
            name="ck_fsrs_params_count",
        ),
        CheckConstraint(
            "status IN ('shadow', 'active', 'retired', 'rejected')",
            name="ck_fsrs_params_status",
        ),
        CheckConstraint(
            "training_review_count >= 0 AND valid_cross_day_review_count >= 0",
            name="ck_fsrs_params_counts",
        ),
        Index("ix_fsrs_params_user_status", "user_id", "status"),
        Index(
            "uq_fsrs_params_active_user",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    algorithm: Mapped[str] = mapped_column(String(16), nullable=False, default="fsrs-6")
    params_version: Mapped[str] = mapped_column(String(64), nullable=False)
    params_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    training_review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    valid_cross_day_review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    data_cutoff: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    optimizer_version: Mapped[str] = mapped_column(
        String(64), nullable=False, default="fsrs-6-fit-skeleton-v1"
    )
    fit_metrics_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="shadow")
    created_at: Mapped[datetime] = _created_at()
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# Keep both spellings available to offline jobs and integrations.
FSRSParams = FsrsParams


class ErrorImport(Base):
    """错题上传/手动录入的可恢复草稿；确认后才进入正式题目与错题表。"""

    __tablename__ = "error_imports"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    source_type: Mapped[str] = mapped_column(String(16), nullable=False)
    filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    storage_key: Mapped[str | None] = mapped_column(String(768), nullable=True)
    draft_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    recognition_warning: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmed_error_item_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    resource_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("learning_resources.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class LearningResource(Base):
    """统一的学习资料元数据。

    题目资料只保留结构化题目和原始文件，不自动进入 KnowledgeBase/RAG；参考资料
    仍沿用现有 Document/Chunk 链路，``linked_kb_id`` 只表达用户显式建立的关联。
    """

    __tablename__ = "learning_resources"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    owner_type: Mapped[str] = mapped_column(String(16), nullable=False, default="personal")
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    resource_type: Mapped[str] = mapped_column(String(24), nullable=False, default="other")
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    subject: Mapped[str] = mapped_column(String(64), nullable=False, default="general")
    grade: Mapped[str | None] = mapped_column(String(32), nullable=True)
    term: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    storage_key: Mapped[str | None] = mapped_column(String(768), nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="uploaded")
    retrieval_policy: Mapped[str] = mapped_column(
        String(16), nullable=False, default="questions_only"
    )
    linked_kb_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_bases.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ResourceQuestion(Base):
    """题目资料中的一题及其在原文件中的定位。"""

    __tablename__ = "resource_questions"
    __table_args__ = (
        UniqueConstraint("resource_id", "question_id", name="uq_resource_questions_resource_question"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    resource_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("learning_resources.id", ondelete="CASCADE"), index=True
    )
    question_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("questions.id", ondelete="CASCADE"), index=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    question_no: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    section_path: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    page_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_region_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    points: Mapped[float | None] = mapped_column(Float, nullable=True)
    extraction_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Additive Wave 3 contract.  ``extraction_confidence`` remains for old
    # clients and historical rows; this object is the eligibility authority.
    field_confidence_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    verification_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class TutorProblemDraft(Base):
    """User-reviewed tutor problem snapshot linked to an existing resource.

    Source bytes remain in object storage through ``LearningResource``.  This
    row intentionally contains only safe identifiers, selected page numbers,
    editable text, and the immutable snapshot used by the tutor graph.
    """

    __tablename__ = "tutor_problem_drafts"
    __table_args__ = (
        UniqueConstraint("user_id", "thread_local_id", name="uq_tutor_drafts_user_thread"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    resource_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("learning_resources.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    selected_question_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="uploaded", server_default="uploaded"
    )
    selected_pages_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    recognized_questions_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    draft_stem: Mapped[str] = mapped_column(Text, nullable=False, default="")
    draft_options_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    known_conditions: Mapped[str] = mapped_column(Text, nullable=False, default="")
    current_thought: Mapped[str] = mapped_column(Text, nullable=False, default="")
    confirmed_stem: Mapped[str] = mapped_column(Text, nullable=False, default="")
    confirmed_options_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    confirmed_problem_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    confirmed_page_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    thread_local_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    warnings_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    recognition_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AssessmentAttempt(Base):
    """一次真实考试、作业或练习记录；同一资源可以有多次 attempt。"""

    __tablename__ = "assessment_attempts"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    resource_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("learning_resources.id", ondelete="SET NULL"), index=True
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    attempt_type: Mapped[str] = mapped_column(String(24), nullable=False, default="practice")
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    taken_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    grader_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    metadata_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AssessmentAnswer(Base):
    """一次真实 attempt 对一道题的作答和评分。"""

    __tablename__ = "assessment_answers"
    __table_args__ = (
        UniqueConstraint(
            "attempt_id",
            "resource_question_id",
            name="uq_assessment_answers_attempt_question",
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    attempt_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assessment_attempts.id", ondelete="CASCADE"), index=True
    )
    resource_question_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("resource_questions.id", ondelete="CASCADE"), index=True
    )
    response: Mapped[str] = mapped_column(Text, nullable=False, default="")
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_correct: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    grading_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    teacher_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class LearningEvent(Base):
    """Unified, immutable learning evidence for quiz/review/assessment flows.

    The KC list and difficulty are snapshots taken at evidence creation time;
    later edits to a question cannot change the historical event.  No event is
    written for pending or unverified assessment/resource records.
    """

    __tablename__ = "learning_events"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "source_type",
            "source_id",
            "idempotency_key",
            name="uq_learning_events_source_idempotency",
        ),
        CheckConstraint(
            "source_type IN ('quiz_attempt', 'review', 'assessment')",
            name="ck_learning_events_source_type",
        ),
        CheckConstraint(
            "score IS NULL OR (score >= 0 AND score <= 1)",
            name="ck_learning_events_score",
        ),
        CheckConstraint(
            "rating IS NULL OR rating BETWEEN 1 AND 4",
            name="ck_learning_events_rating",
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_type: Mapped[str] = mapped_column(String(24), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    question_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("questions.id", ondelete="CASCADE"), nullable=True, index=True
    )
    item_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    kc_ids_json: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    correct: Mapped[bool] = mapped_column(Boolean, nullable=False)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    rating: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    difficulty_label: Mapped[str | None] = mapped_column(String(16), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = _created_at()


class Plan(Base):
    __tablename__ = "plans"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'completed', 'archived')",
            name="ck_plans_status",
        ),
        CheckConstraint(
            "plan_mode IN ('course_bound', 'goal_only')",
            name="ck_plans_mode",
        ),
        CheckConstraint(
            "grounding_status IN ('kb_grounded', 'web_assisted', 'unreferenced')",
            name="ck_plans_grounding_status",
        ),
        Index(
            "uq_plans_one_active_per_user",
            "tenant_id",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    budget_hours: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    kb_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_bases.id", name="fk_plans_kb_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Persisted provenance: kb_id may later become NULL after a course is
    # deleted, so it cannot by itself tell whether the plan began grounded.
    plan_mode: Mapped[str] = mapped_column(
        String(16), nullable=False
    )
    grounding_status: Mapped[str] = mapped_column(
        String(20), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    structure_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = _created_at()


class PlanPublicationHead(Base):
    """Latest durable confirmation, separate from publication completion order."""

    __tablename__ = "plan_publication_heads"
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    updated_at: Mapped[datetime] = _created_at()


class PlanPublicationIntent(Base):
    """Transactional outbox containing only a user-confirmed business artifact."""

    __tablename__ = "plan_publication_intents"
    __table_args__ = (
        CheckConstraint("status IN ('pending','published','superseded','rejected','needs_confirmation')",
                        name="ck_plan_publication_status"),
        Index("ix_plan_publication_due", "status", "next_attempt_at", "lease_until"),
        Index("uq_plan_publication_generation", "user_id", "generation", unique=True,
              postgresql_where=text("generation > 0")),
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    thread_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    state_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_code: Mapped[str | None] = mapped_column(String(96), nullable=True)
    confirmed_at: Mapped[datetime] = _created_at()
    next_attempt_at: Mapped[datetime] = _created_at()
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)


class PlanResource(Base):
    """A resource snapshot used by a plan.

    Retrieval results are transient, so task objects store this row's id rather
    than a position in the retrieval result list.  The textual title survives
    deletion of the source KB/document; nullable foreign keys intentionally
    make the old plan readable after that deletion.
    """

    __tablename__ = "plan_resources"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("plans.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_type: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    kb_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="SET NULL"), nullable=True, index=True
    )
    doc_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id", ondelete="SET NULL"), nullable=True, index=True
    )
    chunk_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chunks.id", ondelete="SET NULL"), nullable=True, index=True
    )
    url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    created_at: Mapped[datetime] = _created_at()


class PlanAdjustment(Base):
    __tablename__ = "plan_adjustments"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("plans.id", ondelete="CASCADE"), index=True
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    diff_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    at: Mapped[datetime] = _created_at()


class ChatSession(Base):
    __tablename__ = "chat_sessions"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="新对话")
    # 会话类型（UI 重构阶段 6 方案 A）：chat=普通对话（默认），tutor=苏格拉底辅导。
    # 辅导会话按 thread_local_id 落行（id=thread_local_id，与 checkpoint 同键）。
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="chat", default="chat"
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    meta_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()


class ChatAttachment(Base):
    """User-owned file attached to a chat message.

    Original bytes live in object storage under the user's tenant prefix. Parsed
    document text is retained here so later turns can retrieve relevant excerpts
    without rebuilding a permanent knowledge base.
    """

    __tablename__ = "chat_attachments"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("chat_sessions.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("chat_messages.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(768), nullable=False)
    extracted_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()


class UsageLog(Base):
    __tablename__ = "usage_log"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    request_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # 0003: FK(users.id) ON DELETE SET NULL — 注销后成本行留档但断开用户关联 (可空)
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True, nullable=True)
    feature: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_cny: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="live")
    usage_status: Mapped[str] = mapped_column(String(16), nullable=False, default="legacy", server_default="legacy")
    provider_attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Explicit audit split: user-owned provider cost is never a platform
    # wallet charge; platform fallback/vision remain platform-billed.
    credential_source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="platform", server_default="platform"
    )
    provider: Mapped[str] = mapped_column(
        String(32), nullable=False, default="platform", server_default="platform"
    )
    platform_billed_cost_cny: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default="0"
    )
    at: Mapped[datetime] = _created_at()


class LearnerInsight(Base):
    """历史学习观察，不是掌握度证据。本人可纠正、停用、导出或删除。

    对话记忆记录学生原话和来源消息；辅导小结是模型观察，保留会话归因。
    单条 ≤600 字；20 用户纠正、60 当前自动观察、17 历史、3 偏好建议。
    自动观察 90 天到期；当前有效性由持久化 head 决定，删除不回退历史。
    KC 归因不明确时保留空外键，不新建 KC。偏好信号只供本人确认。
    0005 使用 ORM 子集建表，0041 增列迁移需同时兼容从零重放。
    user_id FK CASCADE 支持注销；普通读取受本人租户 FORCE RLS 保护。
    """

    __tablename__ = "learner_insights"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # KC 删除时置空保留学生原话 (记忆属于用户, 不随知识库结构陪葬)
    kc_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_components.id", ondelete="SET NULL"),
        nullable=True,
    )
    source: Mapped[str] = mapped_column(String(24), nullable=False)
    # 0031: 'preference_signal' (17 字符) 需要超过 0005 原始 16 的列宽
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    session_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # 软抑制 (0031): True = 注入侧过滤, 原文保留; 与物理删除互补
    suppressed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = _created_at()
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    user_corrected: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    embedding_key: Mapped[str | None] = mapped_column(String(64), deferred=True, info={"export": False})
    embedding: Mapped[list[float] | None] = mapped_column(ARRAY(REAL), deferred=True, info={"export": False})
    kb_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    scope_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    event_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    embedding_status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    embedding_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    embedding_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    embedding_lease: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    embedding_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _created_at()


class LearnerMemoryHead(Base):
    """A null current pointer is an invalidation boundary, never a fallback."""

    __tablename__ = "learner_memory_heads"
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    scope_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    current_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("learner_insights.id", ondelete="SET NULL"), nullable=True)
    observation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("learner_insights.id", ondelete="SET NULL"), nullable=True)
    observed_at: Mapped[datetime] = _created_at()
    event_key: Mapped[str] = mapped_column(String(255), default="", server_default="")


class LearnerMemoryEvent(Base):
    """Accepted source event receipt; contains no erased memory plaintext."""

    __tablename__ = "learner_memory_events"
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    event_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    observed_at: Mapped[datetime] = _created_at()


class LearnerMemoryBoundary(Base):
    """User/course/concept extraction cutoff; future source events remain legal."""

    __tablename__ = "learner_memory_boundaries"
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    scope_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    extraction_after: Mapped[datetime] = _created_at()


class LearnerMemoryCursor(Base):
    """Durable source range and leased extraction progress per owned session."""

    __tablename__ = "learner_memory_cursors"
    session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("chat_sessions.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    target_at: Mapped[datetime] = _created_at()
    target_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    processed_offset: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    lease: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LearnerMemoryPolicy(Base):
    """Extraction revision; legacy fingerprint storage remains empty after 0044."""

    __tablename__ = "learner_memory_policies"
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    extraction_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    blocked_fingerprints: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    updated_at: Mapped[datetime] = _created_at()


class AnswerRating(Base):
    """回答级 👍/👎 遥测 (0031 M2/M3): ChatGPT "回复优秀/不佳" 的对应物。

    - 与 0004 feedback (工单) 分离: 这是画像信号, 不进客服队列;
    - (user_id, message_id) 部分唯一索引保证一条消息一条评价, 改主意走 UPDATE;
    - fingerprint: 回答生成时的画像快照。仅有服务端风格来源的评分参与偏好统计;
    - M3 统计 (preference_signals.maybe_update_preference_signal) 只读本表,
      产出 preference_signal 洞察待用户确认, 绝不直接改偏好/掌握度;
    - PIPL: user_id FK CASCADE; RLS 同全库 tenant_isolation。
    """

    __tablename__ = "answer_ratings"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    rating: Mapped[str] = mapped_column(String(8), nullable=False)
    # bad 档的快捷原因: too_long|too_short|confusing|off_topic
    reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    fingerprint: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()


class MetacognitionPrediction(Base):
    """Pre-answer confidence attached to a real attempt.

    Prediction data is an observation channel only and never updates mastery.
    """

    __tablename__ = "metacognition_predictions"
    __table_args__ = (
        UniqueConstraint(
            "attempt_id",
            "question_id",
            name="uq_metacognition_prediction_attempt_question",
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    attempt_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("attempts.id", ondelete="CASCADE"),
        nullable=False,
    )
    question_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("questions.id", ondelete="CASCADE"),
        nullable=False,
    )
    predicted_confidence: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    predicted_correct: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = _created_at()


class ExplainBack(Base):
    """User explanation feedback; deliberately separate from mastery evidence."""

    __tablename__ = "explain_backs"
    __table_args__ = (
        CheckConstraint(
            "jsonb_typeof(score_json) = 'object'",
            name="ck_explain_backs_score_json_object",
        ),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    kc_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("knowledge_components.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attempts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    question_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("questions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    prompt_span_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    student_text: Mapped[str] = mapped_column(Text, nullable=False)
    rubric_version: Mapped[str] = mapped_column(
        String(32), nullable=False, default="explain-back-rubric-v1", server_default="explain-back-rubric-v1"
    )
    # B6 quality dimensions are observation-only.  ``quality_shadow`` records
    # that numeric values must not be displayed until human agreement gates
    # are met; no BKT/FSRS writer consumes this JSON.
    score_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    quality_shadow: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    understanding_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    feedback: Mapped[str] = mapped_column(Text, nullable=False, default="")
    gap: Mapped[str] = mapped_column(Text, nullable=False, default="")
    retry_guidance: Mapped[str] = mapped_column(Text, nullable=False, default="")
    degraded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = _created_at()


class UserPreference(Base):
    """用户学习偏好 (P2-1/P2-3, G8): 注入 QA/quiz/tutor 画像段的确定性来源。

    - explanation_style: rigorous|colloquial|analogy (严谨/口语/类比优先) —
      **内容组织维度**, 不是任何感官类型分类 (该类说法已被证伪, 全仓禁用);
    - verbosity: concise|detailed; interests: list[str] ≤8 项/单项 ≤20 字 (应用层校验);
    - personalization_enabled (0031): 画像注入层总开关。关闭 = profile_summary
      返回空摘要、weak_point_kcs 返回空; 豁免清单见 profile_summary 模块注释
      (未成年判定/审核/掌握度永不受此开关影响)。
    - 一人一行 (user_id 即主键), FK CASCADE 随注销级联删; 导出纳入 worker/export.py。
    """

    __tablename__ = "user_preferences"
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    explanation_style: Mapped[str | None] = mapped_column(String(16), nullable=True)
    verbosity: Mapped[str | None] = mapped_column(String(16), nullable=True)
    interests: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    daily_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    goal: Mapped[str | None] = mapped_column(String(200), nullable=True)
    personalization_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class LearningReportSnapshot(Base):
    """学情报告最近快照（0007）。

    页面先读最近一次快照，确定性聚合与 AI 诊断在独立刷新请求中更新；因此模型慢、
    网关失败或用户切换页面都不会让整张报告白屏。scope_key="all" 表示全局，传
    kb_id 时直接使用 UUID 字符串。一名用户每个 scope 只保留最近一份，原始学习
    证据仍以 mastery/attempt/error 表为唯一真值。
    """

    __tablename__ = "learning_report_snapshots"
    __table_args__ = (
        UniqueConstraint("user_id", "scope_key", name="uq_learning_report_user_scope"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    scope_key: Mapped[str] = mapped_column(String(64), nullable=False)
    kb_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    payload_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    narrative: Mapped[str | None] = mapped_column(Text, nullable=True)
    narrative_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    data_signature: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version: Mapped[str] = mapped_column(
        String(16), nullable=False, default="v1", server_default="v1"
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class PendingCleanup(Base):
    """删除 outbox (0003, P1-5): 业务删除与清理任务同事务提交, 消灭"PG 已删、
    ARQ 没入队"的永久孤儿。worker cron (process_pending_cleanup) 每分钟消费。

    kind: doc (删文档) | kb (删库) | tenant (注销)。payload 按 kind 携带
    tenant_id/kb_id/doc_id/filename/session_ids。无 RLS: 内部运维表, API 只在
    删除事务内写入, worker 通过短租约领取。done 保留为旧数据/旧查询的兼容事实；
    新 worker 以每次 claim 独有的 locked_by token、completed_at、locked_at 和 next_attempt_at
    记录可恢复执行状态。
    """

    __tablename__ = "pending_cleanup"
    id: Mapped[uuid.UUID] = _uuid_pk()
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    done: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false", index=True
    )
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    last_error_text: Mapped[str | None] = mapped_column(String(512), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    locked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    progress_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class EvalRun(Base):
    __tablename__ = "eval_runs"
    id: Mapped[uuid.UUID] = _uuid_pk()
    config_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    metrics_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    corpus_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    golden_set_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    at: Mapped[datetime] = _created_at()


# ---------- 预付额度计费 (0006) ----------
# 四表由 0006 迁移 create_all 建出 (新表可直接声明 FK, 同 0005 头注释口径);
# 不追加进 TENANT_TABLES (0001 策略循环已冻结), RLS 由 0006 单独建:
# 读 = 本人 (app.tenant_id GUC); 写 = 仅服务层 (app.billing_service GUC,
# WalletService 在事务内 set_config 标记, 见 wallet.py)。金额一律 NUMERIC(12,4)
# + Python Decimal, 禁 float 参与账目运算。


class WalletAccount(Base):
    """预付钱包 (一人一行, user_id 即主键): balance = CNY 计价的剩余额度。

    - 允许透支为负: 进行中的调用不打断 (扣费在 usage_log 同事务落账),
      余额 <=0 由下一次请求的网关入口 precheck 拦截 (402 INSUFFICIENT_CREDITS);
    - 注销: FK CASCADE 随 users 行删除 (FK 级联内部操作不受 RLS 约束)。
    """

    __tablename__ = "wallet_accounts"
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    balance: Mapped[Decimal] = mapped_column(
        Numeric(12, 4), nullable=False, default=Decimal("0"), server_default="0"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class WalletLedger(Base):
    """钱包流水 (append-only: RLS 无 UPDATE/DELETE 策略 + 0006 REVOKE 双保险)。

    - kind 白名单 CHECK: signup_grant/consume/recharge/refund/admin_adjust;
    - ref: consume=request_id / recharge=order_id (幂等凭证);
    - 幂等唯一部分索引 (0006/0015): (user_id) WHERE kind='signup_grant' 注册赠送只发一次;
      (user_id, ref) WHERE kind='consume' 同 request_id 重试不双扣；WHERE kind='admin_adjust'
      的 (user_id, ref) 保证管理员业务凭证并发重试不重复入账;
    - 读路径索引 (user_id, created_at DESC): 本人最近 N 条 (同 0005 惯例)。
    """

    __tablename__ = "wallet_ledger"
    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    delta: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    balance_after: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = _created_at()


class PaymentOrder(Base):
    """充值订单: status 状态机 pending→paid|failed|expired (CHECK 白名单, 0006)。

    幂等: mock-pay/回调入账前必须 SELECT ... FOR UPDATE 且 status='pending' 才能
    过渡到 paid 并调 recharge_apply — 重复确认返回 409, 不双入账。
    """

    __tablename__ = "payment_orders"
    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    amount_cny: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    credits: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    provider: Mapped[str] = mapped_column(
        String(24), nullable=False, default="mock", server_default="mock"
    )
    provider_txn_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# (password_reset_tokens 的 ORM 定义在上方 RefreshToken 之后 — 认证线先落盘,
#  计费线 0006 引用同一定义建表; 此处不再重复定义, 见该类 docstring 协调注释。)


class HarnessSession(Base):
    """Durable host state; model keys and inline attachment data are excluded."""
    __tablename__ = "harness_sessions"
    __table_args__ = (
        CheckConstraint("kind IN ('qa', 'quiz', 'plan', 'tutor', 'chat', 'researcher', 'planner', 'reviewer')", name="ck_harness_kind"),
        CheckConstraint("status IN ('idle','running','awaiting_confirmation','completed','failed','cancelled')", name="ck_harness_status"),
    )
    thread_id: Mapped[str] = mapped_column(Text, primary_key=True)
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    parent_thread_id: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    agent_name: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    state: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'idle'"))
    native_session_id: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    native_archive: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    pending: Mapped[dict | None] = mapped_column(JSONB)
    context_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    memory_dependencies: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    dependency_tracking: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="false")
    context_invalidated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)


class HarnessContextAudit(Base):
    """Metadata-only revocation receipt; no memory text or archived transcripts."""

    __tablename__ = "harness_context_audits"
    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    memory_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = _created_at()


class TutorTurnReceipt(Base):
    __tablename__ = "tutor_turn_receipts"
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    turn_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = _tenant_col()
    thread_local_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
