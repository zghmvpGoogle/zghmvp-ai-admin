"""运行时系统参数配置仓库：进程内按版本快照同步读取、单向收紧校验、行锁写入与 NOTIFY 跨实例刷新。

不注册为 AI 工具：系统参数属于后台管理配置底座，严禁开放给 AI 智能体写入。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final
from uuid import UUID

from pydantic import JsonValue, SecretStr
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config_registry import (
    ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
    CONFIG_CALIBRATION_INTERVAL_SECONDS_KEY,
    RETENTION_DELETED_ATTACHMENT_DAYS_KEY,
    UNIT_LABELS_ZH,
    ConfigDeclaration,
    ConfigValue,
    ConfigValueType,
    StricterDirection,
    find_config_declaration,
    get_config_declaration,
    list_config_cross_rules,
    list_config_declarations,
    parse_analysis_external_sharing_modes,
    validate_analysis_external_sharing_modes,
    validate_declaration_value,
)
from app.core.errors import AppError, ErrorCode
from app.core.platform_listener import ChannelHandler, PlatformNotifyListener
from app.core.secret_box import (
    SecretBox,
    SecretBoxDecryptError,
    build_secret_aad,
    extract_secret_last4,
    generate_encryption_key,
)
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditOutcome,
    record_platform_audit,
)
from app.db.platform.config import PlatformConfigState, PlatformConfigValue
from app.db.platform.session import create_platform_session_factory
from app.db.tenant.config import TenantConfigOverride, TenantConfigState

if TYPE_CHECKING:
    from app.tenancy.routing import TenantEnginePool

logger = logging.getLogger(__name__)

CONFIG_CHANGED_CHANNEL: Final[str] = "config_changed"
_CALIBRATION_CONCURRENCY_LIMIT: Final[int] = 8
_CALIBRATION_TIMEOUT_SECONDS: Final[float] = 5.0


class ConfigStoreNotReady(RuntimeError):
    """在平台或租户配置快照尚未加载时调用同步读取函数抛出的 Fail-Fast 异常。"""


class ConfigLoadError(RuntimeError):
    """启动或重载时发现数据库配置项未登记、非法或违反跨项约束抛出的 Fail-Fast 异常。"""


class ConfigChangeAction(StrEnum):
    """系统参数批量保存的单条操作类型。"""

    SET = "set"
    RESET = "reset"
    SET_SECRET = "set_secret"
    CLEAR_SECRET = "clear_secret"


@dataclass(frozen=True, slots=True)
class ConfigChangeInput:
    """服务层/仓库层统一的参数变更指令。"""

    key: str
    action: ConfigChangeAction
    value: ConfigValue | None = None
    secret: SecretStr | None = None


@dataclass(frozen=True, slots=True)
class StoredPlainEntry:
    """数据库已持久化的普通配置项快照条目。"""

    value: ConfigValue
    updated_at: datetime
    updated_by_account_id: UUID | None = None
    updated_by_employee_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class StoredSecretEntry:
    """数据库已持久化的敏感配置密文快照条目（列表中只读末四位，不解密）。"""

    ciphertext: bytes
    last4: str
    updated_at: datetime
    updated_by_account_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class PlatformConfigSnapshot:
    """平台级配置不可变版本快照。"""

    version: int
    plain_values: Mapping[str, StoredPlainEntry]
    secret_entries: Mapping[str, StoredSecretEntry]


@dataclass(frozen=True, slots=True)
class TenantConfigSnapshot:
    """单个租户的配置覆盖不可变版本快照。"""

    tenant_id: UUID
    version: int
    plain_overrides: Mapping[str, StoredPlainEntry]


@dataclass(frozen=True, slots=True)
class PlatformSaveResult:
    """平台级批量保存结果。"""

    version: int
    changed_keys: frozenset[str]


@dataclass(frozen=True, slots=True)
class TenantSaveResult:
    """租户级批量保存结果。"""

    version: int
    changed_keys: frozenset[str]


_TIER_CAP_ORDER: Final[tuple[str, ...]] = ("none", "schema", "summary", "sample", "detail")
_TIER_CAP_RANK: Final[dict[str, int]] = {name: idx for idx, name in enumerate(_TIER_CAP_ORDER)}


def _parse_subset_tokens(value: str) -> frozenset[str]:
    return frozenset(part.strip().lower() for part in value.split(",") if part.strip())


def _parse_tier_cap_map(value: str) -> dict[str, int] | None:
    stripped = value.strip()
    if not stripped.startswith("{"):
        return None
    try:
        decoded = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(decoded, dict):
        return None
    result: dict[str, int] = {}
    for raw_key, raw_level in decoded.items():
        if not isinstance(raw_key, str) or not isinstance(raw_level, str):
            return None
        rank = _TIER_CAP_RANK.get(raw_level.strip().lower())
        if rank is None:
            return None
        result[raw_key] = rank
    return result


def _format_external_sharing_caps(caps: frozenset[str]) -> str:
    """将能力集合格式化为规范配置值（none / link / link,embed），缺失 link 时不单独开放 embed。"""
    if "link" not in caps:
        return "none"
    if "embed" in caps:
        return "link,embed"
    return "link"


def _compute_external_sharing_effective(
    *,
    platform_value: str,
    override_value: str | None,
) -> tuple[str, bool]:
    """计算分析外链开关租户生效值：未覆盖固定关闭（none）；越界一律向关闭方向截断，绝不 fail-open。"""
    if override_value is None:
        return "none", False
    if (
        validate_analysis_external_sharing_modes(platform_value) is not None
        or validate_analysis_external_sharing_modes(override_value) is not None
    ):
        return "none", False
    platform_caps = parse_analysis_external_sharing_modes(platform_value)
    override_caps = parse_analysis_external_sharing_modes(override_value)
    if override_caps <= platform_caps:
        return _format_external_sharing_caps(override_caps), True
    clamped = override_caps & platform_caps
    return _format_external_sharing_caps(clamped), False


def is_stricter_or_equal(
    direction: StricterDirection,
    *,
    platform_value: ConfigValue,
    override_value: ConfigValue,
    key: str | None = None,
) -> bool:
    """按单向收紧方向判定租户覆盖值是否不比平台当前值更松。"""
    if key == ANALYSIS_EXTERNAL_SHARING_MODES_KEY:
        if not isinstance(platform_value, str) or not isinstance(override_value, str):
            return False
        if (
            validate_analysis_external_sharing_modes(platform_value) is not None
            or validate_analysis_external_sharing_modes(override_value) is not None
        ):
            return False
        return parse_analysis_external_sharing_modes(override_value) <= parse_analysis_external_sharing_modes(
            platform_value
        )
    if direction is StricterDirection.NONE:
        return True
    if direction is StricterDirection.LOWER:
        if isinstance(platform_value, bool) or isinstance(override_value, bool):
            return False
        if not isinstance(platform_value, int) or not isinstance(override_value, int):
            return False
        return override_value <= platform_value
    if direction is StricterDirection.HIGHER:
        if isinstance(platform_value, bool) and isinstance(override_value, bool):
            return not (platform_value and not override_value)
        if isinstance(platform_value, int) and isinstance(override_value, int):
            return override_value >= platform_value
        return False
    if direction is StricterDirection.SUBSET:
        if not isinstance(platform_value, str) or not isinstance(override_value, str):
            return False
        platform_map = _parse_tier_cap_map(platform_value)
        override_map = _parse_tier_cap_map(override_value)
        if platform_map is not None or override_map is not None:
            if platform_map is None or override_map is None:
                return False
            # 租户必须按模型 UUID 逐项授权，严禁使用通配符 * 自动授权新模型。
            if "*" in override_map:
                return False
            wildcard_cap = platform_map.get("*", 0)
            return all(rank <= platform_map.get(k, wildcard_cap) for k, rank in override_map.items())
        override_set = _parse_subset_tokens(override_value)
        platform_set = _parse_subset_tokens(platform_value)
        return bool(override_set) and override_set.issubset(platform_set)
    return False


def format_stricter_error_message(
    declaration: ConfigDeclaration,
    *,
    platform_value: ConfigValue,
) -> str:
    """生成包含平台当前值与收紧方向的中文错误提示。"""
    unit_zh = UNIT_LABELS_ZH[declaration.unit] if declaration.unit is not None else ""
    if declaration.value_type is ConfigValueType.BOOL and declaration.stricter_direction is StricterDirection.HIGHER:
        return "仅可调严：平台已强制开启，租户不可关闭"
    if declaration.stricter_direction is StricterDirection.LOWER:
        return f"仅可调严：不得大于平台值 {platform_value}{unit_zh}"
    if declaration.stricter_direction is StricterDirection.HIGHER:
        return f"仅可调严：不得小于平台值 {platform_value}{unit_zh}"
    if declaration.stricter_direction is StricterDirection.SUBSET:
        return f"仅可取子集：只能从平台允许范围（{platform_value}）中选择"
    return "配置值不符合单向收紧要求"


def compute_effective_value(
    declaration: ConfigDeclaration,
    *,
    platform_value: ConfigValue,
    override_value: ConfigValue | None,
) -> tuple[ConfigValue, bool]:
    """计算租户生效值与覆盖是否生效：(effective_value, override_effective)。"""
    if declaration.name == ANALYSIS_EXTERNAL_SHARING_MODES_KEY:
        assert isinstance(platform_value, str)
        assert override_value is None or isinstance(override_value, str)
        return _compute_external_sharing_effective(
            platform_value=platform_value,
            override_value=override_value,
        )
    if override_value is None:
        return platform_value, False

    direction = declaration.stricter_direction
    if direction is StricterDirection.NONE:
        return override_value, True
    if direction is StricterDirection.LOWER:
        assert isinstance(platform_value, int)
        assert not isinstance(platform_value, bool)
        assert isinstance(override_value, int)
        assert not isinstance(override_value, bool)
        if override_value <= platform_value:
            return override_value, True
        return platform_value, False
    if direction is StricterDirection.HIGHER:
        if isinstance(platform_value, bool) and isinstance(override_value, bool):
            if platform_value and not override_value:
                return True, False
            return override_value, True
        assert isinstance(platform_value, int)
        assert not isinstance(platform_value, bool)
        assert isinstance(override_value, int)
        assert not isinstance(override_value, bool)
        if override_value >= platform_value:
            return override_value, True
        return platform_value, False
    if direction is StricterDirection.SUBSET:
        assert isinstance(platform_value, str)
        assert isinstance(override_value, str)
        platform_map = _parse_tier_cap_map(platform_value)
        override_map = _parse_tier_cap_map(override_value)
        if platform_map is not None and override_map is not None:
            wildcard_cap = platform_map.get("*", 0)
            if "*" not in override_map and all(
                rank <= platform_map.get(k, wildcard_cap) for k, rank in override_map.items()
            ):
                return override_value, True
            clamped = {
                k: _TIER_CAP_ORDER[min(rank, platform_map.get(k, wildcard_cap))]
                for k, rank in override_map.items()
                if k != "*"
            }
            return json.dumps(clamped, separators=(",", ":")), False
        override_set = _parse_subset_tokens(override_value)
        platform_set = _parse_subset_tokens(platform_value)
        if override_set and override_set.issubset(platform_set):
            return override_value, True
        return platform_value, False
    return platform_value, False


def compute_allowed_range(
    declaration: ConfigDeclaration,
    *,
    platform_value: ConfigValue,
) -> tuple[int, int] | None:
    """计算租户可选数值区间（用于租户系统参数页范围展示与输入限制）。"""
    if declaration.value_type is not ConfigValueType.INT:
        return None
    assert declaration.minimum is not None
    assert declaration.maximum is not None
    assert isinstance(platform_value, int)
    assert not isinstance(platform_value, bool)
    if declaration.stricter_direction is StricterDirection.LOWER:
        return (declaration.minimum, min(declaration.maximum, platform_value))
    if declaration.stricter_direction is StricterDirection.HIGHER:
        return (max(declaration.minimum, platform_value), declaration.maximum)
    return (declaration.minimum, declaration.maximum)


def is_locked_for_tenant(
    declaration: ConfigDeclaration,
    *,
    platform_value: ConfigValue,
) -> bool:
    """判断配置项是否因平台已强制收紧至最严值而在租户侧锁定。"""
    if declaration.name == ANALYSIS_EXTERNAL_SHARING_MODES_KEY:
        return isinstance(platform_value, str) and not parse_analysis_external_sharing_modes(platform_value)
    return (
        declaration.value_type is ConfigValueType.BOOL
        and declaration.stricter_direction is StricterDirection.HIGHER
        and platform_value is True
    )


def _check_cross_rules(
    effective_values: Mapping[str, ConfigValue],
    *,
    changed_indices: Mapping[str, int],
) -> list[dict[str, JsonValue]]:
    errors: list[dict[str, JsonValue]] = []
    for rule in list_config_cross_rules():
        left_val = effective_values.get(rule.left_key)
        right_val = effective_values.get(rule.right_key)
        if (
            isinstance(left_val, bool)
            or isinstance(right_val, bool)
            or not isinstance(left_val, int)
            or not isinstance(right_val, int)
        ):
            continue
        violated = (left_val >= right_val) if rule.operator == "<" else (left_val > right_val)
        if violated:
            target_idx = changed_indices.get(rule.left_key)
            if target_idx is None:
                target_idx = changed_indices.get(rule.right_key)
            loc: list[JsonValue] = (
                ["body", "changes", target_idx, "value"] if target_idx is not None else ["body", "changes"]
            )
            default_op_msg = "必须小于" if rule.operator == "<" else "不能大于"
            errors.append(
                {
                    "loc": loc,
                    "code": "config_cross_rule",
                    "message": rule.message or f"配置项 {rule.left_key} {default_op_msg} {rule.right_key}",
                }
            )
    return errors


def _raise_validation_errors(fields: Sequence[dict[str, JsonValue]]) -> None:
    first_msg = "系统参数校验失败"
    if fields:
        raw_msg = fields[0].get("message")
        if isinstance(raw_msg, str) and raw_msg:
            first_msg = raw_msg
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        first_msg,
        detail={"fields": list(fields)},
    )


def _extract_plain_values_map(snapshot: PlatformConfigSnapshot) -> dict[str, ConfigValue]:
    values: dict[str, ConfigValue] = {}
    for decl in list_config_declarations():
        if decl.value_type is ConfigValueType.SECRET:
            continue
        stored = snapshot.plain_values.get(decl.name)
        if stored is not None:
            values[decl.name] = stored.value
        else:
            assert decl.default is not None
            values[decl.name] = decl.default
    return values


def _diff_platform_snapshots(
    before: PlatformConfigSnapshot | None,
    after: PlatformConfigSnapshot,
) -> frozenset[str]:
    if before is None:
        return frozenset(decl.name for decl in list_config_declarations())
    changed: set[str] = set()
    for decl in list_config_declarations():
        key = decl.name
        if decl.value_type is ConfigValueType.SECRET:
            old_sec = before.secret_entries.get(key)
            new_sec = after.secret_entries.get(key)
            old_ct = old_sec.ciphertext if old_sec is not None else None
            new_ct = new_sec.ciphertext if new_sec is not None else None
            if old_ct != new_ct:
                changed.add(key)
        else:
            old_val = before.plain_values[key].value if key in before.plain_values else decl.default
            new_val = after.plain_values[key].value if key in after.plain_values else decl.default
            if old_val != new_val:
                changed.add(key)
    return frozenset(changed)


def _validate_stored_plain_row(declaration: ConfigDeclaration, raw_value: object, *, scope_label: str) -> ConfigValue:
    if declaration.value_type is ConfigValueType.SECRET:
        raise ConfigLoadError(f"{scope_label}敏感配置项 {declaration.name} 不得存为普通值")
    err = validate_declaration_value(declaration, raw_value)
    if err is not None:
        raise ConfigLoadError(f"{scope_label}配置项 {declaration.name} 值不满足当前声明：{err[1]}")
    assert isinstance(raw_value, (int, bool, str))
    return raw_value


class ConfigStore:
    """进程内运行时配置仓库：平台快照 + 按租户覆盖快照 + 变更订阅 + 跨实例刷新。"""

    def __init__(
        self,
        *,
        platform_engine: AsyncEngine | None,
        secret_box: SecretBox,
        engine_pool: TenantEnginePool | None = None,
        strict_tenant_loaded: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._platform_engine = platform_engine
        self._platform_session_factory = (
            create_platform_session_factory(platform_engine) if platform_engine is not None else None
        )
        self._secret_box = secret_box
        self._engine_pool = engine_pool
        self._strict_tenant_loaded = strict_tenant_loaded
        self._clock = clock

        self._lock = threading.Lock()
        self._platform_snapshot: PlatformConfigSnapshot | None = None
        self._tenant_snapshots: dict[UUID, TenantConfigSnapshot] = {}
        self._connected: bool = False
        self._subscribers: list[tuple[frozenset[str], Callable[[frozenset[str]], None]]] = []

    @classmethod
    def create_defaults_store(cls, *, secret_box: SecretBox | None = None) -> ConfigStore:
        """创建仅包含声明默认值的内存配置仓库（仅供不启动数据库生命周期的单元测试使用）。"""
        box = secret_box if secret_box is not None else SecretBox(generate_encryption_key())
        store = cls(platform_engine=None, secret_box=box, strict_tenant_loaded=False)
        store._platform_snapshot = PlatformConfigSnapshot(
            version=1,
            plain_values=MappingProxyType({}),
            secret_entries=MappingProxyType({}),
        )
        return store

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    @property
    def is_platform_loaded(self) -> bool:
        with self._lock:
            return self._platform_snapshot is not None

    @property
    def platform_version(self) -> int:
        with self._lock:
            snap = self._platform_snapshot
        if snap is None:
            raise ConfigStoreNotReady("平台配置快照尚未加载")
        return snap.version

    @property
    def secret_box(self) -> SecretBox:
        return self._secret_box

    def tenant_version(self, tenant_id: UUID) -> int | None:
        with self._lock:
            snap = self._tenant_snapshots.get(tenant_id)
        return snap.version if snap is not None else None

    def get_platform_snapshot(self) -> PlatformConfigSnapshot:
        with self._lock:
            snap = self._platform_snapshot
        if snap is None:
            raise ConfigStoreNotReady("平台配置快照尚未加载，请先完成应用启动初始化")
        return snap

    def subscribe(
        self,
        keys: Collection[str],
        callback: Callable[[frozenset[str]], None],
    ) -> Callable[[], None]:
        """订阅指定配置键集合变更；返回取消订阅函数。"""
        watched = frozenset(keys)
        for key in watched:
            get_config_declaration(key)
        entry = (watched, callback)
        with self._lock:
            self._subscribers.append(entry)

        def _unsubscribe() -> None:
            with self._lock:
                if entry in self._subscribers:
                    self._subscribers.remove(entry)

        return _unsubscribe

    def _notify_subscribers(self, changed_keys: frozenset[str]) -> None:
        if not changed_keys:
            return
        with self._lock:
            subscribers = tuple(self._subscribers)
        for watched, callback in subscribers:
            matched = watched.intersection(changed_keys)
            if matched:
                callback(frozenset(matched))

    def get_value(self, key: str) -> ConfigValue | None:
        """同步读取平台级生效值（敏感配置按主密钥与 AAD 解密，失败记录键名与层级并抛 INTERNAL_ERROR）。"""
        declaration = get_config_declaration(key)
        snapshot = self.get_platform_snapshot()
        if declaration.value_type is ConfigValueType.SECRET:
            secret_entry = snapshot.secret_entries.get(key)
            if secret_entry is None:
                return None
            aad = build_secret_aad(scope="platform", key=key)
            try:
                return self._secret_box.decrypt(secret_entry.ciphertext, aad=aad)
            except SecretBoxDecryptError:
                logger.error(
                    "敏感配置解密失败",
                    extra={"config_key": key, "config_scope": "platform"},
                )
                raise AppError(ErrorCode.INTERNAL_ERROR, "敏感配置解密失败") from None

        stored = snapshot.plain_values.get(key)
        if stored is not None:
            return stored.value
        return declaration.default

    def get_tenant_value(self, key: str, tenant_id: UUID) -> ConfigValue | None:
        """同步读取指定租户的生效值（单向收紧取平台值与租户覆盖值中更严者）。"""
        declaration = get_config_declaration(key)
        platform_value = self.get_value(key)
        if not declaration.allow_tenant_override or declaration.value_type is ConfigValueType.SECRET:
            return platform_value

        with self._lock:
            tenant_snap = self._tenant_snapshots.get(tenant_id)
        if tenant_snap is None:
            if self._strict_tenant_loaded:
                raise ConfigStoreNotReady(f"租户 {tenant_id} 的配置快照尚未加载")
            if key == ANALYSIS_EXTERNAL_SHARING_MODES_KEY:
                return "none"
            return platform_value

        assert platform_value is not None
        override_entry = tenant_snap.plain_overrides.get(key)
        override_value = override_entry.value if override_entry is not None else None
        effective, _override_effective = compute_effective_value(
            declaration,
            platform_value=platform_value,
            override_value=override_value,
        )
        return effective

    def get_tenant_override_value(self, key: str, tenant_id: UUID) -> ConfigValue | None:
        """同步读取指定租户显式写入并按平台上限收紧后的覆盖值；未覆盖时返回 None（不回退平台值）。"""
        declaration = get_config_declaration(key)
        platform_value = self.get_value(key)
        if not declaration.allow_tenant_override or declaration.value_type is ConfigValueType.SECRET:
            return None

        with self._lock:
            tenant_snap = self._tenant_snapshots.get(tenant_id)
        if tenant_snap is None:
            if self._strict_tenant_loaded:
                raise ConfigStoreNotReady(f"租户 {tenant_id} 的配置快照尚未加载")
            return None

        assert platform_value is not None
        override_entry = tenant_snap.plain_overrides.get(key)
        if override_entry is None:
            return None
        effective, _override_effective = compute_effective_value(
            declaration,
            platform_value=platform_value,
            override_value=override_entry.value,
        )
        return effective

    async def read_platform_state(
        self,
        platform_session: AsyncSession,
    ) -> PlatformConfigSnapshot:
        """从平台库读取最新持久配置版本与条目快照（列表不解密密文，仅返回末四位与元数据）。"""
        return await self.load_platform_snapshot(session=platform_session)

    async def read_tenant_state(
        self,
        tenant_id: UUID,
        *,
        platform_session: AsyncSession,
        tenant_session: AsyncSession,
    ) -> tuple[PlatformConfigSnapshot, TenantConfigSnapshot]:
        """读取实时平台配置快照与指定租户配置覆盖快照（用于租户系统参数页展示）。"""
        platform_snap = await self.load_platform_snapshot(session=platform_session)
        tenant_snap = await self.load_tenant_snapshot(tenant_id, tenant_session=tenant_session)
        return platform_snap, tenant_snap

    async def load_platform_snapshot(
        self,
        *,
        session: AsyncSession | None = None,
    ) -> PlatformConfigSnapshot:
        """从平台库加载并强校验全部平台配置行与版本号；存在未登记键、越界值或跨项冲突时 Fail-Fast 抛错。"""
        if session is not None:
            version, rows = await self._fetch_platform_rows(session)
        else:
            if self._platform_session_factory is None:
                raise ConfigStoreNotReady("配置仓库未绑定平台库连接引擎")
            async with self._platform_session_factory() as p_sess:
                version, rows = await self._fetch_platform_rows(p_sess)

        plain_values: dict[str, StoredPlainEntry] = {}
        secret_entries: dict[str, StoredSecretEntry] = {}
        for row in rows:
            decl = find_config_declaration(row.key)
            if decl is None:
                raise ConfigLoadError(f"平台库包含未登记的配置项：{row.key}")
            if decl.value_type is ConfigValueType.SECRET:
                if row.secret_ciphertext is None or not row.secret_last4:
                    raise ConfigLoadError(f"平台库敏感配置项 {row.key} 缺少密文或末四位")
                secret_entries[row.key] = StoredSecretEntry(
                    ciphertext=bytes(row.secret_ciphertext),
                    last4=row.secret_last4,
                    updated_at=row.updated_at,
                    updated_by_account_id=row.updated_by_account_id,
                )
            else:
                validated_val = _validate_stored_plain_row(decl, row.value_json, scope_label="平台库")
                plain_values[row.key] = StoredPlainEntry(
                    value=validated_val,
                    updated_at=row.updated_at,
                    updated_by_account_id=row.updated_by_account_id,
                )

        new_snapshot = PlatformConfigSnapshot(
            version=version,
            plain_values=MappingProxyType(plain_values),
            secret_entries=MappingProxyType(secret_entries),
        )
        effective_map = _extract_plain_values_map(new_snapshot)
        cross_errors = _check_cross_rules(effective_map, changed_indices={})
        if cross_errors:
            msg = str(cross_errors[0].get("message", "跨项约束不满足"))
            raise ConfigLoadError(f"平台库配置违反跨项约束：{msg}")

        with self._lock:
            prev_snapshot = self._platform_snapshot
            self._platform_snapshot = new_snapshot

        changed_keys = _diff_platform_snapshots(prev_snapshot, new_snapshot)
        self._notify_subscribers(changed_keys)
        return new_snapshot

    async def _fetch_platform_rows(
        self,
        session: AsyncSession,
    ) -> tuple[int, list[PlatformConfigValue]]:
        version = (
            await session.execute(select(PlatformConfigState.version).where(PlatformConfigState.id == 1))
        ).scalar_one_or_none()
        if version is None:
            raise ConfigLoadError("平台库缺少 platform_config_state 初始版本行，请先执行平台库迁移")
        rows = list((await session.execute(select(PlatformConfigValue))).scalars().all())
        return int(version), rows

    async def sync_platform_if_stale(self) -> None:
        """查询平台配置持久版本（单行查询），与本地快照不一致时立即重载（监听断线期间每请求调用）。"""
        if self._platform_session_factory is None:
            return
        with self._lock:
            current = self._platform_snapshot
        if current is None:
            await self.load_platform_snapshot()
            return
        async with self._platform_session_factory() as p_sess:
            db_version = (
                await p_sess.execute(select(PlatformConfigState.version).where(PlatformConfigState.id == 1))
            ).scalar_one_or_none()
        if db_version is None:
            raise ConfigLoadError("平台库缺少 platform_config_state 初始版本行")
        if int(db_version) != current.version:
            await self.load_platform_snapshot()

    async def load_tenant_snapshot(
        self,
        tenant_id: UUID,
        *,
        tenant_session: AsyncSession,
    ) -> TenantConfigSnapshot:
        """从指定租户库加载并校验全部租户覆盖行与版本号。"""
        version = (
            await tenant_session.execute(select(TenantConfigState.version).where(TenantConfigState.id == 1))
        ).scalar_one_or_none()
        if version is None:
            raise ConfigLoadError(f"租户 {tenant_id} 缺少 tenant_config_state 初始版本行，请先执行租户库迁移")
        rows = list(
            (await tenant_session.execute(select(TenantConfigOverride).execution_options(populate_existing=True)))
            .scalars()
            .all()
        )

        plain_overrides: dict[str, StoredPlainEntry] = {}
        for row in rows:
            decl = find_config_declaration(row.key)
            if decl is None:
                raise ConfigLoadError(f"租户 {tenant_id} 配置表包含未登记的配置项：{row.key}")
            if not decl.allow_tenant_override:
                raise ConfigLoadError(f"租户 {tenant_id} 配置表包含不允许租户覆盖的配置项：{row.key}")
            validated_val = _validate_stored_plain_row(decl, row.value_json, scope_label=f"租户 {tenant_id} ")
            plain_overrides[row.key] = StoredPlainEntry(
                value=validated_val,
                updated_at=row.updated_at,
                updated_by_account_id=row.updated_by_account_id,
                updated_by_employee_id=row.updated_by_employee_id,
            )

        snapshot = TenantConfigSnapshot(
            tenant_id=tenant_id,
            version=int(version),
            plain_overrides=MappingProxyType(plain_overrides),
        )
        with self._lock:
            self._tenant_snapshots[tenant_id] = snapshot
        return snapshot

    async def ensure_tenant_loaded(
        self,
        tenant_id: UUID,
        *,
        tenant_session: AsyncSession | None = None,
        platform_session: AsyncSession | None = None,
    ) -> None:
        """确保目标租户配置快照已加载；监听断线期间先查单行持久版本，版本变化则立即重载。"""
        if not self._strict_tenant_loaded and self._platform_session_factory is None:
            return
        if not self.is_platform_loaded:
            await self.load_platform_snapshot(session=platform_session)

        with self._lock:
            cached = self._tenant_snapshots.get(tenant_id)
            connected = self._connected

        if cached is not None and connected:
            return

        if tenant_session is not None:
            if cached is None:
                await self.load_tenant_snapshot(tenant_id, tenant_session=tenant_session)
                return
            db_version = (
                await tenant_session.execute(select(TenantConfigState.version).where(TenantConfigState.id == 1))
            ).scalar_one_or_none()
            if db_version is None or int(db_version) != cached.version:
                await self.load_tenant_snapshot(tenant_id, tenant_session=tenant_session)
            return

        from app.tenancy.routing import open_tenant_session

        if platform_session is not None:
            async with open_tenant_session(
                tenant_id,
                platform_session=platform_session,
                engine_pool=self._engine_pool,
            ) as t_sess:
                await self.ensure_tenant_loaded(tenant_id, tenant_session=t_sess)
            return

        if self._platform_session_factory is None:
            raise ConfigStoreNotReady("配置仓库未绑定平台库连接引擎")
        async with (
            self._platform_session_factory() as p_sess,
            open_tenant_session(
                tenant_id,
                platform_session=p_sess,
                engine_pool=self._engine_pool,
            ) as t_sess,
        ):
            if p_sess.in_transaction():
                await p_sess.rollback()
            await self.ensure_tenant_loaded(tenant_id, tenant_session=t_sess)

    async def reload_tenant_snapshot_by_id(self, tenant_id: UUID) -> None:
        """按租户编号重新加载其配置快照（供 NOTIFY 与周期校准使用）。"""
        if self._platform_session_factory is None:
            return
        from app.tenancy.routing import open_tenant_session

        async with (
            asyncio.timeout(_CALIBRATION_TIMEOUT_SECONDS),
            self._platform_session_factory() as p_sess,
            open_tenant_session(
                tenant_id,
                platform_session=p_sess,
                engine_pool=self._engine_pool,
            ) as t_sess,
        ):
            if p_sess.in_transaction():
                await p_sess.rollback()
            await self.load_tenant_snapshot(tenant_id, tenant_session=t_sess)

    async def _calibrate_all_loaded(self) -> None:
        """校准平台持久版本与全部已加载租户的持久版本，不一致则重载快照。"""
        await self.sync_platform_if_stale()
        with self._lock:
            loaded_tenant_ids = tuple(self._tenant_snapshots.keys())
        platform_factory = self._platform_session_factory
        if not loaded_tenant_ids or platform_factory is None:
            return

        from app.tenancy.routing import open_tenant_session
        from app.tenancy.status import TenantUnavailableReason

        semaphore = asyncio.Semaphore(_CALIBRATION_CONCURRENCY_LIMIT)

        async def _calibrate_one(tid: UUID) -> None:
            async with semaphore:
                with self._lock:
                    cached = self._tenant_snapshots.get(tid)
                if cached is None:
                    return
                try:
                    async with (
                        asyncio.timeout(_CALIBRATION_TIMEOUT_SECONDS),
                        platform_factory() as p_sess,
                        open_tenant_session(
                            tid,
                            platform_session=p_sess,
                            engine_pool=self._engine_pool,
                        ) as t_sess,
                    ):
                        if p_sess.in_transaction():
                            await p_sess.rollback()
                        db_version = (
                            await t_sess.execute(select(TenantConfigState.version).where(TenantConfigState.id == 1))
                        ).scalar_one_or_none()
                        if db_version is not None and int(db_version) != cached.version:
                            await self.load_tenant_snapshot(tid, tenant_session=t_sess)
                except Exception as exc:
                    # 只有平台确认登记不存在时才淘汰，维护、停用和断连保留快照等待下轮校准。
                    if (
                        isinstance(exc, AppError)
                        and exc.code == ErrorCode.TENANT_UNAVAILABLE
                        and exc.detail == {"reason": TenantUnavailableReason.NOT_FOUND.value}
                    ):
                        with self._lock:
                            if self._tenant_snapshots.get(tid) is cached:
                                del self._tenant_snapshots[tid]
                        return
                    logger.warning(
                        "租户配置版本周期校准失败，等待下轮校准重试",
                        extra={"tenant_id": str(tid), "error_type": type(exc).__name__},
                    )

        await asyncio.gather(*(_calibrate_one(tid) for tid in loaded_tenant_ids))

    async def _handle_config_notify(self, raw_payload: str) -> bool:
        """处理平台库 config_changed NOTIFY 载荷：按层级与版本增量重载快照。"""
        try:
            parsed = json.loads(raw_payload)
            if not isinstance(parsed, dict):
                raise ValueError("载荷必须为 JSON 对象")
            scope = parsed.get("scope")
            raw_ver = parsed.get("version")
            if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 1:
                raise ValueError("version 必须为正整数")
            if scope == "platform":
                with self._lock:
                    cur = self._platform_snapshot
                if cur is None or raw_ver != cur.version:
                    await self.load_platform_snapshot()
                return True
            if scope == "tenant":
                raw_tid = parsed.get("tenant_id")
                if not isinstance(raw_tid, str):
                    raise ValueError("tenant_id 必须为字符串")
                tid = UUID(raw_tid)
                with self._lock:
                    cached = self._tenant_snapshots.get(tid)
                if cached is not None and raw_ver != cached.version:
                    await self.reload_tenant_snapshot_by_id(tid)
                return True
            raise ValueError(f"未知的 scope：{scope!r}")
        except Exception as exc:
            logger.warning(
                "处理 config_changed 通知失败，将触发配置重新校准",
                extra={"channel": CONFIG_CHANGED_CHANNEL, "error_type": type(exc).__name__},
            )
            return False

    def _set_connected(self, connected: bool) -> None:
        with self._lock:
            self._connected = connected

    def _on_disconnect(self) -> None:
        with self._lock:
            self._connected = False

    def _get_calibration_interval(self) -> float:
        # 监听器注册前已加载平台快照；取值类型与下限由配置声明校验，这里不再兜底假默认值
        value = self.get_value(CONFIG_CALIBRATION_INTERVAL_SECONDS_KEY)
        if not isinstance(value, int) or isinstance(value, bool):
            raise RuntimeError(f"配置 {CONFIG_CALIBRATION_INTERVAL_SECONDS_KEY} 取值类型非法：{type(value).__name__}")
        return float(value)

    def register_on_listener(self, listener: PlatformNotifyListener) -> None:
        """将 config_changed 频道注册到进程公共平台库 LISTEN 监听器。"""
        listener.register_channel(
            ChannelHandler(
                channel=CONFIG_CHANGED_CHANNEL,
                on_notify=self._handle_config_notify,
                on_calibrate=self._calibrate_all_loaded,
                on_connected=self._set_connected,
                on_disconnect=self._on_disconnect,
                get_calibration_interval=self._get_calibration_interval,
            )
        )

    async def save_platform_configs(
        self,
        platform_session: AsyncSession,
        *,
        actor_account_id: UUID,
        expected_version: int,
        changes: Sequence[ConfigChangeInput],
        now: datetime | None = None,
    ) -> PlatformSaveResult:
        """校验并原子保存平台级配置：行锁校验 expected_version、同事务写值+递增版本+审计+NOTIFY。"""
        effective_now = datetime.now(UTC) if now is None else now
        errors: list[dict[str, JsonValue]] = []
        seen_keys: set[str] = set()
        validated_items: list[tuple[int, ConfigDeclaration, ConfigChangeInput]] = []

        for idx, item in enumerate(changes):
            if item.key in seen_keys:
                errors.append(
                    {
                        "loc": ["body", "changes", idx, "key"],
                        "code": "config_duplicate_key",
                        "message": f"同批保存中存在重复配置键：{item.key}",
                    }
                )
                continue
            seen_keys.add(item.key)

            decl = find_config_declaration(item.key)
            if decl is None:
                errors.append(
                    {
                        "loc": ["body", "changes", idx, "key"],
                        "code": "config_unknown",
                        "message": f"未登记的配置项：{item.key}",
                    }
                )
                continue

            if decl.value_type is ConfigValueType.SECRET:
                if item.action is ConfigChangeAction.SET_SECRET:
                    if item.secret is None or not item.secret.get_secret_value():
                        errors.append(
                            {
                                "loc": ["body", "changes", idx, "secret"],
                                "code": "config_type_mismatch",
                                "message": f"敏感配置项「{decl.title}」必须提供非空 secret 值",
                            }
                        )
                        continue
                    val_err = validate_declaration_value(decl, item.secret.get_secret_value())
                    if val_err is not None:
                        errors.append(
                            {
                                "loc": ["body", "changes", idx, "secret"],
                                "code": val_err[0],
                                "message": val_err[1],
                            }
                        )
                        continue
                elif item.action is not ConfigChangeAction.CLEAR_SECRET:
                    errors.append(
                        {
                            "loc": ["body", "changes", idx, "action"],
                            "code": "config_type_mismatch",
                            "message": f"敏感配置项「{decl.title}」仅支持 set_secret 或 clear_secret 操作",
                        }
                    )
                    continue
            else:
                if item.action is ConfigChangeAction.SET:
                    if item.value is None:
                        errors.append(
                            {
                                "loc": ["body", "changes", idx, "value"],
                                "code": "config_type_mismatch",
                                "message": f"配置项「{decl.title}」设置操作必须提供 value",
                            }
                        )
                        continue
                    val_err = validate_declaration_value(decl, item.value)
                    if val_err is not None:
                        errors.append(
                            {
                                "loc": ["body", "changes", idx, "value"],
                                "code": val_err[0],
                                "message": val_err[1],
                            }
                        )
                        continue
                elif item.action is not ConfigChangeAction.RESET:
                    errors.append(
                        {
                            "loc": ["body", "changes", idx, "action"],
                            "code": "config_type_mismatch",
                            "message": f"普通配置项「{decl.title}」仅支持 set 或 reset 操作",
                        }
                    )
                    continue

            validated_items.append((idx, decl, item))

        if errors:
            _raise_validation_errors(errors)

        # 行锁住 platform_config_state 单行并核对 expected_version
        state_row = (
            await platform_session.execute(
                select(PlatformConfigState)
                .where(PlatformConfigState.id == 1)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if state_row is None:
            raise ConfigLoadError("平台库缺少 platform_config_state 初始版本行")
        if int(state_row.version) != expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "参数已被他人修改，请刷新后重试",
                detail={"current_version": int(state_row.version)},
            )

        existing_rows = {
            row.key: row for row in (await platform_session.execute(select(PlatformConfigValue))).scalars().all()
        }

        # 组装候选平台生效值以校验跨项约束
        candidate_plain: dict[str, ConfigValue] = {}
        for decl in list_config_declarations():
            if decl.value_type is ConfigValueType.SECRET:
                continue
            existing = existing_rows.get(decl.name)
            if existing is not None and existing.value_json is not None:
                assert isinstance(existing.value_json, (int, bool, str))
                candidate_plain[decl.name] = existing.value_json
            else:
                assert decl.default is not None
                candidate_plain[decl.name] = decl.default

        changed_indices: dict[str, int] = {}
        for idx, decl, item in validated_items:
            if decl.value_type is ConfigValueType.SECRET:
                continue
            changed_indices[decl.name] = idx
            if item.action is ConfigChangeAction.SET:
                assert item.value is not None
                candidate_plain[decl.name] = item.value
            elif item.action is ConfigChangeAction.RESET:
                assert decl.default is not None
                candidate_plain[decl.name] = decl.default

        cross_errors = _check_cross_rules(candidate_plain, changed_indices=changed_indices)
        if cross_errors:
            await platform_session.rollback()
            _raise_validation_errors(cross_errors)

        if changed_indices:
            tenant_cross_errors = await self._check_tenant_overrides_against_candidate_platform(
                platform_session,
                candidate_plain=candidate_plain,
                changed_indices=changed_indices,
            )
            if tenant_cross_errors:
                await platform_session.rollback()
                _raise_validation_errors(tenant_cross_errors)

        audit_changes: list[dict[str, object]] = []
        changed_keys: set[str] = set()

        for _idx, decl, item in validated_items:
            existing = existing_rows.get(decl.name)
            if decl.value_type is ConfigValueType.SECRET:
                if item.action is ConfigChangeAction.SET_SECRET:
                    assert item.secret is not None
                    plaintext = item.secret.get_secret_value()
                    aad = build_secret_aad(scope="platform", key=decl.name)
                    ciphertext = self._secret_box.encrypt(plaintext, aad=aad)
                    last4 = extract_secret_last4(plaintext)
                    stmt = (
                        pg_insert(PlatformConfigValue)
                        .values(
                            key=decl.name,
                            value_json=None,
                            secret_ciphertext=ciphertext,
                            secret_last4=last4,
                            updated_by_account_id=actor_account_id,
                            updated_at=effective_now,
                        )
                        .on_conflict_do_update(
                            index_elements=[PlatformConfigValue.key],
                            set_={
                                "value_json": None,
                                "secret_ciphertext": ciphertext,
                                "secret_last4": last4,
                                "updated_by_account_id": actor_account_id,
                                "updated_at": effective_now,
                            },
                        )
                    )
                    await platform_session.execute(stmt)
                    changed_keys.add(decl.name)
                    audit_changes.append({"key": decl.name, "secret": "secret_set"})
                elif item.action is ConfigChangeAction.CLEAR_SECRET and existing is not None:
                    await platform_session.execute(
                        delete(PlatformConfigValue).where(PlatformConfigValue.key == decl.name)
                    )
                    changed_keys.add(decl.name)
                    audit_changes.append({"key": decl.name, "secret": "secret_cleared"})
            else:
                old_effective = existing.value_json if existing is not None else decl.default
                if item.action is ConfigChangeAction.SET:
                    assert item.value is not None
                    if old_effective == item.value:
                        continue
                    stmt = (
                        pg_insert(PlatformConfigValue)
                        .values(
                            key=decl.name,
                            value_json=item.value,
                            secret_ciphertext=None,
                            secret_last4=None,
                            updated_by_account_id=actor_account_id,
                            updated_at=effective_now,
                        )
                        .on_conflict_do_update(
                            index_elements=[PlatformConfigValue.key],
                            set_={
                                "value_json": item.value,
                                "secret_ciphertext": None,
                                "secret_last4": None,
                                "updated_by_account_id": actor_account_id,
                                "updated_at": effective_now,
                            },
                        )
                    )
                    await platform_session.execute(stmt)
                    changed_keys.add(decl.name)
                    audit_changes.append({"key": decl.name, "old": old_effective, "new": item.value})
                elif item.action is ConfigChangeAction.RESET and existing is not None:
                    await platform_session.execute(
                        delete(PlatformConfigValue).where(PlatformConfigValue.key == decl.name)
                    )
                    changed_keys.add(decl.name)
                    audit_changes.append({"key": decl.name, "old": old_effective, "new": decl.default, "reset": True})

        if not changed_keys:
            current_ver = int(state_row.version)
            await platform_session.rollback()
            return PlatformSaveResult(version=current_ver, changed_keys=frozenset())

        new_version = int(state_row.version) + 1
        state_row.version = new_version
        state_row.updated_at = effective_now
        await platform_session.flush()

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            action=AuditAction.PLATFORM_SETTING_UPDATED,
            target_type="platform_config",
            target_id="platform",
            outcome=AuditOutcome.ALLOWED,
            detail={
                "config_version": new_version,
                "changes": json.dumps(audit_changes, ensure_ascii=False, separators=(",", ":")),
            },
        )
        notify_payload = json.dumps(
            {"scope": "platform", "version": new_version},
            separators=(",", ":"),
        )
        await platform_session.execute(
            text("SELECT pg_notify(:channel, :payload)"),
            {"channel": CONFIG_CHANGED_CHANNEL, "payload": notify_payload},
        )
        await platform_session.commit()

        # 提交后立即刷新本进程快照并通知订阅者
        await self.load_platform_snapshot(session=platform_session)
        return PlatformSaveResult(version=new_version, changed_keys=frozenset(changed_keys))

    async def _check_tenant_overrides_against_candidate_platform(
        self,
        platform_session: AsyncSession,
        *,
        candidate_plain: Mapping[str, ConfigValue],
        changed_indices: Mapping[str, int],
    ) -> list[dict[str, JsonValue]]:
        """核验候选平台参数与所有存量租户已配置覆盖值合并后的跨项约束（防止放宽/收紧平台值后破坏租户有效快照）。"""
        cross_rule_keys = {rule.left_key for rule in list_config_cross_rules()} | {
            rule.right_key for rule in list_config_cross_rules()
        }
        if not cross_rule_keys.intersection(changed_indices.keys()):
            return []

        from app.db.platform.tenants import Tenant, TenantLifecycleStatus
        from app.tenancy.naming import tenant_identity_marker
        from app.tenancy.routing import open_tenant_provisioning_session, read_tenant_database_identity

        tenants = list(
            (
                await platform_session.execute(
                    select(Tenant)
                    .where(
                        Tenant.ready_at.is_not(None),
                        Tenant.lifecycle_status.in_(
                            (
                                TenantLifecycleStatus.READY,
                                TenantLifecycleStatus.MAINTENANCE,
                                TenantLifecycleStatus.DISABLED,
                            )
                        ),
                    )
                    .order_by(Tenant.code.asc(), Tenant.id.asc())
                )
            )
            .scalars()
            .all()
        )
        declarations = list_config_declarations()
        conflict_errors: list[dict[str, JsonValue]] = []
        for tenant in tenants:
            override_map: dict[str, ConfigValue] = {}
            actual_marker = await read_tenant_database_identity(platform_session, tenant.database_name)
            if actual_marker == tenant_identity_marker(tenant.id):
                async with open_tenant_provisioning_session(
                    tenant.id,
                    platform_session=platform_session,
                    engine_pool=self._engine_pool,
                ) as t_sess:
                    override_rows = list((await t_sess.execute(select(TenantConfigOverride))).scalars().all())
                for o_row in override_rows:
                    o_decl = find_config_declaration(o_row.key)
                    if (
                        o_decl is not None
                        and o_decl.allow_tenant_override
                        and o_decl.value_type is not ConfigValueType.SECRET
                        and isinstance(o_row.value_json, (int, bool, str))
                    ):
                        override_map[o_row.key] = o_row.value_json
            else:
                with self._lock:
                    cached_snap = self._tenant_snapshots.get(tenant.id)
                if cached_snap is not None:
                    override_map = {k: entry.value for k, entry in cached_snap.plain_overrides.items()}

            if not override_map:
                continue

            merged_effective: dict[str, ConfigValue] = {}
            for decl in declarations:
                if decl.value_type is ConfigValueType.SECRET:
                    continue
                plat_val = candidate_plain[decl.name]
                if decl.allow_tenant_override and decl.name in override_map:
                    eff_val, _ = compute_effective_value(
                        decl,
                        platform_value=plat_val,
                        override_value=override_map[decl.name],
                    )
                    merged_effective[decl.name] = eff_val
                else:
                    merged_effective[decl.name] = plat_val

            t_errors = _check_cross_rules(merged_effective, changed_indices=changed_indices)
            for err in t_errors:
                raw_msg = str(err.get("message", "跨项约束不满足"))
                conflict_errors.append(
                    {
                        **err,
                        "code": "tenant_override_cross_rule_conflict",
                        "tenant_code": tenant.code,
                        "message": f"与租户「{tenant.name}（{tenant.code}）」现有参数覆盖值冲突：{raw_msg}",
                    }
                )
        return conflict_errors

    async def save_tenant_configs(
        self,
        platform_session: AsyncSession,
        tenant_session: AsyncSession,
        *,
        tenant_id: UUID,
        actor_account_id: UUID,
        actor_employee_id: UUID,
        expected_version: int,
        changes: Sequence[ConfigChangeInput],
        now: datetime | None = None,
        emit_notify: bool = True,
    ) -> TenantSaveResult:
        """校验单向收紧与跨项约束并原子保存租户覆盖值：租户库事务提交后向平台库发送 NOTIFY。"""
        effective_now = datetime.now(UTC) if now is None else now
        errors: list[dict[str, JsonValue]] = []
        seen_keys: set[str] = set()
        validated_items: list[tuple[int, ConfigDeclaration, ConfigChangeInput]] = []

        for idx, item in enumerate(changes):
            if item.key in seen_keys:
                errors.append(
                    {
                        "loc": ["body", "changes", idx, "key"],
                        "code": "config_duplicate_key",
                        "message": f"同批保存中存在重复配置键：{item.key}",
                    }
                )
                continue
            seen_keys.add(item.key)

            decl = find_config_declaration(item.key)
            if decl is None:
                errors.append(
                    {
                        "loc": ["body", "changes", idx, "key"],
                        "code": "config_unknown",
                        "message": f"未登记的配置项：{item.key}",
                    }
                )
                continue

            if not decl.allow_tenant_override or decl.value_type is ConfigValueType.SECRET:
                errors.append(
                    {
                        "loc": ["body", "changes", idx, "key"],
                        "code": "config_not_overridable",
                        "message": f"配置项「{decl.title}」仅支持平台级配置，不允许租户覆盖",
                    }
                )
                continue

            if item.action is ConfigChangeAction.SET:
                if item.value is None:
                    errors.append(
                        {
                            "loc": ["body", "changes", idx, "value"],
                            "code": "config_type_mismatch",
                            "message": f"配置项「{decl.title}」设置操作必须提供 value",
                        }
                    )
                    continue
                val_err = validate_declaration_value(decl, item.value)
                if val_err is not None:
                    errors.append(
                        {
                            "loc": ["body", "changes", idx, "value"],
                            "code": val_err[0],
                            "message": val_err[1],
                        }
                    )
                    continue
            elif item.action is not ConfigChangeAction.RESET:
                errors.append(
                    {
                        "loc": ["body", "changes", idx, "action"],
                        "code": "config_type_mismatch",
                        "message": f"租户配置项「{decl.title}」仅支持 set 或 reset 操作",
                    }
                )
                continue

            validated_items.append((idx, decl, item))

        if errors:
            _raise_validation_errors(errors)

        # 读取实时平台基线值，确保单向收紧严格以最新平台值为准
        _p_ver, p_rows = await self._fetch_platform_rows(platform_session)
        platform_rows_map = {row.key: row for row in p_rows}
        platform_effective: dict[str, ConfigValue] = {}
        for decl in list_config_declarations():
            if decl.value_type is ConfigValueType.SECRET:
                continue
            p_row = platform_rows_map.get(decl.name)
            if p_row is not None and p_row.value_json is not None:
                assert isinstance(p_row.value_json, (int, bool, str))
                platform_effective[decl.name] = p_row.value_json
            else:
                assert decl.default is not None
                platform_effective[decl.name] = decl.default

        # 行锁住 tenant_config_state 单行并校验 expected_version
        state_row = (
            await tenant_session.execute(
                select(TenantConfigState)
                .where(TenantConfigState.id == 1)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if state_row is None:
            raise ConfigLoadError(f"租户 {tenant_id} 缺少 tenant_config_state 初始版本行")
        if int(state_row.version) != expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "参数已被他人修改，请刷新后重试",
                detail={"current_version": int(state_row.version)},
            )

        existing_overrides = {
            row.key: row
            for row in (
                await tenant_session.execute(select(TenantConfigOverride).execution_options(populate_existing=True))
            )
            .scalars()
            .all()
        }

        # 单向收紧校验
        stricter_errors: list[dict[str, JsonValue]] = []
        for idx, decl, item in validated_items:
            if item.action is ConfigChangeAction.SET:
                assert item.value is not None
                p_val = platform_effective[decl.name]
                if not is_stricter_or_equal(
                    decl.stricter_direction,
                    platform_value=p_val,
                    override_value=item.value,
                    key=decl.name,
                ):
                    stricter_errors.append(
                        {
                            "loc": ["body", "changes", idx, "value"],
                            "code": "config_not_stricter",
                            "message": format_stricter_error_message(decl, platform_value=p_val),
                        }
                    )
        if stricter_errors:
            await tenant_session.rollback()
            _raise_validation_errors(stricter_errors)

        # 按生效值校验跨项约束
        candidate_overrides: dict[str, ConfigValue | None] = {
            key: row.value_json if isinstance(row.value_json, (int, bool, str)) else None
            for key, row in existing_overrides.items()
        }
        changed_indices: dict[str, int] = {}
        for idx, decl, item in validated_items:
            changed_indices[decl.name] = idx
            if item.action is ConfigChangeAction.SET:
                candidate_overrides[decl.name] = item.value
            elif item.action is ConfigChangeAction.RESET:
                candidate_overrides.pop(decl.name, None)

        candidate_effective: dict[str, ConfigValue] = {}
        for decl in list_config_declarations():
            if decl.value_type is ConfigValueType.SECRET:
                continue
            p_val = platform_effective[decl.name]
            if decl.allow_tenant_override:
                eff_val, _ = compute_effective_value(
                    decl,
                    platform_value=p_val,
                    override_value=candidate_overrides.get(decl.name),
                )
                candidate_effective[decl.name] = eff_val
            else:
                candidate_effective[decl.name] = p_val

        cross_errors = _check_cross_rules(candidate_effective, changed_indices=changed_indices)
        if cross_errors:
            await tenant_session.rollback()
            _raise_validation_errors(cross_errors)

        audit_changes: list[dict[str, object]] = []
        changed_keys: set[str] = set()

        for _idx, decl, item in validated_items:
            existing = existing_overrides.get(decl.name)
            old_override = existing.value_json if existing is not None else None
            if item.action is ConfigChangeAction.SET:
                assert item.value is not None
                if existing is not None and old_override == item.value:
                    continue
                stmt = (
                    pg_insert(TenantConfigOverride)
                    .values(
                        key=decl.name,
                        value_json=item.value,
                        secret_ciphertext=None,
                        secret_last4=None,
                        updated_by_account_id=actor_account_id,
                        updated_by_employee_id=actor_employee_id,
                        updated_at=effective_now,
                    )
                    .on_conflict_do_update(
                        index_elements=[TenantConfigOverride.key],
                        set_={
                            "value_json": item.value,
                            "secret_ciphertext": None,
                            "secret_last4": None,
                            "updated_by_account_id": actor_account_id,
                            "updated_by_employee_id": actor_employee_id,
                            "updated_at": effective_now,
                        },
                    )
                )
                await tenant_session.execute(stmt)
                changed_keys.add(decl.name)
                audit_changes.append({"key": decl.name, "old": old_override, "new": item.value})
            elif item.action is ConfigChangeAction.RESET and existing is not None:
                await tenant_session.execute(delete(TenantConfigOverride).where(TenantConfigOverride.key == decl.name))
                changed_keys.add(decl.name)
                audit_changes.append({"key": decl.name, "old": old_override, "new": None, "reset": True})

        if not changed_keys:
            current_ver = int(state_row.version)
            await tenant_session.rollback()
            return TenantSaveResult(version=current_ver, changed_keys=frozenset())

        new_version = int(state_row.version) + 1
        state_row.version = new_version
        state_row.updated_at = effective_now
        await tenant_session.flush()

        from app.auth.tenant_audit import (
            TenantAuditAction,
            TenantAuditActorType,
            TenantAuditOutcome,
            write_tenant_audit,
        )

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.TENANT_SETTING_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="tenant_config",
            target_id=str(tenant_id),
            actor_account_id=actor_account_id,
            actor_employee_id=actor_employee_id,
            detail={
                "config_version": new_version,
                "changes": json.dumps(audit_changes, ensure_ascii=False, separators=(",", ":")),
            },
        )
        await tenant_session.commit()

        # 租户库提交后立即重载本进程快照，并在平台库频道发送 NOTIFY
        await self.load_tenant_snapshot(tenant_id, tenant_session=tenant_session)
        if emit_notify:
            try:
                notify_payload = json.dumps(
                    {"scope": "tenant", "tenant_id": str(tenant_id), "version": new_version},
                    separators=(",", ":"),
                )
                if platform_session.in_transaction():
                    await platform_session.rollback()
                await platform_session.execute(
                    text("SELECT pg_notify(:channel, :payload)"),
                    {"channel": CONFIG_CHANGED_CHANNEL, "payload": notify_payload},
                )
                await platform_session.commit()
            except Exception as exc:
                logger.warning(
                    "发送租户配置变更 NOTIFY 失败，其他实例将在周期校准后收敛",
                    extra={
                        "tenant_id": str(tenant_id),
                        "config_version": new_version,
                        "error_type": type(exc).__name__,
                    },
                )

        return TenantSaveResult(version=new_version, changed_keys=frozenset(changed_keys))


_ACTIVE_CONFIG_STORE: ContextVar[ConfigStore | None] = ContextVar("active_config_store", default=None)
_DEFAULT_CONFIG_STORE: ConfigStore | None = None


def set_default_config_store(store: ConfigStore | None) -> None:
    """设置进程默认配置仓库（供 worker、CLI 或测试夹具使用）。"""
    global _DEFAULT_CONFIG_STORE
    _DEFAULT_CONFIG_STORE = store


def get_active_config_store() -> ConfigStore:
    """获取当前协程上下文或进程默认的配置仓库；未就绪时 Fail-Fast 抛 ConfigStoreNotReady。"""
    store = _ACTIVE_CONFIG_STORE.get()
    if store is not None:
        return store
    if _DEFAULT_CONFIG_STORE is not None:
        return _DEFAULT_CONFIG_STORE
    raise ConfigStoreNotReady("配置仓库尚未初始化，请先启动应用生命周期或加载平台配置快照")


@contextmanager
def bind_config_store(store: ConfigStore | None) -> Generator[None]:
    """在当前异步/同步上下文中绑定指定配置仓库，退出时自动恢复（支持多实例同进程隔离）。"""
    token = _ACTIVE_CONFIG_STORE.set(store)
    try:
        yield
    finally:
        _ACTIVE_CONFIG_STORE.reset(token)


def get_config_value(key: str) -> ConfigValue | None:
    """同步读取当前平台生效配置值（无 I/O）；快照未加载时抛 ConfigStoreNotReady。"""
    return get_active_config_store().get_value(key)


def get_tenant_config_value(key: str, tenant_id: UUID) -> ConfigValue | None:
    """同步读取指定租户生效配置值（无 I/O，按单向收紧取更严者）；快照未加载时抛 ConfigStoreNotReady。"""
    return get_active_config_store().get_tenant_value(key, tenant_id)


def get_tenant_override_config_value(key: str, tenant_id: UUID) -> ConfigValue | None:
    """同步读取指定租户显式写入并按平台上限收紧后的覆盖值；未显式覆盖时返回 None，快照未加载抛 ConfigStoreNotReady。"""
    return get_active_config_store().get_tenant_override_value(key, tenant_id)


async def ensure_tenant_config_loaded(
    tenant_id: UUID,
    *,
    tenant_session: AsyncSession | None = None,
    platform_session: AsyncSession | None = None,
) -> None:
    """确保指定租户的配置覆盖快照已加载并在监听器断线时按持久版本校准。"""
    store = get_active_config_store()
    await store.ensure_tenant_loaded(
        tenant_id,
        tenant_session=tenant_session,
        platform_session=platform_session,
    )


async def read_platform_attachment_retention_days(platform_session: AsyncSession) -> int:
    """维护窗口尚未加载缓存，直接读取并校验平台附件留存配置。"""
    key = RETENTION_DELETED_ATTACHMENT_DAYS_KEY
    declaration = get_config_declaration(key)
    row = await platform_session.get(PlatformConfigValue, key)
    days = (
        declaration.default
        if row is None
        else _validate_stored_plain_row(declaration, row.value_json, scope_label="平台库")
    )
    if type(days) is not int:
        raise ConfigLoadError("平台附件留存天数无效")
    return days


async def read_tenant_config_version(tenant_session: AsyncSession) -> int:
    """只读读取租户库当前 tenant_config_state.version（供单租户恢复步骤 4 捕获恢复前计数）。"""
    version = (
        await tenant_session.execute(select(TenantConfigState.version).where(TenantConfigState.id == 1))
    ).scalar_one_or_none()
    if version is None:
        raise RuntimeError("租户库配置版本状态行缺失")
    return int(version)


async def advance_tenant_config_version_at_least(
    tenant_session: AsyncSession,
    *,
    platform_session: AsyncSession,
    tenant_id: UUID,
    min_previous_version: int,
) -> int:
    """将租户库 tenant_config_state.version 单调前推为 max(当前值, min_previous_version) + 1 并广播 NOTIFY。"""
    state = (
        await tenant_session.execute(select(TenantConfigState).where(TenantConfigState.id == 1).with_for_update())
    ).scalar_one_or_none()
    if state is None:
        raise RuntimeError("租户库配置版本状态行缺失")
    next_version = max(int(state.version), int(min_previous_version)) + 1
    state.version = next_version
    state.updated_at = datetime.now(UTC)
    await tenant_session.flush()
    notify_payload = json.dumps(
        {"scope": "tenant", "tenant_id": str(tenant_id), "version": next_version},
        separators=(",", ":"),
    )
    await platform_session.execute(
        text("SELECT pg_notify(:channel, :payload)"),
        {"channel": CONFIG_CHANGED_CHANNEL, "payload": notify_payload},
    )
    return next_version


__all__ = [
    "CONFIG_CHANGED_CHANNEL",
    "ConfigChangeAction",
    "ConfigChangeInput",
    "ConfigLoadError",
    "ConfigStore",
    "ConfigStoreNotReady",
    "PlatformConfigSnapshot",
    "PlatformSaveResult",
    "StoredPlainEntry",
    "StoredSecretEntry",
    "TenantConfigSnapshot",
    "TenantSaveResult",
    "advance_tenant_config_version_at_least",
    "bind_config_store",
    "compute_allowed_range",
    "compute_effective_value",
    "ensure_tenant_config_loaded",
    "format_stricter_error_message",
    "get_active_config_store",
    "get_config_value",
    "get_tenant_config_value",
    "get_tenant_override_config_value",
    "is_locked_for_tenant",
    "is_stricter_or_equal",
    "read_tenant_config_version",
    "set_default_config_store",
]
