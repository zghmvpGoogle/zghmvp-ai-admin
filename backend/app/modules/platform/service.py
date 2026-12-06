"""平台管理员领域服务：创建、列表、重置密码、强制下线与启用/禁用平台管理员。

不注册为 AI 工具：本模块全部服务函数涉及平台最高权限账号管理、一次性初始/临时密码生成、
强制下线、权限身份启停与全量会话撤销，属于账号与平台管理员安全操作，按签定表禁止开放给 AI 智能体调用。
"""

import re
from collections.abc import Collection
from datetime import datetime
from typing import Final
from uuid import UUID

from psycopg import errors as psycopg_errors
from pydantic import JsonValue, SecretStr
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.guard import (
    AuthenticatedSession,
    UtcClock,
    read_clock,
    utc_now,
    verify_locked_platform_actor,
)
from app.auth.permissions import (
    PLATFORM_ACCOUNT_BAN,
    PLATFORM_ADMIN_FORCE_LOGOUT,
    PLATFORM_ADMIN_RESET_PASSWORD,
    PLATFORM_ADMIN_UPDATE_STATUS,
    is_available_platform_admin,
)
from app.auth.sessions import CLI_PASSWORD_RESET_REASON, revoke_account_sessions
from app.core.config_registry import PAGE_SIZE_MAX_KEY
from app.core.config_store import get_config_value
from app.core.errors import AppError, ErrorCode
from app.core.security import (
    PASSWORD_FORBID_SAME_AS_CURRENT,
    generate_temporary_password,
    hash_password_async,
    verify_password_async,
)
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.approvals import ApprovalAction, ApprovalStatus, HighRiskApproval
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditDetailScalar,
    AuditOutcome,
    record_platform_audit,
)
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.tenants import TenantMembership
from app.modules.platform.schemas import (
    DEFAULT_PLATFORM_ADMIN_PAGE_SIZE,
    CreatedPlatformAdmin,
    ListPlatformAccountsQuery,
    PlatformAccountListItem,
    PlatformAccountListResponse,
    PlatformAdminListItem,
    PlatformAdminListResponse,
    ResetPlatformAdminPasswordResponse,
    ResetPlatformAdminPasswordResult,
)

_USERNAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
_EMAIL_LOCAL_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_DOMAIN_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_TLD_RE: Final[re.Pattern[str]] = re.compile(r"^(?:[a-z]{2,}|xn--[a-z0-9][a-z0-9-]*[a-z0-9])$")
_MAX_DISPLAY_NAME_LENGTH: Final[int] = 100
_MAX_EMAIL_LENGTH: Final[int] = 320
_MAX_EMAIL_LOCAL_LENGTH: Final[int] = 64
_MAX_EMAIL_DOMAIN_LENGTH: Final[int] = 255
_MAX_AUDIT_REASON_LENGTH: Final[int] = 500
_MAX_ACTOR_DESCRIPTION_LENGTH: Final[int] = 255
_MAX_TEMP_PASSWORD_RETRIES: Final[int] = 16
_MAX_LOCK_SNAPSHOT_RETRIES: Final[int] = 8
PLATFORM_ADMIN_PASSWORD_RESET_REASON: Final[str] = "platform_admin_password_reset"
PLATFORM_ADMIN_FORCE_LOGOUT_REASON: Final[str] = "platform_admin_force_logout"
PLATFORM_ADMIN_DISABLED_REASON: Final[str] = "platform_admin_disabled"
_LAST_PLATFORM_ADMIN_DENIED_REASON: Final[str] = "last_platform_admin"


def _field_error(field: str, code: str, message: str) -> dict[str, JsonValue]:
    return {"loc": [field], "code": code, "message": message}


def _first_field_message(fields: list[JsonValue]) -> str:
    if fields and isinstance(fields[0], dict):
        msg = fields[0].get("message")
        if isinstance(msg, str):
            return msg
    return "参数校验失败"


def normalize_and_validate_username(raw_username: str) -> str:
    """规范化（去首尾空白）并校验用户名格式（3–32 位，仅限字母、数字、_、.、-）。"""
    username = raw_username.strip()
    if not _USERNAME_RE.fullmatch(username):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "用户名格式无效：须为 3–32 位，且只能包含字母、数字、下划线（_）、点（.）和连字符（-）",
            detail={
                "fields": [
                    _field_error(
                        "username",
                        "invalid_username",
                        "用户名须为 3–32 位，且只能包含字母、数字、_、.、-",
                    )
                ]
            },
        )
    return username


def normalize_and_validate_display_name(raw_display_name: str) -> str:
    """规范化（去首尾空白）并校验姓名不含空字符、非空且不超过 100 字符。"""
    if "\x00" in raw_display_name:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "姓名不能包含非法空字符",
            detail={"fields": [_field_error("display_name", "invalid_display_name", "姓名不能包含非法空字符")]},
        )
    display_name = raw_display_name.strip()
    if not display_name:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "姓名不能为空",
            detail={"fields": [_field_error("display_name", "display_name_required", "姓名不能为空")]},
        )
    if len(display_name) > _MAX_DISPLAY_NAME_LENGTH:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"姓名长度不能超过 {_MAX_DISPLAY_NAME_LENGTH} 个字符",
            detail={
                "fields": [
                    _field_error(
                        "display_name",
                        "display_name_too_long",
                        f"姓名长度不能超过 {_MAX_DISPLAY_NAME_LENGTH} 个字符",
                    )
                ]
            },
        )
    return display_name


