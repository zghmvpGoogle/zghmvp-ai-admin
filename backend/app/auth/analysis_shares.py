"""分析资产细粒度内部分享统一判定与写入底座（Q47 / BL-020）。

底座模块：仅依赖 app.auth、app.core.errors 与 app.db.tenant，严禁导入任何业务模块。
不注册为 AI 工具：资产内部分享判定、反提权校验与持久化写入仅供分析业务服务层调用。

核心不变量：
1. 资产分享仅控制画布/仪表盘/报告本身的操作边界，绝不转授任何底层数据源或数据集的访问权限；
2. 覆盖四类主体（employee / department[含可选下级] / role[含生效期与父角色继承] / project）与六项细粒度能力
   （view / interact / run / edit / export / reshare）；
3. 再次分享者严格受本人有效能力上限约束：不得为自己加权、不得超出本人权限转授他人、不得篡改或删除他人授予条目；
4. 不改变既有 BL-056 全局管理权限（ANALYSIS_*_MANAGE）语义，排障会话一律拒绝。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import ColumnElement, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.analysis_access import list_accessible_project_ids
from app.auth.authorization import TenantContext
from app.auth.object_access import load_employee_department_sets
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import (
    AnalysisAssetShare,
    AnalysisProject,
    AnalysisProjectMember,
    AnalysisShareAssetType,
    AnalysisShareGranteeType,
)
from app.db.tenant.departments import DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeDepartment
from app.db.tenant.object_grants import ObjectGrantGranteeType
from app.db.tenant.rbac import EmployeeRoleAssignment, Role

CAPABILITY_FIELDS: tuple[tuple[str, str], ...] = (
    ("can_view", "查看"),
    ("can_interact", "交互"),
    ("can_run", "运行"),
    ("can_edit", "编辑"),
    ("can_export", "导出"),
    ("can_reshare", "再次分享"),
)


@dataclass(frozen=True, slots=True)
class AssetCapabilities:
    """单个分析资产（画布 / 仪表盘 / 报告）的细粒度有效访问能力。"""

    can_view: bool
    can_interact: bool
    can_run: bool
    can_edit: bool
    can_export: bool
    can_reshare: bool
    is_owner: bool
    via_manage_permission: bool
    via_project_role: bool = False
    via_internal_share: bool = False


DENIED_ASSET_CAPABILITIES = AssetCapabilities(
    can_view=False,
    can_interact=False,
    can_run=False,
    can_edit=False,
    can_export=False,
    can_reshare=False,
    is_owner=False,
    via_manage_permission=False,
    via_project_role=False,
    via_internal_share=False,
)


@dataclass(frozen=True, slots=True)
class AssetShareSpec:
    """写入 analysis_asset_shares 时的规范化分享条目。"""

    grantee_type: AnalysisShareGranteeType
    grantee_id: UUID
    include_descendants: bool = False
    can_view: bool = True
    can_interact: bool = False
    can_run: bool = False
    can_edit: bool = False
    can_export: bool = False
    can_reshare: bool = False


@dataclass(frozen=True, slots=True)
class SubjectMemberships:
    """当前租户主体的全量成员身份集合（员工 / 部门含祖先 / 生效角色含父角色 / 可读项目）。"""

    employee_id: UUID
    direct_depts: frozenset[UUID]
    ancestor_depts: frozenset[UUID]
    active_role_ids: frozenset[UUID]
    accessible_project_ids: frozenset[UUID]


def merge_capabilities(
    base: AssetCapabilities,
    shared: AssetCapabilities,
    *,
    project_archived: bool = False,
) -> AssetCapabilities:
    """合并基础归属/角色能力与内部分享能力。

    安全红线：
    1. 项目成员的项目角色为项目内资产硬上限（`via_project_role=True` 时，既有/叠加的内部分享不得越过项目角色上限）；
    2. 非项目成员可通过显式跨项目/外部内部分享获得对应资产能力；
    3. 归档项目内资产对任何主体均严禁编辑与再次分享。
    """
    if base.via_project_role:
        if not base.can_view:
            return DENIED_ASSET_CAPABILITIES
        return AssetCapabilities(
            can_view=True,
            can_interact=base.can_interact,
            can_run=base.can_run,
            can_edit=base.can_edit and not project_archived,
            can_export=base.can_export,
            can_reshare=base.can_reshare and not project_archived,
            is_owner=base.is_owner,
            via_manage_permission=base.via_manage_permission,
            via_project_role=True,
            via_internal_share=False,
        )
    can_view = base.can_view or shared.can_view
    if not can_view:
        return DENIED_ASSET_CAPABILITIES
    can_edit = (base.can_edit or shared.can_edit) and not project_archived
    can_reshare = (base.can_reshare or shared.can_reshare) and not project_archived
    return AssetCapabilities(
        can_view=True,
        can_interact=base.can_interact or shared.can_interact,
        can_run=base.can_run or shared.can_run,
        can_edit=can_edit,
        can_export=base.can_export or shared.can_export,
        can_reshare=can_reshare,
        is_owner=base.is_owner,
        via_manage_permission=base.via_manage_permission,
        via_project_role=False,
        via_internal_share=base.via_internal_share or shared.can_view,
    )


async def load_active_role_ids(
    db: AsyncSession,
    *,
    employee_id: UUID,
    now: datetime,
) -> set[UUID]:
    """加载员工当前未过期的角色编号集合，并沿 Role.parent_role_id 向上展开继承角色（带环保护）。"""
    direct_roles = set(
        (
            await db.scalars(
                select(EmployeeRoleAssignment.role_id).where(
                    EmployeeRoleAssignment.employee_id == employee_id,
                    or_(
                        EmployeeRoleAssignment.expires_at.is_(None),
                        EmployeeRoleAssignment.expires_at > now,
                    ),
                )
            )
        ).all()
    )
    if not direct_roles:
        return set()
    parent_map = dict((await db.execute(select(Role.id, Role.parent_role_id))).all())
    resolved: set[UUID] = set()
    for role_id in direct_roles:
        if role_id not in parent_map:
            continue
        cur: UUID | None = role_id
        depth = 0
        while cur is not None and cur not in resolved and depth < 32:
            resolved.add(cur)
            cur = parent_map.get(cur)
            depth += 1
    return resolved


async def load_subject_memberships(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    now: datetime | None = None,
    department_sets: tuple[set[UUID], set[UUID]] | None = None,
) -> SubjectMemberships:
    """一次查询加载当前主体的部门、有效角色与可达项目身份集合。"""
    if ctx.is_support_session:
        return SubjectMemberships(
            employee_id=ctx.employee_id,
            direct_depts=frozenset(),
            ancestor_depts=frozenset(),
            active_role_ids=frozenset(),
            accessible_project_ids=frozenset(),
        )
    effective_now = now or datetime.now(UTC)
    direct_depts, ancestor_depts = (
        department_sets
        if department_sets is not None
        else await load_employee_department_sets(db, employee_id=ctx.employee_id)
    )
    active_roles = await load_active_role_ids(db, employee_id=ctx.employee_id, now=effective_now)
    project_ids = await list_accessible_project_ids(db, ctx=ctx, department_sets=(direct_depts, ancestor_depts))
    return SubjectMemberships(
        employee_id=ctx.employee_id,
        direct_depts=frozenset(direct_depts),
        ancestor_depts=frozenset(ancestor_depts),
        active_role_ids=frozenset(active_roles),
        accessible_project_ids=frozenset(project_ids),
    )


def _build_share_match_clauses(memberships: SubjectMemberships) -> list[ColumnElement[bool]]:
    clauses: list[ColumnElement[bool]] = [
        (AnalysisAssetShare.grantee_type == AnalysisShareGranteeType.EMPLOYEE.value)
        & (AnalysisAssetShare.grantee_id == memberships.employee_id)
    ]
    if memberships.direct_depts:
        clauses.append(
            (AnalysisAssetShare.grantee_type == AnalysisShareGranteeType.DEPARTMENT.value)
            & (AnalysisAssetShare.include_descendants.is_(False))
            & (AnalysisAssetShare.grantee_id.in_(memberships.direct_depts))
        )
    if memberships.ancestor_depts:
        clauses.append(
            (AnalysisAssetShare.grantee_type == AnalysisShareGranteeType.DEPARTMENT.value)
            & (AnalysisAssetShare.include_descendants.is_(True))
            & (AnalysisAssetShare.grantee_id.in_(memberships.ancestor_depts))
        )
    if memberships.active_role_ids:
        clauses.append(
            (AnalysisAssetShare.grantee_type == AnalysisShareGranteeType.ROLE.value)
            & (AnalysisAssetShare.grantee_id.in_(memberships.active_role_ids))
        )
    if memberships.accessible_project_ids:
        clauses.append(
            (AnalysisAssetShare.grantee_type == AnalysisShareGranteeType.PROJECT.value)
            & (AnalysisAssetShare.grantee_id.in_(memberships.accessible_project_ids))
        )
    return clauses


def subject_matches_memberships(
    grantee_type: AnalysisShareGranteeType,
    grantee_id: UUID,
    include_descendants: bool,
    memberships: SubjectMemberships,
) -> bool:
    """判定指定分享主体是否命中当前成员（用户本人、直接/祖先部门、生效角色含继承、可达项目）。"""
    if grantee_type is AnalysisShareGranteeType.EMPLOYEE:
        return grantee_id == memberships.employee_id
    if grantee_type is AnalysisShareGranteeType.DEPARTMENT:
        return grantee_id in (memberships.ancestor_depts if include_descendants else memberships.direct_depts)
    if grantee_type is AnalysisShareGranteeType.ROLE:
        return grantee_id in memberships.active_role_ids
    if grantee_type is AnalysisShareGranteeType.PROJECT:
        return grantee_id in memberships.accessible_project_ids
    return False


async def evaluate_internal_shares_batch(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    asset_type: AnalysisShareAssetType,
    asset_ids: Iterable[UUID],
    now: datetime | None = None,
    memberships: SubjectMemberships | None = None,
    department_sets: tuple[set[UUID], set[UUID]] | None = None,
) -> dict[UUID, AssetCapabilities]:
    """批量判定当前租户主体经内部分享表获得的资产操作能力（多条命中取并集 OR；绝不凭本人创建条目自我续权）。"""
    unique_ids = list(dict.fromkeys(asset_ids))
    if not unique_ids:
        return {}
    if ctx.is_support_session:
        return dict.fromkeys(unique_ids, DENIED_ASSET_CAPABILITIES)

    subject = (
        memberships
        if memberships is not None
        else await load_subject_memberships(db, ctx=ctx, now=now, department_sets=department_sets)
    )
    clauses = _build_share_match_clauses(subject)
    rows = (
        await db.scalars(
            select(AnalysisAssetShare).where(
                AnalysisAssetShare.asset_type == asset_type.value,
                AnalysisAssetShare.asset_id.in_(unique_ids),
                # 纵深防御：本人创建的分享条目绝不反向授予本人访问权，根除经由部门/角色/项目间接自我续权。
                AnalysisAssetShare.granted_by_employee_id != ctx.employee_id,
                or_(*clauses),
            )
        )
    ).all()

    grouped: dict[UUID, list[AnalysisAssetShare]] = {}
    for row in rows:
        grouped.setdefault(row.asset_id, []).append(row)

    results: dict[UUID, AssetCapabilities] = {}
    for aid in unique_ids:
        matched = grouped.get(aid)
        if not matched:
            results[aid] = DENIED_ASSET_CAPABILITIES
            continue
        results[aid] = AssetCapabilities(
            can_view=any(r.can_view for r in matched),
            can_interact=any(r.can_interact for r in matched),
            can_run=any(r.can_run for r in matched),
            can_edit=any(r.can_edit for r in matched),
            can_export=any(r.can_export for r in matched),
            can_reshare=any(r.can_reshare for r in matched),
            is_owner=False,
            via_manage_permission=False,
            via_project_role=False,
            via_internal_share=True,
        )
    return results


async def evaluate_internal_share(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    asset_type: AnalysisShareAssetType,
    asset_id: UUID,
    now: datetime | None = None,
    memberships: SubjectMemberships | None = None,
) -> AssetCapabilities:
    res = await evaluate_internal_shares_batch(
        db,
        ctx=ctx,
        asset_type=asset_type,
        asset_ids=(asset_id,),
        now=now,
        memberships=memberships,
    )
    return res[asset_id]


def _spec_tuple(
    *,
    include_descendants: bool,
    can_view: bool,
    can_interact: bool,
    can_run: bool,
    can_edit: bool,
    can_export: bool,
    can_reshare: bool,
) -> tuple[bool, bool, bool, bool, bool, bool, bool]:
    return (
        bool(include_descendants),
        bool(can_view),
        bool(can_interact),
        bool(can_run),
        bool(can_edit),
        bool(can_export),
        bool(can_reshare),
    )


def validate_reshare_mutation(
    *,
    caller_employee_id: UUID,
    caller_caps: AssetCapabilities,
    caller_memberships: SubjectMemberships,
    can_manage_all_entries: bool,
    existing_rows: Sequence[AnalysisAssetShare],
    incoming_specs: Sequence[AssetShareSpec],
) -> list[AssetShareSpec]:
    """严格校验内部分享变更请求：去重校验、强制 can_view=True 与再次分享反提权/防越权保护。"""
    deduped: dict[tuple[AnalysisShareGranteeType, UUID], AssetShareSpec] = {}
    for spec in incoming_specs:
        if not spec.can_view:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "内部分享条目必须至少包含查看（can_view）权限",
                detail={"reason": "share_requires_view"},
            )
        normalized = AssetShareSpec(
            grantee_type=spec.grantee_type,
            grantee_id=spec.grantee_id,
            include_descendants=(
                bool(spec.include_descendants) if spec.grantee_type is AnalysisShareGranteeType.DEPARTMENT else False
            ),
            can_view=True,
            can_interact=bool(spec.can_interact),
            can_run=bool(spec.can_run),
            can_edit=bool(spec.can_edit),
            can_export=bool(spec.can_export),
            can_reshare=bool(spec.can_reshare),
        )
        key = (normalized.grantee_type, normalized.grantee_id)
        if key in deduped:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "同一分享主体不可重复配置，请合并后再保存",
                detail={"reason": "duplicate_share_grantee"},
            )
        deduped[key] = normalized

    if can_manage_all_entries:
        return list(deduped.values())

    if not caller_caps.can_reshare:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前账号无权管理或再次分享该资产",
            detail={"reason": "reshare_denied"},
        )

    existing_by_key: dict[tuple[AnalysisShareGranteeType, UUID], AnalysisAssetShare] = {
        (AnalysisShareGranteeType(row.grantee_type), row.grantee_id): row for row in existing_rows
    }

    # 1. 非所有者再次分享者禁止删除或修改他人创建的分享条目
    for key, existing in existing_by_key.items():
        if existing.granted_by_employee_id == caller_employee_id:
            continue
        inc = deduped.get(key)
        if inc is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "再次分享者不能移除资产所有者或其他人创建的分享条目",
                detail={"reason": "cannot_modify_other_granter_share"},
            )
        existing_sig = _spec_tuple(
            include_descendants=existing.include_descendants,
            can_view=existing.can_view,
            can_interact=existing.can_interact,
            can_run=existing.can_run,
            can_edit=existing.can_edit,
            can_export=existing.can_export,
            can_reshare=existing.can_reshare,
        )
        inc_sig = _spec_tuple(
            include_descendants=inc.include_descendants,
            can_view=inc.can_view,
            can_interact=inc.can_interact,
            can_run=inc.can_run,
            can_edit=inc.can_edit,
            can_export=inc.can_export,
            can_reshare=inc.can_reshare,
        )
        if inc_sig != existing_sig:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "再次分享者不能修改资产所有者或其他人创建的分享条目",
                detail={"reason": "cannot_modify_other_granter_share"},
            )

    # 2. 对再次分享者新增或修改的条目执行严格防直接/间接自我提权与本人能力上限检查
    for key, spec in deduped.items():
        existing = existing_by_key.get(key)
        if existing is not None and existing.granted_by_employee_id != caller_employee_id:
            continue
        if subject_matches_memberships(
            spec.grantee_type,
            spec.grantee_id,
            spec.include_descendants,
            caller_memberships,
        ):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "再次分享者不能向本人或本人所属的部门、角色、项目新增或修改分享授权",
                detail={"reason": "cannot_grant_self_or_own_group"},
            )
        for field_name, label in CAPABILITY_FIELDS:
            if getattr(spec, field_name) and not getattr(caller_caps, field_name):
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    f"再次分享授予的「{label}」权限超出本人当前权限上限，已拒绝",
                    detail={"reason": "reshare_exceeds_own_capabilities", "exceeded_capability": field_name},
                )

    return list(deduped.values())


async def list_asset_shares(
    db: AsyncSession,
    *,
    asset_type: AnalysisShareAssetType,
    asset_id: UUID,
) -> list[AnalysisAssetShare]:
    return list(
        (
            await db.scalars(
                select(AnalysisAssetShare)
                .where(
                    AnalysisAssetShare.asset_type == asset_type.value,
                    AnalysisAssetShare.asset_id == asset_id,
                )
                .order_by(AnalysisAssetShare.granted_at.asc(), AnalysisAssetShare.id.asc())
            )
        ).all()
    )


async def list_assets_shares(
    db: AsyncSession,
    *,
    asset_type: AnalysisShareAssetType,
    asset_ids: Sequence[UUID],
) -> dict[UUID, list[AnalysisAssetShare]]:
    unique_ids = list(dict.fromkeys(asset_ids))
    if not unique_ids:
        return {}
    rows = (
        await db.scalars(
            select(AnalysisAssetShare)
            .where(
                AnalysisAssetShare.asset_type == asset_type.value,
                AnalysisAssetShare.asset_id.in_(unique_ids),
            )
            .order_by(
                AnalysisAssetShare.asset_id.asc(),
                AnalysisAssetShare.granted_at.asc(),
                AnalysisAssetShare.id.asc(),
            )
        )
    ).all()
    grouped: dict[UUID, list[AnalysisAssetShare]] = {aid: [] for aid in unique_ids}
    for row in rows:
        grouped[row.asset_id].append(row)
    return grouped


async def replace_asset_shares(
    db: AsyncSession,
    *,
    asset_type: AnalysisShareAssetType,
    asset_id: UUID,
    shares: Sequence[AssetShareSpec],
    granted_by_employee_id: UUID,
    now: datetime,
) -> list[AnalysisAssetShare]:
    """差异化持久化资产内部分享集合：未变更条目保留原授予人与授予时间，新增/变更条目记录本次操作人。"""
    existing_rows = await list_asset_shares(db, asset_type=asset_type, asset_id=asset_id)
    existing_by_key: dict[tuple[str, UUID], AnalysisAssetShare] = {
        (row.grantee_type, row.grantee_id): row for row in existing_rows
    }

    deduped: dict[tuple[str, UUID], AssetShareSpec] = {}
    for spec in shares:
        deduped[(spec.grantee_type.value, spec.grantee_id)] = spec

    # 删除已移除条目
    removed_ids = [row.id for key, row in existing_by_key.items() if key not in deduped]
    if removed_ids:
        await db.execute(delete(AnalysisAssetShare).where(AnalysisAssetShare.id.in_(removed_ids)))
        await db.flush()

    result: list[AnalysisAssetShare] = []
    for key, spec in deduped.items():
        inc_desc = bool(spec.include_descendants) if spec.grantee_type is AnalysisShareGranteeType.DEPARTMENT else False
        existing = existing_by_key.get(key)
        if existing is not None:
            same = _spec_tuple(
                include_descendants=existing.include_descendants,
                can_view=existing.can_view,
                can_interact=existing.can_interact,
                can_run=existing.can_run,
                can_edit=existing.can_edit,
                can_export=existing.can_export,
                can_reshare=existing.can_reshare,
            ) == _spec_tuple(
                include_descendants=inc_desc,
                can_view=True,
                can_interact=spec.can_interact,
                can_run=spec.can_run,
                can_edit=spec.can_edit,
                can_export=spec.can_export,
                can_reshare=spec.can_reshare,
            )
            if not same:
                existing.include_descendants = inc_desc
                existing.can_view = True
                existing.can_interact = bool(spec.can_interact)
                existing.can_run = bool(spec.can_run)
                existing.can_edit = bool(spec.can_edit)
                existing.can_export = bool(spec.can_export)
                existing.can_reshare = bool(spec.can_reshare)
                existing.granted_by_employee_id = granted_by_employee_id
                existing.updated_at = now
            result.append(existing)
        else:
            row = AnalysisAssetShare(
                asset_type=asset_type.value,
                asset_id=asset_id,
                grantee_type=spec.grantee_type.value,
                grantee_id=spec.grantee_id,
                include_descendants=inc_desc,
                can_view=True,
                can_interact=bool(spec.can_interact),
                can_run=bool(spec.can_run),
                can_edit=bool(spec.can_edit),
                can_export=bool(spec.can_export),
                can_reshare=bool(spec.can_reshare),
                granted_by_employee_id=granted_by_employee_id,
                granted_at=now,
                updated_at=now,
            )
            db.add(row)
            result.append(row)
    await db.flush()
    return sorted(result, key=lambda r: (r.granted_at, r.id))


async def delete_asset_shares(
    db: AsyncSession,
    *,
    asset_type: AnalysisShareAssetType,
    asset_id: UUID,
) -> int:
    res = await db.execute(
        delete(AnalysisAssetShare).where(
            AnalysisAssetShare.asset_type == asset_type.value,
            AnalysisAssetShare.asset_id == asset_id,
        )
    )
    return int(getattr(res, "rowcount", 0) or 0)


async def delete_shares_for_grantee(
    db: AsyncSession,
    *,
    grantee_type: AnalysisShareGranteeType,
    grantee_id: UUID,
) -> int:
    res = await db.execute(
        delete(AnalysisAssetShare).where(
            AnalysisAssetShare.grantee_type == grantee_type.value,
            AnalysisAssetShare.grantee_id == grantee_id,
        )
    )
    return int(getattr(res, "rowcount", 0) or 0)


async def expand_share_recipient_employee_ids(
    db: AsyncSession,
    *,
    asset_type: AnalysisShareAssetType,
    asset_id: UUID,
    now: datetime | None = None,
) -> set[UUID]:
    """将资产内部分享的全部四类主体展开为当前命中的员工编号集合（用于协作在线通知与评论可见范围）。"""
    rows = await list_asset_shares(db, asset_type=asset_type, asset_id=asset_id)
    if not rows:
        return set()
    effective_now = now or datetime.now(UTC)
    emp_ids: set[UUID] = set()
    direct_depts: set[UUID] = set()
    subtree_depts: set[UUID] = set()
    target_roles: set[UUID] = set()
    target_projects: set[UUID] = set()

    for row in rows:
        if row.grantee_type == AnalysisShareGranteeType.EMPLOYEE.value:
            emp_ids.add(row.grantee_id)
        elif row.grantee_type == AnalysisShareGranteeType.DEPARTMENT.value:
            if row.include_descendants:
                subtree_depts.add(row.grantee_id)
            else:
                direct_depts.add(row.grantee_id)
        elif row.grantee_type == AnalysisShareGranteeType.ROLE.value:
            target_roles.add(row.grantee_id)
        elif row.grantee_type == AnalysisShareGranteeType.PROJECT.value:
            target_projects.add(row.grantee_id)

    # 展开项目成员（项目负责人 + 成员员工/部门）
    if target_projects:
        owners = (
            await db.scalars(select(AnalysisProject.owner_employee_id).where(AnalysisProject.id.in_(target_projects)))
        ).all()
        emp_ids.update(owners)
        proj_members = (
            await db.scalars(select(AnalysisProjectMember).where(AnalysisProjectMember.project_id.in_(target_projects)))
        ).all()
        for member in proj_members:
            if member.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value:
                emp_ids.add(member.grantee_id)
            elif member.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value:
                if member.include_descendants:
                    subtree_depts.add(member.grantee_id)
                else:
                    direct_depts.add(member.grantee_id)

    # 展开部门及子部门成员
    all_depts = set(direct_depts)
    if subtree_depts:
        descendants = (
            await db.scalars(
                select(DepartmentClosure.descendant_id).where(DepartmentClosure.ancestor_id.in_(subtree_depts))
            )
        ).all()
        all_depts.update(descendants)
        all_depts.update(subtree_depts)
    if all_depts:
        primary_emps = (
            await db.scalars(select(Employee.id).where(Employee.primary_department_id.in_(all_depts)))
        ).all()
        emp_ids.update(primary_emps)
        pt_emps = (
            await db.scalars(
                select(EmployeeDepartment.employee_id).where(EmployeeDepartment.department_id.in_(all_depts))
            )
        ).all()
        emp_ids.update(pt_emps)

    # 展开生效角色（含子角色继承自目标角色）
    if target_roles:
        all_role_rows = (await db.execute(select(Role.id, Role.parent_role_id))).all()
        children_by_parent: dict[UUID, list[UUID]] = {}
        existing_role_ids: set[UUID] = set()
        for rid, pid in all_role_rows:
            existing_role_ids.add(rid)
            if pid is not None:
                children_by_parent.setdefault(pid, []).append(rid)
        matched_roles: set[UUID] = set()
        stack = [rid for rid in target_roles if rid in existing_role_ids]
        while stack:
            cur = stack.pop()
            if cur in matched_roles:
                continue
            matched_roles.add(cur)
            stack.extend(children_by_parent.get(cur, ()))
        if matched_roles:
            role_emps = (
                await db.scalars(
                    select(EmployeeRoleAssignment.employee_id).where(
                        EmployeeRoleAssignment.role_id.in_(matched_roles),
                        or_(
                            EmployeeRoleAssignment.expires_at.is_(None),
                            EmployeeRoleAssignment.expires_at > effective_now,
                        ),
                    )
                )
            ).all()
            emp_ids.update(role_emps)

    return emp_ids


__all__ = [
    "CAPABILITY_FIELDS",
    "DENIED_ASSET_CAPABILITIES",
    "AssetCapabilities",
    "AssetShareSpec",
    "SubjectMemberships",
    "delete_asset_shares",
    "delete_shares_for_grantee",
    "evaluate_internal_share",
    "evaluate_internal_shares_batch",
    "expand_share_recipient_employee_ids",
    "list_asset_shares",
    "list_assets_shares",
    "load_active_role_ids",
    "load_subject_memberships",
    "merge_capabilities",
    "replace_asset_shares",
    "subject_matches_memberships",
    "validate_reshare_mutation",
]
