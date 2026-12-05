"""系统参数接口路由：平台级与租户级系统参数读取与批量保存（单一标签 settings）。"""

from datetime import UTC, datetime

from fastapi import APIRouter

from app.auth.guard import ClockDep, CurrentSessionDep, TenantContextDep
from app.auth.permissions import (
    PLATFORM_SETTING_READ,
    PLATFORM_SETTING_UPDATE,
    SETTING_CONFIG_READ,
    SETTING_CONFIG_UPDATE,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.config_registry import (
    ConfigCategory,
    ConfigEffect,
    ConfigUnit,
    ConfigValueType,
    StricterDirection,
)
from app.core.deps import (
    PlatformSessionDep,
    TenantCrossDbReadSessions,
    TenantWriteSession,
)
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.settings import service
from app.modules.settings.schemas import (
    AllowedIntRange,
    PlatformSettingItem,
    PlatformSettingsResponse,
    SecretSettingState,
    SettingsCategoryItem,
    TenantSettingItem,
    TenantSettingsResponse,
    UpdatePlatformSettingsRequest,
    UpdateTenantSettingsRequest,
)

router = APIRouter(tags=["settings"])

_SAMPLE_UPDATED_AT = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)

_PLATFORM_SETTINGS_EXAMPLE = PlatformSettingsResponse(
    config_version=2,
    categories=[
        SettingsCategoryItem(key=ConfigCategory.SESSION, title="会话", order=20),
        SettingsCategoryItem(key=ConfigCategory.MONITORING, title="错误监控", order=70),
    ],
    items=[
        PlatformSettingItem(
            key="session.idle_timeout_seconds",
            title="会话空闲超时",
            description="服务端会话无刷新活动后的空闲失效时间（秒，租户覆盖仅可调短不可调长）",
            category=ConfigCategory.SESSION,
            value_type=ConfigValueType.INT,
            unit=ConfigUnit.SECONDS,
            minimum=900,
            maximum=86400,
            pattern_hint=None,
            effect=ConfigEffect.IMMEDIATE,
            allow_tenant_override=True,
            stricter_direction=StricterDirection.LOWER,
            default_value=28800,
            value=28800,
            secret=None,
            is_default=True,
            updated_at=None,
            updated_by=None,
        ),
        PlatformSettingItem(
            key="monitoring.server_dsn",
            title="后端错误监控上报地址",
            description="后端错误监控服务（Sentry / GlitchTip）DSN 地址，加密存储且接口仅显示末四位",
            category=ConfigCategory.MONITORING,
            value_type=ConfigValueType.SECRET,
            unit=None,
            minimum=12,
            maximum=512,
            pattern_hint="须符合 http(s)://<密钥>@<主机>/<项目编号> 格式",
            effect=ConfigEffect.IMMEDIATE,
            allow_tenant_override=False,
            stricter_direction=StricterDirection.NONE,
            default_value=None,
            value=None,
            secret=SecretSettingState(configured=True, last4="/123"),
            is_default=False,
            updated_at=_SAMPLE_UPDATED_AT,
            updated_by="平台管理员",
        ),
    ],
)

_TENANT_SETTINGS_EXAMPLE = TenantSettingsResponse(
    config_version=2,
    categories=[
        SettingsCategoryItem(key=ConfigCategory.SESSION, title="会话", order=20),
    ],
    items=[
        TenantSettingItem(
            key="session.idle_timeout_seconds",
            title="会话空闲超时",
            description="服务端会话无刷新活动后的空闲失效时间（秒，租户覆盖仅可调短不可调长）",
            category=ConfigCategory.SESSION,
            value_type=ConfigValueType.INT,
            unit=ConfigUnit.SECONDS,
            minimum=900,
            maximum=86400,
            pattern_hint=None,
            effect=ConfigEffect.IMMEDIATE,
            allow_tenant_override=True,
            stricter_direction=StricterDirection.LOWER,
            default_value=28800,
            platform_value=28800,
            override_value=7200,
            effective_value=7200,
            override_effective=True,
            allowed_range=AllowedIntRange(minimum=900, maximum=28800),
            locked=False,
            updated_at=_SAMPLE_UPDATED_AT,
            updated_by="租户管理员",
        ),
    ],
)

_VERSION_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="参数已被他人修改，请刷新后重试",
    detail={"current_version": 3},
)

_VALIDATION_FAILED_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="仅可调严：不得大于平台值 28800秒",
    detail={
        "fields": [
            {
                "loc": ["body", "changes", 0, "value"],
                "code": "config_not_stricter",
                "message": "仅可调严：不得大于平台值 28800秒",
            }
        ]
    },
)


@router.get(
    "/platform/settings",
    operation_id="getPlatformSettings",
    summary="获取平台系统参数",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_SETTING_READ),
    responses=contract_examples(_PLATFORM_SETTINGS_EXAMPLE),
)
async def get_platform_settings(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
) -> PlatformSettingsResponse:
    return await service.get_platform_settings(platform_session, auth_session)


@router.put(
    "/platform/settings",
    operation_id="updatePlatformSettings",
    summary="批量保存平台系统参数",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_SETTING_UPDATE),
    responses=contract_examples(
        _PLATFORM_SETTINGS_EXAMPLE,
        errors={
            409: _VERSION_CONFLICT_EXAMPLE,
            422: _VALIDATION_FAILED_EXAMPLE,
        },
    ),
)
async def update_platform_settings(
    payload: UpdatePlatformSettingsRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> PlatformSettingsResponse:
    return await service.update_platform_settings(
        platform_session,
        auth_session,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/tenant/settings",
    operation_id="getTenantSettings",
    summary="获取租户系统参数",
    openapi_extra=route_policy(RouteCategory.TENANT, SETTING_CONFIG_READ),
    responses=contract_examples(_TENANT_SETTINGS_EXAMPLE),
)
async def get_tenant_settings(
    tenant_ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
) -> TenantSettingsResponse:
    platform_session, tenant_session = sessions
    return await service.get_tenant_settings(platform_session, tenant_session, tenant_ctx)


@router.put(
    "/tenant/settings",
    operation_id="updateTenantSettings",
    summary="批量保存租户系统参数",
    openapi_extra=route_policy(RouteCategory.TENANT, SETTING_CONFIG_UPDATE),
    responses=contract_examples(
        _TENANT_SETTINGS_EXAMPLE,
        errors={
            409: _VERSION_CONFLICT_EXAMPLE,
            422: _VALIDATION_FAILED_EXAMPLE,
        },
    ),
)
async def update_tenant_settings(
    payload: UpdateTenantSettingsRequest,
    tenant_ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> TenantSettingsResponse:
    return await service.update_tenant_settings(
        platform_session,
        tenant_session,
        tenant_ctx,
        payload=payload,
        clock=clock,
    )
