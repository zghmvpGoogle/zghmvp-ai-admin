"""AI 平台管理与租户管理核心业务逻辑（16 个管理接口 + 开发种子辅助，#121 / #122）。

不注册为 AI 工具：供应商密钥、模型与场景路由管理属于高敏感配置操作，严禁开放给 AI 智能体调用。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Final
from uuid import UUID

import httpx2 as httpx
from pydantic import JsonValue
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.budget import (
    get_tenant_budget_setting,
    read_month_budget_usage_map,
    upsert_tenant_budget_setting,
)
from app.ai.gateway import ConnectionTestResult, probe_provider_connection
from app.ai.prompts import get_default_prompt_version, get_prompt_version, list_prompt_versions
from app.ai.prompts.base import PromptVersion
from app.ai.providers import (
    APPROVED_PROVIDERS,
    build_provider_key_aad,
    resolve_provider_base_url,
    validate_dev_base_url,
)
from app.ai.quota import (
    CONNECTION_TEST_RATE_LIMIT_PER_MINUTE,
    RATE_WINDOW_SECONDS,
    check_and_record_user_rate_limit,
    parse_usage_month,
)
from app.auth.authorization import TenantContext
from app.auth.guard import UtcClock, enter_tenant_write_guard, utc_now
from app.auth.permissions import AI_SETTING_EDIT
from app.auth.tenant_audit import TenantAuditAction, write_tenant_audit
from app.core.ai_deps import ConnectionProbeFn
from app.core.config_registry import (
    ANALYSIS_MODEL_ACCESS_LEVELS_KEY,
    ANALYSIS_MODEL_TIER_GRANTS_KEY,
)
from app.core.config_store import (
    ConfigChangeAction,
    ConfigChangeInput,
    ConfigLoadError,
    ensure_tenant_config_loaded,
    get_active_config_store,
    get_config_value,
)
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, SecretBoxDecryptError
from app.core.settings import AppEnv
from app.db.ai_enums import AiKeySource, AiProviderCode, AiScene
from app.db.platform.ai import (
    AiModel,
    AiPlatformSceneRoute,
    AiProvider,
    AiQuotaMonth,
    AiUsageDaily,
)
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.plans import Plan
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.ai import AiTenantKey, AiTenantSceneRoute
from app.db.tenant.analysis import DatasetModelAccessLevel
from app.db.tenant.audit import TenantAuditActorType, TenantAuditOutcome
from app.db.tenant.config import TenantConfigOverride, TenantConfigState
from app.modules.ai.schemas import (
    AiDailyUsageItem,
    AiKeyState,
    AiModelUsageItem,
    AiPromptVersionItem,
    AiPromptVersionsResponse,
    AiProviderUsageItem,
    AiSceneUsageItem,
    AiUsageSummaryBucket,
    CreatePlatformAiModelRequest,
    PlatformAiModelItem,
    PlatformAiProviderItem,
    PlatformAiProvidersResponse,
    PlatformAiSceneRouteItem,
    PlatformAiSceneRoutesResponse,
    PlatformAiTenantUsageItem,
    PlatformAiUsageResponse,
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
from app.modules.analysis.service import (
    inspect_tenant_model_tier_grants,
    read_tenant_allowed_model_access_levels,
)
from app.modules.audit import service as audit_service
from app.tenancy import TenantEnginePool, evaluate_tenant_access, get_tenant_schema_head, open_tenant_session

_MODEL_ACCESS_LEVEL_ORDER: Final[tuple[DatasetModelAccessLevel, ...]] = (
    DatasetModelAccessLevel.NONE,
    DatasetModelAccessLevel.SCHEMA,
    DatasetModelAccessLevel.SUMMARY,
    DatasetModelAccessLevel.SAMPLE,
    DatasetModelAccessLevel.DETAIL,
)

_logger = logging.getLogger(__name__)


def _parse_allowed_levels_raw(raw: object) -> list[DatasetModelAccessLevel]:
    allowed: set[DatasetModelAccessLevel] = set()
    if isinstance(raw, str):
        for token in raw.split(","):
            cleaned = token.strip().lower()
            if not cleaned:
                continue
            try:
                allowed.add(DatasetModelAccessLevel(cleaned))
            except ValueError:
                continue
    if not allowed:
        allowed.add(DatasetModelAccessLevel.NONE)
    return [lvl for lvl in _MODEL_ACCESS_LEVEL_ORDER if lvl in allowed]


async def _load_tenant_tier_grants_for_admin(
    tenant_id: UUID,
    *,
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
) -> tuple[int, list[DatasetModelAccessLevel], dict[UUID, DatasetModelAccessLevel], bool]:
    """加载租户逐模型授权配置供管理页展示与修复；若仅 model_tier_grants 损坏则降级返回待修复标记。"""
    store = get_active_config_store()
    try:
        await ensure_tenant_config_loaded(
            tenant_id,
            platform_session=platform_session,
            tenant_session=tenant_session,
        )
        _plat_snap, tenant_snap = await store.read_tenant_state(
            tenant_id,
            platform_session=platform_session,
            tenant_session=tenant_session,
        )
    except ConfigLoadError as exc:
        if ANALYSIS_MODEL_TIER_GRANTS_KEY not in str(exc):
            raise
        _logger.warning(
            "检测到租户逐模型数据访问授权配置损坏，管理接口返回待修复状态",
            extra={"tenant_id": str(tenant_id)},
        )
        version = (
            await tenant_session.execute(select(TenantConfigState.version).where(TenantConfigState.id == 1))
        ).scalar_one_or_none()
        if version is None:
            raise
        override_row = (
            await tenant_session.execute(
                select(TenantConfigOverride.value_json).where(
                    TenantConfigOverride.key == ANALYSIS_MODEL_ACCESS_LEVELS_KEY
                )
            )
        ).scalar_one_or_none()
        if override_row is not None:
            raw_levels: object = override_row
        else:
            if not store.is_platform_loaded:
                await store.load_platform_snapshot(session=platform_session)
            raw_levels = get_config_value(ANALYSIS_MODEL_ACCESS_LEVELS_KEY)
        return int(version), _parse_allowed_levels_raw(raw_levels), {}, True

    allowed_levels_set = read_tenant_allowed_model_access_levels(tenant_id)
    allowed_levels_ordered = [lvl for lvl in _MODEL_ACCESS_LEVEL_ORDER if lvl in allowed_levels_set]
    raw_grants, grants_corrupted = inspect_tenant_model_tier_grants(tenant_id)
    return tenant_snap.version, allowed_levels_ordered, raw_grants, grants_corrupted


_MODEL_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._:/-]{1,100}$")
_MIN_SECRET_LENGTH: Final[int] = 12


def _field_error(loc: list[str], code: str, message: str) -> AppError:
    loc_items: list[JsonValue] = list(loc)
    return AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [{"loc": loc_items, "code": code, "message": message}]},
    )


@dataclass(slots=True)
class _UsageAcc:
    input_tokens: int = 0
    output_tokens: int = 0
    cost_cny: Decimal = Decimal("0")
    call_count: int = 0
    fallback_count: int = 0
    failed_count: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def add(self, row: AiUsageDaily) -> None:
        self.input_tokens += int(row.input_tokens)
        self.output_tokens += int(row.output_tokens)
        self.cost_cny += Decimal(row.cost_cny)
        self.call_count += int(row.call_count)
        self.fallback_count += int(row.fallback_count)
        self.failed_count += int(row.error_count)


def _version_conflict(current_version: int, message: str = "数据已被他人更新，请刷新后重试") -> AppError:
    return AppError(
        ErrorCode.OBJECT_VERSION_CONFLICT,
        message,
        detail={"current_version": current_version},
    )


def _parse_provider_code(
    raw_code: str,
    *,
    app_env: AppEnv,
    allow_dev_local: bool,
    loc: list[str] | None = None,
) -> AiProviderCode:
    field_loc = loc or ["path", "provider_code"]
    try:
        code = AiProviderCode(raw_code.strip())
    except ValueError:
        raise _field_error(field_loc, "ai_provider_not_approved", f"不在核准清单内的 AI 供应商：{raw_code}") from None
    spec = APPROVED_PROVIDERS.get(code)
    if spec is None:
        raise _field_error(field_loc, "ai_provider_not_approved", f"不在核准清单内的 AI 供应商：{raw_code}")
    if spec.dev_only:
        if not allow_dev_local:
            raise _field_error(field_loc, "ai_provider_not_approved", "租户自有密钥不支持开发测试用模型（dev_local）")
        if app_env is not AppEnv.DEVELOPMENT:
            raise _field_error(
                field_loc,
                "ai_dev_provider_forbidden",
                "非开发环境禁止操作开发测试用模型（dev_local）",
            )
    return code


def _validate_api_key_value(raw_secret: str, *, loc: list[str]) -> str:
    cleaned = raw_secret.strip()
    if len(cleaned) < _MIN_SECRET_LENGTH:
        raise _field_error(loc, "ai_secret_too_short", f"API 密钥长度至少为 {_MIN_SECRET_LENGTH} 个字符")
    return cleaned


def _model_to_item(row: AiModel) -> PlatformAiModelItem:
    return PlatformAiModelItem(
        model_id=row.id,
        provider_code=row.provider_code,
        model_name=row.model_name,
        display_name=row.display_name,
        input_price_per_million=row.input_price_per_million,
        output_price_per_million=row.output_price_per_million,
        enabled=row.enabled,
        version=row.version,
        updated_at=row.updated_at,
    )


def _provider_to_item(
    code: AiProviderCode,
    row: AiProvider | None,
    models: list[AiModel],
) -> PlatformAiProviderItem:
    spec = APPROVED_PROVIDERS[code]
    configured = row is not None and row.api_key_ciphertext is not None
    return PlatformAiProviderItem(
        provider_code=code,
        name=spec.name,
        fixed_base_url=spec.fixed_base_url,
        dev_only=spec.dev_only,
        enabled=bool(row.enabled) if row is not None else False,
        key=AiKeyState(
            configured=configured,
            last4=row.key_last4 if (row is not None and configured) else None,
        ),
        dev_base_url=row.dev_base_url if (row is not None and spec.dev_only) else None,
        version=row.version if row is not None else 0,
        updated_at=row.updated_at if row is not None else None,
        models=[_model_to_item(m) for m in models],
    )


def _build_prompt_version_items() -> list[AiPromptVersionItem]:
    return [
        AiPromptVersionItem(
            scene=pv.scene,
            version=pv.version,
            title=pv.title,
            released_at=pv.released_at,
            instructions=pv.instructions,
            is_default=(pv.version == get_default_prompt_version(pv.scene)),
        )
        for pv in list_prompt_versions()
    ]


def _advisory_lock_key(namespace: str, *parts: object) -> int:
    digest = hashlib.sha256(":".join((namespace, *(str(p) for p in parts))).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def _month_date_bounds(month_start: date) -> tuple[date, date]:
    last_day = monthrange(month_start.year, month_start.month)[1]
    return month_start, date(month_start.year, month_start.month, last_day)


# ---------------------------------------------------------------------------
# 平台 AI 管理（9 个接口）
# ---------------------------------------------------------------------------


async def list_platform_ai_providers(
    platform_session: AsyncSession,
    *,
    app_env: AppEnv,
) -> PlatformAiProvidersResponse:
    """列出当前环境核准清单内的全部供应商及其已登记模型（非开发环境不返回 dev_local）。"""
    visible_codes = [
        code for code, spec in APPROVED_PROVIDERS.items() if not spec.dev_only or app_env is AppEnv.DEVELOPMENT
    ]
    provider_rows = {
        row.provider_code: row
        for row in (
            await platform_session.execute(select(AiProvider).where(AiProvider.provider_code.in_(visible_codes)))
        )
        .scalars()
        .all()
    }
    model_rows = list(
        (
            await platform_session.execute(
                select(AiModel)
                .where(AiModel.provider_code.in_(visible_codes))
                .order_by(AiModel.created_at.asc(), AiModel.model_name.asc())
            )
        )
        .scalars()
        .all()
    )
    models_by_provider: dict[AiProviderCode, list[AiModel]] = {code: [] for code in visible_codes}
    for m in model_rows:
        models_by_provider[m.provider_code].append(m)

    return PlatformAiProvidersResponse(
        items=[_provider_to_item(code, provider_rows.get(code), models_by_provider[code]) for code in visible_codes]
    )


async def update_platform_ai_provider(
    platform_session: AsyncSession,
    *,
    raw_provider_code: str,
    payload: UpdatePlatformAiProviderRequest,
    actor_account_id: UUID,
    app_env: AppEnv,
    secret_box: SecretBox,
    now: datetime | None = None,
) -> PlatformAiProviderItem:
    """更新平台核准供应商启停、平台密钥或 dev_local 接口地址（带乐观锁与审计，绝不记录明文）。"""
    code = _parse_provider_code(raw_provider_code, app_env=app_env, allow_dev_local=True)
    spec = APPROVED_PROVIDERS[code]
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)

    if payload.api_key is not None and payload.clear_api_key:
        raise _field_error(
            ["body", "clear_api_key"],
            "ai_secret_conflict",
            "不能同时提交新密钥与清除密钥",
        )

    existing = await platform_session.get(AiProvider, code)
    current_version = existing.version if existing is not None else 0
    if payload.expected_version != current_version:
        raise _version_conflict(current_version)

    # 校验开发地址约束：正式供应商禁止设置；dev_local 仅允许 https:// 或回环 http://
    resolved_dev_url: str | None = None
    if spec.dev_only:
        candidate_url = (
            payload.dev_base_url
            if payload.dev_base_url is not None
            else (existing.dev_base_url if existing is not None else None)
        )
        if not candidate_url:
            raise _field_error(
                ["body", "dev_base_url"],
                "ai_dev_base_url_invalid",
                "开发测试用模型必须填写合法的接口地址（https:// 或回环 http://）",
            )
        resolved_dev_url = validate_dev_base_url(candidate_url, field_loc=("body", "dev_base_url"))
    elif payload.dev_base_url is not None:
        raise _field_error(
            ["body", "dev_base_url"],
            "ai_dev_base_url_invalid",
            "核准正式供应商使用代码内置固定地址，禁止自定义接口地址",
        )

    aad = build_provider_key_aad(code, tenant_id=None)
    key_changed = False
    new_ciphertext = existing.api_key_ciphertext if existing is not None else None
    new_last4 = existing.key_last4 if existing is not None else None

    if payload.clear_api_key:
        if new_ciphertext is not None:
            key_changed = True
        new_ciphertext = None
        new_last4 = None
    elif payload.api_key is not None:
        raw_secret = _validate_api_key_value(payload.api_key.get_secret_value(), loc=["body", "api_key"])
        new_ciphertext = secret_box.encrypt(raw_secret, aad=aad)
        new_last4 = raw_secret[-4:]
        key_changed = True

    enabled_before = bool(existing.enabled) if existing is not None else False
    dev_url_before = existing.dev_base_url if existing is not None else None
    if existing is None:
        row = AiProvider(
            provider_code=code,
            enabled=payload.enabled,
            api_key_ciphertext=new_ciphertext,
            key_last4=new_last4,
            dev_base_url=resolved_dev_url,
            version=1,
            updated_by_account_id=actor_account_id,
            updated_at=effective_now,
        )
        platform_session.add(row)
    else:
        row = existing
        row.enabled = payload.enabled
        row.api_key_ciphertext = new_ciphertext
        row.key_last4 = new_last4
        row.dev_base_url = resolved_dev_url
        row.version += 1
        row.updated_by_account_id = actor_account_id
        row.updated_at = effective_now

    await platform_session.flush()
    await record_platform_audit(
        platform_session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        action=AuditAction.PLATFORM_AI_PROVIDER_UPDATED,
        target_type="ai_provider",
        target_id=code.value,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "provider_code": code.value,
            "enabled": row.enabled,
            "enabled_changed": (enabled_before != row.enabled),
            "key_changed": key_changed,
            "dev_base_url_changed": (dev_url_before != row.dev_base_url),
            "version": row.version,
        },
    )

    models = list(
        (
            await platform_session.execute(
                select(AiModel)
                .where(AiModel.provider_code == code)
                .order_by(AiModel.created_at.asc(), AiModel.model_name.asc())
            )
        )
        .scalars()
        .all()
    )
    return _provider_to_item(code, row, models)


async def create_platform_ai_model(
    platform_session: AsyncSession,
    *,
    raw_provider_code: str,
    payload: CreatePlatformAiModelRequest,
    actor_account_id: UUID,
    app_env: AppEnv,
    now: datetime | None = None,
) -> PlatformAiModelItem:
    """在指定核准供应商下新增平台模型与价格配置。"""
    code = _parse_provider_code(raw_provider_code, app_env=app_env, allow_dev_local=True)
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)

    model_name = payload.model_name.strip()
    if not _MODEL_NAME_RE.fullmatch(model_name):
        raise _field_error(
            ["body", "model_name"],
            "ai_model_name_invalid",
            "模型名称格式无效，仅允许字母、数字及 ._:/- 且长度 1–100",
        )
    display_name = payload.display_name.strip()
    if not display_name:
        raise _field_error(["body", "display_name"], "invalid_display_name", "模型展示名称不能为空")

    dup = (
        await platform_session.execute(
            select(AiModel.id).where(AiModel.provider_code == code, AiModel.model_name == model_name)
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise _field_error(
            ["body", "model_name"],
            "ai_model_name_invalid",
            f"供应商 {code.value} 下已存在同名模型：{model_name}",
        )

    row = AiModel(
        provider_code=code,
        model_name=model_name,
        display_name=display_name,
        input_price_per_million=payload.input_price_per_million,
        output_price_per_million=payload.output_price_per_million,
        enabled=payload.enabled,
        version=1,
        created_by_account_id=actor_account_id,
        updated_by_account_id=actor_account_id,
        created_at=effective_now,
        updated_at=effective_now,
    )
    platform_session.add(row)
    await platform_session.flush()

    await record_platform_audit(
        platform_session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        action=AuditAction.PLATFORM_AI_MODEL_CREATED,
        target_type="ai_model",
        target_id=str(row.id),
        outcome=AuditOutcome.ALLOWED,
        detail={
            "provider_code": code.value,
            "model_name": row.model_name,
            "display_name": row.display_name,
            "enabled": row.enabled,
        },
    )
    return _model_to_item(row)


async def _is_model_referenced_anywhere(
    platform_session: AsyncSession,
    *,
    model_id: UUID,
    engine_pool: TenantEnginePool | None = None,
    now: datetime | None = None,
) -> bool:
    """检查模型是否被平台默认场景路由或任意就绪租户的场景覆盖路由引用。"""
    platform_ref = (
        await platform_session.execute(
            select(AiPlatformSceneRoute.scene).where(
                (AiPlatformSceneRoute.primary_model_id == model_id) | (AiPlatformSceneRoute.backup_model_id == model_id)
            )
        )
    ).first()
    if platform_ref is not None:
        return True

    expected_head = get_tenant_schema_head()
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    tenants = list(
        (
            await platform_session.execute(
                select(Tenant).where(
                    Tenant.lifecycle_status.in_((TenantLifecycleStatus.READY, TenantLifecycleStatus.MAINTENANCE))
                )
            )
        )
        .scalars()
        .all()
    )
    for tenant in tenants:
        decision = evaluate_tenant_access(
            exists=True,
            lifecycle_status=tenant.lifecycle_status,
            schema_revision=tenant.schema_revision,
            expected_schema_head=expected_head,
            expires_at=tenant.expires_at,
            now=effective_now,
        )
        if not decision.allowed:
            continue
        async with open_tenant_session(
            tenant.id,
            platform_session=platform_session,
            engine_pool=engine_pool,
            now=effective_now,
        ) as t_sess:
            tenant_ref = (
                await t_sess.execute(
                    select(AiTenantSceneRoute.scene).where(
                        (AiTenantSceneRoute.primary_model_id == model_id)
                        | (AiTenantSceneRoute.backup_model_id == model_id)
                    )
                )
            ).first()
            if tenant_ref is not None:
                return True
    return False


async def update_platform_ai_model(
    platform_session: AsyncSession,
    *,
    model_id: UUID,
    payload: UpdatePlatformAiModelRequest,
    actor_account_id: UUID,
    app_env: AppEnv,
    engine_pool: TenantEnginePool | None = None,
    now: datetime | None = None,
) -> PlatformAiModelItem:
    """更新平台模型展示名、价格或启停状态（被任何场景路由引用时禁止停用）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    row = await platform_session.get(AiModel, model_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "AI 模型不存在")
    if row.provider_code is AiProviderCode.DEV_LOCAL and app_env is not AppEnv.DEVELOPMENT:
        raise _field_error(["path", "model_id"], "ai_dev_provider_forbidden", "非开发环境禁止操作开发测试用模型")
    if payload.expected_version != row.version:
        raise _version_conflict(row.version)

    if payload.enabled is False and row.enabled:
        in_use = await _is_model_referenced_anywhere(
            platform_session,
            model_id=model_id,
            engine_pool=engine_pool,
            now=effective_now,
        )
        if in_use:
            raise _field_error(
                ["body", "enabled"],
                "ai_model_in_use",
                "该模型正被平台或租户场景路由引用，请先切换相关路由后再停用",
            )

    if payload.display_name is not None:
        clean_name = payload.display_name.strip()
        if not clean_name:
            raise _field_error(["body", "display_name"], "invalid_display_name", "模型展示名称不能为空")
        row.display_name = clean_name
    if payload.input_price_per_million is not None:
        row.input_price_per_million = payload.input_price_per_million
    if payload.output_price_per_million is not None:
        row.output_price_per_million = payload.output_price_per_million
    if payload.enabled is not None:
        row.enabled = payload.enabled

    row.version += 1
    row.updated_by_account_id = actor_account_id
    row.updated_at = effective_now
    await platform_session.flush()

    await record_platform_audit(
        platform_session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        action=AuditAction.PLATFORM_AI_MODEL_UPDATED,
        target_type="ai_model",
        target_id=str(row.id),
        outcome=AuditOutcome.ALLOWED,
        detail={
            "provider_code": row.provider_code.value,
            "model_name": row.model_name,
            "enabled": row.enabled,
            "version": row.version,
        },
    )
    return _model_to_item(row)


