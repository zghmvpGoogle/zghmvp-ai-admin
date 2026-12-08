"""系统参数业务服务：平台级与租户级系统参数读取/保存，以及页面水印生效值解析。

不注册为 AI 工具：系统参数与水印配置签定为全部禁止 AI 写入与调用。
"""

import json
import re
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext
from app.auth.guard import (
    AuthenticatedSession,
    UtcClock,
    enter_tenant_write_guard,
    lock_and_verify_platform_actor,
    read_clock,
    utc_now,
)
from app.auth.permissions import PLATFORM_SETTING_UPDATE, SETTING_CONFIG_UPDATE
from app.core.config_registry import (
    ANNOUNCEMENT_MAX_MIN_READ_SECONDS_KEY,
    DEFAULT_ANNOUNCEMENT_MAX_MIN_READ_SECONDS,
    WATERMARK_ENABLED_KEY,
    WATERMARK_TEMPLATE_KEY,
    ConfigValueType,
    list_config_categories,
    list_config_declarations,
)
from app.core.config_store import (
    ConfigChangeAction,
    ConfigChangeInput,
    PlatformConfigSnapshot,
    TenantConfigSnapshot,
    compute_allowed_range,
    compute_effective_value,
    get_active_config_store,
    get_config_value,
    get_tenant_config_value,
    is_locked_for_tenant,
)
from app.db.platform.accounts import PlatformAccount
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditOutcome,
    record_platform_audit,
)
from app.db.platform.auth_sessions import SessionType
from app.db.tenant.employees import Employee
from app.modules.settings.schemas import (
    AllowedIntRange,
    PlatformSettingItem,
    PlatformSettingsResponse,
    SecretSettingState,
    SessionDisplayInfo,
    SettingsCategoryItem,
    TenantSettingItem,
    TenantSettingsResponse,
    UpdatePlatformSettingsRequest,
    UpdateTenantSettingsRequest,
    WatermarkDisplayInfo,
)

_WHITESPACE_COLLAPSE_RE = re.compile(r"\s+")


def _build_platform_settings_response(
    snapshot: PlatformConfigSnapshot,
    account_names: dict[UUID, str],
) -> tuple[PlatformSettingsResponse, list[str]]:
    categories = [
        SettingsCategoryItem(key=cat.key, title=cat.title, order=cat.order)
        for cat in sorted(list_config_categories(), key=lambda c: c.order)
    ]
    items: list[PlatformSettingItem] = []
    configured_secret_keys: list[str] = []

    for decl in list_config_declarations():
        if decl.value_type is ConfigValueType.SECRET:
            sec = snapshot.secret_entries.get(decl.name)
            if sec is not None:
                configured_secret_keys.append(decl.name)
                items.append(
                    PlatformSettingItem(
                        key=decl.name,
                        title=decl.title,
                        description=decl.description,
                        category=decl.category,
                        value_type=decl.value_type,
                        unit=decl.unit,
                        minimum=decl.minimum,
                        maximum=decl.maximum,
                        pattern_hint=decl.pattern_hint,
                        effect=decl.effect,
                        allow_tenant_override=decl.allow_tenant_override,
                        stricter_direction=decl.stricter_direction,
                        default_value=None,
                        value=None,
                        secret=SecretSettingState(configured=True, last4=sec.last4),
                        is_default=False,
                        updated_at=sec.updated_at,
                        updated_by=(
                            account_names.get(sec.updated_by_account_id)
                            if sec.updated_by_account_id is not None
                            else None
                        ),
                    )
                )
            else:
                items.append(
                    PlatformSettingItem(
                        key=decl.name,
                        title=decl.title,
                        description=decl.description,
                        category=decl.category,
                        value_type=decl.value_type,
                        unit=decl.unit,
                        minimum=decl.minimum,
                        maximum=decl.maximum,
                        pattern_hint=decl.pattern_hint,
                        effect=decl.effect,
                        allow_tenant_override=decl.allow_tenant_override,
                        stricter_direction=decl.stricter_direction,
                        default_value=None,
                        value=None,
                        secret=SecretSettingState(configured=False, last4=None),
                        is_default=True,
                        updated_at=None,
                        updated_by=None,
                    )
                )
        else:
            stored = snapshot.plain_values.get(decl.name)
            if stored is not None:
                items.append(
                    PlatformSettingItem(
                        key=decl.name,
                        title=decl.title,
                        description=decl.description,
                        category=decl.category,
                        value_type=decl.value_type,
                        unit=decl.unit,
                        minimum=decl.minimum,
                        maximum=decl.maximum,
                        pattern_hint=decl.pattern_hint,
                        effect=decl.effect,
                        allow_tenant_override=decl.allow_tenant_override,
                        stricter_direction=decl.stricter_direction,
                        default_value=decl.default,
                        value=stored.value,
                        secret=None,
                        is_default=False,
                        updated_at=stored.updated_at,
                        updated_by=(
                            account_names.get(stored.updated_by_account_id)
                            if stored.updated_by_account_id is not None
                            else None
                        ),
                    )
                )
            else:
                items.append(
                    PlatformSettingItem(
                        key=decl.name,
                        title=decl.title,
                        description=decl.description,
                        category=decl.category,
                        value_type=decl.value_type,
                        unit=decl.unit,
                        minimum=decl.minimum,
                        maximum=decl.maximum,
                        pattern_hint=decl.pattern_hint,
                        effect=decl.effect,
                        allow_tenant_override=decl.allow_tenant_override,
                        stricter_direction=decl.stricter_direction,
                        default_value=decl.default,
                        value=decl.default,
                        secret=None,
                        is_default=True,
                        updated_at=None,
                        updated_by=None,
                    )
                )

    return (
        PlatformSettingsResponse(
            config_version=snapshot.version,
            categories=categories,
            items=items,
        ),
        configured_secret_keys,
    )


