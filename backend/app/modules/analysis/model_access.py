"""四档模型数据访问交集判定与主备切换重验（P1-08 / #315，遵循 ADR 0024 第五节 Q16）。

不注册为 AI 工具：模型数据访问档位与主备重验属于服务端安全门禁，严禁交由 AI 智能体自行调用或绕过。

核心不变量：
1. 有序四档级别：none < schema < summary < sample < detail；
2. 统一交集判定：
   有效档位 = min(模型对当前租户获准最高档位, 租户允许档位上限, 运行者与数据集五级策略交集, 来源类型与用途上限)；
3. 已授权范围内默认生效（无需逐次弹窗），但新接入未获授权模型默认 none，涉人未保护数据绝不升档至 sample/detail；
4. 最小必要原则：结构问答与改图提案仅发 schema，数据分析默认优先 summary，仅任务确需且交集允许时才使用 sample/detail；
5. 主备模型切换强制重验：若备选模型档位不足以承载本次请求所需级别，立即停止发送并返回明确错误，绝不降级乱发数据。
"""

import json
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal
from uuid import UUID

from app.auth.analysis_access import MODEL_ACCESS_RANK
from app.core.config_registry import ANALYSIS_MODEL_ACCESS_LEVELS_KEY, ANALYSIS_MODEL_TIER_GRANTS_KEY
from app.core.config_store import (
    ConfigStoreNotReady,
    get_tenant_config_value,
    get_tenant_override_config_value,
)
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import DatasetModelAccessLevel

type SourceKind = Literal["excel", "file", "derived", "external", "employees", "departments"]
type ModelAccessPurpose = Literal["structure_proposal", "summary_qa", "sample_inspect", "detail_analysis"]

MODEL_ACCESS_ORDER: Final[tuple[DatasetModelAccessLevel, ...]] = (
    DatasetModelAccessLevel.NONE,
    DatasetModelAccessLevel.SCHEMA,
    DatasetModelAccessLevel.SUMMARY,
    DatasetModelAccessLevel.SAMPLE,
    DatasetModelAccessLevel.DETAIL,
)

MODEL_ACCESS_LABELS_ZH: Final[Mapping[DatasetModelAccessLevel, str]] = MappingProxyType(
    {
        DatasetModelAccessLevel.NONE: "禁止外发",
        DatasetModelAccessLevel.SCHEMA: "结构",
        DatasetModelAccessLevel.SUMMARY: "汇总",
        DatasetModelAccessLevel.SAMPLE: "样本",
        DatasetModelAccessLevel.DETAIL: "明细",
    }
)

PURPOSE_DEFAULT_REQUIRED_LEVEL: Final[Mapping[ModelAccessPurpose, DatasetModelAccessLevel]] = MappingProxyType(
    {
        "structure_proposal": DatasetModelAccessLevel.SCHEMA,
        "summary_qa": DatasetModelAccessLevel.SUMMARY,
        "sample_inspect": DatasetModelAccessLevel.SAMPLE,
        "detail_analysis": DatasetModelAccessLevel.DETAIL,
    }
)

# 按用途限定可发送档位上限（落实最小必要原则，防止普通任务意外抬高外发级别）。
PURPOSE_MAX_LEVEL: Final[Mapping[ModelAccessPurpose, DatasetModelAccessLevel]] = MappingProxyType(
    {
        "structure_proposal": DatasetModelAccessLevel.SCHEMA,
        "summary_qa": DatasetModelAccessLevel.SUMMARY,
        "sample_inspect": DatasetModelAccessLevel.SAMPLE,
        "detail_analysis": DatasetModelAccessLevel.DETAIL,
    }
)


def level_rank(level: DatasetModelAccessLevel) -> int:
    """返回模型数据访问档位的有序权重（none=0 < schema=1 < summary=2 < sample=3 < detail=4）。"""
    return MODEL_ACCESS_RANK[level]