async def list_platform_ai_scene_routes(
    platform_session: AsyncSession,
) -> PlatformAiSceneRoutesResponse:
    """列出全部 AI 场景的平台默认路由。"""
    routes = {r.scene: r for r in (await platform_session.execute(select(AiPlatformSceneRoute))).scalars().all()}
    model_ids: set[UUID] = set()
    for r in routes.values():
        model_ids.add(r.primary_model_id)
        if r.backup_model_id is not None:
            model_ids.add(r.backup_model_id)
    models_by_id = (
        {
            m.id: m
            for m in (await platform_session.execute(select(AiModel).where(AiModel.id.in_(model_ids)))).scalars().all()
        }
        if model_ids
        else {}
    )

    items: list[PlatformAiSceneRouteItem] = []
    for scene in AiScene:
        r = routes.get(scene)
        if r is None:
            items.append(
                PlatformAiSceneRouteItem(
                    scene=scene,
                    configured=False,
                    prompt_version=get_default_prompt_version(scene),
                    version=0,
                )
            )
            continue
        primary = models_by_id.get(r.primary_model_id)
        backup = models_by_id.get(r.backup_model_id) if r.backup_model_id is not None else None
        items.append(
            PlatformAiSceneRouteItem(
                scene=scene,
                configured=True,
                primary_model_id=r.primary_model_id,
                primary_model_name=primary.display_name if primary is not None else None,
                primary_provider_code=primary.provider_code if primary is not None else None,
                backup_model_id=r.backup_model_id,
                backup_model_name=backup.display_name if backup is not None else None,
                backup_provider_code=backup.provider_code if backup is not None else None,
                prompt_version=r.prompt_version,
                version=r.version,
                updated_at=r.updated_at,
            )
        )
    return PlatformAiSceneRoutesResponse(items=items)


