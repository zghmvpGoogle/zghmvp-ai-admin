"""租户 6 步可续跑开通任务薄封装（仅调用 tenants.service 编排函数，不直接操作业务表）。"""

from app.modules.tenants import service as tenants_service
from app.modules.tenants.schemas import (
    TENANT_DROP_DATABASE_TASK_NAME,
    TENANT_PROVISION_TASK_NAME,
    TenantDropDatabasePayload,
    TenantProvisionPayload,
)
from app.tasks.contracts import TENANT_DROP_DATABASE_CONTRACT, TENANT_PROVISION_CONTRACT
from app.tasks.registry import NO_RETRY, TaskRetryPolicy, register_task
from app.tasks.tenant_context import get_current_task_runtime

_TENANT_DROP_DB_RETRY = TaskRetryPolicy(max_retries=3, wait_seconds=2, exponential_wait_seconds=2)


@register_task(
    name=TENANT_PROVISION_CONTRACT.name,
    payload_models=TENANT_PROVISION_CONTRACT.payload_models,
    retry_policy=NO_RETRY,
    queue=TENANT_PROVISION_CONTRACT.queue,
)
async def tenant_provision_task(payload: TenantProvisionPayload) -> None:
    """消费平台队列 tenants.provision 作业并委托 tenants.service 执行 6 步可续跑开通。"""
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("任务运行上下文未绑定平台库会话工厂，无法执行租户开通任务")
    await tenants_service.execute_tenant_provisioning(
        payload=payload,
        platform_session_factory=runtime.platform_session_factory,
        engine_pool=runtime.engine_pool,
        migration_database_url=runtime.migration_database_url,
    )


@register_task(
    name=TENANT_DROP_DATABASE_CONTRACT.name,
    payload_models=TENANT_DROP_DATABASE_CONTRACT.payload_models,
    retry_policy=_TENANT_DROP_DB_RETRY,
    queue=TENANT_DROP_DATABASE_CONTRACT.queue,
)
async def tenant_drop_database_task(payload: TenantDropDatabasePayload) -> None:
    """消费平台队列 tenants.drop_database 作业并由具备迁移凭据的 worker 核验库身份标记后物理删库。"""
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("任务运行上下文未绑定平台库会话工厂，无法执行租户数据库清理任务")
    if runtime.file_storage_root is None:
        raise RuntimeError("任务运行上下文未绑定文件存储根目录，无法执行租户数据库清理任务")
    await tenants_service.execute_tenant_database_drop(
        payload=payload,
        platform_session_factory=runtime.platform_session_factory,
        storage_root=runtime.file_storage_root,
        engine_pool=runtime.engine_pool,
        migration_database_url=runtime.migration_database_url,
    )


__all__ = [
    "TENANT_DROP_DATABASE_TASK_NAME",
    "TENANT_PROVISION_TASK_NAME",
    "tenant_drop_database_task",
    "tenant_provision_task",
]
