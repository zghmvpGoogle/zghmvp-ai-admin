"""可复用分析报告模板库与租户级品牌样式配置服务（Q46 / BL-031 / BL-009A）。

不注册为 AI 工具：报告模板持久化、品牌页眉/主题配置与受控图片生命周期绑定仅由显式工作区接口调用。
安全不变量：
1. 另存现有报告为模板须核验当前操作人的编辑与再次分享能力（can_edit & can_reshare）及所引画布再次分享权，
   且仅剥离保留章节结构、画布/节点/参数绑定，绝不扩散原报告业务数据、带值结论、运行依据及私有图片；
2. 模板列表、详情、图片下载、基于模板新建报告与定时调度统一按实时项目成员、画布读权与上游数据集依赖批量复核，
   任一权限撤销即立即隐藏或阻断；
3. 模板自有受控图片在克隆前逐项核验绑定归属与 SHA-256 完整性，事务失败时回滚并清理已落盘物理文件。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi.responses import Response
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    evaluate_project_access,
    evaluate_projects_access,
    load_employee_department_sets,
)
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.permissions import ANALYSIS_CANVAS_MANAGE, ANALYSIS_CANVAS_READ
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.core.settings import FileDeliveryMode
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisReport,
    AnalysisReportBrandSetting,
    AnalysisReportMode,
    AnalysisReportTemplate,
    AnalysisSchedule,
)
from app.db.tenant.files import FileCategory, FileStatus
from app.modules.analysis import phase2_deliverables_schemas as dto
from app.modules.analysis import reports_service
from app.modules.analysis.report_assets import (
    REPORT_BRAND_OBJECT_ID,
    REPORT_BRAND_OBJECT_TYPE,
    REPORT_IMAGE_OBJECT_TYPE,
    REPORT_TEMPLATE_OBJECT_TYPE,
    cleanup_created_paths,
    collect_snapshot_protected_brand_logo_ids,
    extract_blocks_image_ids,
    extract_raw_blocks_image_ids,
    extract_template_canvas_ids,
    load_effective_brand_style,
    parse_theme_preset,
    rewrite_blocks_image_ids,
    sanitize_blocks_for_template,
    sync_object_image_bindings,
    verify_template_owned_images_before_clone,
)
from app.modules.analysis.validation import (
    authorized_canvas_dependencies_batch,
    canvas_access,
    canvases_access_batch,
    has_permission,
    require_permission,
)
from app.modules.files import service as files_service

logger = logging.getLogger(__name__)


def _require_template_employee(ctx: TenantContext) -> tuple[UUID, UUID]:
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "报告模板与品牌配置仅供本租户员工使用")
    account_id = ctx.require_human_account_id("报告模板与品牌配置仅供员工使用")
    return account_id, ctx.employee_id


async def get_report_brand_settings(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
) -> dto.ReportBrandSettingItem:
    """读取租户级分析报告品牌页眉与主题样式配置。"""
    _require_template_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisReportBrandSetting, 1)
    can_edit = has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    if row is None:
        return dto.ReportBrandSettingItem(
            header_title=None,
            header_subtitle=None,
            footer_text=None,
            accent_color="#1D4ED8",
            header_bg_color="#F8FAFC",
            theme_preset="classic",
            logo_file_id=None,
            version=1,
            can_edit=can_edit,
            updated_at=None,
        )
    return dto.ReportBrandSettingItem(
        header_title=row.header_title,
        header_subtitle=row.header_subtitle,
        footer_text=row.footer_text,
        accent_color=row.accent_color,
        header_bg_color=row.header_bg_color,
        theme_preset=parse_theme_preset(row.theme_preset),
        logo_file_id=row.logo_file_id,
        version=row.version,
        can_edit=can_edit,
        updated_at=row.updated_at,
    )


async def update_report_brand_settings(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: dto.ReportBrandSettingUpdate,
    storage_root: Path,
    clock: UtcClock,
) -> dto.ReportBrandSettingItem:
    """更新租户级分析报告品牌样式与鉴权 Logo（乐观锁 + 历史快照 Logo 保护 + 审计）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_template_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    now = read_clock(clock)

    await db.execute(
        pg_insert(AnalysisReportBrandSetting)
        .values(
            id=1,
            version=1,
            updated_by_employee_id=employee_id,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[AnalysisReportBrandSetting.id])
    )
    row = await db.get(
        AnalysisReportBrandSetting,
        1,
        with_for_update=True,
        populate_existing=True,
    )
    if row is None:
        raise RuntimeError("租户分析报告品牌样式单例记录初始化失败")
    if row.version != payload.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "品牌样式配置已变更，请刷新后重试")

    protected_logos = await collect_snapshot_protected_brand_logo_ids(db)
    desired_logos = [payload.logo_file_id] if payload.logo_file_id is not None else []
    await sync_object_image_bindings(
        db,
        tenant_id=ctx.tenant_id,
        owner_account_id=account_id,
        object_type=REPORT_BRAND_OBJECT_TYPE,
        object_id=REPORT_BRAND_OBJECT_ID,
        desired_file_ids=desired_logos,
        protected_file_ids=protected_logos,
        storage_root=storage_root,
        now=now,
    )

    row.header_title = payload.header_title
    row.header_subtitle = payload.header_subtitle
    row.footer_text = payload.footer_text
    row.accent_color = payload.accent_color
    row.header_bg_color = payload.header_bg_color
    row.theme_preset = payload.theme_preset
    row.logo_file_id = payload.logo_file_id
    row.version += 1
    row.updated_by_employee_id = employee_id
    row.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_BRAND_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report_brand_settings",
        target_id=None,
        detail={
            "version": row.version,
            "theme_preset": row.theme_preset,
            "has_logo": row.logo_file_id is not None,
        },
    )
    result = dto.ReportBrandSettingItem(
        header_title=row.header_title,
        header_subtitle=row.header_subtitle,
        footer_text=row.footer_text,
        accent_color=row.accent_color,
        header_bg_color=row.header_bg_color,
        theme_preset=parse_theme_preset(row.theme_preset),
        logo_file_id=row.logo_file_id,
        version=row.version,
        can_edit=True,
        updated_at=now,
    )
    await db.commit()
    return result


