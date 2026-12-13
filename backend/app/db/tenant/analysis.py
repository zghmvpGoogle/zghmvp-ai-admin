from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.tenant.base import TenantBase


class AnalysisDataset(TenantBase):
    __tablename__ = "analysis_datasets"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(80))
    owner_employee_id: Mapped[UUID] = mapped_column(ForeignKey("employees.id", ondelete="RESTRICT"))
    source_id: Mapped[UUID | None] = mapped_column(ForeignKey("tenant_data_sources.id", ondelete="RESTRICT"))
    definition: Mapped[dict[str, Any]] = mapped_column(JSONB)
    version: Mapped[int] = mapped_column(default=1)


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
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(80))
    created_by: Mapped[UUID] = mapped_column(ForeignKey("employees.id", ondelete="RESTRICT"))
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
