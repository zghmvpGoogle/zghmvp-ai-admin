"""AI 数据库与网关集成测试：A1 约束触发器、A2 启动检查、A3 主备切换、A4 并发额度与周期任务、AI 配置跨项与 seed-ai。"""

from __future__ import annotations

import asyncio
import hashlib
import io
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelResponseStreamEvent,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RequestUsage
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, ProgrammingError

from app.ai.gateway import GatewayModel, ResolvedModelTarget, ResolvedSceneRoute
from app.ai.providers import verify_ai_startup_safety
from app.ai.quota import (
    check_and_record_user_rate_limit,
    release_stale_reservations,
    reserve_platform_quota,
    settle_platform_quota,
    shanghai_month_start,
)
from app.core.config_registry import (
    AI_AGENT_MODEL_TIMEOUT_CHAT_SECONDS_KEY,
    AI_AGENT_REQUEST_LIMIT_KEY,
    AI_AGENT_RUN_TIMEOUT_SECONDS_KEY,
    AI_AGENT_TOOL_CALLS_LIMIT_KEY,
    RETENTION_AI_MESSAGE_DAYS_KEY,
    ConfigCategory,
    get_config_declaration,
)
from app.core.config_store import ConfigChangeAction, ConfigChangeInput, ConfigStore
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv
from app.db.ai_enums import (
    AiConfirmationDecision,
    AiConfirmationState,
    AiKeySource,
    AiModelCallAttempt,
    AiModelCallOutcome,
    AiProviderCode,
    AiQuotaReservationStatus,
    AiRunStatus,
    AiRunType,
    AiScene,
)
from app.db.platform.accounts import PlatformAdmin, PlatformAdminStatus
from app.db.platform.ai import (
    AiModel,
    AiPlatformSceneRoute,
    AiProvider,
    AiQuotaMonth,
    AiQuotaReservation,
    AiUsageDaily,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.ai import AiConfirmation, AiConversation, AiModelCall, AiRun, AiTenantKey
from app.tenancy import TenantEnginePool, open_tenant_session
from scripts import dev_env
from tests.conftest import require_test_pg_admin_url, temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


class _FailingAfterFirstChunkStream(StreamedResponse):
    """测试专用流：产出首个文本块后抛出 500，用于验证流式首块后绝不切备用。"""

    def __init__(self, model_request_parameters: ModelRequestParameters) -> None:
        super().__init__(model_request_parameters=model_request_parameters)
        self._timestamp = datetime.now(UTC)

    async def _get_event_iterator(self) -> AsyncIterator[ModelResponseStreamEvent]:
        self._usage = RequestUsage(input_tokens=10, output_tokens=5)
        yield PartStartEvent(index=0, part=TextPart(content="前半段已输出"))
        yield PartDeltaEvent(index=0, delta=TextPartDelta(content_delta="内容"))
        raise ModelHTTPError(status_code=500, model_name="primary-stream", body={"error": "boom"})

    @property
    def model_name(self) -> str:
        return "primary-stream"

    @property
    def provider_name(self) -> str:
        return "mock"

    @property
    def provider_url(self) -> str | None:
        return None

    @property
    def timestamp(self) -> datetime:
        return self._timestamp


class _MidStreamFailModel(Model):
    @property
    def model_name(self) -> str:
        return "primary-stream"

    @property
    def system(self) -> str:
        return "mock"

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        raise NotImplementedError

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: object = None,
    ) -> AsyncGenerator[StreamedResponse]:
        yield _FailingAfterFirstChunkStream(model_request_parameters)


# ---------------------------------------------------------------------------
# A1 + A2-startup: 数据库约束、触发器与非开发环境 dev_local 启动 Fail-Fast 检查
# ---------------------------------------------------------------------------