def parse_model_access_level(raw: object) -> DatasetModelAccessLevel:
    """严格解析模型数据访问档位，未知值一律 fail-closed 归为 NONE。"""
    if isinstance(raw, DatasetModelAccessLevel):
        return raw
    if isinstance(raw, str):
        try:
            return DatasetModelAccessLevel(raw.strip().lower())
        except ValueError:
            return DatasetModelAccessLevel.NONE
    return DatasetModelAccessLevel.NONE


def model_access_label_zh(level: DatasetModelAccessLevel) -> str:
    """返回面向界面的简体中文档位名称。"""
    return MODEL_ACCESS_LABELS_ZH[level]


def min_model_access_level(*levels: DatasetModelAccessLevel) -> DatasetModelAccessLevel:
    """取多个访问档位的交集（最低档）；空输入按 fail-closed 返回 NONE。"""
    if not levels:
        return DatasetModelAccessLevel.NONE
    return min(levels, key=level_rank)


def max_model_access_level(*levels: DatasetModelAccessLevel) -> DatasetModelAccessLevel:
    """取多个访问档位中的最高档；空输入返回 NONE。"""
    if not levels:
        return DatasetModelAccessLevel.NONE
    return max(levels, key=level_rank)


def level_allows(granted: DatasetModelAccessLevel, required: DatasetModelAccessLevel) -> bool:
    """判定已获准上限是否足以承载目标档位（NONE 永不允许任何外发）。"""
    if granted is DatasetModelAccessLevel.NONE or required is DatasetModelAccessLevel.NONE:
        return False
    return level_rank(granted) >= level_rank(required)


@dataclass(frozen=True, slots=True)
class SourceAccessInput:
    """单个分析来源在本次外发判定中的权限与保护摘要。"""

    source_id: str
    source_kind: SourceKind
    policy_model_access_level: DatasetModelAccessLevel
    has_explicit_policy: bool = True
    uses_legacy_object_grants: bool = False
    person_related: bool = False
    protected_summary_available: bool = False
    has_masked_or_hidden_columns: bool = False


@dataclass(frozen=True, slots=True)
class ModelAccessCandidate:
    """待核验的模型候选（主模型或备选模型）及其在本租户的授权档位。"""

    model_id: UUID
    model_name: str
    provider_code: str
    tenant_authorized: bool
    tenant_max_level: DatasetModelAccessLevel
    is_backup: bool = False


@dataclass(frozen=True, slots=True)
class EffectiveModelAccessDecision:
    """四档模型数据访问统一交集判定结果。"""

    allowed: bool
    effective_level: DatasetModelAccessLevel
    ceiling_level: DatasetModelAccessLevel
    required_level: DatasetModelAccessLevel
    model_level: DatasetModelAccessLevel
    policy_level: DatasetModelAccessLevel
    source_purpose_cap: DatasetModelAccessLevel
    requires_per_call_prompt: bool
    used_model_id: UUID | None
    denied_reason: str | None = None
    denied_message: str | None = None


def required_level_for_purpose(
    purpose: ModelAccessPurpose,
    *,
    requested_level: DatasetModelAccessLevel | None = None,
) -> DatasetModelAccessLevel:
    """按最小必要原则计算任务所需的模型数据访问档位：默认结构用 schema，分析优先 summary。"""
    default_level = PURPOSE_DEFAULT_REQUIRED_LEVEL[purpose]
    if requested_level is None:
        return default_level
    if requested_level is DatasetModelAccessLevel.NONE:
        return DatasetModelAccessLevel.NONE
    purpose_cap = PURPOSE_MAX_LEVEL[purpose]
    return min_model_access_level(requested_level, purpose_cap)


def _single_source_cap(source: SourceAccessInput, *, purpose: ModelAccessPurpose) -> DatasetModelAccessLevel:
    """按来源类型与涉人保护状态计算单来源可发送上限。"""
    # 临时零落盘本地表格仅可外发本次已批准的结构代号，绝不外发行数据。
    if source.source_kind == "excel":
        return DatasetModelAccessLevel.SCHEMA
    # 涉人数据绝不外发明细或样本；仅在已有保护汇总凭据时最高允许 summary，其余上限 schema。
    if source.person_related:
        if source.protected_summary_available:
            return DatasetModelAccessLevel.SUMMARY
        return DatasetModelAccessLevel.SCHEMA
    # 过渡期旧对象授权数据集仅在已有受保护汇总凭据时允许 summary，其余仅结构 schema。
    if source.uses_legacy_object_grants:
        if source.protected_summary_available:
            return DatasetModelAccessLevel.SUMMARY
        return DatasetModelAccessLevel.SCHEMA
    # 非涉人已授权外部库表、持久文件与部门来源在来源类型上支持四档，最终受策略、模型和用途交集封顶。
    return PURPOSE_MAX_LEVEL[purpose]


