"""租户统一授权判定入口（唯一公开授权判定 API）。

列表、详情、写入、正式导出与 AI 工具统一调用本模块的判定函数，严禁在业务模块各写一套权限或部门过滤逻辑。

不注册为 AI 工具：本模块本身即为底座授权判定入口，供路由守卫、业务服务与 AI 工具执行层内部调用。
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement, SQLColumnExpression

from app.auth.field_policy import FieldPolicyLevel
from app.auth.permission_engine import (
    AuthorizationInput,
    DepartmentClosure,
    EffectiveGrants,
    EntityId,
    build_support_subject_grants,
    evaluate_effective_grants,
)
from app.auth.policy_cache import GrantsCache
from app.auth.policy_loader import inspect_tenant_tx_mode, load_raw_grants
from app.auth.policy_version import is_policy_version_locked
from app.auth.service_keys import is_service_account_forbidden_permission
from app.auth.tenant_audit import (
    TenantAuditProxy,
    get_current_tenant_audit_proxy,
    set_current_tenant_audit_proxy,
)
from app.auth.workspace_access import verify_support_grant_live
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.plans import Plan
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.rbac import PolicyVersion


class DelegationUsageTracker:
    """单次请求内实际依赖的委托层追踪器（自动同步更新审计代理人上下文）。"""

    __slots__ = ("_used",)

    def __init__(self) -> None:
        self._used: dict[UUID, UUID] = {}

    def record(self, pairs: Sequence[tuple[EntityId, EntityId]]) -> None:
        if not pairs:
            return
        changed = False
        for deleg_id, delegator_id in pairs:
            if isinstance(deleg_id, UUID) and isinstance(delegator_id, UUID) and deleg_id not in self._used:
                self._used[deleg_id] = delegator_id
                changed = True
        if changed:
            current = get_current_tenant_audit_proxy()
            if current is None or not current.is_support:
                set_current_tenant_audit_proxy(self.to_audit_proxy())

    @property
    def has_used_delegations(self) -> bool:
        return bool(self._used)

    @property
    def delegation_ids(self) -> tuple[UUID, ...]:
        return tuple(sorted(self._used.keys(), key=str))

    @property
    def delegator_employee_ids(self) -> tuple[UUID, ...]:
        return tuple(sorted(set(self._used.values()), key=str))

    def to_audit_proxy(self) -> TenantAuditProxy | None:
        if not self._used:
            return None
        return TenantAuditProxy(
            delegation_ids=self.delegation_ids,
            delegator_employee_ids=self.delegator_employee_ids,
        )


@dataclass(frozen=True, slots=True)
class SupportGrantSpec:
    """当前排障会话绑定的排障授权静态边界（供只读快照重算时保持排障封顶不变）。"""

    grant_id: UUID
    grantor_employee_id: UUID
    platform_admin_account_id: UUID
    permission_codes: frozenset[str]
    department_ids: frozenset[UUID]
    max_field_level: FieldPolicyLevel
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class TenantGrants:
    """单次请求内经当前租户功能套餐实时封顶后的按域有效授权视图（严禁暴露全局合并权限结构）。"""

    raw: EffectiveGrants
    plan_permissions: frozenset[str]
    policy_version: int

    @classmethod
    def empty(cls, *, employee_id: EntityId, plan_permissions: frozenset[str]) -> TenantGrants:
        """构造进入租户写守卫前的零权限初始占位快照（由写守卫在持锁后实时重算替换）。"""
        return cls(
            raw=evaluate_effective_grants(
                AuthorizationInput(
                    employee_id=employee_id,
                    departments=DepartmentClosure.from_pairs((), ()),
                    roles=(),
                    assignments=(),
                    deny_rules=(),
                    plan_permissions=plan_permissions,
                )
            ),
            plan_permissions=plan_permissions,
            policy_version=0,
        )

    @property
    def valid_until(self) -> datetime | None:
        return self.raw.valid_until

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

    def is_permission_denied_in_domain(self, code: str, *, domain_id: EntityId) -> bool:
        """判定指定权限码在目标部门域是否被同域拒绝规则显式拒绝（未知部门域按拒绝处理）。"""
        return self.raw.is_permission_denied_in_domain(code, domain_id)

    def denied_domains(self, code: str) -> frozenset[EntityId]:
        """返回指定权限码被同域拒绝规则显式拒绝的全部部门域集合。"""
        return self.raw.denied_domains(code)


@dataclass(frozen=True, slots=True)
class TenantContext:
    """经第 1–10 步核对完成的当前租户工作上下文（普通会话绑定 session_id，服务账号与 CLI/种子为 None）。"""

    tenant_id: UUID
    tenant_code: str
    tenant_name: str
    account_id: UUID | None
    employee_id: UUID
    session_id: UUID | None
    session_version: int
    plan_permissions: frozenset[str]
    request_id: str | None
    grants: TenantGrants
    support_grant_id: UUID | None = None
    support_spec: SupportGrantSpec | None = None
    service_account_id: UUID | None = None
    service_account_code: str | None = None
    service_account_key_id: UUID | None = None
    service_account_key_prefix: str | None = None
    delegation_tracker: DelegationUsageTracker = field(default_factory=DelegationUsageTracker)

    @property
    def is_support_session(self) -> bool:
        return self.support_grant_id is not None

    @property
    def is_service_account(self) -> bool:
        return self.service_account_id is not None

    def require_human_account_id(self, message: str = "服务账号不支持执行此操作") -> UUID:
        """需要人工平台账号编号时强校验；服务账号上下文无平台账号，统一拒绝。"""
        if self.account_id is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, message)
        return self.account_id

    def to_audit_proxy(self) -> TenantAuditProxy | None:
        if self.support_grant_id is not None:
            return TenantAuditProxy(
                support_grant_id=self.support_grant_id,
                support_platform_account_id=self.account_id,
            )
        if self.service_account_id is not None:
            return TenantAuditProxy(
                service_account_id=self.service_account_id,
                service_account_key_prefix=self.service_account_key_prefix,
            )
        return self.delegation_tracker.to_audit_proxy()


async def find_unavailable_delegators(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    delegator_account_ids: Mapping[UUID, UUID | None],
) -> frozenset[UUID]:
    """一次平台库查询核验本请求涉及的委托人：仅成员关系正常且平台账号未封禁者可用，其余当次剔除。"""
    if not delegator_account_ids:
        return frozenset()

    valid_account_ids = tuple(
        sorted({acc_id for acc_id in delegator_account_ids.values() if acc_id is not None}, key=str)
    )
    if not valid_account_ids:
        return frozenset(delegator_account_ids.keys())

    active_accounts = frozenset(
        (
            await platform_session.execute(
                select(TenantMembership.account_id)
                .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                .where(
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == TenantMembershipStatus.ACTIVE,
                    PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                    TenantMembership.account_id.in_(valid_account_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    return frozenset(
        emp_id for emp_id, acc_id in delegator_account_ids.items() if acc_id is None or acc_id not in active_accounts
    )


async def load_tenant_grants(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    employee_id: UUID,
    plan_permissions: frozenset[str],
    cache: GrantsCache | None = None,
    fresh: bool = False,
    now: datetime | None = None,
    platform_session: AsyncSession | None = None,
    trace: bool = False,
) -> TenantGrants:
    """加载主体有效授权、核验委托人实时可用性并按当前套餐封顶（fresh=True / trace=True / 读写事务不读写缓存）。"""
    plan_set = frozenset(plan_permissions)
    effective_now = now if now is not None else datetime.now(UTC)
    verified_tx_mode: tuple[str, str] | None = None
    raw_grants: EffectiveGrants | None = None
    delegator_accounts: Mapping[UUID, UUID | None] = MappingProxyType({})
    resolved_policy_version: int = 0

    if (
        not fresh
        and not trace
        and cache is not None
        and tenant_session.in_transaction()
        and not is_policy_version_locked(tenant_session)
    ):
        isolation, read_only = await inspect_tenant_tx_mode(tenant_session)
        verified_tx_mode = (isolation, read_only)
        if read_only == "on":
            if isolation not in {"repeatable read", "serializable"}:
                raise RuntimeError("授权加载需要一致性快照：只读事务必须为 REPEATABLE READ")
            known_version, cached_entry, epoch = cache.lookup_entry(tenant_id, employee_id, now=effective_now)
            if cached_entry is not None:
                raw_grants = cached_entry.raw
                delegator_accounts = cached_entry.delegator_account_ids
                resolved_policy_version = known_version
            else:
                loaded = await load_raw_grants(
                    tenant_session,
                    employee_id=employee_id,
                    now=effective_now,
                    trace=False,
                    _verified_tx_mode=verified_tx_mode,
                )
                if known_version > 0:
                    cache.store(
                        tenant_id,
                        employee_id,
                        loaded.policy_version,
                        loaded.raw,
                        epoch=epoch,
                        delegator_account_ids=loaded.delegator_account_ids,
                        now=effective_now,
                    )
                raw_grants = loaded.raw
                delegator_accounts = loaded.delegator_account_ids
                resolved_policy_version = loaded.policy_version

    if raw_grants is None:
        loaded = await load_raw_grants(
            tenant_session,
            employee_id=employee_id,
            now=effective_now,
            trace=trace,
            plan_permissions_override=plan_set if trace else None,
            _verified_tx_mode=verified_tx_mode,
        )
        raw_grants = loaded.raw
        delegator_accounts = loaded.delegator_account_ids
        resolved_policy_version = loaded.policy_version

    # 逐请求核验本请求涉及的委托人可用性（仅一条平台库查询；无委托层时零额外查询）
    if platform_session is not None and raw_grants.delegation_layers:
        active_delegator_accounts = {
            emp_id: delegator_accounts.get(emp_id)
            for emp_id in raw_grants.delegator_employee_ids
            if isinstance(emp_id, UUID)
        }
        unavailable = await find_unavailable_delegators(
            platform_session,
            tenant_id=tenant_id,
            delegator_account_ids=active_delegator_accounts,
        )
        if unavailable:
            raw_grants = raw_grants.without_delegators(unavailable)

    return TenantGrants(
        raw=raw_grants,
        plan_permissions=plan_set,
        policy_version=resolved_policy_version,
    )


async def refresh_tenant_grants(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    platform_session: AsyncSession | None = None,
    now: datetime | None = None,
) -> TenantContext:
    """关键操作实时重算入口（fresh=True）：绝不读写缓存，可选重读平台库实时套餐权限码并返回新上下文。"""
    effective_now = now if now is not None else datetime.now(UTC)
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

    if ctx.is_support_session and ctx.support_spec is None:
        raise RuntimeError("排障会话缺少 SupportGrantSpec 边界定义")

    if ctx.support_spec is not None:
        if effective_now >= ctx.support_spec.expires_at:
            raise AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "排障授权已到期或已失效，请重新选择工作区",
                detail={"reason": "support_access_ended"},
            )
        if platform_session is not None:
            await verify_support_grant_live(
                platform_session,
                grant_id=ctx.support_spec.grant_id,
                tenant_id=ctx.tenant_id,
                platform_admin_account_id=ctx.support_spec.platform_admin_account_id,
                now=effective_now,
            )
        loaded = await load_raw_grants(
            tenant_session,
            employee_id=ctx.support_spec.grantor_employee_id,
            now=effective_now,
            include_delegations=False,
        )
        support_raw = build_support_subject_grants(
            loaded.raw,
            support_grant_id=ctx.support_spec.grant_id,
            departments=loaded.departments,
            allowed_permission_codes=ctx.support_spec.permission_codes,
            scope_department_ids=ctx.support_spec.department_ids,
            max_field_level=ctx.support_spec.max_field_level,
            expires_at=ctx.support_spec.expires_at,
            plan_permissions=live_plan_permissions,
        )
        fresh_grants = TenantGrants(
            raw=support_raw,
            plan_permissions=live_plan_permissions,
            policy_version=loaded.policy_version,
        )
        return replace(ctx, plan_permissions=live_plan_permissions, grants=fresh_grants)

    if ctx.is_service_account:
        live_plan_permissions = frozenset(
            code for code in live_plan_permissions if not is_service_account_forbidden_permission(code)
        )

    fresh_grants = await load_tenant_grants(
        tenant_session,
        tenant_id=ctx.tenant_id,
        employee_id=ctx.employee_id,
        plan_permissions=live_plan_permissions,
        cache=None,
        fresh=True,
        now=effective_now,
        platform_session=None if ctx.is_service_account else platform_session,
    )
    return replace(ctx, plan_permissions=live_plan_permissions, grants=fresh_grants)


async def align_read_grants_to_snapshot(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    platform_session: AsyncSession | None = None,
    now: datetime | None = None,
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

    effective_now = now if now is not None else datetime.now(UTC)
    if ctx.support_spec is not None:
        loaded = await load_raw_grants(
            tenant_session,
            employee_id=ctx.support_spec.grantor_employee_id,
            now=effective_now,
            include_delegations=False,
            _verified_tx_mode=(isolation, read_only),
        )
        support_raw = build_support_subject_grants(
            loaded.raw,
            support_grant_id=ctx.support_spec.grant_id,
            departments=loaded.departments,
            allowed_permission_codes=ctx.support_spec.permission_codes,
            scope_department_ids=ctx.support_spec.department_ids,
            max_field_level=ctx.support_spec.max_field_level,
            expires_at=ctx.support_spec.expires_at,
            plan_permissions=ctx.plan_permissions,
        )
        aligned_grants = TenantGrants(
            raw=support_raw,
            plan_permissions=ctx.plan_permissions,
            policy_version=loaded.policy_version,
        )
        return replace(ctx, grants=aligned_grants)

    loaded = await load_raw_grants(
        tenant_session,
        employee_id=ctx.employee_id,
        now=effective_now,
        include_delegations=not ctx.is_service_account,
        _verified_tx_mode=(isolation, read_only),
    )
    raw_grants = loaded.raw
    if platform_session is not None and raw_grants.delegation_layers:
        active_delegator_accounts = {
            emp_id: loaded.delegator_account_ids.get(emp_id)
            for emp_id in raw_grants.delegator_employee_ids
            if isinstance(emp_id, UUID)
        }
        unavailable = await find_unavailable_delegators(
            platform_session,
            tenant_id=ctx.tenant_id,
            delegator_account_ids=active_delegator_accounts,
        )
        if unavailable:
            raw_grants = raw_grants.without_delegators(unavailable)
    aligned_grants = TenantGrants(
        raw=raw_grants,
        plan_permissions=ctx.plan_permissions,
        policy_version=loaded.policy_version,
    )
    return replace(ctx, grants=aligned_grants)


def has_permission_anywhere(ctx: TenantContext, code: str) -> bool:
    """统一路由/页面级判定入口：主体在至少一个部门域（或存在未拒域的 @self）持有该权限码且在套餐内。"""
    allowed = ctx.grants.has_permission_anywhere(code)
    if allowed and ctx.grants.raw.delegation_layers:
        ctx.delegation_tracker.record(ctx.grants.raw.delegations_used_for_permission_anywhere(code))
    return allowed


def allowed_domains(ctx: TenantContext, code: str) -> frozenset[EntityId]:
    """统一按域可读/可操作部门域集合入口（受当前租户功能套餐上限封顶）。"""
    domains = ctx.grants.allowed_domains(code)
    if domains and ctx.grants.raw.delegation_layers:
        ctx.delegation_tracker.record(ctx.grants.raw.delegations_used_for_scope((code,)))
    return domains


def is_permission_denied_in_domain(
    ctx: TenantContext,
    code: str,
    *,
    domain_id: EntityId,
) -> bool:
    """统一判定权限码在目标部门域是否被同域拒绝规则显式拒绝。"""
    return ctx.grants.is_permission_denied_in_domain(code, domain_id=domain_id)


def denied_domains(ctx: TenantContext, code: str) -> frozenset[EntityId]:
    """统一返回权限码被同域拒绝规则显式拒绝的全部部门域集合。"""
    return ctx.grants.denied_domains(code)


def authorize_record(
    ctx: TenantContext,
    code: str,
    *,
    domain_id: EntityId,
    owner_employee_id: EntityId | None = None,
) -> bool:
    """统一逐条记录功能权限判定入口。"""
    allowed = ctx.grants.authorize_record(code, domain_id=domain_id, owner_employee_id=owner_employee_id)
    if allowed and ctx.grants.raw.delegation_layers:
        ctx.delegation_tracker.record(
            ctx.grants.raw.delegations_used_for_record(code, domain_id=domain_id, owner_employee_id=owner_employee_id)
        )
    return allowed


def scope_filter(
    ctx: TenantContext,
    code: str,
    *,
    domain_column: SQLColumnExpression[Any],
    owner_column: SQLColumnExpression[Any],
) -> ColumnElement[bool]:
    """统一单权限码 SQLAlchemy 数据范围过滤入口（业务模块禁止直接引用部门闭包过滤）。"""
    return scope_filter_all(ctx, (code,), domain_column=domain_column, owner_column=owner_column)


def scope_filter_all(
    ctx: TenantContext,
    codes: Sequence[str],
    *,
    domain_column: SQLColumnExpression[Any],
    owner_column: SQLColumnExpression[Any],
) -> ColumnElement[bool]:
    """统一多权限码交集 SQLAlchemy 数据范围过滤入口（如导出要求同域同时具备读与导出权）。"""
    expr = ctx.grants.scope_filter_all(codes, domain_column=domain_column, owner_column=owner_column)
    if ctx.grants.raw.delegation_layers and all(c in ctx.grants.plan_permissions for c in codes):
        ctx.delegation_tracker.record(ctx.grants.raw.delegations_used_for_scope(codes))
    return expr


def field_level(
    ctx: TenantContext,
    field_key: str,
    *,
    domain_id: EntityId,
    owner_employee_id: EntityId | None = None,
) -> FieldPolicyLevel:
    """统一逐条记录敏感字段可见级别判定入口。"""
    level = ctx.grants.field_level(field_key, domain_id=domain_id, owner_employee_id=owner_employee_id)
    if ctx.grants.raw.delegation_layers:
        ctx.delegation_tracker.record(
            ctx.grants.raw.delegations_used_for_field(
                field_key, domain_id=domain_id, owner_employee_id=owner_employee_id
            )
        )
    return level


def apply_field_policy(
    ctx: TenantContext,
    record: Mapping[str, object],
    field_mapping: Mapping[str, str],
    *,
    domain_id: EntityId,
    owner_employee_id: EntityId | None = None,
) -> dict[str, object]:
    """统一逐条记录敏感字段脱敏/隐藏处理入口。"""
    if ctx.grants.raw.delegation_layers:
        for fkey in field_mapping.values():
            ctx.delegation_tracker.record(
                ctx.grants.raw.delegations_used_for_field(
                    fkey, domain_id=domain_id, owner_employee_id=owner_employee_id
                )
            )
    return ctx.grants.apply_field_policy(
        record,
        field_mapping,
        domain_id=domain_id,
        owner_employee_id=owner_employee_id,
    )


__all__ = [
    "DelegationUsageTracker",
    "SupportGrantSpec",
    "TenantContext",
    "TenantGrants",
    "align_read_grants_to_snapshot",
    "allowed_domains",
    "apply_field_policy",
    "authorize_record",
    "denied_domains",
    "field_level",
    "find_unavailable_delegators",
    "has_permission_anywhere",
    "is_permission_denied_in_domain",
    "load_tenant_grants",
    "refresh_tenant_grants",
    "scope_filter",
    "scope_filter_all",
]
