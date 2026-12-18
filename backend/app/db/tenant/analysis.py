from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.tenant.base import TenantBase


class AnalysisProjectStatus(StrEnum):
    """分析项目状态枚举。"""

    ACTIVE = "active"
    ARCHIVED = "archived"


class AnalysisProjectRole(StrEnum):
    """分析项目成员角色枚举。"""

    OWNER = "owner"
    EDITOR = "editor"
    ANALYST = "analyst"
    VIEWER = "viewer"


class DatasetScopeMigrationStatus(StrEnum):
    """存量外部表范围迁移状态枚举（ADR 0024 第七节）。"""

    NOT_APPLICABLE = "not_applicable"
    MIGRATED_EQUIVALENT = "migrated_equivalent"
    PENDING_MANUAL_REVIEW = "pending_manual_review"


class DatasetPolicyEffect(StrEnum):
    """分析数据集五级策略效果（拒绝优先）。"""

    ALLOW = "allow"
    DENY = "deny"


class DatasetRowScopeMode(StrEnum):
    """分析数据集行级范围模式（范围未知一律拒绝，绝不默认全租户可读）。"""

    ALL_ROWS = "all_rows"
    BUSINESS_KEY = "business_key"
    DEPARTMENT_DOMAIN = "department_domain"
    NONE = "none"


class DatasetModelAccessLevel(StrEnum):
    """模型数据访问四档（Q16；默认 none，已授权内生效，主备重验）。"""

    NONE = "none"
    SCHEMA = "schema"
    SUMMARY = "summary"
    SAMPLE = "sample"
    DETAIL = "detail"


class AnalysisFileBatchStatus(StrEnum):
    """持久化文件数据集批次状态枚举（ADR 0024 第四节）。"""

    ACTIVE = "active"
    DELETED = "deleted"


class AnalysisExportFormat(StrEnum):
    """分析结果可复核导出格式枚举（ADR 0024 第六节、二期扩展格式与 ADR 0025 静态图/办公文档格式）。"""

    XLSX = "xlsx"
    CSV = "csv"
    JSON = "json"
    PARQUET = "parquet"
    HTML = "html"
    MD = "md"
    CANVAS_JSON = "canvas_json"
    SVG = "svg"
    PNG = "png"
    PDF = "pdf"
    DOCX = "docx"
    PPTX = "pptx"


class AnalysisRuleKind(StrEnum):
    """版本化业务标准化规则类型枚举（Q28）。"""

    VALUE_MAPPING = "value_mapping"
    REGEX_REPLACE = "regex_replace"
    NORMALIZE = "normalize"
    COMPOSITE = "composite"


class AnalysisDerivedRefreshMode(StrEnum):
    """显式派生数据集更新方式枚举（Q14）。"""

    MANUAL = "manual"
    ON_DEMAND = "on_demand"


class AnalysisReportMode(StrEnum):
    """分析报告模式枚举（Q42 / Q48：动态随来源刷新，静态冻结发布）。"""

    DYNAMIC = "dynamic"
    STATIC = "static"


class AnalysisDeliverableKind(StrEnum):
    """第四阶段成果审核目标类型枚举（Q52）。"""

    CANVAS = "canvas"
    REPORT = "report"
    DASHBOARD = "dashboard"


class AnalysisDeliverableReviewStatus(StrEnum):
    """第四阶段成果审核工单状态枚举（Q52）。"""

    PENDING = "pending"
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    CANCELLED = "cancelled"


class AnalysisShareTargetKind(StrEnum):
    """第四阶段外部只读分享目标类型枚举（Q47：仅允许静态报告快照或仪表盘）。"""

    REPORT_SNAPSHOT = "report_snapshot"
    DASHBOARD = "dashboard"


class AnalysisShareAccessOutcome(StrEnum):
    """第四阶段外链访问台账结果枚举（Q47）。"""

    ALLOWED = "allowed"
    DENIED = "denied"


class AnalysisScheduleTargetKind(StrEnum):
    """第三阶段后台调度目标类型（Q37 / Q46）。"""

    CANVAS_RUN = "canvas_run"
    DERIVED_REFRESH = "derived_refresh"
    AUTO_REPORT = "auto_report"


class AnalysisScheduleTriggerKind(StrEnum):
    """第三阶段后台调度触发方式：定时计划或数据更新触发（Q37）。"""

    CRON = "cron"
    ON_SOURCE_UPDATE = "on_source_update"


class AnalysisScheduleStatus(StrEnum):
    """第三阶段后台调度启停与撤权状态。"""

    ACTIVE = "active"
    PAUSED = "paused"
    REVOKED = "revoked"


class AnalysisScheduleRunStatus(StrEnum):
    """第三阶段调度执行与自动报告人工审核状态（含故障重试幂等与撤权阻断）。"""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PENDING_REVIEW = "pending_review"
    PUBLISHED = "published"
    FAILED = "failed"
    BLOCKED_REVOKED = "blocked_revoked"
    SKIPPED_DUPLICATE = "skipped_duplicate"


class AnalysisAutonomousMode(StrEnum):
    """第三阶段 AI 自主探索与主动洞察任务模式（Q19 / Q25）。"""

    AUTONOMOUS = "autonomous"
    PROACTIVE_INSIGHT = "proactive_insight"


class AnalysisAutonomousStatus(StrEnum):
    """第三阶段 AI 自主探索任务状态（有界预算、可暂停/终止/预算耗尽停止）。"""

    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    STOPPED = "stopped"
    BUDGET_EXHAUSTED = "budget_exhausted"
    FAILED = "failed"


class AnalysisAutonomousStepStatus(StrEnum):
    """第三阶段 AI 自主探索单步工作副本执行状态（支持逐步撤销）。"""

    COMPLETED = "completed"
    UNDONE = "undone"
    BLOCKED = "blocked"
    FAILED = "failed"


