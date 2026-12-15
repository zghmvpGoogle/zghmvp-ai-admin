"""第四阶段画布实时协同在线状态、节点软锁、确定性三方冲突合并、评论提及通知与成果审核服务（P4-02 / #362，Q52）。

不注册为 AI 工具：
1. 画布实时协同在线状态与节点软锁属于前端多端编辑协调机制，不适合由 AI 智能体持有或抢占；
2. 画布三方冲突合并落盘会直接更新正式画布版本、同步数据集依赖并重建/清空 Python 签章，须由人工确认冲突决议后显式提交；
3. 评论 @提及 通知与成果审核流（双人复核、防自审）涉及租户成员站内提醒与正式审批治理，严禁开放给 AI 智能体自动触发。
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import JsonValue, TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import evaluate_project_access, list_accessible_project_ids
from app.auth.authorization import align_read_grants_to_snapshot, load_tenant_grants, scope_filter_all
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisCanvasVersion,
    AnalysisCollabPresence,
    AnalysisDashboard,
    AnalysisDeliverableKind,
    AnalysisDeliverableReview,
    AnalysisDeliverableReviewStatus,
    AnalysisProject,
    AnalysisProjectMember,
    AnalysisProjectRole,
    AnalysisReport,
    AnalysisRuleSet,
    CanvasDataset,
)
from app.db.tenant.departments import DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.db.tenant.object_grants import ObjectGrant, ObjectGrantGranteeType
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import PythonNode, SubflowNode
from app.engine.analytics.plan import Parameter, Plan
from app.modules.analysis import phase4_collab_schemas as dto
from app.modules.analysis.proposal_service import known_drafts
from app.modules.analysis.validation import (
    CANVAS_OBJECT,
    authorized_dependencies,
    canvas_access,
    check_constants,
    collect_verified_asset_ref_ids,
    has_permission,
    invalid_plan,
    require_permission,
    resolve_canvas_code_governance,
    stored_plan,
    subflow_contains_python,
    validate_canvas_semantics_for_write,
)
from app.modules.analysis.versions_service import (
    check_dependencies_authorized,
    extract_dataset_ids_from_definition,
    extract_rule_versions_from_definition,
    record_canvas_version_snapshot,
)
from app.notifications.notify import EmployeeRecipient, notify
from app.notifications.templates import TemplateCode

PRESENCE_TTL_SECONDS: Final[int] = 90

_JSON_VALUE_ADAPTER: Final[TypeAdapter[JsonValue]] = TypeAdapter(JsonValue)
_MENTION_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9_\u4e00-\u9fff-]{1,64})")

_DELIVERABLE_KIND_LABELS: Final[Mapping[AnalysisDeliverableKind, str]] = {
    AnalysisDeliverableKind.CANVAS: "分析画布",
    AnalysisDeliverableKind.REPORT: "分析报告",
    AnalysisDeliverableKind.DASHBOARD: "分析仪表盘",
}

_DECISION_OUTCOME_LABELS: Final[Mapping[str, str]] = {
    "approved": "审核通过",
    "changes_requested": "退回修改",
    "cancelled": "已撤回",
}


# ---------------------------------------------------------------------------
# 公共安全与身份辅助
# ---------------------------------------------------------------------------


def _require_collab_employee(ctx: TenantContext) -> tuple[UUID, UUID]:
    """确保实时协同、冲突合并、评论提及与成果审核仅由本租户人类员工执行，阻断排障会话与服务账号。"""
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "分析协作功能仅供本租户员工使用")
    account_id = ctx.require_human_account_id("分析协作功能仅供员工使用")
    return account_id, ctx.employee_id


def _to_json_value(raw: object) -> JsonValue:
    return _JSON_VALUE_ADAPTER.validate_python(json.loads(json.dumps(raw, ensure_ascii=False, default=str)))


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _json_equal(left: object, right: object) -> bool:
    return _canonical_json(left) == _canonical_json(right)


async def _resolve_employee_names(
    ctx: TenantContext,
    db: AsyncSession,
    employee_ids: Iterable[UUID],
) -> dict[UUID, str]:
    """按当前用户员工通讯录权限范围解析展示姓名：本人始终可见，跨范围人员统一回退为「协作者」。"""
    ids = {eid for eid in employee_ids if eid is not None}
    if not ids:
        return {}
    names: dict[UUID, str] = {}
    if ctx.employee_id in ids:
        own_name = await db.scalar(sa.select(Employee.display_name).where(Employee.id == ctx.employee_id))
        if own_name:
            names[ctx.employee_id] = own_name
    other_ids = ids - set(names)
    if other_ids and has_permission(ctx, USER_EMPLOYEE_READ):
        rows = (
            await db.execute(
                sa.select(Employee.id, Employee.display_name).where(
                    Employee.id.in_(other_ids),
                    scope_filter_all(
                        ctx,
                        (USER_EMPLOYEE_READ,),
                        domain_column=Employee.primary_department_id,
                        owner_column=Employee.id,
                    ),
                )
            )
        ).all()
        names.update(dict(rows))
    return names


async def _expand_department_member_ids(
    db: AsyncSession,
    *,
    direct_dept_ids: set[UUID],
    subtree_root_ids: set[UUID],
) -> set[UUID]:
    expanded_depts: set[UUID] = set(direct_dept_ids)
    if subtree_root_ids:
        descendants = (
            await db.scalars(
                sa.select(DepartmentClosure.descendant_id).where(DepartmentClosure.ancestor_id.in_(subtree_root_ids))
            )
        ).all()
        expanded_depts.update(descendants)
    if not expanded_depts:
        return set()
    primary_emps = (
        await db.scalars(
            sa.select(Employee.id).where(
                Employee.employee_type == EmployeeType.MEMBER.value,
                Employee.primary_department_id.in_(expanded_depts),
            )
        )
    ).all()
    part_time_emps = (
        await db.scalars(
            sa.select(EmployeeDepartment.employee_id).where(EmployeeDepartment.department_id.in_(expanded_depts))
        )
    ).all()
    return set(primary_emps) | set(part_time_emps)


async def _load_project_member_employee_ids(
    db: AsyncSession,
    project_id: UUID,
    *,
    allowed_roles: frozenset[str] | None = None,
) -> set[UUID]:
    """解析指定分析项目内（可选按角色过滤）全部有效成员的员工编号集合（含部门及含下级成员展开）。"""
    project = await db.get(AnalysisProject, project_id)
    if project is None:
        return set()
    member_emp_ids: set[UUID] = set()
    if allowed_roles is None or AnalysisProjectRole.OWNER.value in allowed_roles:
        member_emp_ids.add(project.owner_employee_id)

    stmt = sa.select(AnalysisProjectMember).where(AnalysisProjectMember.project_id == project_id)
    if allowed_roles is not None:
        stmt = stmt.where(AnalysisProjectMember.role.in_(allowed_roles))
    members = (await db.scalars(stmt)).all()

    direct_depts: set[UUID] = set()
    subtree_roots: set[UUID] = set()
    for member in members:
        if member.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value:
            member_emp_ids.add(member.grantee_id)
        elif member.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value:
            if member.include_descendants:
                subtree_roots.add(member.grantee_id)
            else:
                direct_depts.add(member.grantee_id)

    member_emp_ids.update(
        await _expand_department_member_ids(db, direct_dept_ids=direct_depts, subtree_root_ids=subtree_roots)
    )
    return member_emp_ids


async def _load_canvas_collaborator_employee_ids(
    db: AsyncSession,
    canvas: AnalysisCanvas,
) -> set[UUID]:
    """解析对指定画布具备协作可见性的成员员工编号集合（项目内严守项目成员边界，独立画布含创建者与对象授权协作者）。"""
    if canvas.project_id is not None:
        return await _load_project_member_employee_ids(db, canvas.project_id)

    collaborator_ids: set[UUID] = {canvas.created_by}
    grants = (
        await db.scalars(
            sa.select(ObjectGrant).where(
                ObjectGrant.object_type == CANVAS_OBJECT,
                ObjectGrant.object_id == canvas.id,
            )
        )
    ).all()
    direct_depts: set[UUID] = set()
    subtree_roots: set[UUID] = set()
    for grant in grants:
        if grant.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value:
            collaborator_ids.add(grant.grantee_id)
        elif grant.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value:
            if grant.include_descendants:
                subtree_roots.add(grant.grantee_id)
            else:
                direct_depts.add(grant.grantee_id)
    collaborator_ids.update(
        await _expand_department_member_ids(db, direct_dept_ids=direct_depts, subtree_root_ids=subtree_roots)
    )
    return collaborator_ids


async def _filter_active_member_account_ids(
    platform: AsyncSession,
    *,
    tenant_id: UUID,
    account_ids: Iterable[UUID],
) -> set[UUID]:
    ids = {aid for aid in account_ids if aid is not None}
    if not ids:
        return set()
    rows = (
        await platform.scalars(
            sa.select(TenantMembership.account_id)
            .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.account_id.in_(ids),
                TenantMembership.status == TenantMembershipStatus.ACTIVE,
                PlatformAccount.status == PlatformAccountStatus.ACTIVE,
            )
        )
    ).all()
    return set(rows)


async def _get_actor_display_name(db: AsyncSession, employee_id: UUID) -> str:
    name = await db.scalar(sa.select(Employee.display_name).where(Employee.id == employee_id))
    clean = name.strip() if isinstance(name, str) else ""
    return clean[:100] if clean else "协作者"


# ---------------------------------------------------------------------------
# 1. 画布实时协同在线状态与节点软锁
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _PresenceCanvasContext:
    canvas: AnalysisCanvas
    node_ids: frozenset[str]
    archived: bool
    can_edit: bool


async def _load_presence_canvas_context(
    ctx: TenantContext,
    db: AsyncSession,
    canvas_id: UUID,
) -> _PresenceCanvasContext:
    """实时核对画布读权、项目归属状态及全部依赖数据集读权；非项目成员或无权查看者统一返回 404。"""
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    canvas = await db.get(AnalysisCanvas, canvas_id)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    access = await canvas_access(ctx, db, canvas)
    if not access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")

    archived = False
    if canvas.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
        archived = proj.archived

    dep_ids = extract_dataset_ids_from_definition(canvas.definition) | canvas.dataset_ids
    if not await check_dependencies_authorized(ctx, db, dep_ids, project_id=canvas.project_id):
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")

    plan = stored_plan(canvas)
    can_edit = (not archived) and access.can_edit and has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    return _PresenceCanvasContext(
        canvas=canvas,
        node_ids=frozenset(n.id for n in plan.nodes),
        archived=archived,
        can_edit=can_edit,
    )


async def _build_presence_response(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    canvas: AnalysisCanvas,
    now: datetime,
) -> dto.CanvasPresenceResponse:
    active_rows = (
        await db.scalars(
            sa.select(AnalysisCollabPresence)
            .where(
                AnalysisCollabPresence.canvas_id == canvas.id,
                AnalysisCollabPresence.expires_at > now,
            )
            .order_by(AnalysisCollabPresence.last_seen_at.desc(), AnalysisCollabPresence.employee_id.asc())
        )
    ).all()
    names = await _resolve_employee_names(ctx, db, (row.employee_id for row in active_rows))
    items = [
        dto.CanvasCollaboratorPresenceItem(
            employee_id=row.employee_id,
            display_name=names.get(row.employee_id, "我" if row.employee_id == ctx.employee_id else "协作者"),
            is_self=(row.employee_id == ctx.employee_id),
            focused_node_id=row.focused_node_id,
            locked_node_id=row.locked_node_id,
            lock_acquired_at=row.lock_acquired_at,
            base_version=row.base_version,
            last_seen_at=row.last_seen_at,
            expires_at=row.expires_at,
        )
        for row in active_rows
    ]
    return dto.CanvasPresenceResponse(
        canvas_id=canvas.id,
        server_version=canvas.version,
        ttl_seconds=PRESENCE_TTL_SECONDS,
        items=items,
    )


async def get_canvas_presence(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    clock: UtcClock = utc_now,
) -> dto.CanvasPresenceResponse:
    """获取指定画布当前有效的在线协作者列表与节点软锁状态（严格按权限裁剪协作者姓名）。"""
    _require_collab_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    context = await _load_presence_canvas_context(ctx, db, canvas_id)
    now = read_clock(clock)
    return await _build_presence_response(ctx, db, canvas=context.canvas, now=now)


async def heartbeat_canvas_presence(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    payload: dto.CanvasPresenceHeartbeatRequest,
    clock: UtcClock = utc_now,
) -> dto.CanvasPresenceResponse:
    """上报画布协作心跳、申请/释放节点软锁或离开画布；同事务加咨询锁并先清理过期行，防止过期软锁占坑。"""
    _require_collab_employee(ctx)
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    account_id, employee_id = _require_collab_employee(ctx)
    context = await _load_presence_canvas_context(ctx, db, canvas_id)

    # 咨询锁按画布串行化过期清理与软锁争用检查，避免部分唯一索引在过期行未删时发生竞态冲突
    await db.execute(
        sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtextextended(f"analysis_collab_presence:{canvas_id}", 0)))
    )

    now = read_clock(clock)
    expires_at = now + timedelta(seconds=PRESENCE_TTL_SECONDS)

    # 同事务优先物理清理已过期行（expires_at <= now），释放过期软锁
    await db.execute(
        sa.delete(AnalysisCollabPresence).where(
            AnalysisCollabPresence.canvas_id == canvas_id,
            AnalysisCollabPresence.expires_at <= now,
        )
    )
    await db.flush()

    own_row = await db.scalar(
        sa.select(AnalysisCollabPresence).where(
            AnalysisCollabPresence.canvas_id == canvas_id,
            AnalysisCollabPresence.employee_id == employee_id,
        )
    )

    if payload.action == "leave":
        if own_row is not None:
            await db.delete(own_row)
            await db.flush()
    elif payload.action == "acquire_lock":
        if context.archived:
            raise AppError(ErrorCode.PERMISSION_DENIED, "已归档项目不可锁定或编辑画布节点")
        if not context.can_edit:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号无权编辑或锁定该画布节点")
        lock_node_id = payload.lock_node_id
        if lock_node_id is None or lock_node_id not in context.node_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "目标节点不存在于当前画布定义中")

        holder = await db.scalar(
            sa.select(AnalysisCollabPresence).where(
                AnalysisCollabPresence.canvas_id == canvas_id,
                AnalysisCollabPresence.locked_node_id == lock_node_id,
                AnalysisCollabPresence.employee_id != employee_id,
                AnalysisCollabPresence.expires_at > now,
            )
        )
        if holder is not None:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "该节点正由其他协作者锁定编辑",
                detail={
                    "conflict_kind": "node_locked",
                    "locked_node_id": lock_node_id,
                    "locked_by_employee_id": str(holder.employee_id),
                },
            )

        focused = payload.focused_node_id if payload.focused_node_id is not None else lock_node_id
        if own_row is None:
            own_row = AnalysisCollabPresence(
                id=uuid4(),
                canvas_id=canvas_id,
                account_id=account_id,
                employee_id=employee_id,
                focused_node_id=focused,
                locked_node_id=lock_node_id,
                lock_acquired_at=now,
                base_version=payload.base_version,
                last_seen_at=now,
                expires_at=expires_at,
            )
            db.add(own_row)
        else:
            if own_row.locked_node_id != lock_node_id:
                own_row.locked_node_id = lock_node_id
                own_row.lock_acquired_at = now
            own_row.account_id = account_id
            own_row.focused_node_id = focused
            own_row.base_version = payload.base_version
            own_row.last_seen_at = now
            own_row.expires_at = expires_at
        await db.flush()
    elif payload.action == "release_lock":
        if own_row is None:
            own_row = AnalysisCollabPresence(
                id=uuid4(),
                canvas_id=canvas_id,
                account_id=account_id,
                employee_id=employee_id,
                focused_node_id=payload.focused_node_id,
                locked_node_id=None,
                lock_acquired_at=None,
                base_version=payload.base_version,
                last_seen_at=now,
                expires_at=expires_at,
            )
            db.add(own_row)
        else:
            if payload.lock_node_id is None or own_row.locked_node_id == payload.lock_node_id:
                own_row.locked_node_id = None
                own_row.lock_acquired_at = None
            own_row.account_id = account_id
            own_row.focused_node_id = payload.focused_node_id
            own_row.base_version = payload.base_version
            own_row.last_seen_at = now
            own_row.expires_at = expires_at
        await db.flush()
    else:
        # heartbeat：仅刷新在线租约与聚焦节点；若原持锁节点已失效或失去编辑权则顺带安全释放
        if own_row is None:
            own_row = AnalysisCollabPresence(
                id=uuid4(),
                canvas_id=canvas_id,
                account_id=account_id,
                employee_id=employee_id,
                focused_node_id=payload.focused_node_id,
                locked_node_id=None,
                lock_acquired_at=None,
                base_version=payload.base_version,
                last_seen_at=now,
                expires_at=expires_at,
            )
            db.add(own_row)
        else:
            if own_row.locked_node_id is not None and (
                not context.can_edit or own_row.locked_node_id not in context.node_ids
            ):
                own_row.locked_node_id = None
                own_row.lock_acquired_at = None
            own_row.account_id = account_id
            own_row.focused_node_id = payload.focused_node_id
            own_row.base_version = payload.base_version
            own_row.last_seen_at = now
            own_row.expires_at = expires_at
        await db.flush()

    response = await _build_presence_response(ctx, db, canvas=context.canvas, now=now)
    await db.commit()
    return response


# ---------------------------------------------------------------------------
# 2. 确定性三方冲突合并（纯函数 + 预览 + 正式落盘）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ThreeWayMergeOutcome:
    """确定性三方冲突合并结果（供预览、落盘及纯单元测试共用）。"""

    can_auto_merge: bool
    conflicts: list[dto.MergeConflictItem]
    resolved_conflict_count: int
    merged_name: str
    merged_definition: dict[str, Any]
    merged_parameters: list[dict[str, Any]]
    summary: dto.CanvasThreeWayMergeSummary


def _node_semantics(node: Mapping[str, Any]) -> dict[str, Any]:
    """提取节点的语义核心字段（排除纯 UI 坐标 position，避免拖动位置与配置修改误报冲突）。"""
    return {k: v for k, v in node.items() if k != "position"}


def _merge_inline_position(
    base_node: Mapping[str, Any] | None,
    server_node: Mapping[str, Any] | None,
    local_node: Mapping[str, Any] | None,
    chosen: dict[str, Any],
) -> dict[str, Any]:
    """在节点对象内嵌 position 字段时独立合并 UI 坐标而不覆盖语义字段。"""
    has_pos = any(isinstance(src, Mapping) and "position" in src for src in (base_node, server_node, local_node))
    if not has_pos:
        return chosen
    b_pos = base_node.get("position") if isinstance(base_node, Mapping) else None
    s_pos = server_node.get("position") if isinstance(server_node, Mapping) else None
    l_pos = local_node.get("position") if isinstance(local_node, Mapping) else None
    if _json_equal(s_pos, l_pos):
        final_pos = s_pos
    elif _json_equal(s_pos, b_pos):
        final_pos = l_pos
    elif _json_equal(l_pos, b_pos):
        final_pos = s_pos
    else:
        final_pos = l_pos if l_pos is not None else s_pos
    result = copy.deepcopy(chosen)
    if final_pos is not None:
        result["position"] = copy.deepcopy(final_pos)
    else:
        result.pop("position", None)
    return result


def _index_nodes(definition: Mapping[str, Any], *, label: str) -> tuple[list[str], dict[str, dict[str, Any]]]:
    raw_nodes = definition.get("nodes")
    if raw_nodes is None:
        return [], {}
    if not isinstance(raw_nodes, list):
        raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}画布定义的 nodes 必须为列表")
    order: list[str] = []
    indexed: dict[str, dict[str, Any]] = {}
    for item in raw_nodes:
        if not isinstance(item, Mapping):
            raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}画布定义包含非法节点对象")
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}画布定义存在缺少标识的节点")
        nid = raw_id.strip()
        if nid in indexed:
            raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}画布定义存在重复节点标识：{nid}")
        order.append(nid)
        indexed[nid] = copy.deepcopy(dict(item))
    return order, indexed


def _edge_identity(edge: Mapping[str, Any]) -> str:
    raw_id = edge.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()
    src = edge.get("source", "")
    src_port = edge.get("source_port", "")
    tgt = edge.get("target", "")
    tgt_port = edge.get("target_port", "")
    return f"{src}:{src_port}->{tgt}:{tgt_port}"


def _index_edges(definition: Mapping[str, Any], *, label: str) -> tuple[list[str], dict[str, dict[str, Any]]]:
    raw_edges = definition.get("edges")
    if raw_edges is None:
        return [], {}
    if not isinstance(raw_edges, list):
        raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}画布定义的 edges 必须为列表")
    order: list[str] = []
    indexed: dict[str, dict[str, Any]] = {}
    for item in raw_edges:
        if not isinstance(item, Mapping):
            raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}画布定义包含非法连线对象")
        eid = _edge_identity(item)
        if eid in indexed:
            raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}画布定义存在重复连线标识：{eid}")
        order.append(eid)
        indexed[eid] = copy.deepcopy(dict(item))
    return order, indexed


def _index_parameters(
    parameters: Sequence[Mapping[str, Any]] | None,
    *,
    label: str,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    if parameters is None:
        return [], {}
    order: list[str] = []
    indexed: dict[str, dict[str, Any]] = {}
    for item in parameters:
        if not isinstance(item, Mapping):
            raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}画布参数列表包含非法对象")
        raw_name = item.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}画布参数缺少有效名称")
        pname = raw_name.strip()
        if pname in indexed:
            raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}画布参数存在重复名称：{pname}")
        order.append(pname)
        indexed[pname] = copy.deepcopy(dict(item))
    return order, indexed


def _ordered_union(primary: Sequence[str], secondary: Sequence[str], tertiary: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for seq in (primary, secondary, tertiary):
        for key in seq:
            if key not in seen:
                seen.add(key)
                ordered.append(key)
    return ordered


def _resolve_choice(
    resolutions: Mapping[str, dto.MergeConflictResolutionChoice] | None,
    conflict_key: str,
) -> dto.MergeConflictResolutionChoice | None:
    if resolutions is None or conflict_key not in resolutions:
        return None
    choice = resolutions[conflict_key]
    if choice not in ("use_server", "use_local"):
        raise AppError(ErrorCode.VALIDATION_FAILED, f"冲突 {conflict_key} 的裁决选项无效：{choice}")
    return choice


def compute_three_way_merge(
    *,
    base_name: str,
    server_name: str,
    local_name: str | None,
    base_definition: Mapping[str, Any],
    server_definition: Mapping[str, Any],
    local_definition: Mapping[str, Any],
    base_parameters: Sequence[Mapping[str, Any]] | None = None,
    server_parameters: Sequence[Mapping[str, Any]] | None = None,
    local_parameters: Sequence[Mapping[str, Any]] | None = None,
    resolutions: Mapping[str, dto.MergeConflictResolutionChoice] | None = None,
) -> ThreeWayMergeOutcome:
    """确定性三方冲突合并纯函数：按基线/服务端/本地三方比对名称、节点、连线、参数与 UI 坐标。

    规则：
    - 单端增删改且对端相对基线无异变 -> 自动采用变更端；
    - 仅 UI 坐标变化（顶层 positions 或节点内 position）与语义配置修改不互阻，自动合并；
    - 任一节点语义字段（type/label/config_version/config）、连线、参数或名称双端异变或删改冲突 ->
      记录精确 `MergeConflictItem`，绝不静默覆盖；
    - 当 `resolutions` 提供对应 `conflict_key` 的 `use_server`/`use_local` 裁决时按决议落地。
    """
    unresolved_conflicts: list[dto.MergeConflictItem] = []
    resolved_count = 0
    total_detected_conflicts = 0

    def _register_conflict(
        *,
        conflict_key: str,
        entity_kind: dto.MergeEntityKind,
        entity_id: str,
        conflict_kind: dto.MergeConflictKind,
        summary: str,
        base_value: object,
        server_value: object,
        local_value: object,
    ) -> Literal["use_server", "use_local"]:
        nonlocal resolved_count, total_detected_conflicts
        total_detected_conflicts += 1
        choice = _resolve_choice(resolutions, conflict_key)
        if choice is not None:
            resolved_count += 1
            return choice
        unresolved_conflicts.append(
            dto.MergeConflictItem(
                conflict_key=conflict_key,
                entity_kind=entity_kind,
                entity_id=entity_id,
                conflict_kind=conflict_kind,
                summary=summary,
                base_value=_to_json_value(base_value),
                server_value=_to_json_value(server_value),
                local_value=_to_json_value(local_value),
            )
        )
        return "use_server"

    # 1. 画布名称三方合并（未传 local_name 视为本地未修改名称，自动继承服务端名称）
    eff_local_name = base_name if local_name is None else local_name.strip()
    if server_name == eff_local_name or eff_local_name == base_name:
        merged_name = server_name
    elif server_name == base_name:
        merged_name = eff_local_name
    else:
        name_choice = _register_conflict(
            conflict_key="canvas_meta:name",
            entity_kind="canvas_meta",
            entity_id="name",
            conflict_kind="name_both_modified",
            summary=f"画布名称在服务端（「{server_name}」）与本地（「{eff_local_name}」）同时被修改",
            base_value=base_name,
            server_value=server_name,
            local_value=eff_local_name,
        )
        merged_name = eff_local_name if name_choice == "use_local" else server_name

    # 2. 节点三方合并（按 id 索引，拆分语义核心与 UI 坐标）
    base_node_order, base_nodes = _index_nodes(base_definition, label="基线")
    server_node_order, server_nodes = _index_nodes(server_definition, label="服务端")
    local_node_order, local_nodes = _index_nodes(local_definition, label="本地")
    all_node_ids = _ordered_union(server_node_order, local_node_order, base_node_order)

    merged_nodes_list: list[dict[str, Any]] = []
    merged_nodes_map: dict[str, dict[str, Any]] = {}

    for nid in all_node_ids:
        b = base_nodes.get(nid)
        s = server_nodes.get(nid)
        loc = local_nodes.get(nid)

        chosen: dict[str, Any] | None
        if b is None:
            if s is not None and loc is None:
                chosen = copy.deepcopy(s)
            elif loc is not None and s is None:
                chosen = copy.deepcopy(loc)
            elif s is not None and loc is not None:
                if _json_equal(_node_semantics(s), _node_semantics(loc)):
                    chosen = _merge_inline_position(None, s, loc, copy.deepcopy(s))
                else:
                    choice = _register_conflict(
                        conflict_key=f"node:{nid}",
                        entity_kind="node",
                        entity_id=nid,
                        conflict_kind="node_both_modified",
                        summary=f"节点 {nid} 在服务端与本地同时新增且配置不一致",
                        base_value=None,
                        server_value=s,
                        local_value=loc,
                    )
                    chosen = copy.deepcopy(loc if choice == "use_local" else s)
            else:
                chosen = None
        else:
            if s is None and loc is None:
                chosen = None
            elif s is None and loc is not None:
                if _json_equal(_node_semantics(b), _node_semantics(loc)):
                    chosen = None
                else:
                    choice = _register_conflict(
                        conflict_key=f"node:{nid}",
                        entity_kind="node",
                        entity_id=nid,
                        conflict_kind="node_delete_modify",
                        summary=f"节点 {nid} 在服务端已被删除，但本地修改了该节点配置",
                        base_value=b,
                        server_value=None,
                        local_value=loc,
                    )
                    chosen = copy.deepcopy(loc) if choice == "use_local" else None
            elif loc is None and s is not None:
                if _json_equal(_node_semantics(b), _node_semantics(s)):
                    chosen = None
                else:
                    choice = _register_conflict(
                        conflict_key=f"node:{nid}",
                        entity_kind="node",
                        entity_id=nid,
                        conflict_kind="node_delete_modify",
                        summary=f"节点 {nid} 在本地已被删除，但服务端修改了该节点配置",
                        base_value=b,
                        server_value=s,
                        local_value=None,
                    )
                    chosen = None if choice == "use_local" else copy.deepcopy(s)
            else:
                assert s is not None
                assert loc is not None
                b_sem = _node_semantics(b)
                s_sem = _node_semantics(s)
                l_sem = _node_semantics(loc)
                s_changed = not _json_equal(b_sem, s_sem)
                l_changed = not _json_equal(b_sem, l_sem)
                if not l_changed or _json_equal(s_sem, l_sem):
                    chosen = _merge_inline_position(b, s, loc, copy.deepcopy(s))
                elif not s_changed:
                    chosen = _merge_inline_position(b, s, loc, copy.deepcopy(loc))
                else:
                    choice = _register_conflict(
                        conflict_key=f"node:{nid}",
                        entity_kind="node",
                        entity_id=nid,
                        conflict_kind="node_both_modified",
                        summary=f"节点 {nid} 的配置在服务端与本地同时被修改",
                        base_value=b,
                        server_value=s,
                        local_value=loc,
                    )
                    chosen = copy.deepcopy(loc if choice == "use_local" else s)

        if chosen is not None:
            merged_nodes_list.append(chosen)
            merged_nodes_map[nid] = chosen

    # 3. 连线三方合并（按 id 或 (source, source_port, target, target_port)）
    base_edge_order, base_edges = _index_edges(base_definition, label="基线")
    server_edge_order, server_edges = _index_edges(server_definition, label="服务端")
    local_edge_order, local_edges = _index_edges(local_definition, label="本地")
    all_edge_ids = _ordered_union(server_edge_order, local_edge_order, base_edge_order)

    merged_edges_list: list[dict[str, Any]] = []
    merged_edges_map: dict[str, dict[str, Any]] = {}

    for eid in all_edge_ids:
        b_e = base_edges.get(eid)
        s_e = server_edges.get(eid)
        l_e = local_edges.get(eid)

        chosen_e: dict[str, Any] | None
        if b_e is None:
            if s_e is not None and l_e is None:
                chosen_e = copy.deepcopy(s_e)
            elif l_e is not None and s_e is None:
                chosen_e = copy.deepcopy(l_e)
            elif s_e is not None and l_e is not None:
                if _json_equal(s_e, l_e):
                    chosen_e = copy.deepcopy(s_e)
                else:
                    choice = _register_conflict(
                        conflict_key=f"edge:{eid}",
                        entity_kind="edge",
                        entity_id=eid,
                        conflict_kind="edge_both_modified",
                        summary=f"连线 {eid} 在服务端与本地同时新增且连接目标不一致",
                        base_value=None,
                        server_value=s_e,
                        local_value=l_e,
                    )
                    chosen_e = copy.deepcopy(l_e if choice == "use_local" else s_e)
            else:
                chosen_e = None
        else:
            if s_e is None and l_e is None:
                chosen_e = None
            elif s_e is None and l_e is not None:
                if _json_equal(b_e, l_e):
                    chosen_e = None
                else:
                    choice = _register_conflict(
                        conflict_key=f"edge:{eid}",
                        entity_kind="edge",
                        entity_id=eid,
                        conflict_kind="edge_delete_modify",
                        summary=f"连线 {eid} 在服务端已被删除，但本地修改了该连线",
                        base_value=b_e,
                        server_value=None,
                        local_value=l_e,
                    )
                    chosen_e = copy.deepcopy(l_e) if choice == "use_local" else None
            elif l_e is None and s_e is not None:
                if _json_equal(b_e, s_e):
                    chosen_e = None
                else:
                    choice = _register_conflict(
                        conflict_key=f"edge:{eid}",
                        entity_kind="edge",
                        entity_id=eid,
                        conflict_kind="edge_delete_modify",
                        summary=f"连线 {eid} 在本地已被删除，但服务端修改了该连线",
                        base_value=b_e,
                        server_value=s_e,
                        local_value=None,
                    )
                    chosen_e = None if choice == "use_local" else copy.deepcopy(s_e)
            else:
                assert s_e is not None
                assert l_e is not None
                s_changed = not _json_equal(b_e, s_e)
                l_changed = not _json_equal(b_e, l_e)
                if not l_changed or _json_equal(s_e, l_e):
                    chosen_e = copy.deepcopy(s_e)
                elif not s_changed:
                    chosen_e = copy.deepcopy(l_e)
                else:
                    choice = _register_conflict(
                        conflict_key=f"edge:{eid}",
                        entity_kind="edge",
                        entity_id=eid,
                        conflict_kind="edge_both_modified",
                        summary=f"连线 {eid} 在服务端与本地同时被修改",
                        base_value=b_e,
                        server_value=s_e,
                        local_value=l_e,
                    )
                    chosen_e = copy.deepcopy(l_e if choice == "use_local" else s_e)

        if chosen_e is not None:
            merged_edges_list.append(chosen_e)
            merged_edges_map[eid] = chosen_e

    # 4. 参数三方合并（按 name 索引；未传 local_parameters 视为本地未修改参数）
    eff_base_params = list(base_parameters or ())
    eff_server_params = list(server_parameters or ())
    eff_local_params = eff_base_params if local_parameters is None else list(local_parameters)

    base_p_order, base_p_map = _index_parameters(eff_base_params, label="基线")
    server_p_order, server_p_map = _index_parameters(eff_server_params, label="服务端")
    local_p_order, local_p_map = _index_parameters(eff_local_params, label="本地")
    all_param_names = _ordered_union(server_p_order, local_p_order, base_p_order)

    merged_parameters: list[dict[str, Any]] = []
    for pname in all_param_names:
        b_p = base_p_map.get(pname)
        s_p = server_p_map.get(pname)
        l_p = local_p_map.get(pname)

        chosen_p: dict[str, Any] | None
        if b_p is None:
            if s_p is not None and l_p is None:
                chosen_p = copy.deepcopy(s_p)
            elif l_p is not None and s_p is None:
                chosen_p = copy.deepcopy(l_p)
            elif s_p is not None and l_p is not None:
                if _json_equal(s_p, l_p):
                    chosen_p = copy.deepcopy(s_p)
                else:
                    choice = _register_conflict(
                        conflict_key=f"parameter:{pname}",
                        entity_kind="parameter",
                        entity_id=pname,
                        conflict_kind="parameter_both_modified",
                        summary=f"参数 {pname} 在服务端与本地同时新增且类型不一致",
                        base_value=None,
                        server_value=s_p,
                        local_value=l_p,
                    )
                    chosen_p = copy.deepcopy(l_p if choice == "use_local" else s_p)
            else:
                chosen_p = None
        else:
            if s_p is None and l_p is None:
                chosen_p = None
            elif s_p is None and l_p is not None:
                if _json_equal(b_p, l_p):
                    chosen_p = None
                else:
                    choice = _register_conflict(
                        conflict_key=f"parameter:{pname}",
                        entity_kind="parameter",
                        entity_id=pname,
                        conflict_kind="parameter_delete_modify",
                        summary=f"参数 {pname} 在服务端已被删除，但本地修改了该参数",
                        base_value=b_p,
                        server_value=None,
                        local_value=l_p,
                    )
                    chosen_p = copy.deepcopy(l_p) if choice == "use_local" else None
            elif l_p is None and s_p is not None:
                if _json_equal(b_p, s_p):
                    chosen_p = None
                else:
                    choice = _register_conflict(
                        conflict_key=f"parameter:{pname}",
                        entity_kind="parameter",
                        entity_id=pname,
                        conflict_kind="parameter_delete_modify",
                        summary=f"参数 {pname} 在本地已被删除，但服务端修改了该参数",
                        base_value=b_p,
                        server_value=s_p,
                        local_value=None,
                    )
                    chosen_p = None if choice == "use_local" else copy.deepcopy(s_p)
            else:
                assert s_p is not None
                assert l_p is not None
                s_changed = not _json_equal(b_p, s_p)
                l_changed = not _json_equal(b_p, l_p)
                if not l_changed or _json_equal(s_p, l_p):
                    chosen_p = copy.deepcopy(s_p)
                elif not s_changed:
                    chosen_p = copy.deepcopy(l_p)
                else:
                    choice = _register_conflict(
                        conflict_key=f"parameter:{pname}",
                        entity_kind="parameter",
                        entity_id=pname,
                        conflict_kind="parameter_both_modified",
                        summary=f"参数 {pname} 在服务端与本地同时被修改",
                        base_value=b_p,
                        server_value=s_p,
                        local_value=l_p,
                    )
                    chosen_p = copy.deepcopy(l_p if choice == "use_local" else s_p)

        if chosen_p is not None:
            merged_parameters.append(chosen_p)

    # 5. 顶层 UI 坐标（positions）与节点分组（groups）非阻塞合并（仅保留仍存在的节点）
    b_positions_raw = base_definition.get("positions")
    s_positions_raw = server_definition.get("positions")
    l_positions_raw = local_definition.get("positions")
    b_pos_map: Mapping[str, Any] = b_positions_raw if isinstance(b_positions_raw, Mapping) else {}
    s_pos_map: Mapping[str, Any] = s_positions_raw if isinstance(s_positions_raw, Mapping) else {}
    l_pos_map: Mapping[str, Any] = l_positions_raw if isinstance(l_positions_raw, Mapping) else {}

    merged_positions: dict[str, Any] = {}
    for nid in merged_nodes_map:
        bp = b_pos_map.get(nid)
        sp = s_pos_map.get(nid)
        lp = l_pos_map.get(nid)
        if _json_equal(sp, lp):
            chosen_pos = sp
        elif _json_equal(sp, bp):
            chosen_pos = lp
        elif _json_equal(lp, bp):
            chosen_pos = sp
        else:
            chosen_pos = lp if lp is not None else sp
        if chosen_pos is not None:
            merged_positions[nid] = copy.deepcopy(chosen_pos)

    b_groups_raw = base_definition.get("groups")
    s_groups_raw = server_definition.get("groups")
    l_groups_raw = local_definition.get("groups")
    b_groups = {
        str(g["id"]): g for g in (b_groups_raw or []) if isinstance(g, Mapping) and isinstance(g.get("id"), str)
    }
    s_groups = {
        str(g["id"]): g for g in (s_groups_raw or []) if isinstance(g, Mapping) and isinstance(g.get("id"), str)
    }
    l_groups = {
        str(g["id"]): g for g in (l_groups_raw or []) if isinstance(g, Mapping) and isinstance(g.get("id"), str)
    }
    merged_groups: list[dict[str, Any]] = []
    for gid in _ordered_union(list(s_groups), list(l_groups), list(b_groups)):
        bg, sg, lg = b_groups.get(gid), s_groups.get(gid), l_groups.get(gid)
        if bg is None:
            chosen_g = sg if sg is not None else lg
        elif sg is None and lg is None:
            chosen_g = None
        elif sg is None:
            chosen_g = None if _json_equal(bg, lg) else lg
        elif lg is None:
            chosen_g = None if _json_equal(bg, sg) else sg
        elif _json_equal(bg, sg):
            chosen_g = lg
        else:
            chosen_g = sg
        if chosen_g is not None:
            clean_g = copy.deepcopy(dict(chosen_g))
            raw_nids = clean_g.get("node_ids")
            if isinstance(raw_nids, list):
                clean_g["node_ids"] = [nid for nid in raw_nids if isinstance(nid, str) and nid in merged_nodes_map]
            merged_groups.append(clean_g)

    schema_version = server_definition.get("schema_version") or base_definition.get("schema_version") or 2
    merged_definition: dict[str, Any] = {
        "schema_version": schema_version,
        "nodes": merged_nodes_list,
        "edges": merged_edges_list,
    }
    if merged_positions or "positions" in server_definition or "positions" in local_definition:
        merged_definition["positions"] = merged_positions
    if merged_groups or "groups" in server_definition or "groups" in local_definition:
        merged_definition["groups"] = merged_groups

    # 6. 精确计算相对基线的增删改摘要统计
    added_nodes = sum(1 for nid in merged_nodes_map if nid not in base_nodes)
    removed_nodes = sum(1 for nid in base_nodes if nid not in merged_nodes_map)
    updated_nodes = sum(
        1
        for nid, m_node in merged_nodes_map.items()
        if nid in base_nodes and not _json_equal(_node_semantics(base_nodes[nid]), _node_semantics(m_node))
    )
    added_edges = sum(1 for eid in merged_edges_map if eid not in base_edges)
    removed_edges = sum(1 for eid in base_edges if eid not in merged_edges_map)
    updated_edges = sum(
        1 for eid, m_edge in merged_edges_map.items() if eid in base_edges and not _json_equal(base_edges[eid], m_edge)
    )

    summary = dto.CanvasThreeWayMergeSummary(
        added_nodes=added_nodes,
        updated_nodes=updated_nodes,
        removed_nodes=removed_nodes,
        added_edges=added_edges,
        updated_edges=updated_edges,
        removed_edges=removed_edges,
        conflict_count=len(unresolved_conflicts),
    )

    return ThreeWayMergeOutcome(
        can_auto_merge=(total_detected_conflicts == 0),
        conflicts=unresolved_conflicts,
        resolved_conflict_count=resolved_count,
        merged_name=merged_name,
        merged_definition=merged_definition,
        merged_parameters=merged_parameters,
        summary=summary,
    )


async def _load_base_version_snapshot(
    db: AsyncSession,
    *,
    canvas_id: UUID,
    base_version: int,
) -> AnalysisCanvasVersion:
    snapshot = await db.scalar(
        sa.select(AnalysisCanvasVersion).where(
            AnalysisCanvasVersion.canvas_id == canvas_id,
            AnalysisCanvasVersion.version == base_version,
        )
    )
    if snapshot is None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"画布历史基线版本 v{base_version} 快照不存在，无法执行三方合并",
            detail={"reason": "base_version_not_found", "base_version": base_version},
        )
    return snapshot


async def _ensure_editable_canvas_for_merge(
    ctx: TenantContext,
    db: AsyncSession,
    canvas_id: UUID,
    *,
    for_update: bool,
) -> AnalysisCanvas:
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    canvas = await db.get(AnalysisCanvas, canvas_id, with_for_update=for_update)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    access = await canvas_access(ctx, db, canvas)
    if not access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if canvas.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
        if proj.archived:
            raise AppError(ErrorCode.PERMISSION_DENIED, "已归档项目不可合并画布")
    if not access.can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号无权编辑该画布")
    return canvas


async def preview_canvas_three_way_merge(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    payload: dto.CanvasThreeWayMergePreviewRequest,
) -> dto.CanvasThreeWayMergePreviewResponse:
    """基于历史基线版本快照计算画布三方合并预览与结构化冲突清单（只读，不落盘）。"""
    _require_collab_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    canvas = await _ensure_editable_canvas_for_merge(ctx, db, canvas_id, for_update=False)

    dep_ids = extract_dataset_ids_from_definition(canvas.definition) | canvas.dataset_ids
    if not await check_dependencies_authorized(ctx, db, dep_ids, project_id=canvas.project_id):
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")

    base_snapshot = await _load_base_version_snapshot(db, canvas_id=canvas_id, base_version=payload.base_version)
    outcome = compute_three_way_merge(
        base_name=base_snapshot.name,
        server_name=canvas.name,
        local_name=payload.local_name,
        base_definition=base_snapshot.definition,
        server_definition=canvas.definition,
        local_definition=payload.local_definition,
        base_parameters=base_snapshot.parameters,
        server_parameters=canvas.parameters,
        local_parameters=payload.local_parameters,
    )
    return dto.CanvasThreeWayMergePreviewResponse(
        canvas_id=canvas.id,
        base_version=payload.base_version,
        server_version=canvas.version,
        can_auto_merge=outcome.can_auto_merge,
        conflicts=outcome.conflicts,
        merged_name=outcome.merged_name,
        merged_definition=outcome.merged_definition,
        merged_parameters=outcome.merged_parameters,
        summary=outcome.summary,
    )


async def apply_canvas_three_way_merge(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    payload: dto.CanvasThreeWayMergeApplyRequest,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock = utc_now,
) -> dto.CanvasThreeWayMergeApplyResponse:
    """将三方合并结果与人工冲突裁决正式落盘：复用 save_canvas 全量校验、AI 草稿确认、组织匹配授权与语义推演。"""
    _require_collab_employee(ctx)
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    account_id, employee_id = _require_collab_employee(ctx)
    canvas = await _ensure_editable_canvas_for_merge(ctx, db, canvas_id, for_update=True)

    if canvas.version != payload.expected_server_version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "画布服务端版本已变更，请重新预览冲突后再合并",
            detail={
                "expected_server_version": payload.expected_server_version,
                "current_server_version": canvas.version,
            },
        )

    base_snapshot = await _load_base_version_snapshot(db, canvas_id=canvas_id, base_version=payload.base_version)
    outcome = compute_three_way_merge(
        base_name=base_snapshot.name,
        server_name=canvas.name,
        local_name=payload.local_name,
        base_definition=base_snapshot.definition,
        server_definition=canvas.definition,
        local_definition=payload.local_definition,
        base_parameters=base_snapshot.parameters,
        server_parameters=canvas.parameters,
        local_parameters=payload.local_parameters,
        resolutions=payload.resolutions,
    )

    if outcome.conflicts:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "仍存在未裁决的三方合并冲突，请先逐项选择保留服务端或本地版本",
            detail={"missing_conflict_keys": [item.conflict_key for item in outcome.conflicts]},
        )

    merged_name = outcome.merged_name.strip()
    if not merged_name or len(merged_name) > 80:
        raise AppError(ErrorCode.VALIDATION_FAILED, "合并后的画布名称长度必须为 1–80 个字符")

    try:
        merged_plan = Plan.model_validate(outcome.merged_definition)
    except ValidationError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "合并后的画布定义不符合节点与连线结构校验要求") from exc

    graph = PlanGraph(merged_plan)
    if graph.issues:
        raise invalid_plan(graph.issues)

    try:
        merged_params = [Parameter.model_validate(item) for item in outcome.merged_parameters]
    except ValidationError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "合并后的配方参数声明格式无效") from exc
    if merged_params and not canvas.is_recipe:
        raise AppError(ErrorCode.VALIDATION_FAILED, "只有配方画布可声明参数")

    for node in merged_plan.nodes:
        if isinstance(node, SubflowNode) and subflow_contains_python(node):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "子流程暂不支持内嵌 Python 节点，请在主画布使用顶层 Python 节点并逐项确认",
            )

    verified_refs = await collect_verified_asset_ref_ids(ctx, db, merged_plan)
    check_constants(merged_plan, merged_params, merged_name, verified_ref_ids=verified_refs)

    # 校验合并后引用的全部规则集未越权指向无权访问的私有项目
    for rule_id_str in extract_rule_versions_from_definition(merged_plan.model_dump(mode="json")):
        rule_set = await db.get(AnalysisRuleSet, UUID(rule_id_str))
        if rule_set is not None and rule_set.project_id is not None:
            r_proj = await evaluate_project_access(db, ctx=ctx, project_id=rule_set.project_id)
            if not r_proj.can_read:
                raise AppError(ErrorCode.PERMISSION_DENIED, "合并后的画布引用了无权访问的私有项目规则集")

    # 核验合并前后涉及的全部数据集均对当前编辑者具有读权并加共享行锁（与 save_canvas 口径一致）
    all_dataset_ids = canvas.dataset_ids | merged_plan.dataset_ids
    if await authorized_dependencies(
        ctx, db, all_dataset_ids, lock=True, project_id=canvas.project_id
    ) is None or not await check_dependencies_authorized(
        ctx,
        db,
        all_dataset_ids,
        project_id=canvas.project_id,
        lock=True,
        required_operation="read",
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "合并后的画布依赖了不可用或无权访问的数据集")

    server_plan = stored_plan(canvas)
    old_params = [Parameter.model_validate(item) for item in (canvas.parameters or [])]
    prev_ver = canvas.version
    merged_version = prev_ver + 1

    # 统一执行与 save_canvas 完全一致的 AI SQL 人工确认、Python 草稿来源不可篡改与签章保留/清空规则
    # 三方合并产生的新 Python 节点绝不自动盖章，必须人工二次核对确认后方可执行
    known = await known_drafts(ctx, db, merged_plan)
    existing_confirmations = copy.deepcopy(canvas.confirmations or {})
    new_confirmations, new_provenance = resolve_canvas_code_governance(
        ctx,
        plan=merged_plan,
        parameters=merged_params,
        original=server_plan,
        existing_parameters=old_params,
        existing_confirmations=existing_confirmations,
        existing_provenance=canvas.python_provenance or {},
        new_version=merged_version,
        known=known,
        sql_confirmations=payload.sql_confirmations,
        clock=clock,
        auto_stamp_new_user_python=False,
    )

    # 与 save_canvas 共用完整的数据源视图加载、组织匹配授权（raise_on_denied=True）与结构语义推演
    await validate_canvas_semantics_for_write(
        ctx,
        db,
        platform,
        graph=graph,
        parameters=merged_params,
        project_id=canvas.project_id,
        box=box,
        settings=settings,
    )

    now = read_clock(clock)

    # 防御性兜底：若当前版本尚无历史快照（如老画布），落盘前先补录当前版本快照
    current_snap_exists = await db.scalar(
        sa.select(AnalysisCanvasVersion.id).where(
            AnalysisCanvasVersion.canvas_id == canvas_id,
            AnalysisCanvasVersion.version == prev_ver,
        )
    )
    if current_snap_exists is None:
        insp = sa.inspect(canvas)
        raw_updated = None if "updated_at" in insp.unloaded else canvas.updated_at
        await record_canvas_version_snapshot(
            db,
            canvas=canvas,
            actor_employee_id=canvas.created_by,
            note="三方合并前自动补录基线快照",
            created_at=raw_updated or now,
        )

    old_python_nodes = {n.id: n for n in server_plan.nodes if isinstance(n, PythonNode)}
    new_python_nodes = {n.id: n for n in merged_plan.nodes if isinstance(n, PythonNode)}
    python_confirmations_cleared = bool(set(existing_confirmations) - set(new_confirmations)) or any(
        nid not in new_confirmations and (nid not in old_python_nodes or old_python_nodes[nid] != node)
        for nid, node in new_python_nodes.items()
    )

    merged_def_json = merged_plan.model_dump(mode="json")
    merged_params_json = [p.model_dump(mode="json") for p in merged_params]

    canvas.name = merged_name
    canvas.definition = merged_def_json
    canvas.parameters = merged_params_json
    canvas.version = merged_version
    canvas.updated_at = now
    canvas.confirmations = new_confirmations
    canvas.python_provenance = new_provenance

    existing_deps = {dep.dataset_id: dep for dep in canvas.dependencies}
    canvas.dependencies = [
        existing_deps[did] if did in existing_deps else CanvasDataset(canvas_id=canvas.id, dataset_id=did)
        for did in sorted(merged_plan.dataset_ids)
    ]
    await db.flush()

    await record_canvas_version_snapshot(
        db,
        canvas=canvas,
        actor_employee_id=employee_id,
        note=f"三方冲突合并（基于 v{payload.base_version} 与 v{prev_ver}）",
        created_at=now,
    )

    merge_strategy = "auto" if outcome.resolved_conflict_count == 0 else "manual_resolution"
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_CANVAS_MERGE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_canvas",
        target_id=canvas.id,
        detail={
            "canvas_id": str(canvas.id),
            "base_version": payload.base_version,
            "server_version": prev_ver,
            "merged_version": merged_version,
            "conflict_count": outcome.resolved_conflict_count,
            "merge_strategy": merge_strategy,
        },
    )
    await db.commit()

    return dto.CanvasThreeWayMergeApplyResponse(
        canvas_id=canvas.id,
        base_version=payload.base_version,
        previous_server_version=prev_ver,
        merged_version=merged_version,
        resolved_conflict_count=outcome.resolved_conflict_count,
        python_confirmations_cleared=python_confirmations_cleared,
        merged_name=merged_name,
        merged_definition=merged_def_json,
        merged_parameters=merged_params_json,
    )


# ---------------------------------------------------------------------------
# 3. 节点评论 @提及 站内通知辅助函数
# ---------------------------------------------------------------------------


def extract_mention_tokens(body: str) -> list[str]:
    """从评论正文提取去重保序的 `@工号` / `@姓名` 令牌（自动跳过邮箱地址）。"""
    seen: set[str] = set()
    tokens: list[str] = []
    for match in _MENTION_PATTERN.finditer(body):
        token = match.group(1).strip()
        if token and token not in seen:
            seen.add(token)
            tokens.append(token)
    return tokens


async def notify_comment_mentions(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    canvas: AnalysisCanvas,
    node_id: str,
    comment_id: UUID,
    body: str,
    platform: AsyncSession | None = None,
    platform_engine: AsyncEngine | None = None,
    now: datetime | None = None,
) -> int:
    """解析评论正文中的 `@工号`/`@姓名` 并通过 notify() 发送站内提及提醒。

    安全底线：
    - 仅匹配当前画布所属项目成员（或独立画布显式授权协作者）中的同租户活跃 `EmployeeType.MEMBER`；
    - 严格排除评论作者本人，严禁跨项目越权通知非成员；
    - 仅经由 `app.notifications.notify.notify()` 写入，绝不直写 `notifications` 表，且不自行 commit。
    """
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        return 0

    tokens = extract_mention_tokens(body)
    if not tokens:
        return 0

    eligible_ids = await _load_canvas_collaborator_employee_ids(db, canvas)
    eligible_ids.discard(ctx.employee_id)
    if not eligible_ids:
        return 0

    candidates = (
        await db.scalars(
            sa.select(Employee)
            .where(
                Employee.id.in_(eligible_ids),
                Employee.employee_type == EmployeeType.MEMBER.value,
                Employee.account_id.is_not(None),
            )
            .order_by(Employee.id.asc())
        )
    ).all()
    if not candidates:
        return 0

    if platform is not None:
        active_accounts = await _filter_active_member_account_ids(
            platform,
            tenant_id=ctx.tenant_id,
            account_ids=(emp.account_id for emp in candidates if emp.account_id is not None),
        )
        candidates = [emp for emp in candidates if emp.account_id in active_accounts]
        if not candidates:
            return 0

    by_emp_no_lower: dict[str, Employee] = {}
    by_display_name: dict[str, list[Employee]] = {}
    for emp in candidates:
        if emp.employee_no:
            by_emp_no_lower[emp.employee_no.strip().lower()] = emp
        clean_name = emp.display_name.strip()
        if clean_name:
            by_display_name.setdefault(clean_name, []).append(emp)

    matched: list[Employee] = []
    matched_ids: set[UUID] = set()
    for token in tokens:
        by_no = by_emp_no_lower.get(token.lower())
        if by_no is not None:
            if by_no.id not in matched_ids:
                matched_ids.add(by_no.id)
                matched.append(by_no)
            continue
        for by_name in by_display_name.get(token, ()):
            if by_name.id not in matched_ids:
                matched_ids.add(by_name.id)
                matched.append(by_name)

    if not matched:
        return 0

    # 对齐 list_node_comments 读权边界：仅向对画布及全部依赖数据集具备实时读权的协作者发站内提及通知
    authorized_matched: list[Employee] = []
    for emp in matched:
        if emp.account_id is None:
            continue
        emp_ctx = await _build_candidate_employee_context(
            ctx,
            db,
            platform=platform,
            employee=emp,
        )
        if not has_permission(emp_ctx, ANALYSIS_CANVAS_READ):
            continue
        emp_access = await canvas_access(emp_ctx, db, canvas)
        if not emp_access.can_read:
            continue
        if await authorized_dependencies(emp_ctx, db, canvas.dataset_ids, project_id=canvas.project_id) is None:
            continue
        authorized_matched.append(emp)

    if not authorized_matched:
        return 0

    actor_name = await _get_actor_display_name(db, ctx.employee_id)
    canvas_name = (canvas.name or "").strip()[:120] or "分析画布"
    clean_node_id = (node_id or "").strip()[:64] or "node"
    collapsed_body = " ".join(body.split())
    excerpt = collapsed_body[:200] if collapsed_body else "（评论内容）"

    notified_count = 0
    for emp in authorized_matched:
        if emp.account_id is None:
            continue
        res = await notify(
            db,
            recipients=[EmployeeRecipient(employee_id=emp.id, account_id=emp.account_id)],
            template=TemplateCode.ANALYSIS_COMMENT_MENTION,
            variables={
                "actor_name": actor_name,
                "canvas_name": canvas_name,
                "node_id": clean_node_id,
                "excerpt": excerpt,
            },
            dedupe_key=f"analysis_comment_mention:{comment_id}:{emp.id}",
            link=None,
            tenant_id=ctx.tenant_id,
            platform_engine=platform_engine,
            now=now,
        )
        notified_count += len(res.created_ids)
    return notified_count


# ---------------------------------------------------------------------------
# 4. 成果审核流（画布 / 报告 / 仪表盘，双人防自审）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _DeliverableTargetInfo:
    target_kind: AnalysisDeliverableKind
    target_id: UUID
    project_id: UUID | None
    title: str
    version: int
    owner_employee_id: UUID
    can_read: bool
    can_edit: bool
    archived: bool
    project_role: AnalysisProjectRole | None


async def _build_candidate_employee_context(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    platform: AsyncSession | None,
    employee: Employee,
) -> TenantContext:
    """为同租户候选协作者/审核人构造实时 TenantContext，用于对齐读权判定。"""
    grants = await load_tenant_grants(
        db,
        tenant_id=ctx.tenant_id,
        employee_id=employee.id,
        plan_permissions=ctx.plan_permissions,
        platform_session=platform,
    )
    return TenantContext(
        tenant_id=ctx.tenant_id,
        tenant_code=ctx.tenant_code,
        tenant_name=ctx.tenant_name,
        account_id=employee.account_id,
        employee_id=employee.id,
        session_id=None,
        session_version=1,
        plan_permissions=ctx.plan_permissions,
        request_id=ctx.request_id,
        grants=grants,
    )


async def _load_deliverable_target(
    ctx: TenantContext,
    db: AsyncSession,
    target_kind: AnalysisDeliverableKind,
    target_id: UUID,
) -> _DeliverableTargetInfo | None:
    if target_kind is AnalysisDeliverableKind.CANVAS:
        canvas = await db.get(AnalysisCanvas, target_id)
        if canvas is None:
            return None
        access = await canvas_access(ctx, db, canvas)
        archived = False
        project_role: AnalysisProjectRole | None = None
        if canvas.project_id is not None:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
            project_role = proj.role
            archived = proj.archived
            if not proj.can_read:
                return _DeliverableTargetInfo(
                    target_kind=target_kind,
                    target_id=canvas.id,
                    project_id=canvas.project_id,
                    title=canvas.name,
                    version=canvas.version,
                    owner_employee_id=canvas.created_by,
                    can_read=False,
                    can_edit=False,
                    archived=archived,
                    project_role=None,
                )
        can_edit = (not archived) and access.can_edit and has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
        return _DeliverableTargetInfo(
            target_kind=target_kind,
            target_id=canvas.id,
            project_id=canvas.project_id,
            title=canvas.name,
            version=canvas.version,
            owner_employee_id=canvas.created_by,
            can_read=access.can_read,
            can_edit=can_edit,
            archived=archived,
            project_role=project_role,
        )

    if target_kind is AnalysisDeliverableKind.REPORT:
        report = await db.get(AnalysisReport, target_id)
        if report is None:
            return None
        if report.project_id is not None:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=report.project_id)
            can_read = proj.can_read
            can_edit = proj.can_edit_assets and has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
            archived = proj.archived
            project_role = proj.role
        else:
            is_owner = report.owner_employee_id == ctx.employee_id
            has_manage = has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
            can_read = is_owner or has_manage
            can_edit = can_read
            archived = False
            project_role = None
        return _DeliverableTargetInfo(
            target_kind=target_kind,
            target_id=report.id,
            project_id=report.project_id,
            title=report.title,
            version=report.version,
            owner_employee_id=report.owner_employee_id,
            can_read=can_read,
            can_edit=can_edit,
            archived=archived,
            project_role=project_role,
        )

    dashboard = await db.get(AnalysisDashboard, target_id)
    if dashboard is None:
        return None
    if dashboard.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=dashboard.project_id)
        can_read = proj.can_read
        can_edit = proj.can_edit_assets and has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
        archived = proj.archived
        project_role = proj.role
    else:
        is_owner = dashboard.owner_employee_id == ctx.employee_id
        has_manage = has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
        can_read = is_owner or has_manage
        can_edit = can_read
        archived = False
        project_role = None
    return _DeliverableTargetInfo(
        target_kind=target_kind,
        target_id=dashboard.id,
        project_id=dashboard.project_id,
        title=dashboard.name,
        version=dashboard.version,
        owner_employee_id=dashboard.owner_employee_id,
        can_read=can_read,
        can_edit=can_edit,
        archived=archived,
        project_role=project_role,
    )


def _compute_review_action_flags(
    ctx: TenantContext,
    row: AnalysisDeliverableReview,
    *,
    target_can_read: bool,
    archived: bool,
    project_role: AnalysisProjectRole | None,
) -> tuple[bool, bool]:
    """计算当前登录员工对单条审核工单的 (can_decide, can_cancel) 能力标记。"""
    if row.status != AnalysisDeliverableReviewStatus.PENDING.value or archived or ctx.employee_id is None:
        return False, False

    is_project_owner = project_role is AnalysisProjectRole.OWNER
    can_cancel = row.requester_employee_id == ctx.employee_id or is_project_owner

    is_self = row.requester_employee_id == ctx.employee_id or row.requester_account_id == ctx.account_id
    designated_ok = row.reviewer_employee_id is None or row.reviewer_employee_id == ctx.employee_id or is_project_owner
    has_reviewer_capability = (
        target_can_read
        and project_role is not AnalysisProjectRole.VIEWER
        and (
            has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
            or project_role in {AnalysisProjectRole.OWNER, AnalysisProjectRole.EDITOR}
        )
    )
    can_decide = (not is_self) and designated_ok and has_reviewer_capability
    return can_decide, can_cancel


def _to_review_item(
    row: AnalysisDeliverableReview,
    *,
    ctx: TenantContext,
    names: Mapping[UUID, str],
    can_decide: bool,
    can_cancel: bool,
) -> dto.DeliverableReviewItem:
    def _name_for(emp_id: UUID | None) -> str | None:
        if emp_id is None:
            return None
        fallback = "我" if emp_id == ctx.employee_id else "协作者"
        return names.get(emp_id, fallback)

    req_name = _name_for(row.requester_employee_id) or "协作者"
    return dto.DeliverableReviewItem(
        id=row.id,
        project_id=row.project_id,
        target_kind=AnalysisDeliverableKind(row.target_kind),
        target_id=row.target_id,
        target_version=row.target_version,
        title=row.title,
        summary=row.summary,
        status=AnalysisDeliverableReviewStatus(row.status),
        requester_employee_id=row.requester_employee_id,
        requester_name=req_name,
        reviewer_employee_id=row.reviewer_employee_id,
        reviewer_name=_name_for(row.reviewer_employee_id),
        decision_note=row.decision_note,
        decided_by_employee_id=row.decided_by_employee_id,
        decided_by_name=_name_for(row.decided_by_employee_id),
        decided_at=row.decided_at,
        version=row.version,
        can_decide=can_decide,
        can_cancel=can_cancel,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _collect_pending_review_recipients(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    target: _DeliverableTargetInfo,
    requester_employee_id: UUID,
    reviewer: Employee | None,
) -> list[EmployeeRecipient]:
    if reviewer is not None:
        if reviewer.account_id is None:
            return []
        return [EmployeeRecipient(employee_id=reviewer.id, account_id=reviewer.account_id)]

    candidate_emp_ids: set[UUID] = set()
    if target.project_id is not None:
        candidate_emp_ids = await _load_project_member_employee_ids(
            db,
            target.project_id,
            allowed_roles=frozenset({AnalysisProjectRole.OWNER.value, AnalysisProjectRole.EDITOR.value}),
        )
    elif target.owner_employee_id != requester_employee_id:
        candidate_emp_ids.add(target.owner_employee_id)
    candidate_emp_ids.discard(requester_employee_id)
    if not candidate_emp_ids:
        return []

    rows = (
        await db.scalars(
            sa.select(Employee)
            .where(
                Employee.id.in_(candidate_emp_ids),
                Employee.employee_type == EmployeeType.MEMBER.value,
                Employee.account_id.is_not(None),
            )
            .order_by(Employee.id.asc())
        )
    ).all()
    if not rows:
        return []
    active_accounts = await _filter_active_member_account_ids(
        platform,
        tenant_id=ctx.tenant_id,
        account_ids=(emp.account_id for emp in rows if emp.account_id is not None),
    )
    return [
        EmployeeRecipient(employee_id=emp.id, account_id=emp.account_id)
        for emp in rows
        if emp.account_id is not None and emp.account_id in active_accounts
    ]


async def create_deliverable_review(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.CreateDeliverableReviewRequest,
    clock: UtcClock = utc_now,
    *,
    platform_engine: AsyncEngine | None = None,
) -> dto.DeliverableReviewItem:
    """提交分析成果（画布 / 报告 / 仪表盘）审核工单，防重复 pending、校验指定复核人并发送待审核通知与审计。"""
    _require_collab_employee(ctx)
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    account_id, employee_id = _require_collab_employee(ctx)

    target = await _load_deliverable_target(ctx, db, payload.target_kind, payload.target_id)
    if target is None or not target.can_read:
        raise AppError(ErrorCode.NOT_FOUND, "待审核分析成果不存在或无权访问")
    if target.archived:
        raise AppError(ErrorCode.PERMISSION_DENIED, "已归档项目不可提交成果审核")
    if not target.can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号无权提交该分析成果审核")

    reviewer: Employee | None = None
    if payload.reviewer_employee_id is not None:
        if payload.reviewer_employee_id == employee_id:
            raise AppError(ErrorCode.VALIDATION_FAILED, "不能指定提交人本人作为成果审核人")
        reviewer = await db.get(Employee, payload.reviewer_employee_id)
        if reviewer is None or reviewer.employee_type != EmployeeType.MEMBER.value or reviewer.account_id is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "指定的审核人不是本租户有效成员")
        active_accounts = await _filter_active_member_account_ids(
            platform,
            tenant_id=ctx.tenant_id,
            account_ids=(reviewer.account_id,),
        )
        if reviewer.account_id not in active_accounts:
            raise AppError(ErrorCode.VALIDATION_FAILED, "指定的审核人账号或租户成员状态不可用")
        if target.project_id is not None:
            project_member_ids = await _load_project_member_employee_ids(db, target.project_id)
            if reviewer.id not in project_member_ids:
                raise AppError(ErrorCode.VALIDATION_FAILED, "指定的审核人不是该分析项目的有效成员")
        else:
            reviewer_ctx = await _build_candidate_employee_context(
                ctx,
                db,
                platform=platform,
                employee=reviewer,
            )
            reviewer_target = await _load_deliverable_target(
                reviewer_ctx,
                db,
                payload.target_kind,
                payload.target_id,
            )
            if (
                not has_permission(reviewer_ctx, ANALYSIS_CANVAS_READ)
                or reviewer_target is None
                or not reviewer_target.can_read
            ):
                raise AppError(ErrorCode.VALIDATION_FAILED, "指定的审核人无权查看该分析成果")

    # 按目标对象加事务级咨询锁，避免并发重复创建同一目标的 pending 工单触发底层唯一索引异常
    await db.execute(
        sa.select(
            sa.func.pg_advisory_xact_lock(
                sa.func.hashtextextended(
                    f"analysis_deliverable_review:{payload.target_kind.value}:{payload.target_id}",
                    0,
                )
            )
        )
    )

    existing_pending = await db.scalar(
        sa.select(AnalysisDeliverableReview.id).where(
            AnalysisDeliverableReview.target_kind == payload.target_kind.value,
            AnalysisDeliverableReview.target_id == payload.target_id,
            AnalysisDeliverableReview.status == AnalysisDeliverableReviewStatus.PENDING.value,
        )
    )
    if existing_pending is not None:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "该分析成果已存在待处理的审核工单，请勿重复提交",
            detail={"pending_review_id": str(existing_pending)},
        )

    now = read_clock(clock)
    clean_title = target.title.strip()[:120] or _DELIVERABLE_KIND_LABELS[payload.target_kind]
    review = AnalysisDeliverableReview(
        id=uuid4(),
        project_id=target.project_id,
        target_kind=payload.target_kind.value,
        target_id=target.target_id,
        target_version=target.version,
        title=clean_title,
        summary=payload.summary,
        status=AnalysisDeliverableReviewStatus.PENDING.value,
        requester_account_id=account_id,
        requester_employee_id=employee_id,
        reviewer_employee_id=reviewer.id if reviewer is not None else None,
        decision_note=None,
        decided_by_employee_id=None,
        decided_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    db.add(review)
    await db.flush()

    recipients = await _collect_pending_review_recipients(
        ctx,
        db,
        platform,
        target=target,
        requester_employee_id=employee_id,
        reviewer=reviewer,
    )
    if recipients:
        requester_name = await _get_actor_display_name(db, employee_id)
        await notify(
            db,
            recipients=recipients,
            template=TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_PENDING,
            variables={
                "requester_name": requester_name,
                "target_kind_label": _DELIVERABLE_KIND_LABELS[payload.target_kind],
                "target_title": clean_title,
                "target_version": target.version,
            },
            dedupe_key=f"analysis_deliverable_review_pending:{review.id}",
            link=None,
            tenant_id=ctx.tenant_id,
            platform_engine=platform_engine,
            now=now,
        )

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_DELIVERABLE_REVIEW,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_deliverable_review",
        target_id=review.id,
        detail={
            "review_id": str(review.id),
            "target_kind": review.target_kind,
            "target_id": str(review.target_id),
            "target_version": review.target_version,
            "operation": "create",
            "status": review.status,
        },
    )

    emp_ids = [review.requester_employee_id]
    if review.reviewer_employee_id is not None:
        emp_ids.append(review.reviewer_employee_id)
    names = await _resolve_employee_names(ctx, db, emp_ids)
    can_decide, can_cancel = _compute_review_action_flags(
        ctx,
        review,
        target_can_read=target.can_read,
        archived=target.archived,
        project_role=target.project_role,
    )
    item = _to_review_item(
        review,
        ctx=ctx,
        names=names,
        can_decide=can_decide,
        can_cancel=can_cancel,
    )
    await db.commit()
    return item


async def list_deliverable_reviews(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    platform: AsyncSession | None = None,
    target_kind: AnalysisDeliverableKind | None = None,
    target_id: UUID | None = None,
    project_id: UUID | None = None,
    status: AnalysisDeliverableReviewStatus | None = None,
) -> dto.DeliverableReviewListResponse:
    """列出当前用户有权查看的分析成果审核工单，按实时项目与成果权限严格隔离。"""
    _require_collab_employee(ctx)
    if platform is not None:
        await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")

    accessible_projects = await list_accessible_project_ids(db, ctx=ctx)

    stmt = sa.select(AnalysisDeliverableReview).order_by(
        AnalysisDeliverableReview.created_at.desc(),
        AnalysisDeliverableReview.id.desc(),
    )
    if target_kind is not None:
        stmt = stmt.where(AnalysisDeliverableReview.target_kind == target_kind.value)
    if target_id is not None:
        stmt = stmt.where(AnalysisDeliverableReview.target_id == target_id)
    if project_id is not None:
        stmt = stmt.where(AnalysisDeliverableReview.project_id == project_id)
    if status is not None:
        stmt = stmt.where(AnalysisDeliverableReview.status == status.value)

    rows = (await db.scalars(stmt)).all()
    if not rows:
        return dto.DeliverableReviewListResponse(items=[])

    project_access_cache: dict[UUID, tuple[bool, bool, AnalysisProjectRole | None]] = {}
    target_cache: dict[tuple[AnalysisDeliverableKind, UUID], _DeliverableTargetInfo | None] = {}

    visible_entries: list[tuple[AnalysisDeliverableReview, bool, bool]] = []
    emp_ids: set[UUID] = set()

    for row in rows:
        archived = False
        project_role: AnalysisProjectRole | None = None
        if row.project_id is not None:
            if row.project_id not in accessible_projects:
                continue
            cached_proj = project_access_cache.get(row.project_id)
            if cached_proj is None:
                p_res = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
                cached_proj = (p_res.can_read, p_res.archived, p_res.role)
                project_access_cache[row.project_id] = cached_proj
            proj_can_read, archived, project_role = cached_proj
            if not proj_can_read:
                continue

        kind_enum = AnalysisDeliverableKind(row.target_kind)
        t_key = (kind_enum, row.target_id)
        if t_key not in target_cache:
            target_cache[t_key] = await _load_deliverable_target(ctx, db, kind_enum, row.target_id)
        target_info = target_cache[t_key]

        if target_info is not None:
            if not target_info.can_read:
                continue
            target_can_read = True
        else:
            # 目标对象已被删除时：项目成果对项目成员留痕可见，独立成果仅发起人/指定审核人留痕可见
            if row.project_id is None and ctx.employee_id not in {
                row.requester_employee_id,
                row.reviewer_employee_id,
            }:
                continue
            target_can_read = False

        can_decide, can_cancel = _compute_review_action_flags(
            ctx,
            row,
            target_can_read=target_can_read,
            archived=archived,
            project_role=project_role,
        )
        visible_entries.append((row, can_decide, can_cancel))
        emp_ids.add(row.requester_employee_id)
        if row.reviewer_employee_id is not None:
            emp_ids.add(row.reviewer_employee_id)
        if row.decided_by_employee_id is not None:
            emp_ids.add(row.decided_by_employee_id)

    names = await _resolve_employee_names(ctx, db, emp_ids)
    items = [
        _to_review_item(row, ctx=ctx, names=names, can_decide=can_decide, can_cancel=can_cancel)
        for row, can_decide, can_cancel in visible_entries
    ]
    return dto.DeliverableReviewListResponse(items=items)


async def decide_deliverable_review(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    review_id: UUID,
    payload: dto.DecideDeliverableReviewRequest,
    clock: UtcClock = utc_now,
    *,
    platform_engine: AsyncEngine | None = None,
) -> dto.DeliverableReviewItem:
    """对分析成果审核工单执行通过、退回修改或撤回：行锁核对乐观锁与状态、防自审 403、发通知并写审计。"""
    _require_collab_employee(ctx)
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    account_id, employee_id = _require_collab_employee(ctx)

    review = await db.get(AnalysisDeliverableReview, review_id, with_for_update=True)
    if review is None:
        raise AppError(ErrorCode.NOT_FOUND, "审核工单不存在")

    archived = False
    project_role: AnalysisProjectRole | None = None
    if review.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=review.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "审核工单不存在")
        archived = proj.archived
        project_role = proj.role

    target_kind = AnalysisDeliverableKind(review.target_kind)
    target = await _load_deliverable_target(ctx, db, target_kind, review.target_id)
    if (
        target is not None
        and not target.can_read
        and not (payload.decision == "cancelled" and review.requester_employee_id == employee_id)
    ):
        raise AppError(ErrorCode.NOT_FOUND, "审核工单不存在")
    target_can_read = (
        target.can_read if target is not None else (review.project_id is not None and project_role is not None)
    )

    if archived:
        raise AppError(ErrorCode.PERMISSION_DENIED, "已归档项目不可变更成果审核状态")

    if review.version != payload.expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "审核工单版本已变更，请刷新后重试")

    if review.status != AnalysisDeliverableReviewStatus.PENDING.value:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "该审核工单已处理完成，不可重复操作")

    if payload.decision == "cancelled":
        if review.requester_employee_id != employee_id and project_role is not AnalysisProjectRole.OWNER:
            raise AppError(ErrorCode.PERMISSION_DENIED, "仅审核发起人或项目负责人可撤回该审核工单")
        new_status = AnalysisDeliverableReviewStatus.CANCELLED
    else:
        if review.requester_employee_id == employee_id or review.requester_account_id == account_id:
            raise AppError(ErrorCode.APPROVAL_SELF_REVIEW, "禁止自审：提交人不得审核自己发起的成果审核工单")
        if (
            review.reviewer_employee_id is not None
            and review.reviewer_employee_id != employee_id
            and project_role is not AnalysisProjectRole.OWNER
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "仅指定审核人或项目负责人可审核该工单")
        has_reviewer_capability = (
            target_can_read
            and project_role is not AnalysisProjectRole.VIEWER
            and (
                has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
                or project_role in {AnalysisProjectRole.OWNER, AnalysisProjectRole.EDITOR}
            )
        )
        if not has_reviewer_capability:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号无权审核该分析成果")
        if payload.decision == "approved":
            if target is None:
                raise AppError(
                    ErrorCode.OBJECT_VERSION_CONFLICT,
                    "待审核的分析成果已不存在，无法批准，请退回修改或撤回该审核工单",
                )
            if target.version != review.target_version:
                raise AppError(
                    ErrorCode.OBJECT_VERSION_CONFLICT,
                    "待审核的分析成果版本已发生变更，当前版本与提审版本不一致，请退回修改并重新提审",
                    detail={
                        "review_target_version": review.target_version,
                        "current_target_version": target.version,
                    },
                )
        new_status = (
            AnalysisDeliverableReviewStatus.APPROVED
            if payload.decision == "approved"
            else AnalysisDeliverableReviewStatus.CHANGES_REQUESTED
        )

    now = read_clock(clock)
    review.status = new_status.value
    review.decision_note = payload.decision_note
    review.decided_by_employee_id = employee_id
    review.decided_at = now
    review.version += 1
    review.updated_at = now
    await db.flush()
    await db.refresh(review, attribute_names=["updated_at"])

    notify_recipients: list[EmployeeRecipient] = []
    if review.requester_employee_id != employee_id:
        notify_recipients.append(
            EmployeeRecipient(employee_id=review.requester_employee_id, account_id=review.requester_account_id)
        )
    if (
        payload.decision == "cancelled"
        and review.reviewer_employee_id is not None
        and review.reviewer_employee_id != employee_id
    ):
        rev_emp = await db.get(Employee, review.reviewer_employee_id)
        if (
            rev_emp is not None
            and rev_emp.employee_type == EmployeeType.MEMBER.value
            and rev_emp.account_id is not None
        ):
            notify_recipients.append(EmployeeRecipient(employee_id=rev_emp.id, account_id=rev_emp.account_id))

    if notify_recipients:
        decider_name = await _get_actor_display_name(db, employee_id)
        await notify(
            db,
            recipients=notify_recipients,
            template=TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_DECIDED,
            variables={
                "decider_name": decider_name,
                "target_kind_label": _DELIVERABLE_KIND_LABELS[target_kind],
                "target_title": review.title[:120],
                "outcome_label": _DECISION_OUTCOME_LABELS[payload.decision],
            },
            dedupe_key=f"analysis_deliverable_review_decided:{review.id}:{new_status.value}",
            link=None,
            tenant_id=ctx.tenant_id,
            platform_engine=platform_engine,
            now=now,
        )

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_DELIVERABLE_REVIEW,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_deliverable_review",
        target_id=review.id,
        detail={
            "review_id": str(review.id),
            "target_kind": review.target_kind,
            "target_id": str(review.target_id),
            "target_version": review.target_version,
            "operation": payload.decision,
            "status": review.status,
        },
    )

    emp_ids = [review.requester_employee_id]
    if review.reviewer_employee_id is not None:
        emp_ids.append(review.reviewer_employee_id)
    if review.decided_by_employee_id is not None:
        emp_ids.append(review.decided_by_employee_id)
    names = await _resolve_employee_names(ctx, db, emp_ids)
    item = _to_review_item(
        review,
        ctx=ctx,
        names=names,
        can_decide=False,
        can_cancel=False,
    )
    await db.commit()
    return item


__all__ = [
    "PRESENCE_TTL_SECONDS",
    "ThreeWayMergeOutcome",
    "apply_canvas_three_way_merge",
    "compute_three_way_merge",
    "create_deliverable_review",
    "decide_deliverable_review",
    "extract_mention_tokens",
    "get_canvas_presence",
    "heartbeat_canvas_presence",
    "list_deliverable_reviews",
    "notify_comment_mentions",
    "preview_canvas_three_way_merge",
]