def _is_valid_idna_alabel(label: str) -> bool:
    try:
        decoded = label.encode("ascii").decode("idna")
        return decoded.encode("idna").decode("ascii").lower() == label
    except UnicodeError:
        return False


def _is_valid_email(email: str) -> bool:
    if not email or len(email) > _MAX_EMAIL_LENGTH or email.count("@") != 1:
        return False
    local, domain = email.split("@", 1)
    if not local or len(local) > _MAX_EMAIL_LOCAL_LENGTH:
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if not _EMAIL_LOCAL_RE.fullmatch(local):
        return False
    if not domain or len(domain) > _MAX_EMAIL_DOMAIN_LENGTH or "." not in domain:
        return False
    labels = domain.split(".")
    for label in labels:
        if not _DOMAIN_LABEL_RE.fullmatch(label):
            return False
        if label.startswith("xn--") and not _is_valid_idna_alabel(label):
            return False
    return bool(_TLD_RE.fullmatch(labels[-1]))


def normalize_and_validate_email(raw_email: str) -> str:
    """规范化（去首尾空白并转小写）并按标准格式校验邮箱。"""
    email = raw_email.strip().lower()
    if not _is_valid_email(email):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "邮箱格式无效，请输入标准邮箱地址",
            detail={"fields": [_field_error("email", "invalid_email", "邮箱格式无效，请输入标准邮箱地址")]},
        )
    return email


def _validate_create_inputs(username: str, display_name: str, email: str) -> tuple[str, str, str]:
    fields: list[JsonValue] = []
    clean_username = ""
    clean_display_name = ""
    clean_email = ""

    for validator, raw_value, target in (
        (normalize_and_validate_username, username, "username"),
        (normalize_and_validate_display_name, display_name, "display_name"),
        (normalize_and_validate_email, email, "email"),
    ):
        try:
            validated = validator(raw_value)
        except AppError as exc:
            err_fields = exc.detail.get("fields") if exc.detail else None
            if isinstance(err_fields, list):
                fields.extend(err_fields)
            else:
                fields.append(_field_error(target, "validation_error", exc.message))
        else:
            if target == "username":
                clean_username = validated
            elif target == "display_name":
                clean_display_name = validated
            else:
                clean_email = validated

    if fields:
        raise AppError(ErrorCode.VALIDATION_FAILED, _first_field_message(fields), detail={"fields": fields})

    return clean_username, clean_display_name, clean_email


def _map_unique_integrity_error(exc: IntegrityError, username: str, email: str) -> AppError | None:
    orig = exc.orig
    if not isinstance(orig, psycopg_errors.UniqueViolation):
        return None
    constraint_name = orig.diag.constraint_name
    if constraint_name == "uq_platform_accounts_username_lower":
        return AppError(
            ErrorCode.VALIDATION_FAILED,
            f"用户名「{username}」已存在（不区分大小写）",
            detail={"fields": [_field_error("username", "duplicate_username", "用户名已存在（不区分大小写）")]},
        )
    if constraint_name == "uq_platform_accounts_email_lower":
        return AppError(
            ErrorCode.VALIDATION_FAILED,
            f"邮箱「{email}」已存在",
            detail={"fields": [_field_error("email", "duplicate_email", "邮箱已被其他账号使用")]},
        )
    return None


# 不注册为 AI 工具：底层平台账号创建原语由平台管理员创建与租户开通第 4 步共用，禁止开放给 AI 智能体调用。
async def create_platform_account(
    session: AsyncSession,
    *,
    username: str,
    display_name: str,
    email: str,
    password_hash: str,
    password_change_required: bool = True,
) -> PlatformAccount:
    """在调用方平台库事务内校验格式与唯一性、构造并 flush 新 PlatformAccount（不自行提交、不授予 PlatformAdmin）。"""
    clean_username, clean_display_name, clean_email = _validate_create_inputs(username, display_name, email)
    if not password_hash or not password_hash.strip():
        raise ValueError("密码哈希不能为空")

    existing_username = (
        await session.execute(
            select(PlatformAccount.id).where(func.lower(PlatformAccount.username) == clean_username.lower())
        )
    ).scalar_one_or_none()
    if existing_username is not None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"用户名「{clean_username}」已存在（不区分大小写）",
            detail={"fields": [_field_error("username", "duplicate_username", "用户名已存在（不区分大小写）")]},
        )

    existing_email = (
        await session.execute(select(PlatformAccount.id).where(func.lower(PlatformAccount.email) == clean_email))
    ).scalar_one_or_none()
    if existing_email is not None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"邮箱「{clean_email}」已存在",
            detail={"fields": [_field_error("email", "duplicate_email", "邮箱已被其他账号使用")]},
        )

    account = PlatformAccount(
        username=clean_username,
        display_name=clean_display_name,
        email=clean_email,
        password_hash=password_hash,
        password_change_required=password_change_required,
        status=PlatformAccountStatus.ACTIVE,
    )
    session.add(account)
    try:
        await session.flush()
    except IntegrityError as exc:
        mapped = _map_unique_integrity_error(exc, clean_username, clean_email)
        if mapped is not None:
            raise mapped from None
        raise
    return account


