"""租户只读业务数据源管理路由（单一标签 data_sources）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, status

from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import (
    ASSESSMENT_DATA_SOURCE_MANAGE,
    ASSESSMENT_DATA_SOURCE_READ,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import (
    PlatformSessionDep,
    SecretBoxDep,
    SettingsDep,
    TenantReadSession,
    TenantWriteSession,
)
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.data_sources import service
from app.modules.data_sources.schemas import (
    CreateDataSourceRequest,
    DataSourceColumnSchema,
    DataSourceConnectionTestResponse,
    DataSourceDbKind,
    DataSourceItem,
    DataSourceListResponse,
    DataSourceSslMode,
    DataSourceStatus,
    DataSourceTableSchema,
    DataSourceTablesResponse,
    DataSourceVersionRequest,
    ListDataSourcesQuery,
    PreviewDataSourceConnectionRequest,
    UpdateDataSourceRequest,
)

router = APIRouter(prefix="/tenant/data-sources", tags=["data_sources"])

_SAMPLE_DS_ID = UUID("00000000-0000-4000-8000-000000000901")
_SAMPLE_EMP_ID = UUID("00000000-0000-4000-8000-000000000902")
_SAMPLE_TS = datetime(2026, 12, 10, 10, 0, 0, tzinfo=UTC)

_SAMPLE_ITEM = DataSourceItem(
    id=_SAMPLE_DS_ID,
    code="sales_dw",
    name="销售业务数仓（只读）",
    description="用于月度业绩考核读取清洗后的订单与回款宽表",
    db_kind=DataSourceDbKind.POSTGRESQL,
    host="10.0.10.21",
    port=5432,
    database_name="sales_analytics",
    schema_name="public",
    username="assessment_ro",
    password_masked="••••••••9012",
    password_last4="9012",
    ssl_mode=DataSourceSslMode.PREFER,
    allowed_tables=["monthly_sales_metrics", "employee_targets"],
    status=DataSourceStatus.ENABLED,
    last_tested_at=_SAMPLE_TS,
    last_test_ok=True,
    last_test_message="只读连接测试成功（PostgreSQL 18.6）",
    version=1,
    created_by_employee_id=_SAMPLE_EMP_ID,
    created_at=_SAMPLE_TS,
    updated_at=_SAMPLE_TS,
)
_LIST_EXAMPLE = DataSourceListResponse(items=[_SAMPLE_ITEM], total=1, page=1, page_size=20)
_TEST_EXAMPLE = DataSourceConnectionTestResponse(
    ok=True,
    latency_ms=18,
    server_version="18.6",
    message="只读连接测试成功（PostgreSQL 18.6）",
    tested_at=_SAMPLE_TS,
)
_TABLES_EXAMPLE = DataSourceTablesResponse(
    data_source_id=_SAMPLE_DS_ID,
    schema_name="public",
    allowed_tables=["monthly_sales_metrics"],
    tables=[
        DataSourceTableSchema(
            table_name="monthly_sales_metrics",
            exists_in_schema=True,
            columns=[
                DataSourceColumnSchema(
                    column_name="employee_no",
                    data_type="character varying",
                    udt_name="varchar",
                    is_nullable=False,
                    ordinal_position=1,
                ),
                DataSourceColumnSchema(
                    column_name="sales_amount",
                    data_type="numeric",
                    udt_name="numeric",
                    is_nullable=False,
                    ordinal_position=2,
                ),
            ],
        )
    ],
)
_NOT_FOUND_EXAMPLE = ErrorResponse(code=ErrorCode.NOT_FOUND, message="业务数据源不存在", detail=None)
_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="业务数据源已被他人修改，请刷新后重试",
    detail={"current_version": 2},
)
_FORBIDDEN_EXAMPLE = ErrorResponse(
    code=ErrorCode.PERMISSION_DENIED,
    message="禁止将系统内部平台库或租户库配置为业务数据源",
    detail=None,
)


@router.get(
    "",
    operation_id="listDataSources",
    summary="分页查询本租户业务数据源列表",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DATA_SOURCE_READ),
    responses=contract_examples(_LIST_EXAMPLE),
)
async def list_data_sources(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    keyword: Annotated[str | None, Query(max_length=64, description="按编码、名称、主机或库名模糊检索")] = None,
    status_filter: Annotated[
        DataSourceStatus | None,
        Query(alias="status", description="状态筛选：enabled / disabled"),
    ] = None,
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=200, description="每页条数"),
) -> DataSourceListResponse:
    return await service.list_data_sources(
        ctx,
        tenant_session,
        ListDataSourcesQuery(
            keyword=keyword,
            status=status_filter,
            page=page,
            page_size=page_size,
        ),
    )


@router.post(
    "",
    operation_id="createDataSource",
    summary="新建本租户只读业务数据源",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DATA_SOURCE_MANAGE),
    responses=contract_examples(
        _SAMPLE_ITEM,
        status_code=status.HTTP_201_CREATED,
        errors={403: _FORBIDDEN_EXAMPLE},
    ),
)
async def create_data_source(
    payload: CreateDataSourceRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    secret_box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> DataSourceItem:
    return await service.create_data_source(
        ctx,
        tenant_session,
        platform_session,
        secret_box=secret_box,
        settings=settings,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/preview-connection",
    operation_id="previewDataSourceConnection",
    summary="预检未保存业务数据源的只读连通性（不落库）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DATA_SOURCE_MANAGE),
    responses=contract_examples(_TEST_EXAMPLE, errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE}),
)
async def preview_data_source_connection(
    payload: PreviewDataSourceConnectionRequest,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    secret_box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> DataSourceConnectionTestResponse:
    return await service.preview_data_source_connection(
        ctx,
        tenant_session,
        secret_box=secret_box,
        settings=settings,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/{data_source_id}",
    operation_id="getDataSource",
    summary="查看单个业务数据源配置详情",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DATA_SOURCE_READ),
    responses=contract_examples(_SAMPLE_ITEM, errors={404: _NOT_FOUND_EXAMPLE}),
)
async def get_data_source(
    data_source_id: Annotated[UUID, Path(description="业务数据源编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> DataSourceItem:
    return await service.get_data_source(ctx, tenant_session, data_source_id=data_source_id)


@router.patch(
    "/{data_source_id}",
    operation_id="updateDataSource",
    summary="编辑业务数据源配置（支持乐观锁与按需轮换密码）",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DATA_SOURCE_MANAGE),
    responses=contract_examples(
        _SAMPLE_ITEM,
        errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _CONFLICT_EXAMPLE},
    ),
)
async def update_data_source(
    data_source_id: Annotated[UUID, Path(description="业务数据源编号")],
    payload: UpdateDataSourceRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    secret_box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> DataSourceItem:
    return await service.update_data_source(
        ctx,
        tenant_session,
        platform_session,
        secret_box=secret_box,
        settings=settings,
        data_source_id=data_source_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/{data_source_id}/enable",
    operation_id="enableDataSource",
    summary="启用业务数据源",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DATA_SOURCE_MANAGE),
    responses=contract_examples(_SAMPLE_ITEM, errors={404: _NOT_FOUND_EXAMPLE, 409: _CONFLICT_EXAMPLE}),
)
async def enable_data_source(
    data_source_id: Annotated[UUID, Path(description="业务数据源编号")],
    payload: DataSourceVersionRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> DataSourceItem:
    return await service.enable_data_source(
        ctx,
        tenant_session,
        platform_session,
        data_source_id=data_source_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/{data_source_id}/disable",
    operation_id="disableDataSource",
    summary="停用业务数据源",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DATA_SOURCE_MANAGE),
    responses=contract_examples(_SAMPLE_ITEM, errors={404: _NOT_FOUND_EXAMPLE, 409: _CONFLICT_EXAMPLE}),
)
async def disable_data_source(
    data_source_id: Annotated[UUID, Path(description="业务数据源编号")],
    payload: DataSourceVersionRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> DataSourceItem:
    return await service.disable_data_source(
        ctx,
        tenant_session,
        platform_session,
        data_source_id=data_source_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/{data_source_id}/test-connection",
    operation_id="testDataSourceConnection",
    summary="测试已保存业务数据源的只读连通性",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DATA_SOURCE_MANAGE),
    responses=contract_examples(_TEST_EXAMPLE, errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE}),
)
async def test_data_source_connection(
    data_source_id: Annotated[UUID, Path(description="业务数据源编号")],
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    secret_box: SecretBoxDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> DataSourceConnectionTestResponse:
    return await service.run_data_source_connection_test(
        ctx,
        tenant_session,
        platform_session,
        secret_box=secret_box,
        settings=settings,
        data_source_id=data_source_id,
        clock=clock,
    )


@router.get(
    "/{data_source_id}/tables",
    operation_id="inspectDataSourceTables",
    summary="探测业务数据源白名单内的表与列结构",
    openapi_extra=route_policy(RouteCategory.TENANT, ASSESSMENT_DATA_SOURCE_READ),
    responses=contract_examples(_TABLES_EXAMPLE, errors={403: _FORBIDDEN_EXAMPLE, 404: _NOT_FOUND_EXAMPLE}),
)
async def inspect_data_source_tables(
    data_source_id: Annotated[UUID, Path(description="业务数据源编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    secret_box: SecretBoxDep,
    settings: SettingsDep,
) -> DataSourceTablesResponse:
    return await service.inspect_data_source_tables(
        ctx,
        tenant_session,
        secret_box=secret_box,
        settings=settings,
        data_source_id=data_source_id,
    )
