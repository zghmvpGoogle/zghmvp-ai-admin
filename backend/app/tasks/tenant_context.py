"""租户任务执行辅助原语：执行前核对租户状态与库版本，按状态决定重试、立即失败或提交租户库会话。"""

from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError, ErrorCode
from app.tasks.registry import TaskError, TaskNonRetryableError, TaskPayload
from app.tenancy import TenantEnginePool, TenantUnavailableReason, open_tenant_session


class TenantTaskPayload(TaskPayload):
    """带租户编号的任务参数基类：供后续租户业务任务继承。"""

    tenant_id: UUID = Field(description="目标租户编号")


class TenantTaskMaintenanceError(TaskError):
    """租户处于维护中（含库版本落后）时抛出的可重试错误；重试用尽后作为中文失败原因暴露。"""


class TenantTaskUnavailableError(TaskNonRetryableError):
    """租户已停用、已到期、不存在、未就绪或库校验失败时抛出的不可重试错误。"""

    def __init__(self, message: str, *, reason: TenantUnavailableReason | None = None) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class TaskRuntimeContext:
    """worker 进程内共享的平台库会话工厂与租户连接池上下文。"""

    platform_session_factory: async_sessionmaker[AsyncSession]
    engine_pool: TenantEnginePool | None = None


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
    """将 S2-T4 open_tenant_session 抛出的 AppError 映射为清晰中文、无敏感信息的任务异常。"""
    if exc.code is ErrorCode.TENANT_MAINTENANCE:
        return TenantTaskMaintenanceError("租户处于维护中，无法执行租户任务")

    if exc.code is ErrorCode.TENANT_UNAVAILABLE:
        reason = _extract_unavailable_reason(exc)
        if reason is TenantUnavailableReason.DISABLED:
            return TenantTaskUnavailableError("租户已停用，无法执行租户任务", reason=reason)
        if reason is TenantUnavailableReason.EXPIRED:
            return TenantTaskUnavailableError("租户已到期，无法执行租户任务", reason=reason)
        if reason is TenantUnavailableReason.NOT_FOUND:
            return TenantTaskUnavailableError("租户不存在，无法执行租户任务", reason=reason)
        if reason is TenantUnavailableReason.NOT_READY:
            safe_msg = exc.message if exc.message else "租户尚未就绪，无法执行租户任务"
            return TenantTaskUnavailableError(safe_msg, reason=reason)
        return TenantTaskUnavailableError("租户当前不可用，无法执行租户任务", reason=reason)

    return TenantTaskUnavailableError("租户库校验失败，无法执行租户任务", reason=None)


def _resolve_runtime_dependencies(
    platform_session_factory: async_sessionmaker[AsyncSession] | None,
    engine_pool: TenantEnginePool | None,
) -> tuple[async_sessionmaker[AsyncSession], TenantEnginePool | None]:
    runtime = _CURRENT_TASK_RUNTIME.get()
    resolved_factory = (
        platform_session_factory
        if platform_session_factory is not None
        else (runtime.platform_session_factory if runtime is not None else None)
    )
    if resolved_factory is None:
        raise RuntimeError("任务运行上下文未绑定平台库会话工厂")
    resolved_pool = engine_pool if engine_pool is not None else (runtime.engine_pool if runtime is not None else None)
    return resolved_factory, resolved_pool


@asynccontextmanager
async def open_tenant_task_session(
    tenant_id: UUID,
    *,
    platform_session_factory: async_sessionmaker[AsyncSession] | None = None,
    engine_pool: TenantEnginePool | None = None,
    auto_commit: bool = True,
) -> AsyncGenerator[AsyncSession]:
    """为租户任务打开经状态与库版本核对的租户库 AsyncSession。

    - 租户维护中：抛出可重试的 TenantTaskMaintenanceError，由 Procrastinate 按任务声明重试；
    - 租户停用 / 到期 / 不存在 / 未就绪 / 库校验失败：抛出不可重试的 TenantTaskUnavailableError，立即失败；
    - 租户已就绪：提供租户库会话并在正常退出时自动提交，异常时回滚。
    """
    resolved_factory, resolved_pool = _resolve_runtime_dependencies(platform_session_factory, engine_pool)

    async with AsyncExitStack() as stack:
        platform_session = await stack.enter_async_context(resolved_factory())
        try:
            tenant_session = await stack.enter_async_context(
                open_tenant_session(
                    tenant_id,
                    platform_session=platform_session,
                    engine_pool=resolved_pool,
                )
            )
        except AppError as exc:
            raise _translate_tenant_access_error(exc) from None

        if platform_session.in_transaction():
            await platform_session.rollback()

        try:
            yield tenant_session
        except BaseException:
            if tenant_session.in_transaction():
                await tenant_session.rollback()
            raise
        else:
            if auto_commit and tenant_session.in_transaction():
                await tenant_session.commit()


async def run_tenant_task_context[T](
    tenant_id: UUID,
    body: Callable[[AsyncSession], Awaitable[T]],
    *,
    platform_session_factory: async_sessionmaker[AsyncSession] | None = None,
    engine_pool: TenantEnginePool | None = None,
) -> T:
    """在已核对状态与库版本的租户库会话内执行任务体并提交。"""
    async with open_tenant_task_session(
        tenant_id,
        platform_session_factory=platform_session_factory,
        engine_pool=engine_pool,
        auto_commit=True,
    ) as tenant_session:
        return await body(tenant_session)
