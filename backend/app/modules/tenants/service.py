"""租户管理领域业务服务：登记并投递开通、列表/详情/进度查询、候选管理员查询、停用/启用、改套餐与改到期。

不注册为 AI 工具：租户登记、开通、停用/启用、改套餐与改到期均属于平台高敏基础设施操作，
按已签定 AI 工具清单全部禁止开放给 AI 智能体调用。
"""

import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import NoReturn
from uuid import UUID, uuid4

from psycopg import errors as psycopg_errors
from pydantic import JsonValue
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.guard import (
    AuthenticatedSession,
    UtcClock,
    lock_and_verify_platform_actor,
    read_clock,
    utc_now,
)
from app.auth.permissions import (
    PLATFORM_TENANT_CREATE,
    PLATFORM_TENANT_UPDATE_EXPIRY,
    PLATFORM_TENANT_UPDATE_PLAN,
    PLATFORM_TENANT_UPDATE_STATUS,
)
from app.core.config_registry import PAGE_SIZE_MAX_KEY, get_config_value
from app.core.errors import AppError, ErrorCode
from app.core.security import generate_temporary_password, hash_password_async
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.plans import Plan
from app.db.platform.tenants import (
    ProvisioningStepKey,
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantMigrationStatus,
    TenantProvisioningStep,
)
from app.modules.plans.service import get_enabled_plan
from app.modules.platform.service import (
    normalize_and_validate_display_name,
    normalize_and_validate_email,
    normalize_and_validate_username,
)
from app.modules.tenants.schemas import (
    PROVISIONING_STEP_TITLES,
    PROVISIONING_STEPS,
    PROVISIONING_TOTAL_STEPS,
    TENANT_PROVISION_TASK_NAME,
    CreateTenantRequest,
    CreateTenantResponse,
    ExistingInitialAdminInput,
    NewInitialAdminInput,
    TenantAdminCandidateItem,
    TenantAdminCandidateListResponse,
    TenantDetailResponse,
    TenantDisplayStatus,
    TenantInitialAdminSummary,
    TenantListItem,
    TenantListResponse,
    TenantPlanSummary,
    TenantProvisioningResponse,
    TenantProvisioningStepItem,
    TenantProvisioningSummary,
    TenantProvisionPayload,
    UpdateTenantExpiryRequest,
    UpdateTenantPlanRequest,
    tenant_provision_lock,
)
from app.tasks.dispatch import DispatchStatus, defer_platform_task
from app.tenancy import (
    get_tenant_schema_head,
    resolve_tenant_display_status,
    tenant_database_name,
    validate_tenant_code,
)

_MIN_CANDIDATE_KEYWORD_LENGTH = 2
_MAX_CANDIDATE_KEYWORD_LENGTH = 64
_DUPLICATE_TENANT_CODE_CONSTRAINTS = frozenset({"uq_tenants_code", "uq_tenants_database_name"})


def _get_page_size_max() -> int:
    value = get_config_value(PAGE_SIZE_MAX_KEY)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise TypeError(f"配置项 {PAGE_SIZE_MAX_KEY} 必须为正整数")
    return value


def _validate_positive_int_param(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} 必须为大于等于 1 的整数")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _as_utc_or_none(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return _as_utc(value)