async def _validate_route_model_choice(
    platform_session: AsyncSession,
    *,
    model_id: UUID,
    field_name: str,
    app_env: AppEnv,
    require_non_dev: bool = False,
) -> AiModel:
    model = await platform_session.get(AiModel, model_id)
    if model is None:
        raise _field_error(["body", field_name], "ai_model_disabled", "所选 AI 模型不存在")
    spec = APPROVED_PROVIDERS.get(model.provider_code)
    if spec is None:
        raise _field_error(["body", field_name], "ai_provider_not_approved", "所选模型所属供应商不在核准清单内")
    if spec.dev_only:
        if app_env is not AppEnv.DEVELOPMENT:
            raise _field_error(
                ["body", field_name],
                "ai_dev_provider_forbidden",
                "非开发环境禁止在场景路由中选择开发测试用模型",
            )
        if require_non_dev:
            raise _field_error(
                ["body", field_name],
                "ai_provider_not_approved",
                "使用租户自有密钥时不可选择开发测试用模型",
            )
    if not model.enabled:
        raise _field_error(["body", field_name], "ai_model_disabled", f"所选模型「{model.display_name}」未启用")
    provider = await platform_session.get(AiProvider, model.provider_code)
    if provider is None or not provider.enabled:
        raise _field_error(
            ["body", field_name],
            "ai_model_disabled",
            f"所选模型所属供应商「{spec.name}」尚未启用",
        )
    return model


def _route_prompt(scene: AiScene, version: str) -> PromptVersion:
    prompt = get_prompt_version(scene, version)
    # 分析路由同时服务只读、提案、代码起草/解释/修复、自主探索、自然语言规划、规则推荐与 AI 仪表盘提案。
    if scene is AiScene.ANALYSIS_CHAT and prompt.version in {"v1", "v2", "v3", "v4", "v5", "v6", "v7"}:
        raise _field_error(
            ["body", "prompt_version"],
            "ai_prompt_version_incompatible",
            "该版本不支持自然语言条件提案、代码修复、自主探索规划、规则映射推荐与 AI 仪表盘提案，请选择 v8。",
        )
    return prompt


