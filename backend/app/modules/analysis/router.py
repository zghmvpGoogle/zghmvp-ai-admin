"""租户数据集、画布与分析配方。"""

import logging
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response, WebSocket
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.ai_deps import AiInnerModelBuilderDep
from app.core.deps import PlatformEngineDep, PlatformSessionDep, SecretBoxDep, SettingsDep, TenantWriteSession
from app.core.errors import AppError, ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.core.request_id import get_client_ip
from app.modules.analysis import schemas as dto
from app.modules.analysis import service
from app.modules.analysis.schemas import (
    AnalysisDerivedRefreshMode,
    AnalysisReportMode,
    AnalysisRuleKind,
    DatasetChange,
    DatasetList,
    DatasetRename,
    DatasetSave,
)
from app.modules.analysis.schemas import (
    governance_schemas as gov,
)
from app.modules.analysis.schemas import (
    p2_assets as p2,
)
from app.modules.analysis.schemas import (
    p2_deliverables as p2d,
)
from app.modules.analysis.schemas import (
    p3_autonomous as p3a,
)
from app.modules.analysis.schemas import (
    p3_cache as p3c,
)
from app.modules.analysis.schemas import (
    p3_schedules as p3s,
)
from app.modules.analysis.schemas import (
    p4_collab as p4c,
)
from app.modules.analysis.schemas import (
    p4_quotas as p4q,
)
from app.modules.analysis.schemas import (
    p4_shares as p4s,
)

router = APIRouter(prefix="/tenant/analysis", tags=["analysis"])
public_router = APIRouter(prefix="/public/analysis-shares", tags=["analysis"])
ws_router = APIRouter(prefix="/api/v1/tenant/analysis")
logger = logging.getLogger(__name__)
_CHANGE = DatasetChange(id=UUID(int=1))


@router.post(
    "/proposals/{conversation_id}",
    operation_id="reviewAnalysisProposal",
    summary="核对本人画布提案并记录决定",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(dto.ProposalReview(proposal_id=UUID(int=1), state="expired", operation_count=2)),
)
async def review_proposal(
    conversation_id: UUID,
    payload: dto.ProposalRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> dto.ProposalReview:
    return await service.review_proposal(ctx, db, platform, conversation_id, payload, box, settings, clock)


@router.get(
    "/datasets",
    operation_id="listAnalysisDatasets",
    summary="查看可用数据集与字段结构",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_READ),
    responses=contract_examples(DatasetList(items=[], can_manage=True)),
)
async def list_datasets(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    project_id: UUID | None = None,
    standalone_only: bool = False,
    manage_view: bool = False,
) -> DatasetList:
    return await service.list_datasets(
        ctx, db, platform, project_id=project_id, standalone_only=standalone_only, manage_view=manage_view
    )


