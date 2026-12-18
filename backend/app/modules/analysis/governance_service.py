"""独立分析资产租户管理员治理清单与受控所有权移交服务（BL-056 / ADR 0027）。

不注册为 AI 工具：本模块仅面向本租户有效内置租户管理员（tenant_admin）且具备对应分析管理权限码的显式治理入口，
不强加角色编辑等无关权限。

核心安全红线：
1. 严禁普通 ANALYSIS_DATASET_MANAGE / ANALYSIS_CANVAS_MANAGE 创作者、非内置自定义角色、排障会话或服务账号调用；
2. 治理清单严格仅输出非敏感元数据（类型、名称、版本、所有者状态、显式分享/策略计数、更新时间），
   绝不外露私有画布定义、SQL/Python、仪表盘布局、报告正文块或任何业务数据行；
3. 受控移交严格遵循 P→T 写守卫、目标在职员工校验、资产行锁与 expected_version 乐观锁（409 冲突保护），
   完整保留既有显式分享与数据集策略（不自动撤销旧授权、不隐式转授底层数据访问权），并写入 AUTHORIZATION 租户审计；
4. 独立画布移交前强制检查是否存在未发布的在线协同改动（存在即 409 阻断防丢草稿），
   移交同事务写入不可变版本快照并推进 CRDT 基线。
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_DATASET_MANAGE,
)
from app.auth.tenant_admins import is_active_tenant_admin
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.analysis import (
    AnalysisAssetShare,
    AnalysisCanvas,
    AnalysisDashboard,
    AnalysisDataset,
    AnalysisDatasetPolicy,
    AnalysisDerivedSnapshot,
    AnalysisFileBatch,
    AnalysisReport,
    AnalysisShareAssetType,
)
from app.db.tenant.employees import Employee, EmployeeType
from app.modules.analysis import governance_schemas as dto
from app.modules.analysis.dataset_meta import has_permission


def _require_human_governance_actor(ctx: TenantContext) -> tuple[UUID, UUID]:
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "独立资产治理与移交仅供本租户在职管理员使用")
    account_id = ctx.require_human_account_id("独立资产治理与移交仅供员工使用")
    return account_id, ctx.employee_id


async def _load_owner_status_map(
    db: AsyncSession,
    platform: AsyncSession,
    *,
    tenant_id: UUID,
    owner_employee_ids: set[UUID],
) -> dict[UUID, tuple[str | None, bool]]:
    """批量解析所有者姓名与本租户有效在职状态（员工 MEMBER 且平台账号/租户成员均为 ACTIVE）。"""
    if not owner_employee_ids:
        return {}
    emp_rows = (
        await db.execute(
            sa.select(Employee.id, Employee.display_name, Employee.account_id, Employee.employee_type).where(
                Employee.id.in_(owner_employee_ids)
            )
        )
    ).all()
    account_ids = {row[2] for row in emp_rows if row[2] is not None and row[3] == EmployeeType.MEMBER.value}
    active_accounts: set[UUID] = set()
    if account_ids:
        active_accounts = set(
            (
                await platform.scalars(
                    sa.select(TenantMembership.account_id)
                    .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                    .where(
                        TenantMembership.tenant_id == tenant_id,
                        TenantMembership.status == TenantMembershipStatus.ACTIVE,
                        PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                        TenantMembership.account_id.in_(account_ids),
                    )
                )
            ).all()
        )
    result: dict[UUID, tuple[str | None, bool]] = {}
    for emp_id, display_name, account_id, emp_type in emp_rows:
        is_active = emp_type == EmployeeType.MEMBER.value and account_id is not None and account_id in active_accounts
        result[emp_id] = (str(display_name) if display_name is not None else None, is_active)
    return result


async def _verify_target_active_member(
    db: AsyncSession,
    platform: AsyncSession,
    *,
    tenant_id: UUID,
    target_owner_employee_id: UUID,
) -> Employee:
    """严格在租户资产行锁前验证目标所有者为本租户在职有效人类成员（遵守 P→T 序）。"""
    target_emp = await db.get(Employee, target_owner_employee_id)
    if target_emp is None or target_emp.employee_type != EmployeeType.MEMBER.value or target_emp.account_id is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "目标所有者不是本租户有效在职员工")
    target_active = await platform.scalar(
        sa.select(TenantMembership.account_id)
        .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
        .where(
            TenantMembership.tenant_id == tenant_id,
            TenantMembership.account_id == target_emp.account_id,
            TenantMembership.status == TenantMembershipStatus.ACTIVE,
            PlatformAccount.status == PlatformAccountStatus.ACTIVE,
        )
        .limit(1)
    )
    if target_active is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "目标所有者账号或租户成员状态未激活，禁止移交")
    return target_emp


async def list_standalone_governance_datasets(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    asset_type: dto.StandaloneGovernanceDatasetType | None = None,
    owner_employee_id: UUID | None = None,
    keyword: str | None = None,
    limit: int = 50,
    clock: UtcClock = utc_now,
) -> dto.StandaloneGovernanceAssetListResponse:
    """租户管理员只读查询本租户独立私有文件集与派生集治理元数据清单。

    须具备有效内置 tenant_admin 与 analysis:dataset:manage。
    """
    _require_human_governance_actor(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    now = read_clock(clock)

    if not has_permission(ctx, ANALYSIS_DATASET_MANAGE) or not await is_active_tenant_admin(ctx, db, now=now):
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅有效租户管理员且具备数据集管理权限可执行独立数据集治理查询")

    target_types: set[dto.StandaloneGovernanceAssetType] = (
        {asset_type} if asset_type is not None else {"file_dataset", "derived_dataset"}
    )
    clean_keyword = keyword.strip().lower() if keyword and keyword.strip() else None
    clamped_limit = max(1, min(int(limit), 200))

    ds_stmt = sa.select(AnalysisDataset).where(AnalysisDataset.project_id.is_(None))
    if owner_employee_id is not None:
        ds_stmt = ds_stmt.where(AnalysisDataset.owner_employee_id == owner_employee_id)
    ds_rows = list((await db.scalars(ds_stmt)).all())

    filtered_ds: list[tuple[dto.StandaloneGovernanceAssetType, AnalysisDataset]] = []
    for ds in ds_rows:
        raw_kind = str((ds.definition or {}).get("kind", ""))
        mapped_type: dto.StandaloneGovernanceAssetType | None = None
        if raw_kind == "file":
            mapped_type = "file_dataset"
        elif raw_kind == "derived":
            mapped_type = "derived_dataset"
        if mapped_type is None or mapped_type not in target_types:
            continue
        if clean_keyword and clean_keyword not in ds.name.lower():
            continue
        filtered_ds.append((mapped_type, ds))

    ds_ids = [ds.id for _, ds in filtered_ds]
    policy_counts: dict[UUID, int] = {}
    ds_updated_map: dict[UUID, datetime] = {}
    if ds_ids:
        pol_rows = (
            await db.execute(
                sa.select(AnalysisDatasetPolicy.dataset_id, sa.func.count(AnalysisDatasetPolicy.id))
                .where(AnalysisDatasetPolicy.dataset_id.in_(ds_ids))
                .group_by(AnalysisDatasetPolicy.dataset_id)
            )
        ).all()
        policy_counts = {did: int(cnt) for did, cnt in pol_rows}

        file_ts_rows = (
            await db.execute(
                sa.select(AnalysisFileBatch.dataset_id, sa.func.max(AnalysisFileBatch.created_at))
                .where(AnalysisFileBatch.dataset_id.in_(ds_ids))
                .group_by(AnalysisFileBatch.dataset_id)
            )
        ).all()
        ds_updated_map = {did: max_ts for did, max_ts in file_ts_rows if isinstance(max_ts, datetime)}

        derived_ts_rows = (
            await db.execute(
                sa.select(AnalysisDerivedSnapshot.dataset_id, sa.func.max(AnalysisDerivedSnapshot.created_at))
                .where(AnalysisDerivedSnapshot.dataset_id.in_(ds_ids))
                .group_by(AnalysisDerivedSnapshot.dataset_id)
            )
        ).all()
        for did, max_ts in derived_ts_rows:
            if isinstance(max_ts, datetime):
                prev = ds_updated_map.get(did)
                if prev is None or max_ts > prev:
                    ds_updated_map[did] = max_ts

    raw_records: list[tuple[dto.StandaloneGovernanceAssetType, UUID, str, int, UUID | None, int, datetime | None]] = [
        (
            mapped_type,
            ds.id,
            ds.name,
            int(ds.version),
            ds.owner_employee_id,
            policy_counts.get(ds.id, 0),
            ds_updated_map.get(ds.id),
        )
        for mapped_type, ds in filtered_ds
    ]
    raw_records.sort(
        key=lambda item: (
            item[6] is not None,
            item[6].timestamp() if item[6] is not None else 0.0,
            item[0],
            str(item[1]),
        ),
        reverse=True,
    )
    total = len(raw_records)
    sliced = raw_records[:clamped_limit]

    owner_ids = {item[4] for item in sliced if item[4] is not None}
    owner_status = await _load_owner_status_map(db, platform, tenant_id=ctx.tenant_id, owner_employee_ids=owner_ids)

    items = [
        dto.StandaloneGovernanceAssetItem(
            asset_type=item[0],
            asset_id=item[1],
            name=item[2],
            version=item[3],
            owner_employee_id=item[4],
            owner_display_name=owner_status.get(item[4], (None, False))[0] if item[4] is not None else None,
            owner_active=owner_status.get(item[4], (None, False))[1] if item[4] is not None else False,
            share_or_policy_count=item[5],
            updated_at=item[6],
        )
        for item in sliced
    ]
    return dto.StandaloneGovernanceAssetListResponse(items=items, total=total)


async def list_standalone_governance_assets(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    asset_type: dto.StandaloneGovernanceCanvasAssetType | None = None,
    owner_employee_id: UUID | None = None,
    keyword: str | None = None,
    limit: int = 50,
    clock: UtcClock = utc_now,
) -> dto.StandaloneGovernanceAssetListResponse:
    """租户管理员只读查询本租户独立画布、仪表盘与报告治理元数据清单。

    须具备有效内置 tenant_admin 与 analysis:canvas:manage。
    """
    _require_human_governance_actor(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    now = read_clock(clock)

    if not has_permission(ctx, ANALYSIS_CANVAS_MANAGE) or not await is_active_tenant_admin(ctx, db, now=now):
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅有效租户管理员且具备画布管理权限可执行独立分析资产治理查询")

    target_types: set[dto.StandaloneGovernanceAssetType] = (
        {asset_type} if asset_type is not None else {"canvas", "dashboard", "report"}
    )
    clean_keyword = keyword.strip().lower() if keyword and keyword.strip() else None
    clamped_limit = max(1, min(int(limit), 200))

    share_lookup_pairs: list[tuple[str, UUID]] = []
    canvas_rows: list[AnalysisCanvas] = []
    dashboard_rows: list[AnalysisDashboard] = []
    report_rows: list[AnalysisReport] = []

    if "canvas" in target_types:
        cv_stmt = sa.select(AnalysisCanvas).where(AnalysisCanvas.project_id.is_(None))
        if owner_employee_id is not None:
            cv_stmt = cv_stmt.where(AnalysisCanvas.created_by == owner_employee_id)
        for cv in (await db.scalars(cv_stmt)).all():
            if clean_keyword and clean_keyword not in cv.name.lower():
                continue
            canvas_rows.append(cv)
            share_lookup_pairs.append((AnalysisShareAssetType.CANVAS.value, cv.id))

    if "dashboard" in target_types:
        dash_stmt = sa.select(AnalysisDashboard).where(AnalysisDashboard.project_id.is_(None))
        if owner_employee_id is not None:
            dash_stmt = dash_stmt.where(AnalysisDashboard.owner_employee_id == owner_employee_id)
        for dash in (await db.scalars(dash_stmt)).all():
            if clean_keyword and clean_keyword not in dash.name.lower():
                continue
            dashboard_rows.append(dash)
            share_lookup_pairs.append((AnalysisShareAssetType.DASHBOARD.value, dash.id))

    if "report" in target_types:
        rep_stmt = sa.select(AnalysisReport).where(AnalysisReport.project_id.is_(None))
        if owner_employee_id is not None:
            rep_stmt = rep_stmt.where(AnalysisReport.owner_employee_id == owner_employee_id)
        for rep in (await db.scalars(rep_stmt)).all():
            if clean_keyword and clean_keyword not in rep.title.lower():
                continue
            report_rows.append(rep)
            share_lookup_pairs.append((AnalysisShareAssetType.REPORT.value, rep.id))

    share_counts: dict[tuple[str, UUID], int] = {}
    if share_lookup_pairs:
        asset_ids_all = {aid for _, aid in share_lookup_pairs}
        share_rows = (
            await db.execute(
                sa.select(
                    AnalysisAssetShare.asset_type,
                    AnalysisAssetShare.asset_id,
                    sa.func.count(AnalysisAssetShare.id),
                )
                .where(AnalysisAssetShare.asset_id.in_(asset_ids_all))
                .group_by(AnalysisAssetShare.asset_type, AnalysisAssetShare.asset_id)
            )
        ).all()
        share_counts = {(str(atype), aid): int(cnt) for atype, aid, cnt in share_rows}

    raw_records: list[tuple[dto.StandaloneGovernanceAssetType, UUID, str, int, UUID | None, int, datetime | None]] = [
        (
            "canvas",
            cv.id,
            cv.name,
            int(cv.version),
            cv.created_by,
            share_counts.get((AnalysisShareAssetType.CANVAS.value, cv.id), 0),
            cv.updated_at,
        )
        for cv in canvas_rows
    ]
    raw_records.extend(
        (
            "dashboard",
            dash.id,
            dash.name,
            int(dash.version),
            dash.owner_employee_id,
            share_counts.get((AnalysisShareAssetType.DASHBOARD.value, dash.id), 0),
            dash.updated_at,
        )
        for dash in dashboard_rows
    )
    raw_records.extend(
        (
            "report",
            rep.id,
            rep.title,
            int(rep.version),
            rep.owner_employee_id,
            share_counts.get((AnalysisShareAssetType.REPORT.value, rep.id), 0),
            rep.updated_at,
        )
        for rep in report_rows
    )

    raw_records.sort(
        key=lambda item: (
            item[6] is not None,
            item[6].timestamp() if item[6] is not None else 0.0,
            item[0],
            str(item[1]),
        ),
        reverse=True,
    )
    total = len(raw_records)
    sliced = raw_records[:clamped_limit]

    owner_ids = {item[4] for item in sliced if item[4] is not None}
    owner_status = await _load_owner_status_map(db, platform, tenant_id=ctx.tenant_id, owner_employee_ids=owner_ids)

    items = [
        dto.StandaloneGovernanceAssetItem(
            asset_type=item[0],
            asset_id=item[1],
            name=item[2],
            version=item[3],
            owner_employee_id=item[4],
            owner_display_name=owner_status.get(item[4], (None, False))[0] if item[4] is not None else None,
            owner_active=owner_status.get(item[4], (None, False))[1] if item[4] is not None else False,
            share_or_policy_count=item[5],
            updated_at=item[6],
        )
        for item in sliced
    ]
    return dto.StandaloneGovernanceAssetListResponse(items=items, total=total)


async def transfer_standalone_dataset_owner(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    dataset_id: UUID,
    payload: dto.StandaloneAssetOwnershipTransferRequest,
    clock: UtcClock = utc_now,
) -> dto.StandaloneAssetOwnershipTransferResponse:
    """租户管理员受控移交独立私有文件集/派生集所有权（保留既有策略不自动撤销，新所有者获得策略维护权）。"""
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=ANALYSIS_DATASET_MANAGE,
            clock=clock,
        )
    ).ctx
    actor_account_id, actor_employee_id = _require_human_governance_actor(ctx)
    now = read_clock(clock)

    if not await is_active_tenant_admin(ctx, db, now=now):
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅有效租户管理员可执行独立数据集所有权移交")

    target_emp = await _verify_target_active_member(
        db,
        platform,
        tenant_id=ctx.tenant_id,
        target_owner_employee_id=payload.target_owner_employee_id,
    )

    ds = await db.get(AnalysisDataset, dataset_id, with_for_update=True)
    if ds is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    raw_kind = str((ds.definition or {}).get("kind", ""))
    if raw_kind == "file":
        resolved_type: dto.StandaloneGovernanceAssetType = "file_dataset"
    elif raw_kind == "derived":
        resolved_type = "derived_dataset"
    else:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "仅独立持久文件数据集与独立派生数据集支持受控所有权移交",
        )
    if ds.project_id is not None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "项目内数据集请通过项目成员与负责人机制管理，不支持独立资产移交",
        )
    previous_version = int(ds.version)
    if previous_version != payload.expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "数据集版本已变更，请刷新后重试")
    previous_owner_id = ds.owner_employee_id
    if previous_owner_id == target_emp.id:
        raise AppError(ErrorCode.VALIDATION_FAILED, "目标员工已是该数据集当前所有者")

    asset_name = ds.name
    ds.owner_employee_id = target_emp.id
    ds.version = previous_version + 1
    new_version = int(ds.version)
    target_emp_id = target_emp.id
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_ASSET_OWNERSHIP_TRANSFER,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=actor_employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type=f"analysis_{resolved_type}",
        target_id=dataset_id,
        detail={
            "asset_type": resolved_type,
            "asset_id": str(dataset_id),
            "asset_name": asset_name,
            "previous_owner_employee_id": str(previous_owner_id) if previous_owner_id is not None else None,
            "new_owner_employee_id": str(target_emp_id),
            "previous_version": previous_version,
            "new_version": new_version,
            "reason": payload.reason,
        },
    )
    await db.commit()
    if platform.in_transaction():
        await platform.rollback()

    return dto.StandaloneAssetOwnershipTransferResponse(
        asset_type=resolved_type,
        asset_id=dataset_id,
        name=asset_name,
        previous_owner_employee_id=previous_owner_id,
        new_owner_employee_id=target_emp_id,
        version=new_version,
        transferred_at=now,
    )


async def transfer_standalone_asset_owner(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    asset_type: dto.StandaloneGovernanceCanvasAssetType,
    asset_id: UUID,
    payload: dto.StandaloneAssetOwnershipTransferRequest,
    clock: UtcClock = utc_now,
) -> dto.StandaloneAssetOwnershipTransferResponse:
    """租户管理员受控移交独立画布、仪表盘或报告所有权（画布移交防丢未发布协同草稿并原子写快照与推进 CRDT 基线）。"""
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=ANALYSIS_CANVAS_MANAGE,
            clock=clock,
        )
    ).ctx
    actor_account_id, actor_employee_id = _require_human_governance_actor(ctx)
    now = read_clock(clock)

    if not await is_active_tenant_admin(ctx, db, now=now):
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅有效租户管理员可执行独立分析资产所有权移交")

    target_emp = await _verify_target_active_member(
        db,
        platform,
        tenant_id=ctx.tenant_id,
        target_owner_employee_id=payload.target_owner_employee_id,
    )

    previous_owner_id: UUID | None
    asset_name: str
    previous_version: int
    new_version: int
    crdt_baseline: tuple[int, int] | None = None

    if asset_type == "canvas":
        from app.modules.analysis.crdt_service import (
            advance_canvas_crdt_baseline_in_tx,
            has_unpublished_crdt_edits_locked,
        )
        from app.modules.analysis.versions_service import record_canvas_version_snapshot

        cv = await db.get(AnalysisCanvas, asset_id, with_for_update=True)
        if cv is None:
            raise AppError(ErrorCode.NOT_FOUND, "画布不存在")
        if cv.project_id is not None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "项目内画布请通过项目成员与负责人机制管理，不支持独立资产移交",
            )
        previous_version = int(cv.version)
        if previous_version != payload.expected_version:
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布版本已变更，请刷新后重试")
        previous_owner_id = cv.created_by
        if previous_owner_id == target_emp.id:
            raise AppError(ErrorCode.VALIDATION_FAILED, "目标员工已是该画布当前所有者")
        if await has_unpublished_crdt_edits_locked(db, cv):
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "画布存在尚未发布的在线协同改动，请先保存或丢弃协同草稿后再移交所有权",
                detail={"reason": "unpublished_crdt_draft"},
            )
        asset_name = cv.name
        cv.created_by = target_emp.id
        cv.version = previous_version + 1
        cv.updated_at = now
        new_version = int(cv.version)
        await db.flush()
        await record_canvas_version_snapshot(
            db,
            canvas=cv,
            actor_employee_id=actor_employee_id,
            note=f"所有权移交：{payload.reason}",
            created_at=now,
        )
        crdt_baseline = await advance_canvas_crdt_baseline_in_tx(db, cv, now=now)
    elif asset_type == "dashboard":
        dash = await db.get(AnalysisDashboard, asset_id, with_for_update=True)
        if dash is None:
            raise AppError(ErrorCode.NOT_FOUND, "分析仪表盘不存在")
        if dash.project_id is not None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "项目内仪表盘请通过项目成员与负责人机制管理，不支持独立资产移交",
            )
        previous_version = int(dash.version)
        if previous_version != payload.expected_version:
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析仪表盘版本已变更，请刷新后重试")
        previous_owner_id = dash.owner_employee_id
        if previous_owner_id == target_emp.id:
            raise AppError(ErrorCode.VALIDATION_FAILED, "目标员工已是该仪表盘当前所有者")
        asset_name = dash.name
        dash.owner_employee_id = target_emp.id
        dash.version = previous_version + 1
        dash.updated_at = now
        new_version = int(dash.version)
    else:
        rep = await db.get(AnalysisReport, asset_id, with_for_update=True)
        if rep is None:
            raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
        if rep.project_id is not None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "项目内分析报告请通过项目成员与负责人机制管理，不支持独立资产移交",
            )
        previous_version = int(rep.version)
        if previous_version != payload.expected_version:
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析报告版本已变更，请刷新后重试")
        previous_owner_id = rep.owner_employee_id
        if previous_owner_id == target_emp.id:
            raise AppError(ErrorCode.VALIDATION_FAILED, "目标员工已是该分析报告当前所有者")
        asset_name = rep.title
        rep.owner_employee_id = target_emp.id
        rep.version = previous_version + 1
        rep.updated_at = now
        new_version = int(rep.version)

    target_emp_id = target_emp.id
    await db.flush()
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_ASSET_OWNERSHIP_TRANSFER,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=actor_employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type=f"analysis_{asset_type}",
        target_id=asset_id,
        detail={
            "asset_type": asset_type,
            "asset_id": str(asset_id),
            "asset_name": asset_name,
            "previous_owner_employee_id": str(previous_owner_id) if previous_owner_id is not None else None,
            "new_owner_employee_id": str(target_emp_id),
            "previous_version": previous_version,
            "new_version": new_version,
            "reason": payload.reason,
        },
    )
    await db.commit()
    if platform.in_transaction():
        await platform.rollback()

    if asset_type == "canvas":
        from app.modules.analysis.crdt_service import (
            notify_canvas_crdt_baseline_changed,
            notify_canvas_crdt_recheck,
        )

        if crdt_baseline is not None:
            await notify_canvas_crdt_baseline_changed(
                platform,
                tenant_id=ctx.tenant_id,
                canvas_id=asset_id,
                epoch=crdt_baseline[0],
                base_version=crdt_baseline[1],
                reason="owner_transferred",
            )
        await notify_canvas_crdt_recheck(platform, tenant_id=ctx.tenant_id, canvas_id=asset_id)

    return dto.StandaloneAssetOwnershipTransferResponse(
        asset_type=asset_type,
        asset_id=asset_id,
        name=asset_name,
        previous_owner_employee_id=previous_owner_id,
        new_owner_employee_id=target_emp_id,
        version=new_version,
        transferred_at=now,
    )


__all__ = [
    "list_standalone_governance_assets",
    "list_standalone_governance_datasets",
    "transfer_standalone_asset_owner",
    "transfer_standalone_dataset_owner",
]