async def update_platform_ai_scene_route(
    platform_session: AsyncSession,
    *,
    scene: AiScene,
    payload: UpdatePlatformAiSceneRouteRequest,
    actor_account_id: UUID,
    app_env: AppEnv,
    now: datetime | None = None,
) -> PlatformAiSceneRouteItem:
    """更新指定 AI 场景的平台默认主备模型与提示词版本。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    pv = _route_prompt(scene, payload.prompt_version)

    if payload.backup_model_id is not None and payload.backup_model_id == payload.primary_model_id:
        raise _field_error(["body", "backup_model_id"], "ai_route_same_model", "备用模型不能与主用模型相同")

    primary = await _validate_route_model_choice(
        platform_session,
        model_id=payload.primary_model_id,
        field_name="primary_model_id",
        app_env=app_env,
    )
    backup: AiModel | None = None
    if payload.backup_model_id is not None:
        backup = await _validate_route_model_choice(
            platform_session,
            model_id=payload.backup_model_id,
            field_name="backup_model_id",
            app_env=app_env,
        )

    existing = await platform_session.get(AiPlatformSceneRoute, scene)
    current_version = existing.version if existing is not None else 0
    if payload.expected_version != current_version:
        raise _version_conflict(current_version)

    if existing is None:
        row = AiPlatformSceneRoute(
            scene=scene,
            primary_model_id=primary.id,
            backup_model_id=backup.id if backup is not None else None,
            prompt_version=pv.version,
            version=1,
            updated_by_account_id=actor_account_id,
            updated_at=effective_now,
        )
        platform_session.add(row)
    else:
        row = existing
        row.primary_model_id = primary.id
        row.backup_model_id = backup.id if backup is not None else None
        row.prompt_version = pv.version
        row.version += 1
        row.updated_by_account_id = actor_account_id
        row.updated_at = effective_now

    await platform_session.flush()
    await record_platform_audit(
        platform_session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        action=AuditAction.PLATFORM_AI_SCENE_ROUTE_UPDATED,
        target_type="ai_scene_route",
        target_id=scene.value,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "scene": scene.value,
            "primary_model_id": str(primary.id),
            "backup_model_id": str(backup.id) if backup is not None else None,
            "prompt_version": pv.version,
            "version": row.version,
        },
    )

    return PlatformAiSceneRouteItem(
        scene=scene,
        configured=True,
        primary_model_id=primary.id,
        primary_model_name=primary.display_name,
        primary_provider_code=primary.provider_code,
        backup_model_id=backup.id if backup is not None else None,
        backup_model_name=backup.display_name if backup is not None else None,
        backup_provider_code=backup.provider_code if backup is not None else None,
        prompt_version=row.prompt_version,
        version=row.version,
        updated_at=row.updated_at,
    )


def list_platform_ai_prompt_versions() -> AiPromptVersionsResponse:
    """列出全部场景的已发布提示词版本（只读）。"""
    return AiPromptVersionsResponse(items=_build_prompt_version_items())


async def run_platform_ai_provider_test(
    platform_session: AsyncSession,
    *,
    raw_provider_code: str,
    payload: TestAiConnectionRequest,
    actor_account_id: UUID,
    app_env: AppEnv,
    secret_box: SecretBox,
    now: datetime | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    probe_fn: ConnectionProbeFn | None = None,
) -> TestAiConnectionResponse:
    """平台侧安全测试连接：固定地址 + EgressGuardTransport，每账号每分钟 5 次限流，不回显上游正文，不扣额度。"""
    code = _parse_provider_code(raw_provider_code, app_env=app_env, allow_dev_local=True)
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)

    # 平台账号级每分钟 5 次防刷限流（基于事务咨询锁 + 近 60 秒平台审计计数）
    lock_key = _advisory_lock_key("ai_conn_test_platform", actor_account_id)
    await platform_session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    recent_count, oldest_at = await audit_service.count_recent_platform_audit_actions(
        platform_session,
        actor_account_id=actor_account_id,
        action=AuditAction.PLATFORM_AI_CONNECTION_TESTED,
        since=effective_now - timedelta(seconds=RATE_WINDOW_SECONDS),
    )
    if recent_count >= CONNECTION_TEST_RATE_LIMIT_PER_MINUTE:
        retry_seconds = (
            max(
                1,
                min(
                    RATE_WINDOW_SECONDS,
                    math.ceil((oldest_at + timedelta(seconds=RATE_WINDOW_SECONDS) - effective_now).total_seconds()),
                ),
            )
            if oldest_at is not None
            else RATE_WINDOW_SECONDS
        )
        raise AppError(
            ErrorCode.RATE_LIMITED,
            f"测试连接请求过于频繁，请 {retry_seconds} 秒后重试",
            detail={"retry_after_seconds": retry_seconds},
        )

    model = await platform_session.get(AiModel, payload.model_id)
    if model is None or model.provider_code is not code:
        raise AppError(ErrorCode.NOT_FOUND, "指定供应商下不存在该模型")

    provider = await platform_session.get(AiProvider, code)
    if provider is None or provider.api_key_ciphertext is None:
        result = ConnectionTestResult(ok=False, result_kind="auth_failed", latency_ms=0)
    else:
        base_url = resolve_provider_base_url(
            code,
            dev_base_url=provider.dev_base_url,
            app_env=app_env,
        )
        try:
            api_key = secret_box.decrypt(provider.api_key_ciphertext, aad=build_provider_key_aad(code, tenant_id=None))
        except SecretBoxDecryptError:
            result = ConnectionTestResult(ok=False, result_kind="auth_failed", latency_ms=0)
        else:
            if probe_fn is not None:
                result = await probe_fn(
                    provider_code=code,
                    model_name=model.model_name,
                    base_url=base_url,
                    api_key=api_key,
                )
            else:
                result = await probe_provider_connection(
                    provider_code=code,
                    model_name=model.model_name,
                    base_url=base_url,
                    api_key=api_key,
                    inner_transport=http_transport,
                )

    await record_platform_audit(
        platform_session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        action=AuditAction.PLATFORM_AI_CONNECTION_TESTED,
        target_type="ai_provider",
        target_id=code.value,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "provider_code": code.value,
            "model_id": str(model.id),
            "model_name": model.model_name,
            "result_kind": result.result_kind,
            "latency_ms": result.latency_ms,
        },
    )
    return TestAiConnectionResponse(
        ok=result.ok,
        result_kind=result.result_kind,
        latency_ms=result.latency_ms,
    )


async def get_platform_ai_usage(
    platform_session: AsyncSession,
    *,
    raw_month: str | None = None,
    now: datetime | None = None,
) -> PlatformAiUsageResponse:
    """按月汇总全平台与各租户的 AI 额度、用量、费用及供应商/模型/场景分布。"""
    month_start = parse_usage_month(raw_month, now=now)
    month_str = f"{month_start.year:04d}-{month_start.month:02d}"
    start_day, end_day = _month_date_bounds(month_start)

    tenant_rows = (
        await platform_session.execute(
            select(
                Tenant.id,
                Tenant.code,
                Tenant.name,
                Plan.ai_monthly_token_quota,
            )
            .join(Plan, Plan.id == Tenant.plan_id)
            .order_by(Tenant.code.asc())
        )
    ).all()

    quota_rows = {
        row.tenant_id: row
        for row in (await platform_session.execute(select(AiQuotaMonth).where(AiQuotaMonth.month == month_start)))
        .scalars()
        .all()
    }

    daily_rows = list(
        (
            await platform_session.execute(
                select(AiUsageDaily).where(AiUsageDaily.usage_date >= start_day, AiUsageDaily.usage_date <= end_day)
            )
        )
        .scalars()
        .all()
    )

    tenant_key_tokens: dict[UUID, int] = {}
    tenant_total_calls: dict[UUID, int] = {}
    tenant_total_fallbacks: dict[UUID, int] = {}
    by_provider_map: dict[AiProviderCode, _UsageAcc] = {}
    by_model_map: dict[tuple[AiProviderCode, str], _UsageAcc] = {}
    by_scene_map: dict[AiScene, _UsageAcc] = {}

    total_cost = Decimal("0")
    total_calls = 0
    total_fallbacks = 0

    for d in daily_rows:
        tokens = int(d.input_tokens) + int(d.output_tokens)
        cost = Decimal(d.cost_cny)
        calls = int(d.call_count)
        fallbacks = int(d.fallback_count)

        total_cost += cost
        total_calls += calls
        total_fallbacks += fallbacks

        tenant_total_calls[d.tenant_id] = tenant_total_calls.get(d.tenant_id, 0) + calls
        tenant_total_fallbacks[d.tenant_id] = tenant_total_fallbacks.get(d.tenant_id, 0) + fallbacks
        if d.key_source is AiKeySource.TENANT:
            tenant_key_tokens[d.tenant_id] = tenant_key_tokens.get(d.tenant_id, 0) + tokens

        by_provider_map.setdefault(d.provider_code, _UsageAcc()).add(d)
        by_model_map.setdefault((d.provider_code, d.model_name), _UsageAcc()).add(d)
        by_scene_map.setdefault(d.scene, _UsageAcc()).add(d)

    tenant_items: list[PlatformAiTenantUsageItem] = []
    total_used_tokens = 0
    total_reserved_tokens = 0
    for tid, tcode, tname, quota_limit in tenant_rows:
        q = quota_rows.get(tid)
        used = int(q.used_tokens) if q is not None else 0
        reserved = int(q.reserved_tokens) if q is not None else 0
        used_cost = Decimal(q.used_cost_cny) if q is not None else Decimal("0")
        total_used_tokens += used
        total_reserved_tokens += reserved
        tenant_items.append(
            PlatformAiTenantUsageItem(
                tenant_id=tid,
                tenant_code=str(tcode),
                tenant_name=str(tname),
                quota_tokens=int(quota_limit),
                used_tokens=used,
                reserved_tokens=reserved,
                used_cost_cny=used_cost,
                call_count=tenant_total_calls.get(tid, int(q.call_count) if q is not None else 0),
                fallback_count=tenant_total_fallbacks.get(tid, int(q.fallback_count) if q is not None else 0),
                tenant_key_tokens=tenant_key_tokens.get(tid, 0),
            )
        )

    return PlatformAiUsageResponse(
        month=month_str,
        total_used_tokens=total_used_tokens,
        total_reserved_tokens=total_reserved_tokens,
        total_cost_cny=total_cost,
        total_calls=total_calls,
        total_fallbacks=total_fallbacks,
        tenants=tenant_items,
        by_provider=[
            AiProviderUsageItem(
                provider_code=code,
                total_tokens=acc.total_tokens,
                cost_cny=acc.cost_cny,
                call_count=acc.call_count,
                fallback_count=acc.fallback_count,
                failed_count=acc.failed_count,
            )
            for code, acc in sorted(by_provider_map.items(), key=lambda item: item[0].value)
        ],
        by_model=[
            AiModelUsageItem(
                provider_code=code,
                model_name=mname,
                total_tokens=acc.total_tokens,
                cost_cny=acc.cost_cny,
                call_count=acc.call_count,
                fallback_count=acc.fallback_count,
                failed_count=acc.failed_count,
            )
            for (code, mname), acc in sorted(by_model_map.items(), key=lambda item: (item[0][0].value, item[0][1]))
        ],
        by_scene=[
            AiSceneUsageItem(
                scene=sc,
                total_tokens=acc.total_tokens,
                cost_cny=acc.cost_cny,
                call_count=acc.call_count,
                fallback_count=acc.fallback_count,
                failed_count=acc.failed_count,
            )
            for sc, acc in sorted(by_scene_map.items(), key=lambda item: item[0].value)
        ],
    )


# ---------------------------------------------------------------------------
# 租户 AI 管理（7 个接口）
# ---------------------------------------------------------------------------


async def get_tenant_ai_settings(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    app_env: AppEnv,
) -> TenantAiSettingsResponse:
    """获取本租户 AI 管理全量视图：可选模型、自有密钥状态、各场景生效路由、逐模型四档授权与预算配置。"""
    visible_codes = [
        code for code, spec in APPROVED_PROVIDERS.items() if not spec.dev_only or app_env is AppEnv.DEVELOPMENT
    ]
    enabled_providers = {
        row.provider_code: row
        for row in (
            await platform_session.execute(
                select(AiProvider).where(AiProvider.provider_code.in_(visible_codes), AiProvider.enabled.is_(True))
            )
        )
        .scalars()
        .all()
    }
    enabled_models = (
        list(
            (
                await platform_session.execute(
                    select(AiModel)
                    .where(
                        AiModel.provider_code.in_(list(enabled_providers.keys())),
                        AiModel.enabled.is_(True),
                    )
                    .order_by(AiModel.provider_code.asc(), AiModel.model_name.asc())
                )
            )
            .scalars()
            .all()
        )
        if enabled_providers
        else []
    )

    available_models = [
        TenantAvailableAiModelItem(
            model_id=m.id,
            provider_code=m.provider_code,
            provider_name=APPROVED_PROVIDERS[m.provider_code].name,
            model_name=m.model_name,
            display_name=m.display_name,
            input_price_per_million=m.input_price_per_million,
            output_price_per_million=m.output_price_per_million,
            allows_tenant_key=(not APPROVED_PROVIDERS[m.provider_code].dev_only),
        )
        for m in enabled_models
    ]

    # 租户自有密钥只列正式核准供应商（不含 dev_local）
    tenant_key_rows = {
        row.provider_code: row for row in (await tenant_session.execute(select(AiTenantKey))).scalars().all()
    }
    keys = [
        TenantAiKeyItem(
            provider_code=code,
            provider_name=spec.name,
            configured=(code in tenant_key_rows),
            last4=tenant_key_rows[code].key_last4 if code in tenant_key_rows else None,
            version=tenant_key_rows[code].version if code in tenant_key_rows else 0,
            updated_at=tenant_key_rows[code].updated_at if code in tenant_key_rows else None,
        )
        for code, spec in APPROVED_PROVIDERS.items()
        if not spec.dev_only
    ]

    platform_routes = {
        r.scene: r for r in (await platform_session.execute(select(AiPlatformSceneRoute))).scalars().all()
    }
    tenant_routes = {r.scene: r for r in (await tenant_session.execute(select(AiTenantSceneRoute))).scalars().all()}
    referenced_model_ids: set[UUID] = set()
    for r in (*platform_routes.values(), *tenant_routes.values()):
        referenced_model_ids.add(r.primary_model_id)
        if r.backup_model_id is not None:
            referenced_model_ids.add(r.backup_model_id)
    models_by_id = (
        {
            m.id: m
            for m in (await platform_session.execute(select(AiModel).where(AiModel.id.in_(referenced_model_ids))))
            .scalars()
            .all()
        }
        if referenced_model_ids
        else {}
    )

    scene_routes: list[TenantAiSceneRouteItem] = []
    for scene in AiScene:
        tr = tenant_routes.get(scene)
        if tr is not None:
            primary = models_by_id.get(tr.primary_model_id)
            backup = models_by_id.get(tr.backup_model_id) if tr.backup_model_id is not None else None
            scene_routes.append(
                TenantAiSceneRouteItem(
                    scene=scene,
                    source="tenant",
                    configured=True,
                    key_source=tr.key_source,
                    primary_model_id=tr.primary_model_id,
                    primary_model_name=primary.display_name if primary is not None else None,
                    primary_provider_code=primary.provider_code if primary is not None else None,
                    backup_model_id=tr.backup_model_id,
                    backup_model_name=backup.display_name if backup is not None else None,
                    backup_provider_code=backup.provider_code if backup is not None else None,
                    prompt_version=tr.prompt_version,
                    version=tr.version,
                    updated_at=tr.updated_at,
                )
            )
            continue

        pr = platform_routes.get(scene)
        if pr is not None:
            primary = models_by_id.get(pr.primary_model_id)
            backup = models_by_id.get(pr.backup_model_id) if pr.backup_model_id is not None else None
            scene_routes.append(
                TenantAiSceneRouteItem(
                    scene=scene,
                    source="platform",
                    configured=True,
                    key_source=AiKeySource.PLATFORM,
                    primary_model_id=pr.primary_model_id,
                    primary_model_name=primary.display_name if primary is not None else None,
                    primary_provider_code=primary.provider_code if primary is not None else None,
                    backup_model_id=pr.backup_model_id,
                    backup_model_name=backup.display_name if backup is not None else None,
                    backup_provider_code=backup.provider_code if backup is not None else None,
                    prompt_version=pr.prompt_version,
                    version=0,
                    updated_at=None,
                )
            )
            continue

        scene_routes.append(
            TenantAiSceneRouteItem(
                scene=scene,
                source="platform",
                configured=False,
                key_source=AiKeySource.PLATFORM,
                prompt_version=get_default_prompt_version(scene),
                version=0,
            )
        )

    config_version, allowed_levels_ordered, raw_grants, grants_corrupted = await _load_tenant_tier_grants_for_admin(
        tenant_id,
        platform_session=platform_session,
        tenant_session=tenant_session,
    )
    budget_snap = await get_tenant_budget_setting(tenant_session)

    return TenantAiSettingsResponse(
        available_models=available_models,
        keys=keys,
        scene_routes=scene_routes,
        prompt_versions=_build_prompt_version_items(),
        allowed_model_access_levels=allowed_levels_ordered,
        model_tier_grants={str(mid): lvl for mid, lvl in raw_grants.items()},
        model_tier_grants_corrupted=grants_corrupted,
        config_version=config_version,
        budget_settings=TenantAiBudgetSettingsItem(
            user_monthly_budget_cny=budget_snap.user_monthly_budget_cny,
            budget_warn_percent=budget_snap.budget_warn_percent,
            version=budget_snap.version,
            updated_at=budget_snap.updated_at,
        ),
    )


async def update_tenant_ai_budget_settings(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    payload: UpdateTenantAiBudgetSettingsRequest,
    now: datetime | None = None,
) -> TenantAiBudgetSettingsItem:
    """更新本租户单用户月度 CNY 预算硬顶与预警百分比（BL-032D / Q54）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    guard = await enter_tenant_write_guard(
        ctx,
        platform_session,
        tenant_session,
        required_permission=AI_SETTING_EDIT,
        clock=lambda: effective_now,
    )
    fresh_ctx = guard.ctx
    snap = await upsert_tenant_budget_setting(
        tenant_session,
        user_monthly_budget_cny=payload.user_monthly_budget_cny,
        budget_warn_percent=payload.budget_warn_percent,
        expected_version=payload.expected_version,
        updated_by_employee_id=fresh_ctx.employee_id,
        now=effective_now,
    )
    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.AI_BUDGET_SETTING_UPDATED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=fresh_ctx.account_id,
        actor_employee_id=fresh_ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="ai_tenant_budget_setting",
        target_id=str(fresh_ctx.tenant_id),
        detail={
            "user_monthly_budget_cny": (
                str(snap.user_monthly_budget_cny) if snap.user_monthly_budget_cny is not None else None
            ),
            "budget_warn_percent": snap.budget_warn_percent,
            "version": snap.version,
        },
    )
    return TenantAiBudgetSettingsItem(
        user_monthly_budget_cny=snap.user_monthly_budget_cny,
        budget_warn_percent=snap.budget_warn_percent,
        version=snap.version,
        updated_at=snap.updated_at,
    )