async def download_report_brand_logo(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    file_id: UUID | None,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
) -> Response:
    """鉴权读取租户品牌 Logo（仅允许读取绑定到品牌配置的合法图片文件）。"""
    _require_template_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    target_id = file_id
    if target_id is None:
        setting = await db.get(AnalysisReportBrandSetting, 1)
        if setting is None or setting.logo_file_id is None:
            raise AppError(ErrorCode.NOT_FOUND, "品牌 Logo 尚未配置")
        target_id = setting.logo_file_id

    sf = await files_service.get_stored_file_by_id(db, target_id)
    if (
        sf is None
        or sf.status != FileStatus.BOUND.value
        or sf.bound_object_type != REPORT_BRAND_OBJECT_TYPE
        or sf.bound_object_id != REPORT_BRAND_OBJECT_ID
        or sf.extension.lower() not in files_service.INLINE_IMAGE_EXTENSIONS
    ):
        raise AppError(ErrorCode.NOT_FOUND, "品牌 Logo 不存在或不可访问")
    resp = await files_service.deliver(
        sf,
        tenant_id=ctx.tenant_id,
        storage_root=storage_root,
        delivery_mode=delivery_mode,
    )
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


def _to_template_item(row: AnalysisReportTemplate, *, can_edit: bool) -> dto.ReportTemplateItem:
    blocks = [dto.ReportBlock.model_validate(item) for item in (row.blocks_json or [])]
    raw_brand = row.brand_style_json or {}
    brand_style = (
        dto.ReportBrandStyle.model_validate(raw_brand)
        if isinstance(raw_brand, Mapping) and any(v is not None for v in raw_brand.values())
        else None
    )
    return dto.ReportTemplateItem(
        id=row.id,
        project_id=row.project_id,
        name=row.name,
        description=row.description,
        mode=AnalysisReportMode(row.mode),
        blocks=blocks,
        brand_style=brand_style,
        version=row.version,
        owner_employee_id=row.owner_employee_id,
        can_edit=can_edit,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def evaluate_templates_access_batch(
    ctx: TenantContext,
    db: AsyncSession,
    rows: Sequence[AnalysisReportTemplate],
) -> dict[UUID, tuple[bool, bool]]:
    """批量判定模板可见性与编辑权，强制串联校验全部引用画布的实时读权与上游数据集依赖授权（一致防撤权）。"""
    if not rows:
        return {}
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        return {r.id: (False, False) for r in rows}

    has_manage = has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    dept_sets = await load_employee_department_sets(db, employee_id=ctx.employee_id)
    proj_ids = {r.project_id for r in rows if r.project_id is not None}
    proj_map = (
        await evaluate_projects_access(db, ctx=ctx, project_ids=proj_ids, department_sets=dept_sets) if proj_ids else {}
    )

    ref_canvas_ids_by_tpl: dict[UUID, list[UUID]] = {
        r.id: extract_template_canvas_ids(r.blocks_json or []) for r in rows
    }
    all_ref_canvas_ids = sorted({cid for cids in ref_canvas_ids_by_tpl.values() for cid in cids})
    authorized_canvas_ids: set[UUID] = set()
    if all_ref_canvas_ids:
        canvas_rows = list(
            (await db.scalars(sa.select(AnalysisCanvas).where(AnalysisCanvas.id.in_(all_ref_canvas_ids)))).all()
        )
        if canvas_rows:
            c_access_map = await canvases_access_batch(
                ctx,
                db,
                canvas_rows,
                department_sets=dept_sets,
                prefetched_projects=proj_map,
            )
            readable_canvases = [c for c in canvas_rows if c_access_map[c.id].can_view]
            authorized_canvas_ids = await authorized_canvas_dependencies_batch(
                ctx,
                db,
                [(c.id, c.dataset_ids, c.project_id) for c in readable_canvases],
                department_sets=dept_sets,
            )

    results: dict[UUID, tuple[bool, bool]] = {}
    for row in rows:
        if row.project_id is not None:
            proj = proj_map.get(row.project_id)
            if proj is None or not proj.can_read:
                results[row.id] = (False, False)
                continue
            base_can_edit = bool(proj.can_edit_assets and has_manage)
        else:
            base_can_edit = has_manage

        req_cids = ref_canvas_ids_by_tpl[row.id]
        if req_cids and not all(cid in authorized_canvas_ids for cid in req_cids):
            results[row.id] = (False, False)
            continue
        results[row.id] = (True, base_can_edit)
    return results


async def evaluate_template_access(
    ctx: TenantContext,
    db: AsyncSession,
    row: AnalysisReportTemplate,
) -> tuple[bool, bool]:
    """判定当前用户对单份报告模板的 (can_read, can_edit)（含画布与上游依赖一致防撤权）。"""
    res = await evaluate_templates_access_batch(ctx, db, (row,))
    return res[row.id]


async def list_report_templates(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> dto.ReportTemplateList:
    """列出当前用户可见且所引画布/依赖均仍获准的可复用分析报告模板。"""
    _require_template_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if project_id is not None and standalone_only:
        raise AppError(ErrorCode.VALIDATION_FAILED, "不能同时按项目与独立模板筛选")
    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")

    stmt = sa.select(AnalysisReportTemplate).order_by(
        AnalysisReportTemplate.updated_at.desc(), AnalysisReportTemplate.id.asc()
    )
    if project_id is not None:
        stmt = stmt.where(AnalysisReportTemplate.project_id == project_id)
    elif standalone_only:
        stmt = stmt.where(AnalysisReportTemplate.project_id.is_(None))

    rows = list((await db.scalars(stmt)).all())
    access_map = await evaluate_templates_access_batch(ctx, db, rows)
    items: list[dto.ReportTemplateItem] = []
    for row in rows:
        can_read, can_edit = access_map[row.id]
        if not can_read:
            continue
        items.append(_to_template_item(row, can_edit=can_edit))

    return dto.ReportTemplateList(items=items, can_create=has_permission(ctx, ANALYSIS_CANVAS_MANAGE))


async def get_report_template(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    template_id: UUID,
) -> dto.ReportTemplateItem:
    """获取单份可复用分析报告模板详情（任一项目/画布/数据源权限撤销即返回 404）。"""
    _require_template_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisReportTemplate, template_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告模板不存在")
    can_read, can_edit = await evaluate_template_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告模板不存在")
    return _to_template_item(row, can_edit=can_edit)


async def download_report_template_image(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    template_id: UUID,
    file_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
) -> Response:
    """鉴权读取可复用报告模板自有图片（执行与列表/详情一致的实时防撤权复核与文件归属校验）。"""
    _require_template_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisReportTemplate, template_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告模板不存在")
    can_read, _ = await evaluate_template_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告模板不存在")

    ref_images = set(extract_raw_blocks_image_ids(row.blocks_json or []))
    if file_id not in ref_images:
        raise AppError(ErrorCode.NOT_FOUND, "报告模板未引用该图片")

    sf = await files_service.get_stored_file_by_id(db, file_id)
    if (
        sf is None
        or sf.status != FileStatus.BOUND.value
        or sf.bound_object_type != REPORT_TEMPLATE_OBJECT_TYPE
        or sf.bound_object_id != str(template_id)
        or sf.extension.lower() not in files_service.INLINE_IMAGE_EXTENSIONS
    ):
        raise AppError(ErrorCode.NOT_FOUND, "模板图片不存在或已失效")

    resp = await files_service.deliver(
        sf,
        tenant_id=ctx.tenant_id,
        storage_root=storage_root,
        delivery_mode=delivery_mode,
    )
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


async def _validate_template_brand_logo_ref(db: AsyncSession, brand_style: dto.ReportBrandStyle | None) -> None:
    if brand_style is None or brand_style.logo_file_id is None:
        return
    sf = await files_service.get_stored_file_by_id(db, brand_style.logo_file_id)
    if (
        sf is None
        or sf.status != FileStatus.BOUND.value
        or sf.bound_object_type != REPORT_BRAND_OBJECT_TYPE
        or sf.bound_object_id != REPORT_BRAND_OBJECT_ID
        or sf.extension.lower() not in files_service.INLINE_IMAGE_EXTENSIONS
    ):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "模板品牌样式引用的 Logo 文件无效，请先在租户品牌配置中上传并保存 Logo",
            detail={"file_id": str(brand_style.logo_file_id), "reason": "brand_logo_invalid"},
        )


async def _validate_template_canvases_for_sharing(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    blocks: Sequence[dto.ReportBlock],
    target_project_id: UUID | None,
) -> None:
    """校验保存/另存为模板时当前操作人对全部引用画布具备再次分享或项目编辑能力，防止通过模板扩大原分享范围。"""
    dept_sets = await load_employee_department_sets(db, employee_id=ctx.employee_id)
    cids = sorted({blk.canvas_id for blk in blocks if blk.canvas_id is not None})
    if not cids:
        return
    canvas_rows: list[AnalysisCanvas] = []
    for cid in cids:
        cv = await db.get(AnalysisCanvas, cid)
        if cv is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "报告模板引用了不存在的画布")
        cv_access = await canvas_access(ctx, db, cv)
        if not cv_access.can_view:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号无权访问模板引用的画布")
        same_project_member = (
            target_project_id is not None
            and cv.project_id == target_project_id
            and cv_access.via_project_role
            and cv_access.can_edit
        )
        if not cv_access.can_reshare and not same_project_member:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "当前账号缺少所引画布的再次分享权，禁止将该画布发布到可复用报告模板",
                detail={"canvas_id": str(cid), "reason": "template_canvas_reshare_denied"},
            )
        canvas_rows.append(cv)

    authorized_ids = await authorized_canvas_dependencies_batch(
        ctx,
        db,
        [(c.id, c.dataset_ids, c.project_id) for c in canvas_rows],
        department_sets=dept_sets,
    )
    if len(authorized_ids) != len(canvas_rows):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "模板引用画布的上游数据集授权不完整或已撤销，禁止保存为可复用模板",
            detail={"reason": "template_source_dependency_denied"},
        )