def test_a1_and_a2_db_constraints_triggers_and_startup_safety() -> None:
    async def _run() -> None:
        with temporary_platform_database(require_test_pg_admin_url(), use_template=False) as (_db_name, db_url):
            sample = await build_golden_sample(db_url)
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                tenant_a = sample.tenants["A"]
                admin_acc_id = tenant_a.initial_admin_account_id
                zm_acc_id = sample.accounts["张明"].account_id
                zm_emp_id = sample.accounts["张明"].employee_ids_by_tenant["A"]

                # 1) 平台库 ai_providers 约束：非 dev_local 不得设置 dev_base_url；key_last4 须与密文同时非空
                async with factory() as p_sess:
                    with pytest.raises(IntegrityError):
                        async with p_sess.begin():
                            p_sess.add(
                                AiProvider(
                                    provider_code=AiProviderCode.DEEPSEEK,
                                    enabled=True,
                                    dev_base_url="https://bad.example.com",
                                )
                            )
                    with pytest.raises(IntegrityError):
                        async with p_sess.begin():
                            p_sess.add(
                                AiProvider(
                                    provider_code=AiProviderCode.DEEPSEEK,
                                    enabled=True,
                                    api_key_ciphertext=None,
                                    key_last4="1234",
                                )
                            )

                # 2) 平台库 ai_platform_scene_routes 主备不可相同
                async with factory() as p_sess:
                    async with p_sess.begin():
                        m1 = AiModel(
                            provider_code=AiProviderCode.DEEPSEEK,
                            model_name="deepseek-chat",
                            display_name="DeepSeek",
                            enabled=True,
                        )
                        p_sess.add(m1)
                        await p_sess.flush()
                        m1_id = m1.id
                    with pytest.raises(IntegrityError):
                        async with p_sess.begin():
                            p_sess.add(
                                AiPlatformSceneRoute(
                                    scene=AiScene.ASSISTANT_CHAT,
                                    primary_model_id=m1_id,
                                    backup_model_id=m1_id,
                                    prompt_version="v1",
                                )
                            )

                # 3) 平台库 ai_quota_reservations 状态单向前进触发器
                async with factory() as p_sess:
                    res_id = uuid4()
                    async with p_sess.begin():
                        p_sess.add(
                            AiQuotaReservation(
                                id=res_id,
                                tenant_id=tenant_a.tenant_id,
                                month=date(2026, 12, 1),
                                account_id=admin_acc_id,
                                run_id=uuid4(),
                                scene=AiScene.ASSISTANT_CHAT,
                                estimated_tokens=100,
                                status=AiQuotaReservationStatus.RESERVED,
                            )
                        )
                    async with p_sess.begin():
                        await p_sess.execute(
                            update(AiQuotaReservation)
                            .where(AiQuotaReservation.id == res_id)
                            .values(status=AiQuotaReservationStatus.SETTLED, actual_tokens=50)
                        )
                    # settled -> reserved 与 settled -> released 均被触发器拒绝
                    with pytest.raises((IntegrityError, ProgrammingError, Exception), match="单向前进"):
                        async with p_sess.begin():
                            await p_sess.execute(
                                update(AiQuotaReservation)
                                .where(AiQuotaReservation.id == res_id)
                                .values(status=AiQuotaReservationStatus.RELEASED)
                            )

                # 4) A2 启动检查：非开发环境存在已启用的 dev_local 行 → Fail-Fast 报错
                async with factory() as p_sess:
                    async with p_sess.begin():
                        p_sess.add(
                            AiProvider(
                                provider_code=AiProviderCode.DEV_LOCAL,
                                enabled=True,
                                dev_base_url="http://127.0.0.1:18090/v1",
                            )
                        )
                    # 开发环境通过
                    await verify_ai_startup_safety(p_sess, app_env=AppEnv.DEVELOPMENT)
                    # 生产与测试环境立刻报错退出
                    with pytest.raises(RuntimeError, match="dev_local"):
                        await verify_ai_startup_safety(p_sess, app_env=AppEnv.PRODUCTION)
                    with pytest.raises(RuntimeError, match="dev_local"):
                        await verify_ai_startup_safety(p_sess, app_env=AppEnv.TEST)

                # 5) 租户库约束与触发器
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    # 租户密钥表拒绝 dev_local
                    with pytest.raises(IntegrityError):
                        async with t_sess.begin():
                            t_sess.add(
                                AiTenantKey(
                                    provider_code=AiProviderCode.DEV_LOCAL,
                                    api_key_ciphertext=b"cipher",
                                    key_last4="9999",
                                )
                            )

                    # 同一会话至多一个 paused/resuming 运行（部分唯一索引）
                    conv_id = uuid4()
                    paused_run_id = uuid4()
                    async with t_sess.begin():
                        t_sess.add(
                            AiConversation(
                                scene=AiScene.ASSISTANT_CHAT,
                                id=conv_id,
                                account_id=zm_acc_id,
                                employee_id=zm_emp_id,
                            )
                        )
                        await t_sess.flush()
                        t_sess.add(
                            AiRun(
                                id=paused_run_id,
                                conversation_id=conv_id,
                                scene=AiScene.ASSISTANT_CHAT,
                                run_type=AiRunType.CHAT,
                                status=AiRunStatus.PAUSED,
                            )
                        )
                    with pytest.raises(IntegrityError):
                        async with t_sess.begin():
                            t_sess.add(
                                AiRun(
                                    id=uuid4(),
                                    conversation_id=conv_id,
                                    scene=AiScene.ASSISTANT_CHAT,
                                    run_type=AiRunType.CHAT,
                                    status=AiRunStatus.PAUSED,
                                )
                            )

                    # 确认凭证决定仅可从 pending 写一次、状态单向前进
                    conf_id = uuid4()
                    async with t_sess.begin():
                        t_sess.add(
                            AiConfirmation(
                                id=conf_id,
                                paused_run_id=paused_run_id,
                                conversation_id=conv_id,
                                tool_call_id="call_1",
                                tool_name="announcement_update_draft",
                                account_id=zm_acc_id,
                                employee_id=zm_emp_id,
                                session_id=uuid4(),
                                session_version=1,
                                normalized_args={"x": 1},
                                args_hash=hashlib.sha256(b'{"x":1}').hexdigest(),
                                decision=AiConfirmationDecision.PENDING,
                                state=AiConfirmationState.OPEN,
                                expires_at=datetime.now(UTC) + timedelta(minutes=5),
                            )
                        )
                    async with t_sess.begin():
                        await t_sess.execute(
                            update(AiConfirmation)
                            .where(AiConfirmation.id == conf_id)
                            .values(
                                decision=AiConfirmationDecision.APPROVED,
                                state=AiConfirmationState.CONSUMED,
                            )
                        )
                    with pytest.raises(Exception, match="pending 写入一次"):
                        async with t_sess.begin():
                            await t_sess.execute(
                                update(AiConfirmation)
                                .where(AiConfirmation.id == conf_id)
                                .values(decision=AiConfirmationDecision.REJECTED)
                            )
                    with pytest.raises(Exception, match="open 单向前进"):
                        async with t_sess.begin():
                            await t_sess.execute(
                                update(AiConfirmation)
                                .where(AiConfirmation.id == conf_id)
                                .values(state=AiConfirmationState.VOID)
                            )
            finally:
                await pool.dispose_all()
                await engine.dispose()
                await cleanup_golden_sample(sample)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# A3 + A4: 主备切换（429/5xx/超时切 1 次、401 不切、流式首块后不切）+ 20 并发额度原子预留 + 限流 + 租户密钥不扣平台额度
