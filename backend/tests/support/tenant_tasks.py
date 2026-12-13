"""合成任务复用真实的租户库检查、配置加载与任务错误转换。"""

from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config_store import ensure_tenant_config_loaded
from app.core.errors import AppError
from app.tasks.tenant_context import _translate_tenant_access_error, get_current_task_runtime
from app.tenancy import open_tenant_session


@asynccontextmanager
async def open_tenant_task_session(tenant_id: UUID) -> AsyncGenerator[AsyncSession]:
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("任务运行上下文未绑定平台库会话工厂")
    async with AsyncExitStack() as stack:
        platform_session = await stack.enter_async_context(runtime.platform_session_factory())
        try:
            tenant_session = await stack.enter_async_context(
                open_tenant_session(
                    tenant_id,
                    platform_session=platform_session,
                    engine_pool=runtime.engine_pool,
                )
            )
        except AppError as exc:
            raise _translate_tenant_access_error(exc) from None

        if platform_session.in_transaction():
            await platform_session.rollback()

        await ensure_tenant_config_loaded(tenant_id, tenant_session=tenant_session)
        if tenant_session.in_transaction():
            await tenant_session.rollback()

        try:
            yield tenant_session
        except BaseException:
            if tenant_session.in_transaction():
                await tenant_session.rollback()
            raise
        else:
            if tenant_session.in_transaction():
                await tenant_session.commit()


async def run_tenant_task_context[T](tenant_id: UUID, body: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async with open_tenant_task_session(tenant_id) as tenant_session:
        return await body(tenant_session)