async def update_tenant_ai_model_tier_grants(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    payload: UpdateTenantAiModelTierGrantsRequest,
    app_env: AppEnv,
    now: datetime | None = None,
) -> TenantAiModelTierGrantsResponse:
    """可视化更新租户逐模型四档数据访问授权并同步重载配置快照（BL-039 / Q16）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    guard = await enter_tenant_write_guard(
        ctx,
        platform_session,
        tenant_session,
        required_permission=AI_SETTING_EDIT,
        clock=lambda: effective_now,
    )
    fresh_ctx = guard.ctx
    _cfg_ver, allowed_levels_ordered, _cur_grants, _cur_corrupted = await _load_tenant_tier_grants_for_admin(
        fresh_ctx.tenant_id,
        platform_session=platform_session,
        tenant_session=tenant_session,
    )
    allowed_levels_set = set(allowed_levels_ordered)

    normalized_grants: dict[str, str] = {}
    parsed_model_ids: list[UUID] = []
    for raw_key, level in payload.grants.items():
        if raw_key == "*":
            raise _field_error(
                ["body", "grants", raw_key],
                "model_tier_wildcard_forbidden",
                "租户必须按具体模型逐项授权，禁止使用通配符 *",
            )
        try:
            model_uuid = UUID(raw_key)
        except ValueError:
            raise _field_error(
                ["body", "grants", raw_key],
                "invalid_model_id",
                f"无效的模型编号：{raw_key}",
            ) from None
        if level not in allowed_levels_set:
            raise _field_error(
                ["body", "grants", raw_key],
                "model_access_level_not_allowed",
                f"档位 {level.value} 超出当前租户允许的模型数据访问范围",
            )
        parsed_model_ids.append(model_uuid)
        normalized_grants[str(model_uuid)] = level.value

    if parsed_model_ids:
        visible_codes = [
            code for code, spec in APPROVED_PROVIDERS.items() if (not spec.dev_only) or (app_env is AppEnv.DEVELOPMENT)
        ]
        found_rows = (
            (
                await platform_session.execute(
                    select(AiModel.id).where(
                        AiModel.id.in_(parsed_model_ids),
                        AiModel.provider_code.in_(visible_codes),
                        AiModel.enabled.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        found_set = set(found_rows)
        missing_ids = [str(mid) for mid in parsed_model_ids if mid not in found_set]
        if missing_ids:
            raise _field_error(
                ["body", "grants", missing_ids[0]],
                "ai_model_not_found",
                "包含不存在或已停用的模型编号，请刷新模型列表后重试",
            )

    canonical_json = json.dumps(
        {k: normalized_grants[k] for k in sorted(normalized_grants)},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    store = get_active_config_store()
    save_res = await store.save_tenant_configs(
        platform_session,
        tenant_session,
        tenant_id=fresh_ctx.tenant_id,
        actor_account_id=fresh_ctx.require_human_account_id("服务账号不允许修改模型数据访问授权"),
        actor_employee_id=fresh_ctx.employee_id,
        expected_version=payload.expected_config_version,
        changes=[
            ConfigChangeInput(
                key=ANALYSIS_MODEL_TIER_GRANTS_KEY,
                action=ConfigChangeAction.SET,
                value=canonical_json,
            )
        ],
        now=effective_now,
    )
    saved_grants, corrupted = inspect_tenant_model_tier_grants(fresh_ctx.tenant_id)
    return TenantAiModelTierGrantsResponse(
        config_version=save_res.version,
        allowed_model_access_levels=allowed_levels_ordered,
        grants={str(mid): lvl for mid, lvl in saved_grants.items()},
        corrupted=corrupted,
    )


async def update_tenant_ai_key(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    raw_provider_code: str,
    payload: UpdateTenantAiKeyRequest,
    app_env: AppEnv,
    secret_box: SecretBox,
    now: datetime | None = None,
) -> TenantAiKeyItem:
    """配置或更新本租户自有供应商密钥（加密存储，AAD 绑定租户编号，禁止 dev_local）。"""
    code = _parse_provider_code(raw_provider_code, app_env=app_env, allow_dev_local=False)
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    raw_secret = _validate_api_key_value(payload.api_key.get_secret_value(), loc=["body", "api_key"])

    guard = await enter_tenant_write_guard(
        ctx,
        platform_session,
        tenant_session,
        required_permission=AI_SETTING_EDIT,
        clock=lambda: effective_now,
    )
    fresh_ctx = guard.ctx

    existing = await tenant_session.get(AiTenantKey, code)
    current_version = existing.version if existing is not None else 0
    if payload.expected_version != current_version:
        raise _version_conflict(current_version)

    aad = build_provider_key_aad(code, tenant_id=fresh_ctx.tenant_id)
    ciphertext = secret_box.encrypt(raw_secret, aad=aad)
    last4 = raw_secret[-4:]

    if existing is None:
        row = AiTenantKey(
            provider_code=code,
            api_key_ciphertext=ciphertext,
            key_last4=last4,
            version=1,
            updated_by_employee_id=fresh_ctx.employee_id,
            updated_at=effective_now,
        )
        tenant_session.add(row)
    else:
        row = existing
        row.api_key_ciphertext = ciphertext
        row.key_last4 = last4
        row.version += 1
        row.updated_by_employee_id = fresh_ctx.employee_id
        row.updated_at = effective_now

    await tenant_session.flush()
    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.AI_KEY_UPDATED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=fresh_ctx.account_id,
        actor_employee_id=fresh_ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="ai_tenant_key",
        target_id=None,
        detail={
            "provider_code": code.value,
            "key_last4": row.key_last4,
            "version": row.version,
        },
    )

    return TenantAiKeyItem(
        provider_code=code,
        provider_name=APPROVED_PROVIDERS[code].name,
        configured=True,
        last4=row.key_last4,
        version=row.version,
        updated_at=row.updated_at,
    )


async def delete_tenant_ai_key(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    raw_provider_code: str,
    app_env: AppEnv,
    clock: UtcClock = utc_now,
) -> None:
    """删除本租户自有供应商密钥（被使用租户密钥的场景路由引用时拒绝）。"""
    code = _parse_provider_code(raw_provider_code, app_env=app_env, allow_dev_local=False)
    guard = await enter_tenant_write_guard(
        ctx,
        platform_session,
        tenant_session,
        required_permission=AI_SETTING_EDIT,
        clock=clock,
    )
    fresh_ctx = guard.ctx
    existing = await tenant_session.get(AiTenantKey, code)
    if existing is None:
        raise AppError(ErrorCode.NOT_FOUND, "本租户尚未配置该供应商的自有密钥")

    tenant_key_routes = list(
        (
            await tenant_session.execute(
                select(AiTenantSceneRoute).where(AiTenantSceneRoute.key_source == AiKeySource.TENANT)
            )
        )
        .scalars()
        .all()
    )
    if tenant_key_routes:
        model_ids: set[UUID] = set()
        for r in tenant_key_routes:
            model_ids.add(r.primary_model_id)
            if r.backup_model_id is not None:
                model_ids.add(r.backup_model_id)
        in_use_model = (
            await platform_session.execute(
                select(AiModel.id).where(AiModel.id.in_(model_ids), AiModel.provider_code == code)
            )
        ).first()
        if in_use_model is not None:
            raise _field_error(
                ["path", "provider_code"],
                "ai_tenant_key_in_use",
                "该自有密钥正被租户场景路由使用，请先修改或重置相关场景路由后再删除",
            )

    await tenant_session.execute(delete(AiTenantKey).where(AiTenantKey.provider_code == code))
    await tenant_session.flush()
    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.AI_KEY_CLEARED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=fresh_ctx.account_id,
        actor_employee_id=fresh_ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="ai_tenant_key",
        target_id=None,
        detail={
            "provider_code": code.value,
        },
    )


async def update_tenant_ai_scene_route(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    scene: AiScene,
    payload: UpdateTenantAiSceneRouteRequest,
    app_env: AppEnv,
    now: datetime | None = None,
) -> TenantAiSceneRouteItem:
    """保存租户场景覆盖路由（校验模型启停、提示词版本与租户自有密钥齐全）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    pv = _route_prompt(scene, payload.prompt_version)

    if payload.backup_model_id is not None and payload.backup_model_id == payload.primary_model_id:
        raise _field_error(["body", "backup_model_id"], "ai_route_same_model", "备用模型不能与主用模型相同")

    guard = await enter_tenant_write_guard(
        ctx,
        platform_session,
        tenant_session,
        required_permission=AI_SETTING_EDIT,
        clock=lambda: effective_now,
    )
    fresh_ctx = guard.ctx

    require_non_dev = payload.key_source is AiKeySource.TENANT
    primary = await _validate_route_model_choice(
        platform_session,
        model_id=payload.primary_model_id,
        field_name="primary_model_id",
        app_env=app_env,
        require_non_dev=require_non_dev,
    )
    backup: AiModel | None = None
    if payload.backup_model_id is not None:
        backup = await _validate_route_model_choice(
            platform_session,
            model_id=payload.backup_model_id,
            field_name="backup_model_id",
            app_env=app_env,
            require_non_dev=require_non_dev,
        )

    if payload.key_source is AiKeySource.TENANT:
        needed_providers = {primary.provider_code}
        if backup is not None:
            needed_providers.add(backup.provider_code)
        configured_codes = {
            row.provider_code
            for row in (
                await tenant_session.execute(select(AiTenantKey).where(AiTenantKey.provider_code.in_(needed_providers)))
            )
            .scalars()
            .all()
        }
        missing = needed_providers - configured_codes
        if missing:
            missing_names = "、".join(APPROVED_PROVIDERS[c].name for c in sorted(missing, key=lambda x: x.value))
            raise _field_error(
                ["body", "key_source"],
                "ai_tenant_key_missing",
                f"本租户尚未配置以下供应商的自有密钥：{missing_names}",
            )

    existing = await tenant_session.get(AiTenantSceneRoute, scene)
    current_version = existing.version if existing is not None else 0
    if payload.expected_version != current_version:
        raise _version_conflict(current_version)

    if existing is None:
        row = AiTenantSceneRoute(
            scene=scene,
            key_source=payload.key_source,
            primary_model_id=primary.id,
            backup_model_id=backup.id if backup is not None else None,
            prompt_version=pv.version,
            version=1,
            updated_by_employee_id=fresh_ctx.employee_id,
            updated_at=effective_now,
        )
        tenant_session.add(row)
    else:
        row = existing
        row.key_source = payload.key_source
        row.primary_model_id = primary.id
        row.backup_model_id = backup.id if backup is not None else None
        row.prompt_version = pv.version
        row.version += 1
        row.updated_by_employee_id = fresh_ctx.employee_id
        row.updated_at = effective_now

    await tenant_session.flush()
    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.AI_SCENE_ROUTE_UPDATED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=fresh_ctx.account_id,
        actor_employee_id=fresh_ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="ai_tenant_scene_route",
        target_id=None,
        detail={
            "scene": scene.value,
            "key_source": row.key_source.value,
            "primary_model_id": str(primary.id),
            "backup_model_id": str(backup.id) if backup is not None else None,
            "prompt_version": pv.version,
            "version": row.version,
        },
    )

    return TenantAiSceneRouteItem(
        scene=scene,
        source="tenant",
        configured=True,
        key_source=row.key_source,
        primary_model_id=primary.id,
        primary_model_name=primary.display_name,
        primary_provider_code=primary.provider_code,
        backup_model_id=backup.id if backup is not None else None,
        backup_model_name=backup.display_name if backup is not None else None,
        backup_provider_code=backup.provider_code if backup is not None else None,
        prompt_version=row.prompt_version,
        version=row.version,
        updated_at=row.updated_at,
    )


