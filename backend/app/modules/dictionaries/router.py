"""租户数据字典 HTTP 路由（10 个租户类接口，路由级权限判定）。

v1 尚无业务表引用字典项，首个引用字典项的业务切片须同 PR 为删除字典项加上引用检查。
"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response, status

from app.auth.guard import ClockDep, TenantContextDep, enforce_route_policy
from app.auth.permissions import (
    DICTIONARY_ITEM_UPDATE,
    DICTIONARY_TYPE_CREATE,
    DICTIONARY_TYPE_DELETE,
    DICTIONARY_TYPE_READ,
    DICTIONARY_TYPE_UPDATE,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantReadSession, TenantWriteSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.dictionaries import service
from app.modules.dictionaries.schemas import (
    CreateDictionaryItemRequest,
    CreateDictionaryTypeRequest,
    DictionaryItemColor,
    DictionaryItemResponse,
    DictionaryStatus,
    DictionaryTypeDetailResponse,
    DictionaryTypeListResponse,
    DictionaryTypeSortField,
    DictionaryTypeSummary,
    ReorderDictionaryItemsRequest,
    UpdateDictionaryItemRequest,
    UpdateDictionaryTypeRequest,
    UpdateDictionaryTypeStatusRequest,
)

router = APIRouter(
    prefix="/tenant/dictionaries",
    tags=["dictionaries"],
    dependencies=[Depends(enforce_route_policy)],
)

_SAMPLE_TS = datetime(2026, 4, 12, 8, 0, 0, tzinfo=UTC)

_DICT_ITEM_EXAMPLE = DictionaryItemResponse(
    item_id=UUID("22222222-2222-4222-8222-222222222222"),
    value="active",
    label="正常",
    color=DictionaryItemColor.SUCCESS,
    status=DictionaryStatus.ENABLED,
    remark=None,
    builtin=True,
    sort_order=1,
    version=1,
)

_DICT_TYPE_SUMMARY_EXAMPLE = DictionaryTypeSummary(
    type_id=UUID("11111111-1111-4111-8111-111111111111"),
    code="member_status",
    name="成员状态",
    description="租户成员在工作区内的启用与停用状态",
    status=DictionaryStatus.ENABLED,
    builtin=True,
    sort_order=1,
    item_count=2,
    updated_at=_SAMPLE_TS,
    version=1,
)

_DICT_TYPE_DETAIL_EXAMPLE = DictionaryTypeDetailResponse(
    type_id=UUID("11111111-1111-4111-8111-111111111111"),
    code="member_status",
    name="成员状态",
    description="租户成员在工作区内的启用与停用状态",
    status=DictionaryStatus.ENABLED,
    builtin=True,
    sort_order=1,
    item_count=1,
    updated_at=_SAMPLE_TS,
    version=1,
    items=[_DICT_ITEM_EXAMPLE],
)

_DICT_TYPE_LIST_EXAMPLE = DictionaryTypeListResponse(
    items=[_DICT_TYPE_SUMMARY_EXAMPLE],
    total=1,
    page=1,
    page_size=20,
)

_PERMISSION_DENIED_ERROR = ErrorResponse(
    code=ErrorCode.PERMISSION_DENIED,
    message="当前账号缺少访问该资源所需的权限",
)
_NOT_FOUND_ERROR = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="指定的字典对象不存在",
)
_VERSION_CONFLICT_ERROR = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="字典类型已被他人修改，请刷新后重试",
    detail={"current_version": 2},
)
_IN_USE_ERROR = ErrorResponse(
    code=ErrorCode.OBJECT_IN_USE,
    message="该字典类型下仍有 2 个字典项，请先清空后再删除",
    detail={"references": {"items": 2}},
)
_BUILTIN_READONLY_ERROR = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="内置字典类型不允许修改或删除",
    detail={
        "fields": [
            {
                "loc": ["path"],
                "code": "builtin_readonly",
                "message": "内置字典类型不允许修改或删除",
            }
        ]
    },
)


@router.get(
    "/types",
    operation_id="listDictionaryTypes",
    summary="分页查询数据字典类型列表",
    response_model=DictionaryTypeListResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, DICTIONARY_TYPE_READ),
    responses=contract_examples(
        _DICT_TYPE_LIST_EXAMPLE,
        errors={403: _PERMISSION_DENIED_ERROR},
    ),
)
async def list_dictionary_types_endpoint(
    _ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    page: Annotated[int, Query(ge=1, description="页码（从 1 开始）")] = 1,
    page_size: Annotated[int, Query(ge=1, description="每页条数")] = 20,
    sort: Annotated[DictionaryTypeSortField, Query(description="排序字段")] = "sort_order",
    keyword: Annotated[str | None, Query(min_length=1, max_length=64, description="按编码或名称模糊搜索")] = None,
    status_filter: Annotated[DictionaryStatus | None, Query(alias="status", description="按状态筛选")] = None,
) -> DictionaryTypeListResponse:
    return await service.list_dictionary_types(
        tenant_session,
        page=page,
        page_size=page_size,
        sort=sort,
        keyword=keyword,
        status_filter=status_filter,
    )


@router.get(
    "/types/{type_id}",
    operation_id="getDictionaryType",
    summary="获取数据字典类型详情及全部字典项",
    response_model=DictionaryTypeDetailResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, DICTIONARY_TYPE_READ),
    responses=contract_examples(
        _DICT_TYPE_DETAIL_EXAMPLE,
        errors={403: _PERMISSION_DENIED_ERROR, 404: _NOT_FOUND_ERROR},
    ),
)
async def get_dictionary_type_endpoint(
    type_id: Annotated[UUID, Path(description="字典类型编号")],
    _ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> DictionaryTypeDetailResponse:
    return await service.get_dictionary_type(tenant_session, type_id=type_id)


@router.post(
    "/types",
    operation_id="createDictionaryType",
    summary="新建数据字典类型",
    status_code=status.HTTP_201_CREATED,
    response_model=DictionaryTypeDetailResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, DICTIONARY_TYPE_CREATE),
    responses=contract_examples(
        _DICT_TYPE_DETAIL_EXAMPLE,
        status_code=201,
        errors={
            403: _PERMISSION_DENIED_ERROR,
            422: ErrorResponse(
                code=ErrorCode.VALIDATION_FAILED,
                message="字典类型编码或名称已存在",
                detail={
                    "fields": [
                        {
                            "loc": ["body", "code"],
                            "code": "code_taken",
                            "message": "字典类型编码「order_status」已存在",
                        }
                    ]
                },
            ),
        },
    ),
)
async def create_dictionary_type_endpoint(
    payload: CreateDictionaryTypeRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> DictionaryTypeDetailResponse:
    return await service.create_dictionary_type(ctx, tenant_session, platform_session, payload, clock=clock)


@router.put(
    "/types/{type_id}",
    operation_id="updateDictionaryType",
    summary="编辑数据字典类型",
    response_model=DictionaryTypeDetailResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, DICTIONARY_TYPE_UPDATE),
    responses=contract_examples(
        _DICT_TYPE_DETAIL_EXAMPLE,
        errors={
            403: _PERMISSION_DENIED_ERROR,
            404: _NOT_FOUND_ERROR,
            409: _VERSION_CONFLICT_ERROR,
            422: _BUILTIN_READONLY_ERROR,
        },
    ),
)
async def update_dictionary_type_endpoint(
    type_id: Annotated[UUID, Path(description="字典类型编号")],
    payload: UpdateDictionaryTypeRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> DictionaryTypeDetailResponse:
    return await service.update_dictionary_type(
        ctx, tenant_session, platform_session, type_id=type_id, payload=payload, clock=clock
    )


@router.post(
    "/types/{type_id}/status",
    operation_id="updateDictionaryTypeStatus",
    summary="启用或停用数据字典类型",
    response_model=DictionaryTypeDetailResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, DICTIONARY_TYPE_UPDATE),
    responses=contract_examples(
        _DICT_TYPE_DETAIL_EXAMPLE,
        errors={
            403: _PERMISSION_DENIED_ERROR,
            404: _NOT_FOUND_ERROR,
            409: _VERSION_CONFLICT_ERROR,
            422: _BUILTIN_READONLY_ERROR,
        },
    ),
)
async def update_dictionary_type_status_endpoint(
    type_id: Annotated[UUID, Path(description="字典类型编号")],
    payload: UpdateDictionaryTypeStatusRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> DictionaryTypeDetailResponse:
    return await service.update_dictionary_type_status(
        ctx,
        tenant_session,
        platform_session,
        type_id=type_id,
        payload=payload,
        clock=clock,
    )


@router.delete(
    "/types/{type_id}",
    operation_id="deleteDictionaryType",
    summary="删除数据字典类型",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra=route_policy(RouteCategory.TENANT, DICTIONARY_TYPE_DELETE),
    responses={
        204: {"description": "字典类型已删除"},
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _PERMISSION_DENIED_ERROR.model_dump(mode="json")}},
        },
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _NOT_FOUND_ERROR.model_dump(mode="json")}},
        },
        409: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _IN_USE_ERROR.model_dump(mode="json")}},
        },
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _BUILTIN_READONLY_ERROR.model_dump(mode="json")}},
        },
    },
)
async def delete_dictionary_type_endpoint(
    type_id: Annotated[UUID, Path(description="字典类型编号")],
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> Response:
    await service.delete_dictionary_type(ctx, tenant_session, platform_session, type_id=type_id, clock=clock)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/types/{type_id}/items",
    operation_id="createDictionaryItem",
    summary="新增数据字典项",
    status_code=status.HTTP_201_CREATED,
    response_model=DictionaryItemResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, DICTIONARY_ITEM_UPDATE),
    responses=contract_examples(
        _DICT_ITEM_EXAMPLE,
        status_code=201,
        errors={
            403: _PERMISSION_DENIED_ERROR,
            404: _NOT_FOUND_ERROR,
            409: _VERSION_CONFLICT_ERROR,
            422: _BUILTIN_READONLY_ERROR,
        },
    ),
)
async def create_dictionary_item_endpoint(
    type_id: Annotated[UUID, Path(description="所属字典类型编号")],
    payload: CreateDictionaryItemRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> DictionaryItemResponse:
    return await service.create_dictionary_item(
        ctx, tenant_session, platform_session, type_id=type_id, payload=payload, clock=clock
    )


@router.put(
    "/items/{item_id}",
    operation_id="updateDictionaryItem",
    summary="编辑数据字典项",
    response_model=DictionaryItemResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, DICTIONARY_ITEM_UPDATE),
    responses=contract_examples(
        _DICT_ITEM_EXAMPLE,
        errors={
            403: _PERMISSION_DENIED_ERROR,
            404: _NOT_FOUND_ERROR,
            409: _VERSION_CONFLICT_ERROR,
            422: _BUILTIN_READONLY_ERROR,
        },
    ),
)
async def update_dictionary_item_endpoint(
    item_id: Annotated[UUID, Path(description="字典项编号")],
    payload: UpdateDictionaryItemRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> DictionaryItemResponse:
    return await service.update_dictionary_item(
        ctx, tenant_session, platform_session, item_id=item_id, payload=payload, clock=clock
    )


@router.delete(
    "/items/{item_id}",
    operation_id="deleteDictionaryItem",
    summary="删除数据字典项",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra=route_policy(RouteCategory.TENANT, DICTIONARY_ITEM_UPDATE),
    responses={
        204: {"description": "字典项已删除"},
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _PERMISSION_DENIED_ERROR.model_dump(mode="json")}},
        },
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _NOT_FOUND_ERROR.model_dump(mode="json")}},
        },
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _BUILTIN_READONLY_ERROR.model_dump(mode="json")}},
        },
    },
)
async def delete_dictionary_item_endpoint(
    item_id: Annotated[UUID, Path(description="字典项编号")],
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> Response:
    await service.delete_dictionary_item(ctx, tenant_session, platform_session, item_id=item_id, clock=clock)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/types/{type_id}/items/order",
    operation_id="reorderDictionaryItems",
    summary="整体重排数据字典项顺序",
    response_model=DictionaryTypeDetailResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, DICTIONARY_ITEM_UPDATE),
    responses=contract_examples(
        _DICT_TYPE_DETAIL_EXAMPLE,
        errors={
            403: _PERMISSION_DENIED_ERROR,
            404: _NOT_FOUND_ERROR,
            409: _VERSION_CONFLICT_ERROR,
            422: ErrorResponse(
                code=ErrorCode.VALIDATION_FAILED,
                message="排序字典项列表必须与该类型当前全部字典项完全一致",
                detail={
                    "fields": [
                        {
                            "loc": ["body", "item_ids"],
                            "code": "item_set_mismatch",
                            "message": "排序字典项列表必须与该类型当前全部字典项完全一致",
                        }
                    ]
                },
            ),
        },
    ),
)
async def reorder_dictionary_items_endpoint(
    type_id: Annotated[UUID, Path(description="所属字典类型编号")],
    payload: ReorderDictionaryItemsRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> DictionaryTypeDetailResponse:
    return await service.reorder_dictionary_items(
        ctx, tenant_session, platform_session, type_id=type_id, payload=payload, clock=clock
    )
