"""AI 平台管理、租户管理、对话流、确认凭证、页面 AI 与维护任务契约模型（#121–#124）。"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from app.ai.gateway import ConnectionTestResultKind
from app.ai.protocol import (
    AI_CONTEXT_ROUTE_LABELS,
    AI_CONTEXT_ROUTES,
    AiConfirmationCardField,
    AiConfirmationCardPayload,
    AiConfirmationDataPart,
    AiContextDataPart,
    AiContextRouteName,
    AiContextSummaryPayload,
    AiDataPart,
    AiErrorDataPart,
    AiErrorPayload,
)
from app.db.ai_enums import (
    AiConfirmationDecision,
    AiConfirmationOutcome,
    AiConfirmationState,
    AiKeySource,
    AiProviderCode,
    AiScene,
)
from app.db.tenant.analysis import DatasetModelAccessLevel
from app.modules.analysis.schemas import ProposalBase
from app.tasks.dispatch import TaskPayload

AI_RELEASE_STALE_RESERVATIONS_TASK_NAME: Final[str] = "ai.release_stale_reservations"


class AiReleaseStaleReservationsPayload(TaskPayload):
    """平台周期任务 ai.release_stale_reservations v1 载荷（兼容 Procrastinate 周期 timestamp）。"""

    model_config = ConfigDict(extra="forbid")
    payload_version: int = 1
    timestamp: int | None = None


# ---------------------------------------------------------------------------
# 通用嵌套结构
# ---------------------------------------------------------------------------


class AiKeyState(BaseModel):
    """API 密钥配置状态（接口永不回显明文，仅返回末四位）。"""

    configured: bool = Field(description="是否已配置密钥")
    last4: str | None = Field(default=None, description="密钥末四位（未配置时为 null）")


class AiPromptVersionItem(BaseModel):
    """已登记提示词版本只读展示项（不可在页面编辑或发布）。"""

    scene: AiScene = Field(description="所属 AI 场景")
    version: str = Field(description="提示词版本号，如 v1")
    title: str = Field(description="提示词中文标题")
    released_at: str = Field(description="版本发布日期（YYYY-MM-DD）")
    instructions: str = Field(description="提示词全文内容")
    is_default: bool = Field(description="是否为该场景代码默认版本")


class AiPromptVersionsResponse(BaseModel):
    """各场景提示词版本清单响应。"""

    items: list[AiPromptVersionItem] = Field(description="按场景与版本排列的全部提示词版本")


class TestAiConnectionRequest(BaseModel):
    """安全测试连接入参（仅验证指定模型所属核准供应商的固定地址）。"""

    model_config = ConfigDict(extra="forbid")

    model_id: UUID = Field(description="待测试的模型编号")


class TestAiConnectionResponse(BaseModel):
    """安全测试连接结果（不回显任何上游响应正文）。"""

    ok: bool = Field(description="测试连接是否成功")
    result_kind: ConnectionTestResultKind = Field(description="结果类别")
    latency_ms: int = Field(ge=0, description="耗时（毫秒）")


# ---------------------------------------------------------------------------
# 平台 AI 管理（9 个接口）
# ---------------------------------------------------------------------------


class PlatformAiModelItem(BaseModel):
    """平台模型配置项。"""

    model_id: UUID = Field(description="模型编号")
    provider_code: AiProviderCode = Field(description="所属核准供应商代码")
    model_name: str = Field(description="上游模型标识名")
    display_name: str = Field(description="中文展示名称")
    input_price_per_million: Decimal = Field(ge=0, description="输入单价（元 / 百万 Token）")
    output_price_per_million: Decimal = Field(ge=0, description="输出单价（元 / 百万 Token）")
    enabled: bool = Field(description="是否启用")
    version: int = Field(ge=1, description="乐观锁版本号")
    updated_at: datetime = Field(description="最近修改时间")


class PlatformAiProviderItem(BaseModel):
    """平台供应商展示项（非开发环境不返回 dev_local）。"""

    provider_code: AiProviderCode = Field(description="核准供应商代码")
    name: str = Field(description="供应商中文名称")
    fixed_base_url: str | None = Field(default=None, description="核准固定接口地址（仅 dev_local 为 null）")
    dev_only: bool = Field(description="是否仅开发环境可用")
    enabled: bool = Field(description="是否启用（未配置行时为 false）")
    key: AiKeyState = Field(description="平台密钥配置状态")
    dev_base_url: str | None = Field(default=None, description="开发测试接口地址（仅 dev_local 返回）")
    version: int = Field(ge=0, description="乐观锁版本号（尚未创建配置行时为 0）")
    updated_at: datetime | None = Field(default=None, description="最近修改时间（尚未配置时为 null）")
    models: list[PlatformAiModelItem] = Field(default_factory=list, description="该供应商下登记的模型列表")


class PlatformAiProvidersResponse(BaseModel):
    """平台核准供应商清单响应。"""

    items: list[PlatformAiProviderItem] = Field(description="当前环境可用的核准供应商列表")


class UpdatePlatformAiProviderRequest(BaseModel):
    """更新平台核准供应商配置请求。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(description="是否启用该供应商")
    api_key: SecretStr | None = Field(
        default=None,
        description="新的平台 API 密钥（至少 12 个字符，不修改密钥时传 null）",
        json_schema_extra={"writeOnly": True},
    )
    clear_api_key: bool = Field(default=False, description="是否清除现有平台 API 密钥")
    dev_base_url: str | None = Field(
        default=None,
        max_length=255,
        description="开发测试模型接口地址（仅 dev_local 允许填写，须为 https:// 或回环 http://）",
    )
    expected_version: int = Field(ge=0, description="乐观锁版本号（首次配置为 0）")