async def _load_platform_account_names(
    platform_session: AsyncSession,
    snapshot: PlatformConfigSnapshot,
) -> dict[UUID, str]:
    account_ids = {
        entry.updated_by_account_id
        for entry in (*snapshot.plain_values.values(), *snapshot.secret_entries.values())
        if entry.updated_by_account_id is not None
    }
    if not account_ids:
        return {}
    rows = (
        await platform_session.execute(
            select(PlatformAccount.id, PlatformAccount.display_name).where(PlatformAccount.id.in_(account_ids))
        )
    ).all()
    return {row[0]: str(row[1]) for row in rows}


def _build_tenant_settings_response(
    platform_snapshot: PlatformConfigSnapshot,
    tenant_snapshot: TenantConfigSnapshot,
    employee_names: dict[UUID, str],
) -> TenantSettingsResponse:
    items: list[TenantSettingItem] = []
    present_categories = set()

    for decl in list_config_declarations():
        if not decl.allow_tenant_override or decl.value_type is ConfigValueType.SECRET:
            continue
        present_categories.add(decl.category)
        p_entry = platform_snapshot.plain_values.get(decl.name)
        platform_val = p_entry.value if p_entry is not None else decl.default
        assert platform_val is not None

        t_entry = tenant_snapshot.plain_overrides.get(decl.name)
        override_val = t_entry.value if t_entry is not None else None
        effective_val, override_effective = compute_effective_value(
            decl,
            platform_value=platform_val,
            override_value=override_val,
        )
        range_tuple = compute_allowed_range(decl, platform_value=platform_val)
        allowed_range = (
            AllowedIntRange(minimum=range_tuple[0], maximum=range_tuple[1]) if range_tuple is not None else None
        )
        locked = is_locked_for_tenant(decl, platform_value=platform_val)

        items.append(
            TenantSettingItem(
                key=decl.name,
                title=decl.title,
                description=decl.description,
                category=decl.category,
                value_type=decl.value_type,
                unit=decl.unit,
                minimum=decl.minimum,
                maximum=decl.maximum,
                pattern_hint=decl.pattern_hint,
                effect=decl.effect,
                allow_tenant_override=True,
                stricter_direction=decl.stricter_direction,
                default_value=decl.default,
                platform_value=platform_val,
                override_value=override_val,
                effective_value=effective_val,
                override_effective=override_effective,
                allowed_range=allowed_range,
                locked=locked,
                updated_at=t_entry.updated_at if t_entry is not None else None,
                updated_by=(
                    employee_names.get(t_entry.updated_by_employee_id)
                    if t_entry is not None and t_entry.updated_by_employee_id is not None
                    else None
                ),
            )
        )

    categories = [
        SettingsCategoryItem(key=cat.key, title=cat.title, order=cat.order)
        for cat in sorted(list_config_categories(), key=lambda c: c.order)
        if cat.key in present_categories
    ]
    return TenantSettingsResponse(
        config_version=tenant_snapshot.version,
        categories=categories,
        items=items,
    )


