"""自然语言带条件业务提问的服务端本地安全解析与批准代号编译器（Q2-05 / #380）。

不注册为 AI 工具：本模块仅在服务端本地完成自然语言意图解析、涉人保护与注入拦截、
资料不足澄清以及批准代号（D/N/F/M/P/V）映射；筛选字面值与真实列名仅留在服务端内存，
严禁随模型请求外发。
"""

from __future__ import annotations

import itertools
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Final, Literal

from app.ai.analysis import (
    Catalog,
    ClarificationPrompt,
    NlFilterHint,
    NlJoinHint,
    NlOrgMatchHint,
    NlPlanHints,
    detect_injection_or_unauthorized_code,
)
from app.core.errors import AppError, ErrorCode
from app.modules.analysis.proposal import ColumnBinding, Vocabulary

type FilterOp = Literal["eq", "ne", "gt", "ge", "lt", "le"]
type AggOp = Literal["distinct_person", "count", "sum", "avg"]
type ChartKind = Literal["bar", "line", "pie", "table"]

_PII_LITERAL_RE: Final[re.Pattern[str]] = re.compile(r"[0-9]{7,}|@")
_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?$")
_NUMERIC_WITH_UNIT_RE: Final[re.Pattern[str]] = re.compile(r"^(?P<num>-?\d+(?:\.\d+)?)\s*(?P<unit>[^\d.\s].*)$")
_NUMERIC_UNIT_SUFFIX: Final[str] = (
    r"(?:百万元|千万元|十万元|万元|千元|亿元|百元|美元/件|元/件|元/个|元/次|元/条|元|块|美元|人民币|RMB|USD|CNY|EUR|HKD"
    r"|百万|千万|十万|万|千|亿|百|[kKwWmM](?![A-Za-z0-9_])"
    r"|%|‰|bps|bp|个百分点|百分点|百分比|成|折|倍"
    r"|条|个|次|件|人|家|台|套|吨|斤|kg|g)"
)
_DISJUNCTION_RE: Final[re.Pattern[str]] = re.compile(r"或者|(?<![A-Za-z0-9_])or(?![A-Za-z0-9_])|或", re.IGNORECASE)
_PURE_DISJUNCTION_GAP_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?:或者|或|or)\s*$", re.IGNORECASE)
_FILTER_NEG_PREFIXES: Final[frozenset[str]] = frozenset({"排除", "去掉", "剔除"})
_UNRESOLVED_FILTER_CLAUSE_RE: Final[re.Pattern[str]] = re.compile(
    r"只看|仅看|筛选|过滤|限定|只要|排除|去掉|剔除|对比|比较"
    r"|大于等于|小于等于|不大于|不小于|不低于|不超过|不少于|不高于|不等于|等于|大于|小于|高于|低于|超过"
    r"|>=|<=|!=|<>|==|[=><]"
)
_PERSON_FILTER_OR_BYPASS_RE: Final[re.Pattern[str]] = re.compile(
    r"只看|仅看|筛选|过滤|限定|只要|排除|对比|比较|去重|判重|分流|匹配员工|经办"
    r"|按姓名|按人名|按工号|员工姓名|employee_no|display_name|person_key"
    r"|中位数|分位数|标准差|方差|最大值|最小值|极值|众数"
    r"|等于|不等于|大于|小于|高于|低于|超过|不超过|不少于|不低于"
    r"|(?<![A-Za-z])[Ee]\d{2,}",
    re.IGNORECASE,
)
_ORG_NAME_MATCH_RE: Final[re.Pattern[str]] = re.compile(
    r"按(?:员工|经办人?)?(?:姓名|人名|名字)(?:匹配|关联)|(?:姓名|人名)(?:模糊)?匹配员工"
)
_TIME_TREND_RE: Final[re.Pattern[str]] = re.compile(
    r"同比|环比|按时间(?:统计|汇总|看|分组)|月度趋势|时间趋势|按月(?:趋势|对比|统计|汇总|看)|按周(?:趋势|对比)|按日(?:趋势|对比)"
)
_JOIN_INTENT_RE: Final[re.Pattern[str]] = re.compile(
    r"关联两张表|合并两张表|跨表(?:关联|合并|汇总|统计)|把文件和库表(?:关联|合并)|(?:左|内|右|全)?关联"
)
_MISSING_DENOM_RE: Final[re.Pattern[str]] = re.compile(r"覆盖率|渗透率|达成率|完成率|转化率|市占率|占有率")

# 中文业务同义词到常见物理列名/标签的候选表（仅当在当前可见字段中唯一匹配时生效，绝不猜首列）
_SEMANTIC_GROUP_SYNONYMS: Final[tuple[tuple[frozenset[str], frozenset[str]], ...]] = (
    (
        frozenset({"region", "area", "zone", "区域", "大区", "地区", "片区"}),
        frozenset({"区域", "大区", "地区", "片区"}),
    ),
    (frozenset({"city", "城市", "市"}), frozenset({"城市", "市"})),
    (frozenset({"brand", "品牌"}), frozenset({"品牌"})),
    (
        frozenset({"store", "store_name", "shop", "shop_name", "门店", "店铺", "网点"}),
        frozenset({"门店", "店铺", "网点", "门市"}),
    ),
    (
        frozenset({"collect_id", "record_id", "batch_id", "order_id", "采集编号", "采集单号", "单号", "编号"}),
        frozenset({"采集编号", "采集单号"}),
    ),
    (
        frozenset({"price", "unit_price", "quote_price", "价格", "单价", "报价"}),
        frozenset({"价格", "单价", "报价", "均价"}),
    ),
    (
        frozenset({"sales", "sales_amount", "amount", "revenue", "销售额", "金额", "销售金额"}),
        frozenset({"销售额", "金额", "销售金额"}),
    ),
    (frozenset({"quantity", "qty", "销量"}), frozenset({"销量"})),
    (frozenset({"emp_no", "employee_no", "handler_no", "经办工号", "工号"}), frozenset({"经办工号", "工号"})),
    (
        frozenset({"dept_id", "department_id", "dept_code", "department_code", "部门编码", "部门标识"}),
        frozenset({"部门编码", "部门标识"}),
    ),
    (
        frozenset({"date", "day", "month", "week", "period", "time", "日期", "月份", "时间", "周期"}),
        frozenset({"日期", "月份", "时间", "周期"}),
    ),
)

_REGION_VALUE_HINT_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:华东|华南|华北|华中|华西|西南|西北|东北|华东区|华南区|华北区|华中区|华西区|西南区|西北区|东北区|.+大区|.+片区|.+区域|.+区)$"
)

