"""系统参数领域接口入参与出参模型（平台系统参数、租户系统参数与页面水印展示）。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.core.config_registry import (
    ConfigCategory,
    ConfigEffect,
    ConfigUnit,
    ConfigValue,
    ConfigValueType,
    StricterDirection,
)
from app.core.config_store import ConfigChangeAction


class SettingsCategoryItem(BaseModel):
    key: ConfigCategory = Field(description="配置分类键")
    title: str = Field(description="配置分类中文标题")
    order: int = Field(description="配置分类展示顺序")


class SecretSettingState(BaseModel):
    configured: bool = Field(description="敏感配置是否已设置（接口永不返回明文）")
    last4: str | None = Field(default=None, description="已配置敏感值的末四位（未配置时为 null）")


class AllowedIntRange(BaseModel):
    minimum: int = Field(description="租户可选数值下限")
    maximum: int = Field(description="租户可选数值上限")


class PlatformSettingItem(BaseModel):
    key: str = Field(description="配置项唯一键")
    title: str = Field(description="配置项中文短标题")
    description: str = Field(description="配置项中文说明")
    category: ConfigCategory = Field(description="所属分类")
    value_type: ConfigValueType = Field(description="值类型：int、bool、str 或 secret")
    unit: ConfigUnit | None = Field(default=None, description="展示单位")
    minimum: int | None = Field(default=None, description="数值下限或字符串最小长度")
    maximum: int | None = Field(default=None, description="数值上限或字符串最大长度")
    pattern_hint: str | None = Field(default=None, description="格式中文说明")
    effect: ConfigEffect = Field(description="生效方式：immediate、next_pool 或 worker_restart")
    allow_tenant_override: bool = Field(description="是否允许租户覆盖")
    stricter_direction: StricterDirection = Field(description="单向收紧方向：none、higher、lower 或 subset")
    default_value: ConfigValue | None = Field(default=None, description="代码声明默认值（敏感项固定为 null）")
    value: ConfigValue | None = Field(default=None, description="当前生效值（敏感项固定为 null）")
    secret: SecretSettingState | None = Field(default=None, description="敏感项配置状态（仅 secret 类型返回）")
    is_default: bool = Field(description="当前是否处于声明默认/未配置状态")
    updated_at: datetime | None = Field(default=None, description="最近修改时间（默认状态为 null）")
    updated_by: str | None = Field(default=None, description="最近修改人姓名（默认状态为 null）")


class PlatformSettingsResponse(BaseModel):
    config_version: int = Field(ge=1, description="平台配置版本号（保存时作为 expected_version 传回）")
    categories: list[SettingsCategoryItem] = Field(description="按顺序排列的参数分类列表")
    items: list[PlatformSettingItem] = Field(description="全部已登记系统参数元数据与当前值")


class PlatformSettingChangeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=128, description="配置项键")
    action: ConfigChangeAction = Field(description="操作类型：set、reset、set_secret 或 clear_secret")
    value: ConfigValue | None = Field(default=None, description="普通项设置新值（action=set 时必填）")
    secret: SecretStr | None = Field(
        default=None,
        description="敏感项新值（action=set_secret 时必填，接口永不回显）",
        json_schema_extra={"writeOnly": True},
    )


class UpdatePlatformSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, description="读取时获得的平台配置版本号，用于防并发覆盖")
    changes: list[PlatformSettingChangeInput] = Field(description="本次待保存的参数变更列表（整批原子校验生效）")


class TenantSettingItem(BaseModel):
    key: str = Field(description="配置项唯一键")
    title: str = Field(description="配置项中文短标题")
    description: str = Field(description="配置项中文说明")
    category: ConfigCategory = Field(description="所属分类")
    value_type: ConfigValueType = Field(description="值类型：int、bool 或 str")
    unit: ConfigUnit | None = Field(default=None, description="展示单位")
    minimum: int | None = Field(default=None, description="声明数值下限或最小长度")
    maximum: int | None = Field(default=None, description="声明数值上限或最大长度")
    pattern_hint: str | None = Field(default=None, description="格式中文说明")
    effect: ConfigEffect = Field(description="生效方式")
    allow_tenant_override: bool = Field(description="是否允许租户覆盖（租户页恒为 true）")
    stricter_direction: StricterDirection = Field(description="单向收紧方向")
    default_value: ConfigValue | None = Field(default=None, description="代码声明默认值")
    platform_value: ConfigValue = Field(description="当前平台基线值")
    override_value: ConfigValue | None = Field(default=None, description="本租户覆盖值（未覆盖为 null）")
    effective_value: ConfigValue = Field(description="本租户当前实际生效值（平台值与覆盖值中更严者）")
    override_effective: bool = Field(
        description="本租户覆盖值当前是否生效（无覆盖或平台后来调严导致覆盖失效时为 false）"
    )
    allowed_range: AllowedIntRange | None = Field(
        default=None,
        description="按单向收紧方向与平台值算出的租户可选数值区间（仅 int 类型返回）",
    )
    locked: bool = Field(description="布尔项因平台已强制开启而在租户侧锁定")
    updated_at: datetime | None = Field(default=None, description="本租户最近覆盖修改时间")
    updated_by: str | None = Field(default=None, description="本租户最近覆盖修改人姓名")


class TenantSettingsResponse(BaseModel):
    config_version: int = Field(ge=1, description="租户配置版本号（保存时作为 expected_version 传回）")
    categories: list[SettingsCategoryItem] = Field(description="包含允许租户覆盖项的参数分类列表")
    items: list[TenantSettingItem] = Field(description="全部允许租户覆盖的参数元数据与当前生效值")


class TenantSettingChangeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=128, description="配置项键")
    action: Literal["set", "reset"] = Field(description="操作类型：set（设置覆盖）或 reset（恢复平台默认）")
    value: ConfigValue | None = Field(default=None, description="覆盖新值（action=set 时必填）")


class UpdateTenantSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, description="读取时获得的租户配置版本号，用于防并发覆盖")
    changes: list[TenantSettingChangeInput] = Field(description="本次待保存的租户覆盖变更列表")


class WatermarkDisplayInfo(BaseModel):
    enabled: bool = Field(description="当前工作区是否开启页面水印")
    text: str = Field(description="服务端按水印模板与当前用户资料渲染后的文本（前端追加当前时间）")


class SessionDisplayInfo(BaseModel):
    watermark: WatermarkDisplayInfo = Field(description="当前工作区页面水印展示配置")
    announcement_max_min_read_seconds: int = Field(
        default=60,
        ge=0,
        le=300,
        description="当前工作区生效的公告最短阅读秒数上限",
    )


__all__ = [
    "AllowedIntRange",
    "PlatformSettingChangeInput",
    "PlatformSettingItem",
    "PlatformSettingsResponse",
    "SecretSettingState",
    "SessionDisplayInfo",
    "SettingsCategoryItem",
    "TenantSettingChangeInput",
    "TenantSettingItem",
    "TenantSettingsResponse",
    "UpdatePlatformSettingsRequest",
    "UpdateTenantSettingsRequest",
    "WatermarkDisplayInfo",
]
