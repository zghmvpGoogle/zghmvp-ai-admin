"""四档模型数据访问交集判定与主备切换强制重验单元测试（P1-08 / #315）。"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx2 as httpx
import pytest
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.settings import ModelSettings
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.analysis import AnalysisTurn, Catalog, Fact, Facts
from app.ai.gateway import GatewayModel, ResolvedModelTarget, ResolvedSceneRoute
from app.core.config_store import ConfigStoreNotReady
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiKeySource, AiModelCallOutcome, AiProviderCode, AiScene
from app.db.tenant.analysis import DatasetModelAccessLevel
from app.modules.analysis.model_access import (
    MODEL_ACCESS_ORDER,
    ModelAccessCandidate,
    SourceAccessInput,
    build_model_candidate_from_route_target,
    ensure_model_target_authorized,
    level_allows,
    level_rank,
    max_model_access_level,
    min_model_access_level,
    model_access_label_zh,
    parse_model_access_level,
    read_tenant_allowed_model_access_levels,
    read_tenant_model_tier_grants,
    required_level_for_purpose,
    resolve_effective_model_access,
    select_qualified_model_candidate,
    source_purpose_ceiling,
)


def test_four_tier_ordering_parsing_and_helpers() -> None:
    """四档有序级别 none < schema < summary < sample < detail，非法值按 fail-closed 归为 NONE。"""
    ranks = [level_rank(lvl) for lvl in MODEL_ACCESS_ORDER]
    assert ranks == [0, 1, 2, 3, 4]
    assert MODEL_ACCESS_ORDER == (
        DatasetModelAccessLevel.NONE,
        DatasetModelAccessLevel.SCHEMA,
        DatasetModelAccessLevel.SUMMARY,
        DatasetModelAccessLevel.SAMPLE,
        DatasetModelAccessLevel.DETAIL,
    )
    assert parse_model_access_level("SUMMARY") is DatasetModelAccessLevel.SUMMARY
    assert parse_model_access_level("  detail ") is DatasetModelAccessLevel.DETAIL
    assert parse_model_access_level("unknown_tier") is DatasetModelAccessLevel.NONE
    assert parse_model_access_level(None) is DatasetModelAccessLevel.NONE
    assert parse_model_access_level(123) is DatasetModelAccessLevel.NONE

    assert min_model_access_level() is DatasetModelAccessLevel.NONE
    assert max_model_access_level() is DatasetModelAccessLevel.NONE
    assert (
        min_model_access_level(DatasetModelAccessLevel.DETAIL, DatasetModelAccessLevel.SUMMARY)
        is DatasetModelAccessLevel.SUMMARY
    )
    assert (
        max_model_access_level(DatasetModelAccessLevel.SCHEMA, DatasetModelAccessLevel.SAMPLE)
        is DatasetModelAccessLevel.SAMPLE
    )

    assert not level_allows(DatasetModelAccessLevel.NONE, DatasetModelAccessLevel.NONE)
    assert not level_allows(DatasetModelAccessLevel.NONE, DatasetModelAccessLevel.SCHEMA)
    assert not level_allows(DatasetModelAccessLevel.SCHEMA, DatasetModelAccessLevel.SUMMARY)
    assert level_allows(DatasetModelAccessLevel.SUMMARY, DatasetModelAccessLevel.SCHEMA)
    assert level_allows(DatasetModelAccessLevel.SUMMARY, DatasetModelAccessLevel.SUMMARY)
    assert model_access_label_zh(DatasetModelAccessLevel.SCHEMA) == "结构"
    assert model_access_label_zh(DatasetModelAccessLevel.SUMMARY) == "汇总"
    assert model_access_label_zh(DatasetModelAccessLevel.SAMPLE) == "样本"
    assert model_access_label_zh(DatasetModelAccessLevel.DETAIL) == "明细"
    assert model_access_label_zh(DatasetModelAccessLevel.NONE) == "禁止外发"


def test_least_privilege_defaults_and_authorized_auto_effective() -> None:
    """最小必要原则：结构任务默认 schema，分析问答默认 summary，已授权内默认生效（无需逐次弹窗）。"""
    candidate = ModelAccessCandidate(
        model_id=uuid4(),
        model_name="qwen-max",
        provider_code="dashscope_cn",
        tenant_authorized=True,
        tenant_max_level=DatasetModelAccessLevel.DETAIL,
    )
    external_source = SourceAccessInput(
        source_id=str(uuid4()),
        source_kind="external",
        policy_model_access_level=DatasetModelAccessLevel.DETAIL,
        has_explicit_policy=True,
        person_related=False,
    )

    # 即使模型与策略均开放到 detail，结构提案仍只使用 schema。
    structure_decision = resolve_effective_model_access(
        candidate=candidate,
        sources=(external_source,),
        purpose="structure_proposal",
    )
    assert structure_decision.allowed is True
    assert structure_decision.effective_level is DatasetModelAccessLevel.SCHEMA
    assert structure_decision.requires_per_call_prompt is False
    assert structure_decision.used_model_id == candidate.model_id

    # 常规分析问答默认优先 summary，不自动拉高到 sample/detail。
    summary_decision = resolve_effective_model_access(
        candidate=candidate,
        sources=(external_source,),
        purpose="summary_qa",
    )
    assert summary_decision.allowed is True
    assert summary_decision.effective_level is DatasetModelAccessLevel.SUMMARY
    assert summary_decision.requires_per_call_prompt is False

    # 仅任务确需样本/明细且交集允许时，才按需提升至 sample / detail。
    sample_decision = resolve_effective_model_access(
        candidate=candidate,
        sources=(external_source,),
        purpose="sample_inspect",
    )
    assert sample_decision.allowed is True
    assert sample_decision.effective_level is DatasetModelAccessLevel.SAMPLE

    detail_decision = resolve_effective_model_access(
        candidate=candidate,
        sources=(external_source,),
        purpose="detail_analysis",
    )
    assert detail_decision.allowed is True
    assert detail_decision.effective_level is DatasetModelAccessLevel.DETAIL

    # 显式请求超过用途上限时被用途上限压回最小必要档位。
    assert (
        required_level_for_purpose("structure_proposal", requested_level=DatasetModelAccessLevel.DETAIL)
        is DatasetModelAccessLevel.SCHEMA
    )
    assert (
        required_level_for_purpose("summary_qa", requested_level=DatasetModelAccessLevel.DETAIL)
        is DatasetModelAccessLevel.SUMMARY
    )


def test_fail_closed_for_unauthorized_model_missing_policy_and_person_protection() -> None:
    """新接入未获授权模型默认 none，无显式策略默认 none，涉人未保护数据绝不升档至 sample/detail。"""
    tenant_id = uuid4()
    new_model_id = uuid4()
    authorized_model_id = uuid4()

    # 配置了逐模型授权表时，未列入表内的新接入模型默认拒绝（NONE），绝不默认获全租户数据。
    new_candidate = build_model_candidate_from_route_target(
        model_id=new_model_id,
        model_name="brand-new-model",
        provider_code="deepseek",
        is_backup=False,
        tenant_id=tenant_id,
        model_tier_grants={authorized_model_id: DatasetModelAccessLevel.SUMMARY},
    )
    assert new_candidate.tenant_authorized is False
    assert new_candidate.tenant_max_level is DatasetModelAccessLevel.NONE

    open_source = SourceAccessInput(
        source_id=str(uuid4()),
        source_kind="external",
        policy_model_access_level=DatasetModelAccessLevel.DETAIL,
        has_explicit_policy=True,
    )
    denied_new = resolve_effective_model_access(
        candidate=new_candidate,
        sources=(open_source,),
        purpose="structure_proposal",
    )
    assert denied_new.allowed is False
    assert denied_new.effective_level is DatasetModelAccessLevel.NONE
    assert denied_new.denied_reason == "model_not_authorized"

    # 数据集未配置显式策略时默认 NONE，即使模型已获 detail 授权也不得外发。
    strong_candidate = ModelAccessCandidate(
        model_id=authorized_model_id,
        model_name="approved-model",
        provider_code="dashscope_cn",
        tenant_authorized=True,
        tenant_max_level=DatasetModelAccessLevel.DETAIL,
    )
    unconfigured_source = SourceAccessInput(
        source_id=str(uuid4()),
        source_kind="external",
        policy_model_access_level=DatasetModelAccessLevel.DETAIL,
        has_explicit_policy=False,
    )
    denied_no_policy = resolve_effective_model_access(
        candidate=strong_candidate,
        sources=(unconfigured_source,),
        purpose="structure_proposal",
    )
    assert denied_no_policy.allowed is False
    assert denied_no_policy.policy_level is DatasetModelAccessLevel.NONE
    assert denied_no_policy.denied_reason == "policy_tier_insufficient"

    # 涉人未保护数据：即使策略和模型都写到 detail，来源保护上限仍死锁在 schema。
    person_unprotected = SourceAccessInput(
        source_id=str(uuid4()),
        source_kind="employees",
        policy_model_access_level=DatasetModelAccessLevel.DETAIL,
        has_explicit_policy=True,
        person_related=True,
        protected_summary_available=False,
    )
    assert source_purpose_ceiling((person_unprotected,), purpose="detail_analysis") is DatasetModelAccessLevel.SCHEMA
    denied_person_summary = resolve_effective_model_access(
        candidate=strong_candidate,
        sources=(person_unprotected,),
        purpose="summary_qa",
    )
    assert denied_person_summary.allowed is False
    assert denied_person_summary.denied_reason == "source_purpose_cap_exceeded"

    # 涉人数据仅在已有受保护汇总凭据时最高放行到 summary，仍绝不允许 sample / detail。
    person_protected = SourceAccessInput(
        source_id=str(uuid4()),
        source_kind="employees",
        policy_model_access_level=DatasetModelAccessLevel.DETAIL,
        has_explicit_policy=True,
        person_related=True,
        protected_summary_available=True,
    )
    assert (
        resolve_effective_model_access(
            candidate=strong_candidate,
            sources=(person_protected,),
            purpose="summary_qa",
        ).allowed
        is True
    )
    assert (
        resolve_effective_model_access(
            candidate=strong_candidate,
            sources=(person_protected,),
            purpose="sample_inspect",
        ).allowed
        is False
    )

    # 临时 Excel 输入仅允许结构级 schema，绝不发送行样本或明细。
    excel_source = SourceAccessInput(
        source_id="excel:file",
        source_kind="excel",
        policy_model_access_level=DatasetModelAccessLevel.SCHEMA,
        has_explicit_policy=True,
    )
    assert (
        resolve_effective_model_access(
            candidate=strong_candidate,
            sources=(excel_source,),
            purpose="structure_proposal",
        ).effective_level
        is DatasetModelAccessLevel.SCHEMA
    )
    assert (
        resolve_effective_model_access(
            candidate=strong_candidate,
            sources=(excel_source,),
            purpose="summary_qa",
        ).allowed
        is False
    )


def test_multi_source_and_tenant_config_intersection_matrix() -> None:
    """多来源取最低策略交集，且租户级配置允许档位单向收紧生效。"""
    candidate = ModelAccessCandidate(
        model_id=uuid4(),
        model_name="qwen-plus",
        provider_code="dashscope_cn",
        tenant_authorized=True,
        tenant_max_level=DatasetModelAccessLevel.DETAIL,
    )
    src_detail = SourceAccessInput(
        source_id="s1",
        source_kind="external",
        policy_model_access_level=DatasetModelAccessLevel.DETAIL,
    )
    src_schema = SourceAccessInput(
        source_id="s2",
        source_kind="file",
        policy_model_access_level=DatasetModelAccessLevel.SCHEMA,
    )
    # 跨源组合：一个 detail + 一个 schema -> 策略交集为 schema，summary_qa 必须拒绝。
    mixed = resolve_effective_model_access(
        candidate=candidate,
        sources=(src_detail, src_schema),
        purpose="summary_qa",
    )
    assert mixed.allowed is False
    assert mixed.policy_level is DatasetModelAccessLevel.SCHEMA
    assert mixed.denied_reason == "policy_tier_insufficient"

    # 租户配置将允许档位收紧到仅 schema 时，即便模型与数据源均授权 summary，仍被拒绝。
    restricted = resolve_effective_model_access(
        candidate=candidate,
        sources=(src_detail,),
        purpose="summary_qa",
        tenant_allowed_levels=(DatasetModelAccessLevel.NONE, DatasetModelAccessLevel.SCHEMA),
    )
    assert restricted.allowed is False
    assert restricted.model_level is DatasetModelAccessLevel.SCHEMA
    assert restricted.denied_reason == "model_tier_insufficient"


def test_select_qualified_model_candidate_revalidates_backup_and_aborts_when_insufficient() -> None:
    """主备切换必须逐模型重验：备选档位不足时立即停止发送，绝不降级乱发或越过备选继续发。"""
    source = SourceAccessInput(
        source_id="s-market",
        source_kind="external",
        policy_model_access_level=DatasetModelAccessLevel.SUMMARY,
    )
    primary = ModelAccessCandidate(
        model_id=uuid4(),
        model_name="primary-summary",
        provider_code="dashscope_cn",
        tenant_authorized=True,
        tenant_max_level=DatasetModelAccessLevel.SUMMARY,
        is_backup=False,
    )
    weak_backup = ModelAccessCandidate(
        model_id=uuid4(),
        model_name="backup-schema-only",
        provider_code="deepseek",
        tenant_authorized=True,
        tenant_max_level=DatasetModelAccessLevel.SCHEMA,
        is_backup=True,
    )
    strong_backup = ModelAccessCandidate(
        model_id=uuid4(),
        model_name="backup-detail",
        provider_code="deepseek",
        tenant_authorized=True,
        tenant_max_level=DatasetModelAccessLevel.DETAIL,
        is_backup=True,
    )

    # 1. 主模型失败后切换到档位不足的备选模型 -> 立即停止发送，不降级。
    selected, decision = select_qualified_model_candidate(
        (primary, weak_backup),
        sources=(source,),
        purpose="summary_qa",
        failed_model_ids=(primary.model_id,),
    )
    assert selected is None
    assert decision.allowed is False
    assert decision.denied_reason == "fallback_model_tier_insufficient"
    assert decision.effective_level is DatasetModelAccessLevel.NONE

    # 2. 备选模型档位足够时，切备重验通过，并严格按最小必要档位 summary 生效。
    selected_ok, decision_ok = select_qualified_model_candidate(
        (primary, strong_backup),
        sources=(source,),
        purpose="summary_qa",
        failed_model_ids=(primary.model_id,),
    )
    assert selected_ok is strong_backup
    assert decision_ok.allowed is True
    assert decision_ok.effective_level is DatasetModelAccessLevel.SUMMARY
    assert decision_ok.used_model_id == strong_backup.model_id


@dataclass
class _StubInnerModel(Model):
    """用于网关主备切换单元测试的受控内层模型。"""

    model_label: str
    calls: list[str]
    fail_with: Exception | None = None

    @property
    def model_name(self) -> str:
        return self.model_label

    @property
    def system(self) -> str:
        return "stub"

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        del messages, model_settings, model_request_parameters
        self.calls.append(self.model_label)
        if self.fail_with is not None:
            raise self.fail_with
        return ModelResponse(parts=[TextPart("汇总结论正确")])


def test_gateway_failover_revalidates_backup_before_sending_and_releases_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主模型 429 触发备切时，GatewayModel 必须先重验备选档位；备选不足时绝不调用备选模型并释放配额预扣。"""
    import asyncio

    tenant_id = uuid4()
    primary_id = uuid4()
    backup_id = uuid4()
    reservation_id = uuid4()

    route = ResolvedSceneRoute(
        scene=AiScene.ANALYSIS_CHAT,
        key_source=AiKeySource.PLATFORM,
        prompt_version="v1",
        primary=ResolvedModelTarget(
            model_id=primary_id,
            provider_code=AiProviderCode.DASHSCOPE_CN,
            model_name="primary-model",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            api_key="k1",
            input_price_per_million=Decimal("1"),
            output_price_per_million=Decimal("2"),
        ),
        backup=ResolvedModelTarget(
            model_id=backup_id,
            provider_code=AiProviderCode.DEEPSEEK,
            model_name="backup-weak-model",
            base_url="https://api.deepseek.com/v1",
            api_key="k2",
            input_price_per_million=Decimal("1"),
            output_price_per_million=Decimal("2"),
        ),
        monthly_token_quota=100_000,
        requests_per_user_per_minute=30,
        model_timeout_seconds=10,
    )

    calls: list[str] = []
    rate_limit_error = ModelHTTPError(status_code=429, model_name="primary-model")
    primary_stub = _StubInnerModel("primary-model", calls, fail_with=rate_limit_error)
    backup_stub = _StubInnerModel("backup-weak-model", calls, fail_with=None)

    def builder(target: ResolvedModelTarget, _timeout: float) -> tuple[Model, httpx.AsyncClient | None]:
        return (primary_stub if target.model_id == primary_id else backup_stub), None

    class _DummySession:
        @asynccontextmanager
        async def begin(self) -> AsyncGenerator[_DummySession]:
            yield self

    @asynccontextmanager
    async def _session_factory() -> AsyncGenerator[_DummySession]:
        yield _DummySession()

    gateway = GatewayModel(
        route=route,
        platform_session_factory=cast(async_sessionmaker[AsyncSession], _session_factory),
        tenant_id=tenant_id,
        account_id=uuid4(),
        employee_id=uuid4(),
        run_id=uuid4(),
        clock=lambda: datetime(2026, 4, 1, tzinfo=UTC),
        inner_model_builder=builder,
    )

    source = SourceAccessInput(
        source_id=str(uuid4()),
        source_kind="external",
        policy_model_access_level=DatasetModelAccessLevel.SUMMARY,
    )
    # 主模型获准 summary，备选模型仅获准 schema。
    tier_grants = {
        primary_id: DatasetModelAccessLevel.SUMMARY,
        backup_id: DatasetModelAccessLevel.SCHEMA,
    }
    checked_targets: list[tuple[UUID, bool]] = []

    # 配置中心未就绪时必须严格 Fail-Fast（抛出 AI_UNAVAILABLE），严禁 fail-open 放开全部档位。
    monkeypatch.setattr(
        "app.modules.analysis.model_access.get_tenant_config_value",
        lambda _key, _tenant_id: (_ for _ in ()).throw(ConfigStoreNotReady("not ready")),
    )
    monkeypatch.setattr(
        "app.modules.analysis.model_access.get_tenant_override_config_value",
        lambda _key, _tenant_id: (_ for _ in ()).throw(ConfigStoreNotReady("not ready")),
    )
    with pytest.raises(AppError) as levels_err:
        read_tenant_allowed_model_access_levels(tenant_id)
    assert levels_err.value.code is ErrorCode.AI_UNAVAILABLE

    with pytest.raises(AppError) as grants_err:
        read_tenant_model_tier_grants(tenant_id)
    assert grants_err.value.code is ErrorCode.AI_UNAVAILABLE

    # 持久化配置就绪后，新接入未登记模型默认 NONE（ADR 0024 Q16）。
    monkeypatch.setattr(
        "app.modules.analysis.model_access.read_tenant_allowed_model_access_levels",
        lambda _tid: frozenset(MODEL_ACCESS_ORDER),
    )
    monkeypatch.setattr(
        "app.modules.analysis.model_access.read_tenant_model_tier_grants",
        lambda _tid: tier_grants,
    )

    async def authorize_target(
        model_id: UUID,
        model_name: str,
        provider_code: str,
        is_backup: bool,
    ) -> tuple[str, UUID]:
        checked_targets.append((model_id, is_backup))
        decision = ensure_model_target_authorized(
            model_id=model_id,
            model_name=model_name,
            provider_code=provider_code,
            is_backup=is_backup,
            tenant_id=tenant_id,
            sources=(source,),
            purpose="summary_qa",
        )
        assert decision.used_model_id is not None
        return decision.effective_level.value, decision.used_model_id

    async def noop_check() -> None:
        return None

    gateway.analysis = AnalysisTurn(
        intent="facts",
        catalog=Catalog(datasets=(), types=(), nodes={}, edges=()),
        facts=Facts(
            node="N2",
            suppressed=False,
            items=(Fact(group=1, metric=1, operation="avg", value=10),),
        ),
        check=noop_check,
        retry_limit=1,
        authorize_target=authorize_target,
        audit={"rows": 1, "fields": 2},
    )

    finalize_mock = AsyncMock()
    monkeypatch.setattr(gateway, "_reserve_quota_if_platform", AsyncMock(return_value=reservation_id))
    monkeypatch.setattr(gateway, "_finalize_call", finalize_mock)

    with pytest.raises(AppError) as exc_info:
        asyncio.run(
            gateway.request(
                [ModelRequest(parts=[UserPromptPart(content="汇总结果")])],
                None,
                ModelRequestParameters(),
            )
        )

    assert exc_info.value.code is ErrorCode.PERMISSION_DENIED
    assert exc_info.value.detail is not None
    assert exc_info.value.detail["reason"] == "fallback_model_tier_insufficient"
    # 主模型与备选模型均经过重验；主模型触发过 429，但降权备选模型一次也未被调用！
    assert checked_targets == [(primary_id, False), (backup_id, True)]
    assert calls == ["primary-model"]
    # 最终一次 _finalize_call 必须以 AUTH_FAILED 审计并释放预扣配额（release_reservation=True），
    # 且切备被拒时审计档位已重置为 none（绝不残留主模型旧档位）。
    assert finalize_mock.await_count == 2
    assert finalize_mock.await_args_list[-1].kwargs["outcome"] is AiModelCallOutcome.AUTH_FAILED
    assert finalize_mock.await_args_list[-1].kwargs["release_reservation"] is True
    assert gateway.analysis.audit["effective_model_access_level"] == "none"