async def reset_tenant_ai_scene_route(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    scene: AiScene,
    clock: UtcClock = utc_now,
) -> None:
    """删除本租户指定场景的覆盖路由，恢复跟随平台默认。"""
    guard = await enter_tenant_write_guard(
        ctx,
        platform_session,
        tenant_session,
        required_permission=AI_SETTING_EDIT,
        clock=clock,
    )
    fresh_ctx = guard.ctx
    await tenant_session.execute(delete(AiTenantSceneRoute).where(AiTenantSceneRoute.scene == scene))
    await tenant_session.flush()
    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.AI_SCENE_ROUTE_RESET,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=fresh_ctx.account_id,
        actor_employee_id=fresh_ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="ai_tenant_scene_route",
        target_id=None,
        detail={"scene": scene.value},
    )


async def run_tenant_ai_key_test(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    raw_provider_code: str,
    payload: TestAiConnectionRequest,
    app_env: AppEnv,
    secret_box: SecretBox,
    now: datetime | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    probe_fn: ConnectionProbeFn | None = None,
) -> TestAiConnectionResponse:
    """租户侧安全测试连接：使用本租户自有密钥访问核准固定地址，受每账号每分钟 5 次与套餐 RPM 双重限流。"""
    actor_account_id = ctx.require_human_account_id("服务账号不支持测试租户 AI 供应商连接")
    code = _parse_provider_code(raw_provider_code, app_env=app_env, allow_dev_local=False)
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)

    # 1) 套餐级单用户每分钟 AI 请求限流
    rpm_limit = await platform_session.scalar(
        select(Plan.ai_requests_per_user_per_minute)
        .join(Tenant, Tenant.plan_id == Plan.id)
        .where(Tenant.id == ctx.tenant_id)
    )
    if rpm_limit is not None:
        await check_and_record_user_rate_limit(
            platform_session,
            tenant_id=ctx.tenant_id,
            account_id=actor_account_id,
            limit_per_minute=int(rpm_limit),
            now=effective_now,
        )

    # 2) 测试连接专用每账号每分钟 5 次限流
    lock_key = _advisory_lock_key("ai_conn_test_tenant", ctx.tenant_id, actor_account_id)
    await tenant_session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    recent_count, oldest_at = await audit_service.count_recent_tenant_audit_actions(
        tenant_session,
        actor_account_id=actor_account_id,
        action=TenantAuditAction.AI_CONNECTION_TESTED,
        since=effective_now - timedelta(seconds=RATE_WINDOW_SECONDS),
    )
    if recent_count >= CONNECTION_TEST_RATE_LIMIT_PER_MINUTE:
        retry_seconds = (
            max(
                1,
                min(
                    RATE_WINDOW_SECONDS,
                    math.ceil((oldest_at + timedelta(seconds=RATE_WINDOW_SECONDS) - effective_now).total_seconds()),
                ),
            )
            if oldest_at is not None
            else RATE_WINDOW_SECONDS
        )
        raise AppError(
            ErrorCode.RATE_LIMITED,
            f"测试连接请求过于频繁，请 {retry_seconds} 秒后重试",
            detail={"retry_after_seconds": retry_seconds},
        )

    t_key = await tenant_session.get(AiTenantKey, code)
    if t_key is None:
        raise _field_error(
            ["path", "provider_code"],
            "ai_tenant_key_missing",
            f"本租户尚未配置 {APPROVED_PROVIDERS[code].name} 的自有密钥",
        )

    model = await platform_session.get(AiModel, payload.model_id)
    if model is None or model.provider_code is not code:
        raise AppError(ErrorCode.NOT_FOUND, "指定供应商下不存在该模型")

    base_url = resolve_provider_base_url(code, dev_base_url=None, app_env=app_env)
    try:
        api_key = secret_box.decrypt(
            t_key.api_key_ciphertext,
            aad=build_provider_key_aad(code, tenant_id=ctx.tenant_id),
        )
    except SecretBoxDecryptError:
        result = ConnectionTestResult(ok=False, result_kind="auth_failed", latency_ms=0)
    else:
        if probe_fn is not None:
            raw_res = probe_fn(
                provider_code=code,
                model_name=model.model_name,
                base_url=base_url,
                api_key=api_key,
            )
            result = (
                await raw_res if hasattr(raw_res, "__await__") else raw_res  # type: ignore[assignment]
            )
        else:
            result = await probe_provider_connection(
                provider_code=code,
                model_name=model.model_name,
                base_url=base_url,
                api_key=api_key,
                inner_transport=http_transport,
            )

    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.AI_CONNECTION_TESTED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="ai_tenant_key",
        target_id=None,
        detail={
            "provider_code": code.value,
            "model_id": str(model.id),
            "model_name": model.model_name,
            "result_kind": result.result_kind,
            "latency_ms": result.latency_ms,
        },
    )
    return TestAiConnectionResponse(
        ok=result.ok,
        result_kind=result.result_kind,
        latency_ms=result.latency_ms,
    )