async def _load_tenant_employee_names(
    tenant_session: AsyncSession,
    snapshot: TenantConfigSnapshot,
) -> dict[UUID, str]:
    emp_ids = {
        entry.updated_by_employee_id
        for entry in snapshot.plain_overrides.values()
        if entry.updated_by_employee_id is not None
    }
    if not emp_ids:
        return {}
    rows = (
        await tenant_session.execute(select(Employee.id, Employee.display_name).where(Employee.id.in_(emp_ids)))
    ).all()
    return {row[0]: str(row[1]) for row in rows}


# 签定为禁止 AI 调用：平台系统参数查看（含敏感项状态与审计记录）仅限平台管理员。
async def get_platform_settings(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
) -> PlatformSettingsResponse:
    """读取全部平台系统参数元数据与当前值；响应含已配置敏感项时写入 platform_setting.sensitive_viewed 审计。"""
    store = get_active_config_store()
    snapshot = await store.read_platform_state(platform_session)
    account_names = await _load_platform_account_names(platform_session, snapshot)
    response, configured_secret_keys = _build_platform_settings_response(snapshot, account_names)

    if configured_secret_keys:
        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_SETTING_SENSITIVE_VIEWED,
            target_type="platform_config",
            target_id="platform",
            outcome=AuditOutcome.ALLOWED,
            detail={"keys": json.dumps(sorted(configured_secret_keys), ensure_ascii=False, separators=(",", ":"))},
        )
        await platform_session.commit()

    return response


# 签定为禁止 AI 调用：平台系统参数批量修改属于高风险运维写操作。
async def update_platform_settings(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    payload: UpdatePlatformSettingsRequest,
    clock: UtcClock = utc_now,
) -> PlatformSettingsResponse:
    """按锁序复核平台操作人并批量保存平台系统参数，成功后返回最新参数快照。"""
    now, _accounts = await lock_and_verify_platform_actor(
        platform_session,
        auth_session,
        required_permission=PLATFORM_SETTING_UPDATE,
        clock=clock,
    )
    store = get_active_config_store()
    change_inputs = [
        ConfigChangeInput(
            key=item.key,
            action=item.action,
            value=item.value,
            secret=item.secret,
        )
        for item in payload.changes
    ]
    await store.save_platform_configs(
        platform_session,
        actor_account_id=auth_session.account_id,
        expected_version=payload.expected_version,
        changes=change_inputs,
        now=now,
    )
    snapshot = await store.read_platform_state(platform_session)
    account_names = await _load_platform_account_names(platform_session, snapshot)
    response, _secret_keys = _build_platform_settings_response(snapshot, account_names)
    return response


# 签定为禁止 AI 调用：租户系统参数查看仅限租户授权页面消费。
async def get_tenant_settings(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    tenant_ctx: TenantContext,
) -> TenantSettingsResponse:
    """读取全部允许租户覆盖的系统参数元数据、平台值、覆盖值与当前生效值。"""
    store = get_active_config_store()
    platform_snap, tenant_snap = await store.read_tenant_state(
        tenant_ctx.tenant_id,
        platform_session=platform_session,
        tenant_session=tenant_session,
    )
    employee_names = await _load_tenant_employee_names(tenant_session, tenant_snap)
    return _build_tenant_settings_response(platform_snap, tenant_snap, employee_names)