class CreatePlatformAiModelRequest(BaseModel):
    """新增平台模型配置请求。"""

    model_config = ConfigDict(extra="forbid")

    model_name: str = Field(min_length=1, max_length=100, description="上游模型标识名")
    display_name: str = Field(min_length=1, max_length=60, description="中文展示名称")
    input_price_per_million: Decimal = Field(default=Decimal("0"), ge=0, description="输入单价（元 / 百万 Token）")
    output_price_per_million: Decimal = Field(default=Decimal("0"), ge=0, description="输出单价（元 / 百万 Token）")
    enabled: bool = Field(default=True, description="是否启用")


class UpdatePlatformAiModelRequest(BaseModel):
    """更新平台模型配置请求（停用被引用模型返回 ai_model_in_use）。"""

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=60, description="中文展示名称")
    input_price_per_million: Decimal | None = Field(default=None, ge=0, description="输入单价（元 / 百万 Token）")
    output_price_per_million: Decimal | None = Field(default=None, ge=0, description="输出单价（元 / 百万 Token）")
    enabled: bool | None = Field(default=None, description="是否启用")
    expected_version: int = Field(ge=1, description="乐观锁版本号")


class PlatformAiSceneRouteItem(BaseModel):
    """平台场景默认路由展示项。"""

    scene: AiScene = Field(description="AI 场景标识")
    configured: bool = Field(description="是否已配置默认路由")
    primary_model_id: UUID | None = Field(default=None, description="主用模型编号")
    primary_model_name: str | None = Field(default=None, description="主用模型展示名称")
    primary_provider_code: AiProviderCode | None = Field(default=None, description="主用模型所属供应商")
    backup_model_id: UUID | None = Field(default=None, description="备用模型编号（可空）")
    backup_model_name: str | None = Field(default=None, description="备用模型展示名称（可空）")
    backup_provider_code: AiProviderCode | None = Field(default=None, description="备用模型所属供应商（可空）")
    prompt_version: str = Field(description="当前提示词版本号")
    version: int = Field(ge=0, description="乐观锁版本号（未配置时为 0）")
    updated_at: datetime | None = Field(default=None, description="最近修改时间")


class PlatformAiSceneRoutesResponse(BaseModel):
    """平台各场景默认路由列表响应。"""

    items: list[PlatformAiSceneRouteItem] = Field(description="全部 AI 场景的默认路由配置")


class UpdatePlatformAiSceneRouteRequest(BaseModel):
    """更新平台场景默认路由请求。"""

    model_config = ConfigDict(extra="forbid")

    primary_model_id: UUID = Field(description="主用模型编号")
    backup_model_id: UUID | None = Field(default=None, description="备用模型编号（可选，不得与主用相同）")
    prompt_version: str = Field(min_length=1, max_length=20, description="提示词版本号")
    expected_version: int = Field(ge=0, description="乐观锁版本号（首次配置为 0）")


# ---------------------------------------------------------------------------
# 用量统计模型（平台 + 租户共用分布项）
# ---------------------------------------------------------------------------