@router.get(
    "/datasets/{dataset_id}/policies",
    operation_id="listAnalysisDatasetPolicies",
    summary="查看数据集五级授权策略",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(
        dto.DatasetPolicyList(
            dataset_id=UUID(int=1),
            version=1,
            scope_migration_status=dto.DatasetScopeMigrationStatus.NOT_APPLICABLE,
            items=[],
        )
    ),
)
async def list_dataset_policies(
    dataset_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.DatasetPolicyList:
    return await service.list_dataset_policies(ctx, db, platform, dataset_id)


@router.put(
    "/datasets/{dataset_id}/policies",
    operation_id="replaceAnalysisDatasetPolicies",
    summary="替换数据集五级授权策略（含行级业务范围、字段策略与模型访问档位）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(_CHANGE),
)
async def replace_dataset_policies(
    dataset_id: UUID,
    payload: dto.DatasetPolicyReplace,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> DatasetChange:
    return await service.replace_dataset_policies(ctx, db, platform, dataset_id, payload, clock)


_PROJECT_CHANGE = dto.AnalysisProjectChange(id=UUID(int=1), version=1)


@router.get(
    "/projects",
    operation_id="listAnalysisProjects",
    summary="查看我参与的分析项目",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(dto.AnalysisProjectList(items=[], can_create=True)),
)
async def list_projects(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.AnalysisProjectList:
    return await service.list_projects(ctx, db, platform)


@router.post(
    "/projects",
    operation_id="createAnalysisProject",
    summary="创建分析项目并配置初始成员角色",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_PROJECT_CHANGE),
)
async def create_project(
    payload: dto.AnalysisProjectCreate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> dto.AnalysisProjectChange:
    return await service.create_project(ctx, db, platform, payload, clock)


@router.get(
    "/projects/{project_id}",
    operation_id="getAnalysisProject",
    summary="查看单个分析项目详情与成员列表",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(
        dto.AnalysisProjectItem.model_validate(
            {
                "id": UUID(int=1, version=4),
                "name": "市场价格分析",
                "description": None,
                "status": "active",
                "version": 1,
                "my_role": "owner",
                "can_edit": True,
                "can_manage_members": True,
                "members": [],
                "created_at": "2026-12-15T00:00:00Z",
                "updated_at": "2026-12-15T00:00:00Z",
            }
        )
    ),
)
async def get_project(
    project_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.AnalysisProjectItem:
    return await service.get_project(ctx, db, platform, project_id)


@router.patch(
    "/projects/{project_id}",
    operation_id="updateAnalysisProject",
    summary="修改分析项目名称、说明或归档状态",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_PROJECT_CHANGE),
)
async def update_project(
    project_id: UUID,
    payload: dto.AnalysisProjectUpdate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> dto.AnalysisProjectChange:
    return await service.update_project(ctx, db, platform, project_id, payload, clock)


@router.put(
    "/projects/{project_id}/members",
    operation_id="replaceAnalysisProjectMembers",
    summary="替换分析项目成员与角色",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_PROJECT_CHANGE),
)
async def replace_project_members(
    project_id: UUID,
    payload: dto.AnalysisProjectMembersReplace,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> dto.AnalysisProjectChange:
    return await service.replace_project_members(ctx, db, platform, project_id, payload, clock)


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


_FILE_CHANGE = dto.FileDatasetChange(
    id=UUID(int=1),
    version=1,
    input_version=1,
    batch_id=UUID(int=2),
    batch_no=1,
    row_count=3,
    total_rows=3,
)
_BATCH_CHANGE = dto.FileBatchChange(
    dataset_id=UUID(int=1),
    version=2,
    input_version=2,
    batch_id=UUID(int=3),
    batch_no=2,
    row_count=2,
    total_rows=5,
)


@router.post(
    "/datasets/file",
    operation_id="createAnalysisFileDataset",
    summary="显式保存上传文件为持久化可复用文件数据集",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(_FILE_CHANGE),
)
async def create_file_dataset(
    request: Request,
    payload: dto.FileDatasetCreate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> dto.FileDatasetChange:
    return await service.create_file_dataset(
        ctx,
        db,
        platform,
        payload,
        settings,
        service.analysis_limits(ctx),
        clock,
        request.is_disconnected,
    )


@router.get(
    "/datasets/{dataset_id}/batches",
    operation_id="listAnalysisDatasetBatches",
    summary="查看持久化文件数据集的批次与输入版本",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_READ),
    responses=contract_examples(
        dto.FileBatchList(dataset_id=UUID(int=1), dataset_version=1, input_version=1, total_rows=0, items=[])
    ),
)
async def list_dataset_batches(
    dataset_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    project_id: UUID | None = None,
) -> dto.FileBatchList:
    return await service.list_dataset_batches(ctx, db, platform, dataset_id, project_id=project_id)


@router.post(
    "/datasets/{dataset_id}/batches",
    operation_id="appendAnalysisDatasetBatch",
    summary="向持久化文件数据集追加批次（含结构与重复内容冲突校验）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(_BATCH_CHANGE),
)
async def append_dataset_batch(
    request: Request,
    dataset_id: UUID,
    payload: dto.FileBatchAppend,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> dto.FileBatchChange:
    return await service.append_dataset_batch(
        ctx,
        db,
        platform,
        dataset_id,
        payload,
        settings,
        service.analysis_limits(ctx),
        clock,
        request.is_disconnected,
    )


@router.delete(
    "/datasets/{dataset_id}/batches/{batch_id}",
    operation_id="deleteAnalysisDatasetBatch",
    summary="删除持久化文件数据集中的指定批次并释放底层文件",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(_BATCH_CHANGE),
)
async def delete_dataset_batch(
    dataset_id: UUID,
    batch_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    version: int = Query(ge=1),
) -> dto.FileBatchChange:
    return await service.delete_dataset_batch(ctx, db, platform, dataset_id, batch_id, version, clock)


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
async def list_canvases(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> dto.CanvasList:
    return await service.canvases(ctx, db, platform, project_id=project_id, standalone_only=standalone_only)


@router.get(
    "/canvases/{canvas_id}",
    operation_id="getAnalysisCanvas",
    summary="查看画布定义和协作者",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(
        dto.CanvasItem.model_validate(
            {
                "id": UUID(int=1, version=4),
                "version": 1,
                "name": "部门分析",
                "updated_at": "2026-12-12T00:00:00Z",
                "definition": {
                    "schema_version": 2,
                    "nodes": [
                        {
                            "id": "root",
                            "type": "dataset",
                            "config_version": 1,
                            "config": {"dataset_id": UUID(int=2, version=4)},
                        }
                    ],
                    "edges": [],
                },
                "share_count": 0,
                "can_edit": True,
                "is_owner": True,
                "can_interact": True,
                "can_run": True,
                "can_export": True,
                "can_reshare": True,
                "confirmations": {},
                "python_provenance": {},
            }
        )
    ),
)
async def get_canvas(
    canvas_id: UUID, ctx: TenantContextDep, db: TenantWriteSession, platform: PlatformSessionDep
) -> dto.CanvasItem:
    return await service.get_canvas(ctx, db, platform, canvas_id)


@router.get(
    "/canvases/{canvas_id}/runs",
    operation_id="listAnalysisCanvasRuns",
    summary="查看本人近期画布运行历史元数据",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(dto.CanvasRunHistory(items=[])),
)
async def list_canvas_runs(
    canvas_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    limit: int = Query(default=20, ge=1, le=50),
) -> dto.CanvasRunHistory:
    return await service.list_canvas_runs(ctx, db, platform, canvas_id, limit=limit)


_COMMENT_EXAMPLE = dto.AnalysisNodeCommentItem.model_validate(
    {
        "id": UUID(int=1, version=4),
        "canvas_id": UUID(int=2, version=4),
        "node_id": "root",
        "author_employee_id": UUID(int=3, version=4),
        "author_name": "张三",
        "body": "请核对华东一城去重口径",
        "resolved": False,
        "resolved_at": None,
        "resolved_by_employee_id": None,
        "resolved_by_name": None,
        "can_resolve": True,
        "can_delete": True,
        "created_at": "2026-12-15T00:00:00Z",
        "updated_at": "2026-12-15T00:00:00Z",
    }
)


@router.get(
    "/canvases/{canvas_id}/comments",
    operation_id="listAnalysisNodeComments",
    summary="查看画布节点协作评论",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(
        dto.AnalysisNodeCommentList(
            canvas_id=UUID(int=2, version=4),
            items=[],
            counts_by_node={},
            unresolved_counts_by_node={},
            can_comment=True,
        )
    ),
)
async def list_node_comments(
    canvas_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    node_id: dto.Identifier | None = None,
    include_resolved: bool = True,
) -> dto.AnalysisNodeCommentList:
    return await service.list_node_comments(
        ctx, db, platform, canvas_id, node_id=node_id, include_resolved=include_resolved
    )


@router.post(
    "/canvases/{canvas_id}/comments",
    operation_id="createAnalysisNodeComment",
    summary="发表画布节点评论",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_COMMENT_EXAMPLE),
)
async def create_node_comment(
    canvas_id: UUID,
    payload: dto.AnalysisNodeCommentCreate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    platform_engine: PlatformEngineDep,
    clock: ClockDep,
) -> dto.AnalysisNodeCommentItem:
    return await service.create_node_comment(
        ctx, db, platform, canvas_id, payload, clock, platform_engine=platform_engine
    )


@router.patch(
    "/canvases/{canvas_id}/comments/{comment_id}",
    operation_id="updateAnalysisNodeComment",
    summary="标记画布节点评论为已解决或重新打开",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_COMMENT_EXAMPLE),
)
async def update_node_comment(
    canvas_id: UUID,
    comment_id: UUID,
    payload: dto.AnalysisNodeCommentUpdate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> dto.AnalysisNodeCommentItem:
    return await service.resolve_node_comment(ctx, db, platform, canvas_id, comment_id, payload, clock)


@router.delete(
    "/canvases/{canvas_id}/comments/{comment_id}",
    operation_id="deleteAnalysisNodeComment",
    summary="删除画布节点评论",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(
        dto.AnalysisNodeCommentDelete(id=UUID(int=1, version=4), canvas_id=UUID(int=2, version=4), node_id="root")
    ),
)
async def delete_node_comment(
    canvas_id: UUID,
    comment_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> dto.AnalysisNodeCommentDelete:
    return await service.delete_node_comment(ctx, db, platform, canvas_id, comment_id, clock)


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
    settings: SettingsDep,
    version: int = Query(ge=1),
) -> dto.CanvasChange:
    return await service.modify_canvas(
        ctx,
        db,
        platform,
        canvas_id,
        dto.CanvasVersion(version=version),
        clock,
        storage_root=settings.file_storage_root,
    )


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


_EMPTY = dto.DraftResponse(draft=None, revision=None, conflict=False, unavailable=False)


@router.get(
    "/draft",
    operation_id="getAnalysisDraft",
    summary="查看本人的工作副本，失去编辑权时仅返回丢弃所需的修订号",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_EMPTY),
)
async def get_draft(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    canvas_id: UUID | None = None,
    project_id: UUID | None = None,
) -> dto.DraftResponse:
    return await service.get_draft(ctx, db, platform, canvas_id, project_id=project_id)


@router.put(
    "/draft",
    operation_id="saveAnalysisDraft",
    summary="保存本人的工作副本",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_EMPTY),
)
async def save_draft(
    payload: dto.DraftWrite,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> dto.DraftResponse:
    return await service.save_draft(ctx, db, platform, clock, payload)


@router.delete(
    "/draft",
    operation_id="discardAnalysisDraft",
    summary="丢弃本人的指定工作副本",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_EMPTY),
)
async def discard_draft(
    revision: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    canvas_id: UUID | None = None,
    project_id: UUID | None = None,
) -> dto.DraftResponse:
    return await service.discard_draft(ctx, db, platform, clock, canvas_id, revision, project_id=project_id)


@router.post(
    "/draft/validate",
    operation_id="validateAnalysisDraft",
    summary="校验候选并推导可确定的端口结构",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(dto.DraftValidation(nodes=[], issues=[], sql_pending=[])),
)
async def validate_draft(
    payload: dto.DraftContent,
    box: SecretBoxDep,
    settings: SettingsDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.DraftValidation:
    return await service.validate_draft(ctx, db, platform, payload, box, settings)


def _inline_schema_defs(schema: dict[str, object]) -> dict[str, object]:
    """将 Pydantic 嵌套模型的 $defs 内联展开，供手写 openapi_extra.requestBody 生成合法 OpenAPI 契约。"""
    defs = schema.get("$defs")
    if not isinstance(defs, dict):
        return schema

    def resolve(node: object) -> object:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                name = ref.removeprefix("#/$defs/")
                if name in defs:
                    return resolve(defs[name])
            return {k: resolve(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    result = resolve(schema)
    return result if isinstance(result, dict) else schema


@router.post(
    "/excel/inspect",
    operation_id="inspectAnalysisExcel",
    summary="核对当次运行的本地表格结构与列配置",
    openapi_extra={
        **route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _inline_schema_defs(dto.ExcelInspection.model_json_schema())}},
        },
    },
    responses=contract_examples(dto.ExcelPreview(sheets=["Sheet1"], columns=[])),
)
async def inspect_excel(
    request: Request,
    response: Response,
    box: SecretBoxDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> dto.ExcelPreview:
    # 分块请求也必须在解析 JSON 前限长，禁止 multipart 临时落盘。
    body = bytearray()
    async for block in request.stream():
        if len(body) + len(block) > 2810000:
            raise AppError(ErrorCode.ANALYSIS_LIMIT, "请选择不超过 2 MiB 的工作簿")
        body.extend(block)
    try:
        payload = dto.ExcelInspection.model_validate_json(body)
    except ValidationError:
        raise AppError(ErrorCode.VALIDATION_FAILED, "请核对工作簿与映射参数") from None
    response.headers["Cache-Control"] = "no-store"
    return await service.inspect_excel(ctx, db, platform, payload, box, clock, request.is_disconnected)


_STATUS = dto.RunStatus(run_id=UUID(int=1), state="queued", nodes=[])


@router.get(
    "/runs/{run_id}",
    operation_id="getAnalysisRun",
    summary="查看本人分析节点运行状态",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_STATUS),
)
async def get_run(run_id: UUID, ctx: TenantContextDep, db: TenantWriteSession) -> dto.RunStatus:
    return await service.run_status(ctx, db, run_id, cancel=False)


@router.post(
    "/runs/{run_id}/cancel",
    operation_id="cancelAnalysisRun",
    summary="取消本人发起的分析",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_STATUS),
)
async def cancel_run(run_id: UUID, ctx: TenantContextDep, db: TenantWriteSession) -> dto.RunStatus:
    return await service.run_status(ctx, db, run_id, cancel=True)


def _run_responses(example: dto.AnalysisResult) -> dict[int | str, dict[str, object]]:
    responses = contract_examples(example)
    responses[200]["description"] = (
        "默认返回完整 JSON。Accept 为 application/x-ndjson 时，每行一个 JSON 对象，均含 run_id。"
        "port 帧含已复核的 node，done 帧含 status、candidate 和按拓扑顺序排列的 ports（node_id、port、evidence）。"
        "首帧前按 HTTP 错误处理，首帧后 error 帧含 status_code 与 error。仅 done 表示成功。"
    )
    responses[200]["content"] = {
        "application/json": {"example": example.model_dump(mode="json")},
        dto.RUN_STREAM_MEDIA_TYPE: {},
    }
    return responses


@router.post(
    "/draft/preview",
    operation_id="previewAnalysisDraft",
    summary="按端口预览通过校验的结构化候选",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=_run_responses(dto.DraftResult(nodes=[])),
    response_model=dto.DraftResult,
)
async def preview_draft(
    request: Request,
    payload: dto.DraftPreview,
    box: SecretBoxDep,
    settings: SettingsDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> dto.DraftResult | StreamingResponse:
    stream = service.run_stream(payload.run_id, request.headers.get("accept"))
    work = service.preview_draft(ctx, db, platform, payload, box, settings, clock, stream=stream)
    return await stream.open(work) if stream else await work


@router.post(
    "/canvases/{canvas_id}/schema",
    operation_id="deriveAnalysisSchema",
    summary="推导节点列结构",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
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
    clock: ClockDep,
) -> dto.AnalysisResult:
    return await service.run_canvas(ctx, db, platform, canvas_id, payload, box, settings, clock, schema_only=True)


@router.post(
    "/canvases/{canvas_id}/execute",
    operation_id="executeAnalysisCanvas",
    summary="运行画布或配方",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=_run_responses(dto.AnalysisResult(nodes=[])),
    response_model=dto.AnalysisResult,
)
async def execute_canvas(
    request: Request,
    canvas_id: UUID,
    payload: dto.Run,
    box: SecretBoxDep,
    settings: SettingsDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> dto.AnalysisResult | StreamingResponse:
    stream = service.run_stream(payload.run_id, request.headers.get("accept"))
    work = service.run_canvas(
        ctx, db, platform, canvas_id, payload, box, settings, clock, schema_only=False, stream=stream
    )
    return await stream.open(work) if stream else await work


_SAMPLE_NODE_DIFF_INSPECT = dto.NodeDiffInspectResponse(
    run_id=UUID(int=9, version=4),
    node_id="dedup_1",
    node_type="deduplicate",
    supported=True,
    protected_blocked=False,
    available_categories=["removed"],
    active_category="removed",
    counts={"removed": 1},
    columns={"order_id": "string", "brand": "string"},
    highlight_columns=["order_id"],
    page=1,
    page_size=20,
    total=1,
    snapshot_token="c" * 64,
    rows=[
        dto.NodeDiffRowItem(
            row_index=2,
            category="removed",
            reason="重复键 order_id 已被去重剔除",
            values={"order_id": "ORD-001", "brand": "华为"},
            changes=[],
        )
    ],
)


@router.post(
    "/canvases/inspect-node-diff",
    operation_id="inspectAnalysisNodeDiff",
    summary="对正式画布或个人草稿节点执行同次受控隔离逐行差异核查（分页快照一致校验，涉人零行外泄）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_NODE_DIFF_INSPECT),
)
async def inspect_node_diff(
    payload: dto.NodeDiffInspectRequest,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.NodeDiffInspectResponse:
    return await service.inspect_node_diff(ctx, db, platform, payload, box, settings, clock)


_SAMPLE_EXPORT_ITEM = dto.AnalysisExportItem.model_validate(
    {
        "id": UUID(int=1, version=4),
        "canvas_id": UUID(int=2, version=4),
        "project_id": None,
        "canvas_version": 1,
        "node_id": "agg",
        "port": "output",
        "export_format": "xlsx",
        "file_name": "市场价格分析_agg.xlsx",
        "file_size_bytes": 4096,
        "owner_account_id": UUID(int=3, version=4),
        "owner_employee_id": UUID(int=4, version=4),
        "run_id": UUID(int=5, version=4),
        "row_count": 3,
        "result_sha256": "a" * 64,
        "evidence": {
            "canvas_id": UUID(int=2, version=4),
            "canvas_name": "市场价格分析",
            "canvas_version": 1,
            "project_id": None,
            "node_id": "agg",
            "port": "output",
            "node_type": "aggregate",
            "is_recipe": False,
            "run_id": UUID(int=5, version=4),
            "export_format": "xlsx",
            "row_count": 3,
            "result_sha256": "a" * 64,
            "order_sensitive": False,
            "plan_sha256": "b" * 64,
            "parameters": {},
            "auth_policy_revision": 1,
            "platform_config_version": 1,
            "tenant_config_version": 1,
            "min_group_size": 5,
            "columns": {"city": "String", "avg_price": "Float64"},
            "dimensions": ["city"],
            "measures": ["avg_price"],
            "suppressed": False,
            "sources": [],
        },
        "created_at": "2026-12-15T00:00:00Z",
    }
)

_SAMPLE_VERIFY = dto.AnalysisExportVerifyResponse.model_validate(
    {
        "export_id": UUID(int=1, version=4),
        "verified": True,
        "status": "verified",
        "reason": "从当前源数据重算复核通过：行数、结果规范化哈希与核心数值指标均与导出证据完全一致",
        "hash_matched": True,
        "row_count_matched": True,
        "metrics_matched": True,
        "expected_row_count": 3,
        "recomputed_row_count": 3,
        "expected_result_sha256": "a" * 64,
        "recomputed_result_sha256": "a" * 64,
        "verified_at": "2026-12-15T00:00:00Z",
    }
)

_EXPORT_DOWNLOAD_RESPONSES: dict[int | str, dict[str, object]] = {
    200: {
        "description": (
            "经二次授权复核后的可复核分析导出文件流"
            "（.xlsx/.csv/.json/.parquet/.html/.md/画布 .json/.svg/.png/.pdf/.docx/.pptx）"
        ),
        "headers": {
            "Content-Disposition": {
                "description": "RFC 5987 中文附件下载头",
                "schema": {"type": "string"},
            }
        },
        "content": {
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"},
                "example": "UEsDBBQAAAAI",
            }
        },
    },
    401: {
        "model": ErrorResponse,
        "content": {
            "application/json": {
                "example": ErrorResponse(code=ErrorCode.AUTH_REQUIRED, message="请先登录").model_dump(mode="json")
            }
        },
    },
    403: {
        "model": ErrorResponse,
        "content": {
            "application/json": {
                "example": ErrorResponse(
                    code=ErrorCode.PERMISSION_DENIED,
                    message="依赖来源数据集的访问或导出授权已撤销，无法下载该导出文件",
                ).model_dump(mode="json")
            }
        },
    },
    404: {
        "model": ErrorResponse,
        "content": {
            "application/json": {
                "example": ErrorResponse(code=ErrorCode.NOT_FOUND, message="导出记录不存在").model_dump(mode="json")
            }
        },
    },
    409: {
        "model": ErrorResponse,
        "content": {
            "application/json": {
                "example": ErrorResponse(
                    code=ErrorCode.EXPORT_STALE,
                    message="导出依赖的数据集已变更或被删除，旧导出文件不可下载，请重新生成",
                ).model_dump(mode="json")
            }
        },
    },
}


@router.post(
    "/canvases/{canvas_id}/exports",
    operation_id="createAnalysisExport",
    summary="在服务端全量计算目标节点并生成多格式可复核导出（含表格、静态图与 PDF/Word/PPT）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_EXPORT_ITEM),
)
async def create_export(
    canvas_id: UUID,
    payload: dto.AnalysisExportCreate,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.AnalysisExportItem:
    return await service.create_analysis_export(ctx, db, platform, canvas_id, payload, box, settings, clock)


@router.get(
    "/exports",
    operation_id="listAnalysisExports",
    summary="列出当前用户可见的可复核分析导出记录与证据摘要",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(dto.AnalysisExportList(items=[_SAMPLE_EXPORT_ITEM])),
)
async def list_exports(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    canvas_id: UUID | None = None,
    project_id: UUID | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> dto.AnalysisExportList:
    return await service.list_analysis_exports(
        ctx, db, platform, canvas_id=canvas_id, project_id=project_id, limit=limit
    )


@router.get(
    "/exports/{export_id}/download",
    operation_id="downloadAnalysisExport",
    summary="二次复核当前授权、来源与字段策略并交付可复核分析导出文件",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=_EXPORT_DOWNLOAD_RESPONSES,
)
async def download_export(
    export_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> Response:
    return await service.download_analysis_export(
        ctx, db, platform, export_id=export_id, settings=settings, clock=clock
    )


@router.post(
    "/exports/{export_id}/verify",
    operation_id="verifyAnalysisExport",
    summary="按当前调用者实时权限从源数据重算复核导出结果一致性",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_VERIFY),
)
async def verify_export(
    export_id: UUID,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> dto.AnalysisExportVerifyResponse:
    return await service.verify_analysis_export(
        ctx, db, platform, export_id=export_id, box=box, settings=settings, clock=clock
    )


# ---------------------------------------------------------------------------
# 第二阶段：画布历史版本、版本化规则库、参数化子流程、派生数据集与血缘（P2-03）
# ---------------------------------------------------------------------------

_SAMPLE_TS = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
_SAMPLE_SHA = "a" * 64

_SAMPLE_CANVAS_VERSION = p2.CanvasVersionItem(
    id=UUID(int=11),
    canvas_id=UUID(int=1),
    version=2,
    name="华东渠道分析画布",
    note="升级品牌标准化规则至 v2",
    is_recipe=False,
    dataset_ids=[UUID(int=2)],
    rule_versions={str(UUID(int=21)): [2]},
    plan_sha256=_SAMPLE_SHA,
    restored_from_version=None,
    created_by=UUID(int=3),
    created_at=_SAMPLE_TS,
    is_current=True,
)
_SAMPLE_CANVAS_DIFF = p2.CanvasVersionDiff(
    canvas_id=UUID(int=1),
    from_version=1,
    to_version=2,
    plan_sha256_equal=False,
    from_plan_sha256="b" * 64,
    to_plan_sha256=_SAMPLE_SHA,
    name_changed=False,
    from_name="华东渠道分析画布",
    to_name="华东渠道分析画布",
    is_recipe_changed=False,
    summary="新增 0 个节点、移除 0 个节点、变更 1 个节点，规则版本变化 1 项",
)
_SAMPLE_CANVAS_ROLLBACK = p2.CanvasRollbackResult(
    canvas_id=UUID(int=1),
    from_version=2,
    new_version=3,
    restored_from_version=1,
    cleared_python_confirmations=False,
    plan_sha256="b" * 64,
)

_SAMPLE_RULE_ENTRY = p2.StandardizationRuleEntry(
    rule_id="brand_tmall",
    kind="value_mapping",
    source="TMall",
    target="天猫",
    case_sensitive=False,
    priority=10,
    note="统一渠道名称大小写",
)
_SAMPLE_RULE_ITEM = p2.RuleSetItem(
    id=UUID(int=21),
    project_id=None,
    name="渠道名称标准化规则",
    description="统一各外部渠道表中的渠道别称",
    rule_kind=AnalysisRuleKind.VALUE_MAPPING,
    latest_version=1,
    version=1,
    owner_employee_id=UUID(int=3),
    can_edit=True,
    latest_rules_sha256=_SAMPLE_SHA,
    latest_rules=[_SAMPLE_RULE_ENTRY],
    versions=[],
    created_at=_SAMPLE_TS,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_RULE_CHANGE = p2.RuleSetChange(id=UUID(int=21), version=1, latest_version=1, rules_sha256=_SAMPLE_SHA)
_SAMPLE_RULE_DIFF = p2.RuleVersionDiff(
    rule_set_id=UUID(int=21),
    rule_set_name="渠道名称标准化规则",
    from_version=1,
    to_version=2,
    rules_sha256_equal=False,
    from_rules_sha256="b" * 64,
    to_rules_sha256=_SAMPLE_SHA,
    impact_summary="新增 1 条规则，修改 0 条规则，移除 0 条规则",
)
_SAMPLE_RULE_IMPACT = p2.RuleImpactReport(
    rule_set_id=UUID(int=21),
    rule_set_name="渠道名称标准化规则",
    latest_version=2,
    canvases=[],
    subflows=[],
    derived_datasets=[],
    reports=[],
    total_visible_affected=0,
)
_SAMPLE_RULE_RECOMMEND = p2.RuleMappingRecommendResponse(
    run_id=UUID(int=22),
    dataset_id=UUID(int=2),
    column="brand",
    requires_human_review=True,
    effective_model_access_level=dto.DatasetModelAccessLevel.SAMPLE,
    used_model_name="qwen-plus",
    used_attempt="primary",
    sampled_distinct_count=3,
    truncated=False,
    sample_limitation=(
        "仅基于获准脱敏唯一列值样本（3 项 / 全部 3 项）生成候选映射；"
        "所有推荐结果仅供人工核对勾选，确认保存或发布前不会自动生效。"
    ),
    candidates=[
        p2.RuleMappingCandidate(
            candidate_id="cand_1",
            sources=["HUAWEI", "华为技术"],
            target="华为",
            case_sensitive=False,
            confidence="high",
            rationale="同品牌中英文及全称变体统一为简称",
            sample_count=12,
        )
    ],
)

_SAMPLE_SUBFLOW_ITEM = p2.SubflowItem(
    id=UUID(int=31),
    project_id=None,
    name="通用清洗与渠道标准化子流程",
    description="去空值并套用渠道名称标准化规则",
    version=1,
    input_ports=[p2.SubflowPortSpec(name="in_main", label="主输入", node_id="clean_1", port="main")],
    output_ports=[p2.SubflowPortSpec(name="out_main", label="主输出", node_id="clean_1", port="main")],
    parameters=[],
    definition=p2.SubflowDefinition(
        nodes=[p2.SubflowNodeDef(id="clean_1", type="clean", label="基础清洗", config={"operations": []})],
        edges=[],
        positions={},
    ),
    rule_versions={},
    owner_employee_id=UUID(int=3),
    can_edit=True,
    created_at=_SAMPLE_TS,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_SUBFLOW_CHANGE = p2.SubflowChange(id=UUID(int=31), version=1)

_SAMPLE_DERIVED_CHANGE = p2.DerivedDatasetChange(
    id=UUID(int=41),
    version=1,
    snapshot_id=UUID(int=42),
    snapshot_version=1,
    source_canvas_id=UUID(int=1),
    source_canvas_version=2,
    source_node_id="summary_1",
    source_port="output",
    row_count=128,
    source_sha256=_SAMPLE_SHA,
    columns={"channel": "dimension", "revenue": "measure"},
    refresh_mode=AnalysisDerivedRefreshMode.MANUAL,
)
_SAMPLE_LINEAGE = p2.DatasetLineageAndImpact(
    dataset_id=UUID(int=41),
    dataset_name="华东月度渠道汇总派生集",
    dataset_kind="derived",
    dataset_version=1,
    project_id=None,
    is_derived=True,
    input_version=None,
    snapshot_version=1,
    source_canvas_id=UUID(int=1),
    source_canvas_name="华东渠道分析画布",
    source_canvas_version=2,
    source_node_id="summary_1",
    source_port="output",
    plan_sha256=_SAMPLE_SHA,
    rule_versions={},
    upstream_sources=[],
    downstream_canvases=[],
    downstream_derived_datasets=[],
    downstream_dashboards=[],
    downstream_reports=[],
    total_downstream_affected=0,
)


@router.get(
    "/canvases/{canvas_id}/versions",
    operation_id="listCanvasVersions",
    summary="列出画布不可变历史版本清单",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(
        p2.CanvasVersionList(canvas_id=UUID(int=1), current_version=2, items=[_SAMPLE_CANVAS_VERSION])
    ),
)
async def list_canvas_versions(
    canvas_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2.CanvasVersionList:
    return await service.list_canvas_versions(ctx, db, platform, canvas_id=canvas_id)


@router.get(
    "/canvases/{canvas_id}/versions/diff",
    operation_id="diffCanvasVersions",
    summary="对比画布两个历史版本之间的结构化差异",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_CANVAS_DIFF),
)
async def diff_canvas_versions(
    canvas_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    from_version: int = Query(..., ge=1),
    to_version: int = Query(..., ge=1),
) -> p2.CanvasVersionDiff:
    return await service.diff_canvas_versions(
        ctx, db, platform, canvas_id=canvas_id, from_version=from_version, to_version=to_version
    )


@router.post(
    "/canvases/{canvas_id}/versions/rollback",
    operation_id="rollbackCanvasVersion",
    summary="安全回滚画布至指定历史版本（生成递增新版本并重置过期 Python 签章）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_CANVAS_ROLLBACK),
)
async def rollback_canvas_version(
    canvas_id: UUID,
    payload: p2.CanvasRollbackRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p2.CanvasRollbackResult:
    return await service.rollback_canvas_version(ctx, db, platform, canvas_id=canvas_id, payload=payload, clock=clock)


@router.get(
    "/rules",
    operation_id="listAnalysisRuleSets",
    summary="列出当前用户可见的版本化标准化规则集",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(p2.RuleSetList(items=[_SAMPLE_RULE_ITEM], can_create=True)),
)
async def list_rule_sets(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> p2.RuleSetList:
    return await service.list_rule_sets(ctx, db, platform, project_id=project_id, standalone_only=standalone_only)


@router.post(
    "/rules",
    operation_id="createAnalysisRuleSet",
    summary="新建标准化规则集并发布不可变 v1 版本",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_RULE_CHANGE),
)
async def create_rule_set(
    payload: p2.RuleSetCreate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p2.RuleSetChange:
    return await service.create_rule_set(ctx, db, platform, payload=payload, clock=clock)


@router.post(
    "/rules/recommend-mappings",
    operation_id="recommendAnalysisRuleMappings",
    summary="基于获准脱敏列值样本经核准模型网关推荐业务值映射候选（仅供人工审核勾选，绝不自动保存）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(_SAMPLE_RULE_RECOMMEND),
)
async def recommend_rule_mappings(
    payload: p2.RuleMappingRecommendRequest,
    request: Request,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    inner_model_builder: AiInnerModelBuilderDep,
) -> p2.RuleMappingRecommendResponse:
    return await service.recommend_rule_mappings(
        ctx,
        db,
        platform,
        payload=payload,
        box=box,
        settings=settings,
        clock=clock,
        platform_session_factory=request.app.state.platform_session_factory,
        engine_pool=getattr(request.app.state, "tenant_engine_pool", None),
        inner_model_builder=inner_model_builder,
    )


@router.get(
    "/rules/{rule_set_id}",
    operation_id="getAnalysisRuleSet",
    summary="查看单个标准化规则集及全部不可变历史版本",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_RULE_ITEM),
)
async def get_rule_set(
    rule_set_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2.RuleSetItem:
    return await service.get_rule_set(ctx, db, platform, rule_set_id=rule_set_id)


@router.post(
    "/rules/{rule_set_id}/versions",
    operation_id="publishAnalysisRuleVersion",
    summary="发布标准化规则集新不可变版本",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_RULE_CHANGE),
)
async def publish_rule_version(
    rule_set_id: UUID,
    payload: p2.RuleVersionPublish,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p2.RuleSetChange:
    return await service.publish_rule_version(ctx, db, platform, rule_set_id=rule_set_id, payload=payload, clock=clock)


@router.get(
    "/rules/{rule_set_id}/diff",
    operation_id="diffAnalysisRuleVersions",
    summary="对比标准化规则集两个版本间的精确条目差异与口径说明",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_RULE_DIFF),
)
async def diff_rule_versions(
    rule_set_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    from_version: int = Query(..., ge=1),
    to_version: int = Query(..., ge=1),
) -> p2.RuleVersionDiff:
    return await service.diff_rule_versions(
        ctx, db, platform, rule_set_id=rule_set_id, from_version=from_version, to_version=to_version
    )


@router.get(
    "/rules/{rule_set_id}/impact",
    operation_id="explainAnalysisRuleImpact",
    summary="分析标准化规则集的下游可见受影响资产清单",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_RULE_IMPACT),
)
async def explain_rule_impact(
    rule_set_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2.RuleImpactReport:
    return await service.explain_rule_impact(ctx, db, platform, rule_set_id=rule_set_id)


@router.delete(
    "/rules/{rule_set_id}",
    operation_id="deleteAnalysisRuleSet",
    summary="删除未被画布或子流程引用的标准化规则集",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_RULE_CHANGE),
)
async def delete_rule_set(
    rule_set_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    expected_version: int = Query(..., ge=1),
) -> p2.RuleSetChange:
    return await service.delete_rule_set(
        ctx, db, platform, rule_set_id=rule_set_id, expected_version=expected_version, clock=clock
    )


@router.get(
    "/subflows",
    operation_id="listAnalysisSubflows",
    summary="列出当前用户可见的可复用参数化子流程",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(p2.SubflowList(items=[_SAMPLE_SUBFLOW_ITEM], can_create=True)),
)
async def list_subflows(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> p2.SubflowList:
    return await service.list_subflows(ctx, db, platform, project_id=project_id, standalone_only=standalone_only)


@router.post(
    "/subflows",
    operation_id="createAnalysisSubflow",
    summary="创建可复用参数化子流程（禁止包含临时 Excel 与嵌套循环）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_SUBFLOW_CHANGE),
)
async def create_subflow(
    payload: p2.SubflowCreate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p2.SubflowChange:
    return await service.create_subflow(ctx, db, platform, payload=payload, clock=clock)


@router.get(
    "/subflows/{subflow_id}",
    operation_id="getAnalysisSubflow",
    summary="查看单个参数化子流程详情与展开定义",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_SUBFLOW_ITEM),
)
async def get_subflow(
    subflow_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2.SubflowItem:
    return await service.get_subflow(ctx, db, platform, subflow_id=subflow_id)


@router.put(
    "/subflows/{subflow_id}",
    operation_id="updateAnalysisSubflow",
    summary="更新参数化子流程定义与端口（带乐观锁）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_SUBFLOW_CHANGE),
)
async def update_subflow(
    subflow_id: UUID,
    payload: p2.SubflowUpdate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p2.SubflowChange:
    return await service.update_subflow(ctx, db, platform, subflow_id=subflow_id, payload=payload, clock=clock)


@router.delete(
    "/subflows/{subflow_id}",
    operation_id="deleteAnalysisSubflow",
    summary="删除未被画布或上层子流程引用的子流程",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_SUBFLOW_CHANGE),
)
async def delete_subflow(
    subflow_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    expected_version: int = Query(..., ge=1),
) -> p2.SubflowChange:
    return await service.delete_subflow(
        ctx, db, platform, subflow_id=subflow_id, expected_version=expected_version, clock=clock
    )


@router.post(
    "/derived-datasets",
    operation_id="createAnalysisDerivedDataset",
    summary="将画布节点输出显式保存为带完整血缘与不可变快照的派生数据集",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(_SAMPLE_DERIVED_CHANGE),
)
async def create_derived_dataset(
    payload: p2.DerivedDatasetCreate,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2.DerivedDatasetChange:
    return await service.create_derived_dataset(
        ctx, db, platform, payload=payload, box=box, settings=settings, clock=clock
    )


@router.post(
    "/derived-datasets/{dataset_id}/refresh",
    operation_id="refreshAnalysisDerivedDataset",
    summary="按最新源数据与来源画布重算并追加派生数据集新快照版本",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(_SAMPLE_DERIVED_CHANGE),
)
async def refresh_derived_dataset(
    dataset_id: UUID,
    payload: p2.DerivedDatasetRefresh,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2.DerivedDatasetChange:
    return await service.refresh_derived_dataset(
        ctx, db, platform, dataset_id=dataset_id, payload=payload, box=box, settings=settings, clock=clock
    )


@router.get(
    "/datasets/{dataset_id}/lineage",
    operation_id="getAnalysisDatasetLineage",
    summary="查询数据集上游来源血缘与当前可见下游影响面",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_READ),
    responses=contract_examples(_SAMPLE_LINEAGE),
)
async def get_dataset_lineage(
    dataset_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2.DatasetLineageAndImpact:
    return await service.get_lineage_and_impact(ctx, db, platform, dataset_id=dataset_id)


# ---------------------------------------------------------------------------
# 第二阶段：多画布仪表盘、动态/静态分析报告与静态报告多格式导出（P2-04）
# ---------------------------------------------------------------------------

_SAMPLE_DASHBOARD_ITEM = p2d.DashboardItem(
    id=UUID(int=51),
    project_id=None,
    name="渠道经营全景仪表盘",
    description="聚合销售与预算两张分析画布的关键图表",
    layout=p2d.DashboardLayout(columns=12, widgets=[]),
    global_filters=[],
    canvas_ids=[UUID(int=1)],
    version=1,
    owner_employee_id=UUID(int=3),
    can_edit=True,
    created_at=_SAMPLE_TS,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_DASHBOARD_CHANGE = p2d.DashboardChange(id=UUID(int=51), version=1)
_SAMPLE_DASHBOARD_DELETE = p2d.DashboardDeleteResponse(id=UUID(int=51))
_SAMPLE_DASHBOARD_DATA = p2d.DashboardDataResponse(
    dashboard_id=UUID(int=51),
    dashboard_version=1,
    executed_at=_SAMPLE_TS,
    applied_filters={},
    widgets=[],
)

_SAMPLE_REPORT_ITEM = p2d.ReportItem(
    id=UUID(int=61),
    project_id=None,
    title="华东月度渠道分析报告",
    description="包含实时画布图表与人工审核结论",
    mode=AnalysisReportMode.DYNAMIC,
    blocks=[p2d.ReportBlock(block_id="intro", block_type="text", title="执行摘要", content="本月渠道增长稳健。")],
    canvas_ids=[],
    latest_published_version=0,
    version=1,
    owner_employee_id=UUID(int=3),
    can_edit=True,
    created_at=_SAMPLE_TS,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_REPORT_CHANGE = p2d.ReportChange(id=UUID(int=61), version=1)
_SAMPLE_REPORT_DELETE = p2d.ReportDeleteResponse(id=UUID(int=61))
_SAMPLE_DYNAMIC_RENDER = p2d.DynamicReportRenderResponse(
    report_id=UUID(int=61),
    report_version=1,
    title="华东月度渠道分析报告",
    mode=AnalysisReportMode.DYNAMIC,
    rendered_at=_SAMPLE_TS,
    blocks=[],
)
_SAMPLE_REPORT_SNAPSHOT = p2d.ReportSnapshotDetail(
    id=UUID(int=62),
    report_id=UUID(int=61),
    publish_version=1,
    publish_note="月度结账封版发布",
    title="华东月度渠道分析报告",
    snapshot_sha256=_SAMPLE_SHA,
    published_by_account_id=UUID(int=4),
    published_by_employee_id=UUID(int=3),
    published_at=_SAMPLE_TS,
    frozen_blocks=[],
    evidence={},
)
_REPORT_EXPORT_RESPONSES: dict[int | str, dict[str, object]] = {
    200: {
        "description": "经实时权限复核后的不可变静态报告导出文件流（.html / .md / .json）",
        "headers": {
            "Content-Disposition": {
                "description": "RFC 5987 中文附件下载头",
                "schema": {"type": "string"},
            }
        },
        "content": {
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"},
                "example": "PCFET0NUWVBFIGh0bWw+",
            }
        },
    },
    401: _EXPORT_DOWNLOAD_RESPONSES[401],
    403: _EXPORT_DOWNLOAD_RESPONSES[403],
    404: {
        "model": ErrorResponse,
        "content": {
            "application/json": {
                "example": ErrorResponse(code=ErrorCode.NOT_FOUND, message="静态报告快照不存在").model_dump(mode="json")
            }
        },
    },
}


_REPORT_IMAGE_UPLOAD_REQUEST_BODY: dict[str, object] = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["file"],
                "properties": {
                    "file": {
                        "type": "string",
                        "format": "binary",
                        "description": "待上传的受控分析报告图片（PNG/JPG/JPEG/WEBP/GIF）",
                    },
                },
            }
        }
    },
}
_REPORT_IMAGE_DOWNLOAD_RESPONSES: dict[int | str, dict[str, object]] = {
    200: {
        "description": "经权限与完整性校验后的受控分析报告/模板/品牌图片字节流",
        "content": {
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"},
                "example": "iVBORw0KGgo=",
            }
        },
    },
    401: _EXPORT_DOWNLOAD_RESPONSES[401],
    403: _EXPORT_DOWNLOAD_RESPONSES[403],
    404: _REPORT_EXPORT_RESPONSES[404],
}
_SAMPLE_UPLOADED_REPORT_IMAGE = p2d.UploadedReportImageResponse(
    file_id=UUID(int=63),
    original_name="trend_chart.png",
    extension="png",
    mime_type="image/png",
    size_bytes=24576,
)
_SAMPLE_BRAND_SETTINGS = p2d.ReportBrandSettingItem(
    header_title="经营分析中心",
    header_subtitle="月度数据复盘报告",
    footer_text="内部数据报告 · 仅供授权人员查阅",
    accent_color="#1D4ED8",
    header_bg_color="#F8FAFC",
    theme_preset="classic",
    logo_file_id=None,
    version=1,
    can_edit=True,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_REPORT_TEMPLATE = p2d.ReportTemplateItem(
    id=UUID(int=64),
    project_id=None,
    name="月度渠道复盘标准模板",
    description="包含执行摘要与渠道汇总图表结构的通用月报模板",
    mode=AnalysisReportMode.STATIC,
    blocks=[p2d.ReportBlock(block_id="intro", block_type="text", title="执行摘要", content="请补充本月关键亮点。")],
    brand_style=None,
    version=1,
    owner_employee_id=UUID(int=3),
    can_edit=True,
    created_at=_SAMPLE_TS,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_REPORT_TEMPLATE_CHANGE = p2d.ReportTemplateChange(id=UUID(int=64), version=1)
_SAMPLE_REPORT_TEMPLATE_DELETE = p2d.ReportTemplateDeleteResponse(id=UUID(int=64))
_SAMPLE_APPEND_FINDING = p2d.AppendFindingToReportResponse(
    report_id=UUID(int=61),
    report_title="华东月度渠道分析报告",
    report_version=2,
    block_id="finding_a1b2c3d4e5",
    created_new=False,
)
_SAMPLE_DASHBOARD_PROPOSE = p2d.DashboardProposalResponse(
    auto_saved=False,
    suggested_name="渠道经营全景看板草案",
    suggested_description="模型基于获准画布节点结构生成的 12 列看板草案，请人工核对后显式保存",
    rationale="按指标总览在上、趋势与明细在下的顺序排布",
    layout=p2d.DashboardLayout(columns=12, widgets=[]),
    global_filters=[],
    widget_reasons={},
    sources=[
        p2d.DashboardProposalSourceSummary(
            canvas_id=UUID(int=1),
            canvas_name="华东渠道分析画布",
            canvas_version=1,
            candidate_node_count=2,
        )
    ],
    model_name="deepseek-chat",
    provider_code="deepseek",
    attempt="primary",
    effective_model_access_level="schema",
    input_tokens=320,
    output_tokens=180,
    cost_cny="0.001200",
    latency_ms=420,
)
_SAMPLE_WORKSPACE_OVERVIEW = p2d.TenantWorkspaceOverviewResponse(
    generated_at=_SAMPLE_TS,
    capabilities=p2d.WorkspaceOverviewCapabilities(
        can_use_ai=True,
        can_read_canvas=True,
        can_create_canvas=True,
        can_read_datasets=True,
        can_create_dataset=True,
        can_read_reports=True,
        can_read_dashboards=True,
        can_read_tasks=True,
    ),
    summary_counts=p2d.WorkspaceOverviewSummaryCounts(
        canvas_count=1,
        project_count=1,
        dataset_count=1,
        report_count=1,
        active_task_count=0,
    ),
    recent_canvases=[],
    projects=[],
    recent_data_updates=[],
    active_tasks=[],
    recent_reports=[],
)


@router.get(
    "/workspace/overview",
    operation_id="getTenantWorkspaceOverview",
    summary="获取独立租户分析工作台首页概览（严格按实时权限与依赖过滤）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_WORKSPACE_OVERVIEW),
)
async def get_tenant_workspace_overview(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p2d.TenantWorkspaceOverviewResponse:
    return await service.get_tenant_workspace_overview(ctx, db, platform, clock=clock)


@router.get(
    "/dashboards",
    operation_id="listAnalysisDashboards",
    summary="列出当前用户可见的多画布仪表盘",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(p2d.DashboardList(items=[_SAMPLE_DASHBOARD_ITEM], can_create=True)),
)
async def list_dashboards(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> p2d.DashboardList:
    return await service.list_dashboards(ctx, db, platform, project_id=project_id, standalone_only=standalone_only)


@router.post(
    "/dashboards",
    operation_id="createAnalysisDashboard",
    summary="新建多画布仪表盘",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_DASHBOARD_CHANGE),
)
async def create_dashboard(
    payload: p2d.DashboardCreate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p2d.DashboardChange:
    return await service.create_dashboard(ctx, db, platform, payload=payload, clock=clock)


@router.post(
    "/dashboards/propose",
    operation_id="proposeAnalysisDashboard",
    summary="由核准 AI 模型基于脱敏代号化画布结构生成多画布仪表盘草案（绝不自动落库，须人工确认保存）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(_SAMPLE_DASHBOARD_PROPOSE),
)
async def propose_dashboard(
    payload: p2d.DashboardProposeRequest,
    request: Request,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    inner_model_builder: AiInnerModelBuilderDep,
) -> p2d.DashboardProposalResponse:
    return await service.propose_dashboard(
        ctx,
        db,
        platform,
        payload=payload,
        box=box,
        settings=settings,
        clock=clock,
        platform_session_factory=request.app.state.platform_session_factory,
        engine_pool=getattr(request.app.state, "tenant_engine_pool", None),
        inner_model_builder=inner_model_builder,
    )


@router.get(
    "/dashboards/{dashboard_id}",
    operation_id="getAnalysisDashboard",
    summary="查看单个多画布仪表盘定义",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_DASHBOARD_ITEM),
)
async def get_dashboard(
    dashboard_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2d.DashboardItem:
    return await service.get_dashboard(ctx, db, platform, dashboard_id=dashboard_id)


@router.put(
    "/dashboards/{dashboard_id}",
    operation_id="updateAnalysisDashboard",
    summary="更新多画布仪表盘布局与全局筛选器",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_DASHBOARD_CHANGE),
)
async def update_dashboard(
    dashboard_id: UUID,
    payload: p2d.DashboardUpdate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p2d.DashboardChange:
    return await service.update_dashboard(ctx, db, platform, dashboard_id=dashboard_id, payload=payload, clock=clock)


@router.delete(
    "/dashboards/{dashboard_id}",
    operation_id="deleteAnalysisDashboard",
    summary="删除多画布仪表盘",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_DASHBOARD_DELETE),
)
async def delete_dashboard(
    dashboard_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    version: int | None = Query(default=None, ge=1),
) -> p2d.DashboardDeleteResponse:
    return await service.delete_dashboard(ctx, db, platform, dashboard_id=dashboard_id, clock=clock, version=version)


@router.post(
    "/dashboards/{dashboard_id}/query",
    operation_id="queryAnalysisDashboardData",
    summary="按当前调用者实时权限执行多画布仪表盘查询、全局筛选与组件联动",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_DASHBOARD_DATA),
)
async def query_dashboard_data(
    dashboard_id: UUID,
    payload: p2d.DashboardDataQuery,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2d.DashboardDataResponse:
    return await service.query_dashboard_data(
        ctx,
        db,
        platform,
        dashboard_id=dashboard_id,
        filter_values=payload.filter_values,
        box=box,
        settings=settings,
        clock=clock,
        linkage_filters=payload.linkage_filters,
        source_widget_id=payload.source_widget_id,
        max_rows_per_widget=payload.max_rows_per_widget,
    )


@router.get(
    "/reports",
    operation_id="listAnalysisReports",
    summary="列出当前用户可见的分析报告",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(p2d.ReportList(items=[_SAMPLE_REPORT_ITEM], can_create=True)),
)
async def list_reports(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> p2d.ReportList:
    return await service.list_reports(ctx, db, platform, project_id=project_id, standalone_only=standalone_only)


@router.post(
    "/reports",
    operation_id="createAnalysisReport",
    summary="新建动态或静态分析报告",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_REPORT_CHANGE),
)
async def create_report(
    payload: p2d.ReportCreate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> p2d.ReportChange:
    return await service.create_report(
        ctx, db, platform, payload=payload, clock=clock, storage_root=settings.file_storage_root
    )


@router.post(
    "/reports/images",
    operation_id="uploadAnalysisReportImage",
    summary="上传分析报告、模板或品牌受控图片至暂存区（仅 PNG/JPG/JPEG/WEBP/GIF，禁止 SVG 与外链）",
    openapi_extra={
        **route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
        "requestBody": _REPORT_IMAGE_UPLOAD_REQUEST_BODY,
    },
    responses=contract_examples(_SAMPLE_UPLOADED_REPORT_IMAGE),
)
async def upload_report_image(
    request: Request,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> p2d.UploadedReportImageResponse:
    return await service.upload_report_image(
        ctx, db, platform, request=request, storage_root=settings.file_storage_root, clock=clock
    )


@router.get(
    "/reports/images/{file_id}",
    operation_id="downloadAnalysisReportStagedImage",
    summary="预览本人上传的暂存分析报告图片（他人访问返回 404）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=_REPORT_IMAGE_DOWNLOAD_RESPONSES,
)
async def download_staged_report_image(
    file_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
) -> Response:
    return await service.download_staged_report_image(
        ctx,
        db,
        platform,
        file_id=file_id,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
    )


@router.post(
    "/reports/append-finding",
    operation_id="appendFindingToAnalysisReport",
    summary="将主动洞察或自主探索发现一键加入分析报告草稿（严格执行 Q43 依据绑定）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_APPEND_FINDING),
)
async def append_finding_to_report(
    payload: p2d.AppendFindingToReportRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p2d.AppendFindingToReportResponse:
    return await service.append_finding_to_report(ctx, db, platform, payload=payload, clock=clock)


@router.get(
    "/reports/brand-settings",
    operation_id="getAnalysisReportBrandSettings",
    summary="查看租户级分析报告品牌页眉、页脚与主题色配置",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_BRAND_SETTINGS),
)
async def get_report_brand_settings(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2d.ReportBrandSettingItem:
    return await service.get_report_brand_settings(ctx, db, platform)


@router.put(
    "/reports/brand-settings",
    operation_id="updateAnalysisReportBrandSettings",
    summary="更新租户级分析报告品牌样式与受控 Logo（带乐观锁与历史快照 Logo 保护）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_BRAND_SETTINGS),
)
async def update_report_brand_settings(
    payload: p2d.ReportBrandSettingUpdate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> p2d.ReportBrandSettingItem:
    return await service.update_report_brand_settings(
        ctx, db, platform, payload=payload, storage_root=settings.file_storage_root, clock=clock
    )


@router.get(
    "/reports/brand-settings/logo",
    operation_id="downloadAnalysisReportBrandLogo",
    summary="鉴权读取租户分析报告品牌 Logo 图片",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=_REPORT_IMAGE_DOWNLOAD_RESPONSES,
)
async def download_report_brand_logo(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    file_id: Annotated[UUID | None, Query()] = None,
) -> Response:
    return await service.download_report_brand_logo(
        ctx,
        db,
        platform,
        file_id=file_id,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
    )


@router.get(
    "/reports/{report_id}",
    operation_id="getAnalysisReport",
    summary="查看单个分析报告定义",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_REPORT_ITEM),
)
async def get_report(
    report_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2d.ReportItem:
    return await service.get_report(ctx, db, platform, report_id=report_id)


@router.put(
    "/reports/{report_id}",
    operation_id="updateAnalysisReport",
    summary="更新分析报告内容块与模式",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_REPORT_CHANGE),
)
async def update_report(
    report_id: UUID,
    payload: p2d.ReportUpdate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> p2d.ReportChange:
    return await service.update_report(
        ctx, db, platform, report_id=report_id, payload=payload, clock=clock, storage_root=settings.file_storage_root
    )


@router.get(
    "/reports/{report_id}/images/{file_id}",
    operation_id="downloadAnalysisReportImage",
    summary="鉴权读取分析报告或指定静态快照中的受控图片（实时权限与归属校验）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=_REPORT_IMAGE_DOWNLOAD_RESPONSES,
)
async def download_report_image(
    report_id: UUID,
    file_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    publish_version: Annotated[int | None, Query(ge=1)] = None,
) -> Response:
    return await service.download_report_image(
        ctx,
        db,
        platform,
        report_id=report_id,
        file_id=file_id,
        publish_version=publish_version,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
    )


@router.post(
    "/reports/{report_id}/save-as-template",
    operation_id="saveAnalysisReportAsTemplate",
    summary="将现有分析报告章节结构另存为可复用模板（需编辑与再次分享权，自动剥离私有素材与带值结论）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_REPORT_TEMPLATE_CHANGE),
)
async def save_report_as_template(
    report_id: UUID,
    payload: p2d.ReportTemplateFromReportCreate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> p2d.ReportTemplateChange:
    return await service.save_report_as_template(
        ctx,
        db,
        platform,
        report_id=report_id,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.delete(
    "/reports/{report_id}",
    operation_id="deleteAnalysisReport",
    summary="删除分析报告",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_REPORT_DELETE),
)
async def delete_report(
    report_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    version: int | None = Query(default=None, ge=1),
) -> p2d.ReportDeleteResponse:
    return await service.delete_report(ctx, db, platform, report_id=report_id, clock=clock, version=version)


@router.post(
    "/reports/{report_id}/render",
    operation_id="renderAnalysisDynamicReport",
    summary="按当前调用者实时权限动态渲染分析报告全部内容块",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_DYNAMIC_RENDER),
)
async def render_dynamic_report(
    report_id: UUID,
    payload: p2d.DynamicReportRenderRequest,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2d.DynamicReportRenderResponse:
    return await service.render_dynamic_report(
        ctx,
        db,
        platform,
        report_id=report_id,
        parameter_values=payload.parameter_values,
        box=box,
        settings=settings,
        clock=clock,
    )


@router.post(
    "/reports/{report_id}/publish",
    operation_id="publishAnalysisStaticReport",
    summary="冻结当前计算结果与来源证据并发布不可变静态报告快照",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_REPORT_SNAPSHOT),
)
async def publish_static_report(
    report_id: UUID,
    payload: p2d.ReportPublishRequest,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2d.ReportSnapshotDetail:
    return await service.publish_static_report(
        ctx, db, platform, report_id=report_id, payload=payload, box=box, settings=settings, clock=clock
    )


@router.get(
    "/reports/{report_id}/snapshots",
    operation_id="listAnalysisReportSnapshots",
    summary="列出分析报告已发布的全部不可变静态快照摘要",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(p2d.ReportSnapshotList(report_id=UUID(int=61), items=[])),
)
async def list_report_snapshots(
    report_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2d.ReportSnapshotList:
    return await service.list_report_snapshots(ctx, db, platform, report_id=report_id)


@router.get(
    "/reports/{report_id}/snapshots/{publish_version}",
    operation_id="getAnalysisReportSnapshot",
    summary="按实时权限复核并查看指定静态报告快照完整内容与复核依据",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_REPORT_SNAPSHOT),
)
async def get_report_snapshot(
    report_id: UUID,
    publish_version: int,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2d.ReportSnapshotDetail:
    return await service.get_report_snapshot(ctx, db, platform, report_id=report_id, publish_version=publish_version)


@router.get(
    "/reports/{report_id}/snapshots/{publish_version}/export",
    operation_id="exportAnalysisReportSnapshot",
    summary="按实时权限复核并导出静态报告快照（HTML / Markdown / JSON / PDF / Word / PPT）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=_REPORT_EXPORT_RESPONSES,
)
async def export_report_snapshot(
    report_id: UUID,
    publish_version: int,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
    export_format: Annotated[p2d.ReportExportFormat, Query()] = p2d.ReportExportFormat.HTML,
) -> Response:
    return await service.export_report_snapshot(
        ctx,
        db,
        platform,
        report_id=report_id,
        publish_version=publish_version,
        export_format=export_format,
        clock=clock,
        storage_root=settings.file_storage_root,
        settings=settings,
    )


@router.get(
    "/report-templates",
    operation_id="listAnalysisReportTemplates",
    summary="列出当前用户有权访问的可复用分析报告模板（一致串联校验画布与上游依赖）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(p2d.ReportTemplateList(items=[_SAMPLE_REPORT_TEMPLATE], can_create=True)),
)
async def list_report_templates(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> p2d.ReportTemplateList:
    return await service.list_report_templates(
        ctx, db, platform, project_id=project_id, standalone_only=standalone_only
    )


@router.post(
    "/report-templates",
    operation_id="createAnalysisReportTemplate",
    summary="新建可复用分析报告模板",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_REPORT_TEMPLATE_CHANGE),
)
async def create_report_template(
    payload: p2d.ReportTemplateCreate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> p2d.ReportTemplateChange:
    return await service.create_report_template(
        ctx, db, platform, payload=payload, storage_root=settings.file_storage_root, clock=clock
    )


@router.get(
    "/report-templates/{template_id}",
    operation_id="getAnalysisReportTemplate",
    summary="查看单个可复用分析报告模板详情",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_REPORT_TEMPLATE),
)
async def get_report_template(
    template_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p2d.ReportTemplateItem:
    return await service.get_report_template(ctx, db, platform, template_id=template_id)


@router.put(
    "/report-templates/{template_id}",
    operation_id="updateAnalysisReportTemplate",
    summary="更新可复用分析报告模板（带乐观锁）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_REPORT_TEMPLATE_CHANGE),
)
async def update_report_template(
    template_id: UUID,
    payload: p2d.ReportTemplateUpdate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> p2d.ReportTemplateChange:
    return await service.update_report_template(
        ctx,
        db,
        platform,
        template_id=template_id,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.delete(
    "/report-templates/{template_id}",
    operation_id="deleteAnalysisReportTemplate",
    summary="删除未被自动化调度绑定的可复用报告模板",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_REPORT_TEMPLATE_DELETE),
)
async def delete_report_template(
    template_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    version: int | None = Query(default=None, ge=1),
) -> p2d.ReportTemplateDeleteResponse:
    return await service.delete_report_template(
        ctx, db, platform, template_id=template_id, clock=clock, version=version
    )


@router.get(
    "/report-templates/{template_id}/images/{file_id}",
    operation_id="downloadAnalysisReportTemplateImage",
    summary="鉴权读取可复用报告模板自有受控图片（实时防撤权复核）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=_REPORT_IMAGE_DOWNLOAD_RESPONSES,
)
async def download_report_template_image(
    template_id: UUID,
    file_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
) -> Response:
    return await service.download_report_template_image(
        ctx,
        db,
        platform,
        template_id=template_id,
        file_id=file_id,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
    )


@router.post(
    "/report-templates/{template_id}/create-report",
    operation_id="createAnalysisReportFromTemplate",
    summary="基于可复用报告模板一键创建分析报告草稿",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_REPORT_CHANGE),
)
async def create_report_from_template(
    template_id: UUID,
    payload: p2d.ReportFromTemplateCreate,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> p2d.ReportChange:
    return await service.create_report_from_template(
        ctx,
        db,
        platform,
        template_id=template_id,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


# ---------------------------------------------------------------------------
# 第三阶段：节点增量缓存、定时与触发调度、自动定期报告复核、有界自主探索与主动洞察
# ---------------------------------------------------------------------------

_SAMPLE_P3_TS = datetime(2026, 12, 16, 9, 0, 0, tzinfo=UTC)
_SAMPLE_P3_HEX = "0" * 64
_SAMPLE_CACHE_LIST = p3c.CanvasCacheListResponse(canvas_id=UUID(int=71), total=0, items=[])
_SAMPLE_CACHE_PURGE = p3c.CanvasCachePurgeResponse(canvas_id=UUID(int=71), purged_count=1, released_file_count=1)
_SAMPLE_CACHE_CLEANUP = p3c.ExpiredCacheCleanupResponse(purged_count=2, released_file_count=2)

_SAMPLE_SCHEDULE = p3s.ScheduleItem(
    id=UUID(int=72),
    project_id=UUID(int=73),
    name="每日销售画布自动刷新",
    description="每天早 9 点自动运行销售指标画布",
    target_kind=dto.p3_schedules.AnalysisScheduleTargetKind.CANVAS_RUN,
    canvas_id=UUID(int=71),
    derived_dataset_id=None,
    report_id=None,
    trigger_kind=dto.p3_schedules.AnalysisScheduleTriggerKind.CRON,
    cron_expr="0 9 * * *",
    timezone="Asia/Shanghai",
    status=dto.p3_schedules.AnalysisScheduleStatus.ACTIVE,
    parameters={},
    delivery_config={},
    owner_account_id=UUID(int=74),
    owner_employee_id=UUID(int=75),
    next_run_at=_SAMPLE_P3_TS,
    last_run_at=None,
    last_run_status=None,
    version=1,
    can_edit=True,
    created_at=_SAMPLE_P3_TS,
    updated_at=_SAMPLE_P3_TS,
)
_SAMPLE_SCHEDULE_LIST = p3s.ScheduleListResponse(items=[_SAMPLE_SCHEDULE], can_create=True)
_SAMPLE_SCHEDULE_DELETE = p3s.ScheduleDeleteResponse(id=UUID(int=72))
_SAMPLE_SCHEDULE_RUN = p3s.ScheduleRunItem(
    id=UUID(int=76),
    schedule_id=UUID(int=72),
    idempotency_key="sched:sample:manual:202612160900",
    trigger_source="manual",
    status=dto.p3_schedules.AnalysisScheduleRunStatus.SUCCEEDED,
    attempt_count=1,
    outbox_id=None,
    result_summary={"node_count": 2},
    draft_report_snapshot=None,
    reviewed_by_employee_id=None,
    reviewed_at=None,
    published_snapshot_version=None,
    delivered_at=_SAMPLE_P3_TS,
    error_code=None,
    error_message=None,
    started_at=_SAMPLE_P3_TS,
    finished_at=_SAMPLE_P3_TS,
    created_at=_SAMPLE_P3_TS,
    deduplicated=False,
)
_SAMPLE_SCHEDULE_RUN_LIST = p3s.ScheduleRunListResponse(schedule_id=UUID(int=72), items=[_SAMPLE_SCHEDULE_RUN])

_SAMPLE_AUTONOMOUS_TASK = p3a.AutonomousTaskItem(
    id=UUID(int=77),
    canvas_id=UUID(int=71),
    project_id=UUID(int=73),
    goal="排查近三月各品牌销售额异常波动",
    mode="autonomous",
    status="running",
    max_steps=6,
    used_steps=1,
    remaining_steps=5,
    token_budget=20000,
    used_tokens=680,
    remaining_tokens=19320,
    estimated_cost_micro_usd=2040,
    tokens_is_estimated=True,
    nodes_executed=False,
    model_access_level_ceiling=dto.DatasetModelAccessLevel.SUMMARY,
    working_plan_json={"schema_version": 2, "nodes": [], "edges": []},
    base_canvas_version=1,
    findings=[],
    applied_to_draft=False,
    owner_employee_id=UUID(int=75),
    version=2,
    steps=[
        p3a.AutonomousStepItem(
            id=UUID(int=79),
            task_id=UUID(int=77),
            step_no=1,
            action_kind="add_summary",
            status="completed",
            summary="已在工作副本配置汇总节点 auto_agg_s1（按品牌汇总销售额）",
            plan_before_json={"schema_version": 2, "nodes": [], "edges": []},
            plan_after_json={"schema_version": 2, "nodes": [], "edges": []},
            evidence_json={
                "action_kind": "add_summary",
                "decision_source": "model",
                "model_id": str(UUID(int=80)),
                "model_name": "deepseek-chat",
                "decision_rationale": "核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
                "ai_run_id": str(UUID(int=81)),
                "nodes_executed": False,
                "tokens_accounting_mode": "estimated",
            },
            tokens_used=680,
            tokens_is_estimated=True,
            nodes_executed=False,
            decision_source="model",
            model_id=UUID(int=80),
            model_name="deepseek-chat",
            decision_rationale="核准模型判定先按品牌汇总销售额，为后续异常排查建立基线。",
            ai_run_id=UUID(int=81),
            created_at=_SAMPLE_P3_TS,
        )
    ],
    created_at=_SAMPLE_P3_TS,
    updated_at=_SAMPLE_P3_TS,
    finished_at=None,
)
_SAMPLE_AUTONOMOUS_LIST = p3a.AutonomousTaskListResponse(items=[_SAMPLE_AUTONOMOUS_TASK], total=1)
_SAMPLE_APPLY_DRAFT = p3a.ApplyAutonomousDraftResponse(
    task_id=UUID(int=77),
    canvas_id=UUID(int=71),
    draft_revision=UUID(int=78),
    applied_to_draft=True,
    working_plan_json={"schema_version": 2, "nodes": [], "edges": []},
    task=_SAMPLE_AUTONOMOUS_TASK,
)
_SAMPLE_BUDGET_SUMMARY = p3a.AutonomousBudgetSummaryResponse(
    max_steps_limit=6,
    token_budget_limit=20000,
    proactive_insights_disabled=False,
    project_id=None,
    canvas_id=None,
    total_tasks=1,
    running_tasks=1,
    paused_tasks=0,
    completed_tasks=0,
    stopped_tasks=0,
    budget_exhausted_tasks=0,
    failed_tasks=0,
    total_used_steps=2,
    total_used_tokens=2400,
    total_estimated_cost_micro_usd=1200,
    personal_used_steps=2,
    personal_used_tokens=2400,
    personal_estimated_cost_micro_usd=1200,
    personal_running_tasks=1,
    personal_completed_tasks=0,
    tokens_is_estimated=True,
)
_SAMPLE_SCHEDULE_RUN_DRAFT = p3s.ScheduleRunDraftResponse(
    schedule_id=UUID(int=72),
    run_id=UUID(int=74),
    status=dto.p3_schedules.AnalysisScheduleRunStatus.PENDING_REVIEW,
    draft_report_snapshot={
        "schema_version": 1,
        "report_id": str(UUID(int=76)),
        "report_version": 1,
        "title": "每周经营报告草稿",
        "frozen_blocks": [],
        "block_summaries": [],
        "source_versions": [],
    },
)
_SAMPLE_PROACTIVE_INSIGHTS = p3a.ProactiveInsightsResponse(
    disabled=False,
    canvas_id=UUID(int=71),
    findings=[],
    task_id=None,
)


@router.get(
    "/canvases/{canvas_id}/cache",
    operation_id="listAnalysisCanvasCache",
    summary="查看指定画布当前有效的节点增量缓存条目（默认仅本人范围）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_CACHE_LIST),
)
async def list_canvas_cache(
    canvas_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    clock: ClockDep,
    all_owners: bool = Query(default=False),
    include_expired: bool = Query(default=False),
) -> p3c.CanvasCacheListResponse:
    return await service.list_canvas_cache_entries(
        ctx,
        db,
        canvas_id=canvas_id,
        all_owners=all_owners,
        include_expired=include_expired,
        clock=clock,
    )


@router.delete(
    "/canvases/{canvas_id}/cache",
    operation_id="purgeAnalysisCanvasCache",
    summary="手动清除指定画布的节点增量缓存并回收托管文件",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_CACHE_PURGE),
)
async def purge_canvas_cache(
    canvas_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
    owner_only: bool = Query(default=True),
) -> p3c.CanvasCachePurgeResponse:
    return await service.purge_canvas_cache(
        ctx,
        db,
        canvas_id=canvas_id,
        platform=platform,
        storage_root=settings.file_storage_root,
        owner_only=owner_only,
        clock=clock,
        commit=True,
    )


@router.post(
    "/cache/cleanup",
    operation_id="cleanupExpiredAnalysisCache",
    summary="批量清理本租户已过期的节点增量缓存并回收托管文件",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_CACHE_CLEANUP),
)
async def cleanup_expired_cache(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
    limit: int = Query(default=500, ge=1, le=2000),
) -> p3c.ExpiredCacheCleanupResponse:
    return await service.cleanup_expired_cache_for_tenant(
        ctx,
        db,
        platform,
        storage_root=settings.file_storage_root,
        clock=clock,
        limit=limit,
    )


@router.get(
    "/schedules",
    operation_id="listAnalysisSchedules",
    summary="列出当前用户可见的分析定时与触发调度",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_SCHEDULE_LIST),
)
async def list_schedules(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    project_id: Annotated[UUID | None, Query()] = None,
    standalone_only: Annotated[bool, Query()] = False,
    target_kind: Annotated[dto.p3_schedules.AnalysisScheduleTargetKind | None, Query()] = None,
    status: Annotated[dto.p3_schedules.AnalysisScheduleStatus | None, Query()] = None,
) -> p3s.ScheduleListResponse:
    return await service.list_schedules(
        ctx,
        db,
        platform,
        project_id=project_id,
        standalone_only=standalone_only,
        target_kind=target_kind,
        status=status,
    )


@router.post(
    "/schedules",
    operation_id="createAnalysisSchedule",
    summary="新建分析定时或数据更新触发调度（禁止绑定含临时 Excel 的资产）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_SCHEDULE),
)
async def create_schedule(
    payload: p3s.CreateScheduleRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p3s.ScheduleItem:
    return await service.create_schedule(ctx, db, platform, payload=payload, clock=clock)


@router.get(
    "/schedules/{schedule_id}",
    operation_id="getAnalysisSchedule",
    summary="查看单个分析调度详情",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_SCHEDULE),
)
async def get_schedule(
    schedule_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3s.ScheduleItem:
    return await service.get_schedule(ctx, db, platform, schedule_id=schedule_id)


@router.patch(
    "/schedules/{schedule_id}",
    operation_id="updateAnalysisSchedule",
    summary="更新分析调度配置（带乐观锁 expected_version）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_SCHEDULE),
)
async def update_schedule(
    schedule_id: UUID,
    payload: p3s.UpdateScheduleRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p3s.ScheduleItem:
    return await service.update_schedule(ctx, db, platform, schedule_id=schedule_id, payload=payload, clock=clock)


@router.post(
    "/schedules/{schedule_id}/pause",
    operation_id="pauseAnalysisSchedule",
    summary="暂停分析调度",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_SCHEDULE),
)
async def pause_schedule(
    schedule_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    expected_version: int | None = Query(default=None, ge=1),
) -> p3s.ScheduleItem:
    return await service.pause_schedule(
        ctx, db, platform, schedule_id=schedule_id, expected_version=expected_version, clock=clock
    )


@router.post(
    "/schedules/{schedule_id}/resume",
    operation_id="resumeAnalysisSchedule",
    summary="恢复分析调度（恢复前重验资产与无临时 Excel 约束）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_SCHEDULE),
)
async def resume_schedule(
    schedule_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    expected_version: int | None = Query(default=None, ge=1),
) -> p3s.ScheduleItem:
    return await service.resume_schedule(
        ctx, db, platform, schedule_id=schedule_id, expected_version=expected_version, clock=clock
    )


@router.delete(
    "/schedules/{schedule_id}",
    operation_id="deleteAnalysisSchedule",
    summary="删除分析调度及其历史运行台账",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_SCHEDULE_DELETE),
)
async def delete_schedule(
    schedule_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    expected_version: int | None = Query(default=None, ge=1),
) -> p3s.ScheduleDeleteResponse:
    return await service.delete_schedule(
        ctx, db, platform, schedule_id=schedule_id, expected_version=expected_version, clock=clock
    )


@router.get(
    "/schedules/{schedule_id}/runs",
    operation_id="listAnalysisScheduleRuns",
    summary="查看指定调度的历史执行与幂等交付台账",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_SCHEDULE_RUN_LIST),
)
async def list_schedule_runs(
    schedule_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    limit: int = Query(default=50, ge=1, le=200),
) -> p3s.ScheduleRunListResponse:
    return await service.list_schedule_runs(ctx, db, platform, schedule_id=schedule_id, limit=limit)


@router.post(
    "/schedules/{schedule_id}/trigger",
    operation_id="triggerAnalysisSchedule",
    summary="手动或幂等触发调度执行（执行前重验实时权限；自动报告仅生成待复核草稿）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_SCHEDULE_RUN),
)
async def trigger_schedule(
    schedule_id: UUID,
    payload: p3s.TriggerScheduleRequest,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3s.ScheduleRunItem:
    return await service.trigger_schedule_run(
        ctx, db, platform, schedule_id=schedule_id, payload=payload, box=box, settings=settings, clock=clock
    )


@router.get(
    "/schedules/{schedule_id}/runs/{run_id}/draft",
    operation_id="getAnalysisScheduleRunDraft",
    summary="按当前查看者实时权限与行范围核验后获取自动报告待复核草稿详情（放行与拒绝必审）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_SCHEDULE_RUN_DRAFT),
)
async def get_schedule_run_draft(
    schedule_id: UUID,
    run_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3s.ScheduleRunDraftResponse:
    return await service.get_schedule_run_draft(ctx, db, platform, schedule_id=schedule_id, run_id=run_id)


@router.post(
    "/schedules/{schedule_id}/runs/{run_id}/review",
    operation_id="reviewAnalysisScheduleRun",
    summary="自动定期报告人工复核门禁（approve 发布不可变静态快照 / reject 驳回不发布）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_SCHEDULE_RUN),
)
async def review_schedule_run(
    schedule_id: UUID,
    run_id: UUID,
    payload: p3s.ReviewScheduleRunRequest,
    settings: SettingsDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3s.ScheduleRunItem:
    return await service.review_auto_report_run(
        ctx,
        db,
        platform,
        schedule_id=schedule_id,
        run_id=run_id,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/autonomous/tasks",
    operation_id="listAnalysisAutonomousTasks",
    summary="列出当前用户有界自主探索与主动洞察任务",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_AUTONOMOUS_LIST),
)
async def list_autonomous_tasks(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    canvas_id: Annotated[UUID | None, Query()] = None,
    project_id: Annotated[UUID | None, Query()] = None,
    mode: Annotated[p3a.AutonomousTaskMode | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> p3a.AutonomousTaskListResponse:
    return await service.list_autonomous_tasks(
        ctx, db, platform, canvas_id=canvas_id, project_id=project_id, mode=mode, limit=limit
    )


@router.post(
    "/autonomous/tasks",
    operation_id="startAnalysisAutonomousTask",
    summary="启动有界预算 AI 自主探索任务（仅操作独立工作副本，绝不修改正式画布）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_AUTONOMOUS_TASK),
)
async def start_autonomous_task(
    payload: p3a.StartAutonomousTaskRequest,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3a.AutonomousTaskItem:
    return await service.start_autonomous_task(ctx, db, platform, payload, clock)


@router.get(
    "/autonomous/tasks/{task_id}",
    operation_id="getAnalysisAutonomousTask",
    summary="查看自主探索任务工作副本、步骤轨迹与分级发现",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_AUTONOMOUS_TASK),
)
async def get_autonomous_task(
    task_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3a.AutonomousTaskItem:
    return await service.get_autonomous_task(ctx, db, platform, task_id)


@router.post(
    "/autonomous/tasks/{task_id}/step",
    operation_id="stepAnalysisAutonomousTask",
    summary="经核准模型网关在有界步数与令牌预算内推进一步自主探索工作副本",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_AUTONOMOUS_TASK),
)
async def step_autonomous_task(
    task_id: UUID,
    payload: p3a.StepAutonomousTaskRequest,
    request: Request,
    settings: SettingsDep,
    box: SecretBoxDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    inner_model_builder: AiInnerModelBuilderDep,
) -> p3a.AutonomousTaskItem:
    return await service.step_autonomous_task(
        ctx,
        db,
        platform,
        task_id,
        payload,
        clock,
        platform_session_factory=request.app.state.platform_session_factory,
        settings=settings,
        secret_box=box,
        engine_pool=getattr(request.app.state, "tenant_engine_pool", None),
        inner_model_builder=inner_model_builder,
    )


def _autonomous_stream_responses() -> dict[int | str, dict[str, object]]:
    responses = contract_examples(_SAMPLE_AUTONOMOUS_TASK)
    responses[200]["description"] = (
        "NDJSON（application/x-ndjson）逐行流式推进响应：依次输出 task_snapshot、"
        "step_started、step_completed、done（或中途撤权/冲突时的 error 帧）；"
        "首帧前权限、状态或版本校验失败直接返回标准 HTTP 错误码。"
    )
    responses[200]["content"] = {
        p3a.AUTONOMOUS_STREAM_MEDIA_TYPE: {},
        "application/json": {"example": _SAMPLE_AUTONOMOUS_TASK.model_dump(mode="json")},
    }
    return responses


@router.post(
    "/autonomous/tasks/{task_id}/stream",
    operation_id="streamAnalysisAutonomousTask",
    summary="以 NDJSON 实时流式连续推进多步自主探索并即时响应暂停、终止与撤权",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=_autonomous_stream_responses(),
    response_model=None,
)
async def stream_autonomous_task(
    task_id: UUID,
    payload: p3a.StreamAutonomousTaskRequest,
    request: Request,
    settings: SettingsDep,
    box: SecretBoxDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    inner_model_builder: AiInnerModelBuilderDep,
) -> StreamingResponse:
    guard_ctx, initial_snapshot, stream_step_limit, stream_id = await service.prepare_autonomous_task_stream(
        ctx,
        db,
        platform,
        task_id,
        payload,
        clock,
    )
    stream_iter = service.iter_autonomous_task_stream(
        guard_ctx,
        task_id=task_id,
        stream_id=stream_id,
        initial_snapshot=initial_snapshot,
        stream_step_limit=stream_step_limit,
        payload=payload,
        platform_session_factory=request.app.state.platform_session_factory,
        settings=settings,
        secret_box=box,
        clock=clock,
        engine_pool=getattr(request.app.state, "tenant_engine_pool", None),
        inner_model_builder=inner_model_builder,
        is_disconnected=request.is_disconnected,
    )
    return StreamingResponse(
        stream_iter,
        media_type=p3a.AUTONOMOUS_STREAM_MEDIA_TYPE,
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/autonomous/tasks/{task_id}/pause",
    operation_id="pauseAnalysisAutonomousTask",
    summary="暂停进行中的自主探索任务",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_AUTONOMOUS_TASK),
)
async def pause_autonomous_task(
    task_id: UUID,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3a.AutonomousTaskItem:
    return await service.pause_autonomous_task(ctx, db, platform, task_id, clock)


@router.post(
    "/autonomous/tasks/{task_id}/resume",
    operation_id="resumeAnalysisAutonomousTask",
    summary="恢复已暂停的自主探索任务",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_AUTONOMOUS_TASK),
)
async def resume_autonomous_task(
    task_id: UUID,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3a.AutonomousTaskItem:
    return await service.resume_autonomous_task(ctx, db, platform, task_id, clock)


@router.post(
    "/autonomous/tasks/{task_id}/stop",
    operation_id="stopAnalysisAutonomousTask",
    summary="终止自主探索任务并保留工作副本与核查轨迹",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_AUTONOMOUS_TASK),
)
async def stop_autonomous_task(
    task_id: UUID,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3a.AutonomousTaskItem:
    return await service.stop_autonomous_task(ctx, db, platform, task_id, clock)


@router.post(
    "/autonomous/tasks/{task_id}/undo",
    operation_id="undoAnalysisAutonomousStep",
    summary="确定性撤回最近一步自主探索工作副本改动（不退还已消耗预算）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_AUTONOMOUS_TASK),
)
async def undo_autonomous_step(
    task_id: UUID,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3a.AutonomousTaskItem:
    return await service.undo_last_step(ctx, db, platform, task_id, clock)


@router.post(
    "/autonomous/tasks/{task_id}/apply-draft",
    operation_id="applyAnalysisAutonomousDraft",
    summary="将自主探索工作副本写入调用者个人草稿（强校验基线画布版本与草稿修订号，绝不覆写正式画布）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_APPLY_DRAFT),
)
async def apply_autonomous_draft(
    task_id: UUID,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    payload: p3a.ApplyAutonomousDraftRequest | None = None,
) -> p3a.ApplyAutonomousDraftResponse:
    return await service.apply_task_to_draft(ctx, db, platform, task_id, clock, payload=payload)


@router.get(
    "/canvases/{canvas_id}/proactive-insights",
    operation_id="getAnalysisProactiveInsights",
    summary="查看指定画布的主动分析洞察（租户关闭时返回 disabled=true 且结果为空）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_PROACTIVE_INSIGHTS),
)
async def get_proactive_insights(
    canvas_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p3a.ProactiveInsightsResponse:
    return await service.get_proactive_insights(ctx, db, platform, canvas_id)


@router.post(
    "/canvases/{canvas_id}/proactive-insights",
    operation_id="generateAnalysisProactiveInsights",
    summary="经核准模型网关为指定画布生成分级主动分析洞察（租户关闭时强制返回 403）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_EXECUTE),
    responses=contract_examples(_SAMPLE_PROACTIVE_INSIGHTS),
)
async def generate_proactive_insights(
    canvas_id: UUID,
    payload: p3a.GenerateProactiveInsightsRequest,
    request: Request,
    settings: SettingsDep,
    box: SecretBoxDep,
    clock: ClockDep,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    inner_model_builder: AiInnerModelBuilderDep,
) -> p3a.ProactiveInsightsResponse:
    return await service.generate_proactive_insights(
        ctx,
        db,
        platform,
        canvas_id,
        payload,
        clock,
        platform_session_factory=request.app.state.platform_session_factory,
        settings=settings,
        secret_box=box,
        engine_pool=getattr(request.app.state, "tenant_engine_pool", None),
        inner_model_builder=inner_model_builder,
    )


@router.get(
    "/autonomous/budget",
    operation_id="getAnalysisAutonomousBudget",
    summary="查看 AI 自主探索与主动洞察预算配置上限与用量汇总",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_BUDGET_SUMMARY),
)
async def get_autonomous_budget(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    project_id: Annotated[UUID | None, Query()] = None,
    canvas_id: Annotated[UUID | None, Query()] = None,
) -> p3a.AutonomousBudgetSummaryResponse:
    return await service.get_autonomous_budget_summary(ctx, db, platform, project_id=project_id, canvas_id=canvas_id)


_SAMPLE_MODEL_ACCESS_RECORDS = p3a.ModelAccessRecordListResponse(
    items=[
        p3a.ModelAccessRecordItem(
            id=1,
            run_id=UUID(int=301),
            scene="analysis_chat",
            access_scope="autonomous_explore",
            canvas_id=UUID(int=10),
            task_id=UUID(int=201),
            conversation_id=None,
            employee_id=UUID(int=20),
            attempt="primary",
            request_no=1,
            provider_code="deepseek",
            model_id=UUID(int=401),
            model_name="deepseek-chat",
            key_source="platform",
            effective_model_access_level=dto.DatasetModelAccessLevel.SUMMARY,
            source_ids=[f"dataset:{UUID(int=501)}"],
            payload_bytes=1240,
            catalog_count=1,
            group_count=4,
            sample_row_count=0,
            input_tokens=320,
            output_tokens=180,
            cost_cny="0.002080",
            latency_ms=420,
            dispatched_to_provider=True,
            outcome="ok",
            recheck_result="passed",
            denied_reason=None,
            created_at=datetime(2026, 12, 16, 10, 0, tzinfo=UTC),
        )
    ],
    total=1,
    page=1,
    page_size=20,
    can_audit_tenant=False,
)


@router.get(
    "/model-access-records",
    operation_id="listAnalysisModelAccessRecords",
    summary="按画布、任务或会话受权查询统一分析模型访问审计记录（零密钥、零业务明文）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_MODEL_ACCESS_RECORDS),
)
async def list_model_access_records(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    canvas_id: Annotated[UUID | None, Query(description="按画布编号筛选（校验当前画布与来源读权）")] = None,
    task_id: Annotated[UUID | None, Query(description="按自主探索或主动洞察任务编号筛选")] = None,
    conversation_id: Annotated[UUID | None, Query(description="按分析对话会话编号筛选")] = None,
    run_id: Annotated[UUID | None, Query(description="按 AI 运行编号筛选")] = None,
    access_scope: Annotated[p3a.ModelAccessScope | None, Query(description="按调用子场景筛选")] = None,
    outcome: Annotated[p3a.ModelAccessOutcome | None, Query(description="按调用结果筛选")] = None,
    recheck_result: Annotated[p3a.ModelAccessRecheckResult | None, Query(description="按重验与拦截结果筛选")] = None,
    effective_model_access_level: Annotated[
        dto.DatasetModelAccessLevel | None,
        Query(description="按实际生效模型数据访问档位筛选"),
    ] = None,
    scope: Annotated[
        p3a.ModelAccessViewScope,
        Query(description="查询视角：mine 仅本人；tenant 需 audit:log:read 审阅受权画布与来源"),
    ] = "mine",
    employee_id: Annotated[
        UUID | None,
        Query(description="按执行员工筛选（查他人需 audit:log:read 且 scope=tenant）"),
    ] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor_created_at: Annotated[
        datetime | None, Query(description="大租户游标分页时间锚点（须与 cursor_id 成对传递）")
    ] = None,
    cursor_id: Annotated[
        int | None, Query(ge=1, description="大租户游标分页记录编号锚点（须与 cursor_created_at 成对传递）")
    ] = None,
) -> p3a.ModelAccessRecordListResponse:
    return await service.list_model_access_records(
        ctx,
        db,
        platform,
        canvas_id=canvas_id,
        task_id=task_id,
        conversation_id=conversation_id,
        run_id=run_id,
        access_scope=access_scope,
        outcome=outcome,
        recheck_result=recheck_result,
        effective_model_access_level=effective_model_access_level,
        scope=scope,
        employee_id=employee_id,
        page=page,
        page_size=page_size,
        cursor_created_at=cursor_created_at,
        cursor_id=cursor_id,
        clock=clock,
    )


# ---------------------------------------------------------------------------
# 第四阶段 · 实时协作、三方冲突合并、成果审核、外链分享与套餐配额（#362 / #363 / #364）
# ---------------------------------------------------------------------------

_P4_TS = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
_P4_EXPIRES = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
_SAMPLE_PRESENCE_RESPONSE = p4c.CanvasPresenceResponse(
    canvas_id=UUID(int=10),
    server_version=2,
    ttl_seconds=90,
    items=[
        p4c.CanvasCollaboratorPresenceItem(
            employee_id=UUID(int=20),
            display_name="张明",
            is_self=True,
            focused_node_id="n1",
            locked_node_id="n1",
            lock_acquired_at=_P4_TS,
            base_version=2,
            last_seen_at=_P4_TS,
            expires_at=_P4_TS,
        )
    ],
)
_SAMPLE_MERGE_PREVIEW = p4c.CanvasThreeWayMergePreviewResponse(
    canvas_id=UUID(int=10),
    base_version=1,
    server_version=2,
    can_auto_merge=True,
    conflicts=[],
    merged_name="华东价格分析",
    merged_definition={"schema_version": 2, "nodes": [], "edges": []},
    merged_parameters=[],
    summary=p4c.CanvasThreeWayMergeSummary(
        added_nodes=1,
        updated_nodes=0,
        removed_nodes=0,
        added_edges=0,
        updated_edges=0,
        removed_edges=0,
        conflict_count=0,
    ),
)
_SAMPLE_MERGE_APPLY = p4c.CanvasThreeWayMergeApplyResponse(
    canvas_id=UUID(int=10),
    base_version=1,
    previous_server_version=2,
    merged_version=3,
    resolved_conflict_count=0,
    python_confirmations_cleared=False,
    merged_name="华东价格分析",
    merged_definition={"schema_version": 2, "nodes": [], "edges": []},
    merged_parameters=[],
)
_SAMPLE_REVIEW_ITEM = p4c.DeliverableReviewItem(
    id=UUID(int=30),
    project_id=None,
    target_kind=p4c.AnalysisDeliverableKind.CANVAS,
    target_id=UUID(int=10),
    target_version=2,
    title="华东价格分析",
    summary="请复核门店均价口径",
    status=p4c.AnalysisDeliverableReviewStatus.PENDING,
    requester_employee_id=UUID(int=20),
    requester_name="张明",
    reviewer_employee_id=UUID(int=21),
    reviewer_name="李敏",
    decision_note=None,
    decided_by_employee_id=None,
    decided_by_name=None,
    decided_at=None,
    version=1,
    can_decide=True,
    can_cancel=False,
    created_at=_P4_TS,
    updated_at=_P4_TS,
)
_SAMPLE_SHARE_ITEM = p4s.ShareLinkItem(
    id=UUID(int=40),
    project_id=None,
    target_kind=p4s.AnalysisShareTargetKind.REPORT_SNAPSHOT,
    target_id=UUID(int=50),
    target_version=1,
    title="Q4 市场价格静态月报",
    token_prefix="shr_a1b2",
    allow_embed=False,
    frame_ancestors=[],
    max_views=100,
    view_count=1,
    expires_at=_P4_EXPIRES,
    revoked_at=None,
    revoke_reason=None,
    is_active=True,
    status="active",
    creator_employee_id=UUID(int=20),
    last_accessed_at=_P4_TS,
    created_at=_P4_TS,
    updated_at=_P4_TS,
)
_SAMPLE_CREATE_SHARE = p4s.CreateShareLinkResponse(
    item=_SAMPLE_SHARE_ITEM,
    share_token="shr_sample_only_shown_once",
    public_path="/share/demo/shr_sample_only_shown_once",
    api_path="/api/v1/public/analysis-shares/demo/shr_sample_only_shown_once",
)
_SAMPLE_SHARE_LIST = p4s.ShareLinkListResponse(
    items=[_SAMPLE_SHARE_ITEM],
    sharing_enabled=False,
    embed_enabled=False,
    max_ttl_days=30,
)
_SAMPLE_SHARE_LOGS = p4s.ShareLinkAccessLogListResponse(
    items=[
        p4s.ShareLinkAccessLogItem(
            id=UUID(int=41),
            share_link_id=UUID(int=40),
            outcome=p4s.AnalysisShareAccessOutcome.ALLOWED,
            denied_reason=None,
            is_embed=False,
            client_ip_hash="0" * 64,
            referer_origin=None,
            accessed_at=_P4_TS,
        )
    ]
)
_SAMPLE_PUBLIC_SHARE = p4s.PublicAnalysisShareResponse(
    share_link_id=UUID(int=40),
    tenant_code="demo",
    target_kind=p4s.AnalysisShareTargetKind.REPORT_SNAPSHOT,
    title="Q4 市场价格静态月报",
    target_version=1,
    allow_embed=False,
    expires_at=_P4_EXPIRES,
    view_count=1,
    max_views=100,
    generated_at=_P4_TS,
    provenance_summary={"target_version": 1},
    report_content_json={"type": "doc", "content": []},
    report_blocks=[],
    dashboard_widgets=[],
)
_SAMPLE_QUOTAS_SUMMARY = p4q.AnalysisQuotasSummaryResponse(
    plan_code="standard",
    plan_name="标准版套餐",
    max_analysis_projects=50,
    max_analysis_concurrent_runs=6,
    effective_concurrent_runs_limit=6,
    max_analysis_schedules=20,
    max_analysis_share_links=20,
    analysis_history_retention_days=90,
    external_sharing_enabled=False,
    external_embed_enabled=False,
    items=[
        p4q.AnalysisQuotaUsageItem(
            key="analysis_projects",
            label="活跃分析项目",
            used=1,
            limit=50,
            remaining=49,
            unit="个",
            exceeded=False,
        )
    ],
    fairness=p4q.FairnessSchedulerSnapshot(
        global_max_concurrent=16,
        active_total=0,
        queued_total=0,
        tenant_active=0,
        tenant_queued=0,
        effective_tenant_limit=6,
    ),
)


@router.get(
    "/canvases/{canvas_id}/presence",
    operation_id="getCanvasPresence",
    summary="查看画布当前在线协作者状态与节点软锁",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_PRESENCE_RESPONSE),
)
async def get_canvas_presence(
    canvas_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p4c.CanvasPresenceResponse:
    return await service.get_canvas_presence(ctx, db, platform, canvas_id, clock)


@router.post(
    "/canvases/{canvas_id}/presence",
    operation_id="heartbeatCanvasPresence",
    summary="续期画布在线协作者心跳或申请/释放互斥节点软锁",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_PRESENCE_RESPONSE),
)
async def heartbeat_canvas_presence(
    canvas_id: UUID,
    payload: p4c.CanvasPresenceHeartbeatRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p4c.CanvasPresenceResponse:
    return await service.heartbeat_canvas_presence(ctx, db, platform, canvas_id, payload, clock)


_SAMPLE_WS_TICKET_RESPONSE = p4c.CanvasCollabWsTicketResponse(
    ticket="00000000000040008000000000000001.example_ephemeral_ws_ticket_token_32bytes",
    protocol="zghmvp-crdt.v1",
    ws_path="/api/v1/tenant/analysis/canvases/00000000-0000-4000-8000-000000000001/collab/ws",
    expires_at=_P4_EXPIRES,
    base_version=1,
    server_epoch=1,
    can_edit=True,
)


@router.post(
    "/canvases/{canvas_id}/collab/ws-ticket",
    operation_id="issueCanvasCollabWsTicket",
    summary="签发 30 秒一次性画布 CRDT 实时协同 WebSocket 握手票据（经子协议头提交，禁止放入 URL）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_WS_TICKET_RESPONSE),
)
async def issue_canvas_collab_ws_ticket(
    canvas_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p4c.CanvasCollabWsTicketResponse:
    return await service.issue_canvas_collab_ws_ticket(ctx, db, platform, canvas_id, clock)


@ws_router.websocket("/canvases/{canvas_id}/collab/ws", name="canvas_collab_ws")
async def canvas_collab_ws(
    websocket: WebSocket,
    canvas_id: UUID,
    clock: ClockDep,
) -> None:
    await service.handle_canvas_collab_websocket(websocket, canvas_id, clock=clock)


@router.post(
    "/canvases/{canvas_id}/merge-preview",
    operation_id="previewCanvasThreeWayMerge",
    summary="基于历史基线版本预览画布三方差异与冲突项",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_MERGE_PREVIEW),
)
async def preview_canvas_merge(
    canvas_id: UUID,
    payload: p4c.CanvasThreeWayMergePreviewRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p4c.CanvasThreeWayMergePreviewResponse:
    return await service.preview_canvas_three_way_merge(ctx, db, platform, canvas_id, payload)


@router.post(
    "/canvases/{canvas_id}/merge-apply",
    operation_id="applyCanvasThreeWayMerge",
    summary="按逐项人工冲突决议正式落盘画布三方合并并递增版本",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_MERGE_APPLY),
)
async def apply_canvas_merge(
    canvas_id: UUID,
    payload: p4c.CanvasThreeWayMergeApplyRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> p4c.CanvasThreeWayMergeApplyResponse:
    return await service.apply_canvas_three_way_merge(ctx, db, platform, canvas_id, payload, box, settings, clock)


@router.post(
    "/reviews",
    operation_id="createAnalysisDeliverableReview",
    summary="提交画布/报告/仪表盘成果审核申请（双人防自审并经由 notify 发送通知）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_REVIEW_ITEM),
)
async def create_deliverable_review(
    payload: p4c.CreateDeliverableReviewRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    platform_engine: PlatformEngineDep,
    clock: ClockDep,
) -> p4c.DeliverableReviewItem:
    return await service.create_deliverable_review(ctx, db, platform, payload, clock, platform_engine=platform_engine)


@router.get(
    "/reviews",
    operation_id="listAnalysisDeliverableReviews",
    summary="查看当前用户有权访问的分析成果审核工单列表",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(p4c.DeliverableReviewListResponse(items=[_SAMPLE_REVIEW_ITEM])),
)
async def list_deliverable_reviews(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    target_kind: Annotated[p4c.AnalysisDeliverableKind | None, Query()] = None,
    target_id: Annotated[UUID | None, Query()] = None,
    project_id: Annotated[UUID | None, Query()] = None,
    status: Annotated[p4c.AnalysisDeliverableReviewStatus | None, Query()] = None,
) -> p4c.DeliverableReviewListResponse:
    return await service.list_deliverable_reviews(
        ctx,
        db,
        platform=platform,
        target_kind=target_kind,
        target_id=target_id,
        project_id=project_id,
        status=status,
    )


@router.post(
    "/reviews/{review_id}/decision",
    operation_id="decideAnalysisDeliverableReview",
    summary="对分析成果审核工单作出批准、退回修改或撤回裁决",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_REVIEW_ITEM),
)
async def decide_deliverable_review(
    review_id: UUID,
    payload: p4c.DecideDeliverableReviewRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    platform_engine: PlatformEngineDep,
    clock: ClockDep,
) -> p4c.DeliverableReviewItem:
    return await service.decide_deliverable_review(
        ctx, db, platform, review_id, payload, clock, platform_engine=platform_engine
    )


@router.post(
    "/share-links",
    operation_id="createAnalysisShareLink",
    summary="创建默认关闭的外部只读分享链接或受控 iframe 嵌入凭证（明文令牌仅返回一次）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(_SAMPLE_CREATE_SHARE),
)
async def create_share_link(
    payload: p4s.CreateShareLinkRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> p4s.CreateShareLinkResponse:
    return await service.create_share_link(ctx, db, platform, payload=payload, box=box, settings=settings, clock=clock)


@router.get(
    "/share-links",
    operation_id="listAnalysisShareLinks",
    summary="查看当前用户有权管理的外部只读分享链接清单（不含明文令牌与哈希）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_SHARE_LIST),
)
async def list_share_links(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    target_kind: Annotated[p4s.AnalysisShareTargetKind | None, Query()] = None,
    target_id: Annotated[UUID | None, Query()] = None,
    include_revoked: Annotated[bool, Query()] = True,
) -> p4s.ShareLinkListResponse:
    return await service.list_share_links(
        ctx,
        db,
        platform,
        target_kind=target_kind,
        target_id=target_id,
        include_revoked=include_revoked,
        clock=clock,
    )


@router.post(
    "/share-links/{share_link_id}/revoke",
    operation_id="revokeAnalysisShareLink",
    summary="即时撤销外部只读分享链接（软撤销并保留访问审计台账）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_SHARE_ITEM),
)
async def revoke_share_link(
    share_link_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    payload: p4s.RevokeShareLinkRequest | None = None,
) -> p4s.ShareLinkItem:
    return await service.revoke_share_link(ctx, db, platform, share_link_id=share_link_id, payload=payload, clock=clock)


@router.get(
    "/share-links/{share_link_id}/access-logs",
    operation_id="listAnalysisShareLinkAccessLogs",
    summary="查看指定外链最近访问与拒绝台账（零明文令牌、零明文 IP、零业务行）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_SHARE_LOGS),
)
async def list_share_link_access_logs(
    share_link_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
) -> p4s.ShareLinkAccessLogListResponse:
    return await service.list_share_link_access_logs(ctx, db, platform, share_link_id=share_link_id)


@router.get(
    "/internal-shares/{asset_type}/{asset_id}",
    operation_id="listAnalysisInternalShares",
    summary="查看分析画布、仪表盘或报告的细粒度内部分享列表（覆盖用户/部门/角色/项目及六项操作开关）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(
        p4s.InternalShareListResponse(
            asset_type=p4s.AnalysisShareAssetType.DASHBOARD,
            asset_id=UUID("00000000-0000-4000-8000-000000000401"),
            asset_name="华东渠道经营全景仪表盘",
            asset_version=2,
            my_capabilities=p4s.InternalShareCapabilitiesView(
                can_view=True,
                can_interact=True,
                can_run=True,
                can_edit=True,
                can_export=True,
                can_reshare=True,
                is_owner=True,
                via_manage_permission=False,
                can_manage_all_entries=True,
            ),
            items=[],
        )
    ),
)
async def list_internal_shares(
    asset_type: p4s.AnalysisShareAssetType,
    asset_id: UUID,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p4s.InternalShareListResponse:
    return await service.list_internal_shares(
        ctx,
        db,
        platform,
        asset_type=asset_type,
        asset_id=asset_id,
        clock=clock,
    )


@router.put(
    "/internal-shares/{asset_type}/{asset_id}",
    operation_id="replaceAnalysisInternalShares",
    summary="更新分析画布、仪表盘或报告的细粒度内部分享配置（严格不转授底层数据，再次分享严防提权）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(
        p4s.InternalShareListResponse(
            asset_type=p4s.AnalysisShareAssetType.DASHBOARD,
            asset_id=UUID("00000000-0000-4000-8000-000000000401"),
            asset_name="华东渠道经营全景仪表盘",
            asset_version=3,
            my_capabilities=p4s.InternalShareCapabilitiesView(
                can_view=True,
                can_interact=True,
                can_run=True,
                can_edit=True,
                can_export=True,
                can_reshare=True,
                is_owner=True,
                via_manage_permission=False,
                can_manage_all_entries=True,
            ),
            items=[],
        )
    ),
)
async def replace_internal_shares(
    asset_type: p4s.AnalysisShareAssetType,
    asset_id: UUID,
    payload: p4s.ReplaceInternalSharesRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p4s.InternalShareListResponse:
    return await service.replace_internal_shares(
        ctx,
        db,
        platform,
        asset_type=asset_type,
        asset_id=asset_id,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/governance/standalone-datasets",
    operation_id="listStandaloneGovernanceDatasets",
    summary="租户管理员只读查看本租户独立私有文件集与派生集治理元数据清单（不含私有内容）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(
        gov.StandaloneGovernanceAssetListResponse(
            items=[
                gov.StandaloneGovernanceAssetItem(
                    asset_type="file_dataset",
                    asset_id=UUID("00000000-0000-4000-8000-000000000501"),
                    name="华东门店历史台账",
                    version=2,
                    owner_employee_id=UUID("00000000-0000-4000-8000-000000000301"),
                    owner_display_name="员工甲一",
                    owner_active=True,
                    share_or_policy_count=1,
                    updated_at=datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
                )
            ],
            total=1,
        )
    ),
)
async def list_standalone_governance_datasets(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    asset_type: gov.StandaloneGovernanceDatasetType | None = None,
    owner_employee_id: UUID | None = None,
    keyword: Annotated[str | None, Query(max_length=80)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> gov.StandaloneGovernanceAssetListResponse:
    return await service.list_standalone_governance_datasets(
        ctx,
        db,
        platform,
        asset_type=asset_type,
        owner_employee_id=owner_employee_id,
        keyword=keyword,
        limit=limit,
        clock=clock,
    )


@router.post(
    "/governance/standalone-datasets/{dataset_id}/transfer-owner",
    operation_id="transferStandaloneDatasetOwner",
    summary="租户管理员受控移交独立私有文件集或派生集所有权（保留既有策略不自动撤销，强制乐观锁与审计）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_DATASET_MANAGE),
    responses=contract_examples(
        gov.StandaloneAssetOwnershipTransferResponse(
            asset_type="file_dataset",
            asset_id=UUID("00000000-0000-4000-8000-000000000501"),
            name="华东门店历史台账",
            previous_owner_employee_id=UUID("00000000-0000-4000-8000-000000000301"),
            new_owner_employee_id=UUID("00000000-0000-4000-8000-000000000302"),
            version=3,
            transferred_at=datetime(2026, 12, 18, 10, 5, tzinfo=UTC),
        )
    ),
)
async def transfer_standalone_dataset_owner(
    dataset_id: UUID,
    payload: gov.StandaloneAssetOwnershipTransferRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> gov.StandaloneAssetOwnershipTransferResponse:
    return await service.transfer_standalone_dataset_owner(
        ctx,
        db,
        platform,
        dataset_id=dataset_id,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/governance/standalone-assets",
    operation_id="listStandaloneGovernanceAssets",
    summary="租户管理员只读查看本租户独立画布、仪表盘与报告治理元数据清单（不含私有内容）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(
        gov.StandaloneGovernanceAssetListResponse(
            items=[
                gov.StandaloneGovernanceAssetItem(
                    asset_type="dashboard",
                    asset_id=UUID("00000000-0000-4000-8000-000000000401"),
                    name="华东渠道经营全景仪表盘",
                    version=2,
                    owner_employee_id=UUID("00000000-0000-4000-8000-000000000301"),
                    owner_display_name="员工甲一",
                    owner_active=True,
                    share_or_policy_count=1,
                    updated_at=datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
                )
            ],
            total=1,
        )
    ),
)
async def list_standalone_governance_assets(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
    asset_type: gov.StandaloneGovernanceCanvasAssetType | None = None,
    owner_employee_id: UUID | None = None,
    keyword: Annotated[str | None, Query(max_length=80)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> gov.StandaloneGovernanceAssetListResponse:
    return await service.list_standalone_governance_assets(
        ctx,
        db,
        platform,
        asset_type=asset_type,
        owner_employee_id=owner_employee_id,
        keyword=keyword,
        limit=limit,
        clock=clock,
    )


@router.post(
    "/governance/standalone-assets/{asset_type}/{asset_id}/transfer-owner",
    operation_id="transferStandaloneAssetOwner",
    summary="租户管理员受控移交独立画布、仪表盘或报告所有权（保留既有显式分享，强制乐观锁与审计）",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_MANAGE),
    responses=contract_examples(
        gov.StandaloneAssetOwnershipTransferResponse(
            asset_type="dashboard",
            asset_id=UUID("00000000-0000-4000-8000-000000000401"),
            name="华东渠道经营全景仪表盘",
            previous_owner_employee_id=UUID("00000000-0000-4000-8000-000000000301"),
            new_owner_employee_id=UUID("00000000-0000-4000-8000-000000000302"),
            version=3,
            transferred_at=datetime(2026, 12, 18, 10, 5, tzinfo=UTC),
        )
    ),
)
async def transfer_standalone_asset_owner(
    asset_type: gov.StandaloneGovernanceCanvasAssetType,
    asset_id: UUID,
    payload: gov.StandaloneAssetOwnershipTransferRequest,
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> gov.StandaloneAssetOwnershipTransferResponse:
    return await service.transfer_standalone_asset_owner(
        ctx,
        db,
        platform,
        asset_type=asset_type,
        asset_id=asset_id,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/quotas",
    operation_id="getAnalysisQuotas",
    summary="查看当前租户商业套餐分析配额、实时用量与多租户公平调度器快照",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_SAMPLE_QUOTAS_SUMMARY),
)
async def get_analysis_quotas(
    ctx: TenantContextDep,
    db: TenantWriteSession,
    platform: PlatformSessionDep,
    clock: ClockDep,
) -> p4q.AnalysisQuotasSummaryResponse:
    return await service.get_analysis_quotas_summary(ctx, db, platform, now=clock())


def _resolve_request_self_origin(request: Request) -> str | None:
    """结合反代 X-Forwarded-Proto 与 Host 还原当前服务自身 origin（用于区分同源查看器 Referer 与外部父站）。"""
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    scheme = forwarded_proto if forwarded_proto in {"http", "https"} else request.url.scheme.lower()
    host = (request.headers.get("host") or request.url.netloc or "").strip()
    if not host or scheme not in {"http", "https"}:
        return None
    return f"{scheme}://{host}"


def _parse_bool_header(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes"}


@public_router.get(
    "/embed-policy",
    operation_id="getPublicAnalysisShareEmbedPolicy",
    summary="供边缘反代 auth_request 实时评估外链 HTML 导航页受控 iframe 嵌入头策略（无业务数据、fail-closed）",
    status_code=204,
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.PUBLIC),
)
async def get_public_analysis_share_embed_policy(
    request: Request,
    platform: PlatformSessionDep,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> Response:
    client_ip = get_client_ip() or (request.client.host if request.client else None)
    engine_pool = getattr(request.app.state, "tenant_engine_pool", None)
    policy_headers = await service.evaluate_public_share_embed_policy(
        platform,
        request.headers.get("x-share-tenant"),
        request.headers.get("x-share-token"),
        is_embed=_parse_bool_header(request.headers.get("x-share-embed")),
        client_ip=client_ip,
        parent_referer=request.headers.get("x-share-parent-referer"),
        request_self_origin=_resolve_request_self_origin(request),
        box=box,
        settings=settings,
        clock=clock,
        engine_pool=engine_pool,
    )
    return Response(status_code=204, headers=policy_headers)


@public_router.get(
    "/{tenant_code}/{token}",
    operation_id="getPublicAnalysisShare",
    summary="经由有效限时外链公开只读查看已授权静态报告快照或仪表盘（Q47 默认关闭）",
    openapi_extra=route_policy(RouteCategory.PUBLIC),
    responses=contract_examples(_SAMPLE_PUBLIC_SHARE),
)
async def get_public_analysis_share(
    tenant_code: str,
    token: str,
    request: Request,
    response: Response,
    platform: PlatformSessionDep,
    box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
    embed: Annotated[bool, Query()] = False,
) -> p4s.PublicAnalysisShareResponse:
    client_ip = get_client_ip() or (request.client.host if request.client else None)
    request_origin = request.headers.get("origin")
    referer_origin = request.headers.get("referer")
    request_self_origin = _resolve_request_self_origin(request)
    engine_pool = getattr(request.app.state, "tenant_engine_pool", None)
    try:
        payload, security_headers = await service.access_public_share_link(
            platform,
            tenant_code,
            token,
            is_embed=embed,
            client_ip=client_ip,
            referer_origin=referer_origin,
            request_origin=request_origin,
            request_self_origin=request_self_origin,
            box=box,
            settings=settings,
            clock=clock,
            engine_pool=engine_pool,
        )
    except AppError:
        raise
    except Exception:
        logger.exception("公开外链访问发生未预期异常")
        default_headers = service.build_public_share_security_headers(allow_embed=False)
        raise AppError(ErrorCode.NOT_FOUND, "分享链接不存在或已失效", headers=default_headers) from None
    for header_name, header_value in security_headers.items():
        response.headers[header_name] = header_value
    return payload
