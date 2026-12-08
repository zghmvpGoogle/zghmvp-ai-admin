"""租户管理领域业务服务：开通编排、续跑/放弃、列表/详情/进度、候选管理员、停用/启用、改套餐与改到期。

不注册为 AI 工具：租户登记、开通、续跑、放弃、停用/启用、改套餐与改到期均属于平台高敏基础设施操作，
按已签定 AI 工具清单全部禁止开放给 AI 智能体调用。
"""

import asyncio
import hashlib
import logging
from collections.abc import AsyncGenerator, Collection, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Final, NoReturn
from uuid import UUID, uuid4

from alembic.config import Config
from psycopg import errors as psycopg_errors
from pydantic import JsonValue
from sqlalchemy import Connection, Engine, delete, event, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session as SyncSession
from sqlalchemy.pool import NullPool
from sqlalchemy.util import await_only
from sqlalchemy.util.concurrency import in_greenlet

from app.auth.catalog_sync import assign_initial_tenant_admin, sync_permission_catalog
from app.auth.guard import (
    AuthenticatedSession,
    UtcClock,
    lock_and_verify_platform_actor,
    read_clock,
    utc_now,
)
from app.auth.permissions import (
    PLATFORM_TENANT_ABANDON,
    PLATFORM_TENANT_CREATE,
    PLATFORM_TENANT_RETRY_PROVISIONING,
    PLATFORM_TENANT_UPDATE_EXPIRY,
    PLATFORM_TENANT_UPDATE_PLAN,
    PLATFORM_TENANT_UPDATE_STATUS,
    authorize_platform_permission,
    is_available_platform_admin,
    resolve_platform_subject,
)
from app.auth.policy_version import PolicyChangePublisher
from app.auth.sessions import TENANT_DISABLED_REVOKED_REASON, revoke_loaded_sessions
from app.core.config_registry import PAGE_SIZE_MAX_KEY
from app.core.config_store import get_config_value
from app.core.errors import AppError, ErrorCode
from app.core.security import generate_temporary_password, hash_password_async
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.ops import TenantRestoreRun, TenantRestoreStatus
from app.db.platform.plans import Plan
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.tenants import (
    ProvisioningStepKey,
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
    TenantMigrationStatus,
    TenantProvisioningStep,
)
from app.db.tenant.departments import Department, DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.meta import TenantMeta
from app.modules.files import service as files_service
from app.modules.plans.service import get_enabled_plan
from app.modules.platform.service import (
    create_platform_account,
    normalize_and_validate_display_name,
    normalize_and_validate_email,
    normalize_and_validate_username,
)
from app.modules.session.service import revoke_tenant_sessions
from app.modules.tenants.schemas import (
    PROVISIONING_STEP_TITLES,
    PROVISIONING_STEPS,
    PROVISIONING_TOTAL_STEPS,
    TENANT_DROP_DATABASE_TASK_NAME,
    TENANT_PROVISION_TASK_NAME,
    CreateTenantRequest,
    CreateTenantResponse,
    ExistingInitialAdminInput,
    MemberAccountView,
    NewInitialAdminInput,
    TenantAdminCandidateItem,
    TenantAdminCandidateListResponse,
    TenantDetailResponse,
    TenantDisplayStatus,
    TenantDropDatabasePayload,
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
    tenant_drop_database_lock,
    tenant_provision_lock,
)
from app.tasks.dispatch import (
    DispatchStatus,
    PlatformTaskJobState,
    TaskCenterMeta,
    defer_platform_task,
    delete_tenant_task_dispatches,
    get_platform_task_job_state,
    manual_retry_platform_task,
    mark_failed,
    mark_succeeded,
    report_progress,
)
from app.tenancy import (
    DropTenantDatabaseOutcome,
    TenantEnginePool,
    TenantMigrationOutcome,
    create_tenant_database,
    dispose_tenant_engine,
    drop_tenant_database,
    get_bound_migration_database_url,
    get_tenant_schema_head,
    migrate_tenant,
    open_tenant_provisioning_session,
    resolve_tenant_display_status,
    tenant_database_name,
    tenant_identity_marker,
    validate_tenant_code,
)
from app.tenancy.builtin_dictionaries import sync_builtin_dictionaries
from app.tenancy.database import SafeTenancyError, format_safe_database_error

logger = logging.getLogger(__name__)

_MIN_CANDIDATE_KEYWORD_LENGTH = 2
_MAX_CANDIDATE_KEYWORD_LENGTH = 64
_DUPLICATE_TENANT_CODE_CONSTRAINTS = frozenset({"uq_tenants_code", "uq_tenants_database_name"})
_PROVISIONING_LOCK_NAMESPACE: Final[str] = "zghmvp:tenant_provisioning:"
_PROVISIONING_ACTOR_DESCRIPTION: Final[str] = "平台开通任务"
_SYSTEM_EMPLOYEE_DISPLAY_NAME: Final[str] = "系统"
_INITIAL_ADMIN_EMPLOYEE_NO: Final[str] = "admin"
_FAILURE_PERSIST_MAX_ATTEMPTS: Final[int] = 3
_FAILURE_PERSIST_RETRY_DELAYS: Final[tuple[float, ...]] = (0.05, 0.1)
_TERMINAL_RECOVERY_JOB_STATES: Final[frozenset[PlatformTaskJobState]] = frozenset(
    {
        PlatformTaskJobState.FAILED,
        PlatformTaskJobState.ABORTED,
        PlatformTaskJobState.SUCCEEDED,
    }
)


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


@dataclass(frozen=True, slots=True)
class _PreparedCreateTenantInput:
    validated_code: str
    database_name: str
    is_existing_mode: bool
    existing_account_id: UUID | None
    clean_username: str | None
    clean_display_name: str | None
    clean_email: str | None
    initial_admin_password: str | None
    password_hash: str | None


async def _prepare_create_tenant_input(
    payload: CreateTenantRequest,
    *,
    clock: UtcClock,
) -> _PreparedCreateTenantInput:
    """在获取任何数据库锁之前完成纯入参校验与一次性密码 Argon2id 哈希预计算。"""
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

    return _PreparedCreateTenantInput(
        validated_code=validated_code,
        database_name=database_name,
        is_existing_mode=is_existing_mode,
        existing_account_id=existing_account_id,
        clean_username=clean_username,
        clean_display_name=clean_display_name,
        clean_email=clean_email,
        initial_admin_password=initial_admin_password,
        password_hash=password_hash,
    )


async def _create_tenant_in_locked_tx(
    session: AsyncSession,
    *,
    actor_account_id: UUID,
    now: datetime,
    locked_accounts_by_id: Mapping[UUID, PlatformAccount],
    payload: CreateTenantRequest,
    prepared: _PreparedCreateTenantInput,
) -> CreateTenantResponse:
    """在操作人行锁与权限复核完成后，同事务校验套餐/编码/初始管理员、登记租户、投递开通任务并写审计。"""
    # 锁定目标功能套餐（FOR SHARE），阻止并发停用导致绑定已停用套餐
    plan = await get_enabled_plan(session, payload.plan_id, for_share=True)

    # 以锁后时钟复核到期时间严格晚于当前时间
    normalized_expires_at = _validate_future_expires_at(payload.expires_at, now=now)

    # 核对租户编码唯一性（最终仍由数据库唯一约束兜底并发竞态）
    existing_tenant_id = (
        await session.execute(select(Tenant.id).where(Tenant.code == prepared.validated_code))
    ).scalar_one_or_none()
    if existing_tenant_id is not None:
        raise _duplicate_tenant_code_error(prepared.validated_code)

    if prepared.is_existing_mode:
        assert prepared.existing_account_id is not None
        # 已在调用方与操作人账号合并升序 FOR SHARE 一次锁定，绝不二次补锁
        account = locked_accounts_by_id.get(prepared.existing_account_id)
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
        assert prepared.clean_username is not None
        assert prepared.clean_display_name is not None
        assert prepared.clean_email is not None
        assert prepared.password_hash is not None

        # 按固定顺序获取事务级咨询锁，串行化并发新建同名/同邮箱待创建管理员的竞态检查
        lock_keys = sorted(
            {
                _advisory_lock_key("tenant_pending_admin_username", prepared.clean_username.lower()),
                _advisory_lock_key("tenant_pending_admin_email", prepared.clean_email.lower()),
            }
        )
        for lock_key in lock_keys:
            await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})

        conflict_fields: list[JsonValue] = []
        username_in_accounts = (
            await session.execute(
                select(PlatformAccount.id).where(
                    func.lower(PlatformAccount.username) == prepared.clean_username.lower()
                )
            )
        ).scalar_one_or_none()
        username_in_pending = (
            await session.execute(
                select(Tenant.id).where(
                    Tenant.pending_admin_username.is_not(None),
                    func.lower(Tenant.pending_admin_username) == prepared.clean_username.lower(),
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
                select(PlatformAccount.id).where(func.lower(PlatformAccount.email) == prepared.clean_email.lower())
            )
        ).scalar_one_or_none()
        email_in_pending = (
            await session.execute(
                select(Tenant.id).where(
                    Tenant.pending_admin_email.is_not(None),
                    func.lower(Tenant.pending_admin_email) == prepared.clean_email.lower(),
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
        code=prepared.validated_code,
        name=payload.name,
        plan_id=plan.id,
        lifecycle_status=TenantLifecycleStatus.PROVISIONING,
        expires_at=normalized_expires_at,
        database_name=prepared.database_name,
        schema_revision=None,
        migration_status=TenantMigrationStatus.PENDING,
        migration_error=None,
        migration_status_changed_at=now,
        initial_admin_account_id=prepared.existing_account_id,
        pending_admin_username=prepared.clean_username,
        pending_admin_display_name=prepared.clean_display_name,
        pending_admin_email=prepared.clean_email,
        pending_admin_password_hash=prepared.password_hash,
        provisioning_attempt_id=attempt_id,
        initiated_by_account_id=actor_account_id,
        ready_at=None,
        created_at=now,
        updated_at=now,
    )
    session.add(tenant)
    try:
        await session.flush()
    except IntegrityError as exc:
        mapped = _map_tenant_unique_integrity_error(exc, prepared.validated_code)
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
        initiated_by_account_id=actor_account_id,
    )
    dispatch_result = await defer_platform_task(
        session,
        TENANT_PROVISION_TASK_NAME,
        task_payload,
        tenant_id=tenant.id,
        business_op_id=attempt_id,
        meta=TaskCenterMeta(
            kind=TENANT_PROVISION_TASK_NAME,
            title=f"开通租户：{tenant.name}",
            initiator_account_id=actor_account_id,
            subject_type="tenant",
            subject_id=str(tenant.id),
            progress_total=PROVISIONING_TOTAL_STEPS,
            stage_label="已排队，等待执行",
        ),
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
        "initial_admin_mode": "existing" if prepared.is_existing_mode else "new",
        "initial_admin_account_id": (
            str(prepared.existing_account_id) if prepared.existing_account_id is not None else None
        ),
        "pending_admin_username": prepared.clean_username,
        "expires_at": _iso_utc_or_none(normalized_expires_at),
    }
    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        action=AuditAction.TENANT_PROVISIONING_REQUESTED,
        target_type="tenant",
        target_id=tenant.id,
        outcome=AuditOutcome.ALLOWED,
        detail=audit_detail,
    )
    await session.commit()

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
        initial_admin_password=prepared.initial_admin_password,
    )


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
    prepared = await _prepare_create_tenant_input(payload, clock=clock)

    # 同一平台库事务内按全局无环锁序执行操作人锁后复核、业务校验、登记写入、任务投递与平台审计；任一步失败整笔回滚
    # 锁序：PlatformAccount(id ASC, FOR SHARE) -> PlatformAdmin(FOR SHARE) -> ServerSession(FOR SHARE)
    # -> 复核操作人 -> Plan(FOR SHARE) -> pg_advisory_xact_lock(升序)
    try:
        extra_accounts: tuple[UUID, ...] = (
            (prepared.existing_account_id,) if prepared.existing_account_id is not None else ()
        )
        now, locked_accounts_by_id = await lock_and_verify_platform_actor(
            session,
            auth_session,
            required_permission=PLATFORM_TENANT_CREATE,
            clock=clock,
            extra_account_ids=extra_accounts,
        )
        return await _create_tenant_in_locked_tx(
            session,
            actor_account_id=auth_session.account_id,
            now=now,
            locked_accounts_by_id=locked_accounts_by_id,
            payload=payload,
            prepared=prepared,
        )
    except Exception:
        await session.rollback()
        raise


