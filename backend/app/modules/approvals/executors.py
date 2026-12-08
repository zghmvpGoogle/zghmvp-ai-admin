"""高危审批动作执行器注册表：将封闭动作清单绑定到目标模块执行器函数（#107 / #110）。

不注册为 AI 工具：本模块执行器涉及封禁账号、删库、授予租户管理员与全量归档导出，严禁开放给 AI。
"""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.policy_version import PolicyChangePublisher
from app.db.platform.approvals import ApprovalAction, ApprovalMode, HighRiskApproval
from app.db.platform.audit import AuditActorType
from app.modules.exports import service as exports_service
from app.modules.platform import service as platform_service
from app.modules.roles import service as roles_service
from app.modules.tenants import service as tenants_service
from app.tenancy import TenantEnginePool


@dataclass(frozen=True, slots=True)
class ApprovalExecutionContext:
    """高危审批执行器调用上下文（由 approvals.service 统一组装）。"""

    approval: HighRiskApproval
    platform_session: AsyncSession
    tenant_session: AsyncSession | None
    actor_type: AuditActorType
    actor_account_id: UUID | None
    actor_employee_id: UUID | None
    tenant_code: str | None
    tenant_name: str | None
    plan_permissions: frozenset[str]
    publisher: PolicyChangePublisher | None
    engine_pool: TenantEnginePool | None
    now: datetime
    actor_description: str | None = None
    storage_root: Path | None = None


class ApprovalExecutorFn(Protocol):
    async def __call__(self, ctx: ApprovalExecutionContext) -> dict[str, object]: ...


async def _exec_ban_platform_account(ctx: ApprovalExecutionContext) -> dict[str, object]:
    raw_acc_id = ctx.approval.payload.get("account_id")
    account_id = UUID(str(raw_acc_id))
    return await platform_service.ban_account_execute(
        ctx.platform_session,
        account_id=account_id,
        approval_id=ctx.approval.id,
        actor_type=ctx.actor_type,
        actor_account_id=ctx.actor_account_id,
        actor_description=ctx.actor_description,
        now=ctx.now,
    )


async def _exec_delete_tenant(ctx: ApprovalExecutionContext) -> dict[str, object]:
    raw_tid = ctx.approval.payload.get("tenant_id")
    tenant_id = UUID(str(raw_tid))
    return await tenants_service.delete_tenant_execute(
        ctx.platform_session,
        tenant_id=tenant_id,
        approval_id=ctx.approval.id,
        actor_type=ctx.actor_type,
        actor_account_id=ctx.actor_account_id,
        actor_description=ctx.actor_description,
        now=ctx.now,
        engine_pool=ctx.engine_pool,
        storage_root=ctx.storage_root,
    )


async def _exec_grant_tenant_admin(ctx: ApprovalExecutionContext) -> dict[str, object]:
    if ctx.tenant_session is None or ctx.approval.tenant_id is None or ctx.actor_account_id is None:
        raise RuntimeError("授予租户管理员执行器缺少租户库会话或执行人账号")
    if ctx.publisher is None:
        raise RuntimeError("授予租户管理员执行器缺少策略版本发布器")
    emp_id = UUID(str(ctx.approval.payload.get("employee_id")))
    cross_tier = ctx.approval.mode == ApprovalMode.TENANT_CROSS_PLATFORM.value
    return await roles_service.grant_tenant_admin_execute(
        ctx.tenant_session,
        tenant_id=ctx.approval.tenant_id,
        employee_id=emp_id,
        approval_id=ctx.approval.id,
        actor_account_id=ctx.actor_account_id,
        actor_employee_id=ctx.actor_employee_id,
        cross_tier=cross_tier,
        publisher=ctx.publisher,
        now=ctx.now,
    )


async def _exec_tenant_full_export(ctx: ApprovalExecutionContext) -> dict[str, object]:
    if (
        ctx.tenant_session is None
        or ctx.approval.tenant_id is None
        or ctx.tenant_code is None
        or ctx.tenant_name is None
    ):
        raise RuntimeError("全量归档导出执行器缺少租户上下文")
    source_key = str(ctx.approval.payload.get("data_source") or "users.employees")
    initiator_emp_id = UUID(str(ctx.approval.payload.get("initiator_employee_id")))
    return await exports_service.create_archive_export(
        ctx.tenant_session,
        ctx.platform_session,
        tenant_id=ctx.approval.tenant_id,
        tenant_code=ctx.tenant_code,
        tenant_name=ctx.tenant_name,
        plan_permissions=ctx.plan_permissions,
        initiator_account_id=ctx.approval.initiator_account_id,
        initiator_employee_id=initiator_emp_id,
        source_key=source_key,
        approval_id=ctx.approval.id,
        now=ctx.now,
    )


APPROVAL_EXECUTORS: dict[ApprovalAction, ApprovalExecutorFn] = {
    ApprovalAction.BAN_PLATFORM_ACCOUNT: _exec_ban_platform_account,
    ApprovalAction.DELETE_TENANT: _exec_delete_tenant,
    ApprovalAction.GRANT_TENANT_ADMIN: _exec_grant_tenant_admin,
    ApprovalAction.TENANT_FULL_EXPORT: _exec_tenant_full_export,
}


def get_approval_executor(action: ApprovalAction) -> ApprovalExecutorFn:
    executor = APPROVAL_EXECUTORS.get(action)
    if executor is None:
        raise KeyError(f"未登记的高危审批动作执行器：{action.value}")
    return executor