class AiUsageSummaryBucket(BaseModel):
    """按密钥来源或整体口径汇总的用量统计桶。"""

    input_tokens: int = Field(ge=0, description="输入 Token 总数")
    output_tokens: int = Field(ge=0, description="输出 Token 总数")
    total_tokens: int = Field(ge=0, description="总 Token 数")
    cost_cny: Decimal = Field(ge=0, description="总费用（元）")
    call_count: int = Field(ge=0, description="调用总次数")
    fallback_count: int = Field(ge=0, description="主备切换总次数")
    failed_count: int = Field(ge=0, description="失败调用总次数")


class AiProviderUsageItem(BaseModel):
    """按供应商聚合的用量分布项。"""

    provider_code: AiProviderCode = Field(description="供应商代码")
    total_tokens: int = Field(ge=0, description="总 Token 数")
    cost_cny: Decimal = Field(ge=0, description="费用（元）")
    call_count: int = Field(ge=0, description="调用次数")
    fallback_count: int = Field(ge=0, description="备切次数")
    failed_count: int = Field(ge=0, description="失败次数")


class AiModelUsageItem(BaseModel):
    """按模型聚合的用量分布项。"""

    provider_code: AiProviderCode = Field(description="供应商代码")
    model_name: str = Field(description="模型名")
    total_tokens: int = Field(ge=0, description="总 Token 数")
    cost_cny: Decimal = Field(ge=0, description="费用（元）")
    call_count: int = Field(ge=0, description="调用次数")
    fallback_count: int = Field(ge=0, description="备切次数")
    failed_count: int = Field(ge=0, description="失败次数")


class AiSceneUsageItem(BaseModel):
    """按 AI 场景聚合的用量分布项。"""

    scene: AiScene = Field(description="AI 场景")
    total_tokens: int = Field(ge=0, description="总 Token 数")
    cost_cny: Decimal = Field(ge=0, description="费用（元）")
    call_count: int = Field(ge=0, description="调用次数")
    fallback_count: int = Field(ge=0, description="备切次数")
    failed_count: int = Field(ge=0, description="失败次数")


class AiDailyUsageItem(BaseModel):
    """按日聚合的租户用量明细项。"""

    day: date = Field(description="统计日期（Asia/Shanghai 自然日）")
    key_source: AiKeySource = Field(description="密钥来源：platform 或 tenant")
    total_tokens: int = Field(ge=0, description="当日总 Token 数")
    cost_cny: Decimal = Field(ge=0, description="当日费用（元）")
    call_count: int = Field(ge=0, description="当日调用次数")
    fallback_count: int = Field(ge=0, description="当日备切次数")
    failed_count: int = Field(ge=0, description="当日失败次数")


class PlatformAiTenantUsageItem(BaseModel):
    """平台用量视图下的单租户明细项。"""

    tenant_id: UUID = Field(description="租户编号")
    tenant_code: str = Field(description="租户编码")
    tenant_name: str = Field(description="租户名称")
    quota_tokens: int = Field(ge=0, description="套餐月度平台 Token 额度")
    used_tokens: int = Field(ge=0, description="本月已用平台额度 Token")
    reserved_tokens: int = Field(ge=0, description="当前预留中平台额度 Token")
    used_cost_cny: Decimal = Field(ge=0, description="本月已用平台额度费用（元）")
    call_count: int = Field(ge=0, description="本月总调用次数")
    fallback_count: int = Field(ge=0, description="本月主备切换次数")
    tenant_key_tokens: int = Field(ge=0, description="本月使用租户自有密钥消耗的 Token")


class PlatformAiUsageResponse(BaseModel):
    """平台按月 AI 用量统计响应。"""

    month: str = Field(description="统计月份（YYYY-MM）")
    total_used_tokens: int = Field(ge=0, description="全平台已用平台额度 Token")
    total_reserved_tokens: int = Field(ge=0, description="全平台预留中平台额度 Token")
    total_cost_cny: Decimal = Field(ge=0, description="全平台总费用（元）")
    total_calls: int = Field(ge=0, description="全平台总调用次数")
    total_fallbacks: int = Field(ge=0, description="全平台总备切次数")
    tenants: list[PlatformAiTenantUsageItem] = Field(description="各租户额度与用量明细")
    by_provider: list[AiProviderUsageItem] = Field(description="按供应商分布")
    by_model: list[AiModelUsageItem] = Field(description="按模型分布")
    by_scene: list[AiSceneUsageItem] = Field(description="按场景分布")


# ---------------------------------------------------------------------------
# 租户 AI 管理（7 个接口）
# ---------------------------------------------------------------------------