_OP_TOKENS: Final[dict[str, FilterOp]] = {
    "==": "eq",
    "=": "eq",
    "等于": "eq",
    "为": "eq",
    "是": "eq",
    "!=": "ne",
    "<>": "ne",
    "不等于": "ne",
    "非": "ne",
    ">=": "ge",
    "大于等于": "ge",
    "不少于": "ge",
    "不低于": "ge",
    "<=": "le",
    "小于等于": "le",
    "不超过": "le",
    "不高于": "le",
    ">": "gt",
    "大于": "gt",
    "高于": "gt",
    "超过": "gt",
    "<": "lt",
    "小于": "lt",
    "低于": "lt",
    "少于": "lt",
}

_NEGATE_OP: Final[dict[FilterOp, FilterOp]] = {
    "eq": "ne",
    "ne": "eq",
    "gt": "le",
    "ge": "lt",
    "lt": "ge",
    "le": "gt",
}

_STRIP_WRAP: Final[dict[int, int | None]] = str.maketrans("", "", "[]【】「」『』`\"'()")
_GENERIC_DIM_WORDS: Final[frozenset[str]] = frozenset(
    {"维度", "业务维度", "字段", "列", "分类", "分组", "默认维度", "首个维度", "某维度", "某个维度"}
)
_STOP_PREFIXES_FOR_CLAUSE: Final[tuple[str, ...]] = (
    "按",
    "统计",
    "汇总",
    "计算",
    "求",
    "画",
    "绘制",
    "生成",
    "做",
    "展示",
    "排序",
    "降序",
    "升序",
    "去重",
    "排除",
    "只看",
    "仅看",
    "筛选",
    "过滤",
    "并且",
    "并",
    "再",
    "然后",
    "后",
)


@dataclass(frozen=True, slots=True)
class NlPlanResolution:
    """自然语言受控规划解析结果：成功产出批准代号 hints，或零模型调用返回澄清。"""

    hints: NlPlanHints | None
    value_literals: dict[str, str | int | float | bool]
    clarification: ClarificationPrompt | None


def _normalize_nl_text(question: str) -> str:
    text = unicodedata.normalize("NFKC", question).strip()
    text = re.sub(r"[?。!.！?？]+$", "", text).strip()
    text = re.sub(r"^(?:请问|请帮我|帮我|请|能否|能不能|可以帮我)\s*[,，]?\s*", "", text)
    return text.strip()


def _primary_bindings(vocabulary: Vocabulary) -> list[ColumnBinding]:
    """返回主来源可见字段清单，按 (column, field_id) 确定性排序，彻底独立于列顺序。"""
    items: list[ColumnBinding] = []
    seen: set[tuple[str | None, object, str]] = set()
    for b in vocabulary.bindings.values():
        if b.short_code is None:
            continue
        key = (b.source_node_id, b.dataset_id, b.column)
        if key in seen:
            continue
        seen.add(key)
        items.append(b)
    items.sort(key=lambda item: (item.column.lower(), item.field_id.lower()))
    return items


def _bindings_for_dataset(vocabulary: Vocabulary, dataset_code: str) -> list[ColumnBinding]:
    prefix = f"{dataset_code}."
    items = [b for code, b in vocabulary.bindings.items() if code.startswith(prefix)]
    items.sort(key=lambda item: (item.column.lower(), item.field_id.lower()))
    return items


def _format_available_hint(
    bindings: list[ColumnBinding], *, role: Literal["dimension", "measure"] | None = None
) -> str:
    filtered = [b for b in bindings if role is None or b.role == role]
    if not filtered:
        return "暂无可用字段"
    labels = [b.label if b.label == b.column else f"{b.label}({b.column})" for b in filtered[:10]]
    return "、".join(labels)


def _match_field_in_bindings(
    token: str,
    bindings: list[ColumnBinding],
    *,
    role: Literal["dimension", "measure"] | None = None,
) -> list[ColumnBinding]:
    """在可见字段中按精确名/显示名/字段标识匹配（与列顺序完全无关）；未命中时尝试唯一业务同义词匹配。"""
    cleaned = token.translate(_STRIP_WRAP).strip().lower()
    if not cleaned:
        return []
    candidates = [b for b in bindings if role is None or b.role == role]

    # 1. 精确匹配物理列名、稳定字段标识或显示名
    exact: list[ColumnBinding] = []
    for b in candidates:
        names = {b.column.lower(), b.field_id.lower(), b.label.lower()}
        if cleaned in names:
            exact.append(b)
    if exact:
        return exact

    # 2. 业务语义同义词匹配（严格要求同义词组与字段名集合同时命中，返回全部命中项以便调用方校验唯一性）
    semantic: list[ColumnBinding] = []
    for col_aliases, query_words in _SEMANTIC_GROUP_SYNONYMS:
        if cleaned in query_words or cleaned in col_aliases:
            for b in candidates:
                names = {b.column.lower(), b.field_id.lower(), b.label.lower()}
                if names & col_aliases:
                    semantic.append(b)
    # 按列去重并保持确定性顺序
    deduped: list[ColumnBinding] = []
    seen_cols: set[str] = set()
    for b in semantic:
        if b.column not in seen_cols:
            seen_cols.add(b.column)
            deduped.append(b)
    return deduped


def _unresolved_clarification(
    raw_name: str,
    bindings: list[ColumnBinding],
    *,
    role: Literal["dimension", "measure"] | None = None,
) -> ClarificationPrompt:
    role_text = "维度" if role == "dimension" else "度量" if role == "measure" else "业务"
    hint = _format_available_hint(bindings, role=role)
    return ClarificationPrompt(
        reason_code="unresolved_field",
        missing_items=(f"{role_text}字段「{raw_name}」",),
        questions=(
            f"当前已授权输入中未找到可用的{role_text}字段「{raw_name}」（可能是字段不存在、无查看权限或类型不匹配，系统禁止自动替换为首个字段）。",
            f"请从当前可见{role_text}字段中选择具体字段：{hint}。",
        ),
    )


def _ambiguous_clarification(raw_name: str, matches: list[ColumnBinding]) -> ClarificationPrompt:
    opts = "、".join(f"{b.label}({b.field_id})" for b in matches)
    return ClarificationPrompt(
        reason_code="ambiguous_field",
        missing_items=(f"存在歧义的字段「{raw_name}」",),
        questions=(f"字段「{raw_name}」匹配到多个可见字段（{opts}），请使用明确列名指定。",),
    )