def source_purpose_ceiling(
    sources: Sequence[SourceAccessInput],
    *,
    purpose: ModelAccessPurpose,
) -> DatasetModelAccessLevel:
    """计算全部来源在当前任务用途下的交集上限。"""
    purpose_cap = PURPOSE_MAX_LEVEL[purpose]
    if not sources:
        # 无数据来源（如纯目录/节点类型询问）仅允许结构级。
        return min_model_access_level(DatasetModelAccessLevel.SCHEMA, purpose_cap)
    per_source = [_single_source_cap(src, purpose=purpose) for src in sources]
    return min_model_access_level(*per_source, purpose_cap)


def _policy_ceiling(sources: Sequence[SourceAccessInput], *, purpose: ModelAccessPurpose) -> DatasetModelAccessLevel:
    """计算全部来源的数据集五级策略模型访问交集。"""
    if not sources:
        return DatasetModelAccessLevel.SCHEMA if purpose == "structure_proposal" else DatasetModelAccessLevel.NONE
    levels: list[DatasetModelAccessLevel] = []
    for src in sources:
        if src.source_kind == "excel":
            # 纯文件临时输入已由用户在本画布显式确认结构，无后台库表策略行，最高允许结构级。
            levels.append(DatasetModelAccessLevel.SCHEMA)
            continue
        if src.uses_legacy_object_grants:
            # 过渡期旧对象授权：结构提案允许 schema；已持同次运行受保护汇总凭据时允许 summary。
            levels.append(
                DatasetModelAccessLevel.SUMMARY if src.protected_summary_available else DatasetModelAccessLevel.SCHEMA
            )
            continue
        if not src.has_explicit_policy:
            # 新接入或未配置策略的数据集一律按 NONE 拒绝，禁止默认全租户可读/可外发。
            levels.append(DatasetModelAccessLevel.NONE)
            continue
        levels.append(src.policy_model_access_level)
    return min_model_access_level(*levels)


def _tenant_allowed_set(
    allowed_levels: Collection[DatasetModelAccessLevel] | None,
) -> frozenset[DatasetModelAccessLevel]:
    if allowed_levels is None:
        return frozenset(DatasetModelAccessLevel)
    return frozenset(allowed_levels)


def _highest_allowed_within(
    cap: DatasetModelAccessLevel,
    allowed_set: frozenset[DatasetModelAccessLevel],
) -> DatasetModelAccessLevel:
    eligible = [
        lvl
        for lvl in allowed_set
        if lvl is not DatasetModelAccessLevel.NONE and MODEL_ACCESS_RANK[lvl] <= MODEL_ACCESS_RANK[cap]
    ]
    return max_model_access_level(*eligible) if eligible else DatasetModelAccessLevel.NONE


def select_allowed_tier_within_ceiling(
    *,
    ceiling: DatasetModelAccessLevel,
    requested: DatasetModelAccessLevel,
    tenant_allowed_levels: Collection[DatasetModelAccessLevel] | None,
) -> DatasetModelAccessLevel:
    """在交集上限与请求档位内选取租户实际开放的最高合法档位（严格按集合成员判定，绝不放行缺口档位）。"""
    if ceiling is DatasetModelAccessLevel.NONE or requested is DatasetModelAccessLevel.NONE:
        return DatasetModelAccessLevel.NONE
    cap = min_model_access_level(ceiling, requested)
    allowed_set = _tenant_allowed_set(tenant_allowed_levels)
    return _highest_allowed_within(cap, allowed_set)