class TenantAvailableAiModelItem(BaseModel):
    """租户侧可选的已启用核准模型项。"""

    model_id: UUID = Field(description="模型编号")
    provider_code: AiProviderCode = Field(description="所属供应商代码")
    provider_name: str = Field(description="所属供应商中文名")
    model_name: str = Field(description="模型标识名")
    display_name: str = Field(description="模型中文展示名")
    input_price_per_million: Decimal = Field(ge=0, description="输入单价（元 / 百万 Token）")
    output_price_per_million: Decimal = Field(ge=0, description="输出单价（元 / 百万 Token）")
    allows_tenant_key: bool = Field(description="是否允许绑定租户自有密钥（dev_local 为 false）")


class TenantAiKeyItem(BaseModel):
    """租户自有密钥配置状态项（仅核准正式供应商，不含 dev_local）。"""

    provider_code: AiProviderCode = Field(description="核准正式供应商代码")
    provider_name: str = Field(description="供应商中文名称")
    configured: bool = Field(description="是否已配置本租户自有密钥")
    last4: str | None = Field(default=None, description="密钥末四位（未配置时为 null）")
    version: int = Field(ge=0, description="乐观锁版本号（未配置时为 0）")
    updated_at: datetime | None = Field(default=None, description="最近修改时间")


class TenantAiSceneRouteItem(BaseModel):
    """租户场景生效路由展示项（支持区分平台默认与租户覆盖）。"""

    scene: AiScene = Field(description="AI 场景")
    source: Literal["platform", "tenant"] = Field(description="当前生效来源：platform（跟随平台）或 tenant（租户覆盖）")
    configured: bool = Field(description="当前场景是否存在可用路由")
    key_source: AiKeySource = Field(description="生效密钥来源：platform 或 tenant")
    primary_model_id: UUID | None = Field(default=None, description="主用模型编号")
    primary_model_name: str | None = Field(default=None, description="主用模型展示名")
    primary_provider_code: AiProviderCode | None = Field(default=None, description="主用模型所属供应商")
    backup_model_id: UUID | None = Field(default=None, description="备用模型编号（可空）")
    backup_model_name: str | None = Field(default=None, description="备用模型展示名（可空）")
    backup_provider_code: AiProviderCode | None = Field(default=None, description="备用模型所属供应商（可空）")
    prompt_version: str = Field(description="当前生效提示词版本号")
    version: int = Field(ge=0, description="租户覆盖乐观锁版本号（跟随平台时为 0）")
    updated_at: datetime | None = Field(default=None, description="最近覆盖修改时间")


class TenantAiBudgetSettingsItem(BaseModel):
    """租户单用户月度 AI 金额预算与预警阈值配置项（BL-032D / Q54）。"""

    user_monthly_budget_cny: Decimal | None = Field(
        default=None,
        gt=0,
        description="单用户自然月 CNY 预算硬顶（留空表示不设单用户金额上限）",
    )
    budget_warn_percent: int = Field(
        default=80,
        ge=50,
        le=99,
        description="达到项目/个人月度预算该百分比时主动发送站内预警通知（默认 80%）",
    )
    version: int = Field(default=0, ge=0, description="乐观锁版本号（首次配置前为 0）")
    updated_at: datetime | None = Field(default=None, description="最近修改时间")


class UpdateTenantAiBudgetSettingsRequest(BaseModel):
    """更新租户单用户月度 AI 金额预算与预警阈值请求（BL-032D / Q54）。"""

    model_config = ConfigDict(extra="forbid")

    user_monthly_budget_cny: Decimal | None = Field(
        default=None,
        gt=0,
        le=Decimal("10000000.00"),
        description="单用户自然月 CNY 预算硬顶（元，传 null 表示不限）",
    )
    budget_warn_percent: int = Field(
        default=80,
        ge=50,
        le=99,
        description="预算预警百分比（50–99，默认 80）",
    )
    expected_version: int = Field(ge=0, description="乐观锁版本号（首次配置为 0）")


class UpdateTenantAiModelTierGrantsRequest(BaseModel):
    """可视化更新租户逐模型四档数据访问授权请求（BL-039 / Q16）。"""

    model_config = ConfigDict(extra="forbid")

    grants: dict[str, DatasetModelAccessLevel] = Field(
        default_factory=dict,
        description="模型 UUID -> 获准数据访问档位上限映射（未列出的模型默认 none 禁止外发，禁止通配符 *）",
    )
    expected_config_version: int = Field(ge=0, description="租户系统参数乐观锁版本号")


