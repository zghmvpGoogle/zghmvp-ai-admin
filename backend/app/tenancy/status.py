"""租户展示状态与访问判定纯函数（按架构方案判定表与优先级逐格命中）。"""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from app.core.errors import AppError, ErrorCode
from app.db.platform.tenants import TenantLifecycleStatus


class TenantDisplayStatus(StrEnum):
    """租户展示状态：含派生状态 expired（不入库存储）。"""

    PROVISIONING = "provisioning"
    FAILED = "failed"
    DISABLED = "disabled"
    MAINTENANCE = "maintenance"
    EXPIRED = "expired"
    READY = "ready"


class TenantUnavailableReason(StrEnum):
    """TENANT_UNAVAILABLE 错误的 detail.reason 枚举。"""

    NOT_FOUND = "not_found"
    NOT_READY = "not_ready"
    DISABLED = "disabled"
    EXPIRED = "expired"
    NOT_MEMBER = "not_member"
    MEMBERSHIP_DISABLED = "membership_disabled"
    PROFILE_MISSING = "profile_missing"
    SUPPORT_ACCESS_ENDED = "support_access_ended"


@dataclass(frozen=True)
class TenantAccessDecision:
    """租户业务请求与租户任务访问判定结果。"""

    allowed: bool
    display_status: TenantDisplayStatus | None
    error_code: ErrorCode | None = None
    reason: TenantUnavailableReason | None = None
    message: str | None = None


def _require_aware_datetime(value: datetime, *, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} 必须包含时区信息")
    return value


def resolve_tenant_display_status(
    *,
    lifecycle_status: TenantLifecycleStatus,
    schema_revision: str | None,
    expected_schema_head: str,
    expires_at: datetime | None,
    now: datetime | None = None,
) -> TenantDisplayStatus:
    """按架构方案判定表顺序计算租户展示状态（纯函数，无副作用）。

    判定顺序：
    1. 生命周期为 provisioning / failed -> 原样展示（未就绪）
    2. 生命周期为 disabled -> 已停用
    3. 生命周期为 maintenance，或当前库版本 != 租户迁移树 head -> 维护中
    4. 生命周期为 ready 且到期时间早于或等于当前时间 -> 已到期
    5. 其余 -> 已就绪
    """
    if not isinstance(lifecycle_status, TenantLifecycleStatus):
        raise TypeError(
            f"lifecycle_status 必须为 TenantLifecycleStatus 枚举成员，当前收到：{type(lifecycle_status).__name__}"
        )
    if not expected_schema_head.strip():
        raise ValueError("租户迁移树 head 版本号不能为空")

    resolved_now = datetime.now(UTC) if now is None else _require_aware_datetime(now, field_name="now")
    resolved_expires = None if expires_at is None else _require_aware_datetime(expires_at, field_name="expires_at")

    if lifecycle_status is TenantLifecycleStatus.PROVISIONING:
        return TenantDisplayStatus.PROVISIONING
    if lifecycle_status is TenantLifecycleStatus.FAILED:
        return TenantDisplayStatus.FAILED
    if lifecycle_status is TenantLifecycleStatus.DISABLED:
        return TenantDisplayStatus.DISABLED
    if lifecycle_status is TenantLifecycleStatus.MAINTENANCE or schema_revision != expected_schema_head:
        return TenantDisplayStatus.MAINTENANCE
    if lifecycle_status is not TenantLifecycleStatus.READY:
        raise ValueError(f"未处理的租户生命周期状态：{lifecycle_status!r}")
    if resolved_expires is not None and resolved_expires <= resolved_now:
        return TenantDisplayStatus.EXPIRED
    return TenantDisplayStatus.READY


def evaluate_tenant_access(
    *,
    exists: bool,
    lifecycle_status: TenantLifecycleStatus | None = None,
    schema_revision: str | None = None,
    expected_schema_head: str,
    expires_at: datetime | None = None,
    now: datetime | None = None,
) -> TenantAccessDecision:
    """判定租户是否允许接收业务请求和租户任务（覆盖含“不存在”在内的全部 8 种情形）。"""
    if not exists:
        return TenantAccessDecision(
            allowed=False,
            display_status=None,
            error_code=ErrorCode.TENANT_UNAVAILABLE,
            reason=TenantUnavailableReason.NOT_FOUND,
            message="租户不存在或不可用",
        )
    if lifecycle_status is None:
        raise ValueError("租户存在时必须提供 lifecycle_status")

    display_status = resolve_tenant_display_status(
        lifecycle_status=lifecycle_status,
        schema_revision=schema_revision,
        expected_schema_head=expected_schema_head,
        expires_at=expires_at,
        now=now,
    )
    if display_status is TenantDisplayStatus.PROVISIONING:
        return TenantAccessDecision(
            allowed=False,
            display_status=display_status,
            error_code=ErrorCode.TENANT_UNAVAILABLE,
            reason=TenantUnavailableReason.NOT_READY,
            message="租户正在开通中，暂不可用",
        )
    if display_status is TenantDisplayStatus.FAILED:
        return TenantAccessDecision(
            allowed=False,
            display_status=display_status,
            error_code=ErrorCode.TENANT_UNAVAILABLE,
            reason=TenantUnavailableReason.NOT_READY,
            message="租户开通失败，暂不可用",
        )
    if display_status is TenantDisplayStatus.DISABLED:
        return TenantAccessDecision(
            allowed=False,
            display_status=display_status,
            error_code=ErrorCode.TENANT_UNAVAILABLE,
            reason=TenantUnavailableReason.DISABLED,
            message="租户已停用，暂不可用",
        )
    if display_status is TenantDisplayStatus.MAINTENANCE:
        return TenantAccessDecision(
            allowed=False,
            display_status=display_status,
            error_code=ErrorCode.TENANT_MAINTENANCE,
            reason=None,
            message="租户正在维护中，请稍后再试",
        )
    if display_status is TenantDisplayStatus.EXPIRED:
        return TenantAccessDecision(
            allowed=False,
            display_status=display_status,
            error_code=ErrorCode.TENANT_UNAVAILABLE,
            reason=TenantUnavailableReason.EXPIRED,
            message="租户已到期，暂不可用",
        )
    return TenantAccessDecision(allowed=True, display_status=display_status)


def decision_to_app_error(decision: TenantAccessDecision) -> AppError:
    """将拒绝访问的判定结果转换为统一 AppError（放行判定传入时直接报错）。"""
    if decision.allowed or decision.error_code is None or decision.message is None:
        raise ValueError("放行判定不能转换为错误")
    detail = {"reason": decision.reason.value} if decision.reason is not None else None
    return AppError(decision.error_code, decision.message, detail=detail)