def resolve_effective_model_access(
    *,
    candidate: ModelAccessCandidate,
    sources: Sequence[SourceAccessInput],
    purpose: ModelAccessPurpose,
    requested_level: DatasetModelAccessLevel | None = None,
    tenant_allowed_levels: Collection[DatasetModelAccessLevel] | None = None,
) -> EffectiveModelAccessDecision:
    """四档模型数据访问统一交集判定器（已授权内默认生效、最小必要原则、按集合精确成员拦截配置缺口）。"""
    required = required_level_for_purpose(purpose, requested_level=requested_level)
    allowed_set = _tenant_allowed_set(tenant_allowed_levels)
    model_level = (
        _highest_allowed_within(candidate.tenant_max_level, allowed_set)
        if candidate.tenant_authorized
        else DatasetModelAccessLevel.NONE
    )
    policy_level = _policy_ceiling(sources, purpose=purpose)
    src_purpose_cap = source_purpose_ceiling(sources, purpose=purpose)
    ceiling = min_model_access_level(model_level, policy_level, src_purpose_cap)

    if required is DatasetModelAccessLevel.NONE:
        return EffectiveModelAccessDecision(
            allowed=False,
            effective_level=DatasetModelAccessLevel.NONE,
            ceiling_level=ceiling,
            required_level=required,
            model_level=model_level,
            policy_level=policy_level,
            source_purpose_cap=src_purpose_cap,
            requires_per_call_prompt=False,
            used_model_id=None,
            denied_reason="invalid_required_level",
            denied_message="当前请求未声明合法的模型数据访问档位，已停止发送",
        )

    if not candidate.tenant_authorized or model_level is DatasetModelAccessLevel.NONE:
        role_text = "备选模型" if candidate.is_backup else "当前模型"
        return EffectiveModelAccessDecision(
            allowed=False,
            effective_level=DatasetModelAccessLevel.NONE,
            ceiling_level=DatasetModelAccessLevel.NONE,
            required_level=required,
            model_level=DatasetModelAccessLevel.NONE,
            policy_level=policy_level,
            source_purpose_cap=src_purpose_cap,
            requires_per_call_prompt=False,
            used_model_id=None,
            denied_reason="fallback_model_not_authorized" if candidate.is_backup else "model_not_authorized",
            denied_message=f"{role_text}未获本租户数据访问授权，已停止发送",
        )

    if not level_allows(ceiling, required):
        req_zh = model_access_label_zh(required)
        if not level_allows(model_level, required):
            role_text = "备选模型" if candidate.is_backup else "当前模型"
            reason = "fallback_model_tier_insufficient" if candidate.is_backup else "model_tier_insufficient"
            msg = (
                f"{role_text}获准最高档位为「{model_access_label_zh(model_level)}」，"
                f"不足以承载本次所需的「{req_zh}」访问级别，已停止发送"
            )
        elif not level_allows(policy_level, required):
            reason = "policy_tier_insufficient"
            msg = (
                f"当前运行者的数据集策略仅允许「{model_access_label_zh(policy_level)}」模型访问，"
                f"不足以承载本次所需的「{req_zh}」级别，已停止发送"
            )
        else:
            reason = "source_purpose_cap_exceeded"
            msg = (
                f"当前数据来源与安全保护规则上限为「{model_access_label_zh(src_purpose_cap)}」，"
                f"不支持按「{req_zh}」级别发送给模型"
            )
        return EffectiveModelAccessDecision(
            allowed=False,
            effective_level=DatasetModelAccessLevel.NONE,
            ceiling_level=ceiling,
            required_level=required,
            model_level=model_level,
            policy_level=policy_level,
            source_purpose_cap=src_purpose_cap,
            requires_per_call_prompt=False,
            used_model_id=None,
            denied_reason=reason,
            denied_message=msg,
        )

    # 严格按实际发送档做集合成员校验：若租户档位子集存在缺口（如 schema,detail 移除了 summary），
    # 绝不得用更高档位 detail 反向放行已移除的 summary 档（主备模型一律零调用）。
    if required not in allowed_set:
        req_zh = model_access_label_zh(required)
        reason = "fallback_tenant_tier_not_allowed" if candidate.is_backup else "tenant_tier_not_allowed"
        return EffectiveModelAccessDecision(
            allowed=False,
            effective_level=DatasetModelAccessLevel.NONE,
            ceiling_level=ceiling,
            required_level=required,
            model_level=model_level,
            policy_level=policy_level,
            source_purpose_cap=src_purpose_cap,
            requires_per_call_prompt=False,
            used_model_id=None,
            denied_reason=reason,
            denied_message=f"当前租户未开放「{req_zh}」模型数据访问档位，已停止发送",
        )

    # 最小必要原则：在交集允许范围内仅按任务所需最小档位生效，且在已授权范围内默认生效（无需逐次弹窗）。
    effective = min_model_access_level(ceiling, required)
    return EffectiveModelAccessDecision(
        allowed=True,
        effective_level=effective,
        ceiling_level=ceiling,
        required_level=required,
        model_level=model_level,
        policy_level=policy_level,
        source_purpose_cap=src_purpose_cap,
        requires_per_call_prompt=False,
        used_model_id=candidate.model_id,
        denied_reason=None,
        denied_message=None,
    )