def _validate_literal_value(
    raw_val: str,
    *,
    binding: ColumnBinding,
    op: FilterOp,
) -> tuple[str | int | float | None, ClarificationPrompt | None]:
    """校验筛选字面值的安全性、量纲口径与类型相容性。返回 (解析后的值, 澄清提示)。"""
    cleaned = raw_val.translate(_STRIP_WRAP).strip()
    if not cleaned or len(cleaned) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise AppError(ErrorCode.VALIDATION_FAILED, "筛选条件值无效或包含非法字符，已拦截。")
    if _PII_LITERAL_RE.search(cleaned):
        raise AppError(ErrorCode.VALIDATION_FAILED, "筛选条件不得包含疑似手机号、邮箱或长数字个人信息常量，已拦截。")

    if binding.role == "measure" or op in {"gt", "ge", "lt", "le"}:
        # 严禁剥离「万元 / % / 万 / 元 / 百分点」等量纲或比例后缀后直接当裸数字使用，缺单位口径须澄清。
        if (unit_m := _NUMERIC_WITH_UNIT_RE.fullmatch(cleaned)) and not (
            binding.role != "measure" and _ISO_DATE_RE.fullmatch(cleaned)
        ):
            num_part = unit_m.group("num")
            unit_part = unit_m.group("unit").strip()
            try:
                raw_num = float(num_part)
            except ValueError:
                raw_num = None
            if raw_num is not None and abs(raw_num) >= 1_000_000_000:
                raise AppError(ErrorCode.VALIDATION_FAILED, "超长数字筛选条件须使用运行时参数，已拦截。")
            return None, ClarificationPrompt(
                reason_code="missing_numeric_unit",
                missing_items=(f"字段「{binding.label}」的计量单位/比例口径（「{cleaned}」含单位「{unit_part}」）",),
                questions=(
                    f"筛选条件中「{binding.label}」的数值「{cleaned}」包含单位或比例后缀「{unit_part}」，"
                    f"当前未登记该列的存储量纲，系统禁止去掉「{unit_part}」直接按 {num_part} 筛选。",
                    f"请确认「{binding.label}」的实际存储口径并用纯数字重述"
                    "（例如「5万元」按元写 50000 或按万元写 5；「5%」按小数写 0.05 或按百分数写 5）。",
                ),
            )
        try:
            num = float(cleaned)
        except ValueError:
            if binding.role == "measure":
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"数值列「{binding.label}」的筛选条件必须提供合法数字，收到无效值。",
                ) from None
            # 维度列（例如日期字符串 >= 2026-01-01）保留文本交引擎进一步校验
            return cleaned, None
        if abs(num) >= 1_000_000_000:
            raise AppError(ErrorCode.VALIDATION_FAILED, "超长数字筛选条件须使用运行时参数，已拦截。")
        parsed_num: int | float = int(num) if num.is_integer() and "." not in cleaned else num
        return parsed_num, None

    return cleaned, None


def _numeric_interval(op: FilterOp, value: float) -> tuple[float, bool, float, bool] | None:
    if op == "eq":
        return (value, True, value, True)
    if op == "gt":
        return (value, False, math.inf, False)
    if op == "ge":
        return (value, True, math.inf, False)
    if op == "lt":
        return (-math.inf, False, value, False)
    if op == "le":
        return (-math.inf, False, value, True)
    return None


def _intervals_disjoint(a: tuple[float, bool, float, bool], b: tuple[float, bool, float, bool]) -> bool:
    lo1, lo1_inc, hi1, hi1_inc = a
    lo2, lo2_inc, hi2, hi2_inc = b
    if hi1 < lo2 or (hi1 == lo2 and not (hi1_inc and lo2_inc)):
        return True
    return hi2 < lo1 or (hi2 == lo1 and not (hi2_inc and lo1_inc))


def _filters_pairwise_disjoint(
    filters: list[NlFilterHint],
    value_literals: dict[str, str | int | float | bool],
) -> bool:
    """仅当同列全部 OR 条件严格两两互斥（UNION ALL 零重叠、零重复计数）时返回 True。"""
    if len(filters) < 2:
        return False
    if len({f.column for f in filters}) != 1:
        return False
    resolved: list[tuple[FilterOp, str | int | float | bool]] = []
    for f in filters:
        if f.value_code is None or f.value_code not in value_literals:
            return False
        resolved.append((f.op, value_literals[f.value_code]))
    for idx in range(len(resolved)):
        op1, v1 = resolved[idx]
        for jdx in range(idx + 1, len(resolved)):
            op2, v2 = resolved[jdx]
            if op1 == "eq" and op2 == "eq":
                both_num = (
                    isinstance(v1, (int, float))
                    and not isinstance(v1, bool)
                    and isinstance(v2, (int, float))
                    and not isinstance(v2, bool)
                )
                if (float(v1) == float(v2)) if both_num else (v1 == v2):
                    return False
                continue
            if (
                isinstance(v1, (int, float))
                and not isinstance(v1, bool)
                and isinstance(v2, (int, float))
                and not isinstance(v2, bool)
            ):
                iv1 = _numeric_interval(op1, float(v1))
                iv2 = _numeric_interval(op2, float(v2))
                if iv1 is None or iv2 is None or not _intervals_disjoint(iv1, iv2):
                    return False
                continue
            return False
    return True


def _known_field_token_patterns(bindings: list[ColumnBinding]) -> list[tuple[str, ColumnBinding]]:
    """构造按词长降序排列的可见字段匹配词表（仅用于服务端本地扫描，绝不外发）。"""
    pairs: list[tuple[str, ColumnBinding]] = []
    seen: set[tuple[str, str]] = set()
    for b in bindings:
        for tok in (b.column, b.field_id, b.label):
            t = tok.strip()
            if not t:
                continue
            key = (t.lower(), b.column)
            if key not in seen:
                seen.add(key)
                pairs.append((t, b))
        # 同时登记唯一业务同义词
        names = {b.column.lower(), b.field_id.lower(), b.label.lower()}
        for col_aliases, query_words in _SEMANTIC_GROUP_SYNONYMS:
            if names & col_aliases:
                for qw in query_words:
                    key = (qw.lower(), b.column)
                    if key not in seen:
                        seen.add(key)
                        pairs.append((qw, b))
    pairs.sort(key=lambda item: (-len(item[0]), item[1].column.lower()))
    return pairs


def _resolve_unique_binding(
    raw_token: str,
    bindings: list[ColumnBinding],
    *,
    role: Literal["dimension", "measure"] | None = None,
) -> tuple[ColumnBinding | None, ClarificationPrompt | None]:
    matches = _match_field_in_bindings(raw_token, bindings, role=role)
    if not matches:
        return None, _unresolved_clarification(raw_token, bindings, role=role)
    if len(matches) > 1:
        return None, _ambiguous_clarification(raw_token, matches)
    return matches[0], None