async def create_report_template(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: dto.ReportTemplateCreate,
    storage_root: Path,
    clock: UtcClock,
) -> dto.ReportTemplateChange:
    """新建可复用分析报告模板并校验画布再次分享权与模板图片绑定。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_template_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if payload.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许创建报告模板")

    await reports_service._validate_report_block_references(ctx, db, payload.blocks)
    await _validate_template_canvases_for_sharing(ctx, db, blocks=payload.blocks, target_project_id=payload.project_id)
    await _validate_template_brand_logo_ref(db, payload.brand_style)

    now = read_clock(clock)
    template_id = uuid4()
    brand_json = payload.brand_style.model_dump(mode="json") if payload.brand_style is not None else {}
    row = AnalysisReportTemplate(
        id=template_id,
        project_id=payload.project_id,
        name=payload.name.strip(),
        description=payload.description.strip() if payload.description else None,
        mode=payload.mode.value,
        blocks_json=[b.model_dump(mode="json") for b in payload.blocks],
        brand_style_json=brand_json,
        version=1,
        owner_employee_id=employee_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    await db.flush()

    image_ids = extract_blocks_image_ids(payload.blocks)
    if image_ids:
        await sync_object_image_bindings(
            db,
            tenant_id=ctx.tenant_id,
            owner_account_id=account_id,
            object_type=REPORT_TEMPLATE_OBJECT_TYPE,
            object_id=str(template_id),
            desired_file_ids=image_ids,
            protected_file_ids=set(),
            storage_root=storage_root,
            now=now,
        )

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_TEMPLATE_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report_template",
        target_id=row.id,
        detail={
            "report_template_id": str(row.id),
            "version": row.version,
            "operation": "create",
            "name": row.name,
        },
    )
    result = dto.ReportTemplateChange(id=row.id, version=row.version)
    await db.commit()
    return result


async def save_report_as_template(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    report_id: UUID,
    payload: dto.ReportTemplateFromReportCreate,
    storage_root: Path,
    clock: UtcClock,
) -> dto.ReportTemplateChange:
    """将现有分析报告的章节结构另存为可复用模板。

    严格防扩权：
    1. 核验调用人对原报告同时具备 can_view、can_edit 与 can_reshare，且对全部引用画布具备再次分享/同项目编辑权；
    2. 仅保留章节结构与画布/节点/参数绑定，自动剥离原报告私有图片、带值结论正文与运行依据备注，杜绝内容扩散。
    """
    _ = storage_root
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_template_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    report = await db.get(AnalysisReport, report_id)
    if report is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    caps = await reports_service.evaluate_report_capabilities(ctx, db, report)
    if not caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
    if not caps.can_edit or not caps.can_reshare:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "将分析报告另存为可复用模板需要同时具备报告编辑与再次分享权限",
            detail={"reason": "report_template_reshare_denied"},
        )
    if report.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=report.project_id)
        if not proj.can_read or not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许保存报告模板")

    raw_blocks = [dto.ReportBlock.model_validate(item) for item in (report.blocks_json or [])]
    template_blocks = sanitize_blocks_for_template(raw_blocks)
    dto._assert_write_blocks_ai_conclusion_binding(template_blocks)
    await reports_service._validate_report_block_references(ctx, db, template_blocks)
    await _validate_template_canvases_for_sharing(ctx, db, blocks=template_blocks, target_project_id=report.project_id)

    now = read_clock(clock)
    template_id = uuid4()
    brand_json: dict[str, Any] = {}
    if payload.include_brand_style:
        current_brand = await load_effective_brand_style(db)
        if current_brand is not None:
            brand_json = current_brand.model_dump(mode="json")

    row = AnalysisReportTemplate(
        id=template_id,
        project_id=report.project_id,
        name=payload.name.strip(),
        description=payload.description.strip() if payload.description else None,
        mode=report.mode,
        blocks_json=[b.model_dump(mode="json") for b in template_blocks],
        brand_style_json=brand_json,
        version=1,
        owner_employee_id=employee_id,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_TEMPLATE_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report_template",
        target_id=row.id,
        detail={
            "report_template_id": str(row.id),
            "version": row.version,
            "operation": "create_from_report",
            "name": row.name,
        },
    )
    result = dto.ReportTemplateChange(id=row.id, version=row.version)
    await db.commit()
    return result


async def update_report_template(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    template_id: UUID,
    payload: dto.ReportTemplateUpdate,
    storage_root: Path,
    clock: UtcClock,
) -> dto.ReportTemplateChange:
    """更新可复用分析报告模板（乐观锁 + 画布再分享校验 + 图片绑定同步 + 审计）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_template_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisReportTemplate, template_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告模板不存在")
    can_read, can_edit = await evaluate_template_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告模板不存在")
    if not can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色或项目归档状态不允许修改该报告模板")
    if row.version != payload.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析报告模板已变更，请刷新后重试")

    now = read_clock(clock)
    if payload.blocks is not None:
        await reports_service._validate_report_block_references(ctx, db, payload.blocks)
        await _validate_template_canvases_for_sharing(ctx, db, blocks=payload.blocks, target_project_id=row.project_id)
        await sync_object_image_bindings(
            db,
            tenant_id=ctx.tenant_id,
            owner_account_id=account_id,
            object_type=REPORT_TEMPLATE_OBJECT_TYPE,
            object_id=str(row.id),
            desired_file_ids=extract_blocks_image_ids(payload.blocks),
            protected_file_ids=set(),
            storage_root=storage_root,
            now=now,
        )
        row.blocks_json = [b.model_dump(mode="json") for b in payload.blocks]
    if payload.name is not None:
        row.name = payload.name.strip()
    if payload.description is not None:
        row.description = payload.description.strip() or None
    if payload.mode is not None:
        row.mode = payload.mode.value
    if payload.brand_style is not None:
        await _validate_template_brand_logo_ref(db, payload.brand_style)
        row.brand_style_json = payload.brand_style.model_dump(mode="json")

    row.version += 1
    row.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_TEMPLATE_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report_template",
        target_id=row.id,
        detail={
            "report_template_id": str(row.id),
            "version": row.version,
            "operation": "update",
            "name": row.name,
        },
    )
    result = dto.ReportTemplateChange(id=row.id, version=row.version)
    await db.commit()
    return result


