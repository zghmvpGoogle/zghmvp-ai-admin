"""租户数据集、画布与分析配方。"""

from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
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
from app.core.deps import PlatformSessionDep, SecretBoxDep, SettingsDep, TenantWriteSession
from app.core.errors import AppError, ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.analysis import schemas as dto
from app.modules.analysis import service
from app.modules.analysis.schemas import DatasetChange, DatasetList, DatasetRename, DatasetSave

router = APIRouter(prefix="/tenant/analysis", tags=["analysis"])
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
                "grants": [],
                "can_edit": True,
                "is_owner": True,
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
    clock: ClockDep,
) -> dto.AnalysisNodeCommentItem:
    return await service.create_node_comment(ctx, db, platform, canvas_id, payload, clock)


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


_EMPTY = dto.DraftResponse(draft=None, revision=None, conflict=False, unavailable=False)


@router.get(
    "/draft",
    operation_id="getAnalysisDraft",
    summary="查看本人的工作副本，失去编辑权时仅返回丢弃所需的修订号",
    openapi_extra=route_policy(RouteCategory.TENANT, ANALYSIS_CANVAS_READ),
    responses=contract_examples(_EMPTY),
)
async def get_draft(
    ctx: TenantContextDep, db: TenantWriteSession, platform: PlatformSessionDep, canvas_id: UUID | None = None
) -> dto.DraftResponse:
    return await service.get_draft(ctx, db, platform, canvas_id)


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
) -> dto.DraftResponse:
    return await service.discard_draft(ctx, db, platform, clock, canvas_id, revision)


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
        "description": "经二次授权复核后的可复核分析导出文件流（.xlsx 或 UTF-8-SIG .csv）",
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
    summary="在服务端全量计算目标节点并生成可复核 Excel/CSV 导出",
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