async def get_tenant_ai_usage(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    tenant_session: AsyncSession | None = None,
    employee_id: UUID | None = None,
    raw_month: str | None = None,
    now: datetime | None = None,
) -> TenantAiUsageResponse:
    """按月汇总当前租户的平台额度与自有密钥用量（严格按 tenant_id 隔离）。"""
    month_start = parse_usage_month(raw_month, now=now)
    month_str = f"{month_start.year:04d}-{month_start.month:02d}"
    start_day, end_day = _month_date_bounds(month_start)

    quota_limit = int(
        (
            await platform_session.scalar(
                select(Plan.ai_monthly_token_quota)
                .join(Tenant, Tenant.plan_id == Plan.id)
                .where(Tenant.id == tenant_id)
            )
        )
        or 0
    )

    quota_row = (
        await platform_session.execute(
            select(AiQuotaMonth).where(AiQuotaMonth.tenant_id == tenant_id, AiQuotaMonth.month == month_start)
        )
    ).scalar_one_or_none()
    used_tokens = int(quota_row.used_tokens) if quota_row is not None else 0
    reserved_tokens = int(quota_row.reserved_tokens) if quota_row is not None else 0
    used_cost = Decimal(quota_row.used_cost_cny) if quota_row is not None else Decimal("0")
    remaining_tokens = max(0, quota_limit - used_tokens - reserved_tokens)

    daily_rows = list(
        (
            await platform_session.execute(
                select(AiUsageDaily).where(
                    AiUsageDaily.tenant_id == tenant_id,
                    AiUsageDaily.usage_date >= start_day,
                    AiUsageDaily.usage_date <= end_day,
                )
            )
        )
        .scalars()
        .all()
    )

    buckets: dict[AiKeySource, _UsageAcc] = {
        AiKeySource.PLATFORM: _UsageAcc(),
        AiKeySource.TENANT: _UsageAcc(),
    }
    by_scene_map: dict[AiScene, _UsageAcc] = {}
    by_model_map: dict[tuple[AiProviderCode, str], _UsageAcc] = {}
    by_day_map: dict[tuple[date, AiKeySource], _UsageAcc] = {}

    for d in daily_rows:
        buckets[d.key_source].add(d)
        by_scene_map.setdefault(d.scene, _UsageAcc()).add(d)
        by_model_map.setdefault((d.provider_code, d.model_name), _UsageAcc()).add(d)
        by_day_map.setdefault((d.usage_date, d.key_source), _UsageAcc()).add(d)

    def _to_summary_bucket(acc: _UsageAcc) -> AiUsageSummaryBucket:
        return AiUsageSummaryBucket(
            input_tokens=acc.input_tokens,
            output_tokens=acc.output_tokens,
            total_tokens=acc.total_tokens,
            cost_cny=acc.cost_cny,
            call_count=acc.call_count,
            fallback_count=acc.fallback_count,
            failed_count=acc.failed_count,
        )

    user_monthly_budget_cny: Decimal | None = None
    user_monthly_used_cost_cny = Decimal("0")
    budget_warn_percent = 80
    if tenant_session is not None:
        budget_snap = await get_tenant_budget_setting(tenant_session)
        user_monthly_budget_cny = budget_snap.user_monthly_budget_cny
        budget_warn_percent = budget_snap.budget_warn_percent
        if employee_id is not None:
            usage_map = await read_month_budget_usage_map(
                tenant_session,
                scope_type="user",
                scope_ids=(employee_id,),
                month_start=month_start,
            )
            user_monthly_used_cost_cny = usage_map.get(employee_id, Decimal("0"))

    return TenantAiUsageResponse(
        month=month_str,
        quota_tokens=quota_limit,
        used_tokens=used_tokens,
        reserved_tokens=reserved_tokens,
        remaining_tokens=remaining_tokens,
        used_cost_cny=used_cost,
        platform_key=_to_summary_bucket(buckets[AiKeySource.PLATFORM]),
        tenant_key=_to_summary_bucket(buckets[AiKeySource.TENANT]),
        by_scene=[
            AiSceneUsageItem(
                scene=sc,
                total_tokens=acc.total_tokens,
                cost_cny=acc.cost_cny,
                call_count=acc.call_count,
                fallback_count=acc.fallback_count,
                failed_count=acc.failed_count,
            )
            for sc, acc in sorted(by_scene_map.items(), key=lambda item: item[0].value)
        ],
        by_model=[
            AiModelUsageItem(
                provider_code=code,
                model_name=mname,
                total_tokens=acc.total_tokens,
                cost_cny=acc.cost_cny,
                call_count=acc.call_count,
                fallback_count=acc.fallback_count,
                failed_count=acc.failed_count,
            )
            for (code, mname), acc in sorted(by_model_map.items(), key=lambda item: (item[0][0].value, item[0][1]))
        ],
        by_day=[
            AiDailyUsageItem(
                day=day_val,
                key_source=ks,
                total_tokens=acc.total_tokens,
                cost_cny=acc.cost_cny,
                call_count=acc.call_count,
                fallback_count=acc.fallback_count,
                failed_count=acc.failed_count,
            )
            for (day_val, ks), acc in sorted(by_day_map.items(), key=lambda item: (item[0][0], item[0][1].value))
        ],
        user_monthly_budget_cny=user_monthly_budget_cny,
        user_monthly_used_cost_cny=user_monthly_used_cost_cny,
        budget_warn_percent=budget_warn_percent,
    )


