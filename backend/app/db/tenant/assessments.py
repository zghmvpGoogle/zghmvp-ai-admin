"""租户考核方案、公式版本与指标人工确认记录 ORM 模型（租户库，v2 Pack 5）。"""

from datetime import datetime
from decimal import Decimal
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
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    desc,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class AssessmentSchemeStatus(StrEnum):
    """考核方案生命周期状态。"""

    ACTIVE = "active"
    ARCHIVED = "archived"


class AssessmentFormulaVersionStatus(StrEnum):
    """考核公式版本 6 步治理状态机。"""

    DRAFT = "draft"
    EXTRACTING = "extracting"
    PENDING_CONFIRMATION = "pending_confirmation"
    READY_FOR_APPROVAL = "ready_for_approval"
    PENDING_APPROVAL = "pending_approval"
    PUBLISHED = "published"
    SUPERSEDED = "superseded"


class AssessmentRunBatchStatus(StrEnum):
    """月度考核正式计算批次状态机。"""

    QUEUED = "queued"
    FETCHING = "fetching"
    VALIDATING = "validating"
    CALCULATING = "calculating"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class AssessmentScheme(TenantBase):
    """租户考核方案主表：按归属部门域与对象级协作者（assessment_scheme）双重隔离访问。"""

    __tablename__ = "assessment_schemes"
    __table_args__ = (
        UniqueConstraint("code", name="uq_assessment_schemes_code"),
        CheckConstraint("code ~ '^[a-z][a-z0-9_-]{1,31}$'", name="code_format"),
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 120", name="name_not_blank"),
        CheckConstraint(
            "description IS NULL OR (btrim(description) <> '' AND char_length(description) <= 500)",
            name="description_not_blank",
        ),
        CheckConstraint("status IN ('active', 'archived')", name="status"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("collaborators_version >= 1", name="collaborators_version_positive"),
        CheckConstraint(
            "fetch_sql IS NULL OR (btrim(fetch_sql) <> '' AND char_length(fetch_sql) <= 20000)",
            name="fetch_sql_not_blank",
        ),
        CheckConstraint(
            "(fetch_data_source_id IS NULL AND fetch_sql IS NULL) OR "
            "(fetch_data_source_id IS NOT NULL AND fetch_sql IS NOT NULL)",
            name="fetch_config_pair",
        ),
        Index("ix_assessment_schemes_department_id", "department_id"),
        Index("ix_assessment_schemes_owner_employee_id", "owner_employee_id"),
        Index("ix_assessment_schemes_status", "status"),
        Index("ix_assessment_schemes_fetch_data_source_id", "fetch_data_source_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    department_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    default_data_source_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenant_data_sources.id", ondelete="RESTRICT"),
        nullable=True,
    )
    fetch_data_source_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenant_data_sources.id", ondelete="RESTRICT"),
        nullable=True,
    )
    fetch_sql: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetch_config_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetch_config_updated_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AssessmentSchemeStatus.ACTIVE.value,
        server_default=text("'active'"),
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    # 协作者整表替换的乐观锁版本号，与方案主体 version 独立计数
    collaborators_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AssessmentFormulaVersion(TenantBase):
    """租户考核公式月度版本表：同一方案同一月份至多存在一个 published 生效版本，发布后永久不可修改。"""

    __tablename__ = "assessment_formula_versions"
    __table_args__ = (
        UniqueConstraint(
            "scheme_id",
            "effective_month",
            "version_no",
            name="uq_assessment_formula_versions_scheme_month_ver",
        ),
        Index(
            "uq_assessment_formula_versions_one_published",
            "scheme_id",
            "effective_month",
            unique=True,
            postgresql_where=text("status = 'published'"),
        ),
        Index("ix_assessment_formula_versions_scheme_month", "scheme_id", "effective_month"),
        Index("ix_assessment_formula_versions_status", "status"),
        CheckConstraint("effective_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'", name="effective_month_format"),
        CheckConstraint("version_no >= 1", name="version_no_positive"),
        CheckConstraint(
            "status IN ('draft', 'extracting', 'pending_confirmation', 'ready_for_approval', "
            "'pending_approval', 'published', 'superseded')",
            name="status",
        ),
        CheckConstraint(
            "definition_hash IS NULL OR definition_hash ~ '^[0-9a-f]{64}$'",
            name="definition_hash_hex64",
        ),
        CheckConstraint("jsonb_typeof(confirmed_metric_codes) = 'array'", name="confirmed_metric_codes_array"),
        CheckConstraint(
            "trial_passed_hash IS NULL OR trial_passed_hash ~ '^[0-9a-f]{64}$'",
            name="trial_passed_hash_hex64",
        ),
        CheckConstraint(
            "(trial_passed = false) OR "
            "(trial_passed_hash IS NOT NULL AND definition_hash IS NOT NULL AND trial_passed_hash = definition_hash)",
            name="trial_hash_consistency",
        ),
        CheckConstraint(
            "(status <> 'published') OR "
            "(formula_definition IS NOT NULL AND definition_hash IS NOT NULL "
            "AND published_at IS NOT NULL AND published_approval_id IS NOT NULL)",
            name="published_requires_payload",
        ),
        CheckConstraint("row_version >= 1", name="row_version_positive"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    scheme_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assessment_schemes.id", ondelete="RESTRICT"),
        nullable=False,
    )
    effective_month: Mapped[str] = mapped_column(String(7), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=AssessmentFormulaVersionStatus.DRAFT.value,
        server_default=text("'draft'"),
    )
    source_file_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stored_files.id", ondelete="RESTRICT"),
        nullable=True,
    )
    data_source_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenant_data_sources.id", ondelete="RESTRICT"),
        nullable=True,
    )
    formula_definition: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    definition_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_metric_codes: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    trial_passed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    trial_passed_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trial_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    extraction_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_approval_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    pending_approval_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    row_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    created_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AssessmentFormulaMetricConfirmation(TenantBase):
    """考核公式逐指标人工确认记录：将确认人、确认时间绑定至具体指标规范化哈希（防编辑后 TOCTOU）。"""

    __tablename__ = "assessment_formula_metric_confirmations"
    __table_args__ = (
        UniqueConstraint(
            "formula_version_id",
            "metric_code",
            name="uq_assessment_formula_metric_confirmations_ver_code",
        ),
        CheckConstraint("metric_code ~ '^[a-z][a-z0-9_]{0,62}$'", name="metric_code_format"),
        CheckConstraint("metric_hash ~ '^[0-9a-f]{64}$'", name="metric_hash_hex64"),
        Index("ix_assessment_formula_metric_confirmations_ver_id", "formula_version_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    formula_version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assessment_formula_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    metric_code: Mapped[str] = mapped_column(String(64), nullable=False)
    metric_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    confirmed_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class AssessmentRunBatch(TenantBase):
    """租户月度考核正式计算批次表：同一方案同一月份同时至多一个进行中批次，保留完整输入快照与问题清单。"""

    __tablename__ = "assessment_run_batches"
    __table_args__ = (
        UniqueConstraint("task_business_op_id", name="uq_assessment_run_batches_task_business_op_id"),
        Index(
            "uq_assessment_run_batches_one_in_progress",
            "scheme_id",
            "assessment_month",
            unique=True,
            postgresql_where=text("status IN ('queued', 'fetching', 'validating', 'calculating')"),
        ),
        Index(
            "uq_assessment_run_batches_one_current",
            "scheme_id",
            "assessment_month",
            unique=True,
            postgresql_where=text("is_current = true"),
        ),
        Index("ix_assessment_run_batches_scheme_month_created", "scheme_id", "assessment_month", "created_at"),
        Index("ix_assessment_run_batches_status_created", "status", "created_at"),
        Index("ix_assessment_run_batches_initiated_by", "initiated_by_employee_id"),
        CheckConstraint("assessment_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'", name="assessment_month_format"),
        CheckConstraint(
            "status IN ('queued', 'fetching', 'validating', 'calculating', 'succeeded', 'failed')",
            name="status",
        ),
        CheckConstraint("jsonb_typeof(fetch_config_snapshot) = 'object'", name="fetch_config_snapshot_object"),
        CheckConstraint("jsonb_typeof(stage_timings_ms) = 'object'", name="stage_timings_ms_object"),
        CheckConstraint("jsonb_typeof(validation_issues) = 'array'", name="validation_issues_array"),
        CheckConstraint(
            "input_snapshot_sha256 IS NULL OR input_snapshot_sha256 ~ '^[0-9a-f]{64}$'",
            name="input_snapshot_sha256_hex64",
        ),
        CheckConstraint(
            "input_row_count IS NULL OR input_row_count >= 0",
            name="input_row_count_non_negative",
        ),
        CheckConstraint(
            "is_current = false OR status = 'succeeded'",
            name="current_requires_succeeded",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    scheme_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assessment_schemes.id", ondelete="RESTRICT"),
        nullable=False,
    )
    assessment_month: Mapped[str] = mapped_column(String(7), nullable=False)
    formula_version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assessment_formula_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    fetch_config_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    input_snapshot_file_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stored_files.id", ondelete="RESTRICT"),
        nullable=True,
    )
    input_snapshot_storage_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    input_snapshot_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    input_row_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_baseline_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    initiated_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    task_business_op_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AssessmentRunBatchStatus.QUEUED.value,
        server_default=text("'queued'"),
    )
    stage_timings_ms: Mapped[dict[str, int]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    validation_issues: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_current: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class AssessmentResult(TenantBase):
    """租户月度考核正式计算结果表：固化计算时的员工姓名/工号/主部门，保存总分、排名与逐指标中间值。"""

    __tablename__ = "assessment_results"
    __table_args__ = (
        UniqueConstraint("batch_id", "employee_id", name="uq_assessment_results_batch_employee"),
        Index("ix_assessment_results_batch_dept", "batch_id", "department_id"),
        Index("ix_assessment_results_batch_score", "batch_id", desc("total_score")),
        Index("ix_assessment_results_batch_rank", "batch_id", "rank", "employee_no"),
        Index("ix_assessment_results_scheme_month_emp", "scheme_id", "assessment_month", "employee_id"),
        CheckConstraint("assessment_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'", name="assessment_month_format"),
        CheckConstraint("btrim(employee_no) <> '' AND char_length(employee_no) <= 64", name="employee_no_not_blank"),
        CheckConstraint(
            "btrim(employee_name) <> '' AND char_length(employee_name) <= 120",
            name="employee_name_not_blank",
        ),
        CheckConstraint(
            "btrim(department_name) <> '' AND char_length(department_name) <= 120",
            name="department_name_not_blank",
        ),
        CheckConstraint("rank >= 1", name="rank_positive"),
        CheckConstraint("department_rank >= 1", name="department_rank_positive"),
        CheckConstraint("jsonb_typeof(metric_details) = 'array'", name="metric_details_array"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    batch_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assessment_run_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    scheme_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assessment_schemes.id", ondelete="RESTRICT"),
        nullable=False,
    )
    assessment_month: Mapped[str] = mapped_column(String(7), nullable=False)
    formula_version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assessment_formula_versions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    employee_no: Mapped[str] = mapped_column(String(64), nullable=False)
    employee_name: Mapped[str] = mapped_column(String(120), nullable=False)
    department_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    department_name: Mapped[str] = mapped_column(String(120), nullable=False)
    total_score: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    department_rank: Mapped[int] = mapped_column(Integer, nullable=False)
    metric_details: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


__all__ = [
    "AssessmentFormulaMetricConfirmation",
    "AssessmentFormulaVersion",
    "AssessmentFormulaVersionStatus",
    "AssessmentResult",
    "AssessmentRunBatch",
    "AssessmentRunBatchStatus",
    "AssessmentScheme",
    "AssessmentSchemeStatus",
]
