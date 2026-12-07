"""租户 6 步可续跑开通任务薄封装（仅调用 tenants.service 编排函数，不直接操作业务表）。"""

from app.modules.tenants import service as tenants_service
from app.modules.tenants.schemas import TENANT_PROVISION_TASK_NAME, TenantProvisionPayload
from app.tasks.contracts import TENANT_PROVISION_CONTRACT
from app.tasks.registry import NO_RETRY, register_task
from app.tasks.tenant_context import get_current_task_runtime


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


__all__ = [
    "TENANT_PROVISION_TASK_NAME",
    "tenant_provision_task",
]