def select_qualified_model_candidate(
    candidates: Sequence[ModelAccessCandidate],
    *,
    sources: Sequence[SourceAccessInput],
    purpose: ModelAccessPurpose,
    requested_level: DatasetModelAccessLevel | None = None,
    tenant_allowed_levels: Collection[DatasetModelAccessLevel] | None = None,
    failed_model_ids: Collection[UUID] = (),
) -> tuple[ModelAccessCandidate | None, EffectiveModelAccessDecision]:
    """在主备模型链上逐模型重新校验四档访问权限：主模型失败切备选时必须重验，备选档位不足立停不降级乱发。"""
    failed = set(failed_model_ids)
    last_denied: EffectiveModelAccessDecision | None = None
    for candidate in candidates:
        if candidate.model_id in failed:
            continue
        decision = resolve_effective_model_access(
            candidate=candidate,
            sources=sources,
            purpose=purpose,
            requested_level=requested_level,
            tenant_allowed_levels=tenant_allowed_levels,
        )
        if decision.allowed:
            return candidate, decision
        last_denied = decision
        # 主模型已不可用而回退到备选模型时，若备选模型档位不足，立即停止发送，绝不继续跳过或降级发送。
        if candidate.is_backup:
            return None, decision

    if last_denied is not None:
        return None, last_denied

    required = required_level_for_purpose(purpose, requested_level=requested_level)
    return None, EffectiveModelAccessDecision(
        allowed=False,
        effective_level=DatasetModelAccessLevel.NONE,
        ceiling_level=DatasetModelAccessLevel.NONE,
        required_level=required,
        model_level=DatasetModelAccessLevel.NONE,
        policy_level=_policy_ceiling(sources, purpose=purpose),
        source_purpose_cap=source_purpose_ceiling(sources, purpose=purpose),
        requires_per_call_prompt=False,
        used_model_id=None,
        denied_reason="no_qualified_model",
        denied_message="当前场景没有满足数据访问档位要求的可用模型，已停止发送",
    )


def read_tenant_allowed_model_access_levels(tenant_id: UUID) -> frozenset[DatasetModelAccessLevel]:
    """从系统配置读取当前租户允许的模型数据访问档位集合（配置未就绪严格 Fail-Fast 阻断，绝不放开）。"""
    try:
        raw = get_tenant_config_value(ANALYSIS_MODEL_ACCESS_LEVELS_KEY, tenant_id)
    except ConfigStoreNotReady as exc:
        raise AppError(ErrorCode.AI_UNAVAILABLE, "租户模型访问档位配置未就绪，已停止发送") from exc
    if not isinstance(raw, str) or not raw.strip():
        return frozenset({DatasetModelAccessLevel.NONE})
    parsed = {parse_model_access_level(part) for part in raw.split(",") if part.strip()}
    return frozenset(parsed) if parsed else frozenset({DatasetModelAccessLevel.NONE})


logger = logging.getLogger(__name__)


