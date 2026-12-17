"""AI 平台管理、租户管理、对话流、确认凭证与页面 AI 路由（26 个接口，单一标签 ai，#121–#124）。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.guard import ClockDep, CurrentSessionDep, TenantContextDep
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    AI_SETTING_EDIT,
    AI_SETTING_READ,
    AI_USAGE_READ,
    PLATFORM_AI_EDIT,
    PLATFORM_AI_READ,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.ai_deps import (
    AiExtraToolsDep,
    AiHttpTransportDep,
    AiInnerModelBuilderDep,
    AiProbeFnDep,
)
from app.core.deps import (
    PlatformSessionDep,
    TenantCrossDbReadSessions,
    TenantReadSession,
    TenantWriteSession,
    get_settings,
)
from app.core.errors import AppError, ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.core.secret_box import SecretBox
from app.modules.ai import service
from app.modules.ai.schemas import (
    AiChatStreamRequest,
    AiConfirmationDecision,
    AiConversationDetailResponse,
    AiConversationListItem,
    AiConversationListResponse,
    AiDailyUsageItem,
    AiFormFillRequest,
    AiFormFillResponse,
    AiKeySource,
    AiKeyState,
    AiListFilterRequest,
    AiListFilterResponse,
    AiModelUsageItem,
    AiPromptVersionItem,
    AiPromptVersionsResponse,
    AiProviderCode,
    AiProviderUsageItem,
    AiRecordSummaryRequest,
    AiRecordSummaryResponse,
    AiScene,
    AiSceneUsageItem,
    AiUsageSummaryBucket,
    AiWritingAssistRequest,
    AiWritingAssistResponse,
    AnalysisChatRequest,
    AnalysisConversationRequest,
    CancelAnalysisPlanResponse,
    CreateAiConversationResponse,
    CreatePlatformAiModelRequest,
    DatasetModelAccessLevel,
    PlatformAiModelItem,
    PlatformAiProviderItem,
    PlatformAiProvidersResponse,
    PlatformAiSceneRouteItem,
    PlatformAiSceneRoutesResponse,
    PlatformAiTenantUsageItem,
    PlatformAiUsageResponse,
    SaveAiConfirmationDecisionRequest,
    SaveAiConfirmationDecisionResponse,
    TenantAiBudgetSettingsItem,
    TenantAiKeyItem,
    TenantAiModelTierGrantsResponse,
    TenantAiSceneRouteItem,
    TenantAiSettingsResponse,
    TenantAiUsageResponse,
    TenantAvailableAiModelItem,
    TestAiConnectionRequest,
    TestAiConnectionResponse,
    UpdatePlatformAiModelRequest,
    UpdatePlatformAiProviderRequest,
    UpdatePlatformAiSceneRouteRequest,
    UpdateTenantAiBudgetSettingsRequest,
    UpdateTenantAiKeyRequest,
    UpdateTenantAiModelTierGrantsRequest,
    UpdateTenantAiSceneRouteRequest,
)

router = APIRouter(tags=["ai"])

_SAMPLE_TS = datetime(2026, 12, 6, 8, 0, 0, tzinfo=UTC)
_SAMPLE_MODEL_ID = UUID("00000000-0000-4000-8000-000000000601")
_SAMPLE_TENANT_ID = UUID("00000000-0000-4000-8000-000000000602")
_SAMPLE_CONV_ID = UUID("00000000-0000-4000-8000-000000000603")
_SAMPLE_CONF_ID = UUID("00000000-0000-4000-8000-000000000604")

_SAMPLE_MODEL = PlatformAiModelItem(
    model_id=_SAMPLE_MODEL_ID,
    provider_code=AiProviderCode.DEEPSEEK,
    model_name="deepseek-chat",
    display_name="DeepSeek Chat",
    input_price_per_million=Decimal("2.0000"),
    output_price_per_million=Decimal("8.0000"),
    enabled=True,
    version=1,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_PROVIDER = PlatformAiProviderItem(
    provider_code=AiProviderCode.DEEPSEEK,
    name="DeepSeek（官方）",
    fixed_base_url="https://api.deepseek.com",
    dev_only=False,
    enabled=True,
    key=AiKeyState(configured=True, last4="1234"),
    dev_base_url=None,
    version=1,
    updated_at=_SAMPLE_TS,
    models=[_SAMPLE_MODEL],
)
_SAMPLE_PLATFORM_ROUTE = PlatformAiSceneRouteItem(
    scene=AiScene.ASSISTANT_CHAT,
    configured=True,
    primary_model_id=_SAMPLE_MODEL_ID,
    primary_model_name="DeepSeek Chat",
    primary_provider_code=AiProviderCode.DEEPSEEK,
    backup_model_id=None,
    backup_model_name=None,
    backup_provider_code=None,
    prompt_version="v1",
    version=1,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_PROMPT = AiPromptVersionItem(
    scene=AiScene.ASSISTANT_CHAT,
    version="v1",
    title="全局 AI 助手（v1）",
    released_at="2026-12-06",
    instructions="你是企业数据分析后台的 AI 助手。",
    is_default=True,
)
_SAMPLE_TEST_RESULT = TestAiConnectionResponse(ok=True, result_kind="ok", latency_ms=128)
_SAMPLE_BUCKET = AiUsageSummaryBucket(
    input_tokens=1200,
    output_tokens=600,
    total_tokens=1800,
    cost_cny=Decimal("0.007200"),
    call_count=3,
    fallback_count=0,
    failed_count=0,
)
_SAMPLE_PLATFORM_USAGE = PlatformAiUsageResponse(
    month="2026-12",
    total_used_tokens=1800,
    total_reserved_tokens=0,
    total_cost_cny=Decimal("0.007200"),
    total_calls=3,
    total_fallbacks=0,
    tenants=[
        PlatformAiTenantUsageItem(
            tenant_id=_SAMPLE_TENANT_ID,
            tenant_code="alpha",
            tenant_name="开发租户 Alpha",
            quota_tokens=5000000,
            used_tokens=1800,
            reserved_tokens=0,
            used_cost_cny=Decimal("0.007200"),
            call_count=3,
            fallback_count=0,
            tenant_key_tokens=0,
        )
    ],
    by_provider=[
        AiProviderUsageItem(
            provider_code=AiProviderCode.DEEPSEEK,
            total_tokens=1800,
            cost_cny=Decimal("0.007200"),
            call_count=3,
            fallback_count=0,
            failed_count=0,
        )
    ],
    by_model=[
        AiModelUsageItem(
            provider_code=AiProviderCode.DEEPSEEK,
            model_name="deepseek-chat",
            total_tokens=1800,
            cost_cny=Decimal("0.007200"),
            call_count=3,
            fallback_count=0,
            failed_count=0,
        )
    ],
    by_scene=[
        AiSceneUsageItem(
            scene=AiScene.ASSISTANT_CHAT,
            total_tokens=1800,
            cost_cny=Decimal("0.007200"),
            call_count=3,
            fallback_count=0,
            failed_count=0,
        )
    ],
)
_SAMPLE_TENANT_KEY = TenantAiKeyItem(
    provider_code=AiProviderCode.DEEPSEEK,
    provider_name="DeepSeek（官方）",
    configured=True,
    last4="5678",
    version=1,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_TENANT_ROUTE = TenantAiSceneRouteItem(
    scene=AiScene.ASSISTANT_CHAT,
    source="platform",
    configured=True,
    key_source=AiKeySource.PLATFORM,
    primary_model_id=_SAMPLE_MODEL_ID,
    primary_model_name="DeepSeek Chat",
    primary_provider_code=AiProviderCode.DEEPSEEK,
    backup_model_id=None,
    backup_model_name=None,
    backup_provider_code=None,
    prompt_version="v1",
    version=0,
    updated_at=None,
)
_SAMPLE_TENANT_BUDGET = TenantAiBudgetSettingsItem(
    user_monthly_budget_cny=Decimal("50.00"),
    budget_warn_percent=80,
    version=1,
    updated_at=_SAMPLE_TS,
)
_SAMPLE_TENANT_MODEL_TIER_GRANTS = TenantAiModelTierGrantsResponse(
    config_version=2,
    allowed_model_access_levels=[
        DatasetModelAccessLevel.NONE,
        DatasetModelAccessLevel.SCHEMA,
        DatasetModelAccessLevel.SUMMARY,
    ],
    grants={str(_SAMPLE_MODEL_ID): DatasetModelAccessLevel.SUMMARY},
    corrupted=False,
)
_SAMPLE_TENANT_SETTINGS = TenantAiSettingsResponse(
    available_models=[
        TenantAvailableAiModelItem(
            model_id=_SAMPLE_MODEL_ID,
            provider_code=AiProviderCode.DEEPSEEK,
            provider_name="DeepSeek（官方）",
            model_name="deepseek-chat",
            display_name="DeepSeek Chat",
            input_price_per_million=Decimal("2.0000"),
            output_price_per_million=Decimal("8.0000"),
            allows_tenant_key=True,
        )
    ],
    keys=[_SAMPLE_TENANT_KEY],
    scene_routes=[_SAMPLE_TENANT_ROUTE],
    prompt_versions=[_SAMPLE_PROMPT],
    allowed_model_access_levels=[
        DatasetModelAccessLevel.NONE,
        DatasetModelAccessLevel.SCHEMA,
        DatasetModelAccessLevel.SUMMARY,
    ],
    model_tier_grants={str(_SAMPLE_MODEL_ID): DatasetModelAccessLevel.SUMMARY},
    model_tier_grants_corrupted=False,
    config_version=1,
    budget_settings=_SAMPLE_TENANT_BUDGET,
)
_SAMPLE_TENANT_USAGE = TenantAiUsageResponse(
    month="2026-12",
    quota_tokens=5000000,
    used_tokens=1800,
    reserved_tokens=0,
    remaining_tokens=4998200,
    used_cost_cny=Decimal("0.007200"),
    platform_key=_SAMPLE_BUCKET,
    tenant_key=AiUsageSummaryBucket(
        input_tokens=0,
        output_tokens=0,
        total_tokens=0,
        cost_cny=Decimal("0"),
        call_count=0,
        fallback_count=0,
        failed_count=0,
    ),
    by_scene=_SAMPLE_PLATFORM_USAGE.by_scene,
    by_model=_SAMPLE_PLATFORM_USAGE.by_model,
    by_day=[
        AiDailyUsageItem(
            day=date(2026, 12, 6),
            key_source=AiKeySource.PLATFORM,
            total_tokens=1800,
            cost_cny=Decimal("0.007200"),
            call_count=3,
            fallback_count=0,
            failed_count=0,
        )
    ],
)

_ERR_VERSION_CONFLICT = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="数据已被他人更新，请刷新后重试",
    detail={"current_version": 2},
)
_ERR_VALIDATION = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="参数校验失败",
    detail={
        "fields": [{"loc": ["body", "model_name"], "code": "ai_model_name_invalid", "message": "模型名称格式无效"}]
    },
)
_ERR_RATE_LIMITED = ErrorResponse(
    code=ErrorCode.RATE_LIMITED,
    message="请求过于频繁，请稍后重试",
    detail={"retry_after_seconds": 30},
)
_ERR_NOT_FOUND = ErrorResponse(code=ErrorCode.NOT_FOUND, message="资源不存在", detail=None)
_ERR_BUSY = ErrorResponse(code=ErrorCode.AI_CONVERSATION_BUSY, message="该会话已有回复正在进行中", detail=None)
_ERR_CONF_INVALID = ErrorResponse(
    code=ErrorCode.AI_CONFIRMATION_INVALID,
    message="确认凭证已失效",
    detail={"reason": "batch_incomplete"},
)
_ERR_UNAVAILABLE = ErrorResponse(
    code=ErrorCode.AI_UNAVAILABLE,
    message="AI 服务暂时不可用，请稍后重试",
    detail={"reason": "route_not_configured"},
)
_ERR_QUOTA = ErrorResponse(
    code=ErrorCode.PLAN_LIMIT_EXCEEDED,
    message="本月平台 AI 额度已用尽",
    detail={"quota": "ai_monthly_tokens", "limit": 5000000, "used": 5000000},
)
_CHAT_STREAM_EXAMPLE = service.build_chat_stream_example()


def _get_secret_box(request: Request) -> SecretBox:
    box: object = getattr(request.app.state, "secret_box", None)
    if isinstance(box, SecretBox):
        return box
    settings = get_settings(request)
    return SecretBox(settings.config_encryption_key.get_secret_value())


def _get_platform_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory: async_sessionmaker[AsyncSession] | None = getattr(request.app.state, "platform_session_factory", None)
    if factory is None:
        raise RuntimeError("平台库会话工厂未初始化")
    return factory


# ---------------------------------------------------------------------------
# 平台 AI 管理（9 个接口）
# ---------------------------------------------------------------------------


@router.get(
    "/platform/ai/providers",
    operation_id="listPlatformAiProviders",
    summary="列出当前环境核准清单内的全部 AI 供应商及其模型",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AI_READ),
    responses=contract_examples(PlatformAiProvidersResponse(items=[_SAMPLE_PROVIDER])),
)
async def list_platform_ai_providers(
    request: Request,
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
) -> PlatformAiProvidersResponse:
    settings = get_settings(request)
    return await service.list_platform_ai_providers(platform_session, app_env=settings.app_env)


@router.put(
    "/platform/ai/providers/{provider_code}",
    operation_id="updatePlatformAiProvider",
    summary="更新平台核准 AI 供应商启停、密钥或开发测试地址",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AI_EDIT),
    responses=contract_examples(
        _SAMPLE_PROVIDER,
        errors={409: _ERR_VERSION_CONFLICT, 422: _ERR_VALIDATION},
    ),
)
async def update_platform_ai_provider(
    request: Request,
    provider_code: Annotated[str, Path(description="核准供应商代码：deepseek、dashscope_cn 或 dev_local")],
    payload: UpdatePlatformAiProviderRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> PlatformAiProviderItem:
    settings = get_settings(request)
    result = await service.update_platform_ai_provider(
        platform_session,
        raw_provider_code=provider_code,
        payload=payload,
        actor_account_id=auth_session.account_id,
        app_env=settings.app_env,
        secret_box=_get_secret_box(request),
        now=clock(),
    )
    await platform_session.commit()
    return result


@router.post(
    "/platform/ai/providers/{provider_code}/models",
    operation_id="createPlatformAiModel",
    summary="在核准 AI 供应商下新增模型与单价配置",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AI_EDIT),
    responses=contract_examples(
        _SAMPLE_MODEL,
        status_code=201,
        errors={422: _ERR_VALIDATION},
    ),
)
async def create_platform_ai_model(
    request: Request,
    provider_code: Annotated[str, Path(description="核准供应商代码")],
    payload: CreatePlatformAiModelRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> PlatformAiModelItem:
    settings = get_settings(request)
    result = await service.create_platform_ai_model(
        platform_session,
        raw_provider_code=provider_code,
        payload=payload,
        actor_account_id=auth_session.account_id,
        app_env=settings.app_env,
        now=clock(),
    )
    await platform_session.commit()
    return result


@router.patch(
    "/platform/ai/models/{model_id}",
    operation_id="updatePlatformAiModel",
    summary="更新平台 AI 模型展示名、价格或启停状态",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AI_EDIT),
    responses=contract_examples(
        _SAMPLE_MODEL,
        errors={404: _ERR_NOT_FOUND, 409: _ERR_VERSION_CONFLICT, 422: _ERR_VALIDATION},
    ),
)
async def update_platform_ai_model(
    request: Request,
    model_id: UUID,
    payload: UpdatePlatformAiModelRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> PlatformAiModelItem:
    settings = get_settings(request)
    result = await service.update_platform_ai_model(
        platform_session,
        model_id=model_id,
        payload=payload,
        actor_account_id=auth_session.account_id,
        app_env=settings.app_env,
        now=clock(),
    )
    await platform_session.commit()
    return result


@router.get(
    "/platform/ai/scene-routes",
    operation_id="listPlatformAiSceneRoutes",
    summary="获取全部 AI 场景的平台默认主备路由",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AI_READ),
    responses=contract_examples(PlatformAiSceneRoutesResponse(items=[_SAMPLE_PLATFORM_ROUTE])),
)
async def list_platform_ai_scene_routes(
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
) -> PlatformAiSceneRoutesResponse:
    return await service.list_platform_ai_scene_routes(platform_session)


@router.put(
    "/platform/ai/scene-routes/{scene}",
    operation_id="updatePlatformAiSceneRoute",
    summary="配置指定 AI 场景的平台默认主备模型与提示词版本",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AI_EDIT),
    responses=contract_examples(
        _SAMPLE_PLATFORM_ROUTE,
        errors={409: _ERR_VERSION_CONFLICT, 422: _ERR_VALIDATION},
    ),
)
async def update_platform_ai_scene_route(
    request: Request,
    scene: AiScene,
    payload: UpdatePlatformAiSceneRouteRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> PlatformAiSceneRouteItem:
    settings = get_settings(request)
    result = await service.update_platform_ai_scene_route(
        platform_session,
        scene=scene,
        payload=payload,
        actor_account_id=auth_session.account_id,
        app_env=settings.app_env,
        now=clock(),
    )
    await platform_session.commit()
    return result


@router.get(
    "/platform/ai/prompt-versions",
    operation_id="listPlatformAiPromptVersions",
    summary="只读获取各 AI 场景已发布的提示词版本清单",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AI_READ),
    responses=contract_examples(AiPromptVersionsResponse(items=[_SAMPLE_PROMPT])),
)
async def list_platform_ai_prompt_versions(
    _auth_session: CurrentSessionDep,
) -> AiPromptVersionsResponse:
    return service.list_platform_ai_prompt_versions()


@router.post(
    "/platform/ai/providers/{provider_code}/test",
    operation_id="testPlatformAiProvider",
    summary="安全测试平台核准 AI 供应商连接（仅访固定地址，不回显响应正文，5 次/分限流）",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AI_EDIT),
    responses=contract_examples(
        _SAMPLE_TEST_RESULT,
        errors={404: _ERR_NOT_FOUND, 422: _ERR_VALIDATION, 429: _ERR_RATE_LIMITED},
    ),
)
async def test_platform_ai_provider(
    request: Request,
    provider_code: Annotated[str, Path(description="核准供应商代码")],
    payload: TestAiConnectionRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
    http_transport: AiHttpTransportDep,
    probe_fn: AiProbeFnDep,
) -> TestAiConnectionResponse:
    settings = get_settings(request)
    result = await service.run_platform_ai_provider_test(
        platform_session,
        raw_provider_code=provider_code,
        payload=payload,
        actor_account_id=auth_session.account_id,
        app_env=settings.app_env,
        secret_box=_get_secret_box(request),
        now=clock(),
        http_transport=http_transport,
        probe_fn=probe_fn,
    )
    await platform_session.commit()
    return result


@router.get(
    "/platform/ai/usage",
    operation_id="getPlatformAiUsage",
    summary="按月查询全平台与各租户的 AI 额度、用量与分布统计",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AI_READ),
    responses=contract_examples(_SAMPLE_PLATFORM_USAGE, errors={422: _ERR_VALIDATION}),
)
async def get_platform_ai_usage(
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
    month: Annotated[str | None, Query(description="统计月份（YYYY-MM，缺省为本月）")] = None,
) -> PlatformAiUsageResponse:
    return await service.get_platform_ai_usage(platform_session, raw_month=month, now=clock())


# ---------------------------------------------------------------------------
# 租户 AI 管理（7 个接口）
# ---------------------------------------------------------------------------


@router.get(
    "/tenant/ai/settings",
    operation_id="getTenantAiSettings",
    summary="获取本租户 AI 管理配置（可选模型、自有密钥状态、各场景生效路由与提示词版本）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_SETTING_READ),
    responses=contract_examples(_SAMPLE_TENANT_SETTINGS),
)
async def get_tenant_ai_settings(
    request: Request,
    tenant_ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
) -> TenantAiSettingsResponse:
    platform_session, tenant_session = sessions
    settings = get_settings(request)
    return await service.get_tenant_ai_settings(
        platform_session,
        tenant_session,
        tenant_id=tenant_ctx.tenant_id,
        app_env=settings.app_env,
    )


@router.put(
    "/tenant/ai/budget-settings",
    operation_id="updateTenantAiBudgetSettings",
    summary="更新本租户单用户月度 AI 金额预算硬顶与预警阈值（BL-032D）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_SETTING_EDIT),
    responses=contract_examples(
        _SAMPLE_TENANT_BUDGET,
        errors={409: _ERR_VERSION_CONFLICT, 422: _ERR_VALIDATION},
    ),
)
async def update_tenant_ai_budget_settings(
    payload: UpdateTenantAiBudgetSettingsRequest,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> TenantAiBudgetSettingsItem:
    result = await service.update_tenant_ai_budget_settings(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        payload=payload,
        now=clock(),
    )
    await tenant_session.commit()
    await platform_session.rollback()
    return result


@router.put(
    "/tenant/ai/model-tier-grants",
    operation_id="updateTenantAiModelTierGrants",
    summary="可视化更新本租户逐模型分析数据访问四档授权（BL-039）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_SETTING_EDIT),
    responses=contract_examples(
        _SAMPLE_TENANT_MODEL_TIER_GRANTS,
        errors={409: _ERR_VERSION_CONFLICT, 422: _ERR_VALIDATION},
    ),
)
async def update_tenant_ai_model_tier_grants(
    request: Request,
    payload: UpdateTenantAiModelTierGrantsRequest,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> TenantAiModelTierGrantsResponse:
    settings = get_settings(request)
    return await service.update_tenant_ai_model_tier_grants(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        payload=payload,
        app_env=settings.app_env,
        now=clock(),
    )


@router.put(
    "/tenant/ai/keys/{provider_code}",
    operation_id="updateTenantAiKey",
    summary="配置或更换本租户核准供应商自有 API 密钥（禁止 dev_local）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_SETTING_EDIT),
    responses=contract_examples(
        _SAMPLE_TENANT_KEY,
        errors={409: _ERR_VERSION_CONFLICT, 422: _ERR_VALIDATION},
    ),
)
async def update_tenant_ai_key(
    request: Request,
    provider_code: Annotated[str, Path(description="核准正式供应商代码：deepseek 或 dashscope_cn")],
    payload: UpdateTenantAiKeyRequest,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> TenantAiKeyItem:
    settings = get_settings(request)
    result = await service.update_tenant_ai_key(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        raw_provider_code=provider_code,
        payload=payload,
        app_env=settings.app_env,
        secret_box=_get_secret_box(request),
        now=clock(),
    )
    await tenant_session.commit()
    await platform_session.rollback()
    return result


@router.delete(
    "/tenant/ai/keys/{provider_code}",
    operation_id="deleteTenantAiKey",
    summary="删除本租户自有供应商密钥（被租户场景路由引用时拒绝）",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra=route_policy(RouteCategory.TENANT, AI_SETTING_EDIT),
    responses={
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_NOT_FOUND.model_dump(mode="json")}},
        },
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_VALIDATION.model_dump(mode="json")}},
        },
    },
)
async def delete_tenant_ai_key(
    request: Request,
    provider_code: Annotated[str, Path(description="核准正式供应商代码")],
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> Response:
    settings = get_settings(request)
    await service.delete_tenant_ai_key(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        raw_provider_code=provider_code,
        app_env=settings.app_env,
        clock=clock,
    )
    await tenant_session.commit()
    await platform_session.rollback()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put(
    "/tenant/ai/scene-routes/{scene}",
    operation_id="updateTenantAiSceneRoute",
    summary="保存本租户指定 AI 场景的覆盖路由（密钥来源、主备模型与提示词版本）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_SETTING_EDIT),
    responses=contract_examples(
        _SAMPLE_TENANT_ROUTE,
        errors={409: _ERR_VERSION_CONFLICT, 422: _ERR_VALIDATION},
    ),
)
async def update_tenant_ai_scene_route(
    request: Request,
    scene: AiScene,
    payload: UpdateTenantAiSceneRouteRequest,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> TenantAiSceneRouteItem:
    settings = get_settings(request)
    result = await service.update_tenant_ai_scene_route(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        scene=scene,
        payload=payload,
        app_env=settings.app_env,
        now=clock(),
    )
    await tenant_session.commit()
    await platform_session.rollback()
    return result


@router.delete(
    "/tenant/ai/scene-routes/{scene}",
    operation_id="resetTenantAiSceneRoute",
    summary="重置本租户指定 AI 场景路由覆盖，恢复跟随平台默认",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra=route_policy(RouteCategory.TENANT, AI_SETTING_EDIT),
)
async def reset_tenant_ai_scene_route(
    scene: AiScene,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> Response:
    await service.reset_tenant_ai_scene_route(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        scene=scene,
        clock=clock,
    )
    await tenant_session.commit()
    await platform_session.rollback()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/tenant/ai/keys/{provider_code}/test",
    operation_id="testTenantAiKey",
    summary="安全测试本租户自有供应商 API 密钥连接",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_SETTING_EDIT),
    responses=contract_examples(
        _SAMPLE_TEST_RESULT,
        errors={404: _ERR_NOT_FOUND, 422: _ERR_VALIDATION, 429: _ERR_RATE_LIMITED},
    ),
)
async def test_tenant_ai_key(
    request: Request,
    provider_code: Annotated[str, Path(description="核准正式供应商代码")],
    payload: TestAiConnectionRequest,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
    http_transport: AiHttpTransportDep,
    probe_fn: AiProbeFnDep,
) -> TestAiConnectionResponse:
    settings = get_settings(request)
    result = await service.run_tenant_ai_key_test(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        raw_provider_code=provider_code,
        payload=payload,
        app_env=settings.app_env,
        secret_box=_get_secret_box(request),
        now=clock(),
        http_transport=http_transport,
        probe_fn=probe_fn,
    )
    await platform_session.commit()
    await tenant_session.commit()
    return result


@router.get(
    "/tenant/ai/usage",
    operation_id="getTenantAiUsage",
    summary="按月查询本租户 AI 额度、平台与自有密钥用量及按场景/模型/日期分布",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_USAGE_READ),
    responses=contract_examples(_SAMPLE_TENANT_USAGE, errors={422: _ERR_VALIDATION}),
)
async def get_tenant_ai_usage(
    tenant_ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
    clock: ClockDep,
    month: Annotated[str | None, Query(description="统计月份（YYYY-MM，缺省为本月）")] = None,
) -> TenantAiUsageResponse:
    platform_session, tenant_session = sessions
    return await service.get_tenant_ai_usage(
        platform_session,
        tenant_id=tenant_ctx.tenant_id,
        tenant_session=tenant_session,
        employee_id=tenant_ctx.employee_id,
        raw_month=month,
        now=clock(),
    )


# ---------------------------------------------------------------------------
# 对话、确认与会话（均需 ai:assistant:use，均不在强制公告白名单）
# ---------------------------------------------------------------------------


@router.post(
    "/tenant/ai/analysis/conversations",
    operation_id="createAnalysisConversation",
    summary="创建本人分析会话",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        CreateAiConversationResponse(conversation_id=_SAMPLE_CONV_ID, created_at=_SAMPLE_TS), status_code=201
    ),
)
async def create_analysis_conversation(
    payload: AnalysisConversationRequest,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> CreateAiConversationResponse:
    result = await service.create_ai_conversation(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        scene=AiScene.ANALYSIS_CHAT,
        canvas_id=payload.canvas_id,
        now=clock(),
    )
    await tenant_session.commit()
    await platform_session.rollback()
    return result


@router.get(
    "/tenant/ai/analysis/conversations",
    operation_id="listAnalysisConversations",
    summary="查询本人当前画布的分析会话或全部分析会话的清理列表",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(AiConversationListResponse(items=[], total=0, page=1, page_size=20)),
)
async def list_analysis_conversations(
    tenant_ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    clock: ClockDep,
    canvas_id: UUID | None = None,
    cleanup: Annotated[bool, Query(description="仅列出本人的全部分析会话编号和时间，不读取画布或正文")] = False,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> AiConversationListResponse:
    return await service.list_ai_conversations(
        tenant_session,
        ctx=tenant_ctx,
        scene=AiScene.ANALYSIS_CHAT,
        canvas_id=canvas_id,
        cleanup=cleanup,
        page=page,
        page_size=page_size,
        now=clock(),
    )


@router.get(
    "/tenant/ai/analysis/conversations/{conversation_id}",
    operation_id="getAnalysisConversation",
    summary="查看本人分析会话",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        AiConversationDetailResponse(
            conversation_id=_SAMPLE_CONV_ID,
            title="解释当前画布结构",
            created_at=_SAMPLE_TS,
            last_message_at=_SAMPLE_TS,
            has_pending_confirmation=False,
            messages=[],
            pending_confirmations=[],
        ),
        errors={404: _ERR_NOT_FOUND},
    ),
)
async def get_analysis_conversation(
    conversation_id: UUID, tenant_ctx: TenantContextDep, tenant_session: TenantReadSession, clock: ClockDep
) -> AiConversationDetailResponse:
    return await service.get_ai_conversation(
        tenant_session, ctx=tenant_ctx, conversation_id=conversation_id, scene=AiScene.ANALYSIS_CHAT, now=clock()
    )


@router.delete(
    "/tenant/ai/analysis/conversations/{conversation_id}",
    operation_id="deleteAnalysisConversation",
    summary="删除本人分析会话正文",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses={
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_NOT_FOUND.model_dump(mode="json")}},
        }
    },
)
async def delete_analysis_conversation(
    conversation_id: UUID,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> Response:
    await service.delete_ai_conversation(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        conversation_id=conversation_id,
        scene=AiScene.ANALYSIS_CHAT,
        now=clock(),
    )
    await tenant_session.commit()
    await platform_session.rollback()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/tenant/ai/analysis/conversations/{conversation_id}/chat",
    operation_id="streamAnalysisChat",
    summary="分析画布问答与改动提案流",
    response_class=StreamingResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses={
        200: {
            "description": "AI SDK v7 进度和已核验答案",
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "example": 'data: {"type":"data-analysis-progress","data":{"stage":"reading"}}\n\ndata: [DONE]\n\n',
                }
            },
        },
        **{
            code: {"model": ErrorResponse, "content": {"application/json": {"example": error.model_dump(mode="json")}}}
            for code, error in {
                403: _ERR_QUOTA,
                404: _ERR_NOT_FOUND,
                409: _ERR_BUSY,
                422: _ERR_VALIDATION,
                429: _ERR_RATE_LIMITED,
                503: _ERR_UNAVAILABLE,
            }.items()
        },
    },
)
async def stream_analysis_chat(
    request: Request,
    conversation_id: UUID,
    payload: AnalysisChatRequest,
    auth_session: CurrentSessionDep,
    tenant_ctx: TenantContextDep,
    clock: ClockDep,
    inner_model_builder: AiInnerModelBuilderDep,
) -> StreamingResponse:
    return await service.stream_ai_chat(
        settings=get_settings(request),
        platform_session_factory=_get_platform_session_factory(request),
        ctx=tenant_ctx,
        session_id=auth_session.session_id,
        session_version=auth_session.session_version,
        conversation_id=conversation_id,
        payload=payload,
        secret_box=_get_secret_box(request),
        clock=clock,
        inner_model_builder=inner_model_builder,
        platform_listener=getattr(request.app.state, "platform_listener", None),
    )


@router.post(
    "/tenant/ai/analysis/conversations/{conversation_id}/plans/{plan_id}/cancel",
    operation_id="cancelAnalysisPlan",
    summary="取消本人待确认的复杂分析方案",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        CancelAnalysisPlanResponse(plan_id=_SAMPLE_CONF_ID, state="cancelled"),
        errors={404: _ERR_NOT_FOUND, 409: _ERR_VERSION_CONFLICT},
    ),
)
async def cancel_analysis_plan(
    conversation_id: UUID,
    plan_id: UUID,
    auth_session: CurrentSessionDep,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> CancelAnalysisPlanResponse:
    try:
        result = await service.cancel_analysis_plan(
            platform_session,
            tenant_session,
            ctx=tenant_ctx,
            session_id=auth_session.session_id,
            session_version=auth_session.session_version,
            conversation_id=conversation_id,
            plan_id=plan_id,
            now=clock(),
        )
    except AppError as exc:
        if isinstance(exc.detail, dict) and exc.detail.get("reason") == "plan_session_changed":
            await tenant_session.commit()
            await platform_session.rollback()
        raise
    await tenant_session.commit()
    await platform_session.rollback()
    return result


@router.post(
    "/tenant/ai/conversations",
    operation_id="createAiConversation",
    summary="创建新的本人 AI 会话",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        CreateAiConversationResponse(conversation_id=_SAMPLE_CONV_ID, created_at=_SAMPLE_TS),
        status_code=201,
    ),
)
async def create_ai_conversation(
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> CreateAiConversationResponse:
    result = await service.create_ai_conversation(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        now=clock(),
    )
    await tenant_session.commit()
    await platform_session.rollback()
    return result


@router.get(
    "/tenant/ai/conversations",
    operation_id="listAiConversations",
    summary="分页查询本人未删除的 AI 会话列表",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        AiConversationListResponse(
            items=[
                AiConversationListItem(
                    conversation_id=_SAMPLE_CONV_ID,
                    title="查询华东大区在职员工",
                    created_at=_SAMPLE_TS,
                    last_message_at=_SAMPLE_TS,
                    has_pending_confirmation=False,
                )
            ],
            total=1,
            page=1,
            page_size=20,
        )
    ),
)
async def list_ai_conversations(
    tenant_ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    clock: ClockDep,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数")] = 20,
) -> AiConversationListResponse:
    return await service.list_ai_conversations(
        tenant_session,
        ctx=tenant_ctx,
        page=page,
        page_size=page_size,
        now=clock(),
    )


@router.get(
    "/tenant/ai/conversations/{conversation_id}",
    operation_id="getAiConversation",
    summary="获取本人单条 AI 会话详情（含 UI 消息与待确认卡片）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        AiConversationDetailResponse(
            conversation_id=_SAMPLE_CONV_ID,
            title="查询华东大区在职员工",
            created_at=_SAMPLE_TS,
            last_message_at=_SAMPLE_TS,
            has_pending_confirmation=False,
            messages=[],
            pending_confirmations=[],
        ),
        errors={404: _ERR_NOT_FOUND},
    ),
)
async def get_ai_conversation(
    request: Request,
    conversation_id: UUID,
    auth_session: CurrentSessionDep,
    tenant_ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    clock: ClockDep,
) -> AiConversationDetailResponse:
    return await service.get_ai_conversation(
        tenant_session,
        ctx=tenant_ctx,
        conversation_id=conversation_id,
        session_id=auth_session.session_id,
        session_version=auth_session.session_version,
        platform_session_factory=_get_platform_session_factory(request),
        now=clock(),
    )


@router.delete(
    "/tenant/ai/conversations/{conversation_id}",
    operation_id="deleteAiConversation",
    summary="删除本人 AI 会话（物理清除正文与确认载荷，保留计量与审计元数据）",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses={
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_NOT_FOUND.model_dump(mode="json")}},
        },
        409: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_BUSY.model_dump(mode="json")}},
        },
    },
)
async def delete_ai_conversation(
    conversation_id: UUID,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> Response:
    await service.delete_ai_conversation(
        platform_session,
        tenant_session,
        ctx=tenant_ctx,
        conversation_id=conversation_id,
        now=clock(),
    )
    await tenant_session.commit()
    await platform_session.rollback()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/tenant/ai/conversations/{conversation_id}/chat",
    operation_id="streamAiChat",
    summary="AI 助手对话与审批续跑流式接口（AI SDK v7 UI 消息流，自定义数据块见 AiDataPart）",
    response_class=StreamingResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses={
        200: {
            "description": "AI SDK v7 UI 消息流（text/event-stream；自定义数据块见 components.schemas.AiDataPart）",
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "example": _CHAT_STREAM_EXAMPLE,
                }
            },
        },
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_QUOTA.model_dump(mode="json")}},
        },
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_NOT_FOUND.model_dump(mode="json")}},
        },
        409: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_CONF_INVALID.model_dump(mode="json")}},
        },
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_VALIDATION.model_dump(mode="json")}},
        },
        429: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_RATE_LIMITED.model_dump(mode="json")}},
        },
        503: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ERR_UNAVAILABLE.model_dump(mode="json")}},
        },
    },
)
async def stream_ai_chat(
    request: Request,
    conversation_id: UUID,
    payload: AiChatStreamRequest,
    auth_session: CurrentSessionDep,
    tenant_ctx: TenantContextDep,
    clock: ClockDep,
    inner_model_builder: AiInnerModelBuilderDep,
    extra_tools: AiExtraToolsDep,
) -> StreamingResponse:
    settings = get_settings(request)
    return await service.stream_ai_chat(
        platform_session_factory=_get_platform_session_factory(request),
        ctx=tenant_ctx,
        session_id=auth_session.session_id,
        session_version=auth_session.session_version,
        conversation_id=conversation_id,
        payload=payload,
        settings=settings,
        secret_box=_get_secret_box(request),
        storage_root=settings.file_storage_root,
        clock=clock,
        inner_model_builder=inner_model_builder,
        extra_tools=extra_tools,
        platform_listener=getattr(request.app.state, "platform_listener", None),
    )


@router.post(
    "/tenant/ai/confirmations/{confirmation_id}/decision",
    operation_id="saveAiConfirmationDecision",
    summary="逐卡保存一次性写入确认凭证决定（只记录决定，不消费、不执行）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        SaveAiConfirmationDecisionResponse(
            confirmation_id=_SAMPLE_CONF_ID,
            decision=AiConfirmationDecision.APPROVED,
            void_reason=None,
            batch_complete=True,
        ),
        errors={404: _ERR_NOT_FOUND, 409: _ERR_CONF_INVALID},
    ),
)
async def save_ai_confirmation_decision(
    confirmation_id: UUID,
    payload: SaveAiConfirmationDecisionRequest,
    auth_session: CurrentSessionDep,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> SaveAiConfirmationDecisionResponse:
    try:
        result = await service.save_ai_confirmation_decision(
            platform_session,
            tenant_session,
            ctx=tenant_ctx,
            session_id=auth_session.session_id,
            session_version=auth_session.session_version,
            confirmation_id=confirmation_id,
            payload=payload,
            now=clock(),
        )
    except AppError as exc:
        if isinstance(exc.detail, dict) and exc.detail.get("reason") == "session_changed":
            await tenant_session.commit()
            await platform_session.rollback()
        raise
    await tenant_session.commit()
    await platform_session.rollback()
    return result


# ---------------------------------------------------------------------------
# 页面 AI（4 个接口，均需 ai:assistant:use + 对应规格业务权限码）
# ---------------------------------------------------------------------------


@router.post(
    "/tenant/ai/list-filter",
    operation_id="runAiListFilter",
    summary="<AiFilter> 自然语言列表筛选建议（仅回填不自动查询）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        AiListFilterResponse(
            filter={"member_status": "active"},
            explanation="已筛选正常在职员工",
            unresolved=[],
        ),
        errors={403: _ERR_QUOTA, 422: _ERR_VALIDATION, 429: _ERR_RATE_LIMITED, 503: _ERR_UNAVAILABLE},
    ),
)
async def run_ai_list_filter(
    request: Request,
    payload: AiListFilterRequest,
    auth_session: CurrentSessionDep,
    tenant_ctx: TenantContextDep,
    clock: ClockDep,
    inner_model_builder: AiInnerModelBuilderDep,
) -> AiListFilterResponse:
    settings = get_settings(request)
    return await service.run_ai_list_filter(
        platform_session_factory=_get_platform_session_factory(request),
        ctx=tenant_ctx,
        session_id=auth_session.session_id,
        session_version=auth_session.session_version,
        payload=payload,
        app_env=settings.app_env,
        secret_box=_get_secret_box(request),
        clock=clock,
        inner_model_builder=inner_model_builder,
    )


@router.post(
    "/tenant/ai/record-summary",
    operation_id="runAiRecordSummary",
    summary="<AiSummary> 受限记录摘要（由服务端按当前用户身份重取并按白名单脱敏）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        AiRecordSummaryResponse(
            summary_markdown="### 概览\n当前筛选范围内共 3 名正常在职员工。",
            record_count=3,
        ),
        errors={
            403: _ERR_QUOTA,
            404: _ERR_NOT_FOUND,
            422: _ERR_VALIDATION,
            429: _ERR_RATE_LIMITED,
            503: _ERR_UNAVAILABLE,
        },
    ),
)
async def run_ai_record_summary(
    request: Request,
    payload: AiRecordSummaryRequest,
    auth_session: CurrentSessionDep,
    tenant_ctx: TenantContextDep,
    clock: ClockDep,
    inner_model_builder: AiInnerModelBuilderDep,
) -> AiRecordSummaryResponse:
    settings = get_settings(request)
    return await service.run_ai_record_summary(
        platform_session_factory=_get_platform_session_factory(request),
        ctx=tenant_ctx,
        session_id=auth_session.session_id,
        session_version=auth_session.session_version,
        payload=payload,
        app_env=settings.app_env,
        secret_box=_get_secret_box(request),
        clock=clock,
        inner_model_builder=inner_model_builder,
    )


@router.post(
    "/tenant/ai/form-fill",
    operation_id="runAiFormFill",
    summary="<AiFill> 自然语言表单预填（仅预览与回填白名单字段，不自动保存）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        AiFormFillResponse(
            values={"title": "关于周五系统维护的通知", "level": "important", "pinned": False},
            unresolved=[],
        ),
        errors={403: _ERR_QUOTA, 422: _ERR_VALIDATION, 429: _ERR_RATE_LIMITED, 503: _ERR_UNAVAILABLE},
    ),
)
async def run_ai_form_fill(
    request: Request,
    payload: AiFormFillRequest,
    auth_session: CurrentSessionDep,
    tenant_ctx: TenantContextDep,
    clock: ClockDep,
    inner_model_builder: AiInnerModelBuilderDep,
) -> AiFormFillResponse:
    settings = get_settings(request)
    return await service.run_ai_form_fill(
        platform_session_factory=_get_platform_session_factory(request),
        ctx=tenant_ctx,
        session_id=auth_session.session_id,
        session_version=auth_session.session_version,
        payload=payload,
        app_env=settings.app_env,
        secret_box=_get_secret_box(request),
        clock=clock,
        inner_model_builder=inner_model_builder,
    )


@router.post(
    "/tenant/ai/writing-assist",
    operation_id="runAiWritingAssist",
    summary="公告写作辅助（起草/润色/改写/总结，返回白名单 TiptapDoc，不保存草稿）",
    openapi_extra=route_policy(RouteCategory.TENANT, AI_ASSISTANT_USE),
    responses=contract_examples(
        AiWritingAssistResponse(
            content={
                "type": "doc",
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "各位同事好。"}]}],
            },
            content_markdown="各位同事好。",
            title_suggestion="关于系统维护的公告",
            summary_suggestion="本周五晚间进行例行维护。",
        ),
        errors={403: _ERR_QUOTA, 422: _ERR_VALIDATION, 429: _ERR_RATE_LIMITED, 503: _ERR_UNAVAILABLE},
    ),
)
async def run_ai_writing_assist(
    request: Request,
    payload: AiWritingAssistRequest,
    auth_session: CurrentSessionDep,
    tenant_ctx: TenantContextDep,
    clock: ClockDep,
    inner_model_builder: AiInnerModelBuilderDep,
) -> AiWritingAssistResponse:
    settings = get_settings(request)
    return await service.run_ai_writing_assist(
        platform_session_factory=_get_platform_session_factory(request),
        ctx=tenant_ctx,
        session_id=auth_session.session_id,
        session_version=auth_session.session_version,
        payload=payload,
        app_env=settings.app_env,
        secret_box=_get_secret_box(request),
        clock=clock,
        inner_model_builder=inner_model_builder,
    )