class TenantAiModelTierGrantsResponse(BaseModel):
    """租户逐模型四档数据访问授权保存结果响应（BL-039 / Q16）。"""

    config_version: int = Field(ge=0, description="最新租户系统参数版本号")
    allowed_model_access_levels: list[DatasetModelAccessLevel] = Field(
        description="当前租户允许的模型数据访问档位集合（受平台上限收紧）"
    )
    grants: dict[str, DatasetModelAccessLevel] = Field(description="当前生效的模型 UUID -> 档位上限映射")
    corrupted: bool = Field(default=False, description="原有模型授权配置是否曾损坏（修复保存后为 false）")


class TenantAiSettingsResponse(BaseModel):
    """租户 AI 管理页全量配置响应。"""

    available_models: list[TenantAvailableAiModelItem] = Field(description="当前环境可用的平台启用模型清单")
    keys: list[TenantAiKeyItem] = Field(description="本租户各核准供应商自有密钥配置状态")
    scene_routes: list[TenantAiSceneRouteItem] = Field(description="全部 AI 场景的当前生效路由")
    prompt_versions: list[AiPromptVersionItem] = Field(description="各场景提示词版本只读清单（含全文）")
    allowed_model_access_levels: list[DatasetModelAccessLevel] = Field(
        default_factory=lambda: [DatasetModelAccessLevel.NONE, DatasetModelAccessLevel.SCHEMA],
        description="当前租户允许开启的分析模型数据访问档位集合",
    )
    model_tier_grants: dict[str, DatasetModelAccessLevel] = Field(
        default_factory=dict,
        description="当前生效的逐模型分析数据访问档位授权（模型 UUID -> 档位上限；损坏时为空并置 corrupted=true）",
    )
    model_tier_grants_corrupted: bool = Field(
        default=False,
        description="租户模型逐项授权配置是否损坏（为 true 时外发已 Fail-Fast 拦截，须管理员重新保存修复）",
    )
    config_version: int = Field(default=0, ge=0, description="租户系统参数版本号（供模型逐项授权乐观锁使用）")
    budget_settings: TenantAiBudgetSettingsItem = Field(
        default_factory=TenantAiBudgetSettingsItem,
        description="租户单用户月度 AI 金额预算与预警阈值配置",
    )


class UpdateTenantAiKeyRequest(BaseModel):
    """配置或更换本租户自有供应商 API 密钥请求。"""

    model_config = ConfigDict(extra="forbid")

    api_key: SecretStr = Field(
        description="租户自有 API 密钥（至少 12 个字符，接口永不回显）",
        json_schema_extra={"writeOnly": True},
    )
    expected_version: int = Field(ge=0, description="乐观锁版本号（首次配置为 0）")


class UpdateTenantAiSceneRouteRequest(BaseModel):
    """保存租户场景路由覆盖请求。"""

    model_config = ConfigDict(extra="forbid")

    key_source: AiKeySource = Field(description="密钥来源：platform（使用平台额度）或 tenant（使用本租户密钥）")
    primary_model_id: UUID = Field(description="主用模型编号")
    backup_model_id: UUID | None = Field(default=None, description="备用模型编号（可选，不得与主用相同）")
    prompt_version: str = Field(min_length=1, max_length=20, description="提示词版本号")
    expected_version: int = Field(ge=0, description="乐观锁版本号（首次覆盖为 0）")


class TenantAiUsageResponse(BaseModel):
    """租户按月 AI 用量与额度响应（平台额度与租户自有密钥分列）。"""

    month: str = Field(description="统计月份（YYYY-MM）")
    quota_tokens: int = Field(ge=0, description="本月套餐平台 Token 额度")
    used_tokens: int = Field(ge=0, description="本月已用平台额度 Token")
    reserved_tokens: int = Field(ge=0, description="当前预留中平台额度 Token")
    remaining_tokens: int = Field(ge=0, description="本月剩余可用平台额度 Token")
    used_cost_cny: Decimal = Field(ge=0, description="本月已用平台额度费用（元）")
    platform_key: AiUsageSummaryBucket = Field(description="使用平台额度口径的本月汇总")
    tenant_key: AiUsageSummaryBucket = Field(description="使用租户自有密钥口径的本月汇总")
    by_scene: list[AiSceneUsageItem] = Field(description="按场景分布")
    by_model: list[AiModelUsageItem] = Field(description="按模型分布")
    by_day: list[AiDailyUsageItem] = Field(description="按日期与密钥来源分布")
    user_monthly_budget_cny: Decimal | None = Field(
        default=None,
        description="当前租户配置的单用户自然月 CNY 预算上限（null 表示不限）",
    )
    user_monthly_used_cost_cny: Decimal = Field(
        default=Decimal("0"),
        ge=0,
        description="当前账号在所查自然月累计已用 AI 费用（元，含平台与自有密钥实际调用）",
    )
    budget_warn_percent: int = Field(
        default=80,
        ge=50,
        le=99,
        description="当前租户配置的预算预警百分比（50–99）",
    )


