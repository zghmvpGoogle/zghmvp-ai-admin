"""分析报告、模板与租户品牌共享的受控图片绑定与样式底层辅助（无环底模）。

不注册为 AI 工具：仅作为 reports_service、report_templates_service、schedules_service、
shares_service 的无环共享依赖，严禁导入任何分析上层业务服务。
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import (
    AnalysisReportBrandSetting,
    AnalysisReportSnapshot,
)
from app.db.tenant.files import FileCategory, FileStatus, StoredFile
from app.modules.analysis import phase2_deliverables_schemas as dto
from app.modules.files import service as files_service

logger = logging.getLogger(__name__)

REPORT_IMAGE_OBJECT_TYPE = "analysis_report"
REPORT_TEMPLATE_OBJECT_TYPE = "analysis_report_template"
REPORT_BRAND_OBJECT_TYPE = "analysis_report_brand"
REPORT_BRAND_OBJECT_ID = "default"

_TEMPLATE_CONCLUSION_PLACEHOLDER = "（模板结论占位：请基于本次授权画布运行结果核对并填写结论）"
_INLINE_FIGURE_TAG_RE = re.compile(
    r"""<figure\b[^>]*data-rich-text-image=["']true["'][^>]*>[\s\S]*?</figure>""",
    re.IGNORECASE,
)


def parse_theme_preset(raw: str) -> dto.ReportBrandThemePreset:
    if raw == "executive":
        return "executive"
    if raw == "minimal":
        return "minimal"
    return "classic"


def extract_blocks_image_ids(blocks: Sequence[dto.ReportBlock]) -> list[UUID]:
    """提取报告块清单中全部受控图片文件编号（含独立 image 块与 text 块富文本受控插图）。"""
    found: list[UUID] = []
    for block in blocks:
        if block.block_type == "image" and block.image_file_id is not None:
            found.append(block.image_file_id)
        elif block.block_type == "text" and block.content:
            found.extend(dto.extract_text_block_inline_image_ids(block.content))
    return list(dict.fromkeys(found))


def extract_raw_blocks_image_ids(raw_blocks: Sequence[Mapping[str, Any]]) -> list[UUID]:
    """从持久化 JSONB 块数组中提取全部图片文件编号（用于快照保护与清理对账）。"""
    found: list[UUID] = []
    for raw in raw_blocks:
        if not isinstance(raw, Mapping):
            continue
        btype = raw.get("block_type")
        if btype == "image" and raw.get("image_file_id"):
            with contextlib.suppress(ValueError):
                found.append(UUID(str(raw["image_file_id"])))
        elif btype == "text" and isinstance(raw.get("content"), str):
            with contextlib.suppress(ValueError):
                found.extend(dto.extract_text_block_inline_image_ids(raw["content"]))
    return list(dict.fromkeys(found))


def extract_template_canvas_ids(raw_blocks: Sequence[Mapping[str, Any]]) -> list[UUID]:
    """提取模板块 JSON 中引用的去重画布编号列表（用于一致的撤权隐藏与依赖授权检查）。"""
    found: list[UUID] = []
    for raw in raw_blocks:
        if not isinstance(raw, Mapping) or raw.get("canvas_id") is None:
            continue
        with contextlib.suppress(ValueError):
            found.append(UUID(str(raw["canvas_id"])))
    return list(dict.fromkeys(found))


def sanitize_blocks_for_template(blocks: Sequence[dto.ReportBlock]) -> list[dto.ReportBlock]:
    """将分析报告块脱敏裁剪为纯结构模板块：
    - 仅保留画布数据块的结构、节点端口、参数与图表配置，清空原报告 evidence_note；
    - 剔除原报告私有图片块与富文本内嵌私有图片，严禁向模板受众默认扩散私有素材；
    - 剥离原报告 AI 结论中的数值发现正文与运行依据备注，替换为无数值占位提示，同时保留画布节点绑定结构。
    """
    sanitized: list[dto.ReportBlock] = []
    for block in blocks:
        if block.block_type == "image":
            continue
        if block.block_type == "text":
            cleaned_html = _INLINE_FIGURE_TAG_RE.sub("", block.content or "").strip()
            if not cleaned_html and not block.title:
                continue
            sanitized.append(
                dto.ReportBlock(
                    block_id=block.block_id,
                    block_type="text",
                    title=block.title,
                    content=cleaned_html or (f"<p>{block.title}</p>" if block.title else None),
                    evidence_note=None,
                )
            )
            continue
        if block.block_type == "ai_conclusion":
            sanitized.append(
                dto.ReportBlock(
                    block_id=block.block_id,
                    block_type="ai_conclusion",
                    title=block.title,
                    content=_TEMPLATE_CONCLUSION_PLACEHOLDER,
                    canvas_id=block.canvas_id,
                    node_id=block.node_id,
                    port=block.port,
                    parameters=dict(block.parameters),
                    conclusion_category=block.conclusion_category,
                    evidence_note=None,
                )
            )
            continue
        sanitized.append(
            dto.ReportBlock(
                block_id=block.block_id,
                block_type=block.block_type,
                title=block.title,
                canvas_id=block.canvas_id,
                node_id=block.node_id,
                port=block.port,
                parameters=dict(block.parameters),
                metric_column=block.metric_column,
                chart_config=dict(block.chart_config),
                evidence_note=None,
            )
        )
    return sanitized