async def delete_report_template(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    template_id: UUID,
    clock: UtcClock,
    version: int | None = None,
) -> dto.ReportTemplateDeleteResponse:
    """删除可复用报告模板（若仍被自动报告调度绑定则阻断删除，否则同步释放模板绑定图片）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_template_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisReportTemplate, template_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告模板不存在")
    can_read, can_edit = await evaluate_template_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告模板不存在")
    if not can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色或项目归档状态不允许删除该报告模板")
    if version is not None and row.version != version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析报告模板已变更，请刷新后重试")

    bound_schedule = await db.scalar(
        sa.select(AnalysisSchedule.id).where(AnalysisSchedule.report_template_id == row.id).limit(1)
    )
    if bound_schedule is not None:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "该报告模板仍被自动化调度引用，请先删除或调整对应调度后再删除模板",
            detail={"reason": "report_template_in_use", "schedule_id": str(bound_schedule)},
        )

    snap_name = row.name
    snap_version = row.version
    now = read_clock(clock)
    await files_service.release_bound_files(
        db,
        tenant_id=ctx.tenant_id,
        object_type=REPORT_TEMPLATE_OBJECT_TYPE,
        object_id=str(row.id),
        now=now,
    )
    await db.delete(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_TEMPLATE_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_report_template",
        target_id=template_id,
        detail={
            "report_template_id": str(template_id),
            "version": snap_version,
            "operation": "delete",
            "name": snap_name,
        },
    )
    await db.commit()
    return dto.ReportTemplateDeleteResponse(id=template_id)


async def create_report_from_template(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    template_id: UUID,
    payload: dto.ReportFromTemplateCreate,
    storage_root: Path,
    clock: UtcClock,
) -> dto.ReportChange:
    """基于可复用模板一键新建分析报告（一致防撤权 + 模板自有图片归属校验与失败清理 + 审计）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_template_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    template = await db.get(AnalysisReportTemplate, template_id)
    if template is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告模板不存在")
    can_read_tpl, _ = await evaluate_template_access(ctx, db, template)
    if not can_read_tpl:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告模板不存在")

    target_project_id = payload.project_id if payload.project_id is not None else template.project_id
    if target_project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=target_project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许创建分析报告")

    blocks = [dto.ReportBlock.model_validate(item) for item in (template.blocks_json or [])]
    dto._assert_write_blocks_ai_conclusion_binding(blocks)
    await reports_service._validate_report_block_references(ctx, db, blocks)

    now = read_clock(clock)
    new_report_id = uuid4()
    created_paths: list[Path] = []
    try:
        tpl_image_ids = extract_blocks_image_ids(blocks)
        if tpl_image_ids:
            await verify_template_owned_images_before_clone(
                db,
                tenant_id=ctx.tenant_id,
                template_id=template.id,
                file_ids=tpl_image_ids,
                storage_root=storage_root,
            )
            duplicated, created_paths = await files_service.duplicate_files(
                db,
                platform,
                tenant_id=ctx.tenant_id,
                file_ids=tpl_image_ids,
                owner_account_id=account_id,
                owner_employee_id=employee_id,
                object_type=REPORT_IMAGE_OBJECT_TYPE,
                object_id=str(new_report_id),
                category=FileCategory.BUSINESS_ATTACHMENT,
                storage_root=storage_root,
                now=now,
            )
            blocks = rewrite_blocks_image_ids(blocks, {old: sf.id for old, sf in duplicated.items()})

        resolved_mode = payload.mode or AnalysisReportMode(template.mode)
        row = AnalysisReport(
            id=new_report_id,
            project_id=target_project_id,
            title=payload.title.strip(),
            description=(payload.description.strip() if payload.description else template.description),
            mode=resolved_mode.value,
            blocks_json=[b.model_dump(mode="json") for b in blocks],
            canvas_ids=reports_service._extract_report_canvas_ids(blocks),
            latest_published_version=0,
            version=1,
            owner_employee_id=employee_id,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        await db.flush()

        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_REPORT_WRITE,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=account_id,
            actor_employee_id=employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_report",
            target_id=row.id,
            detail={
                "report_id": str(row.id),
                "version": row.version,
                "mode": row.mode,
                "operation": "create_from_template",
                "title": row.title,
            },
        )
        result = dto.ReportChange(id=row.id, version=row.version)
        await db.commit()
        return result
    except BaseException:
        if db.in_transaction():
            await db.rollback()
        if platform.in_transaction():
            await platform.rollback()
        cleanup_created_paths(created_paths)
        raise


__all__ = [
    "create_report_from_template",
    "create_report_template",
    "delete_report_template",
    "download_report_brand_logo",
    "download_report_template_image",
    "evaluate_template_access",
    "evaluate_templates_access_batch",
    "get_report_brand_settings",
    "get_report_template",
    "list_report_templates",
    "save_report_as_template",
    "update_report_brand_settings",
    "update_report_template",
]