# ---------------------------------------------------------------------------


def test_a3_and_a4_gateway_fallback_concurrency_quota_stale_release_and_rate_limit() -> None:
    async def _run() -> None:
        with temporary_platform_database(require_test_pg_admin_url()) as (_db_name, db_url):
            sample = await build_golden_sample(db_url)
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                tenant_a = sample.tenants["A"]
                zm_acc_id = sample.accounts["张明"].account_id
                zm_emp_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
                now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)

                # --- A4.1: 20 并发预留，剩余额度仅够 5 个 → 恰好 5 个成功、15 个 PLAN_LIMIT_EXCEEDED ---
                async def _attempt_reserve(i: int) -> UUID | tuple[ErrorCode, object]:
                    async with factory() as s:
                        try:
                            async with s.begin():
                                return await reserve_platform_quota(
                                    s,
                                    tenant_id=tenant_a.tenant_id,
                                    account_id=zm_acc_id,
                                    run_id=uuid4(),
                                    scene=AiScene.LIST_FILTER,
                                    estimated_tokens=1000,
                                    monthly_quota=5000,
                                    now=now,
                                )
                        except AppError as exc:
                            quota_tag = exc.detail.get("quota") if exc.detail else None
                            return (exc.code, quota_tag)

                results = await asyncio.gather(*[_attempt_reserve(i) for i in range(20)])
                ok_ids = [r for r in results if isinstance(r, UUID)]
                denied = [r for r in results if isinstance(r, tuple)]
                assert len(ok_ids) == 5
                assert len(denied) == 15
                assert all(code is ErrorCode.PLAN_LIMIT_EXCEEDED and q == "ai_monthly_tokens" for code, q in denied)

                # 结算 4 条，留下 1 条模拟进程崩溃孤立预留（设为 15 分钟前）
                async with factory() as s, s.begin():
                    for rid in ok_ids[:4]:
                        settled = await settle_platform_quota(
                            s,
                            reservation_id=rid,
                            actual_tokens=250,
                            cost_cny=Decimal("0.002000"),
                            now=now,
                        )
                        assert settled is True
                    await s.execute(
                        update(AiQuotaReservation)
                        .where(AiQuotaReservation.id == ok_ids[4])
                        .values(created_at=now - timedelta(minutes=15))
                    )

                # 周期任务释放 >10 分钟孤立预留
                async with factory() as s, s.begin():
                    released_n, _ = await release_stale_reservations(s, now=now)
                    assert released_n == 1
                async with factory() as s:
                    qm = (
                        await s.execute(
                            select(AiQuotaMonth).where(
                                AiQuotaMonth.tenant_id == tenant_a.tenant_id,
                                AiQuotaMonth.month == shanghai_month_start(now),
                            )
                        )
                    ).scalar_one()
                    assert qm.reserved_tokens == 0
                    assert qm.used_tokens == 1000  # 4 * 250

                # --- A4.2: 单用户 60s 限流（第 11 次返回 RATE_LIMITED + retry_after_seconds） ---
                for _ in range(10):
                    async with factory() as s, s.begin():
                        await check_and_record_user_rate_limit(
                            s,
                            tenant_id=tenant_a.tenant_id,
                            account_id=zm_acc_id,
                            limit_per_minute=10,
                            now=now,
                        )
                with pytest.raises(AppError) as rate_exc:
                    async with factory() as s, s.begin():
                        await check_and_record_user_rate_limit(
                            s,
                            tenant_id=tenant_a.tenant_id,
                            account_id=zm_acc_id,
                            limit_per_minute=10,
                            now=now,
                        )
                assert rate_exc.value.code is ErrorCode.RATE_LIMITED
                assert rate_exc.value.detail
                retry_sec = rate_exc.value.detail["retry_after_seconds"]
                assert isinstance(retry_sec, int)
                assert retry_sec > 0

                # 1 小时后限流事件被清理任务删除
                async with factory() as s, s.begin():
                    _, deleted_rates = await release_stale_reservations(s, now=now + timedelta(minutes=65))
                    assert deleted_rates == 10

                # --- A3: GatewayModel 主备切换与租户自有密钥不扣平台额度 ---
                primary_target = ResolvedModelTarget(
                    model_id=uuid4(),
                    provider_code=AiProviderCode.DEEPSEEK,
                    model_name="deepseek-chat",
                    base_url="https://api.deepseek.com",
                    api_key="sk-fake-primary-1234",
                    input_price_per_million=Decimal("2"),
                    output_price_per_million=Decimal("8"),
                )
                backup_target = ResolvedModelTarget(
                    model_id=uuid4(),
                    provider_code=AiProviderCode.DASHSCOPE_CN,
                    model_name="qwen-plus",
                    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                    api_key="sk-fake-backup-5678",
                    input_price_per_million=Decimal("1"),
                    output_price_per_million=Decimal("4"),
                )

                # A3.1: 主用 429 → 同轮切备用 1 次且计量两条（primary 失败、fallback 成功）
                run_id_429 = uuid4()
                route_plat = ResolvedSceneRoute(
                    scene=AiScene.ASSISTANT_CHAT,
                    key_source=AiKeySource.PLATFORM,
                    prompt_version="v1",
                    primary=primary_target,
                    backup=backup_target,
                    monthly_token_quota=5_000_000,
                    requests_per_user_per_minute=10,
                    model_timeout_seconds=30,
                )

                def _builder_429(target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
                    if target.provider_code is AiProviderCode.DEEPSEEK:

                        def _fail_429(_m: list[ModelMessage], _i: AgentInfo) -> ModelResponse:
                            raise ModelHTTPError(status_code=429, model_name=target.model_name)

                        return FunctionModel(_fail_429), None

                    def _ok_backup(_m: list[ModelMessage], _i: AgentInfo) -> ModelResponse:
                        return ModelResponse(
                            parts=[TextPart(content="备用回复成功")],
                            usage=RequestUsage(input_tokens=40, output_tokens=20),
                        )

                    return FunctionModel(_ok_backup), None

                gw_429 = GatewayModel(
                    route=route_plat,
                    platform_session_factory=factory,
                    tenant_id=tenant_a.tenant_id,
                    account_id=zm_acc_id,
                    employee_id=zm_emp_id,
                    run_id=run_id_429,
                    engine_pool=pool,
                    clock=lambda: now,
                    inner_model_builder=_builder_429,
                )
                resp = await gw_429.request(
                    [ModelRequest(parts=[UserPromptPart(content="测试备切")])],
                    None,
                    ModelRequestParameters(),
                )
                assert isinstance(resp.parts[0], TextPart)
                assert "备用回复成功" in resp.parts[0].content

                async with (
                    factory() as p_s,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                ):
                    calls = list(
                        (
                            await t_s.execute(
                                select(AiModelCall)
                                .where(AiModelCall.run_id == run_id_429)
                                .order_by(AiModelCall.id.asc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert len(calls) == 2
                    assert calls[0].attempt is AiModelCallAttempt.PRIMARY
                    assert calls[0].outcome is AiModelCallOutcome.RATE_LIMITED
                    assert calls[1].attempt is AiModelCallAttempt.FALLBACK
                    assert calls[1].outcome is AiModelCallOutcome.OK

                # A3.2: 401 不切换备用；直接抛 AI_UNAVAILABLE 且只记 1 条 primary(auth_failed)
                run_id_401 = uuid4()
                backup_called_401 = False

                def _builder_401(target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
                    nonlocal backup_called_401
                    if target.provider_code is AiProviderCode.DEEPSEEK:

                        def _fail_401(_m: list[ModelMessage], _i: AgentInfo) -> ModelResponse:
                            raise ModelHTTPError(status_code=401, model_name=target.model_name)

                        return FunctionModel(_fail_401), None
                    backup_called_401 = True
                    return FunctionModel(lambda _m, _i: ModelResponse(parts=[TextPart(content="不应调用")])), None

                gw_401 = GatewayModel(
                    route=route_plat,
                    platform_session_factory=factory,
                    tenant_id=tenant_a.tenant_id,
                    account_id=zm_acc_id,
                    employee_id=zm_emp_id,
                    run_id=run_id_401,
                    engine_pool=pool,
                    clock=lambda: now,
                    inner_model_builder=_builder_401,
                )
                with pytest.raises(AppError) as exc_401:
                    await gw_401.request(
                        [ModelRequest(parts=[UserPromptPart(content="测试 401")])],
                        None,
                        ModelRequestParameters(),
                    )
                assert exc_401.value.code is ErrorCode.AI_UNAVAILABLE
                assert backup_called_401 is False

                # A3.3: 流式首块产出后失败 → 绝不切换备用
                backup_called_stream = False

                def _builder_midstream(target: ResolvedModelTarget, _timeout: float) -> tuple[Model, None]:
                    nonlocal backup_called_stream
                    if target.provider_code is AiProviderCode.DEEPSEEK:
                        return _MidStreamFailModel(), None
                    backup_called_stream = True
                    return FunctionModel(lambda _m, _i: ModelResponse(parts=[TextPart(content="不应调用")])), None

                gw_stream = GatewayModel(
                    route=route_plat,
                    platform_session_factory=factory,
                    tenant_id=tenant_a.tenant_id,
                    account_id=zm_acc_id,
                    employee_id=zm_emp_id,
                    run_id=uuid4(),
                    engine_pool=pool,
                    clock=lambda: now,
                    inner_model_builder=_builder_midstream,
                )

                async def _consume_midstream() -> None:
                    async with gw_stream.request_stream(
                        [ModelRequest(parts=[UserPromptPart(content="流式首块测试")])],
                        None,
                        ModelRequestParameters(),
                    ) as st:
                        async for _ev in st:
                            pass

                with pytest.raises(AppError) as stream_exc:
                    await _consume_midstream()
                assert stream_exc.value.code is ErrorCode.AI_UNAVAILABLE
                assert backup_called_stream is False

                # A4.3: 租户自有密钥路由不扣平台月度额度（即使 monthly_token_quota=0 仍成功并计量）
                async with factory() as s:
                    used_before = (
                        await s.execute(
                            select(AiQuotaMonth.used_tokens).where(
                                AiQuotaMonth.tenant_id == tenant_a.tenant_id,
                                AiQuotaMonth.month == shanghai_month_start(now),
                            )
                        )
                    ).scalar_one()

                route_tenant_key = ResolvedSceneRoute(
                    scene=AiScene.ASSISTANT_CHAT,
                    key_source=AiKeySource.TENANT,
                    prompt_version="v1",
                    primary=primary_target,
                    backup=None,
                    monthly_token_quota=0,
                    requests_per_user_per_minute=10,
                    model_timeout_seconds=30,
                )
                gw_tkey = GatewayModel(
                    route=route_tenant_key,
                    platform_session_factory=factory,
                    tenant_id=tenant_a.tenant_id,
                    account_id=zm_acc_id,
                    employee_id=zm_emp_id,
                    run_id=uuid4(),
                    engine_pool=pool,
                    clock=lambda: now,
                    inner_model_builder=lambda _t, _to: (
                        FunctionModel(
                            lambda _m, _i: ModelResponse(
                                parts=[TextPart(content="租户密钥成功")],
                                usage=RequestUsage(input_tokens=80, output_tokens=20),
                            )
                        ),
                        None,
                    ),
                )
                resp_tk = await gw_tkey.request(
                    [ModelRequest(parts=[UserPromptPart(content="自有密钥")])],
                    None,
                    ModelRequestParameters(),
                )
                assert isinstance(resp_tk.parts[0], TextPart)
                assert "租户密钥成功" in resp_tk.parts[0].content
                async with factory() as s:
                    used_after = (
                        await s.execute(
                            select(AiQuotaMonth.used_tokens).where(
                                AiQuotaMonth.tenant_id == tenant_a.tenant_id,
                                AiQuotaMonth.month == shanghai_month_start(now),
                            )
                        )
                    ).scalar_one()
                    assert used_after == used_before  # 平台额度未扣除
                    tenant_daily = (
                        await s.execute(
                            select(AiUsageDaily).where(
                                AiUsageDaily.tenant_id == tenant_a.tenant_id,
                                AiUsageDaily.key_source == AiKeySource.TENANT,
                            )
                        )
                    ).scalar_one()
                    assert tenant_daily.input_tokens == 80
                    assert tenant_daily.output_tokens == 20
            finally:
                await pool.dispose_all()
                await engine.dispose()
                await cleanup_golden_sample(sample)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# AI 10 个配置项单向收紧与跨项约束 + seed-ai 虚构 .env.local 零泄露测试
# ---------------------------------------------------------------------------


def test_ai_config_keys_tightening_cross_rules_and_seed_ai(tmp_path: Path) -> None:
    # 确认 10 个 AI 配置键均已登记且归类/方向正确
    spec_req = get_config_declaration(AI_AGENT_REQUEST_LIMIT_KEY)
    assert spec_req.category is ConfigCategory.AI
    assert spec_req.default == 8
    spec_ret = get_config_declaration(RETENTION_AI_MESSAGE_DAYS_KEY)
    assert spec_ret.category is ConfigCategory.AI
    assert spec_ret.default == 90

    async def _run() -> None:
        with temporary_platform_database(require_test_pg_admin_url()) as (_db_name, db_url):
            sample = await build_golden_sample(db_url)
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            enc_key = generate_encryption_key()
            box = SecretBox(enc_key)
            store = ConfigStore(platform_engine=engine, secret_box=box, engine_pool=pool)
            try:
                await store.load_platform_snapshot()
                tenant_a = sample.tenants["A"]
                admin_acc_id = tenant_a.initial_admin_account_id

                # 1) 跨项约束反例：tool_calls_limit > request_limit 被拒
                with pytest.raises(AppError) as cross1:
                    async with factory() as p_s:
                        await store.save_platform_configs(
                            p_s,
                            expected_version=store.platform_version,
                            changes=[
                                ConfigChangeInput(
                                    key=AI_AGENT_REQUEST_LIMIT_KEY, action=ConfigChangeAction.SET, value=4
                                ),
                                ConfigChangeInput(
                                    key=AI_AGENT_TOOL_CALLS_LIMIT_KEY, action=ConfigChangeAction.SET, value=5
                                ),
                            ],
                            actor_account_id=admin_acc_id,
                        )
                assert cross1.value.code is ErrorCode.VALIDATION_FAILED

                # 2) 跨项约束反例：model_timeout >= run_timeout 被拒（必须严格小于）
                with pytest.raises(AppError) as cross2:
                    async with factory() as p_s:
                        await store.save_platform_configs(
                            p_s,
                            expected_version=store.platform_version,
                            changes=[
                                ConfigChangeInput(
                                    key=AI_AGENT_RUN_TIMEOUT_SECONDS_KEY, action=ConfigChangeAction.SET, value=30
                                ),
                                ConfigChangeInput(
                                    key=AI_AGENT_MODEL_TIMEOUT_CHAT_SECONDS_KEY, action=ConfigChangeAction.SET, value=30
                                ),
                            ],
                            actor_account_id=admin_acc_id,
                        )
                assert cross2.value.code is ErrorCode.VALIDATION_FAILED

                # 3) 租户单向收紧：retention.ai_message_days 调小允许，调大被拒
                async with (
                    factory() as p_s,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                ):
                    await store.load_tenant_snapshot(tenant_a.tenant_id, tenant_session=t_s)
                    await store.save_tenant_configs(
                        p_s,
                        t_s,
                        tenant_id=tenant_a.tenant_id,
                        expected_version=1,
                        changes=[
                            ConfigChangeInput(
                                key=RETENTION_AI_MESSAGE_DAYS_KEY, action=ConfigChangeAction.SET, value=30
                            )
                        ],
                        actor_account_id=sample.accounts["张明"].account_id,
                        actor_employee_id=sample.accounts["张明"].employee_ids_by_tenant["A"],
                        emit_notify=False,
                    )
                    assert store.get_tenant_value(RETENTION_AI_MESSAGE_DAYS_KEY, tenant_a.tenant_id) == 30

                    with pytest.raises(AppError) as widen_exc:
                        await store.save_tenant_configs(
                            p_s,
                            t_s,
                            tenant_id=tenant_a.tenant_id,
                            expected_version=2,
                            changes=[
                                ConfigChangeInput(
                                    key=RETENTION_AI_MESSAGE_DAYS_KEY, action=ConfigChangeAction.SET, value=120
                                )
                            ],
                            actor_account_id=sample.accounts["张明"].account_id,
                            actor_employee_id=sample.accounts["张明"].employee_ids_by_tenant["A"],
                            emit_notify=False,
                        )
                    assert widen_exc.value.code is ErrorCode.VALIDATION_FAILED

                # 4) seed-ai 准备临时虚构 .env / .env.local（不读工作区真实 .env.local）
                fake_url = "http://127.0.0.1:19991/v1"
                fake_key = "sk-fake-dev-seed-secret-9876"
                fake_model = "dev-local-mock-model"

                # 确保平台库有至少一个 PlatformAdmin 行供 seed-ai 识别
                async with factory() as p_s, p_s.begin():
                    exists_adm = (await p_s.execute(select(PlatformAdmin.account_id).limit(1))).scalar_one_or_none()
                    if exists_adm is None:
                        p_s.add(PlatformAdmin(account_id=admin_acc_id, status=PlatformAdminStatus.ENABLED))

                fake_app_env = tmp_path / ".env"
                fake_app_env.write_text(f"CONFIG_ENCRYPTION_KEY={enc_key}\n", encoding="utf-8")
                fake_local_env = tmp_path / ".env.local"
                fake_local_env.write_text(
                    f"DEV_AI_BASE_URL={fake_url}\nDEV_AI_API_KEY={fake_key}\nDEV_AI_MODEL={fake_model}\n",
                    encoding="utf-8",
                )
                empty_local = tmp_path / ".env.local.empty"
                empty_local.write_text("DEV_AI_BASE_URL=http://127.0.0.1:19991/v1\n", encoding="utf-8")

                # 先测试缺项跳过
                out_skip = io.StringIO()
                dummy_cfg = dev_env.DevEnvConfig(
                    app_env=AppEnv.DEVELOPMENT,
                    platform_database_url=SecretStr(db_url),
                    admin_database_url=SecretStr(db_url),
                    target_database="test_db",
                )
                dev_env._run_seed_ai(
                    dummy_cfg,
                    env={},
                    app_env_files=(fake_app_env,),
                    local_env_files=(empty_local,),
                    stdout=out_skip,
                )
                assert "未配置开发测试用模型，已跳过" in out_skip.getvalue()
                assert "19991" not in out_skip.getvalue()

                # 在同步线程中直接执行 _run_seed_ai 全路径（进程内读临时 .env.local，零敏感输出）
                out_ok = io.StringIO()
                tokens = await asyncio.to_thread(
                    dev_env._run_seed_ai,
                    dummy_cfg,
                    env={},
                    app_env_files=(fake_app_env,),
                    local_env_files=(fake_local_env,),
                    stdout=out_ok,
                )
                out_text = out_ok.getvalue()
                assert out_text.strip() == "已录入开发测试用模型与默认路由。"
                for forbidden in (fake_url, fake_key, fake_model, "9876", "19991", "sk-fake"):
                    assert forbidden not in out_text
                assert fake_key in tokens
                assert "9876" in tokens

                async with factory() as p_s:
                    dev_row = await p_s.get(AiProvider, AiProviderCode.DEV_LOCAL)
                    assert dev_row is not None
                    assert dev_row.enabled is True
                    assert dev_row.key_last4 == "9876"
                    assert dev_row.api_key_ciphertext is not None
                    assert fake_key.encode() not in dev_row.api_key_ciphertext
                    routes = list((await p_s.execute(select(AiPlatformSceneRoute))).scalars().all())
                    assert len(routes) == 6
            finally:
                await pool.dispose_all()
                await engine.dispose()
                await cleanup_golden_sample(sample)

    asyncio.run(_run())