# 不注册为 AI 工具：创建平台管理员属于服务器专属最高权限运维操作（ADR 0013），且涉及初始密码明文。
async def create_platform_admin(
    session: AsyncSession,
    *,
    username: str,
    display_name: str,
    email: str,
    os_user: str,
    hostname: str | None = None,
) -> CreatedPlatformAdmin:
    """创建平台管理员账号（平台账号 + 平台管理员身份 + 平台审计），允许在已有管理员时重复执行（Q4）。"""
    clean_os_user = os_user.strip()
    if not clean_os_user:
        raise ValueError("操作系统用户（os_user）不能为空")
    if len(f"os_user={clean_os_user}") > _MAX_ACTOR_DESCRIPTION_LENGTH:
        raise ValueError(
            f"操作系统用户（os_user）过长，拼接审计执行者说明后不能超过 {_MAX_ACTOR_DESCRIPTION_LENGTH} 个字符"
        )

    clean_username, clean_display_name, clean_email = _validate_create_inputs(username, display_name, email)

    initial_password = generate_temporary_password(username=clean_username)
    password_hash = await hash_password_async(initial_password)

    audit_detail: dict[str, AuditDetailScalar] = {
        "username": clean_username,
        "email": clean_email,
        "os_user": clean_os_user,
        "password_change_required": True,
    }
    if hostname and hostname.strip():
        audit_detail["hostname"] = hostname.strip()

    try:
        account = await create_platform_account(
            session,
            username=clean_username,
            display_name=clean_display_name,
            email=clean_email,
            password_hash=password_hash,
            password_change_required=True,
        )

        admin = PlatformAdmin(
            account_id=account.id,
            status=PlatformAdminStatus.ENABLED,
        )
        session.add(admin)
        await session.flush()

        audit_entry = await record_platform_audit(
            session,
            actor_type=AuditActorType.CLI,
            action=AuditAction.PLATFORM_ADMIN_CREATED,
            target_type="platform_admin",
            target_id=account.id,
            outcome=AuditOutcome.ALLOWED,
            detail=audit_detail,
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return CreatedPlatformAdmin(
        account_id=account.id,
        username=account.username,
        display_name=account.display_name,
        email=account.email,
        initial_password=SecretStr(initial_password),
        password_change_required=account.password_change_required,
        audit_id=audit_entry.id,
    )


# 不注册为 AI 工具：服务器命令重置平台管理员密码涉及鉴权凭据覆盖与会话全量撤销，严禁开放给 AI。
async def reset_platform_admin_password_cli(
    session: AsyncSession,
    *,
    account_identifier: str,
    operator: str,
    reason: str,
    os_user: str,
    hostname: str | None = None,
) -> ResetPlatformAdminPasswordResult:
    """通过服务器命令重置平台管理员密码：生成临时密码、置需改密、撤销全部活跃会话并写入平台审计。"""
    clean_os_user = os_user.strip()
    if not clean_os_user:
        raise ValueError("操作系统用户（os_user）不能为空")
    if len(f"os_user={clean_os_user}") > _MAX_ACTOR_DESCRIPTION_LENGTH:
        raise ValueError(
            f"操作系统用户（os_user）过长，拼接审计执行者说明后不能超过 {_MAX_ACTOR_DESCRIPTION_LENGTH} 个字符"
        )

    clean_identifier = account_identifier.strip()
    clean_operator = operator.strip()
    clean_reason = reason.strip()

    fields: list[JsonValue] = []
    if not clean_identifier:
        fields.append(_field_error("account", "account_required", "账号（用户名或邮箱）不能为空"))
    if not clean_operator:
        fields.append(_field_error("operator", "operator_required", "执行人（--operator）不能为空"))
    elif len(f"os_user={clean_os_user}, operator={clean_operator}") > _MAX_ACTOR_DESCRIPTION_LENGTH:
        max_operator_len = max(0, _MAX_ACTOR_DESCRIPTION_LENGTH - len(f"os_user={clean_os_user}, operator="))
        fields.append(
            _field_error(
                "operator",
                "operator_too_long",
                f"执行人（--operator）过长，拼接审计执行者说明后不能超过 {_MAX_ACTOR_DESCRIPTION_LENGTH} 个字符"
                f"（当前系统用户下最多 {max_operator_len} 个字符）",
            )
        )
    if not clean_reason:
        fields.append(_field_error("reason", "reason_required", "重置原因（--reason）不能为空"))
    elif len(clean_reason) > _MAX_AUDIT_REASON_LENGTH:
        fields.append(
            _field_error(
                "reason",
                "reason_too_long",
                f"重置原因长度不能超过 {_MAX_AUDIT_REASON_LENGTH} 个字符",
            )
        )
    if fields:
        raise AppError(ErrorCode.VALIDATION_FAILED, _first_field_message(fields), detail={"fields": fields})

    # 账号行锁用 FOR NO KEY UPDATE：与审计外键 FOR KEY SHARE 相容，避免与并发 logout(持会话锁后写审计) 形成 40P01 锁环
    if "@" in clean_identifier:
        lookup_stmt = (
            select(PlatformAccount)
            .where(func.lower(PlatformAccount.email) == clean_identifier.lower())
            .with_for_update(key_share=True)
        )
    else:
        lookup_stmt = (
            select(PlatformAccount)
            .where(func.lower(PlatformAccount.username) == clean_identifier.lower())
            .with_for_update(key_share=True)
        )

    account = (await session.execute(lookup_stmt)).scalar_one_or_none()
    if account is None:
        raise AppError(ErrorCode.NOT_FOUND, f"未找到平台管理员账号「{clean_identifier}」")

    admin = await session.get(PlatformAdmin, account.id)
    if admin is None:
        raise AppError(ErrorCode.NOT_FOUND, f"账号「{account.username}」不具备平台管理员身份")

    forbid_same = PASSWORD_FORBID_SAME_AS_CURRENT
    temporary_password: str | None = None
    for _ in range(_MAX_TEMP_PASSWORD_RETRIES):
        candidate = generate_temporary_password(username=account.username)
        if forbid_same and await verify_password_async(candidate, account.password_hash):
            continue
        temporary_password = candidate
        break
    if temporary_password is None:
        raise RuntimeError("未能生成与当前密码不同的临时密码，请重试")

    account.password_hash = await hash_password_async(temporary_password)
    account.password_change_required = True

    revoked_count = await revoke_account_sessions(
        session,
        account.id,
        reason=CLI_PASSWORD_RESET_REASON,
    )

    audit_detail: dict[str, AuditDetailScalar] = {
        "revoked_session_count": revoked_count,
        "password_change_required": True,
        "source": "cli",
        "os_user": clean_os_user,
        "operator": clean_operator,
    }
    if hostname and hostname.strip():
        audit_detail["hostname"] = hostname.strip()

    audit_entry = await record_platform_audit(
        session,
        actor_type=AuditActorType.CLI,
        action=AuditAction.PLATFORM_ADMIN_PASSWORD_RESET,
        target_type="platform_admin",
        target_id=account.id,
        outcome=AuditOutcome.ALLOWED,
        reason=clean_reason,
        detail=audit_detail,
    )
    await session.commit()

    return ResetPlatformAdminPasswordResult(
        account_id=account.id,
        username=account.username,
        email=account.email,
        temporary_password=SecretStr(temporary_password),
        password_change_required=account.password_change_required,
        revoked_session_count=revoked_count,
        audit_id=audit_entry.id,
    )


def _get_positive_int_config(key: str) -> int:
    value = get_config_value(key)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise TypeError(f"配置项 {key} 必须为正整数")
    return value


def _to_admin_list_item(account: PlatformAccount, admin: PlatformAdmin) -> PlatformAdminListItem:
    return PlatformAdminListItem(
        account_id=account.id,
        username=account.username,
        display_name=account.display_name,
        email=account.email,
        status=admin.status,
        last_login_at=account.last_login_at,
    )


async def _generate_distinct_temporary_password(username: str, current_password_hash: str) -> str:
    """在线程池中校验并生成满足规则且与当前密码不同的一次性临时密码。"""
    forbid_same = PASSWORD_FORBID_SAME_AS_CURRENT
    for _ in range(_MAX_TEMP_PASSWORD_RETRIES):
        candidate = generate_temporary_password(username=username)
        if forbid_same and await verify_password_async(candidate, current_password_hash):
            continue
        return candidate
    raise RuntimeError("未能生成与当前密码不同的临时密码，请重试")


async def _lock_actor_and_target_sessions(
    session: AsyncSession,
    *,
    actor_session_id: UUID,
    target_account_id: UUID | None = None,
    target_session_type: SessionType | None = None,
) -> ServerSession | None:
    """按 ServerSession.id 升序一次锁定操作人当前会话与（可选）目标活跃会话，返回锁定后的操作人会话行。"""
    if target_account_id is None:
        predicate = ServerSession.id == actor_session_id
    elif target_session_type is None:
        predicate = or_(
            ServerSession.id == actor_session_id,
            and_(
                ServerSession.account_id == target_account_id,
                ServerSession.status == SessionStatus.ACTIVE,
            ),
        )
    else:
        predicate = or_(
            ServerSession.id == actor_session_id,
            and_(
                ServerSession.account_id == target_account_id,
                ServerSession.status == SessionStatus.ACTIVE,
                ServerSession.session_type == target_session_type,
            ),
        )

    locked_sessions = list(
        (
            await session.execute(
                select(ServerSession)
                .where(predicate)
                .order_by(ServerSession.id.asc())
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    return next((item for item in locked_sessions if item.id == actor_session_id), None)


async def _lock_all_platform_admins(
    session: AsyncSession,
    *,
    extra_account_ids: Collection[UUID] = (),
) -> tuple[dict[UUID, tuple[PlatformAccount, PlatformAdmin]], dict[UUID, PlatformAccount]]:
    """按全局行锁顺序锁定全部平台管理员及其关联账号，串行化“可用平台管理员不得为 0”约束判定。

    全局锁顺序与锁模式（绝不倒序补锁，杜绝 40P01 死锁）：
    1. PlatformAccount（ORDER BY id ASC，FOR SHARE）：与审计外键 FOR KEY SHARE 及 enterPlatform 相容，
       并与 changePassword / resetPassword 的 FOR NO KEY UPDATE 保持一致表序；
    2. PlatformAdmin（ORDER BY account_id ASC，FOR NO KEY UPDATE）：串行化并发禁用与强制下线，
       并与 enterPlatform 的 FOR SHARE 互斥以防产生僵尸平台会话；
    3. 若两次扫描之间并发新增了管理员导致账号集合未覆盖，立即回滚当前只读锁事务释放顶层 XID 锁并正序重试。
    """
    known_extra_ids: set[UUID] = set(extra_account_ids)
    for _ in range(_MAX_LOCK_SNAPSHOT_RETRIES):
        admin_account_subquery = select(PlatformAdmin.account_id)
        if known_extra_ids:
            account_filter = or_(
                PlatformAccount.id.in_(admin_account_subquery),
                PlatformAccount.id.in_(sorted(known_extra_ids)),
            )
        else:
            account_filter = PlatformAccount.id.in_(admin_account_subquery)

        locked_accounts = list(
            (
                await session.execute(
                    select(PlatformAccount)
                    .where(account_filter)
                    .order_by(PlatformAccount.id.asc())
                    .with_for_update(read=True)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        locked_admins = list(
            (
                await session.execute(
                    select(PlatformAdmin)
                    .order_by(PlatformAdmin.account_id.asc())
                    .with_for_update(key_share=True)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        accounts_by_id = {account.id: account for account in locked_accounts}
        missing_ids = {admin.account_id for admin in locked_admins if admin.account_id not in accounts_by_id}
        if not missing_ids:
            pairs = {admin.account_id: (accounts_by_id[admin.account_id], admin) for admin in locked_admins}
            return pairs, accounts_by_id

        already_requested_missing = missing_ids & known_extra_ids
        if already_requested_missing:
            missing_desc = ", ".join(str(item) for item in sorted(already_requested_missing))
            raise RuntimeError(f"平台管理员缺少关联平台账号记录：{missing_desc}")

        if session.new or session.dirty or session.deleted:
            raise RuntimeError("_lock_all_platform_admins 必须在无未提交写入的事务起点调用")
        await session.rollback()
        known_extra_ids |= missing_ids

    raise RuntimeError("锁定全部平台管理员集合重试次数耗尽")


def _collect_available_platform_admin_ids(
    locked_pairs: dict[UUID, tuple[PlatformAccount, PlatformAdmin]],
) -> set[UUID]:
    return {
        admin_account_id
        for admin_account_id, (account, admin) in locked_pairs.items()
        if is_available_platform_admin(account, admin)
    }


# 不注册为 AI 工具：平台管理员账号列表查询涉及平台特权人员盘点，按签定表禁止开放给 AI 智能体调用。
async def list_platform_admins(
    session: AsyncSession,
    *,
    page: int = 1,
    page_size: int = DEFAULT_PLATFORM_ADMIN_PAGE_SIZE,
) -> PlatformAdminListResponse:
    """分页列出平台管理员，固定按用户名升序；page_size 超出系统上限按上限截断，页码超范围返回空列表与真实总数。"""
    if page < 1:
        raise ValueError("页码 page 必须大于或等于 1")
    if page_size < 1:
        raise ValueError("每页条数 page_size 必须大于或等于 1")

    page_size_max = _get_positive_int_config(PAGE_SIZE_MAX_KEY)
    effective_page_size = min(page_size, page_size_max)

    total = int(
        (
            await session.execute(
                select(func.count())
                .select_from(PlatformAdmin)
                .join(PlatformAccount, PlatformAccount.id == PlatformAdmin.account_id)
            )
        ).scalar_one()
    )
    offset = (page - 1) * effective_page_size
    if total == 0 or offset >= total:
        return PlatformAdminListResponse(
            items=[],
            total=total,
            page=page,
            page_size=effective_page_size,
        )

    rows = (
        await session.execute(
            select(PlatformAccount, PlatformAdmin)
            .join(PlatformAccount, PlatformAccount.id == PlatformAdmin.account_id)
            .order_by(PlatformAccount.username.asc(), PlatformAccount.id.asc())
            .offset(offset)
            .limit(effective_page_size)
        )
    ).all()
    items = [_to_admin_list_item(account, admin) for account, admin in rows]
    return PlatformAdminListResponse(
        items=items,
        total=total,
        page=page,
        page_size=effective_page_size,
    )


# 不注册为 AI 工具：重置平台管理员密码涉及一次性凭据签发与全量会话撤销，按签定表禁止开放给 AI 智能体调用。
async def reset_platform_admin_password(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    target_account_id: UUID,
    clock: UtcClock = utc_now,
) -> ResetPlatformAdminPasswordResponse:
    """管理页重置平台管理员密码：生成一次性临时密码、锁后复核操作人、置需改密、撤销目标全部活跃会话并写审计。"""
    preloaded = (
        await session.execute(
            select(PlatformAccount, PlatformAdmin)
            .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
            .where(PlatformAccount.id == target_account_id)
        )
    ).one_or_none()

    initial_password_hash: str | None = None
    temporary_password: str | None = None
    new_password_hash: str | None = None
    if preloaded is not None:
        initial_account, _initial_admin = preloaded
        initial_password_hash = initial_account.password_hash
        # 在获取行锁之外预生成临时密码并计算 Argon2id 哈希，避免在行锁期间阻塞事件循环或拉长锁持有时间
        temporary_password = await _generate_distinct_temporary_password(
            initial_account.username,
            initial_password_hash,
        )
        new_password_hash = await hash_password_async(temporary_password)

    # 严格按全局锁顺序一次锁定操作人与目标相关记录：
    # PlatformAccount (ORDER BY id ASC, FOR NO KEY UPDATE)
    # -> PlatformAdmin (ORDER BY account_id ASC, FOR SHARE)
    # -> ServerSession (ORDER BY id ASC, FOR NO KEY UPDATE)
    account_ids = sorted({auth_session.account_id, target_account_id})
    locked_accounts = list(
        (
            await session.execute(
                select(PlatformAccount)
                .where(PlatformAccount.id.in_(account_ids))
                .order_by(PlatformAccount.id.asc())
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    locked_admins = list(
        (
            await session.execute(
                select(PlatformAdmin)
                .where(PlatformAdmin.account_id.in_(account_ids))
                .order_by(PlatformAdmin.account_id.asc())
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    locked_actor_session = await _lock_actor_and_target_sessions(
        session,
        actor_session_id=auth_session.session_id,
        target_account_id=target_account_id,
    )

    accounts_by_id = {account.id: account for account in locked_accounts}
    admins_by_id = {admin.account_id: admin for admin in locked_admins}

    # 全部行锁就位后再读取可注入 UTC 时钟，先复核操作人当前会话、账号、可用管理员身份与权限码
    now = read_clock(clock)
    verify_locked_platform_actor(
        auth_session=auth_session,
        locked_account=accounts_by_id.get(auth_session.account_id),
        locked_admin=admins_by_id.get(auth_session.account_id),
        locked_session=locked_actor_session,
        required_permission=PLATFORM_ADMIN_RESET_PASSWORD,
        now=now,
    )

    locked_target_account = accounts_by_id.get(target_account_id)
    locked_target_admin = admins_by_id.get(target_account_id)
    if locked_target_account is None or locked_target_admin is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到指定的平台管理员")

    forbid_same = PASSWORD_FORBID_SAME_AS_CURRENT
    if (
        temporary_password is None
        or new_password_hash is None
        or (
            forbid_same
            and locked_target_account.password_hash != initial_password_hash
            and await verify_password_async(temporary_password, locked_target_account.password_hash)
        )
    ):
        temporary_password = await _generate_distinct_temporary_password(
            locked_target_account.username,
            locked_target_account.password_hash,
        )
        new_password_hash = await hash_password_async(temporary_password)

    locked_target_account.password_hash = new_password_hash
    locked_target_account.password_change_required = True

    revoked_count = await revoke_account_sessions(
        session,
        locked_target_account.id,
        reason=PLATFORM_ADMIN_PASSWORD_RESET_REASON,
        revoked_at=now,
    )
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=auth_session.account_id,
        action=AuditAction.PLATFORM_ADMIN_PASSWORD_RESET,
        target_type="platform_admin",
        target_id=locked_target_account.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "revoked_session_count": revoked_count,
            "password_change_required": True,
            "source": "web",
        },
    )
    await session.commit()

    return ResetPlatformAdminPasswordResponse(temporary_password=temporary_password)


# 不注册为 AI 工具：强制平台管理员下线属于鉴权与会话吊销安全操作，按签定表禁止开放给 AI 智能体调用。
async def force_platform_admin_logout(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    target_account_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """强制指定平台管理员下线：按全局锁序锁定全部管理员与相关会话，复核操作人与不得为 0 约束后撤销并写审计。"""
    locked_pairs, accounts_by_id = await _lock_all_platform_admins(
        session,
        extra_account_ids=(auth_session.account_id,),
    )
    locked_actor_session = await _lock_actor_and_target_sessions(
        session,
        actor_session_id=auth_session.session_id,
        target_account_id=target_account_id,
    )

    now = read_clock(clock)
    actor_pair = locked_pairs.get(auth_session.account_id)
    verify_locked_platform_actor(
        auth_session=auth_session,
        locked_account=accounts_by_id.get(auth_session.account_id),
        locked_admin=actor_pair[1] if actor_pair is not None else None,
        locked_session=locked_actor_session,
        required_permission=PLATFORM_ADMIN_FORCE_LOGOUT,
        now=now,
    )

    target_pair = locked_pairs.get(target_account_id)
    if target_pair is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到指定的平台管理员")

    target_account, _target_admin = target_pair
    available_admin_ids = _collect_available_platform_admin_ids(locked_pairs)
    if target_account_id in available_admin_ids and len(available_admin_ids) <= 1:
        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_ADMIN_FORCE_LOGOUT,
            target_type="platform_admin",
            target_id=target_account.id,
            outcome=AuditOutcome.DENIED,
            denied_reason=_LAST_PLATFORM_ADMIN_DENIED_REASON,
            detail={
                "revoked_session_count": 0,
                "active_platform_admin_count": len(available_admin_ids),
            },
        )
        await session.commit()
        raise AppError(
            ErrorCode.LAST_PLATFORM_ADMIN,
            "至少需保留一名可用平台管理员，无法强制下线最后一名可用平台管理员",
        )

    revoked_count = await revoke_account_sessions(
        session,
        target_account.id,
        reason=PLATFORM_ADMIN_FORCE_LOGOUT_REASON,
        revoked_at=now,
    )
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=auth_session.account_id,
        action=AuditAction.PLATFORM_ADMIN_FORCE_LOGOUT,
        target_type="platform_admin",
        target_id=target_account.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "revoked_session_count": revoked_count,
            "active_platform_admin_count": len(available_admin_ids),
        },
    )
    await session.commit()


# 不注册为 AI 工具：启用或禁用平台管理员身份属于最高权限变更与会话吊销操作，按签定表禁止开放给 AI 智能体调用。
async def update_platform_admin_status(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    target_account_id: UUID,
    target_status: PlatformAdminStatus,
    clock: UtcClock = utc_now,
) -> PlatformAdminListItem:
    """启用或禁用平台管理员：锁后复核操作人，幂等状态直接返回不写审计；禁用时强校验不得为 0 并撤 platform 会话。"""
    locked_pairs, accounts_by_id = await _lock_all_platform_admins(
        session,
        extra_account_ids=(auth_session.account_id,),
    )
    locked_actor_session = await _lock_actor_and_target_sessions(
        session,
        actor_session_id=auth_session.session_id,
        target_account_id=target_account_id if target_status is PlatformAdminStatus.DISABLED else None,
        target_session_type=SessionType.PLATFORM if target_status is PlatformAdminStatus.DISABLED else None,
    )

    now = read_clock(clock)
    actor_pair = locked_pairs.get(auth_session.account_id)
    verify_locked_platform_actor(
        auth_session=auth_session,
        locked_account=accounts_by_id.get(auth_session.account_id),
        locked_admin=actor_pair[1] if actor_pair is not None else None,
        locked_session=locked_actor_session,
        required_permission=PLATFORM_ADMIN_UPDATE_STATUS,
        now=now,
    )

    target_pair = locked_pairs.get(target_account_id)
    if target_pair is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到指定的平台管理员")

    target_account, target_admin = target_pair
    if target_admin.status is target_status:
        return _to_admin_list_item(target_account, target_admin)

    available_admin_ids = _collect_available_platform_admin_ids(locked_pairs)
    previous_status = target_admin.status

    if target_status is PlatformAdminStatus.DISABLED:
        if target_account_id in available_admin_ids and len(available_admin_ids) <= 1:
            await record_platform_audit(
                session,
                actor_type=AuditActorType.ACCOUNT,
                actor_account_id=auth_session.account_id,
                action=AuditAction.PLATFORM_ADMIN_STATUS_CHANGED,
                target_type="platform_admin",
                target_id=target_account.id,
                outcome=AuditOutcome.DENIED,
                denied_reason=_LAST_PLATFORM_ADMIN_DENIED_REASON,
                detail={
                    "from_status": previous_status.value,
                    "to_status": target_status.value,
                    "revoked_platform_session_count": 0,
                    "active_platform_admin_count": len(available_admin_ids),
                },
            )
            await session.commit()
            raise AppError(
                ErrorCode.LAST_PLATFORM_ADMIN,
                "至少需保留一名可用平台管理员，无法禁用最后一名可用平台管理员",
            )

        target_admin.status = PlatformAdminStatus.DISABLED
        target_admin.status_changed_at = now
        revoked_platform_count = await revoke_account_sessions(
            session,
            target_account.id,
            reason=PLATFORM_ADMIN_DISABLED_REASON,
            revoked_at=now,
            session_type=SessionType.PLATFORM,
        )
        remaining_active_count = len(available_admin_ids - {target_account.id})
        await session.flush()

        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_ADMIN_STATUS_CHANGED,
            target_type="platform_admin",
            target_id=target_account.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "from_status": previous_status.value,
                "to_status": target_status.value,
                "revoked_platform_session_count": revoked_platform_count,
                "active_platform_admin_count": remaining_active_count,
            },
        )
        await session.commit()
        return _to_admin_list_item(target_account, target_admin)

    target_admin.status = PlatformAdminStatus.ENABLED
    target_admin.status_changed_at = now
    new_active_ids = set(available_admin_ids)
    if is_available_platform_admin(target_account, target_admin):
        new_active_ids.add(target_account.id)
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=auth_session.account_id,
        action=AuditAction.PLATFORM_ADMIN_STATUS_CHANGED,
        target_type="platform_admin",
        target_id=target_account.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "from_status": previous_status.value,
            "to_status": target_status.value,
            "revoked_platform_session_count": 0,
            "active_platform_admin_count": len(new_active_ids),
        },
    )
    await session.commit()
    return _to_admin_list_item(target_account, target_admin)


def _escape_like_pattern(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _build_platform_account_items(
    session: AsyncSession,
    accounts: Collection[PlatformAccount],
    *,
    now: datetime,
) -> list[PlatformAccountListItem]:
    if not accounts:
        return []
    acc_ids = [acc.id for acc in accounts]
    admin_map = {
        a.account_id: a
        for a in (await session.execute(select(PlatformAdmin).where(PlatformAdmin.account_id.in_(acc_ids))))
        .scalars()
        .all()
    }
    tenant_counts = dict(
        (
            await session.execute(
                select(TenantMembership.account_id, func.count(TenantMembership.tenant_id))
                .where(TenantMembership.account_id.in_(acc_ids))
                .group_by(TenantMembership.account_id)
            )
        ).all()
    )
    pending_rows = (
        await session.execute(
            select(HighRiskApproval.target_key, HighRiskApproval.id).where(
                HighRiskApproval.action == ApprovalAction.BAN_PLATFORM_ACCOUNT.value,
                HighRiskApproval.status == ApprovalStatus.PENDING.value,
                HighRiskApproval.expires_at > now,
                HighRiskApproval.target_key.in_([str(aid) for aid in acc_ids]),
            )
        )
    ).all()
    pending_by_acc = {str(tk): aid for tk, aid in pending_rows}

    return [
        PlatformAccountListItem(
            account_id=acc.id,
            username=acc.username,
            display_name=acc.display_name,
            email=acc.email,
            status=acc.status,
            is_platform_admin=acc.id in admin_map,
            tenant_count=int(tenant_counts.get(acc.id, 0)),
            banned_at=acc.banned_at,
            pending_ban_approval_id=pending_by_acc.get(str(acc.id)),
        )
        for acc in accounts
    ]


# 不注册为 AI 工具：查询全局平台账号列表涉及高敏身份台账，禁止开放给 AI。
async def list_platform_accounts(
    session: AsyncSession,
    query: ListPlatformAccountsQuery,
    *,
    clock: UtcClock = utc_now,
) -> PlatformAccountListResponse:
    """分页查询全局平台账号列表（含平台管理员标识、所属租户数、封禁时间与待审封禁单编号）。"""
    raw_max = get_config_value(PAGE_SIZE_MAX_KEY)
    max_size = raw_max if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max > 0 else 100
    page_size = min(query.page_size, max_size)
    now = read_clock(clock)

    stmt = select(PlatformAccount)
    count_stmt = select(func.count(PlatformAccount.id))
    if query.status is not None:
        stmt = stmt.where(PlatformAccount.status == query.status)
        count_stmt = count_stmt.where(PlatformAccount.status == query.status)
    if query.keyword and query.keyword.strip():
        kw = f"%{_escape_like_pattern(query.keyword.strip())}%"
        cond = or_(
            PlatformAccount.username.ilike(kw, escape="\\"),
            PlatformAccount.display_name.ilike(kw, escape="\\"),
            PlatformAccount.email.ilike(kw, escape="\\"),
        )
        stmt = stmt.where(cond)
        count_stmt = count_stmt.where(cond)

    total = int((await session.execute(count_stmt)).scalar_one())
    rows = list(
        (
            await session.execute(
                stmt.order_by(PlatformAccount.username.asc(), PlatformAccount.id.asc())
                .offset((query.page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    items = await _build_platform_account_items(session, rows, now=now)
    return PlatformAccountListResponse(items=items, total=total, page=query.page, page_size=page_size)


# 不注册为 AI 工具：解封平台账号属于安全恢复写操作，禁止开放给 AI。
async def unban_platform_account(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    target_account_id: UUID,
    reason: str,
    clock: UtcClock = utc_now,
) -> PlatformAccountListItem:
    """单人解封已封禁平台账号并写平台审计；被解封账号需重新登录。"""
    clean_reason = reason.strip()
    if not clean_reason:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "解封原因不能为空",
            detail={"fields": [{"loc": ["body", "reason"], "code": "blank_reason", "message": "解封原因不能为空"}]},
        )

    locked_pairs, accounts_by_id = await _lock_all_platform_admins(
        session,
        extra_account_ids=(auth_session.account_id, target_account_id),
    )
    locked_actor_session = await _lock_actor_and_target_sessions(
        session,
        actor_session_id=auth_session.session_id,
    )
    now = read_clock(clock)
    actor_pair = locked_pairs.get(auth_session.account_id)
    verify_locked_platform_actor(
        auth_session=auth_session,
        locked_account=accounts_by_id.get(auth_session.account_id),
        locked_admin=actor_pair[1] if actor_pair is not None else None,
        locked_session=locked_actor_session,
        required_permission=PLATFORM_ACCOUNT_BAN,
        now=now,
    )

    target_account = accounts_by_id.get(target_account_id)
    if target_account is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到指定的平台账号")
    if target_account.status is not PlatformAccountStatus.BANNED:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "仅已封禁状态的平台账号可执行解封",
            detail={
                "fields": [
                    {
                        "loc": ["path", "account_id"],
                        "code": "account_not_banned",
                        "message": "该账号当前未处于封禁状态",
                    }
                ]
            },
        )

    target_account.status = PlatformAccountStatus.ACTIVE
    target_account.banned_at = None
    target_account.banned_approval_id = None
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=auth_session.account_id,
        action=AuditAction.PLATFORM_ACCOUNT_UNBANNED,
        target_type="platform_account",
        target_id=target_account.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "account_id": str(target_account.id),
            "username": target_account.username,
            "reason": clean_reason,
        },
    )
    item = (await _build_platform_account_items(session, (target_account,), now=now))[0]
    await session.commit()
    return item


# 不注册为 AI 工具：高危审批执行器，仅由 approvals.service 在持锁复核通过后调用。
async def ban_account_execute(
    session: AsyncSession,
    *,
    account_id: UUID,
    approval_id: UUID,
    actor_type: AuditActorType,
    actor_account_id: UUID | None,
    now: datetime,
    actor_description: str | None = None,
) -> dict[str, object]:
    """封禁平台账号执行器（同事务执行，不自行 commit；以 banned_approval_id 幂等）。"""
    locked_pairs, accounts_by_id = await _lock_all_platform_admins(
        session,
        extra_account_ids=(account_id,),
    )
    target = accounts_by_id.get(account_id)
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, "目标平台账号不存在")
    if target.status is PlatformAccountStatus.BANNED and target.banned_approval_id == approval_id:
        return {"account_id": str(account_id), "revoked_session_count": 0, "idempotent": True}
    if target.status is PlatformAccountStatus.BANNED:
        raise AppError(ErrorCode.VALIDATION_FAILED, "目标平台账号已处于封禁状态")

    available_admin_ids = _collect_available_platform_admin_ids(locked_pairs)
    if account_id in available_admin_ids and len(available_admin_ids) <= 1:
        raise AppError(
            ErrorCode.LAST_PLATFORM_ADMIN,
            "至少需保留一名可用平台管理员，无法封禁最后一名可用平台管理员",
        )

    target.status = PlatformAccountStatus.BANNED
    target.banned_at = now
    target.banned_approval_id = approval_id
    revoked_count = await revoke_account_sessions(
        session,
        target.id,
        reason="account_banned",
        revoked_at=now,
    )
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=actor_type,
        actor_account_id=actor_account_id,
        actor_description=actor_description,
        action=AuditAction.PLATFORM_ACCOUNT_BANNED,
        target_type="platform_account",
        target_id=target.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "account_id": str(target.id),
            "username": target.username,
            "approval_id": str(approval_id),
            "revoked_session_count": revoked_count,
        },
    )
    return {
        "account_id": str(target.id),
        "username": target.username,
        "revoked_session_count": revoked_count,
    }