# 不注册为 AI 工具：供本地开发种子等服务器内部流程以可用平台管理员身份发起租户开通，严禁暴露给 AI 或 HTTP。
async def create_tenant_by_platform_admin(
    session: AsyncSession,
    *,
    actor_account_id: UUID,
    payload: CreateTenantRequest,
    clock: UtcClock = utc_now,
) -> CreateTenantResponse:
    """以指定可用平台管理员身份登记新租户并同事务投递开通任务（不构造伪造 HTTP 会话，校验完全复用主流程）。"""
    prepared = await _prepare_create_tenant_input(payload, clock=clock)

    try:
        extra_accounts: tuple[UUID, ...] = (
            (prepared.existing_account_id,) if prepared.existing_account_id is not None else ()
        )
        account_ids = sorted({actor_account_id, *extra_accounts})
        locked_accounts = list(
            (
                await session.execute(
                    select(PlatformAccount)
                    .where(PlatformAccount.id.in_(account_ids))
                    .order_by(PlatformAccount.id.asc())
                    .with_for_update(read=True)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        locked_admin = (
            await session.execute(
                select(PlatformAdmin)
                .where(PlatformAdmin.account_id == actor_account_id)
                .order_by(PlatformAdmin.account_id.asc())
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        locked_accounts_by_id = {account.id: account for account in locked_accounts}
        actor_account = locked_accounts_by_id.get(actor_account_id)
        if not is_available_platform_admin(actor_account, locked_admin):
            raise AppError(ErrorCode.PERMISSION_DENIED, "指定的平台管理员账号不存在或不可用")
        authorize_platform_permission(
            resolve_platform_subject(actor_account_id, is_active_platform_admin=True),
            PLATFORM_TENANT_CREATE,
        )
        now = read_clock(clock)
        return await _create_tenant_in_locked_tx(
            session,
            actor_account_id=actor_account_id,
            now=now,
            locked_accounts_by_id=locked_accounts_by_id,
            payload=payload,
            prepared=prepared,
        )
    except Exception:
        await session.rollback()
        raise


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
        await session.flush()

        # 同一写事务内撤销该租户全部活跃租户工作会话（排除操作人平台会话，按不可变主键全序加锁）
        await revoke_tenant_sessions(
            session,
            tenant_id=tenant.id,
            exclude_session_id=auth_session.session_id,
            reason=TENANT_DISABLED_REVOKED_REASON,
            revoked_at=now,
        )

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


class _ProvisioningStepError(RuntimeError):
    """开通步骤受控安全失败异常：safe_message 仅允许静态或已脱敏中文文案，绝不含敏感凭据或连接串。"""

    def __init__(self, safe_message: str) -> None:
        super().__init__(safe_message)
        self.safe_message = safe_message


def tenant_provisioning_lock_key(tenant_id: UUID) -> int:
    """将租户编号确定性映射为 64 位有符号整型 PostgreSQL 开通咨询锁键（独立于迁移锁与库生命周期锁）。"""
    if not isinstance(tenant_id, UUID):
        raise TypeError("租户编号必须为 UUID")
    digest = hashlib.blake2b(
        f"{_PROVISIONING_LOCK_NAMESPACE}{tenant_id}".encode(),
        digest_size=8,
    ).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


def _resolve_platform_engine_from_factory(
    platform_session_factory: async_sessionmaker[AsyncSession],
) -> AsyncEngine:
    bind = platform_session_factory.kw.get("bind")
    if isinstance(bind, AsyncEngine):
        return bind
    raise RuntimeError("平台库会话工厂未绑定 AsyncEngine")


def _resolve_platform_url_from_session(platform_session: AsyncSession) -> URL:
    bind = platform_session.get_bind()
    if isinstance(bind, Connection):
        return bind.engine.url
    if isinstance(bind, Engine):
        return bind.url
    raise RuntimeError("无法从平台库会话推导数据库连接地址")


async def _await_uninterruptible[T](
    coro: Coroutine[object, object, T],
    *,
    cancel_sink: list[asyncio.CancelledError] | None = None,
) -> T:
    """等待关键收尾协程自然完成：屏蔽反复取消并记录到 cancel_sink，避免 asyncio.shield 脱离等待泄漏连接。"""
    task = asyncio.ensure_future(coro)
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise
            if cancel_sink is not None and not cancel_sink:
                cancel_sink.append(exc)
            continue


async def _safe_dispose_provisioning_tenant_engine(
    tenant_id: UUID,
    *,
    engine_pool: TenantEnginePool | None,
) -> None:
    """步骤退出时主动关闭并移除该租户的开通专用引擎缓存，绝不影响其他已就绪租户连接池。"""
    try:
        await dispose_tenant_engine(tenant_id, engine_pool=engine_pool)
    except Exception as exc:
        logger.warning(
            "释放租户开通专用连接池失败",
            extra={"tenant_id": str(tenant_id), "error_type": type(exc).__name__},
        )


@dataclass
class _ProvisioningAdvisoryLockLease:
    """租户开通咨询锁租约：支持在原物理连接上核验咨询锁是否仍由本会话持有。"""

    acquired: bool
    lock_key: int
    tenant_id: UUID
    _conn: AsyncConnection | None

    async def is_still_held(self) -> bool:
        """在原咨询锁物理连接上查询 pg_locks，确认本后端会话仍持有该 64 位咨询锁。"""
        if not self.acquired or self._conn is None or self._conn.closed:
            return False
        try:
            result = await self._conn.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_locks "
                    "WHERE locktype = 'advisory' "
                    "AND pid = pg_backend_pid() "
                    "AND granted "
                    "AND objsubid = 1 "
                    "AND ((classid::bigint << 32) | objid::bigint) = :key"
                    ")"
                ),
                {"key": self.lock_key},
            )
            return bool(result.scalar_one())
        except Exception:
            return False


async def _release_provisioning_lock_connection(
    lock_conn: AsyncConnection,
    *,
    lock_key: int | None,
    tenant_id: UUID,
) -> None:
    try:
        if lock_key is not None and not lock_conn.closed:
            try:
                await lock_conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
            except Exception as exc:
                logger.warning(
                    "显式释放租户开通咨询锁失败，将随连接关闭自动释放",
                    extra={"tenant_id": str(tenant_id), "error_type": type(exc).__name__},
                )
    finally:
        if not lock_conn.closed:
            try:
                await lock_conn.close()
            except Exception as exc:
                logger.warning(
                    "关闭租户开通咨询锁连接时遇到异常",
                    extra={"tenant_id": str(tenant_id), "error_type": type(exc).__name__},
                )


@asynccontextmanager
async def _hold_provisioning_advisory_lock(
    platform_url: URL,
    tenant_id: UUID,
) -> AsyncGenerator[None]:
    """在独立 NullPool AUTOCOMMIT 连接上持有租户开通咨询锁（屏蔽反复取消，确保同物理连接解锁并关闭）。"""
    lock_key = tenant_provisioning_lock_key(tenant_id)
    lock_engine = create_async_engine(
        platform_url,
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        hide_parameters=True,
    )
    lock_conn: AsyncConnection | None = None
    deferred_cancels: list[asyncio.CancelledError] = []
    unwinding_exc: BaseException | None = None
    try:
        lock_conn = await lock_engine.connect()
        await lock_conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": lock_key})
        yield
    except BaseException as exc:
        unwinding_exc = exc
        raise
    finally:
        try:
            if lock_conn is not None:
                await _await_uninterruptible(
                    _release_provisioning_lock_connection(
                        lock_conn,
                        lock_key=lock_key,
                        tenant_id=tenant_id,
                    ),
                    cancel_sink=deferred_cancels,
                )
        finally:
            await _await_uninterruptible(lock_engine.dispose(), cancel_sink=deferred_cancels)
        if deferred_cancels and not isinstance(unwinding_exc, asyncio.CancelledError):
            raise deferred_cancels[0]


@asynccontextmanager
async def _try_provisioning_advisory_lock(
    platform_url: URL,
    tenant_id: UUID,
) -> AsyncGenerator[_ProvisioningAdvisoryLockLease]:
    """非阻塞尝试获取租户开通咨询锁（供放弃/续跑防死锁互斥与锁存活核验，屏蔽反复取消确保释放并关闭连接）。"""
    lock_key = tenant_provisioning_lock_key(tenant_id)
    lock_engine = create_async_engine(
        platform_url,
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        hide_parameters=True,
    )
    lock_conn: AsyncConnection | None = None
    acquired = False
    deferred_cancels: list[asyncio.CancelledError] = []
    unwinding_exc: BaseException | None = None
    try:
        lock_conn = await lock_engine.connect()
        acquired = bool(
            (await lock_conn.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key})).scalar_one()
        )
        yield _ProvisioningAdvisoryLockLease(
            acquired=acquired,
            lock_key=lock_key,
            tenant_id=tenant_id,
            _conn=lock_conn if acquired else None,
        )
    except BaseException as exc:
        unwinding_exc = exc
        raise
    finally:
        try:
            if lock_conn is not None:
                await _await_uninterruptible(
                    _release_provisioning_lock_connection(
                        lock_conn,
                        lock_key=lock_key if acquired else None,
                        tenant_id=tenant_id,
                    ),
                    cancel_sink=deferred_cancels,
                )
        finally:
            await _await_uninterruptible(lock_engine.dispose(), cancel_sink=deferred_cancels)
        if deferred_cancels and not isinstance(unwinding_exc, asyncio.CancelledError):
            raise deferred_cancels[0]


def _format_safe_provisioning_error(exc: BaseException, *, step_key: ProvisioningStepKey) -> str:
    """将开通步骤异常映射为严格脱敏的安全中文原因，绝不暴露连接串、口令、密码哈希或原始参数。"""
    if isinstance(exc, _ProvisioningStepError):
        return exc.safe_message
    if isinstance(exc, SafeTenancyError):
        return exc.safe_message
    step_title = PROVISIONING_STEP_TITLES[step_key]
    return format_safe_database_error(exc, prefix=f"执行步骤「{step_title}」失败")


def _has_pending_admin_columns_cleared(tenant: Tenant) -> bool:
    return (
        tenant.pending_admin_username is None
        and tenant.pending_admin_display_name is None
        and tenant.pending_admin_email is None
        and tenant.pending_admin_password_hash is None
    )


def _is_step_already_succeeded(tenant: Tenant, step_row: TenantProvisioningStep) -> bool:
    """判断单步是否已成功可跳过（N2：第 4 步额外核对 pending_admin_* 全空且 initial_admin_account_id 非空）。"""
    if step_row.status is not ProvisioningStepStatus.SUCCEEDED:
        return False
    if step_row.step_key is ProvisioningStepKey.INITIAL_ADMIN_ACCOUNT:
        return tenant.initial_admin_account_id is not None and _has_pending_admin_columns_cleared(tenant)
    return True


async def _lock_step_row_or_fail(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    step_number: int,
) -> TenantProvisioningStep:
    step_row = (
        await session.execute(
            select(TenantProvisioningStep)
            .where(
                TenantProvisioningStep.tenant_id == tenant_id,
                TenantProvisioningStep.step_number == step_number,
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if step_row is None:
        raise RuntimeError(f"租户 {tenant_id} 缺少第 {step_number} 步开通记录")
    return step_row


async def _record_step_succeeded_in_tx(
    session: AsyncSession,
    *,
    tenant: Tenant,
    step_row: TenantProvisioningStep,
    payload: TenantProvisionPayload,
    finished_at: datetime,
) -> None:
    step_row.status = ProvisioningStepStatus.SUCCEEDED
    step_row.finished_at = finished_at
    step_row.error_message = None
    await session.flush()
    await record_platform_audit(
        session,
        actor_type=AuditActorType.SYSTEM,
        actor_description=_PROVISIONING_ACTOR_DESCRIPTION,
        action=AuditAction.TENANT_PROVISIONING_STEP_SUCCEEDED,
        target_type="tenant",
        target_id=tenant.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "tenant_code": tenant.code,
            "initiated_by_account_id": str(payload.initiated_by_account_id),
            "attempt_id": str(payload.attempt_id),
            "step": step_row.step_number,
            "step_key": step_row.step_key.value,
            "attempts": step_row.attempts,
        },
    )
    step_title = PROVISIONING_STEP_TITLES[step_row.step_key]
    if step_row.step_number >= PROVISIONING_TOTAL_STEPS:
        await mark_succeeded(
            session,
            tenant_id=tenant.id,
            business_op_id=payload.attempt_id,
            stage_label=step_title,
            progress_done=PROVISIONING_TOTAL_STEPS,
            progress_total=PROVISIONING_TOTAL_STEPS,
        )
    else:
        await report_progress(
            session,
            tenant_id=tenant.id,
            business_op_id=payload.attempt_id,
            done=step_row.step_number,
            total=PROVISIONING_TOTAL_STEPS,
            stage_label=step_title,
            force=True,
        )


async def _run_step_create_database(
    *,
    platform_engine: AsyncEngine,
    tenant_id: UUID,
    tenant_code: str,
    database_name: str,
    migration_database_url: str | URL | None = None,
) -> None:
    await create_tenant_database(
        migration_database_url,
        tenant_id=tenant_id,
        tenant_code=tenant_code,
        database_name=database_name,
        platform_url=platform_engine.url,
    )


async def _run_step_migrate_database(
    *,
    platform_engine: AsyncEngine,
    tenant_id: UUID,
    alembic_config: Config | None,
    engine_pool: TenantEnginePool | None,
    migration_database_url: str | URL | None = None,
) -> None:
    result = await migrate_tenant(
        tenant_id,
        platform_engine=platform_engine,
        migration_database_url=migration_database_url,
        alembic_config=alembic_config,
        engine_pool=engine_pool,
        actor_type=AuditActorType.SYSTEM,
        actor_description=_PROVISIONING_ACTOR_DESCRIPTION,
        allow_provisioning=True,
    )
    if result.outcome is TenantMigrationOutcome.SUCCEEDED:
        return
    if result.outcome is TenantMigrationOutcome.IN_PROGRESS:
        raise _ProvisioningStepError("租户库迁移锁已被其他进程占用，请稍后续跑")
    raise _ProvisioningStepError(result.error_message or "租户库迁移失败")


async def _run_step_initialize_tenant(
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    tenant_code: str,
    engine_pool: TenantEnginePool | None,
    clock: UtcClock,
) -> None:
    now = read_clock(clock)
    platform_engine = _resolve_platform_engine_from_factory(platform_session_factory)
    deferred_cancels: list[asyncio.CancelledError] = []
    unwinding_exc: BaseException | None = None
    try:
        async with (
            PolicyChangePublisher(platform_engine=platform_engine, cache=None) as publisher,
            platform_session_factory() as p_sess,
            open_tenant_provisioning_session(
                tenant_id,
                platform_session=p_sess,
                engine_pool=engine_pool,
            ) as tenant_session,
        ):
            tenant_row = await p_sess.get(Tenant, tenant_id, populate_existing=True)
            if tenant_row is None:
                raise _ProvisioningStepError("租户登记记录不存在，无法初始化租户基础数据")
            root_dept_name = tenant_row.name.strip()[:64]
            if not root_dept_name:
                raise _ProvisioningStepError("租户名称为空，无法创建根部门")
            if p_sess.in_transaction():
                await p_sess.rollback()

            meta_stmt = (
                pg_insert(TenantMeta)
                .values(
                    id=1,
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    initialized_at=now,
                )
                .on_conflict_do_nothing(index_elements=[TenantMeta.id])
            )
            await tenant_session.execute(meta_stmt)

            existing_meta = await tenant_session.get(TenantMeta, 1)
            if existing_meta is None:
                raise _ProvisioningStepError("初始化租户元数据失败")
            if existing_meta.tenant_id != tenant_id or existing_meta.tenant_code != tenant_code:
                raise _ProvisioningStepError("租户库元数据归属与当前租户不一致")

            system_emp_stmt = (
                pg_insert(Employee)
                .values(
                    id=uuid4(),
                    account_id=None,
                    employee_type=EmployeeType.SYSTEM.value,
                    employee_no=None,
                    primary_department_id=None,
                    display_name=_SYSTEM_EMPLOYEE_DISPLAY_NAME,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(
                    index_elements=[Employee.employee_type],
                    index_where=text("employee_type = 'system'"),
                )
            )
            await tenant_session.execute(system_emp_stmt)

            root_dept_stmt = (
                pg_insert(Department)
                .values(
                    id=uuid4(),
                    parent_id=None,
                    name=root_dept_name,
                    sort_order=0,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(
                    index_elements=[Department.parent_id],
                    index_where=text("parent_id IS NULL"),
                )
            )
            await tenant_session.execute(root_dept_stmt)

            root_dept = (
                await tenant_session.execute(select(Department).where(Department.parent_id.is_(None)))
            ).scalar_one_or_none()
            if root_dept is None:
                raise _ProvisioningStepError("初始化租户根部门失败")

            closure_stmt = (
                pg_insert(DepartmentClosure)
                .values(
                    ancestor_id=root_dept.id,
                    descendant_id=root_dept.id,
                    depth=0,
                )
                .on_conflict_do_nothing(
                    index_elements=[DepartmentClosure.ancestor_id, DepartmentClosure.descendant_id],
                )
            )
            await tenant_session.execute(closure_stmt)
            await sync_permission_catalog(
                tenant_session,
                now=now,
                publisher=publisher,
                tenant_id=tenant_id,
            )
            await sync_builtin_dictionaries(tenant_session, now=now)
            await tenant_session.commit()
    except BaseException as exc:
        unwinding_exc = exc
        raise
    finally:
        await _await_uninterruptible(
            _safe_dispose_provisioning_tenant_engine(tenant_id, engine_pool=engine_pool),
            cancel_sink=deferred_cancels,
        )
        if deferred_cancels and not isinstance(unwinding_exc, asyncio.CancelledError):
            raise deferred_cancels[0]


def _map_create_platform_account_error(exc: AppError) -> _ProvisioningStepError:
    """将 S1 create_platform_account 的唯一性/格式校验错误映射为脱敏安全的步骤中文失败原因。"""
    err_fields = exc.detail.get("fields") if isinstance(exc.detail, dict) else None
    if isinstance(err_fields, list):
        for item in err_fields:
            if not isinstance(item, dict):
                continue
            code = item.get("code")
            if code == "duplicate_username":
                return _ProvisioningStepError("初始租户管理员用户名已被其他账号占用")
            if code == "duplicate_email":
                return _ProvisioningStepError("初始租户管理员邮箱已被其他账号占用")
    return _ProvisioningStepError("待创建的初始租户管理员账号信息格式无效")


async def _run_step_initial_admin_account(
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    payload: TenantProvisionPayload,
    clock: UtcClock,
) -> bool:
    """执行第 4 步（initial_admin_account）并在同一平台库事务内标记成功与写入审计。"""
    async with platform_session_factory() as p_sess:
        try:
            peek_tenant = await p_sess.get(Tenant, payload.tenant_id, populate_existing=True)
            if (
                peek_tenant is None
                or peek_tenant.lifecycle_status is not TenantLifecycleStatus.PROVISIONING
                or peek_tenant.provisioning_attempt_id != payload.attempt_id
            ):
                await p_sess.rollback()
                return False

            # 已有账号模式：按全局锁序先锁 PlatformAccount(FOR SHARE)，再锁 Tenant 与步骤行
            if _has_pending_admin_columns_cleared(peek_tenant) and peek_tenant.initial_admin_account_id is not None:
                expected_account_id = peek_tenant.initial_admin_account_id
                locked_account = (
                    await p_sess.execute(
                        select(PlatformAccount)
                        .where(PlatformAccount.id == expected_account_id)
                        .with_for_update(read=True)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()
                tenant = await _lock_tenant_for_update_or_none(p_sess, payload.tenant_id)
                if (
                    tenant is None
                    or tenant.lifecycle_status is not TenantLifecycleStatus.PROVISIONING
                    or tenant.provisioning_attempt_id != payload.attempt_id
                ):
                    await p_sess.rollback()
                    return False
                step_row = await _lock_step_row_or_fail(p_sess, tenant_id=tenant.id, step_number=4)
                if (
                    not _has_pending_admin_columns_cleared(tenant)
                    or tenant.initial_admin_account_id != expected_account_id
                ):
                    raise _ProvisioningStepError("初始租户管理员配置状态发生异常变更")
                if locked_account is None:
                    raise _ProvisioningStepError("指定的初始租户管理员平台账号不存在")
                if locked_account.status is not PlatformAccountStatus.ACTIVE:
                    raise _ProvisioningStepError("指定的初始租户管理员平台账号状态异常，无法作为初始管理员")

                finished_at = read_clock(clock)
                await _record_step_succeeded_in_tx(
                    p_sess,
                    tenant=tenant,
                    step_row=step_row,
                    payload=payload,
                    finished_at=finished_at,
                )
                await p_sess.commit()
                return True

            # 新建账号模式：锁 Tenant 与步骤行，建平台账号、回填 initial_admin_account_id 并清空 pending_admin_*
            tenant = await _lock_tenant_for_update_or_none(p_sess, payload.tenant_id)
            if (
                tenant is None
                or tenant.lifecycle_status is not TenantLifecycleStatus.PROVISIONING
                or tenant.provisioning_attempt_id != payload.attempt_id
            ):
                await p_sess.rollback()
                return False
            step_row = await _lock_step_row_or_fail(p_sess, tenant_id=tenant.id, step_number=4)

            raw_username = tenant.pending_admin_username
            raw_display_name = tenant.pending_admin_display_name
            raw_email = tenant.pending_admin_email
            pending_password_hash = tenant.pending_admin_password_hash
            if (
                tenant.initial_admin_account_id is not None
                or raw_username is None
                or raw_display_name is None
                or raw_email is None
                or pending_password_hash is None
                or not pending_password_hash.strip()
            ):
                raise _ProvisioningStepError("待创建的初始租户管理员账号信息不完整")

            lock_keys = sorted(
                {
                    _advisory_lock_key("tenant_pending_admin_username", raw_username.strip().lower()),
                    _advisory_lock_key("tenant_pending_admin_email", raw_email.strip().lower()),
                }
            )
            for lock_key in lock_keys:
                await p_sess.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})

            # 复用业务第一切片平台账号创建原语（不授予 PlatformAdmin，使用已存 Argon2id 哈希且强制首次改密）
            try:
                new_account = await create_platform_account(
                    p_sess,
                    username=raw_username,
                    display_name=raw_display_name,
                    email=raw_email,
                    password_hash=pending_password_hash,
                    password_change_required=True,
                )
            except AppError as exc:
                raise _map_create_platform_account_error(exc) from None

            finished_at = read_clock(clock)
            tenant.initial_admin_account_id = new_account.id
            tenant.pending_admin_username = None
            tenant.pending_admin_display_name = None
            tenant.pending_admin_email = None
            tenant.pending_admin_password_hash = None
            tenant.updated_at = finished_at
            await _record_step_succeeded_in_tx(
                p_sess,
                tenant=tenant,
                step_row=step_row,
                payload=payload,
                finished_at=finished_at,
            )
            await p_sess.commit()
            return True
        except BaseException:
            await p_sess.rollback()
            raise


async def _run_step_membership(
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    payload: TenantProvisionPayload,
    engine_pool: TenantEnginePool | None,
    clock: UtcClock,
) -> bool:
    """执行第 5 步（membership）：租户库建初始管理员员工记录 + 平台库建成员关系（幂等），退出主动释放开通引擎。"""
    async with platform_session_factory() as p_sess:
        tenant = await p_sess.get(Tenant, payload.tenant_id, populate_existing=True)
        if (
            tenant is None
            or tenant.lifecycle_status is not TenantLifecycleStatus.PROVISIONING
            or tenant.provisioning_attempt_id != payload.attempt_id
        ):
            await p_sess.rollback()
            return False
        if tenant.initial_admin_account_id is None:
            raise _ProvisioningStepError("缺少初始租户管理员账号编号，无法建立成员关系")
        admin_account = await p_sess.get(PlatformAccount, tenant.initial_admin_account_id, populate_existing=True)
        if admin_account is None:
            raise _ProvisioningStepError("初始租户管理员平台账号不存在，无法建立成员关系")
        admin_account_id = admin_account.id
        admin_display_name = admin_account.display_name
        await p_sess.rollback()

    now = read_clock(clock)
    platform_engine = _resolve_platform_engine_from_factory(platform_session_factory)
    deferred_cancels: list[asyncio.CancelledError] = []
    unwinding_exc: BaseException | None = None
    try:
        async with (
            PolicyChangePublisher(platform_engine=platform_engine, cache=None) as publisher,
            platform_session_factory() as p_sess,
            open_tenant_provisioning_session(
                payload.tenant_id,
                platform_session=p_sess,
                engine_pool=engine_pool,
            ) as tenant_session,
        ):
            if p_sess.in_transaction():
                await p_sess.rollback()

            root_dept = (
                await tenant_session.execute(select(Department).where(Department.parent_id.is_(None)))
            ).scalar_one_or_none()
            if root_dept is None:
                raise _ProvisioningStepError("租户根部门不存在，无法创建初始管理员员工资料")

            emp_stmt = (
                pg_insert(Employee)
                .values(
                    id=uuid4(),
                    account_id=admin_account_id,
                    employee_type=EmployeeType.MEMBER.value,
                    employee_no=_INITIAL_ADMIN_EMPLOYEE_NO,
                    primary_department_id=root_dept.id,
                    display_name=admin_display_name,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing(index_elements=[Employee.account_id])
            )
            await tenant_session.execute(emp_stmt)
            admin_emp = (
                await tenant_session.execute(select(Employee).where(Employee.account_id == admin_account_id))
            ).scalar_one_or_none()
            if admin_emp is None:
                raise _ProvisioningStepError("创建初始管理员员工资料失败")
            try:
                await assign_initial_tenant_admin(
                    tenant_session,
                    employee_id=admin_emp.id,
                    root_department_id=root_dept.id,
                    publisher=publisher,
                    tenant_id=payload.tenant_id,
                    created_at=now,
                )
            except RuntimeError as exc:
                raise _ProvisioningStepError(str(exc)) from exc
            await tenant_session.commit()
    except BaseException as exc:
        unwinding_exc = exc
        raise
    finally:
        await _await_uninterruptible(
            _safe_dispose_provisioning_tenant_engine(payload.tenant_id, engine_pool=engine_pool),
            cancel_sink=deferred_cancels,
        )
        if deferred_cancels and not isinstance(unwinding_exc, asyncio.CancelledError):
            raise deferred_cancels[0]

    async with platform_session_factory() as p_sess:
        try:
            # 全局锁序：PlatformAccount(FOR SHARE) -> Tenant(FOR NO KEY UPDATE)
            locked_account = (
                await p_sess.execute(
                    select(PlatformAccount)
                    .where(PlatformAccount.id == admin_account_id)
                    .with_for_update(read=True)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            tenant = await _lock_tenant_for_update_or_none(p_sess, payload.tenant_id)
            if (
                tenant is None
                or tenant.lifecycle_status is not TenantLifecycleStatus.PROVISIONING
                or tenant.provisioning_attempt_id != payload.attempt_id
            ):
                await p_sess.rollback()
                return False
            if locked_account is None:
                raise _ProvisioningStepError("初始租户管理员平台账号不存在，无法建立成员关系")

            created_at = read_clock(clock)
            membership_stmt = (
                pg_insert(TenantMembership)
                .values(
                    account_id=admin_account_id,
                    tenant_id=tenant.id,
                    status=TenantMembershipStatus.ACTIVE,
                    created_at=created_at,
                    status_changed_at=created_at,
                )
                .on_conflict_do_nothing(
                    index_elements=[TenantMembership.account_id, TenantMembership.tenant_id],
                )
            )
            await p_sess.execute(membership_stmt)
            await p_sess.commit()
            return True
        except BaseException:
            await p_sess.rollback()
            raise


async def _run_step_mark_ready(
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    payload: TenantProvisionPayload,
    clock: UtcClock,
) -> bool:
    """执行第 6 步（mark_ready）：同事务核对租户状态、置 ready、标步成功并双写步骤与开通完成审计。"""
    async with platform_session_factory() as p_sess:
        try:
            tenant = await _lock_tenant_for_update_or_none(p_sess, payload.tenant_id)
            if (
                tenant is None
                or tenant.lifecycle_status is not TenantLifecycleStatus.PROVISIONING
                or tenant.provisioning_attempt_id != payload.attempt_id
            ):
                await p_sess.rollback()
                return False

            steps = list(
                (
                    await p_sess.execute(
                        select(TenantProvisioningStep)
                        .where(TenantProvisioningStep.tenant_id == tenant.id)
                        .order_by(TenantProvisioningStep.step_number.asc())
                        .with_for_update(key_share=True)
                        .execution_options(populate_existing=True)
                    )
                )
                .scalars()
                .all()
            )
            step_by_number = {item.step_number: item for item in steps}
            if len(step_by_number) != PROVISIONING_TOTAL_STEPS or 6 not in step_by_number:
                raise _ProvisioningStepError("租户开通步骤记录不完整，无法标记租户就绪")
            for prev_num in range(1, 6):
                if step_by_number[prev_num].status is not ProvisioningStepStatus.SUCCEEDED:
                    raise _ProvisioningStepError("前置开通步骤尚未全部完成，无法标记租户就绪")

            finished_at = read_clock(clock)
            tenant.lifecycle_status = TenantLifecycleStatus.READY
            tenant.ready_at = finished_at
            tenant.updated_at = finished_at
            step_6 = step_by_number[6]
            await _record_step_succeeded_in_tx(
                p_sess,
                tenant=tenant,
                step_row=step_6,
                payload=payload,
                finished_at=finished_at,
            )
            await record_platform_audit(
                p_sess,
                actor_type=AuditActorType.SYSTEM,
                actor_description=_PROVISIONING_ACTOR_DESCRIPTION,
                action=AuditAction.TENANT_PROVISIONED,
                target_type="tenant",
                target_id=tenant.id,
                outcome=AuditOutcome.ALLOWED,
                detail={
                    "tenant_code": tenant.code,
                    "initiated_by_account_id": str(payload.initiated_by_account_id),
                    "attempt_id": str(payload.attempt_id),
                },
            )
            await p_sess.commit()
            return True
        except BaseException:
            await p_sess.rollback()
            raise


async def _commit_step_succeeded(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    payload: TenantProvisionPayload,
    step_number: int,
    clock: UtcClock,
) -> bool:
    """将步骤 1/2/3/5 的成功态与平台审计落库；若守卫不再满足则回滚并返回 False。"""
    async with platform_session_factory() as p_sess:
        try:
            tenant = await _lock_tenant_for_update_or_none(p_sess, payload.tenant_id)
            if (
                tenant is None
                or tenant.lifecycle_status is not TenantLifecycleStatus.PROVISIONING
                or tenant.provisioning_attempt_id != payload.attempt_id
            ):
                await p_sess.rollback()
                return False
            step_row = await _lock_step_row_or_fail(p_sess, tenant_id=tenant.id, step_number=step_number)
            await _record_step_succeeded_in_tx(
                p_sess,
                tenant=tenant,
                step_row=step_row,
                payload=payload,
                finished_at=read_clock(clock),
            )
            await p_sess.commit()
            return True
        except BaseException:
            await p_sess.rollback()
            raise


class _FailurePersistOutcome(StrEnum):
    """开通步骤失败态落库结果：显式区分已落库、旧批次/已成功跳过与平台库临时不可写耗尽。"""

    PERSISTED = "persisted"
    SKIPPED_STALE_OR_SUCCEEDED = "skipped_stale_or_succeeded"
    TRANSIENT_PERSIST_FAILED = "transient_persist_failed"


async def _persist_provisioning_step_failure(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    payload: TenantProvisionPayload,
    step_number: int,
    step_key: ProvisioningStepKey,
    safe_error: str,
    clock: UtcClock,
    fallback_to_next_unfinished: bool = False,
    fallback_error_suffix: str | None = None,
) -> _FailurePersistOutcome:
    """将当前批次未成功步骤与租户可靠落为 failed 并写失败审计（含有限次快速重试，严守 attempt_id 守卫）。"""
    last_exc: Exception | None = None
    for attempt_idx in range(_FAILURE_PERSIST_MAX_ATTEMPTS):
        try:
            async with platform_session_factory() as p_sess:
                try:
                    tenant = await _lock_tenant_for_update_or_none(p_sess, payload.tenant_id)
                    if (
                        tenant is None
                        or tenant.lifecycle_status is not TenantLifecycleStatus.PROVISIONING
                        or tenant.provisioning_attempt_id != payload.attempt_id
                    ):
                        await p_sess.rollback()
                        return _FailurePersistOutcome.SKIPPED_STALE_OR_SUCCEEDED

                    steps = list(
                        (
                            await p_sess.execute(
                                select(TenantProvisioningStep)
                                .where(TenantProvisioningStep.tenant_id == tenant.id)
                                .order_by(TenantProvisioningStep.step_number.asc())
                                .with_for_update(key_share=True)
                                .execution_options(populate_existing=True)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    step_by_number = {s.step_number: s for s in steps}
                    current_step = step_by_number.get(step_number)
                    if current_step is None:
                        raise RuntimeError(f"租户 {tenant.id} 缺少第 {step_number} 步开通记录")

                    if not _is_step_already_succeeded(tenant, current_step):
                        target_step = current_step
                        effective_error = safe_error
                    elif fallback_to_next_unfinished:
                        next_step = next((s for s in steps if not _is_step_already_succeeded(tenant, s)), None)
                        if next_step is None:
                            await p_sess.rollback()
                            return _FailurePersistOutcome.SKIPPED_STALE_OR_SUCCEEDED
                        target_step = next_step
                        suffix = fallback_error_suffix or "开通任务被中断，请续跑"
                        effective_error = f"执行步骤「{PROVISIONING_STEP_TITLES[target_step.step_key]}」前{suffix}"
                    else:
                        await p_sess.rollback()
                        return _FailurePersistOutcome.SKIPPED_STALE_OR_SUCCEEDED

                    failed_at = read_clock(clock)
                    target_step.status = ProvisioningStepStatus.FAILED
                    target_step.finished_at = failed_at
                    target_step.error_message = effective_error
                    tenant.lifecycle_status = TenantLifecycleStatus.FAILED
                    tenant.updated_at = failed_at
                    await p_sess.flush()
                    await record_platform_audit(
                        p_sess,
                        actor_type=AuditActorType.SYSTEM,
                        actor_description=_PROVISIONING_ACTOR_DESCRIPTION,
                        action=AuditAction.TENANT_PROVISIONING_STEP_FAILED,
                        target_type="tenant",
                        target_id=tenant.id,
                        outcome=AuditOutcome.ALLOWED,
                        detail={
                            "tenant_code": tenant.code,
                            "initiated_by_account_id": str(payload.initiated_by_account_id),
                            "attempt_id": str(payload.attempt_id),
                            "step": target_step.step_number,
                            "step_key": target_step.step_key.value,
                            "attempts": target_step.attempts,
                            "error_message": effective_error,
                        },
                    )
                    await mark_failed(
                        p_sess,
                        tenant_id=tenant.id,
                        business_op_id=payload.attempt_id,
                        error_message=effective_error,
                        retryable=True,
                        stage_label=PROVISIONING_STEP_TITLES[target_step.step_key],
                    )
                    await p_sess.commit()
                    return _FailurePersistOutcome.PERSISTED
                except BaseException:
                    await p_sess.rollback()
                    raise
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "租户开通步骤失败态写回遇到临时异常，准备重试",
                extra={
                    "tenant_id": str(payload.tenant_id),
                    "attempt_id": str(payload.attempt_id),
                    "step": step_number,
                    "step_key": step_key.value,
                    "persist_attempt": attempt_idx + 1,
                    "error_type": type(exc).__name__,
                },
            )
            if attempt_idx + 1 < _FAILURE_PERSIST_MAX_ATTEMPTS:
                delay = _FAILURE_PERSIST_RETRY_DELAYS[min(attempt_idx, len(_FAILURE_PERSIST_RETRY_DELAYS) - 1)]
                await asyncio.sleep(delay)

    logger.error(
        "租户开通步骤失败态写回多次重试后仍未成功",
        extra={
            "tenant_id": str(payload.tenant_id),
            "attempt_id": str(payload.attempt_id),
            "step": step_number,
            "step_key": step_key.value,
            "error_type": type(last_exc).__name__ if last_exc is not None else "Unknown",
        },
    )
    return _FailurePersistOutcome.TRANSIENT_PERSIST_FAILED


# 不注册为 AI 工具：租户 6 步后台开通编排仅由平台队列任务调用，严禁开放给 AI 智能体。
async def execute_tenant_provisioning(
    *,
    payload: TenantProvisionPayload,
    platform_session_factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool | None = None,
    alembic_config: Config | None = None,
    migration_database_url: str | URL | None = None,
    clock: UtcClock = utc_now,
) -> bool:
    """执行 6 步可续跑租户开通编排：覆盖全生命周期异常与 CancelledError 收口，绝不使租户卡死在 provisioning。"""
    platform_engine = _resolve_platform_engine_from_factory(platform_session_factory)
    platform_url = platform_engine.url

    for step_number, step_key, _title in PROVISIONING_STEPS:
        step_title = PROVISIONING_STEP_TITLES[step_key]
        cancel_error_msg = f"执行步骤「{step_title}」被中断（CancelledError）：后台任务已取消，可重新发起续跑"
        cancel_already_handled = False
        persist_error_handled = False
        try:
            async with _hold_provisioning_advisory_lock(platform_url, payload.tenant_id):
                # 1) 每步开始前核对租户存在、生命周期为 provisioning、批次编号一致；已成功步骤直接跳过且 attempts 不变
                async with platform_session_factory() as p_sess:
                    try:
                        tenant = await _lock_tenant_for_update_or_none(p_sess, payload.tenant_id)
                        if (
                            tenant is None
                            or tenant.lifecycle_status is not TenantLifecycleStatus.PROVISIONING
                            or tenant.provisioning_attempt_id != payload.attempt_id
                        ):
                            await p_sess.rollback()
                            logger.info(
                                "租户开通守卫未命中（已放弃或批次已变更），安静结束任务",
                                extra={
                                    "tenant_id": str(payload.tenant_id),
                                    "attempt_id": str(payload.attempt_id),
                                    "step": step_number,
                                    "step_key": step_key.value,
                                },
                            )
                            return False

                        step_row = await _lock_step_row_or_fail(p_sess, tenant_id=tenant.id, step_number=step_number)
                        if _is_step_already_succeeded(tenant, step_row):
                            await p_sess.rollback()
                            continue

                        step_row.status = ProvisioningStepStatus.RUNNING
                        step_row.attempts += 1
                        step_row.started_at = read_clock(clock)
                        step_row.finished_at = None
                        step_row.error_message = None
                        tenant_code = tenant.code
                        database_name = tenant.database_name
                        await p_sess.commit()
                    except BaseException:
                        await p_sess.rollback()
                        raise

                # 2) 执行步骤体与成功态落盘；统一捕获 Exception 与 CancelledError 并可靠收口为 failed
                try:
                    if step_key is ProvisioningStepKey.CREATE_DATABASE:
                        await _run_step_create_database(
                            platform_engine=platform_engine,
                            tenant_id=payload.tenant_id,
                            tenant_code=tenant_code,
                            database_name=database_name,
                            migration_database_url=migration_database_url,
                        )
                        if not await _commit_step_succeeded(
                            platform_session_factory,
                            payload=payload,
                            step_number=step_number,
                            clock=clock,
                        ):
                            return False
                    elif step_key is ProvisioningStepKey.MIGRATE_DATABASE:
                        await _run_step_migrate_database(
                            platform_engine=platform_engine,
                            tenant_id=payload.tenant_id,
                            alembic_config=alembic_config,
                            engine_pool=engine_pool,
                            migration_database_url=migration_database_url,
                        )
                        if not await _commit_step_succeeded(
                            platform_session_factory,
                            payload=payload,
                            step_number=step_number,
                            clock=clock,
                        ):
                            return False
                    elif step_key is ProvisioningStepKey.INITIALIZE_TENANT:
                        await _run_step_initialize_tenant(
                            platform_session_factory=platform_session_factory,
                            tenant_id=payload.tenant_id,
                            tenant_code=tenant_code,
                            engine_pool=engine_pool,
                            clock=clock,
                        )
                        if not await _commit_step_succeeded(
                            platform_session_factory,
                            payload=payload,
                            step_number=step_number,
                            clock=clock,
                        ):
                            return False
                    elif step_key is ProvisioningStepKey.INITIAL_ADMIN_ACCOUNT:
                        if not await _run_step_initial_admin_account(
                            platform_session_factory=platform_session_factory,
                            payload=payload,
                            clock=clock,
                        ):
                            return False
                    elif step_key is ProvisioningStepKey.MEMBERSHIP:
                        if not await _run_step_membership(
                            platform_session_factory=platform_session_factory,
                            payload=payload,
                            engine_pool=engine_pool,
                            clock=clock,
                        ):
                            return False
                        if not await _commit_step_succeeded(
                            platform_session_factory,
                            payload=payload,
                            step_number=step_number,
                            clock=clock,
                        ):
                            return False
                    elif step_key is ProvisioningStepKey.MARK_READY:
                        if not await _run_step_mark_ready(
                            platform_session_factory=platform_session_factory,
                            payload=payload,
                            clock=clock,
                        ):
                            return False
                    else:
                        raise RuntimeError(f"未知的租户开通步骤键：{step_key!r}")
                except asyncio.CancelledError:
                    logger.warning(
                        "租户开通步骤在执行期间收到取消信号，正在收口失败态并释放咨询锁",
                        extra={
                            "tenant_id": str(payload.tenant_id),
                            "attempt_id": str(payload.attempt_id),
                            "step": step_number,
                            "step_key": step_key.value,
                        },
                    )
                    nested_cancels: list[asyncio.CancelledError] = []
                    await _await_uninterruptible(
                        _persist_provisioning_step_failure(
                            platform_session_factory,
                            payload=payload,
                            step_number=step_number,
                            step_key=step_key,
                            safe_error=cancel_error_msg,
                            clock=clock,
                            fallback_to_next_unfinished=True,
                            fallback_error_suffix="开通任务被中断（CancelledError），请续跑",
                        ),
                        cancel_sink=nested_cancels,
                    )
                    cancel_already_handled = True
                    raise
                except Exception as exc:
                    safe_error = _format_safe_provisioning_error(exc, step_key=step_key)
                    logger.error(
                        "租户开通步骤执行失败",
                        extra={
                            "tenant_id": str(payload.tenant_id),
                            "attempt_id": str(payload.attempt_id),
                            "step": step_number,
                            "step_key": step_key.value,
                            "error_type": type(exc).__name__,
                        },
                    )
                    deferred_cancels: list[asyncio.CancelledError] = []
                    persist_outcome = await _await_uninterruptible(
                        _persist_provisioning_step_failure(
                            platform_session_factory,
                            payload=payload,
                            step_number=step_number,
                            step_key=step_key,
                            safe_error=safe_error,
                            clock=clock,
                        ),
                        cancel_sink=deferred_cancels,
                    )
                    cancel_already_handled = True
                    if deferred_cancels:
                        raise deferred_cancels[0] from exc
                    if persist_outcome is _FailurePersistOutcome.TRANSIENT_PERSIST_FAILED:
                        persist_error_handled = True
                        raise RuntimeError(
                            f"租户 {payload.tenant_id} 第 {step_number} 步失败态写回耗尽重试，平台库暂时不可写"
                        ) from exc
                    return False
        except asyncio.CancelledError:
            # 覆盖锁获取、Phase A 写库与步骤成功提交后的解锁期延迟取消（已成功步自动落到下一个未成功步）
            if not cancel_already_handled:
                outer_nested_cancels: list[asyncio.CancelledError] = []
                await _await_uninterruptible(
                    _persist_provisioning_step_failure(
                        platform_session_factory,
                        payload=payload,
                        step_number=step_number,
                        step_key=step_key,
                        safe_error=cancel_error_msg,
                        clock=clock,
                        fallback_to_next_unfinished=True,
                        fallback_error_suffix="开通任务被中断（CancelledError），请续跑",
                    ),
                    cancel_sink=outer_nested_cancels,
                )
            raise
        except Exception as exc:
            if persist_error_handled:
                raise
            safe_error = _format_safe_provisioning_error(exc, step_key=step_key)
            logger.error(
                "租户开通步骤准备阶段发生异常",
                extra={
                    "tenant_id": str(payload.tenant_id),
                    "attempt_id": str(payload.attempt_id),
                    "step": step_number,
                    "step_key": step_key.value,
                    "error_type": type(exc).__name__,
                },
            )
            outer_cancels: list[asyncio.CancelledError] = []
            persist_outcome = await _await_uninterruptible(
                _persist_provisioning_step_failure(
                    platform_session_factory,
                    payload=payload,
                    step_number=step_number,
                    step_key=step_key,
                    safe_error=safe_error,
                    clock=clock,
                    fallback_to_next_unfinished=True,
                    fallback_error_suffix="开通任务步骤切换异常，请续跑",
                ),
                cancel_sink=outer_cancels,
            )
            if outer_cancels:
                raise outer_cancels[0] from exc
            if persist_outcome is _FailurePersistOutcome.TRANSIENT_PERSIST_FAILED:
                raise RuntimeError(
                    f"租户 {payload.tenant_id} 第 {step_number} 步失败态写回耗尽重试，平台库暂时不可写"
                ) from exc
            return False

    return True


# 不注册为 AI 工具：续跑失败的租户开通属于平台高敏基础设施写操作，按签定表禁止开放给 AI。
async def retry_tenant_provisioning(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    tenant_id: UUID,
    clock: UtcClock = utc_now,
) -> TenantProvisioningResponse:
    """续跑失败的租户开通任务（202）：仅 failed 且未持开通锁时允许；新批次、保留成功步、重置未完成步并投递。"""
    try:
        # 全局锁序：Account → Admin → ServerSession(FOR SHARE) → 复核操作人 → Tenant → Steps → 非阻塞开通锁
        now, _ = await lock_and_verify_platform_actor(
            session,
            auth_session,
            required_permission=PLATFORM_TENANT_RETRY_PROVISIONING,
            clock=clock,
        )
        tenant = await _lock_tenant_for_update_or_none(session, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, "租户不存在")

        steps = list(
            (
                await session.execute(
                    select(TenantProvisioningStep)
                    .where(TenantProvisioningStep.tenant_id == tenant.id)
                    .order_by(TenantProvisioningStep.step_number.asc())
                    .with_for_update(key_share=True)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )

        expected_head = get_tenant_schema_head()
        current_display_status = _compute_display_status(tenant, expected_head=expected_head, now=now)
        if tenant.lifecycle_status not in {TenantLifecycleStatus.FAILED, TenantLifecycleStatus.PROVISIONING}:
            raise AppError(
                ErrorCode.TENANT_STATE_CONFLICT,
                "仅开通失败状态的租户允许续跑",
                detail={"status": current_display_status.value},
            )

        platform_url = _resolve_platform_url_from_session(session)
        async with _try_provisioning_advisory_lock(platform_url, tenant.id) as lock_lease:
            if not lock_lease.acquired:
                raise AppError(
                    ErrorCode.TENANT_STATE_CONFLICT,
                    "租户开通状态正在变更中，当前不允许续跑",
                    detail={"status": current_display_status.value},
                )

            if tenant.lifecycle_status is TenantLifecycleStatus.PROVISIONING:
                # 受控恢复：仅当当前批次存在对应队列作业且已达终态（非 todo/doing/无作业的放弃围栏）时允许续跑
                job_state = await get_platform_task_job_state(
                    session,
                    tenant_id=tenant.id,
                    business_op_id=tenant.provisioning_attempt_id,
                    task_name=TENANT_PROVISION_TASK_NAME,
                )
                if job_state not in _TERMINAL_RECOVERY_JOB_STATES:
                    raise AppError(
                        ErrorCode.TENANT_STATE_CONFLICT,
                        "仅开通失败状态的租户允许续跑",
                        detail={"status": current_display_status.value},
                    )

            # 校验 6 条标准步骤完整性并找出首个未成功步骤作为续跑起点
            _to_provisioning_step_items(steps)
            retried_from_step: int | None = None
            for step in steps:
                if _is_step_already_succeeded(tenant, step):
                    continue
                if retried_from_step is None:
                    retried_from_step = step.step_number
                step.status = ProvisioningStepStatus.PENDING
                step.started_at = None
                step.finished_at = None
                step.error_message = None

            if retried_from_step is None:
                if tenant.lifecycle_status is TenantLifecycleStatus.PROVISIONING:
                    raise AppError(
                        ErrorCode.TENANT_STATE_CONFLICT,
                        "租户开通步骤已全部完成，不允许续跑",
                        detail={"status": current_display_status.value},
                    )
                raise RuntimeError(f"租户 {tenant.id} 状态为开通失败但全部 6 步均为成功，无法确定续跑起点")

            was_crash_recovery = tenant.lifecycle_status is TenantLifecycleStatus.PROVISIONING
            previous_attempt_id = tenant.provisioning_attempt_id
            new_attempt_id = uuid4()
            tenant.provisioning_attempt_id = new_attempt_id
            tenant.lifecycle_status = TenantLifecycleStatus.PROVISIONING
            tenant.updated_at = now
            await session.flush()

            task_payload = TenantProvisionPayload(
                tenant_id=tenant.id,
                attempt_id=new_attempt_id,
                initiated_by_account_id=auth_session.account_id,
            )
            if was_crash_recovery:
                await mark_failed(
                    session,
                    tenant_id=tenant.id,
                    business_op_id=previous_attempt_id,
                    error_message="开通任务意外中断，已发起续跑",
                    retryable=True,
                )
            dispatch_result = await manual_retry_platform_task(
                session,
                TENANT_PROVISION_TASK_NAME,
                task_payload,
                tenant_id=tenant.id,
                business_op_id=previous_attempt_id,
                new_business_op_id=new_attempt_id,
                lock=tenant_provision_lock(tenant.id),
            )
            if dispatch_result.status is not DispatchStatus.ENQUEUED:
                raise RuntimeError(f"租户 {tenant.id} 续跑投递开通任务意外命中去重：{dispatch_result.status.value}")

            await record_platform_audit(
                session,
                actor_type=AuditActorType.ACCOUNT,
                actor_account_id=auth_session.account_id,
                action=AuditAction.TENANT_PROVISIONING_RETRIED,
                target_type="tenant",
                target_id=tenant.id,
                outcome=AuditOutcome.ALLOWED,
                detail={
                    "tenant_code": tenant.code,
                    "attempt_id": str(new_attempt_id),
                    "previous_attempt_id": str(previous_attempt_id),
                    "retried_from_step": retried_from_step,
                },
            )
            await session.commit()
    except BaseException:
        await session.rollback()
        raise

    return TenantProvisioningResponse(
        task_id=new_attempt_id,
        status=_compute_display_status(tenant, expected_head=expected_head, now=now),
        steps=_to_provisioning_step_items(steps),
    )


async def _verify_abandon_lock_and_fence(
    session: AsyncSession,
    *,
    lock_lease: _ProvisioningAdvisoryLockLease,
    tenant_id: UUID,
    fence_attempt_id: UUID,
) -> None:
    """物理删库前在同一咨询锁连接上核验锁仍由本会话持有，且平台行仍处于本次放弃围栏态。"""
    if not await lock_lease.is_still_held():
        raise AppError(
            ErrorCode.TENANT_STATE_CONFLICT,
            "租户开通咨询锁已断开或失效，已中止放弃开通操作",
            detail={"tenant_id": str(tenant_id)},
        )

    try:
        current_tenant = await session.get(Tenant, tenant_id, populate_existing=True)
        fence_valid = (
            current_tenant is not None
            and current_tenant.lifecycle_status is TenantLifecycleStatus.PROVISIONING
            and current_tenant.provisioning_attempt_id == fence_attempt_id
        )
    finally:
        await session.rollback()

    if not fence_valid or not await lock_lease.is_still_held():
        raise AppError(
            ErrorCode.TENANT_STATE_CONFLICT,
            "租户放弃开通围栏已失效或状态已变更，已中止物理删库",
            detail={"tenant_id": str(tenant_id)},
        )


async def _finalize_abandon_platform_cleanup(
    session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    tenant_id: UUID,
    tenant_code: str,
    database_name: str,
    database_dropped: bool,
    original_attempt_id: UUID,
    original_lifecycle: TenantLifecycleStatus,
    fence_attempt_id: UUID,
    lock_lease: _ProvisioningAdvisoryLockLease,
) -> None:
    """放弃开通第 3 阶段：核对锁与围栏批次一致后删除租户成员关系、步骤与登记（保留平台账号）并提交审计。"""
    if not await lock_lease.is_still_held():
        raise AppError(
            ErrorCode.TENANT_STATE_CONFLICT,
            "租户开通咨询锁已断开或失效，已中止平台登记清理",
            detail={"tenant_id": str(tenant_id)},
        )
    tenant = await _lock_tenant_for_update_or_none(session, tenant_id)
    if (
        tenant is None
        or tenant.lifecycle_status is not TenantLifecycleStatus.PROVISIONING
        or tenant.provisioning_attempt_id != fence_attempt_id
    ):
        await session.rollback()
        raise AppError(
            ErrorCode.TENANT_STATE_CONFLICT,
            "租户放弃开通围栏已失效或状态已变更，已中止平台登记清理",
            detail={"tenant_id": str(tenant_id)},
        )
    await session.execute(delete(TenantMembership).where(TenantMembership.tenant_id == tenant_id))
    await session.execute(delete(TenantProvisioningStep).where(TenantProvisioningStep.tenant_id == tenant_id))
    await session.delete(tenant)
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=auth_session.account_id,
        action=AuditAction.TENANT_PROVISIONING_ABANDONED,
        target_type="tenant",
        target_id=tenant_id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "tenant_code": tenant_code,
            "database_dropped": database_dropped,
            "database_name": database_name,
            "attempt_id": str(original_attempt_id),
            "previous_lifecycle_status": original_lifecycle.value,
        },
    )
    await session.commit()


# 不注册为 AI 工具：放弃租户开通涉及物理删库与清理平台登记，属于平台高敏基础设施写操作，按签定表禁止开放给 AI。
async def abandon_tenant_provisioning(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    tenant_id: UUID,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> None:
    """放弃未完成的租户开通（204）：先持锁提交不可续跑的围栏批次并重置步骤，核锁删库，再核围栏清理平台登记。"""
    try:
        # 全局锁序：Account → Admin → ServerSession(FOR SHARE) → 复核操作人 → Tenant → Steps → 非阻塞开通锁
        now, _ = await lock_and_verify_platform_actor(
            session,
            auth_session,
            required_permission=PLATFORM_TENANT_ABANDON,
            clock=clock,
        )
        tenant = await _lock_tenant_for_update_or_none(session, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, "租户不存在")

        steps = list(
            (
                await session.execute(
                    select(TenantProvisioningStep)
                    .where(TenantProvisioningStep.tenant_id == tenant.id)
                    .order_by(TenantProvisioningStep.step_number.asc())
                    .with_for_update(key_share=True)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )

        expected_head = get_tenant_schema_head()
        current_display_status = _compute_display_status(tenant, expected_head=expected_head, now=now)
        if tenant.lifecycle_status not in {TenantLifecycleStatus.PROVISIONING, TenantLifecycleStatus.FAILED}:
            raise AppError(
                ErrorCode.TENANT_STATE_CONFLICT,
                "仅开通中或开通失败状态的租户允许放弃开通",
                detail={"status": current_display_status.value},
            )

        platform_url = _resolve_platform_url_from_session(session)
        async with _try_provisioning_advisory_lock(platform_url, tenant.id) as lock_lease:
            if not lock_lease.acquired:
                raise AppError(
                    ErrorCode.TENANT_STATE_CONFLICT,
                    "租户开通步骤正在执行中，当前不允许放弃开通",
                    detail={"status": current_display_status.value},
                )

            tenant_code = tenant.code
            database_name = tenant.database_name
            original_attempt_id = tenant.provisioning_attempt_id
            original_lifecycle = tenant.lifecycle_status
            fence_attempt_id = uuid4()

            # 阶段 1（删库前围栏提交）：换发未入队围栏批次号并置 provisioning，既挡旧 worker 也挡并发 retry
            tenant.provisioning_attempt_id = fence_attempt_id
            tenant.lifecycle_status = TenantLifecycleStatus.PROVISIONING
            tenant.updated_at = now
            for step in steps:
                step.status = ProvisioningStepStatus.PENDING
                step.started_at = None
                step.finished_at = None
                step.error_message = None
            await session.commit()

            # 阶段 2（核验原锁连接与围栏仍有效）：若已丢锁或围栏失效则立即报错中止，绝不执行物理删库
            await _verify_abandon_lock_and_fence(
                session,
                lock_lease=lock_lease,
                tenant_id=tenant_id,
                fence_attempt_id=fence_attempt_id,
            )
            drop_result = await drop_tenant_database(
                None,
                tenant_id=tenant_id,
                tenant_code=tenant_code,
                database_name=database_name,
                engine_pool=engine_pool,
                platform_url=platform_url,
            )
            logger.info(
                "放弃租户开通物理删库阶段完成",
                extra={
                    "tenant_id": str(tenant_id),
                    "tenant_code": tenant_code,
                    "database_name": database_name,
                    "database_dropped": drop_result.deleted,
                    "outcome": drop_result.outcome.value,
                },
            )

            # 阶段 3（核验锁与围栏一致）：清理平台成员关系/步骤/登记（保留新建平台账号）并提交审计
            await _finalize_abandon_platform_cleanup(
                session,
                auth_session=auth_session,
                tenant_id=tenant_id,
                tenant_code=tenant_code,
                database_name=database_name,
                database_dropped=drop_result.deleted,
                original_attempt_id=original_attempt_id,
                original_lifecycle=original_lifecycle,
                fence_attempt_id=fence_attempt_id,
                lock_lease=lock_lease,
            )
    except BaseException:
        await session.rollback()
        raise


# 不注册为 AI 工具：供 users 模块跨库预筛本租户成员平台账号编号的内部只读服务函数。
async def list_member_account_ids(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    status: TenantMembershipStatus | None = None,
    keyword: str | None = None,
) -> frozenset[UUID]:
    """按租户编号（可选叠加成员状态与用户名/邮箱关键字）查询本租户成员的平台账号编号集合。"""
    stmt = select(TenantMembership.account_id).where(TenantMembership.tenant_id == tenant_id)
    if status is not None:
        stmt = stmt.where(TenantMembership.status == status)
    if keyword is not None:
        clean_keyword = keyword.strip()
        if clean_keyword:
            pattern = f"%{_escape_like_pattern(clean_keyword.lower())}%"
            stmt = stmt.join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id).where(
                or_(
                    func.lower(PlatformAccount.username).like(pattern, escape="\\"),
                    func.lower(PlatformAccount.email).like(pattern, escape="\\"),
                )
            )
    rows = (await platform_session.execute(stmt)).scalars().all()
    return frozenset(rows)


# 不注册为 AI 工具：供 users 模块批量补齐成员平台账号信息与成员状态的内部只读服务函数。
async def load_member_accounts(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    account_ids: Collection[UUID],
) -> dict[UUID, MemberAccountView]:
    """按本租户与给定平台账号编号集合批量读取账号用户名、邮箱、最后登录时间及租户成员状态。"""
    target_ids = frozenset(account_ids)
    if not target_ids:
        return {}
    rows = (
        await platform_session.execute(
            select(
                TenantMembership.account_id,
                TenantMembership.status,
                PlatformAccount.username,
                PlatformAccount.email,
                PlatformAccount.last_login_at,
            )
            .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.account_id.in_(target_ids),
            )
        )
    ).all()
    return {
        row[0]: MemberAccountView(
            username=row[2],
            email=row[3],
            last_login_at=_as_utc_or_none(row[4]),
            membership_status=row[1],
        )
        for row in rows
    }


# 不注册为 AI 工具：供 users 模块在 K_tenant 互斥下统计本租户正常成员数量的内部服务函数。
async def count_active_memberships(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
) -> int:
    """统计指定租户当前状态为 active（正常）的成员关系数量。"""
    count = (
        await platform_session.execute(
            select(func.count())
            .select_from(TenantMembership)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.status == TenantMembershipStatus.ACTIVE,
            )
        )
    ).scalar_one()
    return int(count)


# 不注册为 AI 工具：供 users 模块在 K_tenant 互斥下以 FOR NO KEY UPDATE 锁定目标成员关系。
async def lock_membership(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    account_id: UUID,
) -> TenantMembership | None:
    """以 FOR NO KEY UPDATE 锁定指定租户与平台账号的成员关系记录（不存在时返回 None）。"""
    return (
        await platform_session.execute(
            select(TenantMembership)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.account_id == account_id,
            )
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


# 不注册为 AI 工具：供 users 模块在 K_tenant 互斥下建立租户成员关系的内部写原语（审计由调用方写入）。
async def create_membership(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    account_id: UUID,
    status: TenantMembershipStatus = TenantMembershipStatus.ACTIVE,
    now: datetime | None = None,
) -> TenantMembership:
    """在调用方平台库事务内插入一条租户成员关系记录并 flush（须先持有 K_tenant，不自行提交）。"""
    effective_now = _as_utc(now) if now is not None else datetime.now(UTC)
    membership = TenantMembership(
        account_id=account_id,
        tenant_id=tenant_id,
        status=status,
        created_at=effective_now,
        status_changed_at=effective_now,
    )
    platform_session.add(membership)
    await platform_session.flush()
    return membership


# 不注册为 AI 工具：供 users 模块在 K_tenant 互斥下变更租户成员状态的内部写原语（审计由调用方写入）。
async def set_membership_status(
    platform_session: AsyncSession,
    membership: TenantMembership,
    *,
    status: TenantMembershipStatus,
    now: datetime | None = None,
) -> TenantMembership:
    """在调用方平台库事务内更新已锁定的租户成员关系状态与变更时间并 flush（须先持有 K_tenant）。"""
    effective_now = _as_utc(now) if now is not None else datetime.now(UTC)
    membership.status = status
    membership.status_changed_at = effective_now
    await platform_session.flush()
    return membership


# 不注册为 AI 工具：供 users 模块跨库补偿时在 K_tenant 互斥下删除本次新建孤儿成员关系的内部写原语。
async def delete_membership(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    account_id: UUID,
) -> bool:
    """在调用方平台库事务内删除指定租户成员关系记录并 flush（须先持有 K_tenant）。"""
    existing = (
        await platform_session.execute(
            select(TenantMembership).where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.account_id == account_id,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        return False
    await platform_session.delete(existing)
    await platform_session.flush()
    return True


_PENDING_TENANT_STORAGE_CLEANUPS_KEY: Final[str] = "_pending_deleted_tenant_storage_cleanups"


@dataclass(frozen=True)
class _ScheduledTenantStorageCleanup:
    tenant_id: UUID
    storage_root: Path
    tx_chain: tuple[object, ...]


async def _purge_deleted_tenant_dirs_best_effort_async(*, storage_root: Path, tenant_id: UUID) -> None:
    try:
        await asyncio.to_thread(
            files_service.purge_deleted_tenant_storage_dirs,
            storage_root,
            tenant_id=tenant_id,
        )
    except AppError, OSError:
        logger.error(
            "租户删库提交后清理物理文件目录失败，将由平台孤儿目录留存任务兜底处理",
            extra={"tenant_id": str(tenant_id)},
        )


def _purge_deleted_tenant_dirs_from_sync_hook(*, storage_root: Path, tenant_id: UUID) -> None:
    if in_greenlet():
        await_only(_purge_deleted_tenant_dirs_best_effort_async(storage_root=storage_root, tenant_id=tenant_id))
        return
    try:
        files_service.purge_deleted_tenant_storage_dirs(storage_root, tenant_id=tenant_id)
    except AppError, OSError:
        logger.error(
            "租户删库提交后清理物理文件目录失败，将由平台孤儿目录留存任务兜底处理",
            extra={"tenant_id": str(tenant_id)},
        )


@event.listens_for(SyncSession, "after_commit")
def _flush_scheduled_tenant_storage_cleanups(sess: SyncSession) -> None:
    if sess.in_nested_transaction():
        return
    scheduled: list[_ScheduledTenantStorageCleanup] | None = sess.info.pop(
        _PENDING_TENANT_STORAGE_CLEANUPS_KEY,
        None,
    )
    if not scheduled:
        return
    seen: set[tuple[Path, UUID]] = set()
    for item in scheduled:
        dedupe_key = (item.storage_root, item.tenant_id)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        _purge_deleted_tenant_dirs_from_sync_hook(
            storage_root=item.storage_root,
            tenant_id=item.tenant_id,
        )


@event.listens_for(SyncSession, "after_soft_rollback")
def _discard_rolled_back_tenant_storage_cleanups(
    sess: SyncSession,
    previous_transaction: object,
) -> None:
    if not sess.in_transaction():
        sess.info.pop(_PENDING_TENANT_STORAGE_CLEANUPS_KEY, None)
        return
    scheduled: list[_ScheduledTenantStorageCleanup] | None = sess.info.get(
        _PENDING_TENANT_STORAGE_CLEANUPS_KEY,
    )
    if not scheduled:
        return
    remaining = [item for item in scheduled if previous_transaction not in item.tx_chain]
    if remaining:
        sess.info[_PENDING_TENANT_STORAGE_CLEANUPS_KEY] = remaining
    else:
        sess.info.pop(_PENDING_TENANT_STORAGE_CLEANUPS_KEY, None)


async def _schedule_tenant_storage_cleanup_after_commit(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    storage_root: Path,
) -> None:
    """在平台库外层事务成功 commit 后经线程池清理已删库租户目录（回滚或仅释放 SAVEPOINT 不提前清理）。"""
    sync_sess: SyncSession = platform_session.sync_session
    current_tx: object | None = sync_sess.get_nested_transaction() or sync_sess.get_transaction()
    if current_tx is None:
        await _purge_deleted_tenant_dirs_best_effort_async(storage_root=storage_root, tenant_id=tenant_id)
        return

    chain: list[object] = []
    cursor: object | None = current_tx
    while cursor is not None:
        chain.append(cursor)
        cursor = getattr(cursor, "parent", None)

    queue: list[_ScheduledTenantStorageCleanup] = sync_sess.info.setdefault(
        _PENDING_TENANT_STORAGE_CLEANUPS_KEY,
        [],
    )
    queue.append(
        _ScheduledTenantStorageCleanup(
            tenant_id=tenant_id,
            storage_root=storage_root,
            tx_chain=tuple(chain),
        )
    )


# 不注册为 AI 工具：高危审批“删除已就绪租户”执行器，涉及物理删库与全量平台清理，严禁开放给 AI。
async def delete_tenant_execute(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    approval_id: UUID,
    actor_type: AuditActorType,
    actor_account_id: UUID | None,
    now: datetime,
    storage_root: Path,
    engine_pool: TenantEnginePool | None = None,
    actor_description: str | None = None,
    migration_database_url: str | URL | None = None,
) -> dict[str, object]:
    """删除已开通且停用租户的高危执行器（预检全部约束与库身份、解绑会话、物理删库或派发具权 Worker、记录审计）。"""
    async with platform_session.begin_nested():
        tenant = await _lock_tenant_for_update_or_none(platform_session, tenant_id)
        if tenant is None:
            raise AppError(ErrorCode.NOT_FOUND, "目标租户不存在或已被删除")

        if tenant.lifecycle_status is not TenantLifecycleStatus.DISABLED or tenant.ready_at is None:
            raise AppError(
                ErrorCode.TENANT_STATE_CONFLICT,
                "仅已完成开通且处于停用状态的租户允许执行删除",
                detail={"lifecycle_status": tenant.lifecycle_status.value},
            )

        tenant_code = tenant.code
        database_name = tenant.database_name
        platform_url = _resolve_platform_url_from_session(platform_session)

        # 1. 预检单租户恢复运行台账（tenants.id -> tenant_restore_runs ON DELETE RESTRICT）：
        #    进行中恢复或仍留有未清理保留旧库时拒绝删除；已完结历史台账提取摘要归入删除审计后随租户一并清理。
        restore_runs = list(
            (
                await platform_session.execute(
                    select(TenantRestoreRun)
                    .where(TenantRestoreRun.tenant_id == tenant_id)
                    .order_by(TenantRestoreRun.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for run in restore_runs:
            if run.status == TenantRestoreStatus.RUNNING.value:
                raise AppError(
                    ErrorCode.TENANT_STATE_CONFLICT,
                    "目标租户存在正在执行的单租户恢复任务，请待恢复完结后再执行删除",
                    detail={"restore_run_id": str(run.id), "restore_status": run.status},
                )
            if run.preserved_old_db_name:
                preserved_exists = (
                    await platform_session.execute(
                        text("SELECT 1 FROM pg_catalog.pg_database WHERE datname = :db_name"),
                        {"db_name": run.preserved_old_db_name},
                    )
                ).scalar_one_or_none()
                if preserved_exists is not None:
                    raise AppError(
                        ErrorCode.TENANT_STATE_CONFLICT,
                        "目标租户存在尚未清理的恢复前保留数据库，请先执行保留库清理命令后再删除租户",
                        detail={
                            "restore_run_id": str(run.id),
                            "preserved_old_db_name": run.preserved_old_db_name,
                        },
                    )

        # 2. 在触碰任何平台登记或投递异步 DDL 前，经 pg_catalog 预检目标物理数据库身份标记（防身份失配残留孤儿库）
        expected_marker = tenant_identity_marker(tenant_id)
        db_catalog_row = (
            await platform_session.execute(
                text(
                    "SELECT pg_catalog.shobj_description(d.oid, 'pg_database') "
                    "FROM pg_catalog.pg_database d WHERE d.datname = :db_name"
                ),
                {"db_name": database_name},
            )
        ).one_or_none()
        if db_catalog_row is not None and db_catalog_row[0] != expected_marker:
            raise AppError(
                ErrorCode.TENANT_STATE_CONFLICT,
                "目标租户数据库身份标记与平台登记不匹配，已拒绝删除租户",
                detail={"database_name": database_name, "outcome": DropTenantDatabaseOutcome.IDENTITY_MISMATCH.value},
            )

        # 3. 按 ServerSession.id ASC 锁定、撤销并解绑全部引用该租户的会话（含历史已撤销会话）：
        #    同步重置 session_type = PENDING_TENANT、current_tenant_id = None、support_grant_id = None，
        #    严格满足 server_sessions 表关于会话类型、当前租户与排障授权的两项检查约束。
        sess_rows = list(
            (
                await platform_session.execute(
                    select(ServerSession)
                    .where(ServerSession.current_tenant_id == tenant_id)
                    .order_by(ServerSession.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        active_sessions = [sess for sess in sess_rows if sess.status is SessionStatus.ACTIVE]
        if active_sessions:
            await revoke_loaded_sessions(
                platform_session,
                active_sessions,
                reason="tenant_deleted",
                revoked_at=now,
                notify_reason="tenant_unavailable",
            )
        revoked_session_count = len(active_sessions)
        for sess in sess_rows:
            sess.session_type = SessionType.PENDING_TENANT
            sess.current_tenant_id = None
            sess.support_grant_id = None
        await platform_session.flush()

        # 4. 在物理 DROP DATABASE 之前先行执行并 flush 全部平台登记删除，确保所有 RESTRICT / CHECK 约束 100% 通过预检
        archived_restore_run_ids = [str(run.id) for run in restore_runs]
        if restore_runs:
            await platform_session.execute(delete(TenantRestoreRun).where(TenantRestoreRun.tenant_id == tenant_id))
        mem_res = await platform_session.execute(
            delete(TenantMembership).where(TenantMembership.tenant_id == tenant_id)
        )
        deleted_membership_count = int(getattr(mem_res, "rowcount", 0) or 0)
        await platform_session.execute(
            delete(TenantProvisioningStep).where(TenantProvisioningStep.tenant_id == tenant_id)
        )
        await platform_session.execute(delete(SupportAccessGrant).where(SupportAccessGrant.tenant_id == tenant_id))
        await delete_tenant_task_dispatches(platform_session, tenant_id=tenant_id)
        await platform_session.delete(tenant)
        await platform_session.flush()

        # 5. 执行物理删库：若当前进程持有迁移账号连接串（CLI / Worker / 测试内嵌模式），立即同步核验身份并物理删库；
        #    若当前为无迁移凭据的生产 Web 容器，则在同一平台库事务内派发系统任务交由具权 Worker 核验库身份并执行 DDL。
        has_migration_creds = migration_database_url is not None or get_bound_migration_database_url() is not None
        database_dropped = False
        database_drop_mode = "immediate"
        if has_migration_creds:
            try:
                drop_res = await drop_tenant_database(
                    migration_database_url,
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    database_name=database_name,
                    engine_pool=engine_pool,
                    platform_url=platform_url,
                )
            except SafeTenancyError as exc:
                raise AppError(ErrorCode.INTERNAL_ERROR, str(exc)) from None
            if drop_res.outcome is DropTenantDatabaseOutcome.IDENTITY_MISMATCH:
                raise AppError(
                    ErrorCode.TENANT_STATE_CONFLICT,
                    "目标租户数据库身份标记与平台登记不匹配，已拒绝物理删库并回滚删除操作",
                    detail={"database_name": database_name, "outcome": drop_res.outcome.value},
                )
            database_dropped = drop_res.deleted
        else:
            database_drop_mode = "deferred_worker"
            await dispose_tenant_engine(tenant_id, engine_pool=engine_pool)
            await defer_platform_task(
                platform_session,
                TENANT_DROP_DATABASE_TASK_NAME,
                TenantDropDatabasePayload(
                    payload_version=1,
                    target_tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    database_name=database_name,
                    approval_id=approval_id,
                ),
                tenant_id=None,
                business_op_id=approval_id,
                lock=tenant_drop_database_lock(database_name),
                meta=TaskCenterMeta(
                    kind=TENANT_DROP_DATABASE_TASK_NAME,
                    title=f"删除租户数据库 {tenant_code}",
                    initiator_account_id=actor_account_id,
                    subject_type="tenant",
                    subject_id=str(tenant_id),
                    stage_label="等待后台核验库身份并清理物理数据库",
                ),
            )

        await record_platform_audit(
            platform_session,
            actor_type=actor_type,
            actor_account_id=actor_account_id,
            actor_description=actor_description,
            action=AuditAction.TENANT_DELETED,
            target_type="tenant",
            target_id=tenant_id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "tenant_id": str(tenant_id),
                "tenant_code": tenant_code,
                "database_name": database_name,
                "approval_id": str(approval_id),
                "revoked_session_count": revoked_session_count,
                "deleted_membership_count": deleted_membership_count,
                "archived_restore_run_count": len(archived_restore_run_ids),
                "archived_restore_run_ids": ",".join(archived_restore_run_ids) if archived_restore_run_ids else None,
                "database_drop_mode": database_drop_mode,
                "database_dropped": database_dropped,
            },
        )
        result_payload: dict[str, object] = {
            "tenant_id": str(tenant_id),
            "tenant_code": tenant_code,
            "revoked_session_count": revoked_session_count,
            "deleted_membership_count": deleted_membership_count,
            "archived_restore_run_count": len(archived_restore_run_ids),
            "database_drop_mode": database_drop_mode,
        }

    if database_drop_mode == "immediate":
        await _schedule_tenant_storage_cleanup_after_commit(
            platform_session,
            tenant_id=tenant_id,
            storage_root=storage_root,
        )
    return result_payload


# 不注册为 AI 工具：供平台队列 Worker 执行已删租户物理数据库清理的系统编排函数，严禁开放给 AI。
async def execute_tenant_database_drop(
    *,
    payload: TenantDropDatabasePayload,
    platform_session_factory: async_sessionmaker[AsyncSession],
    storage_root: Path,
    engine_pool: TenantEnginePool | None = None,
    migration_database_url: str | URL | None = None,
) -> DropTenantDatabaseOutcome:
    """由具备迁移账号凭据的 Worker 核验库身份注释并删除已下线租户的物理数据库与磁盘文件目录。"""
    async with platform_session_factory() as p_sess:
        platform_url = _resolve_platform_url_from_session(p_sess)

    drop_res = await drop_tenant_database(
        migration_database_url,
        tenant_id=payload.target_tenant_id,
        tenant_code=payload.tenant_code,
        database_name=payload.database_name,
        engine_pool=engine_pool,
        platform_url=platform_url,
    )
    if drop_res.outcome is DropTenantDatabaseOutcome.IDENTITY_MISMATCH:
        async with platform_session_factory() as tc_sess, tc_sess.begin():
            await mark_failed(
                tc_sess,
                tenant_id=None,
                business_op_id=payload.approval_id,
                error_message="目标数据库身份标记与已删租户编号不匹配，已拒绝物理删库",
                retryable=False,
            )
        return drop_res.outcome

    try:
        await asyncio.to_thread(
            files_service.purge_deleted_tenant_storage_dirs,
            storage_root,
            tenant_id=payload.target_tenant_id,
        )
    except AppError, OSError:
        logger.error(
            "Worker 删除租户数据库后清理物理文件目录失败，将由平台孤儿目录留存任务兜底处理",
            extra={"tenant_id": str(payload.target_tenant_id)},
        )

    async with platform_session_factory() as tc_sess, tc_sess.begin():
        await mark_succeeded(
            tc_sess,
            tenant_id=None,
            business_op_id=payload.approval_id,
            stage_label="已核验身份并清理物理租户数据库",
        )
    return drop_res.outcome


__all__ = [
    "MemberAccountView",
    "abandon_tenant_provisioning",
    "count_active_memberships",
    "create_membership",
    "create_tenant",
    "create_tenant_by_platform_admin",
    "delete_membership",
    "delete_tenant_execute",
    "disable_tenant",
    "enable_tenant",
    "execute_tenant_database_drop",
    "execute_tenant_provisioning",
    "get_tenant",
    "get_tenant_provisioning",
    "list_member_account_ids",
    "list_tenant_admin_candidates",
    "list_tenants",
    "load_member_accounts",
    "lock_membership",
    "retry_tenant_provisioning",
    "set_membership_status",
    "tenant_provisioning_lock_key",
    "update_tenant_expiry",
    "update_tenant_plan",
]