def _iso_utc_or_none(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _as_utc(value).isoformat()


def _escape_like_pattern(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _advisory_lock_key(namespace: str, identifier: str) -> int:
    digest = hashlib.sha256(f"{namespace}:{identifier}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def _field_error(loc: Sequence[str | int], code: str, message: str) -> dict[str, JsonValue]:
    return {"loc": list(loc), "code": code, "message": message}


def _first_field_message(fields: Sequence[JsonValue], fallback: str) -> str:
    if fields and isinstance(fields[0], dict):
        candidate = fields[0].get("message")
        if isinstance(candidate, str) and candidate:
            return candidate
    return fallback


def _raise_validation_errors(fields: Sequence[JsonValue], fallback: str = "请求参数校验失败") -> NoReturn:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        _first_field_message(fields, fallback),
        detail={"fields": list(fields)},
    )


def _validate_future_expires_at(expires_at: datetime | None, *, now: datetime) -> datetime | None:
    if expires_at is None:
        return None
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        _raise_validation_errors(
            [_field_error(("body", "expires_at"), "naive_expires_at", "到期时间必须包含时区信息")],
            "到期时间必须包含时区信息",
        )
    normalized = expires_at.astimezone(UTC)
    if normalized <= _as_utc(now):
        _raise_validation_errors(
            [_field_error(("body", "expires_at"), "expires_at_not_in_future", "到期时间必须晚于当前时间")],
            "到期时间必须晚于当前时间",
        )
    return normalized


def _validate_new_initial_admin_fields(admin_input: NewInitialAdminInput) -> tuple[str, str, str]:
    fields: list[JsonValue] = []
    clean_username = ""
    clean_display_name = ""
    clean_email = ""

    for validator, raw_value, field_name in (
        (normalize_and_validate_username, admin_input.username, "username"),
        (normalize_and_validate_display_name, admin_input.display_name, "display_name"),
        (normalize_and_validate_email, admin_input.email, "email"),
    ):
        try:
            validated = validator(raw_value)
        except AppError as exc:
            err_fields = exc.detail.get("fields") if exc.detail else None
            if isinstance(err_fields, list) and err_fields and isinstance(err_fields[0], dict):
                first = err_fields[0]
                err_code = str(first.get("code", "validation_error"))
                err_msg = str(first.get("message", exc.message))
                fields.append(_field_error(("body", "initial_admin", field_name), err_code, err_msg))
            else:
                fields.append(_field_error(("body", "initial_admin", field_name), "validation_error", exc.message))
        else:
            if field_name == "username":
                clean_username = validated
            elif field_name == "display_name":
                clean_display_name = validated
            else:
                clean_email = validated

    if fields:
        _raise_validation_errors(fields, "初始租户管理员信息校验失败")

    return clean_username, clean_display_name, clean_email


def _duplicate_tenant_code_error(code: str) -> AppError:
    return AppError(
        ErrorCode.VALIDATION_FAILED,
        f"租户编码「{code}」已存在",
        detail={"fields": [_field_error(("body", "code"), "duplicate_tenant_code", "租户编码已存在")]},
    )


def _map_tenant_unique_integrity_error(exc: IntegrityError, code: str) -> AppError | None:
    orig = exc.orig
    if (
        isinstance(orig, psycopg_errors.UniqueViolation)
        and orig.diag.constraint_name in _DUPLICATE_TENANT_CODE_CONSTRAINTS
    ):
        return _duplicate_tenant_code_error(code)
    return None


def _compute_display_status(tenant: Tenant, *, expected_head: str, now: datetime) -> TenantDisplayStatus:
    return resolve_tenant_display_status(
        lifecycle_status=tenant.lifecycle_status,
        schema_revision=tenant.schema_revision,
        expected_schema_head=expected_head,
        expires_at=_as_utc_or_none(tenant.expires_at),
        now=_as_utc(now),
    )


def _to_tenant_list_item(
    tenant: Tenant,
    plan: Plan,
    *,
    completed_steps: int,
    expected_head: str,
    now: datetime,
) -> TenantListItem:
    return TenantListItem(
        tenant_id=tenant.id,
        code=tenant.code,
        name=tenant.name,
        plan=TenantPlanSummary(plan_id=plan.id, code=plan.code, name=plan.name),
        status=_compute_display_status(tenant, expected_head=expected_head, now=now),
        schema_revision=tenant.schema_revision,
        provisioning=TenantProvisioningSummary(
            completed_steps=completed_steps,
            total_steps=PROVISIONING_TOTAL_STEPS,
        ),
        expires_at=_as_utc_or_none(tenant.expires_at),
        created_at=_as_utc(tenant.created_at),
    )


def _to_provisioning_step_items(steps: Sequence[TenantProvisioningStep]) -> list[TenantProvisioningStepItem]:
    ordered = sorted(steps, key=lambda item: item.step_number)
    expected_pairs = [(num, key) for num, key, _ in PROVISIONING_STEPS]
    actual_pairs = [(item.step_number, item.step_key) for item in ordered]
    if actual_pairs != expected_pairs:
        raise RuntimeError(f"租户开通步骤数据不完整，期望 6 条标准步骤，实际：{actual_pairs!r}")
    return [
        TenantProvisioningStepItem(
            step=item.step_number,
            key=item.step_key,
            title=PROVISIONING_STEP_TITLES[item.step_key],
            status=item.status,
            attempts=item.attempts,
            started_at=_as_utc_or_none(item.started_at),
            finished_at=_as_utc_or_none(item.finished_at),
            error_message=item.error_message,
        )
        for item in ordered
    ]


async def _load_tenant_completed_steps(session: AsyncSession, tenant_id: UUID) -> int:
    count = (
        await session.execute(
            select(func.count(TenantProvisioningStep.step_number)).where(
                TenantProvisioningStep.tenant_id == tenant_id,
                TenantProvisioningStep.status == ProvisioningStepStatus.SUCCEEDED,
            )
        )
    ).scalar_one()
    return int(count)


async def _load_tenant_plan_or_fail(session: AsyncSession, plan_id: UUID) -> Plan:
    plan = await session.get(Plan, plan_id)
    if plan is None:
        raise RuntimeError(f"租户绑定的功能套餐不存在：{plan_id}")
    return plan


async def _lock_tenant_for_update_or_none(session: AsyncSession, tenant_id: UUID) -> Tenant | None:
    return (
        await session.execute(
            select(Tenant)
            .where(Tenant.id == tenant_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


# 不注册为 AI 工具：租户管理列表查询属于平台基础设施管理操作，按签定表禁止开放给 AI。
async def list_tenants(
    session: AsyncSession,
    *,
    page: int = 1,
    page_size: int = 20,
    clock: UtcClock = utc_now,
) -> TenantListResponse:
    """分页查询租户列表（按创建时间倒序、编号倒序，不开放排序和筛选参数；无 N+1 查询）。"""
    _validate_positive_int_param("page", page)
    _validate_positive_int_param("page_size", page_size)

    effective_page_size = min(page_size, _get_page_size_max())
    total = int((await session.execute(select(func.count(Tenant.id)))).scalar_one())
    offset = (page - 1) * effective_page_size
    if total == 0 or offset >= total:
        return TenantListResponse(items=[], total=total, page=page, page_size=effective_page_size)

    completed_steps_subq = (
        select(
            TenantProvisioningStep.tenant_id.label("tenant_id"),
            func.count(TenantProvisioningStep.step_number).label("completed_steps"),
        )
        .where(TenantProvisioningStep.status == ProvisioningStepStatus.SUCCEEDED)
        .group_by(TenantProvisioningStep.tenant_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(
                Tenant,
                Plan,
                func.coalesce(completed_steps_subq.c.completed_steps, 0).label("completed_steps"),
            )
            .join(Plan, Plan.id == Tenant.plan_id)
            .outerjoin(completed_steps_subq, completed_steps_subq.c.tenant_id == Tenant.id)
            .order_by(Tenant.created_at.desc(), Tenant.id.desc())
            .offset(offset)
            .limit(effective_page_size)
        )
    ).all()

    now = read_clock(clock)
    expected_head = get_tenant_schema_head()
    items = [
        _to_tenant_list_item(
            tenant,
            plan,
            completed_steps=int(completed_steps),
            expected_head=expected_head,
            now=now,
        )
        for tenant, plan, completed_steps in rows
    ]
    return TenantListResponse(items=items, total=total, page=page, page_size=effective_page_size)


# 不注册为 AI 工具：租户详情查询属于平台基础设施管理操作，按签定表禁止开放给 AI。
async def get_tenant(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    clock: UtcClock = utc_now,
) -> TenantDetailResponse:
    """按编号查询租户详情；initial_admin 严格遵循 #26 规格，在第 4 步 initial_admin_account 完成前返回 None。"""
    row = (
        await session.execute(select(Tenant, Plan).join(Plan, Plan.id == Tenant.plan_id).where(Tenant.id == tenant_id))
    ).one_or_none()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "租户不存在")
    tenant, plan = row

    steps = (
        (
            await session.execute(
                select(TenantProvisioningStep)
                .where(TenantProvisioningStep.tenant_id == tenant.id)
                .order_by(TenantProvisioningStep.step_number.asc())
            )
        )
        .scalars()
        .all()
    )
    completed_steps = sum(1 for item in steps if item.status is ProvisioningStepStatus.SUCCEEDED)

    # PR #65 衔接约定：即使在“已有账号”模式下 createTenant 已将选定的 account_id 登记在
    # Tenant.initial_admin_account_id 供 S2-T9 第 4 步消费，getTenant 仍严格以第 4 步
    # （initial_admin_account）状态为 succeeded 作为确立判据，第 4 步完成前统一返回 None。
    step_4_succeeded = any(
        item.step_key is ProvisioningStepKey.INITIAL_ADMIN_ACCOUNT and item.status is ProvisioningStepStatus.SUCCEEDED
        for item in steps
    )
    initial_admin: TenantInitialAdminSummary | None = None
    if step_4_succeeded:
        if tenant.initial_admin_account_id is None:
            raise RuntimeError(f"租户 {tenant.id} 第 4 步已成功但缺少初始管理员账号编号")
        admin_account = await session.get(PlatformAccount, tenant.initial_admin_account_id)
        if admin_account is None:
            raise RuntimeError(
                f"租户 {tenant.id} 第 4 步已成功但初始管理员账号不存在：{tenant.initial_admin_account_id}"
            )
        initial_admin = TenantInitialAdminSummary(
            account_id=admin_account.id,
            username=admin_account.username,
            display_name=admin_account.display_name,
        )

    now = read_clock(clock)
    expected_head = get_tenant_schema_head()
    list_item = _to_tenant_list_item(
        tenant,
        plan,
        completed_steps=completed_steps,
        expected_head=expected_head,
        now=now,
    )
    return TenantDetailResponse(
        **list_item.model_dump(),
        initial_admin=initial_admin,
    )


# 不注册为 AI 工具：租户开通进度查询属于平台基础设施管理操作，按签定表禁止开放给 AI。
async def get_tenant_provisioning(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    clock: UtcClock = utc_now,
) -> TenantProvisioningResponse:
    """查询租户当前开通批次编号、展示状态及按步骤 1–6 升序排列的 6 步进度。"""
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise AppError(ErrorCode.NOT_FOUND, "租户不存在")

    steps = (
        (
            await session.execute(
                select(TenantProvisioningStep)
                .where(TenantProvisioningStep.tenant_id == tenant.id)
                .order_by(TenantProvisioningStep.step_number.asc())
            )
        )
        .scalars()
        .all()
    )
    now = read_clock(clock)
    expected_head = get_tenant_schema_head()
    return TenantProvisioningResponse(
        task_id=tenant.provisioning_attempt_id,
        status=_compute_display_status(tenant, expected_head=expected_head, now=now),
        steps=_to_provisioning_step_items(steps),
    )


# 不注册为 AI 工具：初始管理员候选账号查询服务于平台开通租户向导，按签定表禁止开放给 AI。
async def list_tenant_admin_candidates(
    session: AsyncSession,
    *,
    keyword: str,
    page: int = 1,
    page_size: int = 20,
) -> TenantAdminCandidateListResponse:
    """按关键字（去首尾空白后 2–64 字）搜索状态为正常的平台账号，供开通租户时选择已有初始管理员。"""
    _validate_positive_int_param("page", page)
    _validate_positive_int_param("page_size", page_size)

    if "\x00" in keyword:
        _raise_validation_errors(
            [_field_error(("query", "keyword"), "invalid_keyword", "搜索关键字不能包含非法空字符")],
            "搜索关键字不能包含非法空字符",
        )
    clean_keyword = keyword.strip()
    if len(clean_keyword) < _MIN_CANDIDATE_KEYWORD_LENGTH or len(clean_keyword) > _MAX_CANDIDATE_KEYWORD_LENGTH:
        keyword_msg = (
            f"搜索关键字去除首尾空白后长度须为 {_MIN_CANDIDATE_KEYWORD_LENGTH}–{_MAX_CANDIDATE_KEYWORD_LENGTH} 个字符"
        )
        _raise_validation_errors(
            [_field_error(("query", "keyword"), "invalid_keyword", keyword_msg)],
            keyword_msg,
        )

    effective_page_size = min(page_size, _get_page_size_max())
    pattern = f"%{_escape_like_pattern(clean_keyword)}%"
    search_predicate = or_(
        PlatformAccount.username.ilike(pattern, escape="\\"),
        PlatformAccount.display_name.ilike(pattern, escape="\\"),
        PlatformAccount.email.ilike(pattern, escape="\\"),
    )
    filters = (PlatformAccount.status == PlatformAccountStatus.ACTIVE, search_predicate)

    total = int((await session.execute(select(func.count(PlatformAccount.id)).where(*filters))).scalar_one())
    offset = (page - 1) * effective_page_size
    if total == 0 or offset >= total:
        return TenantAdminCandidateListResponse(items=[], total=total, page=page, page_size=effective_page_size)

    accounts = (
        (
            await session.execute(
                select(PlatformAccount)
                .where(*filters)
                .order_by(PlatformAccount.username.asc(), PlatformAccount.id.asc())
                .offset(offset)
                .limit(effective_page_size)
            )
        )
        .scalars()
        .all()
    )
    items = [
        TenantAdminCandidateItem(
            account_id=acc.id,
            username=acc.username,
            display_name=acc.display_name,
            email=acc.email,
        )
        for acc in accounts
    ]
    return TenantAdminCandidateListResponse(items=items, total=total, page=page, page_size=effective_page_size)


# 不注册为 AI 工具：发起租户开通属于平台高敏基础设施写操作并涉及一次性初始密码，按签定表禁止开放给 AI。
async def create_tenant(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    payload: CreateTenantRequest,
    clock: UtcClock = utc_now,
) -> CreateTenantResponse:
    """登记新租户、初始化 6 条待执行步骤并在同一平台库事务内投递 tenants.provision 异步任务（202）。

    跨工单衔接说明（供 S2-T9 #35 第 4 步 initial_admin_account 消费）：
    - mode="existing"：Tenant.initial_admin_account_id 写入所选已有平台账号编号，4 个 pending_admin_* 列均为 None；
      第 4 步核对账号仍存在且正常后将该步标记为 succeeded。
    - mode="new"：Tenant.initial_admin_account_id 为 None，4 个 pending_admin_* 列写入待创建账号信息
      （仅存 Argon2id 哈希）；第 4 步创建 PlatformAccount（需首次改密）、回填 Tenant.initial_admin_account_id
      并清空全部 pending_admin_* 列。
    - 两种模式下，getTenant 均在第 4 步状态为 succeeded 前返回 initial_admin=None。
    """
    # 1. 纯入参校验（编码格式、到期时间时区与未来校验、初始管理员模式互斥与字段规范化）
    try:
        validated_code = validate_tenant_code(payload.code)
    except ValueError as exc:
        _raise_validation_errors([_field_error(("body", "code"), "invalid_tenant_code", str(exc))], str(exc))
    database_name = tenant_database_name(validated_code)

    pre_check_now = read_clock(clock)
    _validate_future_expires_at(payload.expires_at, now=pre_check_now)

    initial_admin = payload.initial_admin
    is_existing_mode = isinstance(initial_admin, ExistingInitialAdminInput)
    is_new_mode = isinstance(initial_admin, NewInitialAdminInput)
    if is_existing_mode == is_new_mode:
        _raise_validation_errors(
            [
                _field_error(
                    ("body", "initial_admin"),
                    "invalid_initial_admin_mode",
                    "初始租户管理员必须明确且唯一指定已有账号（existing）或新建账号（new）模式",
                )
            ],
            "初始租户管理员模式无效",
        )

    existing_account_id: UUID | None = None
    clean_username: str | None = None
    clean_display_name: str | None = None
    clean_email: str | None = None
    initial_admin_password: str | None = None
    password_hash: str | None = None

    if is_new_mode:
        assert isinstance(initial_admin, NewInitialAdminInput)
        clean_username, clean_display_name, clean_email = _validate_new_initial_admin_fields(initial_admin)
        # 在加任何数据库锁之前，于线程池计算一次性初始密码的 Argon2id 哈希，避免锁内耗时与阻塞事件循环
        initial_admin_password = generate_temporary_password(username=clean_username)
        password_hash = await hash_password_async(initial_admin_password)
    else:
        assert isinstance(initial_admin, ExistingInitialAdminInput)
        existing_account_id = initial_admin.account_id

    # 2. 同一平台库事务内按全局无环锁序执行操作人锁后复核、业务校验、登记写入、任务投递与平台审计；任一步失败整笔回滚
    # 锁序：PlatformAccount(id ASC, FOR SHARE) -> PlatformAdmin(FOR SHARE) -> ServerSession(FOR SHARE)
    # -> 复核操作人 -> Plan(FOR SHARE) -> pg_advisory_xact_lock(升序)
    try:
        extra_accounts: tuple[UUID, ...] = (existing_account_id,) if existing_account_id is not None else ()
        now, locked_accounts_by_id = await lock_and_verify_platform_actor(
            session,
            auth_session,
            required_permission=PLATFORM_TENANT_CREATE,
            clock=clock,
            extra_account_ids=extra_accounts,
        )

        # 锁定目标功能套餐（FOR SHARE），阻止并发停用导致绑定已停用套餐
        plan = await get_enabled_plan(session, payload.plan_id, for_share=True)

        # 以锁后时钟复核到期时间严格晚于当前时间
        normalized_expires_at = _validate_future_expires_at(payload.expires_at, now=now)

        # 核对租户编码唯一性（最终仍由数据库唯一约束兜底并发竞态）
        existing_tenant_id = (
            await session.execute(select(Tenant.id).where(Tenant.code == validated_code))
        ).scalar_one_or_none()
        if existing_tenant_id is not None:
            raise _duplicate_tenant_code_error(validated_code)

        if is_existing_mode:
            assert existing_account_id is not None
            # 已在上方 lock_and_verify_platform_actor 中与操作人账号合并升序 FOR SHARE 一次锁定，绝不二次补锁
            account = locked_accounts_by_id.get(existing_account_id)
            if account is None:
                _raise_validation_errors(
                    [
                        _field_error(
                            ("body", "initial_admin", "account_id"),
                            "account_not_found",
                            "所选初始租户管理员账号不存在",
                        )
                    ],
                    "所选初始租户管理员账号不存在",
                )
            if account.status is not PlatformAccountStatus.ACTIVE:
                _raise_validation_errors(
                    [
                        _field_error(
                            ("body", "initial_admin", "account_id"),
                            "account_not_active",
                            "所选初始租户管理员账号状态异常，无法指定为初始管理员",
                        )
                    ],
                    "所选初始租户管理员账号状态异常",
                )
        else:
            assert clean_username is not None
            assert clean_display_name is not None
            assert clean_email is not None
            assert password_hash is not None

            # 按固定顺序获取事务级咨询锁，串行化并发新建同名/同邮箱待创建管理员的竞态检查
            lock_keys = sorted(
                {
                    _advisory_lock_key("tenant_pending_admin_username", clean_username.lower()),
                    _advisory_lock_key("tenant_pending_admin_email", clean_email.lower()),
                }
            )
            for lock_key in lock_keys:
                await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})

            conflict_fields: list[JsonValue] = []
            username_in_accounts = (
                await session.execute(
                    select(PlatformAccount.id).where(func.lower(PlatformAccount.username) == clean_username.lower())
                )
            ).scalar_one_or_none()
            username_in_pending = (
                await session.execute(
                    select(Tenant.id).where(
                        Tenant.pending_admin_username.is_not(None),
                        func.lower(Tenant.pending_admin_username) == clean_username.lower(),
                    )
                )
            ).scalar_one_or_none()
            if username_in_accounts is not None or username_in_pending is not None:
                conflict_fields.append(
                    _field_error(
                        ("body", "initial_admin", "username"),
                        "duplicate_username",
                        "用户名已被其他账号或待开通租户占用（不区分大小写）",
                    )
                )

            email_in_accounts = (
                await session.execute(
                    select(PlatformAccount.id).where(func.lower(PlatformAccount.email) == clean_email.lower())
                )
            ).scalar_one_or_none()
            email_in_pending = (
                await session.execute(
                    select(Tenant.id).where(
                        Tenant.pending_admin_email.is_not(None),
                        func.lower(Tenant.pending_admin_email) == clean_email.lower(),
                    )
                )
            ).scalar_one_or_none()
            if email_in_accounts is not None or email_in_pending is not None:
                conflict_fields.append(
                    _field_error(
                        ("body", "initial_admin", "email"),
                        "duplicate_email",
                        "邮箱已被其他账号或待开通租户占用",
                    )
                )

            if conflict_fields:
                _raise_validation_errors(conflict_fields, "初始租户管理员用户名或邮箱已被占用")

        attempt_id = uuid4()
        tenant = Tenant(
            code=validated_code,
            name=payload.name,
            plan_id=plan.id,
            lifecycle_status=TenantLifecycleStatus.PROVISIONING,
            expires_at=normalized_expires_at,
            database_name=database_name,
            schema_revision=None,
            migration_status=TenantMigrationStatus.PENDING,
            migration_error=None,
            migration_status_changed_at=now,
            initial_admin_account_id=existing_account_id,
            pending_admin_username=clean_username,
            pending_admin_display_name=clean_display_name,
            pending_admin_email=clean_email,
            pending_admin_password_hash=password_hash,
            provisioning_attempt_id=attempt_id,
            initiated_by_account_id=auth_session.account_id,
            ready_at=None,
            created_at=now,
            updated_at=now,
        )
        session.add(tenant)
        try:
            await session.flush()
        except IntegrityError as exc:
            mapped = _map_tenant_unique_integrity_error(exc, validated_code)
            if mapped is not None:
                raise mapped from exc
            raise

        step_rows = [
            TenantProvisioningStep(
                tenant_id=tenant.id,
                step_number=step_number,
                step_key=step_key,
                status=ProvisioningStepStatus.PENDING,
                attempts=0,
                started_at=None,
                finished_at=None,
                error_message=None,
            )
            for step_number, step_key, _ in PROVISIONING_STEPS
        ]
        session.add_all(step_rows)
        await session.flush()

        # 同事务投递 tenants.provision：参数严格按 v1 契约，绝不含初始密码或密码哈希
        task_payload = TenantProvisionPayload(
            tenant_id=tenant.id,
            attempt_id=attempt_id,
            initiated_by_account_id=auth_session.account_id,
        )
        dispatch_result = await defer_platform_task(
            session,
            TENANT_PROVISION_TASK_NAME,
            task_payload,
            tenant_id=tenant.id,
            business_op_id=attempt_id,
            lock=tenant_provision_lock(tenant.id),
        )
        if dispatch_result.status is not DispatchStatus.ENQUEUED:
            raise RuntimeError(f"新建租户 {tenant.id} 投递开通任务意外命中去重：{dispatch_result.status.value}")

        audit_detail: Mapping[str, str | int | float | bool | None] = {
            "tenant_code": tenant.code,
            "tenant_name": tenant.name,
            "database_name": tenant.database_name,
            "plan_code": plan.code,
            "attempt_id": str(attempt_id),
            "initial_admin_mode": "existing" if is_existing_mode else "new",
            "initial_admin_account_id": str(existing_account_id) if existing_account_id is not None else None,
            "pending_admin_username": clean_username,
            "expires_at": _iso_utc_or_none(normalized_expires_at),
        }
        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.TENANT_PROVISIONING_REQUESTED,
            target_type="tenant",
            target_id=tenant.id,
            outcome=AuditOutcome.ALLOWED,
            detail=audit_detail,
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    expected_head = get_tenant_schema_head()
    tenant_item = _to_tenant_list_item(
        tenant,
        plan,
        completed_steps=0,
        expected_head=expected_head,
        now=now,
    )
    provisioning = TenantProvisioningResponse(
        task_id=attempt_id,
        status=tenant_item.status,
        steps=_to_provisioning_step_items(step_rows),
    )
    return CreateTenantResponse(
        tenant=tenant_item,
        provisioning=provisioning,
        initial_admin_password=initial_admin_password,
    )


# 不注册为 AI 工具：停用租户属于平台高敏基础设施写操作，按签定表禁止开放给 AI。
async def disable_tenant(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    tenant_id: UUID,
    clock: UtcClock = utc_now,
) -> TenantListItem:
    """停用租户：按全局锁序先锁复核操作人，再锁租户行；已停用幂等返回不写审计，未完成开通报 409。"""
    try:
        # 全局锁序：PlatformAccount → PlatformAdmin → ServerSession(FOR SHARE) → 复核操作人 → Tenant(FOR NO KEY UPDATE)
        now, _ = await lock_and_verify_platform_actor(
            session,
            auth_session,
            required_permission=PLATFORM_TENANT_UPDATE_STATUS,
            clock=clock,
        )
        tenant = await _lock_tenant_for_update_or_none(session, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, "租户不存在")

        expected_head = get_tenant_schema_head()
        current_display_status = _compute_display_status(tenant, expected_head=expected_head, now=now)

        if tenant.lifecycle_status in {TenantLifecycleStatus.PROVISIONING, TenantLifecycleStatus.FAILED}:
            raise AppError(
                ErrorCode.TENANT_STATE_CONFLICT,
                "租户尚未完成开通，当前状态不允许停用",
                detail={"status": current_display_status.value},
            )

        plan = await _load_tenant_plan_or_fail(session, tenant.plan_id)
        completed_steps = await _load_tenant_completed_steps(session, tenant.id)

        if tenant.lifecycle_status is TenantLifecycleStatus.DISABLED:
            return _to_tenant_list_item(
                tenant,
                plan,
                completed_steps=completed_steps,
                expected_head=expected_head,
                now=now,
            )

        previous_lifecycle = tenant.lifecycle_status
        tenant.lifecycle_status = TenantLifecycleStatus.DISABLED
        tenant.updated_at = now
        # S3A 落地租户工作会话时，在此同一函数、同一事务内补上撤销该租户全部活跃租户工作会话。
        await session.flush()

        new_display_status = _compute_display_status(tenant, expected_head=expected_head, now=now)
        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.TENANT_STATUS_CHANGED,
            target_type="tenant",
            target_id=tenant.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "tenant_code": tenant.code,
                "from_lifecycle_status": previous_lifecycle.value,
                "to_lifecycle_status": tenant.lifecycle_status.value,
                "from_display_status": current_display_status.value,
                "to_display_status": new_display_status.value,
            },
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return _to_tenant_list_item(
        tenant,
        plan,
        completed_steps=completed_steps,
        expected_head=expected_head,
        now=now,
    )


# 不注册为 AI 工具：启用租户属于平台高敏基础设施写操作，按签定表禁止开放给 AI。
async def enable_tenant(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    tenant_id: UUID,
    clock: UtcClock = utc_now,
) -> TenantListItem:
    """启用租户：按全局锁序先锁复核操作人，再锁租户行；已停用恢复为 maintenance 或 ready，已启用幂等返回。"""
    try:
        # 全局锁序：PlatformAccount → PlatformAdmin → ServerSession(FOR SHARE) → 复核操作人 → Tenant(FOR NO KEY UPDATE)
        now, _ = await lock_and_verify_platform_actor(
            session,
            auth_session,
            required_permission=PLATFORM_TENANT_UPDATE_STATUS,
            clock=clock,
        )
        tenant = await _lock_tenant_for_update_or_none(session, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, "租户不存在")

        expected_head = get_tenant_schema_head()
        current_display_status = _compute_display_status(tenant, expected_head=expected_head, now=now)

        if tenant.lifecycle_status in {TenantLifecycleStatus.PROVISIONING, TenantLifecycleStatus.FAILED}:
            raise AppError(
                ErrorCode.TENANT_STATE_CONFLICT,
                "租户尚未完成开通，当前状态不允许启用",
                detail={"status": current_display_status.value},
            )

        plan = await _load_tenant_plan_or_fail(session, tenant.plan_id)
        completed_steps = await _load_tenant_completed_steps(session, tenant.id)

        # 已处于启用态（ready / maintenance / expired）：幂等不变更、不写审计，返回当前行
        if tenant.lifecycle_status in {TenantLifecycleStatus.READY, TenantLifecycleStatus.MAINTENANCE}:
            return _to_tenant_list_item(
                tenant,
                plan,
                completed_steps=completed_steps,
                expected_head=expected_head,
                now=now,
            )

        previous_lifecycle = tenant.lifecycle_status
        target_lifecycle = (
            TenantLifecycleStatus.MAINTENANCE
            if tenant.migration_status is TenantMigrationStatus.FAILED
            else TenantLifecycleStatus.READY
        )
        tenant.lifecycle_status = target_lifecycle
        tenant.updated_at = now
        await session.flush()

        new_display_status = _compute_display_status(tenant, expected_head=expected_head, now=now)
        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.TENANT_STATUS_CHANGED,
            target_type="tenant",
            target_id=tenant.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "tenant_code": tenant.code,
                "from_lifecycle_status": previous_lifecycle.value,
                "to_lifecycle_status": tenant.lifecycle_status.value,
                "from_display_status": current_display_status.value,
                "to_display_status": new_display_status.value,
            },
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return _to_tenant_list_item(
        tenant,
        plan,
        completed_steps=completed_steps,
        expected_head=expected_head,
        now=now,
    )


