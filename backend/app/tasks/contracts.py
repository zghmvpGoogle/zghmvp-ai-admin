"""平台任务契约集中登记处（仅登记任务名、参数版本映射与队列，不含具体任务执行体）。"""

from typing import Final

from app.modules.exports.schemas import EXPORT_GENERATE_TASK_NAME, ExportGeneratePayload
from app.modules.tenants.schemas import TENANT_PROVISION_TASK_NAME, TenantProvisionPayload
from app.tasks.registry import DEFAULT_QUEUE, DEFAULT_TASK_REGISTRY, TaskContract

# 租户 6 步开通任务契约（S2-T8 登记名与 v1 参数模型，S2-T9 挂载 6 步执行体）
TENANT_PROVISION_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=TENANT_PROVISION_TASK_NAME,
    payload_models={1: TenantProvisionPayload},
    queue=DEFAULT_QUEUE,
)

# 正式导出异步生成任务契约（S3A-M5 / #56）
EXPORT_GENERATE_CONTRACT: Final[TaskContract] = DEFAULT_TASK_REGISTRY.register_contract(
    name=EXPORT_GENERATE_TASK_NAME,
    payload_models={1: ExportGeneratePayload},
    queue=DEFAULT_QUEUE,
)

__all__ = [
    "EXPORT_GENERATE_CONTRACT",
    "EXPORT_GENERATE_TASK_NAME",
    "TENANT_PROVISION_CONTRACT",
    "TENANT_PROVISION_TASK_NAME",
    "ExportGeneratePayload",
    "TenantProvisionPayload",
]
