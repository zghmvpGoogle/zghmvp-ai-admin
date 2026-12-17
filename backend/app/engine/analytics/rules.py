"""版本化业务标准化规则算子（Q28）。

提供结构化标准化规则定义、安全正则校验、纯 Polars 向量化执行（模糊同义词仅对去重后
唯一值集合匹配再向量化回连，禁止全表逐行循环）以及跨版本规则差异对比。
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Sequence
from typing import Any, Literal, Self

import polars as pl
from pydantic import Field, model_validator

from app.engine.analytics.registry import FIELD_NAME_PATTERN, Strict

MAX_REGEX_LENGTH = 256
MAX_FUZZY_UNIQUE_VALUES = 20_000
_FIELD_NAME_RE = re.compile(FIELD_NAME_PATTERN)

# 拦截可能导致灾难回溯或非正则线性引擎特性的结构：嵌套量词、反向引用、前后瞻。
_BACKREF_OR_LOOKAROUND_RE = re.compile(r"\\[1-9]|\(\?[=!<]")


def _has_nested_quantifier(pattern: str) -> bool:
    """线性扫描括号层级，拦截形如 (a+)+、((a+))+、(a|b*){2,} 的嵌套量词。"""
    stack: list[bool] = []
    in_char_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            continue
        if ch == "(":
            stack.append(False)
            i += 1
            continue
        if ch == ")":
            group_has_q = stack.pop() if stack else False
            next_ch = pattern[i + 1] if i + 1 < n else ""
            is_quantifier = next_ch in {"+", "*", "{"}
            if group_has_q and is_quantifier:
                return True
            if stack and (group_has_q or is_quantifier):
                stack[-1] = True
            i += 1
            continue
        if ch in {"+", "*", "{"} and stack:
            stack[-1] = True
        i += 1
    return False


def validate_safe_regex(pattern: str, *, max_length: int = MAX_REGEX_LENGTH) -> str:
    """校验正则表达式语法与安全性，拒绝超长表达式、嵌套量词、反向引用与前后瞻。"""
    if not pattern or len(pattern) > max_length:
        raise ValueError(f"正则表达式长度必须在 1 至 {max_length} 个字符之间")
    if _BACKREF_OR_LOOKAROUND_RE.search(pattern):
        raise ValueError("正则表达式禁止使用反向引用或前后瞻断言")
    if _has_nested_quantifier(pattern):
        raise ValueError("正则表达式包含可能导致灾难回溯的嵌套量词")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError("正则表达式语法无效") from exc
    # 同步核对 Polars 底层 Rust regex 引擎兼容性（零行无数据开销）。
    try:
        pl.DataFrame({"_v": pl.Series([], dtype=pl.String)}).lazy().select(
            pl.col("_v").str.replace_all(pattern, "")
        ).collect()
    except pl.exceptions.PolarsError as exc:
        raise ValueError("正则表达式不受分析引擎支持") from exc
    return pattern


class StandardizationRuleItem(Strict):
    """单条版本化业务标准化规则条目。"""

    rule_id: str | None = Field(default=None, min_length=1, max_length=64, title="规则标识")
    kind: Literal["exact_map", "normalize", "regex_replace", "fuzzy_synonym"] = Field(
        title="规则类型",
        json_schema_extra={
            "x-labels": {
                "exact_map": "精确映射",
                "normalize": "文本归一化",
                "regex_replace": "正则替换",
                "fuzzy_synonym": "模糊同义词匹配",
            }
        },
    )
    mapping: dict[str, str] = Field(default_factory=dict, max_length=2000, title="精确映射字典")
    case_sensitive: bool = Field(default=True, title="精确映射是否区分大小写")
    operations: list[Literal["strip", "lower", "upper", "collapse_space"]] = Field(
        default_factory=list, max_length=8, title="归一化动作序列"
    )
    pattern: str | None = Field(default=None, min_length=1, max_length=MAX_REGEX_LENGTH, title="正则表达式")
    replacement: str = Field(default="", max_length=MAX_REGEX_LENGTH, title="替换文本")
    canonical_values: list[str] = Field(default_factory=list, max_length=1000, title="标准词表")
    threshold: float = Field(default=0.8, ge=0.0, le=1.0, title="模糊匹配置信度阈值")
    max_candidates: int = Field(default=3, ge=1, le=5, title="候选输出上限")
    description: str | None = Field(default=None, max_length=200, title="规则说明")

    @model_validator(mode="after")
    def _validate_by_kind(self) -> Self:
        if self.kind == "exact_map":
            if not self.mapping:
                raise ValueError("精确映射规则必须提供至少一项映射")
            if any(len(k) > 256 or len(v) > 256 for k, v in self.mapping.items()):
                raise ValueError("精确映射键值长度不能超过 256 个字符")
            if not self.case_sensitive:
                lowered = [k.lower() for k in self.mapping]
                if len(set(lowered)) != len(lowered):
                    raise ValueError("忽略大小写时精确映射存在重复键")
        elif self.kind == "normalize":
            if not self.operations:
                raise ValueError("文本归一化规则必须指定至少一项操作")
        elif self.kind == "regex_replace":
            if self.pattern is None:
                raise ValueError("正则替换规则必须提供正则表达式")
            validate_safe_regex(self.pattern)
        elif self.kind == "fuzzy_synonym":
            cleaned = [v for v in self.canonical_values if v]
            if not cleaned:
                raise ValueError("模糊同义词匹配规则必须提供非空标准词表")
            if any(len(v) > 256 for v in cleaned):
                raise ValueError("标准词表条目长度不能超过 256 个字符")
        return self


class StandardizationStats(Strict):
    """标准化规则执行的聚合变更统计（严格不含任何原始行取值）。"""

    total_rows: int = Field(ge=0)
    non_null_rows: int = Field(ge=0)
    changed_rows: int = Field(ge=0)
    unchanged_rows: int = Field(ge=0)
    unmatched_rows: int = Field(ge=0)
    change_ratio: float = Field(ge=0.0, le=1.0)


class RuleDiffEntry(Strict):
    """新增或删除的单条规则摘要。"""

    rule_key: str
    kind: Literal["exact_map", "normalize", "regex_replace", "fuzzy_synonym"]
    rule: StandardizationRuleItem
    summary: str


class RuleChangeEntry(Strict):
    """变更规则的前后对比与业务差异说明。"""

    rule_key: str
    kind: Literal["exact_map", "normalize", "regex_replace", "fuzzy_synonym"]
    before: StandardizationRuleItem
    after: StandardizationRuleItem
    added_mappings: dict[str, str] = Field(default_factory=dict)
    removed_mappings: dict[str, str] = Field(default_factory=dict)
    changed_mappings: dict[str, tuple[str, str]] = Field(default_factory=dict)
    summary: str


class RuleVersionDiff(Strict):
    """规则集两个版本之间的结构化差异清单（用于解释新旧指标差异）。"""

    added: list[RuleDiffEntry] = Field(default_factory=list)
    removed: list[RuleDiffEntry] = Field(default_factory=list)
    changed: list[RuleChangeEntry] = Field(default_factory=list)
    unchanged_count: int = Field(default=0, ge=0)
    has_changes: bool = False
    summary: str


def _apply_normalize_expr(expr: pl.Expr, operations: Sequence[str]) -> pl.Expr:
    current = expr
    for op in operations:
        if op == "strip":
            current = current.str.strip_chars()
        elif op == "lower":
            current = current.str.to_lowercase()
        elif op == "upper":
            current = current.str.to_uppercase()
        elif op == "collapse_space":
            current = current.str.replace_all(r"\s+", " ")
    return current


def _fuzzy_lookup_frame(
    unique_values: list[str],
    canonical_values: Sequence[str],
    *,
    threshold: float,
    max_candidates: int,
) -> pl.DataFrame:
    """仅对去重后的唯一值集合执行 difflib 相似度匹配，返回小型向量化查表。"""
    dedup_canonicals = list(dict.fromkeys(v for v in canonical_values if v))
    canonical_lower = [(c, c.lower()) for c in dedup_canonicals]
    canonical_set = set(dedup_canonicals)

    keys: list[str] = []
    mapped: list[str] = []
    scores: list[float] = []
    candidates: list[str] = []
    matched_flags: list[bool] = []

    for raw in unique_values:
        keys.append(raw)
        if raw in canonical_set:
            mapped.append(raw)
            scores.append(1.0)
            candidates.append(f"{raw}(1.00)")
            matched_flags.append(True)
            continue
        raw_lower = raw.lower()
        scored = [
            (difflib.SequenceMatcher(None, raw_lower, cand_lower).ratio(), cand) for cand, cand_lower in canonical_lower
        ]
        scored.sort(key=lambda item: (-item[0], item[1]))
        top = scored[:max_candidates]
        best_score, best_cand = top[0]
        rounded = round(float(best_score), 4)
        is_match = best_score >= threshold
        mapped.append(best_cand if is_match else raw)
        scores.append(rounded)
        candidates.append("; ".join(f"{cand}({score:.2f})" for score, cand in top))
        matched_flags.append(is_match)

    return pl.DataFrame(
        {
            "_std_key": keys,
            "_std_mapped": mapped,
            "_std_score": scores,
            "_std_cand": candidates,
            "_std_matched": matched_flags,
        },
        schema={
            "_std_key": pl.String,
            "_std_mapped": pl.String,
            "_std_score": pl.Float64,
            "_std_cand": pl.String,
            "_std_matched": pl.Boolean,
        },
    )


def apply_standardization_with_row_flags(
    frame: pl.DataFrame,
    column: str,
    rules: Sequence[StandardizationRuleItem],
    *,
    output_column: str | None = None,
    include_confidence: bool = False,
) -> tuple[pl.DataFrame, StandardizationStats, pl.Series, pl.Series]:
    """按顺序执行版本化标准化规则并返回结果帧、聚合变更统计以及逐行变更/未命中布尔掩码（纯 Polars 向量化）。"""
    if not rules:
        raise ValueError("标准化规则列表不能为空")
    if column not in frame.columns:
        raise ValueError("标准化目标列不存在")
    if frame.schema[column] != pl.String:
        raise ValueError("标准化目标列必须为文本类型")

    target = output_column or column
    if not _FIELD_NAME_RE.fullmatch(target) or target == "suppressed":
        raise ValueError("标准化输出列名无效")
    if target != column and target in frame.columns:
        raise ValueError("标准化输出列与既有列冲突")

    conf_col = f"{target}_confidence"
    cand_col = f"{target}_candidates"
    if include_confidence:
        for extra_col in (conf_col, cand_col):
            if not _FIELD_NAME_RE.fullmatch(extra_col) or extra_col in frame.columns or extra_col == target:
                raise ValueError("置信度或候选输出列名无效或与既有列冲突")

    work_col = "__std_value__"
    work_conf = "__std_confidence__"
    work_cand = "__std_candidates__"
    work_matched = "__std_matched__"

    has_lookup_rule = any(r.kind in {"exact_map", "fuzzy_synonym"} for r in rules)

    current = (
        frame.lazy()
        .with_columns(
            pl.col(column).alias(work_col),
            pl.lit(None, dtype=pl.Float64).alias(work_conf),
            pl.lit(None, dtype=pl.String).alias(work_cand),
            pl.lit(False, dtype=pl.Boolean).alias(work_matched),
        )
        .collect()
    )

    for rule in rules:
        col_expr = pl.col(work_col)
        if rule.kind == "normalize":
            normalized = _apply_normalize_expr(col_expr, rule.operations)
            changed = col_expr.is_not_null() & (normalized != col_expr)
            current = (
                current.lazy()
                .with_columns(
                    normalized.alias(work_col),
                    pl.when(changed).then(pl.lit(True)).otherwise(pl.col(work_matched)).alias(work_matched),
                )
                .collect()
            )
        elif rule.kind == "regex_replace":
            assert rule.pattern is not None
            replaced = col_expr.str.replace_all(rule.pattern, rule.replacement)
            changed = col_expr.is_not_null() & (replaced != col_expr)
            current = (
                current.lazy()
                .with_columns(
                    replaced.alias(work_col),
                    pl.when(changed).then(pl.lit(True)).otherwise(pl.col(work_matched)).alias(work_matched),
                )
                .collect()
            )
        elif rule.kind == "exact_map":
            canonical_targets = list(dict.fromkeys(rule.mapping.values()))
            if rule.case_sensitive:
                keys_list = list(rule.mapping.keys())
                mapped_expr = col_expr.replace(rule.mapping)
                hit_expr = col_expr.is_in(keys_list) | col_expr.is_in(canonical_targets)
            else:
                lower_map = {k.lower(): v for k, v in rule.mapping.items()}
                lower_targets = [v.lower() for v in canonical_targets]
                lowered = col_expr.str.to_lowercase()
                in_map = lowered.is_in(list(lower_map.keys()))
                mapped_expr = pl.when(in_map).then(lowered.replace(lower_map)).otherwise(col_expr)
                hit_expr = in_map | lowered.is_in(lower_targets)
            hit_non_null = col_expr.is_not_null() & hit_expr
            current = (
                current.lazy()
                .with_columns(
                    mapped_expr.alias(work_col),
                    pl.when(hit_non_null)
                    .then(pl.lit(1.0, dtype=pl.Float64))
                    .otherwise(pl.col(work_conf))
                    .alias(work_conf),
                    pl.when(hit_non_null).then(mapped_expr).otherwise(pl.col(work_cand)).alias(work_cand),
                    pl.when(hit_non_null).then(pl.lit(True)).otherwise(pl.col(work_matched)).alias(work_matched),
                )
                .collect()
            )
        elif rule.kind == "fuzzy_synonym":
            uniques = current.lazy().select(pl.col(work_col).drop_nulls().unique()).collect().get_column(work_col)
            if uniques.len() > MAX_FUZZY_UNIQUE_VALUES:
                raise ValueError(f"模糊匹配唯一值数量超过上限（{MAX_FUZZY_UNIQUE_VALUES}），请先归一化或分组")
            lookup = _fuzzy_lookup_frame(
                uniques.to_list(),
                rule.canonical_values,
                threshold=rule.threshold,
                max_candidates=rule.max_candidates,
            )
            current = (
                current.lazy()
                .join(lookup.lazy(), left_on=work_col, right_on="_std_key", how="left", validate="m:1")
                .with_columns(
                    pl.coalesce([pl.col("_std_mapped"), pl.col(work_col)]).alias(work_col),
                    pl.coalesce([pl.col("_std_score"), pl.col(work_conf)]).alias(work_conf),
                    pl.coalesce([pl.col("_std_cand"), pl.col(work_cand)]).alias(work_cand),
                    (pl.col(work_matched) | pl.col("_std_matched").fill_null(False)).alias(work_matched),
                )
                .drop(["_std_mapped", "_std_score", "_std_cand", "_std_matched"])
                .collect()
            )

    orig_expr = pl.col(column)
    final_expr = pl.col(work_col)
    non_null = orig_expr.is_not_null()
    changed_expr = non_null & (final_expr != orig_expr)

    stats_row = (
        current.lazy()
        .select(
            pl.len().alias("total_rows"),
            non_null.sum().cast(pl.Int64).alias("non_null_rows"),
            changed_expr.sum().cast(pl.Int64).alias("changed_rows"),
            (non_null & ~pl.col(work_matched)).sum().cast(pl.Int64).alias("unmatched_rows"),
        )
        .collect()
        .row(0)
    )
    total_rows = int(stats_row[0])
    non_null_rows = int(stats_row[1] or 0)
    changed_rows = int(stats_row[2] or 0)
    unmatched_rows = int(stats_row[3] or 0) if has_lookup_rule else 0
    unchanged_rows = max(0, non_null_rows - changed_rows)
    change_ratio = round(changed_rows / non_null_rows, 6) if non_null_rows > 0 else 0.0
    stats = StandardizationStats(
        total_rows=total_rows,
        non_null_rows=non_null_rows,
        changed_rows=changed_rows,
        unchanged_rows=unchanged_rows,
        unmatched_rows=unmatched_rows,
        change_ratio=change_ratio,
    )

    extra_exprs: list[pl.Expr] = [pl.col(work_col).alias(target)]
    if include_confidence:
        default_conf = 0.0 if has_lookup_rule else 1.0
        conf_expr = (
            pl.when(non_null)
            .then(pl.col(work_conf).fill_null(pl.lit(default_conf, dtype=pl.Float64)))
            .otherwise(pl.lit(None, dtype=pl.Float64))
            .alias(conf_col)
        )
        cand_expr = pl.when(non_null).then(pl.col(work_cand)).otherwise(pl.lit(None, dtype=pl.String)).alias(cand_col)
        extra_exprs.extend([conf_expr, cand_expr])

    flags_df = (
        current.lazy()
        .select(
            changed_expr.fill_null(False).alias("__changed__"),
            (
                (non_null & ~pl.col(work_matched)).fill_null(False)
                if has_lookup_rule
                else pl.lit(False, dtype=pl.Boolean)
            ).alias("__unmatched__"),
        )
        .collect()
    )
    result = current.lazy().with_columns(extra_exprs).drop([work_col, work_conf, work_cand, work_matched]).collect()
    return result, stats, flags_df["__changed__"], flags_df["__unmatched__"]


def apply_standardization_with_stats(
    frame: pl.DataFrame,
    column: str,
    rules: Sequence[StandardizationRuleItem],
    *,
    output_column: str | None = None,
    include_confidence: bool = False,
) -> tuple[pl.DataFrame, StandardizationStats]:
    """按顺序执行版本化标准化规则并返回结果帧与聚合变更统计（纯 Polars 向量化）。"""
    result, stats, _, _ = apply_standardization_with_row_flags(
        frame,
        column,
        rules,
        output_column=output_column,
        include_confidence=include_confidence,
    )
    return result, stats


def apply_standardization_rules(
    frame: pl.DataFrame,
    column: str,
    rules: Sequence[StandardizationRuleItem],
    *,
    output_column: str | None = None,
    include_confidence: bool = False,
) -> pl.DataFrame:
    """对输入表的指定文本列按顺序向量化执行标准化规则。"""
    result, _ = apply_standardization_with_stats(
        frame,
        column,
        rules,
        output_column=output_column,
        include_confidence=include_confidence,
    )
    return result


def _coerce_rule(raw: StandardizationRuleItem | dict[str, Any]) -> StandardizationRuleItem:
    if isinstance(raw, StandardizationRuleItem):
        return raw
    return StandardizationRuleItem.model_validate(raw)


def _rule_fingerprint(rule: StandardizationRuleItem) -> str:
    return rule.model_dump_json(exclude={"rule_id", "description"})


def _describe_rule(rule: StandardizationRuleItem) -> str:
    if rule.kind == "exact_map":
        return f"精确映射（{len(rule.mapping)} 项）"
    if rule.kind == "normalize":
        return f"文本归一化（{' → '.join(rule.operations)}）"
    if rule.kind == "regex_replace":
        return f"正则替换（/{rule.pattern}/ → '{rule.replacement}'）"
    return f"模糊同义词匹配（词表 {len(rule.canonical_values)} 项，阈值 {rule.threshold:.2f}）"


def _build_change_entry(
    rule_key: str, before: StandardizationRuleItem, after: StandardizationRuleItem
) -> RuleChangeEntry:
    added_mappings: dict[str, str] = {}
    removed_mappings: dict[str, str] = {}
    changed_mappings: dict[str, tuple[str, str]] = {}
    details: list[str] = []

    if before.kind == "exact_map" and after.kind == "exact_map":
        old_map, new_map = before.mapping, after.mapping
        added_mappings = {k: new_map[k] for k in new_map.keys() - old_map.keys()}
        removed_mappings = {k: old_map[k] for k in old_map.keys() - new_map.keys()}
        changed_mappings = {
            k: (old_map[k], new_map[k]) for k in old_map.keys() & new_map.keys() if old_map[k] != new_map[k]
        }
        if added_mappings:
            details.append(f"新增映射 {len(added_mappings)} 项")
        if removed_mappings:
            details.append(f"删除映射 {len(removed_mappings)} 项")
        if changed_mappings:
            details.append(f"修改映射 {len(changed_mappings)} 项")
        if before.case_sensitive != after.case_sensitive:
            details.append(f"大小写敏感由 {before.case_sensitive} 改为 {after.case_sensitive}")
    elif before.kind == "normalize" and after.kind == "normalize":
        details.append(f"归一化序列由 {'→'.join(before.operations)} 改为 {'→'.join(after.operations)}")
    elif before.kind == "regex_replace" and after.kind == "regex_replace":
        details.append(
            f"正则替换由 /{before.pattern}/→'{before.replacement}' 改为 /{after.pattern}/→'{after.replacement}'"
        )
    elif before.kind == "fuzzy_synonym" and after.kind == "fuzzy_synonym":
        if before.threshold != after.threshold:
            details.append(f"阈值由 {before.threshold:.2f} 改为 {after.threshold:.2f}")
        added_c = set(after.canonical_values) - set(before.canonical_values)
        removed_c = set(before.canonical_values) - set(after.canonical_values)
        if added_c:
            details.append(f"词表新增 {len(added_c)} 项")
        if removed_c:
            details.append(f"词表删除 {len(removed_c)} 项")
        if before.max_candidates != after.max_candidates:
            details.append(f"候选数上限由 {before.max_candidates} 改为 {after.max_candidates}")
    else:
        details.append(f"规则类型由 {before.kind} 变更为 {after.kind}")

    summary = f"规则 {rule_key} 变更：" + ("；".join(details) if details else "配置更新")
    return RuleChangeEntry(
        rule_key=rule_key,
        kind=after.kind,
        before=before,
        after=after,
        added_mappings=added_mappings,
        removed_mappings=removed_mappings,
        changed_mappings=changed_mappings,
        summary=summary,
    )


def diff_rule_versions(
    v1_rules: Sequence[StandardizationRuleItem | dict[str, Any]],
    v2_rules: Sequence[StandardizationRuleItem | dict[str, Any]],
) -> RuleVersionDiff:
    """对比两个版本标准化规则清单，返回新增、删除与变更明细以解释口径变更导致的新旧数字差异。"""
    old_items = [_coerce_rule(item) for item in v1_rules]
    new_items = [_coerce_rule(item) for item in v2_rules]

    added: list[RuleDiffEntry] = []
    removed: list[RuleDiffEntry] = []
    changed: list[RuleChangeEntry] = []
    unchanged_count = 0

    # 1. 先按显式 rule_id 精确对齐
    old_by_id: dict[str, StandardizationRuleItem] = {}
    new_by_id: dict[str, StandardizationRuleItem] = {}
    old_anon: list[StandardizationRuleItem] = []
    new_anon: list[StandardizationRuleItem] = []

    for item in old_items:
        if item.rule_id is not None:
            old_by_id[item.rule_id] = item
        else:
            old_anon.append(item)
    for item in new_items:
        if item.rule_id is not None:
            new_by_id[item.rule_id] = item
        else:
            new_anon.append(item)

    for rid, old_rule in old_by_id.items():
        if rid not in new_by_id:
            removed.append(
                RuleDiffEntry(
                    rule_key=rid,
                    kind=old_rule.kind,
                    rule=old_rule,
                    summary=f"删除规则 {rid}：{_describe_rule(old_rule)}",
                )
            )
        else:
            new_rule = new_by_id[rid]
            if _rule_fingerprint(old_rule) == _rule_fingerprint(new_rule):
                unchanged_count += 1
            else:
                changed.append(_build_change_entry(rid, old_rule, new_rule))

    for rid, new_rule in new_by_id.items():
        if rid not in old_by_id:
            added.append(
                RuleDiffEntry(
                    rule_key=rid,
                    kind=new_rule.kind,
                    rule=new_rule,
                    summary=f"新增规则 {rid}：{_describe_rule(new_rule)}",
                )
            )

    # 2. 对未声明 rule_id 的条目：先消除内容完全一致的规则，再按同类顺序配对为变更/增删
    unmatched_new_indices = list(range(len(new_anon)))
    leftover_old: list[StandardizationRuleItem] = []
    for old_rule in old_anon:
        old_fp = _rule_fingerprint(old_rule)
        matched_idx = next(
            (idx for idx in unmatched_new_indices if _rule_fingerprint(new_anon[idx]) == old_fp),
            None,
        )
        if matched_idx is not None:
            unmatched_new_indices.remove(matched_idx)
            unchanged_count += 1
        else:
            leftover_old.append(old_rule)
    leftover_new = [new_anon[idx] for idx in unmatched_new_indices]

    kinds_order = ("exact_map", "normalize", "regex_replace", "fuzzy_synonym")
    for kind in kinds_order:
        old_group = [r for r in leftover_old if r.kind == kind]
        new_group = [r for r in leftover_new if r.kind == kind]
        pair_count = min(len(old_group), len(new_group))
        for idx in range(pair_count):
            key = f"{kind}#{idx + 1}"
            changed.append(_build_change_entry(key, old_group[idx], new_group[idx]))
        for idx in range(pair_count, len(old_group)):
            key = f"{kind}#{idx + 1}"
            removed.append(
                RuleDiffEntry(
                    rule_key=key,
                    kind=old_group[idx].kind,
                    rule=old_group[idx],
                    summary=f"删除规则 {key}：{_describe_rule(old_group[idx])}",
                )
            )
        for idx in range(pair_count, len(new_group)):
            key = f"{kind}#{idx + 1}"
            added.append(
                RuleDiffEntry(
                    rule_key=key,
                    kind=new_group[idx].kind,
                    rule=new_group[idx],
                    summary=f"新增规则 {key}：{_describe_rule(new_group[idx])}",
                )
            )

    has_changes = bool(added or removed or changed)
    summary = (
        f"规则版本差异：新增 {len(added)} 条、删除 {len(removed)} 条、"
        f"变更 {len(changed)} 条，未变更 {unchanged_count} 条"
        if has_changes
        else f"两个版本规则完全一致（共 {unchanged_count} 条）"
    )
    return RuleVersionDiff(
        added=added,
        removed=removed,
        changed=changed,
        unchanged_count=unchanged_count,
        has_changes=has_changes,
        summary=summary,
    )