def rewrite_blocks_image_ids(
    blocks: Sequence[dto.ReportBlock],
    mapping: Mapping[UUID, UUID],
) -> list[dto.ReportBlock]:
    """将块列表中的旧图片编号按映射替换为新克隆文件编号，保持块结构与富文本内容一致。"""
    if not mapping:
        return list(blocks)
    str_map = {str(old): str(new) for old, new in mapping.items()}
    rewritten: list[dto.ReportBlock] = []
    for block in blocks:
        if block.block_type == "image" and block.image_file_id is not None and block.image_file_id in mapping:
            rewritten.append(block.model_copy(update={"image_file_id": mapping[block.image_file_id]}))
        elif block.block_type == "text" and block.content:
            updated_html = block.content
            for old_s, new_s in str_map.items():
                updated_html = re.sub(re.escape(old_s), new_s, updated_html, flags=re.IGNORECASE)
            rewritten.append(block.model_copy(update={"content": updated_html}))
        else:
            rewritten.append(block)
    return rewritten


def cleanup_created_paths(paths: Sequence[Path]) -> None:
    for path in paths:
        try:
            if path.exists():
                path.unlink()
        except OSError as exc:
            logger.warning("事务回滚清理新克隆模板图片文件失败：error=%s", type(exc).__name__)


async def verify_template_owned_images_before_clone(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    template_id: UUID,
    file_ids: Sequence[UUID],
    storage_root: Path,
) -> None:
    """克隆模板自有图片前逐项核验 StoredFile 归属当前模板、状态为 BOUND、为允许图片类型且磁盘 SHA-256 完整。"""
    unique_ids = list(dict.fromkeys(file_ids))
    if not unique_ids:
        return
    sf_map = await files_service.get_stored_files_by_ids(db, unique_ids)
    for fid in unique_ids:
        sf = sf_map.get(fid)
        if (
            sf is None
            or sf.status != FileStatus.BOUND.value
            or sf.bound_object_type != REPORT_TEMPLATE_OBJECT_TYPE
            or sf.bound_object_id != str(template_id)
            or sf.extension.lower() not in files_service.INLINE_IMAGE_EXTENSIONS
        ):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "模板引用的受控图片归属校验失败或已失效，无法复制",
                detail={"file_id": str(fid), "reason": "template_image_ownership_invalid"},
            )
        await files_service.verify_and_resolve_bound_file_path(
            db,
            tenant_id=tenant_id,
            file_id=sf.id,
            object_type=REPORT_TEMPLATE_OBJECT_TYPE,
            object_id=str(template_id),
            storage_root=storage_root,
        )


