"""平台管理员领域服务：创建、列表、重置密码、强制下线与启用/禁用平台管理员。

不注册为 AI 工具：本模块全部服务函数涉及平台最高权限账号管理、一次性初始/临时密码生成、
强制下线、权限身份启停与全量会话撤销，属于账号与平台管理员安全操作，按签定表禁止开放给 AI 智能体调用。
"""

import re
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from psycopg import errors as psycopg_errors
from pydantic import JsonValue, SecretStr
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import is_available_platform_admin
from app.auth.sessions import CLI_PASSWORD_RESET_REASON, revoke_account_sessions
from app.core.config_registry import (
    PAGE_SIZE_MAX_KEY,
    PASSWORD_FORBID_SAME_AS_CURRENT_KEY,
    get_config_value,
)
from app.core.errors import AppError, ErrorCode
from app.core.security import generate_temporary_password, hash_password_async, verify_password_async
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditDetailScalar,
    AuditOutcome,
    record_platform_audit,
)
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.modules.platform.schemas import (
    DEFAULT_PLATFORM_ADMIN_PAGE_SIZE,
    CreatedPlatformAdmin,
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
    """规范化（去首尾空白）并校验姓名非空且不超过 100 字符。"""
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

    initial_password = generate_temporary_password(username=clean_username)
    password_hash = await hash_password_async(initial_password)

    account = PlatformAccount(
        username=clean_username,
        display_name=clean_display_name,
        email=clean_email,
        password_hash=password_hash,
        password_change_required=True,
        status=PlatformAccountStatus.ACTIVE,
    )
    audit_detail: dict[str, AuditDetailScalar] = {
        "username": clean_username,
        "email": clean_email,
        "os_user": clean_os_user,
        "password_change_required": True,
    }
    if hostname and hostname.strip():
        audit_detail["hostname"] = hostname.strip()

    try:
        session.add(account)
        await session.flush()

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
    except IntegrityError as exc:
        await session.rollback()
        mapped = _map_unique_integrity_error(exc, clean_username, clean_email)
        if mapped is not None:
            raise mapped from None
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

    if "@" in clean_identifier:
        lookup_stmt = (
            select(PlatformAccount)
            .where(func.lower(PlatformAccount.email) == clean_identifier.lower())
            .with_for_update()
        )
    else:
        lookup_stmt = (
            select(PlatformAccount)
            .where(func.lower(PlatformAccount.username) == clean_identifier.lower())
            .with_for_update()
        )

    account = (await session.execute(lookup_stmt)).scalar_one_or_none()
    if account is None:
        raise AppError(ErrorCode.NOT_FOUND, f"未找到平台管理员账号「{clean_identifier}」")

    admin = await session.get(PlatformAdmin, account.id)
    if admin is None:
        raise AppError(ErrorCode.NOT_FOUND, f"账号「{account.username}」不具备平台管理员身份")

    forbid_same = bool(get_config_value(PASSWORD_FORBID_SAME_AS_CURRENT_KEY))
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
    forbid_same = bool(get_config_value(PASSWORD_FORBID_SAME_AS_CURRENT_KEY))
    for _ in range(_MAX_TEMP_PASSWORD_RETRIES):
        candidate = generate_temporary_password(username=username)
        if forbid_same and await verify_password_async(candidate, current_password_hash):
            continue
        return candidate
    raise RuntimeError("未能生成与当前密码不同的临时密码，请重试")


async def _lock_account_active_sessions(
    session: AsyncSession,
    account_id: UUID,
    *,
    session_type: SessionType | None = None,
) -> None:
    """按 ServerSession.id 升序锁定目标账号的活跃会话（FOR NO KEY UPDATE），防止与改密/退出形成锁环。"""
    stmt = select(ServerSession.id).where(
        ServerSession.account_id == account_id,
        ServerSession.status == SessionStatus.ACTIVE,
    )
    if session_type is not None:
        stmt = stmt.where(ServerSession.session_type == session_type)
    stmt = stmt.order_by(ServerSession.id.asc()).with_for_update(key_share=True)
    await session.execute(stmt)


async def _lock_all_platform_admins(
    session: AsyncSession,
) -> dict[UUID, tuple[PlatformAccount, PlatformAdmin]]:
    """按全局行锁顺序锁定全部平台管理员及其关联账号，串行化“可用平台管理员不得为 0”约束判定。

    全局锁顺序与锁模式：
    1. PlatformAccount（ORDER BY id ASC，FOR SHARE）：与审计外键 FOR KEY SHARE 及 enterPlatform 相容，
       并与 changePassword / resetPassword 的 FOR NO KEY UPDATE 保持一致表序；
    2. PlatformAdmin（ORDER BY account_id ASC，FOR NO KEY UPDATE）：串行化并发禁用与强制下线，
       并与 enterPlatform 的 FOR SHARE 互斥以防产生僵尸平台会话。
    """
    locked_accounts = list(
        (
            await session.execute(
                select(PlatformAccount)
                .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                .order_by(PlatformAccount.id.asc())
                .with_for_update(read=True, of=PlatformAccount)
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
    missing_ids = sorted(admin.account_id for admin in locked_admins if admin.account_id not in accounts_by_id)
    if missing_ids:
        extra_accounts = (
            (
                await session.execute(
                    select(PlatformAccount)
                    .where(PlatformAccount.id.in_(missing_ids))
                    .order_by(PlatformAccount.id.asc())
                    .with_for_update(read=True)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        for account in extra_accounts:
            accounts_by_id[account.id] = account

    return {
        admin.account_id: (accounts_by_id[admin.account_id], admin)
        for admin in locked_admins
        if admin.account_id in accounts_by_id
    }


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
    *,
    actor_account_id: UUID,
    target_account_id: UUID,
) -> ResetPlatformAdminPasswordResponse:
    """管理页重置平台管理员密码：生成一次性临时密码、置需改密、撤销目标全部活跃会话并写平台审计。"""
    preloaded = (
        await session.execute(
            select(PlatformAccount, PlatformAdmin)
            .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
            .where(PlatformAccount.id == target_account_id)
        )
    ).one_or_none()
    if preloaded is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到指定的平台管理员")

    initial_account, _initial_admin = preloaded
    initial_password_hash = initial_account.password_hash

    # 在获取行锁之外预生成临时密码并计算 Argon2id 哈希，避免在行锁期间阻塞事件循环或拉长锁持有时间
    temporary_password = await _generate_distinct_temporary_password(
        initial_account.username,
        initial_password_hash,
    )
    new_password_hash = await hash_password_async(temporary_password)

    # 严格按全局锁顺序加锁：PlatformAccount (FOR NO KEY UPDATE) -> PlatformAdmin (FOR SHARE) -> ServerSession
    locked_account = (
        await session.execute(
            select(PlatformAccount)
            .where(PlatformAccount.id == target_account_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    locked_admin = (
        await session.execute(
            select(PlatformAdmin)
            .where(PlatformAdmin.account_id == target_account_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked_account is None or locked_admin is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到指定的平台管理员")

    forbid_same = bool(get_config_value(PASSWORD_FORBID_SAME_AS_CURRENT_KEY))
    if (
        forbid_same
        and locked_account.password_hash != initial_password_hash
        and await verify_password_async(temporary_password, locked_account.password_hash)
    ):
        temporary_password = await _generate_distinct_temporary_password(
            locked_account.username,
            locked_account.password_hash,
        )
        new_password_hash = await hash_password_async(temporary_password)

    await _lock_account_active_sessions(session, locked_account.id)
    now = datetime.now(UTC)
    locked_account.password_hash = new_password_hash
    locked_account.password_change_required = True

    revoked_count = await revoke_account_sessions(
        session,
        locked_account.id,
        reason=PLATFORM_ADMIN_PASSWORD_RESET_REASON,
        revoked_at=now,
    )
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        action=AuditAction.PLATFORM_ADMIN_PASSWORD_RESET,
        target_type="platform_admin",
        target_id=locked_account.id,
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
    *,
    actor_account_id: UUID,
    target_account_id: UUID,
) -> None:
    """强制指定平台管理员下线：锁定全部管理员核对不得为 0 约束，撤销目标全部活跃会话并写平台审计。"""
    locked_pairs = await _lock_all_platform_admins(session)
    target_pair = locked_pairs.get(target_account_id)
    if target_pair is None:
        raise AppError(ErrorCode.NOT_FOUND, "未找到指定的平台管理员")

    target_account, _target_admin = target_pair
    available_admin_ids = _collect_available_platform_admin_ids(locked_pairs)
    if target_account_id in available_admin_ids and len(available_admin_ids) <= 1:
        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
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

    await _lock_account_active_sessions(session, target_account.id)
    now = datetime.now(UTC)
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
        actor_account_id=actor_account_id,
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
    *,
    actor_account_id: UUID,
    target_account_id: UUID,
    target_status: PlatformAdminStatus,
) -> PlatformAdminListItem:
    """启用或禁用平台管理员：幂等状态直接返回不写审计；禁用时强校验不得为 0 并撤销其全部 platform 会话。"""
    locked_pairs = await _lock_all_platform_admins(session)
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
                actor_account_id=actor_account_id,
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

        now = datetime.now(UTC)
        target_admin.status = PlatformAdminStatus.DISABLED
        target_admin.status_changed_at = now
        await _lock_account_active_sessions(session, target_account.id, session_type=SessionType.PLATFORM)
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
            actor_account_id=actor_account_id,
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

    now = datetime.now(UTC)
    target_admin.status = PlatformAdminStatus.ENABLED
    target_admin.status_changed_at = now
    new_active_ids = set(available_admin_ids)
    if is_available_platform_admin(target_account, target_admin):
        new_active_ids.add(target_account.id)
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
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
