"""AI 租户库 ORM 模型（自有密钥、场景覆盖路由、会话、消息、运行、写入确认凭证、模型调用计量）。"""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.ai_enums import (
    AiConfirmationDecision,
    AiConfirmationOutcome,
    AiConfirmationState,
    AiConversationPurgeReason,
    AiKeySource,
    AiModelCallAttempt,
    AiModelCallOutcome,
    AiProviderCode,
    AiRunStatus,
    AiRunType,
    AiScene,
)
from app.db.tenant.base import TenantBase


def _enum_values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]


class AiTenantKey(TenantBase):
    """租户自有 AI 供应商密钥（严禁绑定 dev_local；密文以租户 AAD 加密，仅返末四位）。"""

    __tablename__ = "ai_tenant_keys"
    __table_args__ = (
        CheckConstraint("provider_code <> 'dev_local'", name="forbid_dev_local"),
        CheckConstraint("char_length(key_last4) = 4", name="key_last4_len"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    provider_code: Mapped[AiProviderCode] = mapped_column(
        Enum(AiProviderCode, name="ai_provider_code", values_callable=_enum_values),
        primary_key=True,
    )
    api_key_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    key_last4: Mapped[str] = mapped_column(String(4), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    updated_by_employee_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AiTenantSceneRoute(TenantBase):
    """租户场景路由覆盖（无行即跟随平台默认路由；模型编号跨库引用平台模型表由服务层校验）。"""

    __tablename__ = "ai_tenant_scene_routes"
    __table_args__ = (
        CheckConstraint("backup_model_id IS NULL OR primary_model_id <> backup_model_id", name="primary_ne_backup"),
        CheckConstraint("btrim(prompt_version) <> ''", name="prompt_version_not_blank"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    scene: Mapped[AiScene] = mapped_column(
        Enum(AiScene, name="ai_scene", values_callable=_enum_values),
        primary_key=True,
    )
    key_source: Mapped[AiKeySource] = mapped_column(
        Enum(AiKeySource, name="ai_key_source", values_callable=_enum_values),
        nullable=False,
    )
    primary_model_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    backup_model_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    prompt_version: Mapped[str] = mapped_column(String(20), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    updated_by_employee_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AiConversation(TenantBase):
    """AI 助手个人会话元数据（仅本人可见；正文清除后保留 ADR 0014 §5.3 元数据）。"""

    __tablename__ = "ai_conversations"
    __table_args__ = (
        CheckConstraint("(active_run_id IS NULL) = (active_run_lease_until IS NULL)", name="active_lease_pair"),
        CheckConstraint("(body_purged_at IS NULL) = (purge_reason IS NULL)", name="purge_pair"),
        CheckConstraint(
            "(scene::text = 'assistant_chat' AND canvas_id IS NULL) OR scene::text = 'analysis_chat'",
            name="chat_scene",
        ),
        Index("ix_ai_conversations_owner_scene", "account_id", "employee_id", "scene", "canvas_id", "last_message_at"),
        Index("ix_ai_conversations_purge_last", "body_purged_at", "last_message_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    scene: Mapped[AiScene] = mapped_column(Enum(AiScene, name="ai_scene", values_callable=_enum_values))
    canvas_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    title: Mapped[str | None] = mapped_column(String(60), nullable=True)
    active_run_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    active_run_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_message_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    body_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purge_reason: Mapped[AiConversationPurgeReason | None] = mapped_column(
        Enum(AiConversationPurgeReason, name="ai_conversation_purge_reason", values_callable=_enum_values),
        nullable=True,
    )


class AiMessage(TenantBase):
    """AI 会话消息正文（model_messages 为唯一历史依据；删除/留存到期时物理删除）。"""

    __tablename__ = "ai_messages"
    __table_args__ = (
        UniqueConstraint("conversation_id", "seq", name="uq_ai_messages_conversation_seq"),
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint("role IN ('user', 'assistant', 'system', 'tool')", name="role_valid"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    conversation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    ui_message: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    model_messages: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AiRun(TenantBase):
    """AI 单次运行记录（同一会话至多一个 paused / resuming 运行）。"""

    __tablename__ = "ai_runs"
    __table_args__ = (
        CheckConstraint("elapsed_ms >= 0", name="elapsed_ms_non_negative"),
        Index(
            "uq_ai_runs_conversation_paused_or_resuming",
            "conversation_id",
            unique=True,
            postgresql_where=text("conversation_id IS NOT NULL AND status IN ('paused', 'resuming')"),
        ),
        Index("ix_ai_runs_conversation_started", "conversation_id", "started_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    conversation_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_conversations.id", ondelete="RESTRICT"),
        nullable=True,
    )
    scene: Mapped[AiScene] = mapped_column(
        Enum(AiScene, name="ai_scene", values_callable=_enum_values),
        nullable=False,
    )
    run_type: Mapped[AiRunType] = mapped_column(
        Enum(AiRunType, name="ai_run_type", values_callable=_enum_values),
        nullable=False,
    )
    parent_run_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_runs.id", ondelete="RESTRICT"),
        nullable=True,
    )
    status: Mapped[AiRunStatus] = mapped_column(
        Enum(AiRunStatus, name="ai_run_status", values_callable=_enum_values),
        nullable=False,
        default=AiRunStatus.RUNNING,
        server_default=text("'running'"),
    )
    usage_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    elapsed_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    finish_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AnalysisProposal(TenantBase):
    __tablename__ = "analysis_proposals"
    __table_args__ = (UniqueConstraint("conversation_id", "turn_id"),)
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("ai_runs.id"), unique=True)
    conversation_id: Mapped[UUID] = mapped_column(ForeignKey("ai_conversations.id"))
    turn_id: Mapped[UUID]
    account_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    session_id: Mapped[UUID]
    session_version: Mapped[int]
    policy_version: Mapped[int]
    canvas_id: Mapped[UUID | None]
    base_version: Mapped[int | None]
    base_digest: Mapped[str] = mapped_column(String(64))
    candidate_digest: Mapped[str] = mapped_column(String(64))
    operations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    # 独立于会话正文与操作清理，防止换节点、另存或删历史后伪装为手写。
    code_fingerprint: Mapped[str | None] = mapped_column(String(64), index=True)
    # 独立于 AiRun.usage_snapshot 的提案上下文元数据（版本/来源/模型档位/字段绑定，BL-039）。
    analysis_metadata: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    state: Mapped[str] = mapped_column(String(20))
    decision_id: Mapped[UUID | None]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    saved_canvas_id: Mapped[UUID | None]
    saved_version: Mapped[int | None]


class AnalysisPlanConfirmation(TenantBase):
    """Q18 复杂分析任务前置待确认方案凭证（独立于 ADR 0008 ai_confirmations，绝不替代写入确认/签章/正式保存）。"""

    __tablename__ = "analysis_plan_confirmations"
    __table_args__ = (
        UniqueConstraint("conversation_id", "turn_id", name="uq_analysis_plan_confirmations_conv_turn"),
        CheckConstraint(
            "state IN ('pending', 'confirmed', 'cancelled', 'expired', 'superseded')",
            name="state_valid",
        ),
        CheckConstraint("session_version >= 1", name="session_version_positive"),
        CheckConstraint("base_digest ~ '^[0-9a-f]{64}$'", name="base_digest_sha256"),
        CheckConstraint("catalog_digest ~ '^[0-9a-f]{64}$'", name="catalog_digest_sha256"),
        Index("ix_analysis_plan_confirmations_conv_state", "conversation_id", "state"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_runs.id", ondelete="RESTRICT"),
        unique=True,
        nullable=False,
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_conversations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    turn_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    session_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    session_version: Mapped[int] = mapped_column(Integer, nullable=False)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    canvas_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    base_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    base_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    catalog_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    source_versions: Mapped[dict[str, int]] = mapped_column(JSONB, nullable=False, default=dict)
    intent: Mapped[str] = mapped_column(String(32), nullable=False)
    outline_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    spec_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default=text("'pending'"))
    confirmed_run_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_runs.id", ondelete="RESTRICT"),
        nullable=True,
    )
    proposal_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("analysis_proposals.id", ondelete="RESTRICT"),
        nullable=True,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisConversationContext(TenantBase):
    """Q2-07 (#382) 分析会话级结构化多轮上下文（严禁原始行、PII 与旧汇总数值；删除/留存清理同步物理清除）。"""

    __tablename__ = "analysis_conversation_contexts"
    __table_args__ = (
        CheckConstraint("turn_count >= 0", name="turn_count_non_negative"),
        Index("ix_analysis_conv_contexts_owner_canvas", "account_id", "employee_id", "canvas_id"),
    )

    conversation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_conversations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    canvas_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    base_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    base_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    catalog_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_versions: Mapped[dict[str, int]] = mapped_column(JSONB, nullable=False, default=dict)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    context_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    last_run_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_runs.id", ondelete="RESTRICT"),
        nullable=True,
    )
    last_plan_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    last_proposal_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    turn_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AiConfirmation(TenantBase):
    """ADR 0008 一次性写入确认凭证（决定仅可从 pending 写一次，状态单向前进）。"""

    __tablename__ = "ai_confirmations"
    __table_args__ = (
        UniqueConstraint("paused_run_id", "tool_call_id", name="uq_ai_confirmations_run_tool_call"),
        CheckConstraint("btrim(tool_call_id) <> ''", name="tool_call_id_not_blank"),
        CheckConstraint("btrim(tool_name) <> ''", name="tool_name_not_blank"),
        CheckConstraint("session_version >= 1", name="session_version_positive"),
        CheckConstraint("args_hash ~ '^[0-9a-f]{64}$'", name="args_hash_sha256"),
        Index("ix_ai_confirmations_conversation_state", "conversation_id", "state"),
        Index("ix_ai_confirmations_paused_run", "paused_run_id"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    paused_run_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    conversation_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ai_conversations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    tool_call_id: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    session_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    session_version: Mapped[int] = mapped_column(Integer, nullable=False)
    normalized_args: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    args_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    target_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    card_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    decision: Mapped[AiConfirmationDecision] = mapped_column(
        Enum(AiConfirmationDecision, name="ai_confirmation_decision", values_callable=_enum_values),
        nullable=False,
        default=AiConfirmationDecision.PENDING,
        server_default=text("'pending'"),
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    void_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[AiConfirmationState] = mapped_column(
        Enum(AiConfirmationState, name="ai_confirmation_state", values_callable=_enum_values),
        nullable=False,
        default=AiConfirmationState.OPEN,
        server_default=text("'open'"),
    )
    outcome: Mapped[AiConfirmationOutcome | None] = mapped_column(
        Enum(AiConfirmationOutcome, name="ai_confirmation_outcome", values_callable=_enum_values),
        nullable=True,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AiModelCall(TenantBase):
    """AI 模型调用计量流水（ADR 0014 §5.3 审计元数据，按数据访问审计留存期清理）。"""

    __tablename__ = "ai_model_calls"
    __table_args__ = (
        CheckConstraint("input_tokens >= 0", name="input_tokens_non_negative"),
        CheckConstraint("output_tokens >= 0", name="output_tokens_non_negative"),
        CheckConstraint("cost_cny >= 0", name="cost_non_negative"),
        CheckConstraint("latency_ms >= 0", name="latency_non_negative"),
        Index("ix_ai_model_calls_created_at", "created_at"),
        Index("ix_ai_model_calls_run_id", "run_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    conversation_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    scene: Mapped[AiScene] = mapped_column(
        Enum(AiScene, name="ai_scene", values_callable=_enum_values),
        nullable=False,
    )
    provider_code: Mapped[AiProviderCode] = mapped_column(
        Enum(AiProviderCode, name="ai_provider_code", values_callable=_enum_values),
        nullable=False,
    )
    model_name: Mapped[str] = mapped_column(String(100), nullable=False)
    attempt: Mapped[AiModelCallAttempt] = mapped_column(
        Enum(AiModelCallAttempt, name="ai_model_call_attempt", values_callable=_enum_values),
        nullable=False,
    )
    key_source: Mapped[AiKeySource] = mapped_column(
        Enum(AiKeySource, name="ai_key_source", values_callable=_enum_values),
        nullable=False,
    )
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(14, 6),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    outcome: Mapped[AiModelCallOutcome] = mapped_column(
        Enum(AiModelCallOutcome, name="ai_model_call_outcome", values_callable=_enum_values),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AiTenantBudgetSetting(TenantBase):
    """租户单用户月度 AI 金额预算硬顶与主动预警阈值单例配置（BL-032D / Q54）。"""

    __tablename__ = "ai_tenant_budget_settings"
    __table_args__ = (
        CheckConstraint("singleton_key = 'default'", name="singleton_key"),
        CheckConstraint(
            "user_monthly_budget_cny IS NULL OR user_monthly_budget_cny > 0",
            name="user_budget_positive",
        ),
        CheckConstraint("budget_warn_percent >= 50 AND budget_warn_percent <= 99", name="warn_percent_range"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    singleton_key: Mapped[str] = mapped_column(String(16), primary_key=True, default="default")
    user_monthly_budget_cny: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    budget_warn_percent: Mapped[int] = mapped_column(Integer, nullable=False, default=80, server_default=text("80"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    updated_by_employee_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AiBudgetMonth(TenantBase):
    """租户内项目级与单用户月度（Asia/Shanghai）CNY 费用台账与原子预留/预警状态（BL-032D / Q54）。"""

    __tablename__ = "ai_budget_months"
    __table_args__ = (
        CheckConstraint("scope_type IN ('project', 'user')", name="scope_type"),
        CheckConstraint("EXTRACT(DAY FROM month) = 1", name="month_first_day"),
        CheckConstraint("reserved_cost_cny >= 0", name="reserved_non_negative"),
        CheckConstraint("used_cost_cny >= 0", name="used_non_negative"),
    )

    scope_type: Mapped[str] = mapped_column(String(16), primary_key=True)
    scope_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    month: Mapped[date] = mapped_column(Date, primary_key=True)
    reserved_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(14, 6),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    used_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(14, 6),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    warned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AiBudgetReservation(TenantBase):
    """项目级与单用户月度金额预算预留流水（单向前进 reserved -> settled / released / expired，
    expired 可接收迟到结算，支持 10 分钟僵死回收）。"""

    __tablename__ = "ai_budget_reservations"
    __table_args__ = (
        CheckConstraint("scope_type IN ('project', 'user')", name="scope_type"),
        CheckConstraint("EXTRACT(DAY FROM month) = 1", name="month_first_day"),
        CheckConstraint("estimated_cost_cny >= 0", name="estimated_non_negative"),
        CheckConstraint("actual_cost_cny IS NULL OR actual_cost_cny >= 0", name="actual_non_negative"),
        CheckConstraint("status IN ('reserved', 'settled', 'released', 'expired')", name="status_valid"),
        Index("ix_ai_budget_reservations_status_created", "status", "created_at"),
        Index("ix_ai_budget_reservations_run", "run_id"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    month: Mapped[date] = mapped_column(Date, nullable=False)
    account_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    estimated_cost_cny: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False)
    actual_cost_cny: Mapped[Decimal | None] = mapped_column(Numeric(14, 6), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="reserved", server_default=text("'reserved'")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


__all__ = [
    "AiBudgetMonth",
    "AiBudgetReservation",
    "AiConfirmation",
    "AiConversation",
    "AiMessage",
    "AiModelCall",
    "AiRun",
    "AiTenantBudgetSetting",
    "AiTenantKey",
    "AiTenantSceneRoute",
    "AnalysisPlanConfirmation",
    "AnalysisProposal",
]