# 签定为禁止 AI 调用：租户系统参数批量修改属于租户安全基线写操作。
async def update_tenant_settings(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    tenant_ctx: TenantContext,
    *,
    payload: UpdateTenantSettingsRequest,
    clock: UtcClock = utc_now,
) -> TenantSettingsResponse:
    """按 P->T 守卫复核权限并按单向收紧规则保存租户覆盖配置，返回最新快照。"""
    guard = await enter_tenant_write_guard(
        tenant_ctx,
        platform_session,
        tenant_session,
        required_permission=SETTING_CONFIG_UPDATE,
        clock=clock,
    )
    actor_account_id = guard.ctx.require_human_account_id("服务账号不支持修改租户系统参数")
    now = read_clock(clock)
    store = get_active_config_store()
    change_inputs = [
        ConfigChangeInput(
            key=item.key,
            action=ConfigChangeAction(item.action),
            value=item.value,
        )
        for item in payload.changes
    ]
    await store.save_tenant_configs(
        platform_session,
        tenant_session,
        tenant_id=guard.ctx.tenant_id,
        actor_account_id=actor_account_id,
        actor_employee_id=guard.ctx.employee_id,
        expected_version=payload.expected_version,
        changes=change_inputs,
        now=now,
    )
    platform_snap, tenant_snap = await store.read_tenant_state(
        guard.ctx.tenant_id,
        platform_session=platform_session,
        tenant_session=tenant_session,
    )
    employee_names = await _load_tenant_employee_names(tenant_session, tenant_snap)
    return _build_tenant_settings_response(platform_snap, tenant_snap, employee_names)


# 签定为禁止 AI 调用：页面水印生效值解析仅供会话模块内部调用。
def resolve_watermark(
    *,
    session_type: SessionType,
    display_name: str,
    username: str,
    tenant_id: UUID | None = None,
    tenant_name: str | None = None,
    employee_no: str | None = None,
) -> SessionDisplayInfo | None:
    """按当前会话工作区与系统参数渲染水印展示配置；待选租户会话返回 None。"""
    if session_type is SessionType.PENDING_TENANT:
        return None
    if session_type is SessionType.TENANT:
        if tenant_id is None:
            raise ValueError("租户工作会话渲染水印必须提供 tenant_id")
        enabled_raw = get_tenant_config_value(WATERMARK_ENABLED_KEY, tenant_id)
        template_raw = get_tenant_config_value(WATERMARK_TEMPLATE_KEY, tenant_id)
        max_read_raw = get_tenant_config_value(ANNOUNCEMENT_MAX_MIN_READ_SECONDS_KEY, tenant_id)
    else:
        enabled_raw = get_config_value(WATERMARK_ENABLED_KEY)
        template_raw = get_config_value(WATERMARK_TEMPLATE_KEY)
        max_read_raw = get_config_value(ANNOUNCEMENT_MAX_MIN_READ_SECONDS_KEY)

    enabled = bool(enabled_raw)
    template = template_raw if isinstance(template_raw, str) else "{display_name} {username}"
    max_min_read_seconds = (
        max_read_raw
        if isinstance(max_read_raw, int) and not isinstance(max_read_raw, bool) and 0 <= max_read_raw <= 300
        else DEFAULT_ANNOUNCEMENT_MAX_MIN_READ_SECONDS
    )
    replacements = {
        "{display_name}": display_name,
        "{username}": username,
        "{employee_no}": employee_no or "",
        "{tenant_name}": tenant_name or "",
    }
    rendered = template
    for placeholder, replacement in replacements.items():
        rendered = rendered.replace(placeholder, replacement)
    rendered = _WHITESPACE_COLLAPSE_RE.sub(" ", rendered).strip()
    return SessionDisplayInfo(
        watermark=WatermarkDisplayInfo(enabled=enabled, text=rendered),
        announcement_max_min_read_seconds=max_min_read_seconds,
    )


__all__ = [
    "get_platform_settings",
    "get_tenant_settings",
    "resolve_watermark",
    "update_platform_settings",
    "update_tenant_settings",
]
