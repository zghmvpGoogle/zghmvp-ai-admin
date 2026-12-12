"""租户数据集管理。"""

from uuid import UUID

from fastapi import APIRouter, Query

from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import ANALYSIS_DATASET_MANAGE, ANALYSIS_DATASET_READ
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, SecretBoxDep, SettingsDep, TenantWriteSession
from app.core.openapi import contract_examples
from app.modules.analysis import service
from app.modules.analysis.schemas import DatasetChange, DatasetList, DatasetRename, DatasetSave

router = APIRouter(prefix="/tenant/analysis/datasets", tags=["analysis"])
_CHANGE = DatasetChange(id=UUID(int=1))


@router.get(
    "",
    operation_id="listAnalysisDatasets",
    summary="查看可用数据集与字段结构",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_READ),
    responses=contract_examples(DatasetList(items=[], can_manage=True)),
)
async def list_datasets(ctx: TenantContextDep, db: TenantWriteSession, platform: PlatformSessionDep) -> DatasetList:
    return await service.list_datasets(ctx, db, platform)


@router.post(
    "",
    operation_id="saveAnalysisDataset",
    summary="保存数据集与协作者",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(_CHANGE),
)
async def save_dataset(
    payload: DatasetSave,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> DatasetChange:
    return await service.save(ctx, db, platform, payload, box, settings, clock)


@router.patch(
    "/{dataset_id}",
    operation_id="renameAnalysisDataset",
    summary="编辑数据集名称",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_READ),
    responses=contract_examples(_CHANGE),
)
async def rename_dataset(
    dataset_id: UUID,
    payload: DatasetRename,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> DatasetChange:
    return await service.change(ctx, db, platform, dataset_id, payload.version, payload, clock)


@router.delete(
    "/{dataset_id}",
    operation_id="deleteAnalysisDataset",
    summary="删除数据集",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(_CHANGE),
)
async def delete_dataset(
    dataset_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    version: int = Query(ge=1),
) -> DatasetChange:
    return await service.change(ctx, db, platform, dataset_id, version, None, clock)