# 不注册为 AI 工具：修改租户功能套餐属于平台高敏基础设施写操作，按签定表禁止开放给 AI。
async def update_tenant_plan(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    tenant_id: UUID,
    payload: UpdateTenantPlanRequest,
    clock: UtcClock = utc_now,
) -> TenantListItem:
    """修改租户功能套餐：按全局锁序先锁复核操作人，再锁租户行与目标启用套餐（FOR SHARE）；相同套餐幂等返回。"""
    try:
        # 全局锁序：Account → Admin → Session(FOR SHARE) → 复核操作人 → Tenant(FOR NO KEY UPDATE) → Plan(FOR SHARE)
        now, _ = await lock_and_verify_platform_actor(
            session,
            auth_session,
            required_permission=PLATFORM_TENANT_UPDATE_PLAN,
            clock=clock,
        )
        tenant = await _lock_tenant_for_update_or_none(session, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, "租户不存在")

        target_plan = await get_enabled_plan(session, payload.plan_id, for_share=True)
        expected_head = get_tenant_schema_head()
        completed_steps = await _load_tenant_completed_steps(session, tenant.id)

        if tenant.plan_id == target_plan.id:
            return _to_tenant_list_item(
                tenant,
                target_plan,
                completed_steps=completed_steps,
                expected_head=expected_head,
                now=now,
            )

        previous_plan = await _load_tenant_plan_or_fail(session, tenant.plan_id)
        tenant.plan_id = target_plan.id
        tenant.updated_at = now
        await session.flush()

        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.TENANT_PLAN_CHANGED,
            target_type="tenant",
            target_id=tenant.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "tenant_code": tenant.code,
                "from_plan_id": str(previous_plan.id),
                "to_plan_id": str(target_plan.id),
                "from_plan_code": previous_plan.code,
                "to_plan_code": target_plan.code,
            },
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return _to_tenant_list_item(
        tenant,
        target_plan,
        completed_steps=completed_steps,
        expected_head=expected_head,
        now=now,
    )