# ---------------------------------------------------------------------------
# 对话、确认与会话（6 个接口）
# ---------------------------------------------------------------------------


class CreateAiConversationResponse(BaseModel):
    """创建 AI 会话响应。"""

    conversation_id: UUID = Field(description="服务端生成的 AI 会话编号")
    created_at: datetime = Field(description="会话创建时间")


class AiConversationListItem(BaseModel):
    """本人 AI 会话列表摘要项。"""

    conversation_id: UUID = Field(description="会话编号")
    title: str | None = Field(default=None, description="会话标题（取首条消息前 30 字）")
    created_at: datetime = Field(description="创建时间")
    last_message_at: datetime | None = Field(default=None, description="最后消息时间")
    has_pending_confirmation: bool = Field(description="是否存在待处理的写入确认凭证")


class AiConversationListResponse(BaseModel):
    """本人 AI 会话分页列表响应。"""

    items: list[AiConversationListItem] = Field(description="当前页会话列表")
    total: int = Field(ge=0, description="未删除会话总条数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="每页条数")


class AiConversationDetailResponse(BaseModel):
    """本人 AI 会话详情（含 UI 消息与待确认卡片）。"""

    conversation_id: UUID = Field(description="会话编号")
    title: str | None = Field(default=None, description="会话标题")
    created_at: datetime = Field(description="创建时间")
    last_message_at: datetime | None = Field(default=None, description="最后消息时间")
    has_pending_confirmation: bool = Field(description="是否存在待处理的写入确认凭证")
    messages: list[dict[str, Any]] = Field(default_factory=list, description="AI SDK v7 UIMessage 展示消息列表")
    pending_confirmations: list[AiConfirmationCardPayload] = Field(
        default_factory=list,
        description="当前暂停批次的全部确认凭证卡片（含状态与到期时间）",
    )


class AiChatContextSelected(BaseModel):
    """前端上报的当前页面选中对象集合（仅编号，最多 20 个）。"""

    model_config = ConfigDict(extra="forbid")

    type: str = Field(min_length=1, max_length=64, description="选中对象类型")
    ids: list[str] = Field(default_factory=list, max_length=20, description="选中对象编号列表（最多 20 个）")


class AiChatContext(BaseModel):
    """前端上报的当前页面语境（路由名须在签定集合 AI_CONTEXT_ROUTES 内）。"""

    model_config = ConfigDict(extra="forbid")

    route_name: str = Field(min_length=1, max_length=64, description="当前页面路由名（须在已签定集合内）")
    selected: AiChatContextSelected | None = Field(default=None, description="当前选中对象摘要")
    filter: dict[str, Any] = Field(default_factory=dict, description="当前页面筛选键值（外发前经脱敏）")


class AnalysisConversationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    canvas_id: UUID | None = None


AnalysisWorkMode = Literal["manual", "collaborative"]


class AnalysisChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=500)
    work_mode: AnalysisWorkMode = Field(
        default="collaborative",
        description=(
            "分析工作模式：manual（手动仅建议，严格仅输出分析建议与节点定位，绝不生成改图提案或自动执行）"
            " / collaborative（协作提案，需人工预览确认后应用）"
        ),
    )
    proposal: ProposalBase | None = None
    evidence: str | None = Field(default=None, min_length=1, max_length=8192)
    confirmed_plan_id: UUID | None = Field(
        default=None,
        description="已确认的复杂分析方案编号；提供后服务端按已绑定方案与基线复核后生成可执行画布提案",
    )


class CancelAnalysisPlanResponse(BaseModel):
    """取消待确认复杂分析方案响应。"""

    model_config = ConfigDict(extra="forbid")

    plan_id: UUID = Field(description="待确认分析方案编号")
    state: Literal["cancelled", "expired", "superseded", "confirmed"] = Field(description="方案最新状态")


