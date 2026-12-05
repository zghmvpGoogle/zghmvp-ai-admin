"""租户统一授权判定入口（唯一公开授权判定 API）。

列表、详情、写入、正式导出与 AI 工具统一调用本模块的判定函数，严禁在业务模块各写一套权限或部门过滤逻辑。

不注册为 AI 工具：本模块本身即为底座授权判定入口，供路由守卫、业务服务与 AI 工具执行层内部调用。
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement, SQLColumnExpression

from app.auth.field_policy import FieldPolicyLevel
from app.auth.permission_engine import EffectiveGrants, EntityId
from app.auth.policy_cache import GrantsCache
from app.auth.policy_loader import inspect_tenant_tx_mode, load_raw_grants
from app.auth.policy_version import is_policy_version_locked
from app.core.errors import AppError, ErrorCode
from app.db.platform.plans import Plan
from app.db.platform.tenants import Tenant
from app.db.tenant.rbac import PolicyVersion


@dataclass(frozen=True, slots=True)
class TenantGrants:
    """单次请求内经当前租户功能套餐实时封顶后的按域有效授权视图（严禁暴露全局合并权限结构）。"""

    raw: EffectiveGrants
    plan_permissions: frozenset[str]
    policy_version: int

    def has_permission_anywhere(self, code: str) -> bool:
        """路由级第 10 步判定：权限码在当前套餐内，且主体在至少一个部门域（或存在未拒域的 @self）持有它。"""
        return code in self.plan_permissions and self.raw.has_permission_anywhere(code)

    def authorize_record(
        self,
        code: str,
        *,
        domain_id: EntityId,
        owner_employee_id: EntityId | None = None,
    ) -> bool:
        """逐条记录功能权限判定：权限码须在当前套餐内，并在记录所属部门域通过逐域判定。"""
        return code in self.plan_permissions and self.raw.authorize_record(
            code,
            domain_id=domain_id,
            owner_employee_id=owner_employee_id,
        )

    def scope_filter(
        self,
        code: str,
        *,
        domain_column: SQLColumnExpression[Any],
        owner_column: SQLColumnExpression[Any],
    ) -> ColumnElement[bool]:
        """生成单个权限码的数据范围 SQLAlchemy 布尔表达式（不在套餐内时恒假）。"""
        return self.scope_filter_all((code,), domain_column=domain_column, owner_column=owner_column)

    def scope_filter_all(
        self,
        codes: Sequence[str],
        *,
        domain_column: SQLColumnExpression[Any],
        owner_column: SQLColumnExpression[Any],
    ) -> ColumnElement[bool]:
        """生成同时满足多个权限码（如读 + 导出）的数据范围交集表达式；任一权限码不在套餐内时返回恒假。"""
        if not codes:
            raise ValueError("权限码列表不能为空")
        if any(code not in self.plan_permissions for code in codes):
            return sa.false()
        return self.raw.scope_filter_all(codes, domain_column=domain_column, owner_column=owner_column)

    def field_level(
        self,
        field_key: str,
        *,
        domain_id: EntityId,
        owner_employee_id: EntityId | None = None,
    ) -> FieldPolicyLevel:
        """逐条记录敏感字段可见级别判定（字段级别与套餐权限码无关，直接委托按域授权）。"""
        return self.raw.field_level(field_key, domain_id=domain_id, owner_employee_id=owner_employee_id)

    def apply_field_policy(
        self,
        record: Mapping[str, object],
        field_mapping: Mapping[str, str],
        *,
        domain_id: EntityId,
        owner_employee_id: EntityId | None = None,
    ) -> dict[str, object]:
        """按记录所属部门域统一处理一行数据中的敏感字段。"""
        return self.raw.apply_field_policy(
            record,
            field_mapping,
            domain_id=domain_id,
            owner_employee_id=owner_employee_id,
        )

    def held_permission_codes(self, candidates: Iterable[str]) -> tuple[str, ...]:
        """从候选权限码集合中筛出当前主体在至少一个域有效持有且在套餐内的权限码（按字典序稳定返回）。"""
        return tuple(sorted({code for code in candidates if self.has_permission_anywhere(code)}))

    def allowed_domains(self, code: str) -> frozenset[EntityId]:
        """返回经当前套餐封顶后对非本人记录也持有该权限码的全部部门域集合（逐域独立，绝不跨域合并）。"""
        if code not in self.plan_permissions:
            return frozenset()
        return self.raw.allowed_domains(code)


@dataclass(frozen=True, slots=True)
class TenantContext:
    """经第 1–10 步核对完成的当前租户工作上下文（HTTP 路由绑定 session_id，CLI/种子内部操作人为 None）。"""

    tenant_id: UUID
    tenant_code: str
    tenant_name: str
    account_id: UUID
    employee_id: UUID
    session_id: UUID | None
    session_version: int
    plan_permissions: frozenset[str]
    request_id: str | None
    grants: TenantGrants


async def load_tenant_grants(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    employee_id: UUID,
    plan_permissions: frozenset[str],
    cache: GrantsCache | None = None,
    fresh: bool = False,
) -> TenantGrants:
    """加载主体有效授权并按本次请求实时套餐权限码集合封顶（fresh=True 或读写事务绝不读写缓存）。"""
    plan_set = frozenset(plan_permissions)
    verified_tx_mode: tuple[str, str] | None = None

    if (
        not fresh
        and cache is not None
        and tenant_session.in_transaction()
        and not is_policy_version_locked(tenant_session)
    ):
        isolation, read_only = await inspect_tenant_tx_mode(tenant_session)
        verified_tx_mode = (isolation, read_only)
        if read_only == "on":
            if isolation not in {"repeatable read", "serializable"}:
                raise RuntimeError("授权加载需要一致性快照：只读事务必须为 REPEATABLE READ")
            known_version, cached_raw, epoch = cache.lookup(tenant_id, employee_id)
            if cached_raw is not None:
                return TenantGrants(
                    raw=cached_raw,
                    plan_permissions=plan_set,
                    policy_version=known_version,
                )
            loaded = await load_raw_grants(
                tenant_session,
                employee_id=employee_id,
                _verified_tx_mode=verified_tx_mode,
            )
            if known_version > 0:
                cache.store(
                    tenant_id,
                    employee_id,
                    loaded.policy_version,
                    loaded.raw,
                    epoch=epoch,
                )
            return TenantGrants(
                raw=loaded.raw,
                plan_permissions=plan_set,
                policy_version=loaded.policy_version,
            )

    loaded = await load_raw_grants(
        tenant_session,
        employee_id=employee_id,
        _verified_tx_mode=verified_tx_mode,
    )
    return TenantGrants(
        raw=loaded.raw,
        plan_permissions=plan_set,
        policy_version=loaded.policy_version,
    )


async def refresh_tenant_grants(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    platform_session: AsyncSession | None = None,
) -> TenantContext:
    """关键操作实时重算入口（fresh=True）：绝不读写缓存，可选重读平台库实时套餐权限码并返回新上下文。"""
    live_plan_permissions = ctx.plan_permissions
    if platform_session is not None:
        row = (
            await platform_session.execute(
                select(Tenant.id, Plan.permission_codes)
                .outerjoin(Plan, Plan.id == Tenant.plan_id)
                .where(Tenant.id == ctx.tenant_id)
            )
        ).one_or_none()
        if row is None:
            raise AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "租户不存在或不可用",
                detail={"reason": "not_found"},
            )
        if row[1] is None:
            raise RuntimeError(f"租户 {ctx.tenant_id} 绑定的功能套餐不存在")
        live_plan_permissions = frozenset(row[1])

    fresh_grants = await load_tenant_grants(
        tenant_session,
        tenant_id=ctx.tenant_id,
        employee_id=ctx.employee_id,
        plan_permissions=live_plan_permissions,
        cache=None,
        fresh=True,
    )
    return replace(ctx, plan_permissions=live_plan_permissions, grants=fresh_grants)


async def align_read_grants_to_snapshot(
    ctx: TenantContext,
    tenant_session: AsyncSession,
) -> TenantContext:
    """在只读 REPEATABLE READ 租户事务中冻结快照并对齐 ctx.grants（版本一致直接复用，不一致同快照重算）。"""
    if not tenant_session.in_transaction():
        raise RuntimeError("只读授权快照对齐要求租户库已开启 REPEATABLE READ, READ ONLY 事务")

    row = (
        await tenant_session.execute(
            select(
                sa.func.current_setting("transaction_isolation"),
                sa.func.current_setting("transaction_read_only"),
                PolicyVersion.version,
            ).where(PolicyVersion.id == 1)
        )
    ).one_or_none()
    if row is None:
        isolation, read_only = await inspect_tenant_tx_mode(tenant_session)
        if read_only != "on" or isolation not in {"repeatable read", "serializable"}:
            raise RuntimeError("只读授权快照对齐要求租户库事务为 REPEATABLE READ, READ ONLY")
        raise RuntimeError("租户库策略版本行缺失")

    isolation = str(row[0]).strip().lower()
    read_only = str(row[1]).strip().lower()
    if read_only != "on" or isolation not in {"repeatable read", "serializable"}:
        raise RuntimeError("只读授权快照对齐要求租户库事务为 REPEATABLE READ, READ ONLY")

    snap_version = int(row[2])
    if snap_version == ctx.grants.policy_version:
        return ctx

    loaded = await load_raw_grants(
        tenant_session,
        employee_id=ctx.employee_id,
        _verified_tx_mode=(isolation, read_only),
    )
    aligned_grants = TenantGrants(
        raw=loaded.raw,
        plan_permissions=ctx.plan_permissions,
        policy_version=loaded.policy_version,
    )
    return replace(ctx, grants=aligned_grants)


def has_permission_anywhere(ctx: TenantContext, code: str) -> bool:
    """统一路由/页面级判定入口：主体在至少一个部门域（或存在未拒域的 @self）持有该权限码且在套餐内。"""
    return ctx.grants.has_permission_anywhere(code)


def allowed_domains(ctx: TenantContext, code: str) -> frozenset[EntityId]:
    """统一按域可读/可操作部门域集合入口（受当前租户功能套餐上限封顶）。"""
    return ctx.grants.allowed_domains(code)


def authorize_record(
    ctx: TenantContext,
    code: str,
    *,
    domain_id: EntityId,
    owner_employee_id: EntityId | None = None,
) -> bool:
    """统一逐条记录功能权限判定入口。"""
    return ctx.grants.authorize_record(code, domain_id=domain_id, owner_employee_id=owner_employee_id)


def scope_filter(
    ctx: TenantContext,
    code: str,
    *,
    domain_column: SQLColumnExpression[Any],
    owner_column: SQLColumnExpression[Any],
) -> ColumnElement[bool]:
    """统一单权限码 SQLAlchemy 数据范围过滤入口（业务模块禁止直接引用部门闭包过滤）。"""
    return ctx.grants.scope_filter(code, domain_column=domain_column, owner_column=owner_column)


def scope_filter_all(
    ctx: TenantContext,
    codes: Sequence[str],
    *,
    domain_column: SQLColumnExpression[Any],
    owner_column: SQLColumnExpression[Any],
) -> ColumnElement[bool]:
    """统一多权限码交集 SQLAlchemy 数据范围过滤入口（如导出要求同域同时具备读与导出权）。"""
    return ctx.grants.scope_filter_all(codes, domain_column=domain_column, owner_column=owner_column)


def field_level(
    ctx: TenantContext,
    field_key: str,
    *,
    domain_id: EntityId,
    owner_employee_id: EntityId | None = None,
) -> FieldPolicyLevel:
    """统一逐条记录敏感字段可见级别判定入口。"""
    return ctx.grants.field_level(field_key, domain_id=domain_id, owner_employee_id=owner_employee_id)


def apply_field_policy(
    ctx: TenantContext,
    record: Mapping[str, object],
    field_mapping: Mapping[str, str],
    *,
    domain_id: EntityId,
    owner_employee_id: EntityId | None = None,
) -> dict[str, object]:
    """统一逐条记录敏感字段脱敏/隐藏处理入口。"""
    return ctx.grants.apply_field_policy(
        record,
        field_mapping,
        domain_id=domain_id,
        owner_employee_id=owner_employee_id,
    )


__all__ = [
    "TenantContext",
    "TenantGrants",
    "align_read_grants_to_snapshot",
    "allowed_domains",
    "apply_field_policy",
    "authorize_record",
    "field_level",
    "has_permission_anywhere",
    "load_tenant_grants",
    "refresh_tenant_grants",
    "scope_filter",
    "scope_filter_all",
]