# 不注册为 AI 工具：修改租户到期时间属于平台高敏基础设施写操作，按签定表禁止开放给 AI。
async def update_tenant_expiry(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    tenant_id: UUID,
    payload: UpdateTenantExpiryRequest,
    clock: UtcClock = utc_now,
) -> TenantListItem:
    """修改或清空租户到期时间：按全局锁序先锁复核操作人，再锁租户行，以锁后 UTC 时钟校验非空值晚于当前时间。"""
    try:
        # 全局锁序：PlatformAccount → PlatformAdmin → ServerSession(FOR SHARE) → 复核操作人 → Tenant(FOR NO KEY UPDATE)
        now, _ = await lock_and_verify_platform_actor(
            session,
            auth_session,
            required_permission=PLATFORM_TENANT_UPDATE_EXPIRY,
            clock=clock,
        )
        tenant = await _lock_tenant_for_update_or_none(session, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, "租户不存在")

        new_expires_at = _validate_future_expires_at(payload.expires_at, now=now)

        plan = await _load_tenant_plan_or_fail(session, tenant.plan_id)
        completed_steps = await _load_tenant_completed_steps(session, tenant.id)
        expected_head = get_tenant_schema_head()

        previous_expires_at = _as_utc_or_none(tenant.expires_at)
        if previous_expires_at == new_expires_at:
            return _to_tenant_list_item(
                tenant,
                plan,
                completed_steps=completed_steps,
                expected_head=expected_head,
                now=now,
            )

        tenant.expires_at = new_expires_at
        tenant.updated_at = now
        await session.flush()

        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.TENANT_EXPIRY_CHANGED,
            target_type="tenant",
            target_id=tenant.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "tenant_code": tenant.code,
                "from_expires_at": _iso_utc_or_none(previous_expires_at),
                "to_expires_at": _iso_utc_or_none(new_expires_at),
            },
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return _to_tenant_list_item(
        tenant,
        plan,
        completed_steps=completed_steps,
        expected_head=expected_head,
        now=now,
    )


__all__ = [
    "create_tenant",
    "disable_tenant",
    "enable_tenant",
    "get_tenant",
    "get_tenant_provisioning",
    "list_tenant_admin_candidates",
    "list_tenants",
    "update_tenant_expiry",
    "update_tenant_plan",
]