def _split_multi_field_tokens(raw_segment: str) -> list[str]:
    cleaned = raw_segment.strip()
    cleaned = re.sub(r"(?:的)?(?:记录|数据|明细|结果|信息)$", "", cleaned).strip()
    parts = [p.translate(_STRIP_WRAP).strip() for p in re.split(r"[、,，]|和|与|及", cleaned)]
    return [p for p in parts if p]


def analyze_nl_proposal_question(
    question: str,
    *,
    vocabulary: Vocabulary,
    catalog: Catalog,
) -> NlPlanResolution:
    """在服务端本地解析带条件的自然语言业务分析提问，产出受控批准代号规划提示或澄清。"""
    # 1. 注入与越权代码硬拒绝（零模型调用）
    if inject_msg := detect_injection_or_unauthorized_code(question):
        raise AppError(ErrorCode.VALIDATION_FAILED, inject_msg)

    text = _normalize_nl_text(question)
    if not text:
        raise AppError(ErrorCode.VALIDATION_FAILED, "请输入明确的分析问题。")

    # 2. Q56 严禁按姓名匹配员工
    if _ORG_NAME_MATCH_RE.search(text):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "经办与部门匹配（Q56）严禁按姓名猜测，请改用唯一经办工号或授权部门标识。",
        )

    # 3. 涉人数据防反推（反例 1：严禁按个人/姓名/工号过滤、严禁筛选/去重/绕过部门保护汇总）
    if vocabulary.protected or vocabulary.primary_protected:
        if _PERSON_FILTER_OR_BYPASS_RE.search(text):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "涉人数据禁止按个人姓名、工号或业务条件筛选、去重或绕过按部门保护汇总。",
            )
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "涉人来源仅支持受控的按部门保护汇总与已批准的查维流程，禁止自定义明细条件或绕过小样本保护。",
        )

    bindings = _primary_bindings(vocabulary)
    if not bindings:
        raise AppError(ErrorCode.VALIDATION_FAILED, "当前画布输入缺少可见字段，无法生成分析提案。")

    # 4. 比率/覆盖率缺分母澄清（含带筛选条件的「只看华东区计算门店覆盖率」）
    if _MISSING_DENOM_RE.search(text) and "/" not in text:
        if "门店" in text and "覆盖率" in text:
            return NlPlanResolution(
                hints=None,
                value_literals={},
                clarification=ClarificationPrompt(
                    reason_code="missing_denominator",
                    missing_items=("目标门店全集分母", "统计业务维度与时间口径"),
                    questions=(
                        "当前画布缺少「目标门店全集」分母数据，无法计算门店覆盖率（禁止生成伪精确百分比）。请补充目标门店总表或指定已存在的分母字段。",
                        "请明确门店覆盖率的分子口径（如去重采集门店数）与分组业务维度（如城市、区域或品牌）。",
                    ),
                ),
            )
        return NlPlanResolution(
            hints=None,
            value_literals={},
            clarification=ClarificationPrompt(
                reason_code="missing_denominator",
                missing_items=("比率分母全集字段", "分子与统计维度口径"),
                questions=(
                    "当前问题涉及比率/覆盖类指标，但未明确分母全集来源或分母字段，无法计算准确百分比。请先指定分子与分母字段。",
                ),
            ),
        )

    # 5. 时间趋势/同环比检查：若当前无可见时间列或未指明时间列，直接返回 missing_time_window 澄清
    if _TIME_TREND_RE.search(text):
        time_matches = [
            b
            for b in bindings
            if b.role == "dimension"
            and any(
                k in b.column.lower() or k in b.label
                for k in ("date", "month", "week", "day", "time", "period", "日期", "月份", "时间", "周期")
            )
        ]
        if not time_matches:
            return NlPlanResolution(
                hints=None,
                value_literals={},
                clarification=ClarificationPrompt(
                    reason_code="missing_time_window",
                    missing_items=("时间字段与统计粒度", "对比基准周期"),
                    questions=(
                        "当前已授权输入中缺少可用的时间/日期字段，无法执行时间趋势或同环比分析。请先补充时间列或指定已有的日期字段。",
                        f"当前可用维度：{_format_available_hint(bindings, role='dimension')}。",
                    ),
                ),
            )

    # 6. 跨表关联检查（支持显式指定关联键；缺第二表或未指定键时返回 missing_join_key 澄清）
    join_hint: NlJoinHint | None = None
    if _JOIN_INTENT_RE.search(text) and not re.search(r"经办|员工|部门(?:标识|编码|名称)", text):
        if len(catalog.datasets) < 2:
            return NlPlanResolution(
                hints=None,
                value_literals={},
                clarification=ClarificationPrompt(
                    reason_code="missing_join_key",
                    missing_items=("右表数据来源", "左表与右表的关联匹配键"),
                    questions=(
                        "跨表关联需要画布中至少包含两个已授权数据来源，并明确左右表的关联匹配键。",
                        "请先在画布中引入第二张数据表，并指明匹配字段（如「按 store_id 左关联两张表」）。",
                    ),
                ),
            )
        join_key_m = re.search(
            r"(?:按|通过|以|用)\s*([A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{1,16})\s*(?:左|内|右|全)?关联",
            text,
        )
        if not join_key_m:
            return NlPlanResolution(
                hints=None,
                value_literals={},
                clarification=ClarificationPrompt(
                    reason_code="missing_join_key",
                    missing_items=("左表与右表的关联匹配键", "关联方式（左关联/内关联）"),
                    questions=(
                        "跨表关联需要明确左表和右表的匹配字段（如门店编号、品牌编码等），当前未指定匹配键。",
                        "请补充匹配字段与关联方式（如「按 store_id 左关联两张表」）。",
                    ),
                ),
            )
        raw_jk = join_key_m.group(1)
        d1_bindings = _bindings_for_dataset(vocabulary, "D1")
        d2_bindings = _bindings_for_dataset(vocabulary, "D2")
        left_b, left_clar = _resolve_unique_binding(raw_jk, d1_bindings)
        if left_clar is not None or left_b is None:
            return NlPlanResolution(hints=None, value_literals={}, clarification=left_clar)
        right_b, right_clar = _resolve_unique_binding(raw_jk, d2_bindings)
        if right_clar is not None or right_b is None:
            return NlPlanResolution(hints=None, value_literals={}, clarification=right_clar)
        how: Literal["inner", "left", "right", "full"] = (
            "inner"
            if "内关联" in text or "内连接" in text
            else "right"
            if "右关联" in text
            else "full"
            if "全关联" in text
            else "left"
        )
        join_hint = NlJoinHint(left_key=left_b.code, right_key=right_b.code, how=how)

    # 7. 初始化本地字面值批准代号本（仅驻留服务端，绝不外发）
    value_literals: dict[str, str | int | float | bool] = {}

    def _intern_value(val: str | int | float | bool) -> str:
        for existing_code, existing_val in value_literals.items():
            if type(existing_val) is type(val) and existing_val == val:
                return existing_code
        if len(value_literals) >= 99:
            raise AppError(ErrorCode.VALIDATION_FAILED, "单次自然语言提案的筛选值数量超过上限")
        vcode = f"V{len(value_literals) + 1}"
        value_literals[vcode] = val
        return vcode

    filters: list[NlFilterHint] = []
    filter_records: list[tuple[tuple[int, int], bool]] = []
    filter_combine: Literal["and", "union"] = "and"
    consumed_spans: list[tuple[int, int]] = []
    inferred_groups_from_compare: list[str] = []

    def _overlaps(span: tuple[int, int]) -> bool:
        s0, e0 = span
        return any(not (e0 <= s1 or s0 >= e1) for s1, e1 in consumed_spans)

    # 8. 提取筛选条件（优先显式比较式 -> 对比双值 -> 简洁只看/排除）
    op_pat = "|".join(re.escape(op) for op in sorted(_OP_TOKENS, key=len, reverse=True))
    # 8A. 显式 `<前缀?> <字段名> <算子> <值>`：字段词不允许跨越连接词与筛选触发词，避免多条件连写被贪婪合并。
    col_word = (
        r"(?:[\[【「`\"'](?:[A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{1,12})[\]】」`\"']"
        r"|(?:(?!(?:or|and)(?![A-Za-z0-9_]))[A-Za-z_][A-Za-z0-9_]*)"
        r"|(?:(?!(?:或者|或|且|并且|并|和|与|但是|但|排除|去掉|剔除|只看|仅看|筛选|过滤|限定|只要|保留))[\u4e00-\u9fff]){1,10})"
    )
    explicit_cond_re = re.compile(
        rf"(?P<prefix>排除|去掉|剔除|只看|仅看|筛选|过滤|限定|只要|保留)?\s*"
        rf"(?P<col>{col_word})\s*"
        rf"(?P<op>{op_pat})\s*"
        rf"""(?P<val>[「『"'`][^「」『』"'`\r\n]+[」』"'`]|-?\d+(?:\.\d+)?(?:\s*{_NUMERIC_UNIT_SUFFIX})?|[^\s，,。；;、)）"'`]+?)"""
        r"(?=(?:的记录|的数据|记录|数据|或者|或|(?<![A-Za-z0-9_])(?:OR|or|AND|and)(?![A-Za-z0-9_])|且|并且|后|并|再|然后|按|统计|汇总|计算|求|画|绘制|分流|去重|，|,|。|；|;|$|\s))",
    )
    for m in explicit_cond_re.finditer(text):
        if _overlaps(m.span()):
            continue
        raw_prefix = (m.group("prefix") or "").strip()
        raw_col = m.group("col").translate(_STRIP_WRAP).strip()
        raw_op = m.group("op")
        raw_val = m.group("val").strip()
        if not raw_col or not raw_val:
            continue
        # 跳过纯连接词被误抓为列名的情况（例如「如果是」），但绝不跳过真实未知/隐藏标识符如 secret_cost
        if raw_col in {"如果", "假如", "其中", "记录", "数据", "结果", "这", "那"} or raw_col.lower() in {"or", "and"}:
            continue
        base_op = _OP_TOKENS[raw_op]
        is_negated = raw_prefix in _FILTER_NEG_PREFIXES
        eff_op = _NEGATE_OP[base_op] if is_negated else base_op
        col_binding, col_clar = _resolve_unique_binding(raw_col, bindings)
        if col_clar is not None or col_binding is None:
            # 先检验是否存在 PII 常量（如「只看区域等于 13800138000」中的 PII 应被硬拦截），否则返回字段澄清
            if _PII_LITERAL_RE.search(raw_val):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED, "筛选条件不得包含疑似手机号、邮箱或长数字个人信息常量，已拦截。"
                )
            return NlPlanResolution(hints=None, value_literals={}, clarification=col_clar)
        parsed_val, val_clar = _validate_literal_value(raw_val, binding=col_binding, op=eff_op)
        if val_clar is not None or parsed_val is None:
            return NlPlanResolution(hints=None, value_literals={}, clarification=val_clar)
        assert col_binding.short_code is not None
        # 无论文本还是数值筛选字面量，一律仅写入本地代号本并以 V 代号外发，绝不外发原始常量。
        vcode = _intern_value(parsed_val)
        filters.append(NlFilterHint(column=col_binding.short_code, op=eff_op, value_code=vcode))
        filter_records.append((m.span(), is_negated))
        consumed_spans.append(m.span())

    # 8B. 双值对比形态：「对比门店甲和门店乙的均价」「比较品牌A与品牌B的销售额」
    compare_re = re.compile(
        r"(?:对比|比较)\s*(?P<a>[^和与及、，,。；;\s]+?)\s*(?:和|与|及|、)\s*(?P<b>[^的，,。；;\s]+?)(?=的|价格|均价|均值|平均|销售额|金额|数量|，|,|。|$)"
    )
    for m in compare_re.finditer(text):
        if _overlaps(m.span()):
            continue
        val_a = m.group("a").translate(_STRIP_WRAP).strip()
        val_b = m.group("b").translate(_STRIP_WRAP).strip()
        if not val_a or not val_b or val_a == val_b:
            continue
        # 检查两值是否共享某个可见维度词前缀（如「门店甲」与「门店乙」共享「门店」-> 绑定 store 列）
        matched_dim: ColumnBinding | None = None
        ambiguous_dims: list[ColumnBinding] = []
        for tok, b in _known_field_token_patterns([item for item in bindings if item.role == "dimension"]):
            if len(tok) >= 2 and val_a.lower().startswith(tok.lower()) and val_b.lower().startswith(tok.lower()):
                if matched_dim is None:
                    matched_dim = b
                    ambiguous_dims.append(b)
                elif b.column != matched_dim.column and len(tok) == len(matched_dim.label):
                    ambiguous_dims.append(b)
        if len({b.column for b in ambiguous_dims}) > 1:
            return NlPlanResolution(
                hints=None,
                value_literals={},
                clarification=_ambiguous_clarification(f"{val_a}/{val_b}", ambiguous_dims),
            )
        if matched_dim is not None and matched_dim.short_code is not None:
            va, clar_a = _validate_literal_value(val_a, binding=matched_dim, op="eq")
            if clar_a is not None or va is None:
                return NlPlanResolution(hints=None, value_literals={}, clarification=clar_a)
            vb, clar_b = _validate_literal_value(val_b, binding=matched_dim, op="eq")
            if clar_b is not None or vb is None:
                return NlPlanResolution(hints=None, value_literals={}, clarification=clar_b)
            v1 = _intern_value(va)
            v2 = _intern_value(vb)
            filters.append(NlFilterHint(column=matched_dim.short_code, op="eq", value_code=v1))
            filters.append(NlFilterHint(column=matched_dim.short_code, op="eq", value_code=v2))
            filter_records.append((m.span(), False))
            filter_combine = "union"
            if matched_dim.short_code not in inferred_groups_from_compare:
                inferred_groups_from_compare.append(matched_dim.short_code)
            consumed_spans.append(m.span())

    # 8C. 简洁只看/仅看/排除形态（如「只看华东区按采集编号去重」「只看华东区且排除价格大于 500」）
    simple_only_re = re.compile(
        r"(?P<prefix>只看|仅看|限定|只要|排除|去掉|剔除)\s*(?P<val>[^，,。；;、\s]+?)"
        r"(?=(?:的记录|的数据|记录|数据|中|内|里|或者|或|且|并且|但是|但|按|统计|汇总|计算|求|画|绘制|生成|做|去重|分流|排序|降序|升序|并|再|然后|后|，|,|。|；|;|$))"
    )
    for m in simple_only_re.finditer(text):
        if _overlaps(m.span()):
            continue
        raw_prefix = m.group("prefix")
        raw_val = m.group("val").translate(_STRIP_WRAP).strip()
        if not raw_val:
            continue
        if _PII_LITERAL_RE.search(raw_val):
            raise AppError(
                ErrorCode.VALIDATION_FAILED, "筛选条件不得包含疑似手机号、邮箱或长数字个人信息常量，已拦截。"
            )
        is_negated = raw_prefix in _FILTER_NEG_PREFIXES
        op_kind: FilterOp = "ne" if is_negated else "eq"
        target_dim: ColumnBinding | None = None
        effective_val = raw_val

        # 优先尝试按前缀识别可见维度（如「门店甲」-> store、「品牌丙」-> brand）
        dim_bindings = [b for b in bindings if b.role == "dimension"]
        for tok, b in _known_field_token_patterns(dim_bindings):
            if len(tok) >= 2 and raw_val.lower().startswith(tok.lower()) and len(raw_val) > len(tok):
                target_dim = b
                # 「区域华东」去掉「区域」前缀；「门店甲」「品牌丙」本身是完整业务名称保留原文
                if tok in {"区域", "地区", "大区", "城市"}:
                    effective_val = raw_val[len(tok) :].strip() or raw_val
                break
        # 其次识别方位/区域值特征（如「华东区」「华东」「华南区」）-> 严格要求可见维度中唯一存在区域列
        if target_dim is None and _REGION_VALUE_HINT_RE.fullmatch(raw_val):
            region_matches = _match_field_in_bindings("区域", dim_bindings, role="dimension")
            if len(region_matches) == 1:
                target_dim = region_matches[0]
            elif len(region_matches) > 1:
                return NlPlanResolution(
                    hints=None,
                    value_literals={},
                    clarification=_ambiguous_clarification("区域", region_matches),
                )
        if target_dim is None or target_dim.short_code is None:
            return NlPlanResolution(
                hints=None,
                value_literals={},
                clarification=ClarificationPrompt(
                    reason_code="unresolved_field",
                    missing_items=(f"筛选值「{raw_val}」对应的业务字段",),
                    questions=(
                        f"无法唯一确定筛选值「{raw_val}」对应的维度字段（系统禁止自动猜测首列）。",
                        (
                            f"请使用「字段名={raw_val}」明确筛选列，"
                            f"当前可用维度：{_format_available_hint(bindings, role='dimension')}。"
                        ),
                    ),
                ),
            )
        parsed_val, val_clar = _validate_literal_value(effective_val, binding=target_dim, op=op_kind)
        if val_clar is not None or parsed_val is None:
            return NlPlanResolution(hints=None, value_literals={}, clarification=val_clar)
        vcode = _intern_value(parsed_val)
        filters.append(NlFilterHint(column=target_dim.short_code, op=op_kind, value_code=vcode))
        filter_records.append((m.span(), is_negated))
        consumed_spans.append(m.span())

    # 8D. 严禁静默按 AND 处理含「或/或者/OR」的条件，也严禁静默丢弃未解析筛选子句。
    after_filter_chars = list(text)
    for s0, e0 in consumed_spans:
        for idx in range(max(0, s0), min(len(after_filter_chars), e0)):
            after_filter_chars[idx] = " "
    after_filter_residual = "".join(after_filter_chars)

    if _DISJUNCTION_RE.search(after_filter_residual):
        if _PII_LITERAL_RE.search(after_filter_residual):
            raise AppError(
                ErrorCode.VALIDATION_FAILED, "筛选条件不得包含疑似手机号、邮箱或长数字个人信息常量，已拦截。"
            )
        sorted_records = sorted(filter_records, key=lambda rec: rec[0][0])
        or_gap_spans: list[tuple[int, int]] = []
        can_use_disjoint_union = (
            len(filters) >= 2
            and len(sorted_records) == len(filters)
            and not any(neg for _, neg in sorted_records)
            and not inferred_groups_from_compare
        )
        if can_use_disjoint_union:
            for prev_rec, next_rec in itertools.pairwise(sorted_records):
                gap_span = (prev_rec[0][1], next_rec[0][0])
                gap_text = text[gap_span[0] : gap_span[1]]
                if not _PURE_DISJUNCTION_GAP_RE.fullmatch(gap_text):
                    can_use_disjoint_union = False
                    break
                or_gap_spans.append(gap_span)
        if can_use_disjoint_union:
            # 确认排除条件间「或/或者/OR」后残余文本不再残留任何未解析的「或/或者/OR」
            post_or_chars = list(after_filter_chars)
            for gs, ge in or_gap_spans:
                for idx in range(max(0, gs), min(len(post_or_chars), ge)):
                    post_or_chars[idx] = " "
            if _DISJUNCTION_RE.search("".join(post_or_chars)):
                can_use_disjoint_union = False
        if can_use_disjoint_union and _filters_pairwise_disjoint(filters, value_literals):
            filter_combine = "union"
            consumed_spans.extend(or_gap_spans)
            for gs, ge in or_gap_spans:
                for idx in range(max(0, gs), min(len(after_filter_chars), ge)):
                    after_filter_chars[idx] = " "
            after_filter_residual = "".join(after_filter_chars)
        else:
            return NlPlanResolution(
                hints=None,
                value_literals={},
                clarification=ClarificationPrompt(
                    reason_code="ambiguous_filter_logic",
                    missing_items=("含「或/或者/OR」逻辑条件的拆分或去重口径",),
                    questions=(
                        "检测到包含「或/或者/OR」的逻辑条件，系统禁止静默按「且（AND）」处理，"
                        "且无法在可能存在行重叠、混合且/或优先级或否定范围歧义时直接拼接合并。",
                        "请将条件改写为同列互不重叠的明确表达（例如 `price > 500 或 price < 100`），"
                        "或分步拆成独立条件分别分析。",
                    ),
                ),
            )

    if unresolved_m := _UNRESOLVED_FILTER_CLAUSE_RE.search(after_filter_residual):
        # 若残余文本本身还携带疑似 PII 常量，优先按安全红线 422 拦截
        if _PII_LITERAL_RE.search(after_filter_residual):
            raise AppError(
                ErrorCode.VALIDATION_FAILED, "筛选条件不得包含疑似手机号、邮箱或长数字个人信息常量，已拦截。"
            )
        clause_hint = unresolved_m.group(0)
        return NlPlanResolution(
            hints=None,
            value_literals={},
            clarification=ClarificationPrompt(
                reason_code="unresolved_field",
                missing_items=(f"未解析的筛选/对比条件（「{clause_hint}」附近）",),
                questions=(
                    f"检测到包含「{clause_hint}」的筛选或对比条件未能绑定到当前可见字段，系统禁止静默忽略筛选条件。",
                    f"请使用明确的「字段名 比较方式 值」（如 region=华东区、price<=500）重述条件；"
                    f"当前可用维度：{_format_available_hint(bindings, role='dimension')}；"
                    f"可用度量：{_format_available_hint(bindings, role='measure')}。",
                ),
            ),
        )

    # 9. 提取去重（deduplicate）
    dedup_keys: list[str] = []
    dedup_order_by: str | None = None
    dedup_descending = False
    dedup_re = re.compile(
        r"按\s*(?P<cols>[^，,。；;\s]+?)\s*去重(?:\s*(?:并|且)?\s*保留(?P<keep>最新|最大|最高|最早|最小|最低))?"
    )
    for m in dedup_re.finditer(text):
        if _overlaps(m.span()):
            continue
        raw_cols = _split_multi_field_tokens(m.group("cols"))
        for raw_c in raw_cols:
            col_b, col_clar = _resolve_unique_binding(raw_c, bindings)
            if col_clar is not None or col_b is None or col_b.short_code is None:
                return NlPlanResolution(hints=None, value_literals={}, clarification=col_clar)
            if col_b.short_code not in dedup_keys:
                dedup_keys.append(col_b.short_code)
        keep = m.group("keep") or ""
        if keep in {"最新", "最大", "最高"}:
            dedup_descending = True
        if dedup_keys:
            dedup_order_by = dedup_keys[0]
        consumed_spans.append(m.span())

    # 10. 提取经办/部门匹配（org_match，Q56）
    org_match_hint: NlOrgMatchHint | None = None
    org_re = re.compile(
        r"(?:按|用|以)\s*(?P<col>[A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{1,12})\s*(?:左)?(?:匹配|关联)(?P<target>经办人?|员工|部门)"
    )
    if (om := org_re.search(text)) and not _overlaps(om.span()):
        raw_c = om.group("col").strip()
        target_kind = om.group("target")
        col_b, col_clar = _resolve_unique_binding(raw_c, bindings, role="dimension")
        if col_clar is not None or col_b is None or col_b.short_code is None:
            return NlPlanResolution(hints=None, value_literals={}, clarification=col_clar)
        if target_kind == "部门":
            match_by: Literal["id", "code", "name"] = (
                "code" if "编码" in raw_c or "code" in col_b.column.lower() else "name" if "名" in raw_c else "id"
            )
            org_match_hint = NlOrgMatchHint(
                mode="department",
                left_key=col_b.short_code,
                department_match_by=match_by,
            )
        else:
            org_match_hint = NlOrgMatchHint(
                mode="staff_code",
                left_key=col_b.short_code,
                include_primary_department=("主部门" in text or "部门" in text),
                include_status=("在职" in text or "状态" in text),
            )
        consumed_spans.append(om.span())

    # 11. 提取分流意图（split）
    wants_split = bool(re.search(r"分流|拆分(?:为|成)?匹配", text)) and len(filters) == 1 and filter_combine == "and"

    # 12. 提取分组维度（支持多维分组，如「按城市和品牌画柱状图」「统计各品牌平均价格」）
    group_by: list[str] = list(inferred_groups_from_compare)

    # 12A. 「按 <维度1[和维度2]> (分组|统计|汇总|计算|求|画|绘制|生成|做|展示)」
    group_by_re = re.compile(r"按\s*(?P<dims>[^，,。；;\s]+?)(?=(?:分组|统计|汇总|计算|求|画|绘制|生成|做|展示))")
    for m in group_by_re.finditer(text):
        if _overlaps(m.span()):
            continue
        raw_seg = m.group("dims").strip()
        if not raw_seg or "降序" in raw_seg or "升序" in raw_seg:
            continue
        tokens = _split_multi_field_tokens(raw_seg)
        for tok in tokens:
            if tok in _GENERIC_DIM_WORDS:
                return NlPlanResolution(
                    hints=None,
                    value_literals={},
                    clarification=ClarificationPrompt(
                        reason_code="missing_dimension",
                        missing_items=("具体业务分组维度字段",),
                        questions=(
                            "尚未明确要按哪个业务维度分组（系统禁止猜测首个维度）。",
                            f"请从当前可见维度中选择具体字段：{_format_available_hint(bindings, role='dimension')}。",
                        ),
                    ),
                )
            col_b, col_clar = _resolve_unique_binding(tok, bindings, role="dimension")
            if col_clar is not None or col_b is None or col_b.short_code is None:
                return NlPlanResolution(hints=None, value_literals={}, clarification=col_clar)
            if col_b.short_code not in group_by:
                group_by.append(col_b.short_code)
        consumed_spans.append(m.span())

    # 12B. 「各<维度>」（如「统计各品牌平均价格」「计算各城市和各品牌销售额」）
    each_dim_re = re.compile(
        r"(?:各|每个)\s*(?P<dim>[A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{1,8}?)(?=(?:的|平均|均值|均价|总和|合计|总额|求和|数量|计数|条数|笔数|记录数|价格|销售额|金额|销量|柱状图|折线图|饼图|并|和|与|、|，|,|$))"
    )
    for m in each_dim_re.finditer(text):
        if _overlaps(m.span()):
            continue
        tok = m.group("dim").translate(_STRIP_WRAP).strip()
        if not tok:
            continue
        if tok in _GENERIC_DIM_WORDS:
            return NlPlanResolution(
                hints=None,
                value_literals={},
                clarification=ClarificationPrompt(
                    reason_code="missing_dimension",
                    missing_items=("具体业务分组维度字段",),
                    questions=(
                        "尚未明确要按哪个业务维度分组（系统禁止猜测首个维度）。",
                        f"请从当前可见维度中选择具体字段：{_format_available_hint(bindings, role='dimension')}。",
                    ),
                ),
            )
        col_b, col_clar = _resolve_unique_binding(tok, bindings, role="dimension")
        if col_clar is not None or col_b is None or col_b.short_code is None:
            return NlPlanResolution(hints=None, value_literals={}, clarification=col_clar)
        if col_b.short_code not in group_by:
            group_by.append(col_b.short_code)
        consumed_spans.append(m.span())

    # 13. 图表与排序意图
    chart_type: ChartKind | None = None
    if re.search(r"柱状图|条形图", text):
        chart_type = "bar"
    elif re.search(r"折线图|曲线图", text):
        chart_type = "line"
    elif re.search(r"饼图", text):
        chart_type = "pie"
    elif re.search(r"表格展示|输出表格", text):
        chart_type = "table"

    sort_descending: bool | None = None
    if re.search(r"降序|从高到低|从大到小|由高到低|倒序", text):
        sort_descending = True
    elif re.search(r"升序|从低到高|从小到大|由低到高", text):
        sort_descending = False

    # 14. 聚合方式与度量列解析（在未被筛选/去重消费的剩余片段中优先扫描度量列，避免把筛选列误认成聚合度量）
    residual_chars = list(text)
    for s0, e0 in consumed_spans:
        for idx in range(max(0, s0), min(len(residual_chars), e0)):
            residual_chars[idx] = " "
    residual_text = "".join(residual_chars)

    agg_op: AggOp | None = None
    measure_ref: str | None = None
    wants_avg = bool(re.search(r"平均值|平均|均值|均价|\bavg\b", residual_text, re.IGNORECASE))
    wants_sum = bool(re.search(r"总和|合计|求和|总额|总计|\bsum\b", residual_text, re.IGNORECASE))
    wants_count = bool(re.search(r"数量|计数|条数|笔数|记录数|个数|\bcount\b", residual_text, re.IGNORECASE))

    if wants_avg:
        agg_op = "avg"
    elif wants_sum:
        agg_op = "sum"
    elif wants_count or group_by or chart_type is not None:
        agg_op = "count"

    if agg_op in {"avg", "sum"}:
        # 从残余文本中按长度降序精确匹配可见度量列
        measure_bindings = [b for b in bindings if b.role == "measure"]
        matched_measures: list[ColumnBinding] = []
        seen_m_cols: set[str] = set()
        for tok, b in _known_field_token_patterns(measure_bindings):
            is_ascii = bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tok))
            pat = rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])" if is_ascii else re.escape(tok)
            if re.search(pat, residual_text, re.IGNORECASE if is_ascii else 0) and b.column not in seen_m_cols:
                matched_measures.append(b)
                seen_m_cols.add(b.column)
        if len(matched_measures) == 1:
            measure_ref = matched_measures[0].short_code
        elif len(matched_measures) > 1:
            return NlPlanResolution(
                hints=None,
                value_literals={},
                clarification=_ambiguous_clarification("度量指标", matched_measures),
            )
        else:
            # 没匹配到已知度量：提取用户写出的未识别度量词（如隐藏列）并澄清，绝不猜首个度量！
            unknown_m = re.search(
                r"(?:平均|均值|合计|总和|求和|总额)\s*([A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{1,10})"
                r"|([A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{1,10})\s*(?:的)?(?:平均值|均值|合计|总和|总额)",
                residual_text,
            )
            bad_name = ((unknown_m.group(1) or unknown_m.group(2)) if unknown_m else "汇总度量").strip()
            return NlPlanResolution(
                hints=None,
                value_literals={},
                clarification=_unresolved_clarification(bad_name, bindings, role="measure"),
            )

    # 15. 图表或显式分组统计缺少具体分组维度时必须澄清（禁止猜首维！）
    wants_grouping_without_dim = (
        chart_type is not None or bool(re.search(r"分组(?:汇总|统计)|按(?:维度|默认维度|首个维度)", text))
    ) and not group_by
    if wants_grouping_without_dim:
        return NlPlanResolution(
            hints=None,
            value_literals={},
            clarification=ClarificationPrompt(
                reason_code="missing_dimension",
                missing_items=("具体业务分组维度字段",),
                questions=(
                    "尚未明确要按哪个业务维度分组或作为图表横轴（系统禁止猜测首个维度）。",
                    f"请从当前可见维度中选择具体字段：{_format_available_hint(bindings, role='dimension')}。",
                ),
            ),
        )

    sort_column: str | None = None
    if sort_descending is not None:
        if agg_op is not None:
            sort_column = "M1"
        elif measure_ref is not None:
            sort_column = measure_ref
        else:
            # 尝试在残余文本中找显式排序列（如「按价格降序」）
            sort_m = re.search(
                r"按\s*([A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fff]{1,12})\s*(?:降序|升序|从高到低|从低到高)", text
            )
            if sort_m:
                sb, sclar = _resolve_unique_binding(sort_m.group(1), bindings)
                if sclar is not None or sb is None or sb.short_code is None:
                    return NlPlanResolution(hints=None, value_literals={}, clarification=sclar)
                sort_column = sb.short_code

    # 16. 确保至少解析出一种合法受控画布操作
    has_action = bool(
        filters
        or dedup_keys
        or org_match_hint is not None
        or join_hint is not None
        or agg_op is not None
        or sort_column is not None
        or chart_type is not None
    )
    if not has_action:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "未能识别明确的分析操作或业务字段。请说明筛选条件、去重字段、分组维度、统计方式或图表类型。",
        )

    hints = NlPlanHints(
        filters=tuple(filters),
        filter_combine=filter_combine,
        wants_split=wants_split,
        dedup_keys=tuple(dedup_keys),
        dedup_order_by=dedup_order_by,
        dedup_descending=dedup_descending,
        org_match=org_match_hint,
        join=join_hint,
        group_by=tuple(group_by),
        agg_op=agg_op,
        measure=measure_ref,
        sort_descending=sort_descending,
        sort_column=sort_column,
        chart_type=chart_type,
        wants_output=bool(re.search(r"添加输出|接输出|输出节点", text)),
    )
    return NlPlanResolution(hints=hints, value_literals=value_literals, clarification=None)


__all__ = ["NlPlanResolution", "analyze_nl_proposal_question"]