class AnalysisProject(TenantBase):
    """分析项目：组织项目成员、项目内数据集与画布；project_id 为空时为独立分析。"""

    __tablename__ = "analysis_projects"
    __table_args__ = (
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 80", name="name_not_blank"),
        CheckConstraint("status IN ('active', 'archived')", name="status"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint(
            "monthly_budget_cny IS NULL OR monthly_budget_cny > 0",
            name="monthly_budget_cny_positive",
        ),
        Index("ix_analysis_projects_owner", "owner_employee_id"),
        Index("ix_analysis_projects_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AnalysisProjectStatus.ACTIVE.value,
        server_default=text("'active'"),
    )
    monthly_budget_cny: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisProjectMember(TenantBase):
    """分析项目成员与角色授权（支持员工或部门含下级）。"""

    __tablename__ = "analysis_project_members"
    __table_args__ = (
        UniqueConstraint("project_id", "grantee_type", "grantee_id", name="uq_analysis_project_members_grantee"),
        CheckConstraint("grantee_type IN ('employee', 'department')", name="grantee_type"),
        CheckConstraint(
            "grantee_type = 'department' OR include_descendants = false",
            name="include_descendants_only_department",
        ),
        CheckConstraint("role IN ('owner', 'editor', 'analyst', 'viewer')", name="role"),
        Index("ix_analysis_project_members_project", "project_id"),
        Index("ix_analysis_project_members_grantee", "grantee_type", "grantee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    project_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    grantee_type: Mapped[str] = mapped_column(String(16), nullable=False)
    grantee_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    include_descendants: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    granted_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisDatasetPolicy(TenantBase):
    """分析数据集五级授权策略：项目作用域 + 来源 + 行级范围 + 字段策略 + 操作与模型访问档位。"""

    __tablename__ = "analysis_dataset_policies"
    __table_args__ = (
        UniqueConstraint(
            "dataset_id",
            "project_id",
            "grantee_type",
            "grantee_id",
            "effect",
            name="uq_analysis_dataset_policies_scope_grantee_effect",
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint("grantee_type IN ('employee', 'department')", name="grantee_type"),
        CheckConstraint(
            "grantee_type = 'department' OR include_descendants = false",
            name="include_descendants_only_department",
        ),
        CheckConstraint("effect IN ('allow', 'deny')", name="effect"),
        CheckConstraint(
            "row_scope_mode IN ('all_rows', 'business_key', 'department_domain', 'none')",
            name="row_scope_mode",
        ),
        CheckConstraint(
            "model_access_level IN ('none', 'schema', 'summary', 'sample', 'detail')",
            name="model_access_level",
        ),
        Index("ix_analysis_dataset_policies_dataset", "dataset_id"),
        Index("ix_analysis_dataset_policies_project", "project_id"),
        Index("ix_analysis_dataset_policies_grantee", "grantee_type", "grantee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    dataset_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_datasets.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="CASCADE"),
        nullable=True,
    )
    grantee_type: Mapped[str] = mapped_column(String(16), nullable=False)
    grantee_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    include_descendants: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    effect: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=DatasetPolicyEffect.ALLOW.value,
        server_default=text("'allow'"),
    )
    row_scope_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=DatasetRowScopeMode.NONE.value,
        server_default=text("'none'"),
    )
    row_scope_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    field_policies: Mapped[dict[str, str]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    allowed_operations: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    model_access_level: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=DatasetModelAccessLevel.NONE.value,
        server_default=text("'none'"),
    )
    granted_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisDataset(TenantBase):
    __tablename__ = "analysis_datasets"
    __table_args__ = (
        CheckConstraint(
            "scope_migration_status IN ('not_applicable', 'migrated_equivalent', 'pending_manual_review')",
            name="scope_migration_status",
        ),
        Index("ix_analysis_datasets_project_id", "project_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(80))
    owner_employee_id: Mapped[UUID] = mapped_column(ForeignKey("employees.id", ondelete="RESTRICT"))
    source_id: Mapped[UUID | None] = mapped_column(ForeignKey("tenant_data_sources.id", ondelete="RESTRICT"))
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    scope_migration_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=DatasetScopeMigrationStatus.NOT_APPLICABLE.value,
        server_default=text("'not_applicable'"),
    )
    legacy_scope_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    version: Mapped[int] = mapped_column(default=1)


class AnalysisFileBatch(TenantBase):
    """显式持久化文件数据集输入批次：与租户文件命名空间 stored_files 绑定，支持批次追加、版本标记与冲突校验。"""

    __tablename__ = "analysis_file_batches"
    __table_args__ = (
        UniqueConstraint("dataset_id", "batch_no", name="uq_analysis_file_batches_dataset_batch_no"),
        CheckConstraint("batch_no >= 1", name="batch_no_positive"),
        CheckConstraint("input_version >= 1", name="input_version_positive"),
        CheckConstraint("btrim(batch_label) <> '' AND char_length(batch_label) <= 80", name="batch_label_not_blank"),
        CheckConstraint("status IN ('active', 'deleted')", name="status"),
        CheckConstraint(
            "btrim(original_filename) <> '' AND char_length(original_filename) <= 255",
            name="original_filename_not_blank",
        ),
        CheckConstraint("file_format IN ('xlsx', 'csv', 'tsv')", name="file_format"),
        CheckConstraint("char_length(source_sha256) = 64 AND source_sha256 ~ '^[0-9a-f]{64}$'", name="source_sha256"),
        CheckConstraint("row_count >= 0", name="row_count_non_negative"),
        CheckConstraint("status <> 'deleted' OR deleted_at IS NOT NULL", name="deleted_requires_deleted_at"),
        Index("ix_analysis_file_batches_dataset_status", "dataset_id", "status"),
        Index("ix_analysis_file_batches_dataset_sha256", "dataset_id", "source_sha256"),
        Index("ix_analysis_file_batches_stored_file_id", "stored_file_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    dataset_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_datasets.id", ondelete="CASCADE"),
        nullable=False,
    )
    batch_no: Mapped[int] = mapped_column(Integer, nullable=False)
    batch_label: Mapped[str] = mapped_column(String(80), nullable=False)
    input_version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AnalysisFileBatchStatus.ACTIVE.value,
        server_default=text("'active'"),
    )
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_format: Mapped[str] = mapped_column(String(16), nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    stored_file_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stored_files.id", ondelete="RESTRICT"),
        nullable=False,
    )
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    column_schema: Mapped[dict[str, str]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    uploaded_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AnalysisRun(TenantBase):
    """短期运行控制记录，仅保存状态与耗时。审计另存，结果不落库。"""

    __tablename__ = "analysis_runs"
    id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID]
    employee_id: Mapped[UUID]
    active: Mapped[bool]
    cancel_requested: Mapped[bool]
    progress: Mapped[dict[str, Any]] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class AnalysisDraft(TenantBase):
    __tablename__ = "analysis_drafts"
    __table_args__ = (
        Index(
            "uq_analysis_draft_owner_saved_canvas",
            "account_id",
            "employee_id",
            "canvas_id",
            unique=True,
            postgresql_where=text("canvas_id IS NOT NULL"),
        ),
        Index(
            "uq_analysis_draft_owner_new_project",
            "account_id",
            "employee_id",
            "project_id",
            unique=True,
            postgresql_where=text("canvas_id IS NULL"),
            postgresql_nulls_not_distinct=True,
        ),
    )
    revision: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    account_id: Mapped[UUID]
    employee_id: Mapped[UUID] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    canvas_id: Mapped[UUID | None] = mapped_column(ForeignKey("analysis_canvases.id", ondelete="CASCADE"))
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="CASCADE"),
        nullable=True,
    )
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)


class AnalysisCanvas(TenantBase):
    __tablename__ = "analysis_canvases"
    __table_args__ = (Index("ix_analysis_canvases_project_id", "project_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(80))
    created_by: Mapped[UUID] = mapped_column(ForeignKey("employees.id", ondelete="RESTRICT"))
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    dependencies: Mapped[list[CanvasDataset]] = relationship(lazy="selectin", cascade="all, delete-orphan")

    @property
    def dataset_ids(self) -> set[UUID]:
        return {d.dataset_id for d in self.dependencies}

    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    is_recipe: Mapped[bool]
    parameters: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    confirmations: Mapped[dict[str, Any]] = mapped_column(JSONB)
    python_provenance: Mapped[dict[str, Any]] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    version: Mapped[int] = mapped_column(default=1)


class CanvasDataset(TenantBase):
    __tablename__ = "analysis_canvas_datasets"
    canvas_id: Mapped[UUID] = mapped_column(ForeignKey("analysis_canvases.id", ondelete="CASCADE"), primary_key=True)
    dataset_id: Mapped[UUID] = mapped_column(
        ForeignKey("analysis_datasets.id", ondelete="RESTRICT"), primary_key=True, index=True
    )


class AnalysisNodeComment(TenantBase):
    """画布节点协作评论：按画布实时读权与项目角色隔离，撤权后即刻不可读写，采用软删除留痕。"""

    __tablename__ = "analysis_node_comments"
    __table_args__ = (
        CheckConstraint("btrim(node_id) <> '' AND char_length(node_id) <= 64", name="node_id_not_blank"),
        CheckConstraint("btrim(body) <> '' AND char_length(body) <= 2000", name="body_not_blank"),
        CheckConstraint("(resolved_at IS NULL) = (resolved_by_employee_id IS NULL)", name="resolved_pair"),
        Index("ix_analysis_node_comments_canvas_node", "canvas_id", "node_id", "created_at"),
        Index("ix_analysis_node_comments_canvas_deleted", "canvas_id", "deleted_at"),
        Index("ix_analysis_node_comments_author", "author_employee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    canvas_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
        nullable=False,
    )
    node_id: Mapped[str] = mapped_column(String(64), nullable=False)
    author_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AnalysisExport(TenantBase):
    """后端可复核分析结果导出记录：绑定托管导出文件、结果哈希与完整复核依据（ADR 0004 / ADR 0024 第六节）。"""

    __tablename__ = "analysis_exports"
    __table_args__ = (
        CheckConstraint("canvas_version >= 1", name="canvas_version_positive"),
        CheckConstraint("btrim(node_id) <> '' AND char_length(node_id) <= 64", name="node_id_not_blank"),
        CheckConstraint("btrim(port) <> '' AND char_length(port) <= 64", name="port_not_blank"),
        CheckConstraint(
            "export_format IN ('xlsx', 'csv', 'json', 'parquet', 'html', 'md', 'canvas_json', "
            "'svg', 'png', 'pdf', 'docx', 'pptx')",
            name="export_format",
        ),
        CheckConstraint("row_count >= 0", name="row_count_non_negative"),
        CheckConstraint("char_length(result_sha256) = 64 AND result_sha256 ~ '^[0-9a-f]{64}$'", name="result_sha256"),
        Index("ix_analysis_exports_canvas_created", "canvas_id", "created_at"),
        Index("ix_analysis_exports_project_created", "project_id", "created_at"),
        Index("ix_analysis_exports_owner_created", "owner_account_id", "created_at"),
        Index("ix_analysis_exports_stored_file_id", "stored_file_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    canvas_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="SET NULL"),
        nullable=True,
    )
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="SET NULL"),
        nullable=True,
    )
    canvas_version: Mapped[int] = mapped_column(Integer, nullable=False)
    node_id: Mapped[str] = mapped_column(String(64), nullable=False)
    port: Mapped[str] = mapped_column(String(64), nullable=False)
    export_format: Mapped[str] = mapped_column(String(16), nullable=False)
    stored_file_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stored_files.id", ondelete="RESTRICT"),
        nullable=False,
    )
    owner_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    run_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    result_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisCanvasVersion(TenantBase):
    """画布不可变历史版本快照（Q24：支持查看历史、节点/连线/规则差异对比与安全回滚）。"""

    __tablename__ = "analysis_canvas_versions"
    __table_args__ = (
        UniqueConstraint("canvas_id", "version", name="uq_analysis_canvas_versions_canvas_version"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 80", name="name_not_blank"),
        CheckConstraint("char_length(plan_sha256) = 64 AND plan_sha256 ~ '^[0-9a-f]{64}$'", name="plan_sha256"),
        CheckConstraint(
            "restored_from_version IS NULL OR restored_from_version >= 1",
            name="restored_from_version_positive",
        ),
        CheckConstraint(
            "dataset_versions IS NULL OR jsonb_typeof(dataset_versions) = 'object'",
            name="dataset_versions_object",
        ),
        CheckConstraint(
            "file_input_versions IS NULL OR jsonb_typeof(file_input_versions) = 'object'",
            name="file_input_versions_object",
        ),
        Index("ix_analysis_canvas_versions_canvas_created", "canvas_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    canvas_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    parameters: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    is_recipe: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    dataset_ids: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    rule_versions: Mapped[dict[str, list[int]]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    dataset_versions: Mapped[dict[str, int] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    file_input_versions: Mapped[dict[str, int] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    plan_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    restored_from_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisRuleSet(TenantBase):
    """可跨画布复用的版本化业务字典与标准化规则集（Q28）。"""

    __tablename__ = "analysis_rule_sets"
    __table_args__ = (
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 80", name="name_not_blank"),
        CheckConstraint(
            "rule_kind IN ('value_mapping', 'regex_replace', 'normalize', 'composite')",
            name="rule_kind",
        ),
        CheckConstraint("latest_version >= 1", name="latest_version_positive"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_analysis_rule_sets_project_id", "project_id"),
        Index("ix_analysis_rule_sets_owner", "owner_employee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    rule_kind: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=AnalysisRuleKind.VALUE_MAPPING.value,
        server_default=text("'value_mapping'"),
    )
    latest_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisRuleVersion(TenantBase):
    """标准化规则集的不可变版本条目：用于追溯变更前后规则差异并解释新旧数字变化（Q28）。"""

    __tablename__ = "analysis_rule_versions"
    __table_args__ = (
        UniqueConstraint("rule_set_id", "version_no", name="uq_analysis_rule_versions_set_ver"),
        CheckConstraint("version_no >= 1", name="version_no_positive"),
        CheckConstraint("char_length(rules_sha256) = 64 AND rules_sha256 ~ '^[0-9a-f]{64}$'", name="rules_sha256"),
        Index("ix_analysis_rule_versions_set_created", "rule_set_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    rule_set_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_rule_sets.id", ondelete="CASCADE"),
        nullable=False,
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    change_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    rules_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    rules_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    published_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisSubflow(TenantBase):
    """可复用参数化分析子流程：作为画布步骤嵌入并支持展开核查内部计算（Q23）。"""

    __tablename__ = "analysis_subflows"
    __table_args__ = (
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 80", name="name_not_blank"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_analysis_subflows_project_id", "project_id"),
        Index("ix_analysis_subflows_owner", "owner_employee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    input_ports: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    output_ports: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    parameters: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    rule_versions: Mapped[dict[str, list[int]]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisDerivedSnapshot(TenantBase):
    """显式派生数据集的版本化快照与血缘记录（Q14 / Q15；临时 Excel 禁止写入，读取前重验上游撤权）。"""

    __tablename__ = "analysis_derived_snapshots"
    __table_args__ = (
        UniqueConstraint("dataset_id", "snapshot_version", name="uq_analysis_derived_snapshots_ds_ver"),
        CheckConstraint("snapshot_version >= 1", name="snapshot_version_positive"),
        CheckConstraint("source_canvas_version >= 1", name="source_canvas_version_positive"),
        CheckConstraint("btrim(source_node_id) <> '' AND char_length(source_node_id) <= 64", name="source_node_id"),
        CheckConstraint("btrim(source_port) <> '' AND char_length(source_port) <= 64", name="source_port"),
        CheckConstraint("char_length(source_sha256) = 64 AND source_sha256 ~ '^[0-9a-f]{64}$'", name="source_sha256"),
        CheckConstraint("row_count >= 0", name="row_count_non_negative"),
        CheckConstraint("refresh_mode IN ('manual', 'on_demand')", name="refresh_mode"),
        Index("ix_analysis_derived_snapshots_ds_created", "dataset_id", "created_at"),
        Index("ix_analysis_derived_snapshots_canvas", "source_canvas_id"),
        Index("ix_analysis_derived_snapshots_stored_file", "stored_file_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    dataset_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_datasets.id", ondelete="CASCADE"),
        nullable=False,
    )
    snapshot_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_canvas_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_canvas_version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_node_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_port: Mapped[str] = mapped_column(String(64), nullable=False)
    stored_file_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stored_files.id", ondelete="RESTRICT"),
        nullable=False,
    )
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    column_schema: Mapped[dict[str, str]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    lineage_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    refresh_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AnalysisDerivedRefreshMode.MANUAL.value,
        server_default=text("'manual'"),
    )
    created_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisDashboard(TenantBase):
    """独立多画布交互式仪表盘（Q40 / Q41：支持全局筛选、组件联动与追溯画布节点，每次按查看者实时权限执行）。"""

    __tablename__ = "analysis_dashboards"
    __table_args__ = (
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 80", name="name_not_blank"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_analysis_dashboards_project_id", "project_id"),
        Index("ix_analysis_dashboards_owner", "owner_employee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    layout_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    global_filters_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    canvas_ids: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisReport(TenantBase):
    """动态/静态协作式分析报告定义（Q42 / Q43 / Q48）。"""

    __tablename__ = "analysis_reports"
    __table_args__ = (
        CheckConstraint("btrim(title) <> '' AND char_length(title) <= 120", name="title_not_blank"),
        CheckConstraint("mode IN ('dynamic', 'static')", name="mode"),
        CheckConstraint("latest_published_version >= 0", name="latest_published_version_non_negative"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_analysis_reports_project_id", "project_id"),
        Index("ix_analysis_reports_owner", "owner_employee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AnalysisReportMode.DYNAMIC.value,
        server_default=text("'dynamic'"),
    )
    blocks_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    canvas_ids: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    latest_published_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisReportTemplate(TenantBase):
    """可复用分析报告模板（Q46 / BL-031：保存章节结构与可选品牌样式覆写，供新建报告与周期调度草稿复用）。"""

    __tablename__ = "analysis_report_templates"
    __table_args__ = (
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 120", name="name_not_blank"),
        CheckConstraint("mode IN ('dynamic', 'static')", name="mode"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("jsonb_typeof(blocks_json) = 'array'", name="blocks_json_array"),
        CheckConstraint("jsonb_typeof(brand_style_json) = 'object'", name="brand_style_json_object"),
        Index("ix_analysis_report_templates_project_id", "project_id"),
        Index("ix_analysis_report_templates_owner", "owner_employee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AnalysisReportMode.DYNAMIC.value,
        server_default=text("'dynamic'"),
    )
    blocks_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    brand_style_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisReportBrandSetting(TenantBase):
    """租户级分析报告品牌页眉、配色主题与受控鉴权 Logo 单例配置（Q46 / BL-031）。"""

    __tablename__ = "analysis_report_brand_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton_id"),
        CheckConstraint("accent_color ~ '^#[0-9A-Fa-f]{6}$'", name="accent_color_hex"),
        CheckConstraint("header_bg_color ~ '^#[0-9A-Fa-f]{6}$'", name="header_bg_color_hex"),
        CheckConstraint("theme_preset IN ('classic', 'executive', 'minimal')", name="theme_preset"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    header_title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    header_subtitle: Mapped[str | None] = mapped_column(String(200), nullable=True)
    footer_text: Mapped[str | None] = mapped_column(String(240), nullable=True)
    accent_color: Mapped[str] = mapped_column(
        String(7),
        nullable=False,
        default="#1D4ED8",
        server_default=text("'#1D4ED8'"),
    )
    header_bg_color: Mapped[str] = mapped_column(
        String(7),
        nullable=False,
        default="#F8FAFC",
        server_default=text("'#F8FAFC'"),
    )
    theme_preset: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="classic",
        server_default=text("'classic'"),
    )
    logo_file_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stored_files.id", ondelete="SET NULL"),
        nullable=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    updated_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisReportSnapshot(TenantBase):
    """静态报告不可变发布快照：冻结内容、指标口径、输入/规则与画布版本，来源更新不漂移，访问仍核验当前权限（Q48）。"""

    __tablename__ = "analysis_report_snapshots"
    __table_args__ = (
        UniqueConstraint("report_id", "publish_version", name="uq_analysis_report_snapshots_report_ver"),
        CheckConstraint("publish_version >= 1", name="publish_version_positive"),
        CheckConstraint("btrim(title) <> '' AND char_length(title) <= 120", name="title_not_blank"),
        CheckConstraint(
            "char_length(snapshot_sha256) = 64 AND snapshot_sha256 ~ '^[0-9a-f]{64}$'",
            name="snapshot_sha256",
        ),
        Index("ix_analysis_report_snapshots_report_published", "report_id", "published_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    report_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_reports.id", ondelete="CASCADE"),
        nullable=False,
    )
    publish_version: Mapped[int] = mapped_column(Integer, nullable=False)
    publish_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    frozen_blocks_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    evidence_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    snapshot_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    published_by_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    published_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisNodeCache(TenantBase):
    """第三阶段租户/权限范围/版本隔离的增量节点结果缓存（Q36；严禁临时 Excel 与未抑制涉人明细入缓存）。"""

    __tablename__ = "analysis_node_cache"
    __table_args__ = (
        UniqueConstraint("cache_key_sha256", name="uq_analysis_node_cache_key"),
        CheckConstraint(
            "char_length(cache_key_sha256) = 64 AND cache_key_sha256 ~ '^[0-9a-f]{64}$'",
            name="cache_key_sha256",
        ),
        CheckConstraint(
            "char_length(scope_signature_sha256) = 64 AND scope_signature_sha256 ~ '^[0-9a-f]{64}$'",
            name="scope_signature_sha256",
        ),
        CheckConstraint(
            "char_length(plan_sha256) = 64 AND plan_sha256 ~ '^[0-9a-f]{64}$'",
            name="plan_sha256",
        ),
        CheckConstraint(
            "char_length(result_sha256) = 64 AND result_sha256 ~ '^[0-9a-f]{64}$'",
            name="result_sha256",
        ),
        CheckConstraint("row_count >= 0", name="row_count_non_negative"),
        CheckConstraint("hit_count >= 0", name="hit_count_non_negative"),
        Index("ix_analysis_node_cache_canvas_node", "canvas_id", "node_id"),
        Index("ix_analysis_node_cache_owner_expires", "owner_employee_id", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    canvas_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
        nullable=False,
    )
    node_id: Mapped[str] = mapped_column(String(64), nullable=False)
    port: Mapped[str] = mapped_column(String(64), nullable=False, default="output", server_default=text("'output'"))
    cache_key_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    scope_signature_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    upstream_dataset_ids: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    plan_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    stored_file_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stored_files.id", ondelete="RESTRICT"),
        nullable=False,
    )
    row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    column_schema: Mapped[dict[str, str]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    suppressed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    result_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    hit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_hit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AnalysisSchedule(TenantBase):
    """第三阶段后台定时与数据更新触发调度定义（Q37 / Q46：画布刷新、派生刷新与自动定期报告）。"""

    __tablename__ = "analysis_schedules"
    __table_args__ = (
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 80", name="name_not_blank"),
        CheckConstraint("target_kind IN ('canvas_run', 'derived_refresh', 'auto_report')", name="target_kind"),
        CheckConstraint(
            "(target_kind = 'canvas_run' AND canvas_id IS NOT NULL AND derived_dataset_id IS NULL "
            "AND report_id IS NULL AND report_template_id IS NULL) OR "
            "(target_kind = 'derived_refresh' AND derived_dataset_id IS NOT NULL AND canvas_id IS NULL "
            "AND report_id IS NULL AND report_template_id IS NULL) OR "
            "(target_kind = 'auto_report' AND canvas_id IS NULL AND derived_dataset_id IS NULL AND "
            "((report_id IS NOT NULL AND report_template_id IS NULL) OR "
            "(report_template_id IS NOT NULL AND report_id IS NULL)))",
            name="target_ref_matches_kind",
        ),
        CheckConstraint("trigger_kind IN ('cron', 'on_source_update')", name="trigger_kind"),
        CheckConstraint(
            "trigger_kind <> 'cron' OR (cron_expr IS NOT NULL AND btrim(cron_expr) <> '')",
            name="cron_expr_required_for_cron",
        ),
        CheckConstraint("status IN ('active', 'paused', 'revoked')", name="status"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_analysis_schedules_project_status", "project_id", "status"),
        Index("ix_analysis_schedules_owner", "owner_employee_id"),
        Index("ix_analysis_schedules_report_template", "report_template_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    target_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    canvas_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="RESTRICT"),
        nullable=True,
    )
    derived_dataset_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_datasets.id", ondelete="RESTRICT"),
        nullable=True,
    )
    report_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_reports.id", ondelete="RESTRICT"),
        nullable=True,
    )
    report_template_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_report_templates.id", ondelete="RESTRICT"),
        nullable=True,
    )
    trigger_kind: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=AnalysisScheduleTriggerKind.CRON.value,
        server_default=text("'cron'"),
    )
    cron_expr: Mapped[str | None] = mapped_column(String(64), nullable=True)
    timezone: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="Asia/Shanghai",
        server_default=text("'Asia/Shanghai'"),
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AnalysisScheduleStatus.ACTIVE.value,
        server_default=text("'active'"),
    )
    parameters_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    delivery_config_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    owner_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisScheduleRun(TenantBase):
    """第三阶段调度执行与幂等交付台账（唯一 idempotency_key + delivered_at 防重试重复交付，支持自动报告审核发布）。"""

    __tablename__ = "analysis_schedule_runs"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_analysis_schedule_runs_idempotency"),
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'pending_review', 'published', 'failed', "
            "'blocked_revoked', 'skipped_duplicate')",
            name="status",
        ),
        CheckConstraint("trigger_source IN ('cron', 'source_update', 'manual')", name="trigger_source"),
        CheckConstraint("attempt_count >= 1", name="attempt_count_positive"),
        Index("ix_analysis_schedule_runs_schedule_created", "schedule_id", "created_at"),
        Index("ix_analysis_schedule_runs_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    schedule_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_schedules.id", ondelete="CASCADE"),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    trigger_source: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="manual",
        server_default=text("'manual'"),
    )
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=AnalysisScheduleRunStatus.QUEUED.value,
        server_default=text("'queued'"),
    )
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    outbox_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    result_summary_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    draft_report_snapshot_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    reviewed_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_snapshot_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisAutonomousTask(TenantBase):
    """第三阶段有界预算 AI 自主探索与主动洞察任务（仅修改独立工作副本，绝不覆盖正式画布；Q19 / Q25 / Q44 / Q54）。"""

    __tablename__ = "analysis_autonomous_tasks"
    __table_args__ = (
        CheckConstraint("btrim(goal) <> '' AND char_length(goal) <= 1000", name="goal_not_blank"),
        CheckConstraint("mode IN ('autonomous', 'proactive_insight')", name="mode"),
        CheckConstraint(
            "status IN ('running', 'paused', 'completed', 'stopped', 'budget_exhausted', 'failed')",
            name="status",
        ),
        CheckConstraint("max_steps >= 1 AND max_steps <= 20", name="max_steps_range"),
        CheckConstraint("used_steps >= 0", name="used_steps_non_negative"),
        CheckConstraint("token_budget >= 1000", name="token_budget_min"),
        CheckConstraint("used_tokens >= 0", name="used_tokens_non_negative"),
        CheckConstraint("actual_cost_cny >= 0", name="actual_cost_cny_non_negative"),
        CheckConstraint("estimated_cost_micro_usd >= 0", name="cost_non_negative"),
        CheckConstraint(
            "(active_stream_id IS NULL) = (active_stream_lease_until IS NULL)",
            name="active_stream_pair",
        ),
        CheckConstraint(
            "model_access_level_ceiling IN ('none', 'schema', 'summary', 'sample', 'detail')",
            name="model_level_ceiling",
        ),
        CheckConstraint("base_canvas_version >= 1", name="base_canvas_version_positive"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_analysis_autonomous_tasks_canvas_created", "canvas_id", "created_at"),
        Index("ix_analysis_autonomous_tasks_owner_status", "owner_employee_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    canvas_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    goal: Mapped[str] = mapped_column(String(1000), nullable=False)
    mode: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=AnalysisAutonomousMode.AUTONOMOUS.value,
        server_default=text("'autonomous'"),
    )
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=AnalysisAutonomousStatus.RUNNING.value,
        server_default=text("'running'"),
    )
    max_steps: Mapped[int] = mapped_column(Integer, nullable=False, default=6, server_default=text("6"))
    used_steps: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    token_budget: Mapped[int] = mapped_column(Integer, nullable=False, default=20000, server_default=text("20000"))
    used_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    actual_cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(14, 6),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    estimated_cost_micro_usd: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    active_stream_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    active_stream_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    model_access_level_ceiling: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=DatasetModelAccessLevel.NONE.value,
        server_default=text("'none'"),
    )
    working_plan_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    base_canvas_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    branch_anchor_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    branch_anchor_port: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_task_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_autonomous_tasks.id", ondelete="SET NULL"),
        nullable=True,
    )
    findings_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    applied_to_draft: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    owner_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AnalysisAutonomousStep(TenantBase):
    """第三阶段 AI 自主探索单步工作副本快照记录（支持逐步核查与确定性 Undo）。"""

    __tablename__ = "analysis_autonomous_steps"
    __table_args__ = (
        UniqueConstraint("task_id", "step_no", name="uq_analysis_autonomous_steps_task_step"),
        CheckConstraint("step_no >= 1", name="step_no_positive"),
        CheckConstraint("status IN ('completed', 'undone', 'blocked', 'failed')", name="status"),
        CheckConstraint("tokens_used >= 0", name="tokens_used_non_negative"),
        Index("ix_analysis_autonomous_steps_task_created", "task_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    task_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_autonomous_tasks.id", ondelete="CASCADE"),
        nullable=False,
    )
    step_no: Mapped[int] = mapped_column(Integer, nullable=False)
    action_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AnalysisAutonomousStepStatus.COMPLETED.value,
        server_default=text("'completed'"),
    )
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    plan_before_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    plan_after_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    evidence_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    tokens_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisCollabPresence(TenantBase):
    """第四阶段画布实时协作在线状态与节点软锁（Q52）。"""

    __tablename__ = "analysis_collab_presence"
    __table_args__ = (
        UniqueConstraint("canvas_id", "employee_id", name="uq_analysis_collab_presence_canvas_employee"),
        CheckConstraint("base_version >= 1", name="base_version_positive"),
        CheckConstraint(
            "(locked_node_id IS NULL AND lock_acquired_at IS NULL) "
            "OR (locked_node_id IS NOT NULL AND btrim(locked_node_id) <> '' AND lock_acquired_at IS NOT NULL)",
            name="lock_fields_consistent",
        ),
        CheckConstraint("focused_node_id IS NULL OR btrim(focused_node_id) <> ''", name="focused_node_not_blank"),
        Index("ix_analysis_collab_presence_canvas_expires", "canvas_id", "expires_at"),
        Index(
            "uq_analysis_collab_presence_canvas_lock",
            "canvas_id",
            "locked_node_id",
            unique=True,
            postgresql_where=text("locked_node_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    canvas_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
        nullable=False,
    )
    account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    focused_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    locked_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lock_acquired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    base_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AnalysisDeliverableReview(TenantBase):
    """第四阶段画布/报告/仪表盘成果审核工单（Q52：双人复核，数据库层防自审）。"""

    __tablename__ = "analysis_deliverable_reviews"
    __table_args__ = (
        CheckConstraint("target_kind IN ('canvas', 'report', 'dashboard')", name="target_kind"),
        CheckConstraint("target_version >= 1", name="target_version_positive"),
        CheckConstraint("btrim(title) <> '' AND char_length(title) <= 120", name="title_not_blank"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'changes_requested', 'cancelled')",
            name="status",
        ),
        CheckConstraint(
            "(status = 'pending' AND decided_at IS NULL AND decided_by_employee_id IS NULL) "
            "OR (status <> 'pending' AND decided_at IS NOT NULL AND decided_by_employee_id IS NOT NULL)",
            name="decision_fields_consistent",
        ),
        CheckConstraint(
            "status NOT IN ('approved', 'changes_requested') OR decided_by_employee_id <> requester_employee_id",
            name="no_self_decision",
        ),
        CheckConstraint(
            "reviewer_employee_id IS NULL OR reviewer_employee_id <> requester_employee_id",
            name="no_self_reviewer",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_analysis_deliverable_reviews_target_created", "target_kind", "target_id", "created_at"),
        Index("ix_analysis_deliverable_reviews_status_created", "status", "created_at"),
        Index(
            "uq_analysis_deliverable_reviews_pending_target",
            "target_kind",
            "target_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    target_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    target_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    target_version: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    summary: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=AnalysisDeliverableReviewStatus.PENDING.value,
        server_default=text("'pending'"),
    )
    requester_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    requester_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    reviewer_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    decision_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    decided_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisShareLink(TenantBase):
    """第四阶段外部只读分享链接与受控 iframe 嵌入凭证（Q47：仅存 SHA-256 哈希，强制有效期）。"""

    __tablename__ = "analysis_share_links"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_analysis_share_links_token_hash"),
        CheckConstraint("target_kind IN ('report_snapshot', 'dashboard')", name="target_kind"),
        CheckConstraint("target_version >= 1", name="target_version_positive"),
        CheckConstraint("btrim(title) <> '' AND char_length(title) <= 120", name="title_not_blank"),
        CheckConstraint(
            "char_length(token_hash) = 64 AND token_hash ~ '^[0-9a-f]{64}$'",
            name="token_hash_sha256",
        ),
        CheckConstraint("btrim(token_prefix) <> '' AND char_length(token_prefix) <= 12", name="token_prefix_not_blank"),
        CheckConstraint("jsonb_typeof(frame_ancestors) = 'array'", name="frame_ancestors_array"),
        CheckConstraint(
            "(NOT allow_embed AND jsonb_array_length(frame_ancestors) = 0) "
            "OR (allow_embed AND jsonb_array_length(frame_ancestors) >= 1)",
            name="embed_frame_ancestors_consistent",
        ),
        CheckConstraint("max_views IS NULL OR max_views >= 1", name="max_views_positive"),
        CheckConstraint("view_count >= 0", name="view_count_non_negative"),
        CheckConstraint(
            "(revoked_at IS NULL AND revoked_by_employee_id IS NULL) "
            "OR (revoked_at IS NOT NULL AND revoked_by_employee_id IS NOT NULL)",
            name="revocation_consistent",
        ),
        Index("ix_analysis_share_links_target_created", "target_kind", "target_id", "created_at"),
        Index("ix_analysis_share_links_creator_created", "creator_employee_id", "created_at"),
        Index(
            "ix_analysis_share_links_active_expires",
            "expires_at",
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    project_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    target_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    target_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    target_version: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    token_prefix: Mapped[str] = mapped_column(String(12), nullable=False)
    allow_embed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    frame_ancestors: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    max_views: Mapped[int | None] = mapped_column(Integer, nullable=True)
    view_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    revoke_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    creator_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    creator_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    last_accessed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisShareLinkAccessLog(TenantBase):
    """第四阶段外链每次公开访问与拒绝明细台账（Q47：零明文令牌、零业务行）。"""

    __tablename__ = "analysis_share_link_access_logs"
    __table_args__ = (
        CheckConstraint("outcome IN ('allowed', 'denied')", name="outcome"),
        CheckConstraint(
            "(outcome = 'allowed' AND denied_reason IS NULL) "
            "OR (outcome = 'denied' AND denied_reason IS NOT NULL AND btrim(denied_reason) <> '')",
            name="denied_reason_consistent",
        ),
        CheckConstraint(
            "client_ip_hash IS NULL OR (char_length(client_ip_hash) = 64 AND client_ip_hash ~ '^[0-9a-f]{64}$')",
            name="client_ip_hash_sha256",
        ),
        Index("ix_analysis_share_link_access_logs_link_time", "share_link_id", "accessed_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    share_link_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_share_links.id", ondelete="RESTRICT"),
        nullable=False,
    )
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    denied_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_embed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    client_ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    referer_origin: Mapped[str | None] = mapped_column(String(255), nullable=True)
    accessed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisModelAccessRecord(TenantBase):
    """分析对话与自主探索统一模型访问审计记录（Q2-10 / #385：零密钥、零明文业务行、零隐藏/抑制单元格值）。"""

    __tablename__ = "analysis_model_access_records"
    __table_args__ = (
        CheckConstraint(
            "access_scope IN ('analysis_chat', 'autonomous_explore', 'proactive_insight', "
            "'rule_recommend', 'dashboard_propose')",
            name="access_scope",
        ),
        CheckConstraint(
            "attempt IN ('primary', 'fallback', 'preflight')",
            name="attempt",
        ),
        CheckConstraint(
            "effective_model_access_level IN ('none', 'schema', 'summary', 'sample', 'detail')",
            name="effective_model_access_level",
        ),
        CheckConstraint(
            "outcome IN ('ok', 'timeout', 'rate_limited', 'server_error', 'auth_failed', "
            "'bad_request', 'network', 'cancelled', 'blocked')",
            name="outcome",
        ),
        CheckConstraint(
            "recheck_result IN ('passed', 'denied_auth', 'denied_tier', 'denied_budget', "
            "'denied_quota', 'denied_stale', 'fallback_denied', 'cancelled', 'upstream_failed')",
            name="recheck_result",
        ),
        CheckConstraint("request_no >= 0", name="request_no_non_negative"),
        CheckConstraint("payload_bytes >= 0", name="payload_bytes_non_negative"),
        CheckConstraint("catalog_count >= 0", name="catalog_count_non_negative"),
        CheckConstraint("group_count >= 0", name="group_count_non_negative"),
        CheckConstraint("sample_row_count >= 0", name="sample_row_count_non_negative"),
        CheckConstraint("input_tokens >= 0", name="input_tokens_non_negative"),
        CheckConstraint("output_tokens >= 0", name="output_tokens_non_negative"),
        CheckConstraint("cost_cny >= 0", name="cost_cny_non_negative"),
        CheckConstraint("latency_ms >= 0", name="latency_ms_non_negative"),
        CheckConstraint(
            "dispatched_to_provider OR ("
            "input_tokens = 0 AND output_tokens = 0 AND payload_bytes = 0 "
            "AND group_count = 0 AND sample_row_count = 0)",
            name="blocked_zero_egress",
        ),
        CheckConstraint(
            "outcome <> 'ok' OR dispatched_to_provider",
            name="ok_requires_dispatch",
        ),
        CheckConstraint(
            "recheck_result NOT IN ('denied_auth', 'denied_tier', 'denied_budget', "
            "'denied_quota', 'denied_stale', 'fallback_denied') OR NOT dispatched_to_provider",
            name="denied_never_dispatched",
        ),
        Index("ix_analysis_model_access_created", "created_at"),
        Index("ix_analysis_model_access_run", "run_id"),
        Index("ix_analysis_model_access_canvas_created", "canvas_id", "created_at"),
        Index("ix_analysis_model_access_task_created", "task_id", "created_at"),
        Index("ix_analysis_model_access_conv_created", "conversation_id", "created_at"),
        Index("ix_analysis_model_access_emp_created", "employee_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    scene: Mapped[str] = mapped_column(
        String(32), nullable=False, default="analysis_chat", server_default=text("'analysis_chat'")
    )
    access_scope: Mapped[str] = mapped_column(String(32), nullable=False)
    canvas_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    task_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    conversation_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    attempt: Mapped[str] = mapped_column(String(16), nullable=False)
    request_no: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    provider_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    key_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    effective_model_access_level: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=DatasetModelAccessLevel.NONE.value,
        server_default=text("'none'"),
    )
    source_ids: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    payload_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    catalog_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    group_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    sample_row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(14, 6),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    dispatched_to_provider: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    recheck_result: Mapped[str] = mapped_column(String(32), nullable=False)
    denied_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisAutonomousUsageEntry(TenantBase):
    """自主探索与主动洞察按真实模型调用即时幂等落账明细（#411 / BL-007）。

    在网关独立短事务内随 record_model_call_and_daily_usage 同步提交，不受后续暂停/终止/断连或 Phase 3 回滚影响；
    idempotency_key 唯一约束防止任何重试或重复结算造成双计。
    """

    __tablename__ = "analysis_autonomous_usage_entries"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_analysis_autonomous_usage_idempotency"),
        CheckConstraint("btrim(idempotency_key) <> ''", name="idempotency_key_not_blank"),
        CheckConstraint("access_scope IN ('autonomous_explore', 'proactive_insight')", name="access_scope"),
        CheckConstraint("input_tokens >= 0", name="input_tokens_non_negative"),
        CheckConstraint("output_tokens >= 0", name="output_tokens_non_negative"),
        CheckConstraint("total_tokens >= 0", name="total_tokens_non_negative"),
        CheckConstraint("cost_cny >= 0", name="cost_cny_non_negative"),
        Index("ix_analysis_autonomous_usage_task_run", "task_id", "run_id"),
        Index("ix_analysis_autonomous_usage_unapplied_canvas", "applied_to_task", "canvas_id"),
        Index("ix_analysis_autonomous_usage_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    task_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    run_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    canvas_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    access_scope: Mapped[str] = mapped_column(String(32), nullable=False)
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    total_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    cost_cny: Mapped[Decimal] = mapped_column(
        Numeric(14, 6),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
    )
    applied_to_task: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisShareAssetType(StrEnum):
    """分析资产内部分享目标类型（画布、多画布仪表盘、协作分析报告）。"""

    CANVAS = "canvas"
    DASHBOARD = "dashboard"
    REPORT = "report"


class AnalysisShareGranteeType(StrEnum):
    """分析资产内部分享主体类型（用户、部门、角色、项目）。"""

    EMPLOYEE = "employee"
    DEPARTMENT = "department"
    ROLE = "role"
    PROJECT = "project"


class AnalysisAssetShare(TenantBase):
    """分析资产细粒度内部分享表（Q47 / BL-020）：仅控制资产本身操作能力，绝不转授底层数据访问权限。"""

    __tablename__ = "analysis_asset_shares"
    __table_args__ = (
        UniqueConstraint(
            "asset_type",
            "asset_id",
            "grantee_type",
            "grantee_id",
            name="uq_analysis_asset_shares_target_grantee",
        ),
        CheckConstraint("asset_type IN ('canvas', 'dashboard', 'report')", name="asset_type"),
        CheckConstraint("grantee_type IN ('employee', 'department', 'role', 'project')", name="grantee_type"),
        CheckConstraint(
            "grantee_type = 'department' OR include_descendants = false",
            name="include_descendants_only_department",
        ),
        CheckConstraint("can_view = true", name="can_view_must_be_true"),
        Index("ix_analysis_asset_shares_asset", "asset_type", "asset_id"),
        Index("ix_analysis_asset_shares_grantee", "grantee_type", "grantee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    asset_type: Mapped[str] = mapped_column(String(16), nullable=False)
    asset_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    grantee_type: Mapped[str] = mapped_column(String(16), nullable=False)
    grantee_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    include_descendants: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    can_view: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    can_interact: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    can_run: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    can_edit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    can_export: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    can_reshare: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    granted_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisCanvasCrdtDoc(TenantBase):
    """画布实时协同 CRDT 权威草稿文档快照与状态向量（BL-032C / ADR 0026）。"""

    __tablename__ = "analysis_canvas_crdt_docs"
    __table_args__ = (
        CheckConstraint("base_version >= 1", name="base_version_positive"),
        CheckConstraint("epoch >= 1", name="epoch_positive"),
        CheckConstraint("last_seq >= 0", name="last_seq_non_negative"),
        CheckConstraint("octet_length(snapshot_bytes) <= 4194304", name="snapshot_bytes_max_4m"),
        CheckConstraint("octet_length(state_vector) <= 65536", name="state_vector_max_64k"),
    )

    canvas_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
        primary_key=True,
    )
    base_version: Mapped[int] = mapped_column(Integer, nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    snapshot_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    state_vector: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AnalysisCanvasCrdtUpdate(TenantBase):
    """画布实时协同 CRDT 增量帧日志（仅保存服务端洁净重编码帧，BL-032C / ADR 0026）。"""

    __tablename__ = "analysis_canvas_crdt_updates"
    __table_args__ = (
        UniqueConstraint("canvas_id", "seq", name="uq_analysis_canvas_crdt_updates_canvas_seq"),
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint("epoch >= 1", name="epoch_positive"),
        CheckConstraint(
            "octet_length(update_bytes) >= 1 AND octet_length(update_bytes) <= 262144",
            name="update_bytes_bounded",
        ),
        Index("ix_analysis_canvas_crdt_updates_canvas_epoch_seq", "canvas_id", "epoch", "seq"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    canvas_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    update_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    author_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    author_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AnalysisCanvasWsTicket(TenantBase):
    """画布实时协同一次性 WebSocket 短效握手票据（TTL 30 秒，仅存 SHA-256，BL-032C / ADR 0026）。"""

    __tablename__ = "analysis_canvas_ws_tickets"
    __table_args__ = (
        UniqueConstraint("ticket_hash", name="uq_analysis_canvas_ws_tickets_ticket_hash"),
        CheckConstraint(
            "char_length(ticket_hash) = 64 AND ticket_hash ~ '^[0-9a-f]{64}$'",
            name="ticket_hash_hex64",
        ),
        CheckConstraint("session_version >= 1", name="session_version_positive"),
        CheckConstraint("base_version >= 1", name="base_version_positive"),
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        Index("ix_analysis_canvas_ws_tickets_canvas_expires", "canvas_id", "expires_at"),
        Index("ix_analysis_canvas_ws_tickets_expires", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    ticket_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    canvas_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
        nullable=False,
    )
    account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="CASCADE"),
        nullable=False,
    )
    session_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    session_version: Mapped[int] = mapped_column(Integer, nullable=False)
    base_version: Mapped[int] = mapped_column(Integer, nullable=False)
    can_edit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
