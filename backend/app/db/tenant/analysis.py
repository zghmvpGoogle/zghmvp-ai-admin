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
    """分析结果可复核导出格式枚举（ADR 0024 第六节）。"""

    XLSX = "xlsx"
    CSV = "csv"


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
        CheckConstraint("export_format IN ('xlsx', 'csv')", name="export_format"),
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
