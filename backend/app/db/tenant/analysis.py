from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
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
    """分析结果可复核导出格式枚举（ADR 0024 第六节与二期扩展格式）。"""

    XLSX = "xlsx"
    CSV = "csv"
    JSON = "json"
    PARQUET = "parquet"
    HTML = "html"
    MD = "md"
    CANVAS_JSON = "canvas_json"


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


class AnalysisProject(TenantBase):
    """分析项目：组织项目成员、项目内数据集与画布；project_id 为空时为独立分析。"""

    __tablename__ = "analysis_projects"
    __table_args__ = (
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 80", name="name_not_blank"),
        CheckConstraint("status IN ('active', 'archived')", name="status"),
        CheckConstraint("version >= 1", name="version_positive"),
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
        UniqueConstraint(
            "account_id",
            "employee_id",
            "canvas_id",
            name="uq_analysis_draft_owner_canvas",
            postgresql_nulls_not_distinct=True,
        ),
    )
    revision: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    account_id: Mapped[UUID]
    employee_id: Mapped[UUID] = mapped_column(ForeignKey("employees.id", ondelete="CASCADE"))
    canvas_id: Mapped[UUID | None] = mapped_column(ForeignKey("analysis_canvases.id", ondelete="CASCADE"))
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
            "export_format IN ('xlsx', 'csv', 'json', 'parquet', 'html', 'md', 'canvas_json')",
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
    rule_versions: Mapped[dict[str, int]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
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
    rule_versions: Mapped[dict[str, int]] = mapped_column(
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