async def sync_object_image_bindings(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    owner_account_id: UUID,
    object_type: str,
    object_id: str,
    desired_file_ids: Sequence[UUID],
    protected_file_ids: set[UUID],
    storage_root: Path,
    now: datetime,
) -> None:
    """校验并同步业务对象（报告/模板/品牌配置）的受控图片绑定关系。"""
    unique_desired = list(dict.fromkeys(desired_file_ids))
    existing_bound_rows = list(
        (
            await db.scalars(
                sa.select(StoredFile).where(
                    StoredFile.bound_object_type == object_type,
                    StoredFile.bound_object_id == object_id,
                    StoredFile.status == FileStatus.BOUND.value,
                )
            )
        ).all()
    )
    existing_bound_ids = {row.id for row in existing_bound_rows}

    to_bind: list[UUID] = []
    if unique_desired:
        rows_map = await files_service.get_stored_files_by_ids(db, unique_desired)
        for fid in unique_desired:
            sf = rows_map.get(fid)
            if sf is None:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "引用的图片文件不存在或不可用",
                    detail={"file_id": str(fid), "reason": "report_image_not_found"},
                )
            if sf.extension.lower() not in files_service.INLINE_IMAGE_EXTENSIONS:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "仅允许引用受控图片文件（PNG/JPG/JPEG/WEBP/GIF）",
                    detail={"file_id": str(fid), "reason": "report_image_invalid_type"},
                )
            if sf.status == FileStatus.BOUND.value:
                if sf.bound_object_type == object_type and sf.bound_object_id == object_id:
                    continue
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "不能跨对象直接引用他人或其他资产已绑定的图片文件",
                    detail={"file_id": str(fid), "reason": "report_image_cross_object_forbidden"},
                )
            if sf.status == FileStatus.STAGED.value:
                if sf.owner_account_id != owner_account_id:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "不能引用其他成员上传的暂存图片文件",
                        detail={"file_id": str(fid), "reason": "report_image_owner_mismatch"},
                    )
                to_bind.append(fid)
            else:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "引用的图片文件已删除或不可绑定",
                    detail={"file_id": str(fid), "reason": "report_image_unavailable"},
                )

    if to_bind:
        await files_service.bind_files(
            db,
            file_ids=to_bind,
            owner_account_id=owner_account_id,
            object_type=object_type,
            object_id=object_id,
            target_category=FileCategory.BUSINESS_ATTACHMENT,
            tenant_id=tenant_id,
            storage_root=storage_root,
            now=now,
        )

    desired_set = set(unique_desired)
    releasable = sorted(
        (fid for fid in existing_bound_ids if fid not in desired_set and fid not in protected_file_ids),
        key=str,
    )
    if releasable:
        await files_service.release_specific_files(
            db,
            file_ids=releasable,
            tenant_id=tenant_id,
            object_type=object_type,
            object_id=object_id,
            now=now,
        )


async def collect_snapshot_protected_brand_logo_ids(db: AsyncSession) -> set[UUID]:
    """收集全租户所有历史静态报告快照中冻结引用的品牌 Logo 文件编号，防止更新品牌 Logo 时破坏历史快照。"""
    rows = (await db.scalars(sa.select(AnalysisReportSnapshot.evidence_json))).all()
    protected: set[UUID] = set()
    for ev in rows:
        if not isinstance(ev, Mapping):
            continue
        brand = ev.get("brand_style")
        if isinstance(brand, Mapping) and brand.get("logo_file_id"):
            with contextlib.suppress(ValueError):
                protected.add(UUID(str(brand["logo_file_id"])))
    return protected


def row_to_brand_style(row: AnalysisReportBrandSetting | None) -> dto.ReportBrandStyle | None:
    if row is None:
        return None
    return dto.ReportBrandStyle(
        header_title=row.header_title,
        header_subtitle=row.header_subtitle,
        footer_text=row.footer_text,
        accent_color=row.accent_color,
        header_bg_color=row.header_bg_color,
        theme_preset=parse_theme_preset(row.theme_preset),
        logo_file_id=row.logo_file_id,
    )


async def load_effective_brand_style(
    db: AsyncSession,
    *,
    override_json: Mapping[str, Any] | None = None,
) -> dto.ReportBrandStyle | None:
    """加载租户生效的品牌样式，可选叠加模板级样式覆写。"""
    row = await db.get(AnalysisReportBrandSetting, 1)
    base = row_to_brand_style(row)
    if override_json and isinstance(override_json, Mapping) and any(v is not None for v in override_json.values()):
        merged = base.model_dump(mode="python") if base is not None else {}
        for key, val in override_json.items():
            if val is not None:
                merged[key] = val
        return dto.ReportBrandStyle.model_validate(merged)
    return base


__all__ = [
    "REPORT_BRAND_OBJECT_ID",
    "REPORT_BRAND_OBJECT_TYPE",
    "REPORT_IMAGE_OBJECT_TYPE",
    "REPORT_TEMPLATE_OBJECT_TYPE",
    "cleanup_created_paths",
    "collect_snapshot_protected_brand_logo_ids",
    "extract_blocks_image_ids",
    "extract_raw_blocks_image_ids",
    "extract_template_canvas_ids",
    "load_effective_brand_style",
    "parse_theme_preset",
    "rewrite_blocks_image_ids",
    "row_to_brand_style",
    "sanitize_blocks_for_template",
    "sync_object_image_bindings",
    "verify_template_owned_images_before_clone",
]