class AiChatStreamRequest(BaseModel):
    """AI SDK v7 对话与审批续跑流式请求体。"""

    model_config = ConfigDict(extra="allow")

    id: str | None = Field(default=None, description="客户端传入的会话编号（以路径参数为准）")
    messages: list[dict[str, Any]] = Field(
        default_factory=list,
        description="AI SDK v7 UI 消息列表（服务端只取最新一条用户消息，丢弃伪造历史与系统消息）",
    )
    trigger: Literal["submit-message", "regenerate-message", "resume-approval"] = Field(
        default="submit-message",
        description="触发类型：submit-message / regenerate-message / resume-approval",
    )
    context: AiChatContext | None = Field(default=None, description="当前页面语境（选填）")


class SaveAiConfirmationDecisionRequest(BaseModel):
    """逐卡保存一次性确认凭证决定请求（仅保存决定，不消费、不执行；cancel_batch 用于主动结束中断批次）。"""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject", "cancel_batch"] = Field(
        description="用户决定：approve（批准）、reject（拒绝）或 cancel_batch（主动放弃并关闭当前暂停确认批次）"
    )


class SaveAiConfirmationDecisionResponse(BaseModel):
    """逐卡保存确认凭证决定响应。"""

    confirmation_id: UUID = Field(description="确认凭证编号")
    decision: AiConfirmationDecision = Field(description="最终记录的决定：approved 或 rejected")
    void_reason: str | None = Field(default=None, description="若已过期或已作废，返回作废原因")
    batch_complete: bool = Field(description="本暂停批次全部确认凭证是否均已作出决定")


# ---------------------------------------------------------------------------
# 页面 AI（4 个接口）
# ---------------------------------------------------------------------------


class AiListFilterRequest(BaseModel):
    """自然语言列表筛选请求（<AiFilter>）。"""

    model_config = ConfigDict(extra="forbid")

    page_key: str = Field(min_length=1, max_length=64, description="已登记的页面键，如 users.employees")
    query: str = Field(min_length=1, max_length=500, description="用户自然语言筛选意图（1–500 字）")
    current_filter: dict[str, Any] = Field(default_factory=dict, description="当前筛选栏条件")


class AiListFilterResponse(BaseModel):
    """自然语言列表筛选响应（仅回填建议条件，不自动触发查询）。"""

    filter: dict[str, Any] = Field(description="经服务端模型与数据范围再校验后的规范化筛选条件")
    explanation: str = Field(description="面向用户的中文条件说明")
    unresolved: list[str] = Field(default_factory=list, description="未能识别或超出可见范围的意图片段")


class AiRecordSummaryTarget(BaseModel):
    """AI 受限摘要目标：按 list_query 或 record_id 由服务端重取，严禁提交行数据。"""

    model_config = ConfigDict(extra="forbid")

    list_query: dict[str, Any] | None = Field(default=None, description="列表查询参数（page_size ≤ 100）")
    record_id: UUID | None = Field(default=None, description="单条记录编号")

    @model_validator(mode="after")
    def _validate_target_xor(self) -> AiRecordSummaryTarget:
        has_list = self.list_query is not None
        has_record = self.record_id is not None
        if has_list == has_record:
            raise ValueError("target 必须在 list_query 与 record_id 中恰好提供一项")
        return self


class AiRecordSummaryRequest(BaseModel):
    """受限记录摘要请求（<AiSummary>）。"""

    model_config = ConfigDict(extra="forbid")

    page_key: str = Field(min_length=1, max_length=64, description="已登记页面键：users.employees 或 users.employee")
    target: AiRecordSummaryTarget = Field(description="服务端重取目标参数")


class AiRecordSummaryResponse(BaseModel):
    """受限记录摘要响应。"""

    summary_markdown: str = Field(description="Markdown 格式的受限摘要正文")
    record_count: int = Field(ge=0, description="纳入统计摘要的可见记录条数")


class AiFormFillRequest(BaseModel):
    """自然语言表单预填请求（<AiFill>）。"""

    model_config = ConfigDict(extra="forbid")

    form_key: str = Field(min_length=1, max_length=64, description="已登记表单键，如 announcements.edit")
    input: str = Field(min_length=1, max_length=1000, description="用户自然语言填表描述（1–1000 字）")
    current_values: dict[str, Any] = Field(default_factory=dict, description="表单当前值")


class AiFormFillResponse(BaseModel):
    """自然语言表单预填响应（仅预览并回填，不自动保存）。"""

    values: dict[str, Any] = Field(description="经服务端白名单与可见目标再校验后的建议表单字段值")
    unresolved: list[str] = Field(default_factory=list, description="未能匹配或禁止 AI 填写的意图片段")