# ---------------------------------------------------------------------------
# 开发种子 seed-ai（仅 APP_ENV=development 幂等写入 dev_local 与各场景默认路由）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SeedDevAiResult:
    """开发测试用模型种子录入结果（严禁包含密钥、地址、模型名或末四位）。"""

    configured: bool
    routes_updated: int


async def seed_dev_local_ai(
    platform_session: AsyncSession,
    *,
    base_url: str,
    api_key: str,
    model_name: str,
    actor_account_id: UUID,
    app_env: AppEnv,
    secret_box: SecretBox,
    now: datetime | None = None,
) -> SeedDevAiResult:
    """仅限开发环境：幂等录入 dev_local 供应商与模型，并把各场景平台默认主用路由指向 dev_local。"""
    if app_env is not AppEnv.DEVELOPMENT:
        raise _field_error(["env"], "ai_dev_provider_forbidden", "非开发环境禁止执行开发测试用模型种子录入")
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)

    normalized_url = validate_dev_base_url(base_url, field_loc=("env", "DEV_AI_BASE_URL"))
    clean_key = _validate_api_key_value(api_key, loc=["env", "DEV_AI_API_KEY"])
    clean_model = model_name.strip()
    if not _MODEL_NAME_RE.fullmatch(clean_model):
        raise _field_error(["env", "DEV_AI_MODEL"], "ai_model_name_invalid", "开发测试用模型名格式无效")

    aad = build_provider_key_aad(AiProviderCode.DEV_LOCAL, tenant_id=None)
    ciphertext = secret_box.encrypt(clean_key, aad=aad)
    last4 = clean_key[-4:]

    provider_row = await platform_session.get(AiProvider, AiProviderCode.DEV_LOCAL)
    if provider_row is None:
        provider_row = AiProvider(
            provider_code=AiProviderCode.DEV_LOCAL,
            enabled=True,
            api_key_ciphertext=ciphertext,
            key_last4=last4,
            dev_base_url=normalized_url,
            version=1,
            updated_by_account_id=actor_account_id,
            updated_at=effective_now,
        )
        platform_session.add(provider_row)
    else:
        provider_row.enabled = True
        provider_row.api_key_ciphertext = ciphertext
        provider_row.key_last4 = last4
        provider_row.dev_base_url = normalized_url
        provider_row.version += 1
        provider_row.updated_by_account_id = actor_account_id
        provider_row.updated_at = effective_now

    model_row = (
        await platform_session.execute(
            select(AiModel).where(
                AiModel.provider_code == AiProviderCode.DEV_LOCAL,
                AiModel.model_name == clean_model,
            )
        )
    ).scalar_one_or_none()
    if model_row is None:
        model_row = AiModel(
            provider_code=AiProviderCode.DEV_LOCAL,
            model_name=clean_model,
            display_name="开发测试用模型",
            input_price_per_million=Decimal("0"),
            output_price_per_million=Decimal("0"),
            enabled=True,
            version=1,
            created_by_account_id=actor_account_id,
            updated_by_account_id=actor_account_id,
            created_at=effective_now,
            updated_at=effective_now,
        )
        platform_session.add(model_row)
    else:
        model_row.enabled = True
        model_row.version += 1
        model_row.updated_by_account_id = actor_account_id
        model_row.updated_at = effective_now
    await platform_session.flush()

    # 查找已启用的正式核准供应商模型作为备用（若无则备用为空）
    backup_model_id = (
        await platform_session.execute(
            select(AiModel.id)
            .join(AiProvider, AiProvider.provider_code == AiModel.provider_code)
            .where(
                AiModel.provider_code != AiProviderCode.DEV_LOCAL,
                AiModel.enabled.is_(True),
                AiProvider.enabled.is_(True),
            )
            .order_by(AiModel.created_at.asc())
            .limit(1)
        )
    ).scalar_one_or_none()

    routes_updated = 0
    for scene in AiScene:
        route_row = await platform_session.get(AiPlatformSceneRoute, scene)
        default_pv = get_default_prompt_version(scene)
        if route_row is None:
            platform_session.add(
                AiPlatformSceneRoute(
                    scene=scene,
                    primary_model_id=model_row.id,
                    backup_model_id=backup_model_id,
                    prompt_version=default_pv,
                    version=1,
                    updated_by_account_id=actor_account_id,
                    updated_at=effective_now,
                )
            )
        else:
            route_row.primary_model_id = model_row.id
            if backup_model_id is not None and backup_model_id != model_row.id:
                route_row.backup_model_id = backup_model_id
            elif route_row.backup_model_id == model_row.id:
                route_row.backup_model_id = None
            route_row.version += 1
            route_row.updated_by_account_id = actor_account_id
            route_row.updated_at = effective_now
        routes_updated += 1

    await platform_session.flush()
    return SeedDevAiResult(configured=True, routes_updated=routes_updated)


__all__ = [
    "SeedDevAiResult",
    "create_platform_ai_model",
    "delete_tenant_ai_key",
    "get_platform_ai_usage",
    "get_tenant_ai_settings",
    "get_tenant_ai_usage",
    "list_platform_ai_prompt_versions",
    "list_platform_ai_providers",
    "list_platform_ai_scene_routes",
    "reset_tenant_ai_scene_route",
    "run_platform_ai_provider_test",
    "run_tenant_ai_key_test",
    "seed_dev_local_ai",
    "update_platform_ai_model",
    "update_platform_ai_provider",
    "update_platform_ai_scene_route",
    "update_tenant_ai_budget_settings",
    "update_tenant_ai_key",
    "update_tenant_ai_model_tier_grants",
    "update_tenant_ai_scene_route",
]
