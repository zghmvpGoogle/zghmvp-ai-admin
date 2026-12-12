"""租户数据集、画布与分析配方。"""

from uuid import UUID

from fastapi import APIRouter, Query

from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, SecretBoxDep, SettingsDep, TenantWriteSession
from app.core.openapi import contract_examples
from app.modules.analysis import schemas as dto
from app.modules.analysis import service
from app.modules.analysis.schemas import DatasetChange, DatasetList, DatasetRename, DatasetSave

router = APIRouter(prefix="/tenant/analysis", tags=["analysis"])
_CHANGE = DatasetChange(id=UUID(int=1))


@router.get(
    "/datasets",
    operation_id="listAnalysisDatasets",
    summary="查看可用数据集与字段结构",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_READ),
    responses=contract_examples(DatasetList(items=[], can_manage=True)),
)
async def list_datasets(ctx: TenantContextDep, db: TenantWriteSession, platform: PlatformSessionDep) -> DatasetList:
    return await service.list_datasets(ctx, db, platform)


@router.post(
    "/datasets",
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
    "/datasets/{dataset_id}",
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
    "/datasets/{dataset_id}",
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


@router.get(
    "/node-types",
    operation_id="listAnalysisNodeTypes",
    summary="查看分析节点目录与配置结构",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(service.NODE_TYPES_EXAMPLE),
)
async def list_node_types(ctx: TenantContextDep) -> dto.NodeTypes:
    return service.node_types(ctx)


_CANVAS_CHANGE = dto.CanvasChange(id=UUID(int=1), version=1)


@router.get(
    "/canvases",
    operation_id="listAnalysisCanvases",
    summary="查看画布与配方",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(dto.CanvasList(items=[])),
)
async def list_canvases(ctx: TenantContextDep, db: TenantWriteSession, platform: PlatformSessionDep) -> dto.CanvasList:
    return await service.canvases(ctx, db, platform)


@router.get(
    "/canvases/{canvas_id}",
    operation_id="getAnalysisCanvas",
    summary="查看画布定义和协作者",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(
        dto.CanvasItem.model_validate(
            {
                "id": UUID(int=1),
                "version": 1,
                "name": "部门分析",
                "updated_at": "2026-12-12T00:00:00Z",
                "definition": {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": UUID(int=2)}}
                    ],
                    "edges": [],
                },
                "grants": [],
                "can_edit": True,
                "is_owner": True,
                "confirmations": {},
            }
        )
    ),
)
async def get_canvas(
    canvas_id: UUID, ctx: TenantContextDep, db: TenantWriteSession, platform: PlatformSessionDep
) -> dto.CanvasItem:
    return await service.get_canvas(ctx, db, platform, canvas_id)


@router.post(
    "/canvases",
    operation_id="saveAnalysisCanvas",
    summary="保存画布或配方",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_CANVAS_CHANGE),
)
async def save_canvas(
    payload: dto.CanvasSave,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.CanvasChange:
    return await service.save_canvas(ctx, db, platform, payload, box, settings, clock)


@router.delete(
    "/canvases/{canvas_id}",
    operation_id="deleteAnalysisCanvas",
    summary="删除画布或配方",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_CANVAS_CHANGE),
)
async def delete_canvas(
    canvas_id: UUID,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    version: int = Query(ge=1),
) -> dto.CanvasChange:
    return await service.modify_canvas(ctx, db, platform, canvas_id, dto.CanvasVersion(version=version), clock)


@router.put(
    "/canvases/{canvas_id}/grants",
    operation_id="grantAnalysisCanvas",
    summary="设置画布协作者",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_CANVAS_CHANGE),
)
async def grant_canvas(
    canvas_id: UUID,
    payload: dto.CanvasGrantSave,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.CanvasChange:
    return await service.modify_canvas(ctx, db, platform, canvas_id, payload, clock)


@router.post(
    "/canvases/{canvas_id}/python-nodes/{node_id}/confirm",
    operation_id="confirmAnalysisPython",
    summary="确认画布代码摘要",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_PYTHON_AUTHOR),
    responses=contract_examples(_CANVAS_CHANGE),
)
async def confirm_python(
    canvas_id: UUID,
    node_id: dto.Identifier,
    payload: dto.Confirmation,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.CanvasChange:
    return await service.modify_canvas(ctx, db, platform, canvas_id, payload, clock, node_id)


@router.post(
    "/canvases/{canvas_id}/schema",
    operation_id="deriveAnalysisSchema",
    summary="推导节点列结构",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(dto.AnalysisResult(nodes=[])),
)
async def schema_canvas(
    canvas_id: UUID,
    payload: dto.Run,
    box: SecretBoxDep,
    settings: SettingsDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.AnalysisResult:
    return await service.run_canvas(ctx, db, platform, canvas_id, payload, box, settings, schema_only=True)


@router.post(
    "/canvases/{canvas_id}/execute",
    operation_id="executeAnalysisCanvas",
    summary="运行画布或配方",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(dto.AnalysisResult(nodes=[])),
)
async def execute_canvas(
    canvas_id: UUID,
    payload: dto.Run,
    box: SecretBoxDep,
    settings: SettingsDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.AnalysisResult:
    return await service.run_canvas(ctx, db, platform, canvas_id, payload, box, settings, schema_only=False)