def _parse_model_tier_grants_raw(raw: object, *, tenant_id: UUID) -> dict[UUID, DatasetModelAccessLevel]:
    """严格解析租户逐模型授权 JSON；任何损坏格式/非法键/非法档位均记录脱敏告警并 Fail-Fast。"""
    if raw is None:
        return {}
    if not isinstance(raw, str):
        logger.warning(
            "租户逐模型数据访问授权配置类型异常",
            extra={"tenant_id": str(tenant_id), "reason": "not_string"},
        )
        raise AppError(
            ErrorCode.AI_UNAVAILABLE,
            "租户逐模型数据访问授权配置已损坏，已按安全策略停止发送",
            detail={"reason": "model_tier_grants_corrupted"},
        )
    stripped = raw.strip()
    if not stripped:
        return {}
    try:
        decoded = json.loads(stripped)
    except ValueError:
        logger.warning(
            "租户逐模型数据访问授权配置 JSON 解析失败",
            extra={"tenant_id": str(tenant_id), "reason": "invalid_json"},
        )
        raise AppError(
            ErrorCode.AI_UNAVAILABLE,
            "租户逐模型数据访问授权配置已损坏，已按安全策略停止发送",
            detail={"reason": "model_tier_grants_corrupted"},
        ) from None
    if not isinstance(decoded, Mapping):
        logger.warning(
            "租户逐模型数据访问授权配置根节点非 JSON 对象",
            extra={"tenant_id": str(tenant_id), "reason": "not_mapping"},
        )
        raise AppError(
            ErrorCode.AI_UNAVAILABLE,
            "租户逐模型数据访问授权配置已损坏，已按安全策略停止发送",
            detail={"reason": "model_tier_grants_corrupted"},
        )
    grants: dict[UUID, DatasetModelAccessLevel] = {}
    valid_level_values = {lv.value for lv in DatasetModelAccessLevel}
    for raw_key, raw_level in decoded.items():
        if not isinstance(raw_key, str) or raw_key == "*":
            logger.warning(
                "租户逐模型数据访问授权配置包含非法模型键或通配符",
                extra={"tenant_id": str(tenant_id), "reason": "invalid_key"},
            )
            raise AppError(
                ErrorCode.AI_UNAVAILABLE,
                "租户逐模型数据访问授权配置已损坏，已按安全策略停止发送",
                detail={"reason": "model_tier_grants_corrupted"},
            )
        try:
            model_uuid = UUID(raw_key)
        except ValueError:
            logger.warning(
                "租户逐模型数据访问授权配置包含无效 UUID 键",
                extra={"tenant_id": str(tenant_id), "reason": "invalid_uuid_key"},
            )
            raise AppError(
                ErrorCode.AI_UNAVAILABLE,
                "租户逐模型数据访问授权配置已损坏，已按安全策略停止发送",
                detail={"reason": "model_tier_grants_corrupted"},
            ) from None
        if not isinstance(raw_level, str) or raw_level.strip().lower() not in valid_level_values:
            logger.warning(
                "租户逐模型数据访问授权配置包含非法档位值",
                extra={"tenant_id": str(tenant_id), "reason": "invalid_level"},
            )
            raise AppError(
                ErrorCode.AI_UNAVAILABLE,
                "租户逐模型数据访问授权配置已损坏，已按安全策略停止发送",
                detail={"reason": "model_tier_grants_corrupted"},
            )
        grants[model_uuid] = parse_model_access_level(raw_level)
    return grants


def read_tenant_model_tier_grants(tenant_id: UUID) -> dict[UUID, DatasetModelAccessLevel]:
    """从租户持久化配置读取逐模型授权映射；未显式覆盖默认空映射（未登记模型 NONE），配置损坏/未就绪严格 Fail-Fast。"""
    try:
        raw = get_tenant_override_config_value(ANALYSIS_MODEL_TIER_GRANTS_KEY, tenant_id)
    except ConfigStoreNotReady as exc:
        raise AppError(ErrorCode.AI_UNAVAILABLE, "租户逐模型数据访问授权配置未就绪，已停止发送") from exc
    return _parse_model_tier_grants_raw(raw, tenant_id=tenant_id)


