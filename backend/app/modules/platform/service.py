"""平台管理员账号服务：创建平台管理员与服务器命令重置密码。

不注册为 AI 工具：本模块函数涉及平台最高权限账号创建、一次性初始/临时密码生成与全量会话撤销，
属于鉴权与账号安全红线操作，严禁开放给 AI 智能体调用。
"""

import re
from typing import Final

from psycopg import errors as psycopg_errors
from pydantic import JsonValue, SecretStr
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.sessions import CLI_PASSWORD_RESET_REASON, revoke_account_sessions
from app.core.config_registry import PASSWORD_FORBID_SAME_AS_CURRENT_KEY, get_config_value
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
from app.modules.platform.schemas import CreatedPlatformAdmin, ResetPlatformAdminPasswordResult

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