class AiWritingAssistMode(StrEnum):
    """公告写作辅助模式枚举。"""

    DRAFT = "draft"
    POLISH = "polish"
    REWRITE = "rewrite"
    SUMMARIZE = "summarize"


class AiWritingAssistCurrent(BaseModel):
    """写作辅助提交的当前编辑器草稿状态（正文先过 TiptapDoc 校验再转 Markdown 脱敏）。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=120, description="当前标题")
    summary: str | None = Field(default=None, max_length=300, description="当前摘要")
    content: dict[str, Any] | None = Field(default=None, description="当前 Tiptap JSON 富文本正文")
    level: str | None = Field(default=None, max_length=32, description="当前提醒级别")
    targets: list[str] = Field(default_factory=list, max_length=50, description="当前目标部门/角色/用户组展示名列表")


class AiWritingAssistRequest(BaseModel):
    """公告写作辅助请求。"""

    model_config = ConfigDict(extra="forbid")

    form_key: str = Field(min_length=1, max_length=64, description="已登记表单键，如 announcements.edit")
    mode: AiWritingAssistMode = Field(description="写作模式：draft / polish / rewrite / summarize")
    instruction: str = Field(default="", max_length=500, description="补充写作指令（最多 500 字）")
    current: AiWritingAssistCurrent = Field(default_factory=AiWritingAssistCurrent, description="当前草稿上下文")


class AiWritingAssistResponse(BaseModel):
    """公告写作辅助响应（绝不自动保存草稿）。"""

    content: dict[str, Any] = Field(description="通过公告富文本白名单校验的 Tiptap JSON 富文本正文")
    content_markdown: str = Field(description="对应 Markdown 文本")
    title_suggestion: str | None = Field(default=None, description="可选标题建议")
    summary_suggestion: str | None = Field(default=None, description="可选摘要建议")


__all__ = [
    "AI_CONTEXT_ROUTES",
    "AI_CONTEXT_ROUTE_LABELS",
    "AI_RELEASE_STALE_RESERVATIONS_TASK_NAME",
    "AiChatContext",
    "AiChatContextSelected",
    "AiChatStreamRequest",
    "AiConfirmationCardField",
    "AiConfirmationCardPayload",
    "AiConfirmationDataPart",
    "AiConfirmationDecision",
    "AiConfirmationOutcome",
    "AiConfirmationState",
    "AiContextDataPart",
    "AiContextRouteName",
    "AiContextSummaryPayload",
    "AiDailyUsageItem",
    "AiDataPart",
    "AiErrorDataPart",
    "AiErrorPayload",
    "AiFormFillRequest",
    "AiFormFillResponse",
    "AiKeySource",
    "AiKeyState",
    "AiListFilterRequest",
    "AiListFilterResponse",
    "AiModelUsageItem",
    "AiPromptVersionItem",
    "AiPromptVersionsResponse",
    "AiProviderCode",
    "AiProviderUsageItem",
    "AiRecordSummaryRequest",
    "AiRecordSummaryResponse",
    "AiRecordSummaryTarget",
    "AiReleaseStaleReservationsPayload",
    "AiScene",
    "AiSceneUsageItem",
    "AiUsageSummaryBucket",
    "AiWritingAssistCurrent",
    "AiWritingAssistMode",
    "AiWritingAssistRequest",
    "AiWritingAssistResponse",
    "AnalysisChatRequest",
    "AnalysisConversationRequest",
    "AnalysisWorkMode",
    "CancelAnalysisPlanResponse",
    "ConnectionTestResultKind",
    "CreateAiConversationResponse",
    "CreatePlatformAiModelRequest",
    "DatasetModelAccessLevel",
    "PlatformAiModelItem",
    "PlatformAiProviderItem",
    "PlatformAiProvidersResponse",
    "PlatformAiSceneRouteItem",
    "PlatformAiSceneRoutesResponse",
    "PlatformAiTenantUsageItem",
    "PlatformAiUsageResponse",
    "SaveAiConfirmationDecisionRequest",
    "SaveAiConfirmationDecisionResponse",
    "TenantAiKeyItem",
    "TenantAiSceneRouteItem",
    "TenantAiSettingsResponse",
    "TenantAiUsageResponse",
    "TenantAvailableAiModelItem",
    "TestAiConnectionRequest",
    "TestAiConnectionResponse",
    "UpdatePlatformAiModelRequest",
    "UpdatePlatformAiProviderRequest",
    "UpdatePlatformAiSceneRouteRequest",
    "UpdateTenantAiKeyRequest",
    "UpdateTenantAiSceneRouteRequest",
]
