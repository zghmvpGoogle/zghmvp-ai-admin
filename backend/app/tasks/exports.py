"""正式导出异步生成任务薄封装：仅解析运行上下文并委托 app.modules.exports.service 执行（不自动重试）。"""

from pathlib import Path

# 导入员工与考核模块以触发 users.employees 与 assessments.results 导出数据源注册
import app.modules.assessments.service as _assessments_service  # noqa: F401
import app.modules.users.service as _users_service  # noqa: F401
from app.core.errors import AppError
from app.core.settings import load_settings
from app.modules.exports import service as exports_service
from app.modules.exports.schemas import EXPORT_GENERATE_TASK_NAME, ExportGeneratePayload
from app.tasks.contracts import EXPORT_GENERATE_CONTRACT
from app.tasks.registry import NO_RETRY, register_task
from app.tasks.tenant_context import (
    TenantTaskMaintenanceError,
    TenantTaskUnavailableError,
    _translate_tenant_access_error,
    get_current_task_runtime,
)


def _resolve_storage_root(runtime_root: Path | None) -> Path:
    if runtime_root is not None:
        return runtime_root
    return load_settings().file_storage_root


@register_task(
    name=EXPORT_GENERATE_CONTRACT.name,
    payload_models=EXPORT_GENERATE_CONTRACT.payload_models,
    retry_policy=NO_RETRY,
    queue=EXPORT_GENERATE_CONTRACT.queue,
)
async def run_export_generate_task(payload: ExportGeneratePayload) -> bool:
    """执行正式导出异步生成任务（不自动重试；租户不可用/维护按受控异常分类记录）。"""
    runtime = get_current_task_runtime()
    if runtime is None:
        raise RuntimeError("导出任务运行上下文未初始化")
    storage_root = _resolve_storage_root(runtime.file_storage_root)
    try:
        return await exports_service.execute_export_generate_task(
            platform_session_factory=runtime.platform_session_factory,
            payload=payload,
            storage_root=storage_root,
            engine_pool=runtime.engine_pool,
        )
    except TenantTaskMaintenanceError, TenantTaskUnavailableError:
        raise
    except AppError as exc:
        raise _translate_tenant_access_error(exc) from None


__all__ = ["EXPORT_GENERATE_TASK_NAME", "run_export_generate_task"]
