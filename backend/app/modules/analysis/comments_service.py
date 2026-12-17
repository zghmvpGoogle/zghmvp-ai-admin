"""画布节点协作评论服务（P1-09 / #316）。

不注册为 AI 工具：节点评论属于画布协作讨论文本，不进入 AI 模型上下文，仅经受权前端画布协作面板访问。
"""

from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import evaluate_project_access
from app.auth.authorization import align_read_grants_to_snapshot, scope_filter_all
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import AnalysisCanvas, AnalysisNodeComment
from app.db.tenant.employees import Employee
from app.modules.analysis import collab_service
from app.modules.analysis import schemas as dto
from app.modules.analysis.validation import (
    authorized_dependencies,
    canvas_access,
    has_permission,
    require_permission,
    stored_plan,
)


@dataclass(frozen=True, slots=True)
class _CommentCanvasContext:
    canvas: AnalysisCanvas
    node_ids: frozenset[str]
    can_comment: bool
    can_moderate: bool


async def _load_comment_canvas_context(
    ctx: TenantContext,
    db: AsyncSession,
    canvas_id: UUID,
) -> _CommentCanvasContext:
    """实时核对画布读权、项目归属状态及全部依赖数据集读权；撤权后立即返回 NOT_FOUND，绝不泄露评论存在性。"""
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    row = await db.get(AnalysisCanvas, canvas_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    access = await canvas_access(ctx, db, row)
    if (
        not access.can_view
        or await authorized_dependencies(ctx, db, row.dataset_ids, project_id=row.project_id) is None
    ):
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")

    archived = False
    is_project_admin = False
    if row.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
        if not proj.can_read and not access.via_internal_share:
            raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
        archived = proj.archived
        is_project_admin = proj.can_manage_members

    plan = stored_plan(row)
    can_edit_canvas = access.can_edit and has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    can_moderate = (not archived) and (is_project_admin or access.is_owner or can_edit_canvas)
    return _CommentCanvasContext(
        canvas=row,
        node_ids=frozenset(n.id for n in plan.nodes),
        can_comment=(not archived) and access.can_interact,
        can_moderate=can_moderate,
    )


async def _resolve_employee_names(
    ctx: TenantContext,
    db: AsyncSession,
    employee_ids: Iterable[UUID],
) -> dict[UUID, str]:
    ids = {eid for eid in employee_ids if eid is not None}
    if not ids:
        return {}
    names: dict[UUID, str] = {}
    # 始终允许解析当前员工本人姓名（即便未获跨部门员工目录读权）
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


def _to_comment_item(
    row: AnalysisNodeComment,
    *,
    ctx: TenantContext,
    names: dict[UUID, str],
    can_comment: bool,
    can_moderate: bool,
) -> dto.AnalysisNodeCommentItem:
    can_act = can_comment and (can_moderate or row.author_employee_id == ctx.employee_id)
    author_fallback = "我" if row.author_employee_id == ctx.employee_id else "协作者"
    resolved_by_name: str | None = None
    if row.resolved_by_employee_id is not None:
        resolver_fallback = "我" if row.resolved_by_employee_id == ctx.employee_id else "协作者"
        resolved_by_name = names.get(row.resolved_by_employee_id, resolver_fallback)
    return dto.AnalysisNodeCommentItem(
        id=row.id,
        canvas_id=row.canvas_id,
        node_id=row.node_id,
        author_employee_id=row.author_employee_id,
        author_name=names.get(row.author_employee_id, author_fallback),
        body=row.body,
        resolved=row.resolved_at is not None,
        resolved_at=row.resolved_at,
        resolved_by_employee_id=row.resolved_by_employee_id,
        resolved_by_name=resolved_by_name,
        can_resolve=can_act,
        can_delete=can_act,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _require_comment_employee(ctx: TenantContext) -> tuple[UUID, UUID]:
    """确保评论读写仅由本租户员工人类账号执行，阻断服务账号与排障会话。"""
    account_id = ctx.require_human_account_id("节点评论仅供员工使用")
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "节点评论仅供本租户员工使用")
    return account_id, ctx.employee_id


async def list_node_comments(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    *,
    node_id: str | None = None,
    include_resolved: bool = True,
) -> dto.AnalysisNodeCommentList:
    """列出当前用户可读画布下的节点评论与逐节点计数。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    _require_comment_employee(ctx)
    context = await _load_comment_canvas_context(ctx, db, canvas_id)

    all_active = (
        await db.scalars(
            sa.select(AnalysisNodeComment)
            .where(
                AnalysisNodeComment.canvas_id == canvas_id,
                AnalysisNodeComment.deleted_at.is_(None),
            )
            .order_by(AnalysisNodeComment.created_at.asc(), AnalysisNodeComment.id.asc())
        )
    ).all()

    counts_by_node: dict[str, int] = {}
    unresolved_counts_by_node: dict[str, int] = {}
    filtered: list[AnalysisNodeComment] = []
    for row in all_active:
        counts_by_node[row.node_id] = counts_by_node.get(row.node_id, 0) + 1
        if row.resolved_at is None:
            unresolved_counts_by_node[row.node_id] = unresolved_counts_by_node.get(row.node_id, 0) + 1
        if node_id is not None and row.node_id != node_id:
            continue
        if not include_resolved and row.resolved_at is not None:
            continue
        filtered.append(row)

    employee_ids: list[UUID] = []
    for row in filtered:
        employee_ids.append(row.author_employee_id)
        if row.resolved_by_employee_id is not None:
            employee_ids.append(row.resolved_by_employee_id)
    names = await _resolve_employee_names(ctx, db, employee_ids)

    items = [
        _to_comment_item(
            row,
            ctx=ctx,
            names=names,
            can_comment=context.can_comment,
            can_moderate=context.can_moderate,
        )
        for row in filtered
    ]
    return dto.AnalysisNodeCommentList(
        canvas_id=canvas_id,
        items=items,
        counts_by_node=counts_by_node,
        unresolved_counts_by_node=unresolved_counts_by_node,
        can_comment=context.can_comment,
    )


async def create_node_comment(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    payload: dto.AnalysisNodeCommentCreate,
    clock: UtcClock,
    *,
    platform_engine: AsyncEngine | None = None,
) -> dto.AnalysisNodeCommentItem:
    """在指定画布节点发表评论，校验画布读/协作权、节点存在性并写入租户审计日志。"""
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    account_id, employee_id = _require_comment_employee(ctx)
    context = await _load_comment_canvas_context(ctx, db, canvas_id)
    if not context.can_comment:
        raise AppError(ErrorCode.PERMISSION_DENIED, "已归档项目仅可查看评论，不可发表新评论")
    if payload.node_id not in context.node_ids:
        raise AppError(ErrorCode.VALIDATION_FAILED, "目标节点不存在于当前画布定义中")

    now = read_clock(clock)
    comment = AnalysisNodeComment(
        id=uuid4(),
        canvas_id=canvas_id,
        node_id=payload.node_id,
        author_employee_id=employee_id,
        body=payload.body,
        resolved_at=None,
        resolved_by_employee_id=None,
        created_at=now,
        updated_at=now,
        deleted_at=None,
    )
    db.add(comment)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_NODE_COMMENT_CREATE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_node_comment",
        target_id=comment.id,
        detail={
            "canvas_id": str(canvas_id),
            "node_id": comment.node_id,
            "comment_id": str(comment.id),
        },
    )
    await collab_service.notify_comment_mentions(
        ctx,
        db,
        canvas=context.canvas,
        node_id=comment.node_id,
        comment_id=comment.id,
        body=comment.body,
        platform=platform,
        platform_engine=platform_engine,
        now=now,
    )
    names = await _resolve_employee_names(ctx, db, [employee_id])
    item = _to_comment_item(
        comment,
        ctx=ctx,
        names=names,
        can_comment=context.can_comment,
        can_moderate=context.can_moderate,
    )
    await db.commit()
    return item


async def resolve_node_comment(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    comment_id: UUID,
    payload: dto.AnalysisNodeCommentUpdate,
    clock: UtcClock,
) -> dto.AnalysisNodeCommentItem:
    """标记节点评论为已解决或重新打开；仅评论作者、画布编辑者或项目管理员可操作。"""
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    account_id, employee_id = _require_comment_employee(ctx)
    context = await _load_comment_canvas_context(ctx, db, canvas_id)
    if not context.can_comment:
        raise AppError(ErrorCode.PERMISSION_DENIED, "已归档项目不可变更评论状态")

    comment = await db.scalar(
        sa.select(AnalysisNodeComment)
        .where(
            AnalysisNodeComment.id == comment_id,
            AnalysisNodeComment.canvas_id == canvas_id,
            AnalysisNodeComment.deleted_at.is_(None),
        )
        .with_for_update()
    )
    if comment is None:
        raise AppError(ErrorCode.NOT_FOUND, "评论不存在")
    if comment.author_employee_id != employee_id and not context.can_moderate:
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅评论作者、画布编辑者或项目管理员可处理该评论")

    now = read_clock(clock)
    if payload.resolved:
        comment.resolved_at = now
        comment.resolved_by_employee_id = employee_id
    else:
        comment.resolved_at = None
        comment.resolved_by_employee_id = None
    comment.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_NODE_COMMENT_RESOLVE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_node_comment",
        target_id=comment.id,
        detail={
            "canvas_id": str(canvas_id),
            "node_id": comment.node_id,
            "comment_id": str(comment.id),
            "resolved": payload.resolved,
        },
    )
    emp_ids = [comment.author_employee_id]
    if comment.resolved_by_employee_id is not None:
        emp_ids.append(comment.resolved_by_employee_id)
    names = await _resolve_employee_names(ctx, db, emp_ids)
    item = _to_comment_item(
        comment,
        ctx=ctx,
        names=names,
        can_comment=context.can_comment,
        can_moderate=context.can_moderate,
    )
    await db.commit()
    return item


async def delete_node_comment(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    comment_id: UUID,
    clock: UtcClock,
) -> dto.AnalysisNodeCommentDelete:
    """软删除画布节点评论；仅评论作者、画布编辑者或项目管理员可操作。"""
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    account_id, employee_id = _require_comment_employee(ctx)
    context = await _load_comment_canvas_context(ctx, db, canvas_id)
    if not context.can_comment:
        raise AppError(ErrorCode.PERMISSION_DENIED, "已归档项目不可删除评论")

    comment = await db.scalar(
        sa.select(AnalysisNodeComment)
        .where(
            AnalysisNodeComment.id == comment_id,
            AnalysisNodeComment.canvas_id == canvas_id,
            AnalysisNodeComment.deleted_at.is_(None),
        )
        .with_for_update()
    )
    if comment is None:
        raise AppError(ErrorCode.NOT_FOUND, "评论不存在")
    if comment.author_employee_id != employee_id and not context.can_moderate:
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅评论作者、画布编辑者或项目管理员可删除该评论")

    now = read_clock(clock)
    comment.deleted_at = now
    comment.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_NODE_COMMENT_DELETE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_node_comment",
        target_id=comment.id,
        detail={
            "canvas_id": str(canvas_id),
            "node_id": comment.node_id,
            "comment_id": str(comment.id),
        },
    )
    result = dto.AnalysisNodeCommentDelete(id=comment.id, canvas_id=canvas_id, node_id=comment.node_id)
    await db.commit()
    return result
