"""AI 网关唯一模型出口：路由解析、核准供应商构造、外发脱敏、额度预留/结算、主备 1 次切换与安全测连（#121 / #122）。

架构守卫保证：全仓仅本文件允许导入 pydantic_ai.models.openai 与 pydantic_ai.providers.*。
不注册为 AI 工具：网关层负责所有模型出网管控，严禁暴露给 AI 智能体调用。
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Literal, cast
from uuid import UUID

import httpx2 as httpx
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import FinalResultEvent, ModelMessage, ModelResponse, ModelResponseStreamEvent
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.analysis import AnalysisTurn
from app.ai.autonomous import AutonomousDecisionTurn
from app.ai.budget import (
    BudgetReservationHandle,
    estimate_request_cost_cny,
    finalize_cny_budgets,
    reserve_cny_budgets,
)
from app.ai.dashboard_propose import DashboardProposeTurn
from app.ai.egress import filter_for_egress
from app.ai.metering import (
    calculate_cost_cny,
    classify_analysis_app_error,
    record_analysis_model_access,
    record_autonomous_task_usage_in_tx,
    record_model_call_and_daily_usage,
    sanitize_denied_reason,
    sanitize_source_ids,
)
from app.ai.providers import (
    APPROVED_PROVIDERS,
    EgressGuardBlockedError,
    build_provider_key_aad,
    create_guarded_httpx_client,
    resolve_provider_base_url,
)
from app.ai.quota import (
    SCENE_MAX_OUTPUT_TOKENS,
    estimate_request_tokens,
    release_platform_quota,
    reserve_platform_quota,
    settle_platform_quota,
)
from app.ai.rule_recommend import RuleRecommendTurn
from app.auth.tenant_audit import TenantAuditAction, TenantAuditActorType, TenantAuditOutcome, write_tenant_audit
from app.core.config_registry import (
    AI_AGENT_MODEL_TIMEOUT_CHAT_SECONDS_KEY,
    AI_AGENT_MODEL_TIMEOUT_FILTER_SECONDS_KEY,
    AI_AGENT_MODEL_TIMEOUT_LONG_SECONDS_KEY,
    DEFAULT_AI_MODEL_TIMEOUT_CHAT_SECONDS,
    DEFAULT_AI_MODEL_TIMEOUT_FILTER_SECONDS,
    DEFAULT_AI_MODEL_TIMEOUT_LONG_SECONDS,
)
from app.core.config_store import get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, SecretBoxDecryptError
from app.core.settings import AppEnv
from app.db.ai_enums import (
    AiKeySource,
    AiModelCallAttempt,
    AiModelCallOutcome,
    AiProviderCode,
    AiScene,
)
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider
from app.db.platform.plans import Plan
from app.db.platform.tenants import Tenant
from app.db.tenant.ai import AiConversation, AiTenantKey, AiTenantSceneRoute
from app.db.tenant.analysis import AnalysisCanvas, AnalysisDataset
from app.tenancy import TenantEnginePool, open_tenant_session

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS: Final[float] = 5.0
CONNECTION_TEST_READ_TIMEOUT_SECONDS: Final[float] = 10.0

type ConnectionTestResultKind = Literal[
    "ok",
    "auth_failed",
    "timeout",
    "rate_limited",
    "server_error",
    "model_not_found",
    "network_error",
]
type InnerModelBuilder = Callable[["ResolvedModelTarget", float], tuple[Model, httpx.AsyncClient | None]]


@dataclass(frozen=True, slots=True)
class ResolvedModelTarget:
    """已解析并解密密钥的单目标模型连接参数（内存短暂持有，严禁记录日志或序列化）。"""

    model_id: UUID
    provider_code: AiProviderCode
    model_name: str
    base_url: str
    api_key: str
    input_price_per_million: Decimal
    output_price_per_million: Decimal


@dataclass(frozen=True, slots=True)
class ResolvedSceneRoute:
    """按“租户场景覆盖 → 平台默认路由”解析后的完整主备路由快照。"""

    scene: AiScene
    key_source: AiKeySource
    prompt_version: str
    primary: ResolvedModelTarget
    backup: ResolvedModelTarget | None
    monthly_token_quota: int
    requests_per_user_per_minute: int
    model_timeout_seconds: int


@dataclass(frozen=True, slots=True)
class ConnectionTestResult:
    """安全测试连接结果：严禁回显上游响应正文。"""

    ok: bool
    result_kind: ConnectionTestResultKind
    latency_ms: int


def get_scene_model_timeout_seconds(scene: AiScene, *, tenant_id: UUID) -> int:
    """按场景从租户生效配置读取单次模型请求读超时（秒）。"""
    if scene in (AiScene.ASSISTANT_CHAT, AiScene.ANALYSIS_CHAT):
        raw = get_tenant_config_value(AI_AGENT_MODEL_TIMEOUT_CHAT_SECONDS_KEY, tenant_id)
        default = DEFAULT_AI_MODEL_TIMEOUT_CHAT_SECONDS
    elif scene in {AiScene.LIST_FILTER, AiScene.FORM_FILL}:
        raw = get_tenant_config_value(AI_AGENT_MODEL_TIMEOUT_FILTER_SECONDS_KEY, tenant_id)
        default = DEFAULT_AI_MODEL_TIMEOUT_FILTER_SECONDS
    else:
        # record_summary / announcement_draft 统一走长任务 45s 模型超时档位
        raw = get_tenant_config_value(AI_AGENT_MODEL_TIMEOUT_LONG_SECONDS_KEY, tenant_id)
        default = DEFAULT_AI_MODEL_TIMEOUT_LONG_SECONDS
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return default
    return raw


def _build_real_provider_model(
    target: ResolvedModelTarget,
    read_timeout_seconds: float,
    *,
    inner_transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[Model, httpx.AsyncClient]:
    """显式按核准地址与 EgressGuardTransport 构造 Pydantic AI OpenAIChatModel（不读任何默认地址或环境变量）。"""
    http_client = create_guarded_httpx_client(
        allowed_urls=(target.base_url,),
        read_timeout_seconds=read_timeout_seconds,
        connect_timeout_seconds=CONNECT_TIMEOUT_SECONDS,
        inner_transport=inner_transport,
    )
    if target.provider_code is AiProviderCode.DEEPSEEK:
        provider: DeepSeekProvider | OpenAIProvider = DeepSeekProvider(
            api_key=target.api_key,
            base_url=target.base_url,
            http_client=http_client,
        )
    else:
        # dashscope_cn（显式指定中国内地地址）与 dev_local 均使用 OpenAIProvider
        provider = OpenAIProvider(
            base_url=target.base_url,
            api_key=target.api_key,
            http_client=http_client,
        )
    # 禁用 OpenAI SDK 隐藏重试，由 GatewayModel 统一管控 429/5xx/超时主备 1 次切换与备切计量
    provider.client.max_retries = 0
    model = OpenAIChatModel(target.model_name, provider=provider)
    return model, http_client


def _classify_provider_error(exc: BaseException) -> tuple[AiModelCallOutcome, bool]:
    """归类上游模型异常并判定是否允许主备切换 1 次（仅超时/网络/429/5xx 允许切换；400/401/403/404 禁止切换）。"""
    if isinstance(exc, asyncio.CancelledError):
        return AiModelCallOutcome.CANCELLED, False
    if isinstance(exc, EgressGuardBlockedError):
        return AiModelCallOutcome.NETWORK, False
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return AiModelCallOutcome.TIMEOUT, True
    if isinstance(exc, (httpx.ConnectError, httpx.NetworkError, httpx.RemoteProtocolError)):
        return AiModelCallOutcome.NETWORK, True
    if isinstance(exc, ModelHTTPError):
        status = exc.status_code
        if status == 429:
            return AiModelCallOutcome.RATE_LIMITED, True
        if 500 <= status <= 599:
            return AiModelCallOutcome.SERVER_ERROR, True
        if status in {401, 403}:
            return AiModelCallOutcome.AUTH_FAILED, False
        if status in {400, 404, 422}:
            return AiModelCallOutcome.BAD_REQUEST, False
        return AiModelCallOutcome.SERVER_ERROR, False
    return AiModelCallOutcome.NETWORK, False


def _unavailable_error(reason: str = "upstream_failed", message: str = "AI 服务暂时不可用，请稍后重试") -> AppError:
    return AppError(ErrorCode.AI_UNAVAILABLE, message, detail={"reason": reason})


async def _await_shielded_settlement(coro: Coroutine[Any, Any, None]) -> None:
    """保护已获取真实模型响应后的账务结算短事务：即使外层收到 CancelledError 也确保完整落账一次，再向上传递取消。"""
    settlement_task = asyncio.ensure_future(coro)
    cancelled_exc: asyncio.CancelledError | None = None
    while not settlement_task.done():
        try:
            await asyncio.shield(settlement_task)
        except asyncio.CancelledError as exc:
            cancelled_exc = exc
    settlement_task.result()
    if cancelled_exc is not None:
        raise cancelled_exc


async def resolve_scene_route(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    scene: AiScene,
    app_env: AppEnv,
    secret_box: SecretBox,
    allow_backup_only: bool = False,
) -> ResolvedSceneRoute:
    """按“租户场景覆盖 → 平台默认路由”解析主备模型、密钥与租户套餐额度上限。"""
    plan_row = (
        await platform_session.execute(
            select(Plan.ai_monthly_token_quota, Plan.ai_requests_per_user_per_minute)
            .join(Tenant, Tenant.plan_id == Plan.id)
            .where(Tenant.id == tenant_id)
        )
    ).one_or_none()
    if plan_row is None:
        raise _unavailable_error("route_not_configured", "无法读取租户套餐 AI 配额")
    monthly_quota = int(plan_row[0])
    rpm_limit = int(plan_row[1])

    tenant_route = await tenant_session.get(AiTenantSceneRoute, scene)
    if tenant_route is not None:
        key_source = tenant_route.key_source
        primary_model_id = tenant_route.primary_model_id
        backup_model_id = tenant_route.backup_model_id
        prompt_version = tenant_route.prompt_version
    else:
        platform_route = await platform_session.get(AiPlatformSceneRoute, scene)
        if platform_route is None:
            raise _unavailable_error("route_not_configured", "当前 AI 场景尚未配置模型路由，请联系管理员")
        key_source = AiKeySource.PLATFORM
        primary_model_id = platform_route.primary_model_id
        backup_model_id = platform_route.backup_model_id
        prompt_version = platform_route.prompt_version

    model_ids = [primary_model_id] + ([backup_model_id] if backup_model_id is not None else [])
    models_by_id = {
        m.id: m
        for m in (await platform_session.execute(select(AiModel).where(AiModel.id.in_(model_ids)))).scalars().all()
    }
    primary_model = models_by_id.get(primary_model_id)
    backup_model = models_by_id.get(backup_model_id) if backup_model_id is not None else None
    if backup_model is not None and not backup_model.enabled:
        backup_model = None
    if primary_model is None or not primary_model.enabled:
        if allow_backup_only and backup_model is not None:
            primary_model = backup_model
            backup_model = None
        else:
            raise _unavailable_error("provider_disabled", "该场景主用 AI 模型已停用或不存在")

    provider_codes = {primary_model.provider_code}
    if backup_model is not None:
        provider_codes.add(backup_model.provider_code)

    providers_by_code = {
        p.provider_code: p
        for p in (
            await platform_session.execute(select(AiProvider).where(AiProvider.provider_code.in_(provider_codes)))
        )
        .scalars()
        .all()
    }
    tenant_keys_by_code: dict[AiProviderCode, AiTenantKey] = {}
    if key_source is AiKeySource.TENANT:
        tenant_keys_by_code = {
            k.provider_code: k
            for k in (
                await tenant_session.execute(select(AiTenantKey).where(AiTenantKey.provider_code.in_(provider_codes)))
            )
            .scalars()
            .all()
        }

    def _resolve_target(model_row: AiModel, *, is_primary: bool) -> ResolvedModelTarget | None:
        spec = APPROVED_PROVIDERS.get(model_row.provider_code)
        if spec is None or (spec.dev_only and app_env is not AppEnv.DEVELOPMENT):
            if is_primary:
                raise _unavailable_error("provider_disabled", "当前环境不允许使用该 AI 供应商")
            return None
        provider_row = providers_by_code.get(model_row.provider_code)
        if provider_row is None or not provider_row.enabled:
            if is_primary:
                raise _unavailable_error("provider_disabled", "该场景关联的 AI 供应商尚未启用")
            return None

        base_url = resolve_provider_base_url(
            model_row.provider_code,
            dev_base_url=provider_row.dev_base_url,
            app_env=app_env,
        )

        if key_source is AiKeySource.TENANT:
            if model_row.provider_code is AiProviderCode.DEV_LOCAL:
                if is_primary:
                    raise _unavailable_error("tenant_key_missing", "租户自有密钥不可绑定开发测试用模型")
                return None
            t_key = tenant_keys_by_code.get(model_row.provider_code)
            if t_key is None:
                if is_primary:
                    raise _unavailable_error("tenant_key_missing", "本租户尚未配置该供应商的自有 API 密钥")
                return None
            try:
                api_key = secret_box.decrypt(
                    t_key.api_key_ciphertext,
                    aad=build_provider_key_aad(model_row.provider_code, tenant_id=tenant_id),
                )
            except SecretBoxDecryptError:
                if is_primary:
                    raise _unavailable_error("tenant_key_missing", "租户 API 密钥无法解密，请重新配置") from None
                return None
        else:
            if provider_row.api_key_ciphertext is None:
                if is_primary:
                    raise _unavailable_error("provider_disabled", "平台尚未为该 AI 供应商配置 API 密钥")
                return None
            try:
                api_key = secret_box.decrypt(
                    provider_row.api_key_ciphertext,
                    aad=build_provider_key_aad(model_row.provider_code, tenant_id=None),
                )
            except SecretBoxDecryptError:
                if is_primary:
                    raise _unavailable_error("provider_disabled", "平台 AI 供应商密钥无法解密，请重新配置") from None
                return None

        return ResolvedModelTarget(
            model_id=model_row.id,
            provider_code=model_row.provider_code,
            model_name=model_row.model_name,
            base_url=base_url,
            api_key=api_key,
            input_price_per_million=model_row.input_price_per_million,
            output_price_per_million=model_row.output_price_per_million,
        )

    primary_target = _resolve_target(primary_model, is_primary=True)
    assert primary_target is not None
    backup_target = _resolve_target(backup_model, is_primary=False) if backup_model is not None else None

    timeout_seconds = get_scene_model_timeout_seconds(scene, tenant_id=tenant_id)
    return ResolvedSceneRoute(
        scene=scene,
        key_source=key_source,
        prompt_version=prompt_version,
        primary=primary_target,
        backup=backup_target,
        monthly_token_quota=monthly_quota,
        requests_per_user_per_minute=rpm_limit,
        model_timeout_seconds=timeout_seconds,
    )


class _GatewayStreamedResponse(StreamedResponse):
    """包装内层供应商流式响应：将预读的首块事件无缝回放，并在首块后出错时禁止备切且准确结算计量。"""

    def __init__(
        self,
        *,
        inner: StreamedResponse,
        inner_iter: AsyncIterator[ModelResponseStreamEvent],
        has_first_event: bool,
        first_event: ModelResponseStreamEvent | None,
        on_midstream_error: Callable[[BaseException], Any],
    ) -> None:
        self._inner = inner
        self._inner_iter = inner_iter
        self._has_first_event = has_first_event
        self._first_event = first_event
        self._on_midstream_error = on_midstream_error
        self._stream_error: BaseException | None = None
        super().__init__(model_request_parameters=inner.model_request_parameters)

    @property
    def stream_error(self) -> BaseException | None:
        return self._stream_error

    async def _get_event_iterator(self) -> AsyncIterator[ModelResponseStreamEvent]:
        async for event in self._inner._get_event_iterator():
            yield event

    def __aiter__(self) -> AsyncIterator[ModelResponseStreamEvent]:
        async def _gen() -> AsyncIterator[ModelResponseStreamEvent]:
            if self._has_first_event and self._first_event is not None:
                evt = self._first_event
                self._first_event = None
                self._has_first_event = False
                yield evt
            try:
                async for event in self._inner_iter:
                    yield event
            except Exception as exc:
                self._stream_error = exc
                await self._on_midstream_error(exc)
                raise _unavailable_error("upstream_failed") from None

        return _gen()

    def get(self) -> ModelResponse:
        return self._inner.get()

    @property
    def final_result_event(self) -> FinalResultEvent | None:
        return self._inner.final_result_event

    @final_result_event.setter
    def final_result_event(self, value: FinalResultEvent | None) -> None:
        if hasattr(self, "_inner"):
            self._inner.final_result_event = value

    @property
    def usage(self) -> RequestUsage:
        return self._inner.usage

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    @property
    def provider_name(self) -> str | None:
        return self._inner.provider_name

    @property
    def provider_url(self) -> str | None:
        return self._inner.provider_url

    @property
    def timestamp(self) -> datetime:
        return self._inner.timestamp

    async def cancel(self) -> None:
        await self._inner.cancel()


class GatewayModel(Model):
    """Pydantic AI Model 子类：统一承载外发过滤脱敏、平台额度预留结算、主备 1 次切换与计量。"""

    def __init__(
        self,
        *,
        route: ResolvedSceneRoute,
        platform_session_factory: async_sessionmaker[AsyncSession],
        tenant_id: UUID,
        account_id: UUID,
        employee_id: UUID,
        run_id: UUID,
        conversation_id: UUID | None = None,
        canvas_id: UUID | None = None,
        project_id: UUID | None = None,
        project_ids: Sequence[UUID] = (),
        task_id: UUID | None = None,
        access_scope: (
            Literal["analysis_chat", "autonomous_explore", "proactive_insight", "rule_recommend", "dashboard_propose"]
            | None
        ) = None,
        source_ids: Sequence[str] = (),
        engine_pool: TenantEnginePool | None = None,
        clock: Callable[[], datetime] | None = None,
        inner_model_builder: InnerModelBuilder | None = None,
        inner_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__()
        self._route = route
        self.analysis: AnalysisTurn | AutonomousDecisionTurn | RuleRecommendTurn | DashboardProposeTurn | None = None
        self._platform_session_factory = platform_session_factory
        self._tenant_id = tenant_id
        self._account_id = account_id
        self._employee_id = employee_id
        self._run_id = run_id
        self._conversation_id = conversation_id
        self._canvas_id = canvas_id
        merged_pids = list(project_ids)
        if project_id is not None:
            merged_pids.append(project_id)
        self._explicit_project_ids: tuple[UUID, ...] = tuple(sorted(set(merged_pids)))
        self._task_id = task_id
        self._access_scope = access_scope
        self._source_ids: tuple[str, ...] = tuple(sanitize_source_ids(source_ids))
        self._engine_pool = engine_pool
        self._clock = clock or (lambda: datetime.now(UTC))
        self._inner_model_builder = inner_model_builder
        self._inner_transport = inner_transport

    def _resolved_access_scope(
        self,
    ) -> Literal["analysis_chat", "autonomous_explore", "proactive_insight", "rule_recommend", "dashboard_propose"]:
        if self._access_scope is not None:
            return self._access_scope
        if isinstance(self.analysis, DashboardProposeTurn):
            return "dashboard_propose"
        if isinstance(self.analysis, RuleRecommendTurn):
            return "rule_recommend"
        if isinstance(self.analysis, AutonomousDecisionTurn):
            return "proactive_insight" if self.analysis.context.mode == "proactive_insight" else "autonomous_explore"
        return "analysis_chat"

    @staticmethod
    def _audit_nonneg_int(audit: dict[str, int | str], key: str) -> int:
        raw = audit.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            return raw
        return 0

    async def _record_preflight_block(self, exc: AppError) -> None:
        """平台额度预留失败等调用前拦截事件：写入统一模型访问记录与审计（零外发，不计入网关计费流水）。"""
        if self.analysis is None:
            return
        now = self._clock()
        recheck_result, denied_reason = classify_analysis_app_error(exc, is_fallback=False)
        access_scope = self._resolved_access_scope()
        target = self._route.primary
        audit_detail: dict[str, int | str | bool] = {
            "run_id": str(self._run_id),
            "request_no": 0,
            "attempt": "preflight",
            "provider": target.provider_code.value,
            "model_id": str(target.model_id),
            "payload_bytes": 0,
            "catalog_count": 0,
            "fact_count": 0,
            "group_count": 0,
            "sample_row_count": 0,
            "issue_count": 0,
            "reservation_id": "",
            "status": "blocked",
            "effective_model_access_level": "none",
            "access_scope": access_scope,
            "recheck_result": recheck_result,
            "denied_reason": denied_reason,
            "dispatched_to_provider": False,
        }
        if self._canvas_id is not None:
            audit_detail["canvas_id"] = str(self._canvas_id)
        if self._task_id is not None:
            audit_detail["task_id"] = str(self._task_id)
        async with self._platform_session_factory() as p_sess:
            async with open_tenant_session(
                self._tenant_id,
                platform_session=p_sess,
                engine_pool=self._engine_pool,
                now=now,
            ) as t_sess:
                await record_analysis_model_access(
                    t_sess,
                    run_id=self._run_id,
                    scene=self._route.scene.value,
                    access_scope=access_scope,
                    canvas_id=self._canvas_id,
                    task_id=self._task_id,
                    conversation_id=self._conversation_id,
                    account_id=self._account_id,
                    employee_id=self._employee_id,
                    attempt="preflight",
                    request_no=0,
                    provider_code=target.provider_code.value,
                    model_id=target.model_id,
                    model_name=target.model_name,
                    key_source=self._route.key_source.value,
                    effective_model_access_level="none",
                    source_ids=self._source_ids,
                    dispatched_to_provider=False,
                    outcome="blocked",
                    recheck_result=recheck_result,
                    denied_reason=denied_reason,
                    now=now,
                )
                await write_tenant_audit(
                    t_sess,
                    action=TenantAuditAction.AI_ANALYSIS_EGRESS,
                    actor_type=TenantAuditActorType.ACCOUNT,
                    actor_account_id=self._account_id,
                    actor_employee_id=self._employee_id,
                    target_type="ai_run",
                    target_id=self._run_id,
                    outcome=TenantAuditOutcome.DENIED,
                    denied_reason=denied_reason,
                    detail=audit_detail,
                )
                await t_sess.commit()
            await p_sess.rollback()

    @property
    def route(self) -> ResolvedSceneRoute:
        return self._route

    @property
    def model_name(self) -> str:
        return self._route.primary.model_name

    @property
    def system(self) -> str:
        return f"gateway:{self._route.primary.provider_code.value}"

    def _prepare_egress(
        self, messages: list[ModelMessage], settings: ModelSettings | None, params: ModelRequestParameters
    ) -> tuple[list[ModelMessage], ModelSettings, ModelRequestParameters, int]:
        scene = self._route.scene
        schema_chars = 0
        if scene is AiScene.ANALYSIS_CHAT:
            if self.analysis is None:
                raise AppError(ErrorCode.AI_UNAVAILABLE, "分析缺少授权上下文")
            messages, params, schema_chars = self.analysis.assemble(self._route.prompt_version, params)
            settings = None
        else:
            messages = filter_for_egress(scene, messages)
        return (
            messages,
            self._effective_settings(settings),
            params,
            estimate_request_tokens(scene, messages) + (schema_chars + 1) // 2,
        )

    def _effective_settings(self, model_settings: ModelSettings | None) -> ModelSettings:
        merged: dict[str, Any] = dict(model_settings) if model_settings is not None else {}
        scene_max = SCENE_MAX_OUTPUT_TOKENS[self._route.scene]
        existing_max = merged.get("max_tokens")
        if not isinstance(existing_max, int) or existing_max > scene_max or existing_max <= 0:
            merged["max_tokens"] = scene_max
        merged["timeout"] = float(self._route.model_timeout_seconds)
        return cast(ModelSettings, merged)

    def _construct_inner(self, target: ResolvedModelTarget) -> tuple[Model, httpx.AsyncClient | None]:
        if self._inner_model_builder is not None:
            return self._inner_model_builder(target, float(self._route.model_timeout_seconds))
        return _build_real_provider_model(
            target,
            float(self._route.model_timeout_seconds),
            inner_transport=self._inner_transport,
        )

    async def _reserve_all_quotas(
        self, estimated_tokens: int
    ) -> tuple[UUID | None, tuple[BudgetReservationHandle, ...]]:
        """同时原子预留租户项目/单用户月度 CNY 预算与平台月度 Token 额度，任一失败均零悬挂预留。

        权威项目归属防绕过：除显式服务端传入的 project_ids 外，凡绑定画布、分析会话或数据集 source_ids
        均从租户库实时查询权威 `project_id`，禁止不可信或空缺 `project_id` 漏算项目预算。
        """
        now = self._clock()
        est_cost = estimate_request_cost_cny(
            scene=self._route.scene,
            estimated_total_tokens=estimated_tokens,
            primary_input_price_per_million=self._route.primary.input_price_per_million,
            primary_output_price_per_million=self._route.primary.output_price_per_million,
            backup_input_price_per_million=(
                self._route.backup.input_price_per_million if self._route.backup is not None else None
            ),
            backup_output_price_per_million=(
                self._route.backup.output_price_per_million if self._route.backup is not None else None
            ),
        )
        authoritative_pids: set[UUID] = set(self._explicit_project_ids)
        source_ds_ids: list[UUID] = []
        for token in self._source_ids:
            if token.startswith("dataset:"):
                with contextlib.suppress(ValueError):
                    source_ds_ids.append(UUID(token[8:]))

        budget_handles: tuple[BudgetReservationHandle, ...] = ()
        async with self._platform_session_factory() as p_sess:
            async with open_tenant_session(
                self._tenant_id,
                platform_session=p_sess,
                engine_pool=self._engine_pool,
                now=now,
            ) as t_sess:
                effective_canvas_id = self._canvas_id
                if effective_canvas_id is None and self._conversation_id is not None:
                    effective_canvas_id = await t_sess.scalar(
                        select(AiConversation.canvas_id).where(AiConversation.id == self._conversation_id)
                    )
                if effective_canvas_id is not None:
                    canvas_pid = await t_sess.scalar(
                        select(AnalysisCanvas.project_id).where(AnalysisCanvas.id == effective_canvas_id)
                    )
                    if canvas_pid is not None:
                        authoritative_pids.add(canvas_pid)
                if source_ds_ids:
                    ds_pids = (
                        await t_sess.scalars(
                            select(AnalysisDataset.project_id)
                            .where(
                                AnalysisDataset.id.in_(source_ds_ids),
                                AnalysisDataset.project_id.is_not(None),
                            )
                            .distinct()
                        )
                    ).all()
                    for dpid in ds_pids:
                        if dpid is not None:
                            authoritative_pids.add(dpid)
                resolved_project_ids = tuple(sorted(authoritative_pids))
                budget_handles = await reserve_cny_budgets(
                    t_sess,
                    account_id=self._account_id,
                    employee_id=self._employee_id,
                    run_id=self._run_id,
                    project_ids=resolved_project_ids,
                    estimated_cost_cny=est_cost,
                    now=now,
                )
                await t_sess.commit()
            await p_sess.rollback()

        if self._route.key_source is not AiKeySource.PLATFORM:
            return None, budget_handles

        try:
            async with self._platform_session_factory() as p_sess, p_sess.begin():
                plat_res = await reserve_platform_quota(
                    p_sess,
                    tenant_id=self._tenant_id,
                    account_id=self._account_id,
                    run_id=self._run_id,
                    scene=self._route.scene,
                    estimated_tokens=estimated_tokens,
                    monthly_quota=self._route.monthly_token_quota,
                    now=now,
                )
            return plat_res, budget_handles
        except BaseException:
            if budget_handles:

                async def _release_tenant_budgets() -> None:
                    async with self._platform_session_factory() as cleanup_ps:
                        async with open_tenant_session(
                            self._tenant_id,
                            platform_session=cleanup_ps,
                            engine_pool=self._engine_pool,
                            now=now,
                        ) as cleanup_ts:
                            await finalize_cny_budgets(
                                cleanup_ts,
                                platform_session=cleanup_ps,
                                tenant_id=self._tenant_id,
                                account_id=self._account_id,
                                employee_id=self._employee_id,
                                reservation_handles=budget_handles,
                                actual_cost_cny=Decimal("0"),
                                settle=False,
                                now=now,
                            )
                            await cleanup_ts.commit()
                        await cleanup_ps.rollback()

                with contextlib.suppress(Exception):
                    await _await_shielded_settlement(_release_tenant_budgets())
            raise

    async def _finalize_call(
        self,
        *,
        reservation_id: UUID | None,
        budget_reservations: Sequence[BudgetReservationHandle] = (),
        target: ResolvedModelTarget,
        attempt: AiModelCallAttempt,
        outcome: AiModelCallOutcome,
        input_tokens: int,
        output_tokens: int,
        latency_ms: int,
        settle_reservation: bool,
        release_reservation: bool,
        total_calls_for_quota: int = 1,
        fallback_count_for_quota: int = 0,
        dispatched_to_provider: bool = True,
        recheck_result: str | None = None,
        denied_reason: str | None = None,
    ) -> None:
        now = self._clock()
        cost = calculate_cost_cny(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            input_price_per_million=target.input_price_per_million,
            output_price_per_million=target.output_price_per_million,
        )
        async with self._platform_session_factory() as p_sess:
            try:
                async with open_tenant_session(
                    self._tenant_id,
                    platform_session=p_sess,
                    engine_pool=self._engine_pool,
                    now=now,
                ) as t_sess:
                    await record_model_call_and_daily_usage(
                        platform_session=p_sess,
                        tenant_session=t_sess,
                        tenant_id=self._tenant_id,
                        run_id=self._run_id,
                        conversation_id=self._conversation_id,
                        account_id=self._account_id,
                        employee_id=self._employee_id,
                        scene=self._route.scene,
                        provider_code=target.provider_code,
                        model_name=target.model_name,
                        attempt=attempt,
                        key_source=self._route.key_source,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        cost_cny=cost,
                        latency_ms=latency_ms,
                        outcome=outcome,
                        now=now,
                    )
                    if self.analysis is not None:
                        ok = outcome is AiModelCallOutcome.OK
                        if ok and isinstance(
                            self.analysis,
                            (AutonomousDecisionTurn, RuleRecommendTurn, DashboardProposeTurn),
                        ):
                            self.analysis.record_call_result(
                                model_id=target.model_id,
                                model_name=target.model_name,
                                provider_code=target.provider_code.value,
                                attempt=attempt.value,
                                input_tokens=input_tokens,
                                output_tokens=output_tokens,
                                cost_cny=cost,
                                latency_ms=latency_ms,
                            )
                        effective_recheck = recheck_result or (
                            "passed"
                            if ok
                            else "cancelled"
                            if outcome is AiModelCallOutcome.CANCELLED
                            else "denied_auth"
                            if outcome is AiModelCallOutcome.AUTH_FAILED and not dispatched_to_provider
                            else "upstream_failed"
                        )
                        actual_dispatched = bool(dispatched_to_provider) and effective_recheck not in {
                            "denied_auth",
                            "denied_tier",
                            "denied_budget",
                            "denied_quota",
                            "denied_stale",
                            "fallback_denied",
                        }
                        safe_denied = None if ok else sanitize_denied_reason(denied_reason, default=outcome.value)
                        raw_eff_level = self.analysis.effective_model_access_level or (
                            str(self.analysis.audit.get("effective_model_access_level"))
                            if isinstance(self.analysis.audit.get("effective_model_access_level"), str)
                            else "none"
                        )
                        eff_level_out = raw_eff_level if actual_dispatched else "none"
                        req_no = self._audit_nonneg_int(self.analysis.audit, "request_no")
                        p_bytes = (
                            self._audit_nonneg_int(self.analysis.audit, "payload_bytes") if actual_dispatched else 0
                        )
                        cat_cnt = (
                            self._audit_nonneg_int(self.analysis.audit, "catalog_count") if actual_dispatched else 0
                        )
                        fact_cnt = self._audit_nonneg_int(self.analysis.audit, "fact_count") if actual_dispatched else 0
                        grp_cnt = self._audit_nonneg_int(self.analysis.audit, "group_count") if actual_dispatched else 0
                        smp_cnt = (
                            self._audit_nonneg_int(self.analysis.audit, "sample_row_count") if actual_dispatched else 0
                        )
                        issue_cnt = self._audit_nonneg_int(self.analysis.audit, "issue_count")
                        access_scope = self._resolved_access_scope()
                        await record_analysis_model_access(
                            t_sess,
                            run_id=self._run_id,
                            scene=self._route.scene.value,
                            access_scope=access_scope,
                            canvas_id=self._canvas_id,
                            task_id=self._task_id,
                            conversation_id=self._conversation_id,
                            account_id=self._account_id,
                            employee_id=self._employee_id,
                            attempt=attempt.value,
                            request_no=req_no,
                            provider_code=target.provider_code.value,
                            model_id=target.model_id,
                            model_name=target.model_name,
                            key_source=self._route.key_source.value,
                            effective_model_access_level=eff_level_out,
                            source_ids=self._source_ids,
                            payload_bytes=p_bytes,
                            catalog_count=cat_cnt,
                            group_count=grp_cnt,
                            sample_row_count=smp_cnt,
                            input_tokens=input_tokens if actual_dispatched else 0,
                            output_tokens=output_tokens if actual_dispatched else 0,
                            cost_cny=cost if actual_dispatched else Decimal("0"),
                            latency_ms=latency_ms if actual_dispatched else 0,
                            dispatched_to_provider=actual_dispatched,
                            outcome=outcome.value,
                            recheck_result=effective_recheck,
                            denied_reason=safe_denied,
                            now=now,
                        )
                        if (
                            self._task_id is not None
                            and actual_dispatched
                            and access_scope in {"autonomous_explore", "proactive_insight"}
                            and (input_tokens + output_tokens > 0 or cost > Decimal("0"))
                        ):
                            await record_autonomous_task_usage_in_tx(
                                t_sess,
                                idempotency_key=f"{self._run_id}:{req_no}:{attempt.value}",
                                task_id=self._task_id,
                                run_id=self._run_id,
                                canvas_id=self._canvas_id,
                                account_id=self._account_id,
                                employee_id=self._employee_id,
                                access_scope=access_scope,
                                input_tokens=input_tokens,
                                output_tokens=output_tokens,
                                cost_cny=cost,
                                now=now,
                            )
                        egress_detail: dict[str, int | str | bool] = {
                            "run_id": str(self._run_id),
                            "request_no": req_no,
                            "attempt": attempt.value,
                            "provider": target.provider_code.value,
                            "model_id": str(target.model_id),
                            "payload_bytes": p_bytes,
                            "catalog_count": cat_cnt,
                            "fact_count": fact_cnt,
                            "group_count": grp_cnt,
                            "sample_row_count": smp_cnt,
                            "issue_count": issue_cnt,
                            "reservation_id": str(reservation_id) if reservation_id else "",
                            "status": outcome.value,
                            "effective_model_access_level": eff_level_out,
                            "access_scope": access_scope,
                            "recheck_result": effective_recheck,
                            "dispatched_to_provider": actual_dispatched,
                        }
                        if self._canvas_id is not None:
                            egress_detail["canvas_id"] = str(self._canvas_id)
                        if self._task_id is not None:
                            egress_detail["task_id"] = str(self._task_id)
                        if safe_denied is not None:
                            egress_detail["denied_reason"] = safe_denied
                        await write_tenant_audit(
                            t_sess,
                            action=TenantAuditAction.AI_ANALYSIS_EGRESS,
                            actor_type=TenantAuditActorType.ACCOUNT,
                            actor_account_id=self._account_id,
                            actor_employee_id=self._employee_id,
                            target_type="ai_run",
                            target_id=self._run_id,
                            outcome=TenantAuditOutcome.ALLOWED if ok else TenantAuditOutcome.DENIED,
                            denied_reason=safe_denied,
                            detail=egress_detail,
                        )
                    if settle_reservation or release_reservation:
                        await finalize_cny_budgets(
                            t_sess,
                            platform_session=p_sess,
                            tenant_id=self._tenant_id,
                            account_id=self._account_id,
                            employee_id=self._employee_id,
                            reservation_handles=budget_reservations,
                            actual_cost_cny=cost,
                            settle=settle_reservation,
                            now=now,
                        )
                    if reservation_id is not None:
                        if settle_reservation:
                            await settle_platform_quota(
                                p_sess,
                                reservation_id=reservation_id,
                                actual_tokens=input_tokens + output_tokens,
                                cost_cny=cost,
                                call_count=total_calls_for_quota,
                                fallback_count=fallback_count_for_quota,
                                now=now,
                            )
                        elif release_reservation:
                            await release_platform_quota(
                                p_sess,
                                reservation_id=reservation_id,
                                actual_tokens=input_tokens + output_tokens,
                                cost_cny=cost,
                                call_count=total_calls_for_quota,
                                fallback_count=fallback_count_for_quota,
                                now=now,
                            )
                    await t_sess.commit()
                    await p_sess.commit()
            except Exception:
                await p_sess.rollback()
                # 兜底确保平台与租户 CNY 预算预留绝不悬挂
                if budget_reservations and (settle_reservation or release_reservation):
                    with contextlib.suppress(Exception):
                        async with self._platform_session_factory() as fallback_bps:
                            async with open_tenant_session(
                                self._tenant_id,
                                platform_session=fallback_bps,
                                engine_pool=self._engine_pool,
                                now=now,
                            ) as fallback_bts:
                                await finalize_cny_budgets(
                                    fallback_bts,
                                    platform_session=fallback_bps,
                                    tenant_id=self._tenant_id,
                                    account_id=self._account_id,
                                    employee_id=self._employee_id,
                                    reservation_handles=budget_reservations,
                                    actual_cost_cny=cost,
                                    settle=settle_reservation,
                                    now=now,
                                )
                                await fallback_bts.commit()
                            await fallback_bps.rollback()
                if reservation_id is not None and (settle_reservation or release_reservation):
                    async with self._platform_session_factory() as fallback_ps, fallback_ps.begin():
                        if settle_reservation:
                            await settle_platform_quota(
                                fallback_ps,
                                reservation_id=reservation_id,
                                actual_tokens=input_tokens + output_tokens,
                                cost_cny=cost,
                                call_count=total_calls_for_quota,
                                fallback_count=fallback_count_for_quota,
                                now=now,
                            )
                        else:
                            await release_platform_quota(
                                fallback_ps,
                                reservation_id=reservation_id,
                                actual_tokens=input_tokens + output_tokens,
                                cost_cny=cost,
                                call_count=total_calls_for_quota,
                                fallback_count=fallback_count_for_quota,
                                now=now,
                            )
                raise

    async def _authorize_analysis_target(self, target: ResolvedModelTarget, attempt: AiModelCallAttempt) -> None:
        if self.analysis is None:
            return
        await self.analysis.check()
        if self.analysis.authorize_target is not None:
            # 每次重验前先将档位与已用模型重置，防止备选模型重验被拒时审计残留主模型的旧状态。
            self.analysis.effective_model_access_level = None
            self.analysis.used_model_id = None
            self.analysis.audit["effective_model_access_level"] = "none"
            effective_level, used_model_id = await self.analysis.authorize_target(
                target.model_id,
                target.model_name,
                target.provider_code.value,
                attempt is AiModelCallAttempt.FALLBACK,
            )
            self.analysis.effective_model_access_level = effective_level
            self.analysis.used_model_id = used_model_id
            self.analysis.audit["effective_model_access_level"] = effective_level
        else:
            self.analysis.used_model_id = target.model_id

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        filtered_messages, effective_settings, model_request_parameters, est_tokens = self._prepare_egress(
            messages, model_settings, model_request_parameters
        )
        try:
            reservation_id, budget_reservations = await self._reserve_all_quotas(est_tokens)
        except AppError as exc:
            await self._record_preflight_block(exc)
            raise

        attempts: list[tuple[AiModelCallAttempt, ResolvedModelTarget]] = [
            (AiModelCallAttempt.PRIMARY, self._route.primary),
        ]
        if self._route.backup is not None:
            attempts.append((AiModelCallAttempt.FALLBACK, self._route.backup))

        for idx, (attempt, target) in enumerate(attempts):
            has_next = idx + 1 < len(attempts)
            start_mono = time.perf_counter()
            inner_model, http_client = self._construct_inner(target)
            dispatched = False
            try:
                await self._authorize_analysis_target(target, attempt)
                dispatched = True
                response = await inner_model.request(
                    filtered_messages,
                    effective_settings,
                    model_request_parameters,
                )
            except asyncio.CancelledError:
                if http_client is not None:
                    with contextlib.suppress(Exception):
                        await http_client.aclose()
                latency_ms = int((time.perf_counter() - start_mono) * 1000)
                with contextlib.suppress(Exception):
                    await _await_shielded_settlement(
                        self._finalize_call(
                            reservation_id=reservation_id,
                            budget_reservations=budget_reservations,
                            target=target,
                            attempt=attempt,
                            outcome=AiModelCallOutcome.CANCELLED,
                            input_tokens=0,
                            output_tokens=0,
                            latency_ms=latency_ms,
                            settle_reservation=False,
                            release_reservation=True,
                            total_calls_for_quota=idx + 1,
                            fallback_count_for_quota=1 if attempt is AiModelCallAttempt.FALLBACK else 0,
                            dispatched_to_provider=dispatched,
                            recheck_result="cancelled",
                            denied_reason="cancelled",
                        )
                    )
                raise
            except AppError as exc:
                if http_client is not None:
                    with contextlib.suppress(Exception):
                        await http_client.aclose()
                # 权限撤销、会话失效或主备模型四档重验不通过时立即停止发送，绝不降级乱发或切备选绕过。
                latency_ms = int((time.perf_counter() - start_mono) * 1000)
                recheck_res, denied_code = classify_analysis_app_error(
                    exc,
                    is_fallback=(attempt is AiModelCallAttempt.FALLBACK),
                )
                await self._finalize_call(
                    reservation_id=reservation_id,
                    budget_reservations=budget_reservations,
                    target=target,
                    attempt=attempt,
                    outcome=AiModelCallOutcome.AUTH_FAILED,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=latency_ms,
                    settle_reservation=False,
                    release_reservation=True,
                    total_calls_for_quota=idx + 1,
                    fallback_count_for_quota=1 if attempt is AiModelCallAttempt.FALLBACK else 0,
                    dispatched_to_provider=False,
                    recheck_result=recheck_res,
                    denied_reason=denied_code,
                )
                raise
            except Exception as exc:
                if http_client is not None:
                    with contextlib.suppress(Exception):
                        await http_client.aclose()
                latency_ms = int((time.perf_counter() - start_mono) * 1000)
                outcome, retryable = _classify_provider_error(exc)
                logger.warning(
                    "AI 供应商请求失败",
                    extra={
                        "scene": self._route.scene.value,
                        "provider_code": target.provider_code.value,
                        "model_name": target.model_name,
                        "attempt": attempt.value,
                        "outcome": outcome.value,
                        "retryable": retryable,
                        "error_type": type(exc).__name__,
                    },
                )
                should_fallback = retryable and has_next
                await self._finalize_call(
                    reservation_id=reservation_id,
                    budget_reservations=budget_reservations,
                    target=target,
                    attempt=attempt,
                    outcome=outcome,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=latency_ms,
                    settle_reservation=False,
                    release_reservation=not should_fallback,
                    total_calls_for_quota=idx + 1,
                    fallback_count_for_quota=1 if attempt is AiModelCallAttempt.FALLBACK else 0,
                    dispatched_to_provider=dispatched,
                    recheck_result="upstream_failed",
                    denied_reason=outcome.value,
                )
                if should_fallback:
                    continue
                raise _unavailable_error("upstream_failed") from None

            # 已拿到真实响应：将受保护结算作为紧随响应的第一个 await，
            # 脱离上游失败/重试/零释放捕获块，确保清理或结算期间任何取消/异常绝不触发零结算或重发备选。
            latency_ms = int((time.perf_counter() - start_mono) * 1000)
            in_tok = int(response.usage.input_tokens or 0)
            out_tok = int(response.usage.output_tokens or 0)
            try:
                await _await_shielded_settlement(
                    self._finalize_call(
                        reservation_id=reservation_id,
                        budget_reservations=budget_reservations,
                        target=target,
                        attempt=attempt,
                        outcome=AiModelCallOutcome.OK,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        latency_ms=latency_ms,
                        settle_reservation=True,
                        release_reservation=False,
                        total_calls_for_quota=idx + 1,
                        fallback_count_for_quota=1 if attempt is AiModelCallAttempt.FALLBACK else 0,
                        dispatched_to_provider=True,
                        recheck_result="passed",
                        denied_reason=None,
                    )
                )
            finally:
                if http_client is not None:
                    try:
                        await http_client.aclose()
                    except Exception as close_exc:
                        logger.warning(
                            "关闭 AI 供应商 HTTP 客户端时发生异常（真实调用已结算，不触发重发）",
                            extra={
                                "scene": self._route.scene.value,
                                "provider_code": target.provider_code.value,
                                "error_type": type(close_exc).__name__,
                            },
                        )
            return response

        raise _unavailable_error("upstream_failed")

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncGenerator[StreamedResponse]:
        filtered_messages, effective_settings, model_request_parameters, est_tokens = self._prepare_egress(
            messages, model_settings, model_request_parameters
        )
        try:
            reservation_id, budget_reservations = await self._reserve_all_quotas(est_tokens)
        except AppError as exc:
            await self._record_preflight_block(exc)
            raise

        attempts: list[tuple[AiModelCallAttempt, ResolvedModelTarget]] = [
            (AiModelCallAttempt.PRIMARY, self._route.primary),
        ]
        if self._route.backup is not None:
            attempts.append((AiModelCallAttempt.FALLBACK, self._route.backup))

        active_stack: AsyncExitStack | None = None
        active_inner: StreamedResponse | None = None
        active_iter: AsyncIterator[ModelResponseStreamEvent] | None = None
        active_attempt: AiModelCallAttempt = AiModelCallAttempt.PRIMARY
        active_target: ResolvedModelTarget = self._route.primary
        active_start_mono: float = time.perf_counter()
        active_calls_count: int = 1
        has_first_event = False
        first_event: ModelResponseStreamEvent | None = None

        for idx, (attempt, target) in enumerate(attempts):
            has_next = idx + 1 < len(attempts)
            start_mono = time.perf_counter()
            stack = AsyncExitStack()
            inner_model, http_client = self._construct_inner(target)
            if http_client is not None:
                stack.push_async_callback(http_client.aclose)
            dispatched = False
            try:
                await self._authorize_analysis_target(target, attempt)
                dispatched = True
                inner_resp = await stack.enter_async_context(
                    inner_model.request_stream(
                        filtered_messages,
                        effective_settings,
                        model_request_parameters,
                        None if self.analysis is not None else run_context,
                    )
                )
                inner_iter = inner_resp.__aiter__()
                try:
                    first_event = await anext(inner_iter)
                    has_first_event = True
                except StopAsyncIteration:
                    first_event = None
                    has_first_event = False

                active_stack = stack
                active_inner = inner_resp
                active_iter = inner_iter
                active_attempt = attempt
                active_target = target
                active_start_mono = start_mono
                active_calls_count = idx + 1
                break
            except asyncio.CancelledError:
                await stack.aclose()
                latency_ms = int((time.perf_counter() - start_mono) * 1000)
                with contextlib.suppress(Exception):
                    await _await_shielded_settlement(
                        self._finalize_call(
                            reservation_id=reservation_id,
                            budget_reservations=budget_reservations,
                            target=target,
                            attempt=attempt,
                            outcome=AiModelCallOutcome.CANCELLED,
                            input_tokens=0,
                            output_tokens=0,
                            latency_ms=latency_ms,
                            settle_reservation=False,
                            release_reservation=True,
                            total_calls_for_quota=idx + 1,
                            fallback_count_for_quota=1 if attempt is AiModelCallAttempt.FALLBACK else 0,
                            dispatched_to_provider=dispatched,
                            recheck_result="cancelled",
                            denied_reason="cancelled",
                        )
                    )
                raise
            except AppError as exc:
                await stack.aclose()
                latency_ms = int((time.perf_counter() - start_mono) * 1000)
                recheck_res, denied_code = classify_analysis_app_error(
                    exc,
                    is_fallback=(attempt is AiModelCallAttempt.FALLBACK),
                )
                await self._finalize_call(
                    reservation_id=reservation_id,
                    budget_reservations=budget_reservations,
                    target=target,
                    attempt=attempt,
                    outcome=AiModelCallOutcome.AUTH_FAILED,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=latency_ms,
                    settle_reservation=False,
                    release_reservation=True,
                    total_calls_for_quota=idx + 1,
                    fallback_count_for_quota=1 if attempt is AiModelCallAttempt.FALLBACK else 0,
                    dispatched_to_provider=False,
                    recheck_result=recheck_res,
                    denied_reason=denied_code,
                )
                raise
            except Exception as exc:
                await stack.aclose()
                latency_ms = int((time.perf_counter() - start_mono) * 1000)
                outcome, retryable = _classify_provider_error(exc)
                logger.warning(
                    "AI 流式请求首块前失败",
                    extra={
                        "scene": self._route.scene.value,
                        "provider_code": target.provider_code.value,
                        "model_name": target.model_name,
                        "attempt": attempt.value,
                        "outcome": outcome.value,
                        "retryable": retryable,
                        "error_type": type(exc).__name__,
                    },
                )
                should_fallback = retryable and has_next
                await self._finalize_call(
                    reservation_id=reservation_id,
                    budget_reservations=budget_reservations,
                    target=target,
                    attempt=attempt,
                    outcome=outcome,
                    input_tokens=0,
                    output_tokens=0,
                    latency_ms=latency_ms,
                    settle_reservation=False,
                    release_reservation=not should_fallback,
                    total_calls_for_quota=idx + 1,
                    fallback_count_for_quota=1 if attempt is AiModelCallAttempt.FALLBACK else 0,
                    dispatched_to_provider=dispatched,
                    recheck_result="upstream_failed",
                    denied_reason=outcome.value,
                )
                if should_fallback:
                    continue
                raise _unavailable_error("upstream_failed") from None

        if active_stack is None or active_inner is None or active_iter is None:
            raise _unavailable_error("upstream_failed")

        finalized = False

        async def _handle_midstream_error(exc: BaseException) -> None:
            nonlocal finalized
            if finalized:
                return
            finalized = True
            latency_ms = int((time.perf_counter() - active_start_mono) * 1000)
            outcome, _ = _classify_provider_error(exc)
            in_tok = int(active_inner.usage.input_tokens or 0)
            out_tok = int(active_inner.usage.output_tokens or 0)
            logger.warning(
                "AI 流式请求首块后失败（不触发备切）",
                extra={
                    "scene": self._route.scene.value,
                    "provider_code": active_target.provider_code.value,
                    "model_name": active_target.model_name,
                    "attempt": active_attempt.value,
                    "outcome": outcome.value,
                    "error_type": type(exc).__name__,
                },
            )
            await _await_shielded_settlement(
                self._finalize_call(
                    reservation_id=reservation_id,
                    budget_reservations=budget_reservations,
                    target=active_target,
                    attempt=active_attempt,
                    outcome=outcome,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    latency_ms=latency_ms,
                    settle_reservation=False,
                    release_reservation=True,
                    total_calls_for_quota=active_calls_count,
                    fallback_count_for_quota=1 if active_attempt is AiModelCallAttempt.FALLBACK else 0,
                )
            )

        wrapper = _GatewayStreamedResponse(
            inner=active_inner,
            inner_iter=active_iter,
            has_first_event=has_first_event,
            first_event=first_event,
            on_midstream_error=_handle_midstream_error,
        )
        try:
            yield wrapper
        except BaseException as exc:
            if not finalized:
                finalized = True
                latency_ms = int((time.perf_counter() - active_start_mono) * 1000)
                outcome = (
                    AiModelCallOutcome.CANCELLED
                    if isinstance(exc, asyncio.CancelledError)
                    else _classify_provider_error(exc)[0]
                )
                in_tok = int(active_inner.usage.input_tokens or 0)
                out_tok = int(active_inner.usage.output_tokens or 0)
                with contextlib.suppress(Exception):
                    await _await_shielded_settlement(
                        self._finalize_call(
                            reservation_id=reservation_id,
                            budget_reservations=budget_reservations,
                            target=active_target,
                            attempt=active_attempt,
                            outcome=outcome,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            latency_ms=latency_ms,
                            settle_reservation=False,
                            release_reservation=True,
                            total_calls_for_quota=active_calls_count,
                            fallback_count_for_quota=1 if active_attempt is AiModelCallAttempt.FALLBACK else 0,
                        )
                    )
            raise
        finally:
            try:
                if not finalized:
                    finalized = True
                    latency_ms = int((time.perf_counter() - active_start_mono) * 1000)
                    in_tok = int(active_inner.usage.input_tokens or 0)
                    out_tok = int(active_inner.usage.output_tokens or 0)
                    await _await_shielded_settlement(
                        self._finalize_call(
                            reservation_id=reservation_id,
                            budget_reservations=budget_reservations,
                            target=active_target,
                            attempt=active_attempt,
                            outcome=AiModelCallOutcome.OK,
                            input_tokens=in_tok,
                            output_tokens=out_tok,
                            latency_ms=latency_ms,
                            settle_reservation=True,
                            release_reservation=False,
                            total_calls_for_quota=active_calls_count,
                            fallback_count_for_quota=1 if active_attempt is AiModelCallAttempt.FALLBACK else 0,
                        )
                    )
            finally:
                await active_stack.aclose()


async def probe_provider_connection(
    *,
    provider_code: AiProviderCode,
    base_url: str,
    api_key: str,
    model_name: str,
    inner_transport: httpx.AsyncBaseTransport | None = None,
) -> ConnectionTestResult:
    """安全测试连接：仅通过 EgressGuardTransport 向核准固定地址发送极短请求，绝不回显响应正文。"""
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    start_mono = time.perf_counter()
    http_client = create_guarded_httpx_client(
        allowed_urls=(base_url,),
        read_timeout_seconds=CONNECTION_TEST_READ_TIMEOUT_SECONDS,
        connect_timeout_seconds=CONNECT_TIMEOUT_SECONDS,
        inner_transport=inner_transport,
    )
    try:
        resp = await http_client.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model_name,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
                "stream": False,
            },
        )
        latency_ms = max(0, int((time.perf_counter() - start_mono) * 1000))
        status = resp.status_code
        if 200 <= status < 300:
            return ConnectionTestResult(ok=True, result_kind="ok", latency_ms=latency_ms)
        if status in {401, 403}:
            return ConnectionTestResult(ok=False, result_kind="auth_failed", latency_ms=latency_ms)
        if status == 404:
            return ConnectionTestResult(ok=False, result_kind="model_not_found", latency_ms=latency_ms)
        if status == 429:
            return ConnectionTestResult(ok=False, result_kind="rate_limited", latency_ms=latency_ms)
        if 500 <= status <= 599:
            return ConnectionTestResult(ok=False, result_kind="server_error", latency_ms=latency_ms)
        # 400 等客户端错误常见于模型名不存在，但不回显正文
        return ConnectionTestResult(ok=False, result_kind="model_not_found", latency_ms=latency_ms)
    except httpx.TimeoutException:
        latency_ms = max(0, int((time.perf_counter() - start_mono) * 1000))
        return ConnectionTestResult(ok=False, result_kind="timeout", latency_ms=latency_ms)
    except EgressGuardBlockedError:
        latency_ms = max(0, int((time.perf_counter() - start_mono) * 1000))
        logger.warning("AI 测试连接被出网守卫拦截", extra={"provider_code": provider_code.value})
        return ConnectionTestResult(ok=False, result_kind="network_error", latency_ms=latency_ms)
    except httpx.HTTPError:
        latency_ms = max(0, int((time.perf_counter() - start_mono) * 1000))
        return ConnectionTestResult(ok=False, result_kind="network_error", latency_ms=latency_ms)
    finally:
        await http_client.aclose()


__all__ = [
    "CONNECTION_TEST_READ_TIMEOUT_SECONDS",
    "CONNECT_TIMEOUT_SECONDS",
    "ConnectionTestResult",
    "ConnectionTestResultKind",
    "GatewayModel",
    "InnerModelBuilder",
    "ResolvedModelTarget",
    "ResolvedSceneRoute",
    "get_scene_model_timeout_seconds",
    "probe_provider_connection",
    "resolve_scene_route",
]
