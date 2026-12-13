"""租户任务执行辅助原语：执行前核对租户状态与库版本，按状态决定重试、立即失败或提交租户库会话。

契约说明：
- 租户任务参数模型统一继承经 app.tasks.dispatch 公开导出的 TenantTaskPayload；
- 发件箱转交与平台派发均强制校验 payload.tenant_id == 来源租户编号，执行辅助据此通过
  app.tenancy.open_tenant_session(tenant_id) 核对租户实时状态与库版本并获取租户库会话。
"""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import AppEnv
from app.tasks.registry import TaskError, TaskNonRetryableError
from app.tenancy import TenantEnginePool, TenantUnavailableReason


class TenantTaskFailureReason(StrEnum):
    """白名单受控的租户任务中文失败原因枚举（固定文案，严禁透传未知异常正文或载荷原文）。"""

    MAINTENANCE_RETRYING = "租户处于维护中，等待重试"
    MAINTENANCE_RETRIES_EXHAUSTED = "租户处于维护中，重试用尽后任务失败"
    TENANT_DISABLED = "租户已停用，无法执行租户任务"
    TENANT_EXPIRED = "租户已到期，无法执行租户任务"
    TENANT_NOT_FOUND = "租户不存在，无法执行租户任务"
    TENANT_NOT_READY = "租户尚未就绪，无法执行租户任务"
    TENANT_UNAVAILABLE = "租户当前不可用，无法执行租户任务"
    TENANT_DATABASE_VERIFICATION_FAILED = "租户库校验失败，无法执行租户任务"


class TenantTaskMaintenanceError(TaskError):
    """租户处于维护中（含库版本落后）时抛出的可重试错误；重试用尽后以白名单中文原因记录失败。"""


class TenantTaskUnavailableError(TaskNonRetryableError):
    """租户已停用、已到期、不存在、未就绪或库校验失败时抛出的不可重试错误。"""

    def __init__(
        self,
        message: str,
        *,
        reason: TenantUnavailableReason | None = None,
        failure_reason: TenantTaskFailureReason = TenantTaskFailureReason.TENANT_UNAVAILABLE,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.failure_reason = failure_reason


def resolve_controlled_failure_reason(exc: BaseException, *, will_retry: bool) -> str | None:
    """仅对白名单受控租户任务异常返回固定中文原因，绝不透传任意异常 str(exc) 或任务载荷。"""
    if isinstance(exc, TenantTaskMaintenanceError):
        return (
            TenantTaskFailureReason.MAINTENANCE_RETRYING.value
            if will_retry
            else TenantTaskFailureReason.MAINTENANCE_RETRIES_EXHAUSTED.value
        )
    if isinstance(exc, TenantTaskUnavailableError):
        if isinstance(exc.failure_reason, TenantTaskFailureReason):
            return exc.failure_reason.value
        return TenantTaskFailureReason.TENANT_UNAVAILABLE.value
    return None


@dataclass(frozen=True)
class TaskRuntimeContext:
    """worker 进程内共享的平台库会话工厂、租户连接池、文件与备份根目录、密钥盒与运行环境上下文。"""

    platform_session_factory: async_sessionmaker[AsyncSession]
    engine_pool: TenantEnginePool | None = None
    file_storage_root: Path | None = None
    platform_database_url: str | None = None
    migration_database_url: str | None = None
    backup_root: Path | None = None
    secret_box: SecretBox | None = None
    app_env: AppEnv | None = None


_CURRENT_TASK_RUNTIME: ContextVar[TaskRuntimeContext | None] = ContextVar(
    "task_runtime_context",
    default=None,
)


def get_current_task_runtime() -> TaskRuntimeContext | None:
    """获取当前任务执行上下文绑定的平台库会话工厂与租户连接池。"""
    return _CURRENT_TASK_RUNTIME.get()


@contextmanager
def bind_task_runtime(runtime: TaskRuntimeContext) -> Generator[None]:
    """在当前异步上下文绑定任务运行依赖，退出时自动恢复原上下文。"""
    token = _CURRENT_TASK_RUNTIME.set(runtime)
    try:
        yield
    finally:
        _CURRENT_TASK_RUNTIME.reset(token)


def _extract_unavailable_reason(exc: AppError) -> TenantUnavailableReason | None:
    if not isinstance(exc.detail, dict):
        return None
    raw_reason = exc.detail.get("reason")
    if not isinstance(raw_reason, str):
        return None
    try:
        return TenantUnavailableReason(raw_reason)
    except ValueError:
        return None


def _translate_tenant_access_error(exc: AppError) -> TaskError:
    """将 open_tenant_session 抛出的 AppError 映射为白名单受控中文任务异常。"""
    if exc.code is ErrorCode.TENANT_MAINTENANCE:
        return TenantTaskMaintenanceError("租户处于维护中，无法执行租户任务")

    if exc.code is ErrorCode.TENANT_UNAVAILABLE:
        reason = _extract_unavailable_reason(exc)
        if reason is TenantUnavailableReason.DISABLED:
            return TenantTaskUnavailableError(
                TenantTaskFailureReason.TENANT_DISABLED.value,
                reason=reason,
                failure_reason=TenantTaskFailureReason.TENANT_DISABLED,
            )
        if reason is TenantUnavailableReason.EXPIRED:
            return TenantTaskUnavailableError(
                TenantTaskFailureReason.TENANT_EXPIRED.value,
                reason=reason,
                failure_reason=TenantTaskFailureReason.TENANT_EXPIRED,
            )
        if reason is TenantUnavailableReason.NOT_FOUND:
            return TenantTaskUnavailableError(
                TenantTaskFailureReason.TENANT_NOT_FOUND.value,
                reason=reason,
                failure_reason=TenantTaskFailureReason.TENANT_NOT_FOUND,
            )
        if reason is TenantUnavailableReason.NOT_READY:
            return TenantTaskUnavailableError(
                TenantTaskFailureReason.TENANT_NOT_READY.value,
                reason=reason,
                failure_reason=TenantTaskFailureReason.TENANT_NOT_READY,
            )
        return TenantTaskUnavailableError(
            TenantTaskFailureReason.TENANT_UNAVAILABLE.value,
            reason=reason,
            failure_reason=TenantTaskFailureReason.TENANT_UNAVAILABLE,
        )

    return TenantTaskUnavailableError(
        TenantTaskFailureReason.TENANT_DATABASE_VERIFICATION_FAILED.value,
        reason=None,
        failure_reason=TenantTaskFailureReason.TENANT_DATABASE_VERIFICATION_FAILED,
    )