def inspect_tenant_model_tier_grants(tenant_id: UUID) -> tuple[dict[UUID, DatasetModelAccessLevel], bool]:
    """仅供租户 AI 管理页读取当前逐模型授权映射及是否损坏标记（用于界面警示并由管理员修复）。"""
    try:
        return read_tenant_model_tier_grants(tenant_id), False
    except AppError as exc:
        if isinstance(exc.detail, dict) and exc.detail.get("reason") == "model_tier_grants_corrupted":
            return {}, True
        raise


type TenantModelTierGrants = Mapping[UUID, DatasetModelAccessLevel | str]


def build_model_candidate_from_route_target(
    *,
    model_id: UUID,
    model_name: str,
    provider_code: str,
    is_backup: bool,
    tenant_id: UUID,
    model_tier_grants: Mapping[UUID, DatasetModelAccessLevel | str] | None = None,
) -> ModelAccessCandidate:
    """结合租户持久化逐模型授权配置构造模型候选；任何未获租户显式授权的新模型默认 NONE（ADR 0024 Q16）。"""
    grants = (
        {k: parse_model_access_level(v) for k, v in model_tier_grants.items()}
        if model_tier_grants is not None
        else read_tenant_model_tier_grants(tenant_id)
    )
    level = grants.get(model_id, DatasetModelAccessLevel.NONE)
    return ModelAccessCandidate(
        model_id=model_id,
        model_name=model_name,
        provider_code=provider_code,
        tenant_authorized=level is not DatasetModelAccessLevel.NONE,
        tenant_max_level=level,
        is_backup=is_backup,
    )


def ensure_model_target_authorized(
    *,
    model_id: UUID,
    model_name: str,
    provider_code: str,
    is_backup: bool,
    tenant_id: UUID,
    sources: Sequence[SourceAccessInput],
    purpose: ModelAccessPurpose,
    requested_level: DatasetModelAccessLevel | None = None,
) -> EffectiveModelAccessDecision:
    """在发送给主模型或备选模型前实时重验四档访问授权，不合格立即抛出明确 PERMISSION_DENIED 错误。"""
    tenant_levels = read_tenant_allowed_model_access_levels(tenant_id)
    candidate = build_model_candidate_from_route_target(
        model_id=model_id,
        model_name=model_name,
        provider_code=provider_code,
        is_backup=is_backup,
        tenant_id=tenant_id,
    )
    decision = resolve_effective_model_access(
        candidate=candidate,
        sources=sources,
        purpose=purpose,
        requested_level=requested_level,
        tenant_allowed_levels=tenant_levels,
    )
    if not decision.allowed:
        backup_denied_reasons = {"fallback_model_tier_insufficient", "fallback_model_not_authorized"}
        reason_code = (
            "fallback_model_tier_insufficient"
            if is_backup and decision.denied_reason in backup_denied_reasons
            else "model_access_denied"
        )
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            decision.denied_message or "模型数据访问档位不足，已停止发送",
            detail={
                "reason": reason_code,
                "denied_reason": decision.denied_reason or "denied",
                "model_id": str(model_id),
                "required_level": decision.required_level.value,
                "ceiling_level": decision.ceiling_level.value,
            },
        )
    return decision


__all__ = [
    "MODEL_ACCESS_LABELS_ZH",
    "MODEL_ACCESS_ORDER",
    "PURPOSE_DEFAULT_REQUIRED_LEVEL",
    "PURPOSE_MAX_LEVEL",
    "EffectiveModelAccessDecision",
    "ModelAccessCandidate",
    "ModelAccessPurpose",
    "SourceAccessInput",
    "SourceKind",
    "TenantModelTierGrants",
    "build_model_candidate_from_route_target",
    "ensure_model_target_authorized",
    "level_allows",
    "level_rank",
    "max_model_access_level",
    "min_model_access_level",
    "model_access_label_zh",
    "parse_model_access_level",
    "read_tenant_allowed_model_access_levels",
    "read_tenant_model_tier_grants",
    "required_level_for_purpose",
    "resolve_effective_model_access",
    "select_allowed_tier_within_ceiling",
    "select_qualified_model_candidate",
    "source_purpose_ceiling",
]
