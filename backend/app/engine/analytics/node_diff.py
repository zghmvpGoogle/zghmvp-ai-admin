"""节点逐行差异核查纯计算模块（#413 / BL-013，Q21）。

在同一次受控隔离执行中对目标节点的上下游帧附加单调行身份序号（__diff_row_seq__），
精确识别并分页返回被删行、修改前后对照行、未匹配行与异常标记行：
1. 完整保留重复行（严格按同次执行行身份序号与多重集计数，分页不漏行、不合并重复行）；
2. 涉人受保护来源（person_key / person_aggregate / hidden / LookupNode）一律 fail-closed 拦截，零业务行外泄；
3. 严禁暴露内部系统列（ROW_DEPARTMENT / __diff_row_seq__ 等），仅输出经授权可见且脱敏后的列。
"""

from __future__ import annotations

import operator
from collections.abc import Sequence
from datetime import date
from typing import Literal

import polars as pl
from pydantic import Field

from app.engine.analytics.combine import _restrict, combine
from app.engine.analytics.ml_ops import AnomalyDetectNode, apply_ml_op
from app.engine.analytics.nodes import (
    FilterNode,
    JoinNode,
    LookupNode,
    Node,
    OrgMatchNode,
    Scalar,
    SplitNode,
    StandardizeNode,
)
from app.engine.analytics.org_match import apply_org_match, org_match_payload_columns
from app.engine.analytics.plan import State, result_rows, step
from app.engine.analytics.processing import (
    CleanNode,
    ConvertNode,
    DeduplicateNode,
    DropEmptyNode,
    MissingNode,
    TrimNode,
    _cell_empty,
    process,
)
from app.engine.analytics.registry import Strict
from app.engine.analytics.rules import apply_standardization_with_row_flags
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits

type NodeDiffCategory = Literal["removed", "modified", "unmatched", "anomalous"]
type NodeDiffRequestedCategory = Literal["auto", "removed", "modified", "unmatched", "anomalous"]

_SEQ_COL = "__diff_row_seq__"
_SIDE_COL = "__diff_side__"

_OPS = {
    "eq": operator.eq,
    "ne": operator.ne,
    "gt": operator.gt,
    "ge": operator.ge,
    "lt": operator.lt,
    "le": operator.le,
}

SUPPORTED_NODE_DIFF_TYPES: frozenset[str] = frozenset(
    {
        "deduplicate",
        "filter",
        "split",
        "missing_values",
        "drop_empty",
        "trim",
        "convert_type",
        "standardize",
        "clean",
        "org_match",
        "join",
        "lookup",
        "anomaly_detect",
    }
)


class NodeDiffCellChangePayload(Strict):
    """单个被修改单元格的前后值对照。"""

    column: str
    before: Scalar | None = None
    after: Scalar | None = None


class NodeDiffRowPayload(Strict):
    """分页返回的单条节点差异行（携带同次执行 1-based 原始行身份序号）。"""

    row_index: int = Field(ge=1)
    category: NodeDiffCategory
    reason: str
    values: dict[str, Scalar | None]
    changes: list[NodeDiffCellChangePayload] = Field(default_factory=list)


class NodeDiffResultPayload(Strict):
    """节点逐行差异核查隔离进程返回载体。"""

    node_id: str
    node_type: str
    supported: bool
    protected_blocked: bool = False
    protected_reason: str | None = None
    available_categories: list[NodeDiffCategory] = Field(default_factory=list)
    active_category: NodeDiffCategory | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    columns: dict[str, str] = Field(default_factory=dict)
    highlight_columns: list[str] = Field(default_factory=list)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)
    total: int = Field(default=0, ge=0)
    rows: list[NodeDiffRowPayload] = Field(default_factory=list)


def _public_schema(frame: pl.DataFrame) -> dict[str, str]:
    return {col: str(dtype) for col, dtype in frame.schema.items() if col not in {ROW_DEPARTMENT, _SEQ_COL, _SIDE_COL}}


def _drop_internal(frame: pl.DataFrame) -> pl.DataFrame:
    return frame.drop([c for c in (ROW_DEPARTMENT, _SEQ_COL, _SIDE_COL) if c in frame.columns])


def _sanitize_non_finite_floats(frame: pl.DataFrame) -> pl.DataFrame:
    float_cols = [c for c, dtype in frame.schema.items() if dtype.is_float()]
    if not float_cols:
        return frame
    return frame.with_columns(
        pl.when(pl.col(c).is_finite()).then(pl.col(c)).otherwise(pl.lit(None, dtype=frame.schema[c])).alias(c)
        for c in float_cols
    )


def _paginate_frame(frame: pl.DataFrame, *, page: int, page_size: int) -> tuple[pl.DataFrame, int]:
    total = frame.height
    offset = (page - 1) * page_size
    if offset >= total:
        return frame.clear(), total
    return frame.slice(offset, page_size), total


def _is_missing_expr(column: str, dtype: pl.DataType) -> pl.Expr:
    value = pl.col(column)
    return value.is_null() | value.is_nan() if dtype.is_float() else value.is_null()


def _condition_predicate(node: FilterNode | SplitNode, frame: pl.DataFrame, params: dict[str, Scalar]) -> pl.Expr:
    condition = node.config
    col_name = condition.column
    dtype = frame.schema[col_name]
    if condition.op in {"in", "not_in"}:
        assert condition.values is not None
        lit_expr_col = pl.col(col_name)
        parsed_values: list[object] = []
        for item in condition.values:
            if isinstance(item, str) and (dtype == pl.Date or isinstance(dtype, pl.Datetime)):
                parsed_values.append(date.fromisoformat(item))
                if isinstance(dtype, pl.Datetime):
                    lit_expr_col = lit_expr_col.dt.date()
            else:
                parsed_values.append(item)
        if dtype.is_float():
            if condition.op == "in":
                expr = lit_expr_col.is_not_null() & lit_expr_col.is_not_nan() & lit_expr_col.is_in(parsed_values)
                return expr.fill_null(False)
            return (
                lit_expr_col.is_not_null() & (lit_expr_col.is_nan() | ~lit_expr_col.is_in(parsed_values))
            ).fill_null(False)
        if condition.op == "in":
            return (lit_expr_col.is_not_null() & lit_expr_col.is_in(parsed_values)).fill_null(False)
        return (lit_expr_col.is_not_null() & ~lit_expr_col.is_in(parsed_values)).fill_null(False)
    if condition.parameter is not None:
        value = params[condition.parameter]
        return _OPS[condition.op](pl.col(col_name), pl.lit(value)).fill_null(False)
    literal = condition.value
    assert literal is not None
    lit_expr_col = pl.col(col_name)
    lit_value: object = literal
    if isinstance(literal, str) and (dtype == pl.Date or isinstance(dtype, pl.Datetime)):
        lit_value = date.fromisoformat(literal)
        if isinstance(dtype, pl.Datetime):
            lit_expr_col = lit_expr_col.dt.date()
    return _OPS[condition.op](lit_expr_col, pl.lit(lit_value)).fill_null(False)


def _select_category(
    requested: NodeDiffRequestedCategory,
    available: Sequence[NodeDiffCategory],
    counts: dict[str, int],
) -> NodeDiffCategory | None:
    if not available:
        return None
    if requested != "auto" and requested in available:
        return requested
    for cat in available:
        if counts.get(cat, 0) > 0:
            return cat
    return available[0]


def _rows_from_indexed(
    sliced: pl.DataFrame,
    *,
    category: NodeDiffCategory,
    reason: str,
) -> list[NodeDiffRowPayload]:
    if sliced.is_empty():
        return []
    seqs = [int(v) for v in sliced[_SEQ_COL].to_list()]
    dicts = result_rows(_sanitize_non_finite_floats(_drop_internal(sliced)))
    return [
        NodeDiffRowPayload(
            row_index=seq + 1,
            category=category,
            reason=reason,
            values=row_dict,
            changes=[],
        )
        for seq, row_dict in zip(seqs, dicts, strict=True)
    ]


def _modified_rows_from_indexed(
    before_sliced: pl.DataFrame,
    after_sliced: pl.DataFrame,
    *,
    before_col: str,
    after_col: str,
    reason: str,
) -> list[NodeDiffRowPayload]:
    if after_sliced.is_empty():
        return []
    seqs = [int(v) for v in after_sliced[_SEQ_COL].to_list()]
    before_dicts = result_rows(_sanitize_non_finite_floats(before_sliced.select(before_col)))
    after_dicts = result_rows(_sanitize_non_finite_floats(_drop_internal(after_sliced)))
    rows: list[NodeDiffRowPayload] = []
    for seq, b_dict, a_dict in zip(seqs, before_dicts, after_dicts, strict=True):
        rows.append(
            NodeDiffRowPayload(
                row_index=seq + 1,
                category="modified",
                reason=reason,
                values=a_dict,
                changes=[
                    NodeDiffCellChangePayload(
                        column=after_col,
                        before=b_dict.get(before_col),
                        after=a_dict.get(after_col),
                    )
                ],
            )
        )
    return rows


def _anti_unmatched_indexed(
    indexed: pl.DataFrame,
    other_frame: pl.DataFrame,
    *,
    self_keys: list[str],
    other_keys: list[str],
) -> pl.DataFrame:
    """在带单调序号的帧上精确筛选无右/左键匹配的未匹配行，保留全部重复行及空键行。"""
    self_valid = pl.all_horizontal(pl.col(k).is_not_null() for k in self_keys)
    other_valid = pl.all_horizontal(pl.col(k).is_not_null() for k in other_keys)
    other_keys_df = (
        other_frame.lazy()
        .filter(other_valid)
        .select(*(pl.col(ok).alias(sk) for ok, sk in zip(other_keys, self_keys, strict=True)))
        .unique()
    )
    valid_unmatched = indexed.lazy().filter(self_valid).join(other_keys_df, on=self_keys, how="anti")
    null_key_rows = indexed.lazy().filter(~self_valid)
    return pl.concat([valid_unmatched, null_key_rows], how="vertical").sort(_SEQ_COL).collect()


def compute_node_diff(
    node: Node,
    upstream_states: Sequence[State],
    *,
    params: dict[str, Scalar],
    limits: Limits,
    org_lookups: dict[str, pl.DataFrame] | None = None,
    category: NodeDiffRequestedCategory = "auto",
    page: int = 1,
    page_size: int = 20,
    port: str = "output",
) -> NodeDiffResultPayload:
    """在同一次受控执行内计算目标节点的逐行差异并按行身份序号确定性分页。"""
    if node.type not in SUPPORTED_NODE_DIFF_TYPES:
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=False,
            page=page,
            page_size=page_size,
        )

    # 绝对红线：任何涉人、保护汇总、隐藏或 LookupNode 均严格拦截，零业务行外泄。
    if isinstance(node, LookupNode) or any(
        st.view.person_key is not None or st.person_aggregate or st.hidden or st.view.lookup is not None
        for st in upstream_states
    ):
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            protected_blocked=True,
            protected_reason="涉人或受保护来源禁止查看逐行明细与行级差异，仅允许查看保护汇总与列结构。",
            page=page,
            page_size=page_size,
        )

    if isinstance(node, DeduplicateNode):
        (upstream,) = upstream_states
        # 先经原算子执行校验（确保 missing_key / invalid_config 语义与正式运行 100% 一致）
        out_view = process(node, upstream.view)
        up_frame = upstream.view.frame
        indexed = up_frame.with_row_index(_SEQ_COL)
        keys = node.config.keys
        order = node.config.order_by
        rest = sorted(set(up_frame.columns) - {order})
        subset = [ROW_DEPARTMENT, *keys] if ROW_DEPARTMENT in up_frame.columns else keys
        kept_idx = (
            indexed.lazy()
            .sort(
                [order, *rest, _SEQ_COL],
                descending=[node.config.descending, *[False] * len(rest), False],
                nulls_last=True,
            )
            .unique(subset=subset, keep="first", maintain_order=True)
            .collect()
        )
        kept_seqs = kept_idx[_SEQ_COL]
        removed_idx = indexed.filter(~pl.col(_SEQ_COL).is_in(kept_seqs.implode()))
        available: list[NodeDiffCategory] = ["removed"]
        counts = {
            "input_rows": indexed.height,
            "output_rows": out_view.frame.height,
            "removed": removed_idx.height,
        }
        active = _select_category(category, available, counts)
        sliced, total = _paginate_frame(removed_idx, page=page, page_size=page_size)
        reason = f"按 {', '.join(keys)} 去重被移除（优先保留 {order} {'较大' if node.config.descending else '较小'}值）"
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            available_categories=available,
            active_category=active,
            counts=counts,
            columns=_public_schema(up_frame),
            highlight_columns=list(dict.fromkeys([*keys, order])),
            page=page,
            page_size=page_size,
            total=total,
            rows=_rows_from_indexed(sliced, category="removed", reason=reason),
        )

    if isinstance(node, FilterNode | SplitNode):
        (upstream,) = upstream_states
        out_state = step(node, upstream, params, limits, port=port if isinstance(node, SplitNode) else "output")
        up_frame = upstream.view.frame
        indexed = up_frame.with_row_index(_SEQ_COL)
        predicate = _condition_predicate(node, up_frame, params)
        diff_idx = indexed.filter(~predicate)
        cat: NodeDiffCategory = "unmatched" if isinstance(node, SplitNode) else "removed"
        available = [cat]
        matched_count = indexed.height - diff_idx.height
        counts = {
            "input_rows": indexed.height,
            "output_rows": out_state.view.frame.height,
            "matched": matched_count,
            cat: diff_idx.height,
        }
        active = _select_category(category, available, counts)
        sliced, total = _paginate_frame(diff_idx, page=page, page_size=page_size)
        reason = "未满足分流条件（落入未匹配端口）" if isinstance(node, SplitNode) else "未满足筛选条件被过滤"
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            available_categories=available,
            active_category=active,
            counts=counts,
            columns=_public_schema(up_frame),
            highlight_columns=[node.config.column],
            page=page,
            page_size=page_size,
            total=total,
            rows=_rows_from_indexed(sliced, category=cat, reason=reason),
        )

    if isinstance(node, MissingNode):
        (upstream,) = upstream_states
        out_view = process(node, upstream.view)
        up_frame = upstream.view.frame
        col = node.config.column
        indexed = up_frame.with_row_index(_SEQ_COL)
        missing_mask = _is_missing_expr(col, up_frame.schema[col])
        if node.config.action in {"drop", "reject"}:
            removed_idx = indexed.filter(missing_mask)
            available: list[NodeDiffCategory] = ["removed"]
            counts = {
                "input_rows": indexed.height,
                "output_rows": out_view.frame.height,
                "removed": removed_idx.height,
            }
            active = _select_category(category, available, counts)
            sliced, total = _paginate_frame(removed_idx, page=page, page_size=page_size)
            return NodeDiffResultPayload(
                node_id=node.id,
                node_type=node.type,
                supported=True,
                available_categories=available,
                active_category=active,
                counts=counts,
                columns=_public_schema(up_frame),
                highlight_columns=[col],
                page=page,
                page_size=page_size,
                total=total,
                rows=_rows_from_indexed(sliced, category="removed", reason=f"列「{col}」为空值被移除"),
            )
        out_indexed = out_view.frame.with_row_index(_SEQ_COL)
        mod_before = indexed.filter(missing_mask)
        mod_after = out_indexed.filter(pl.col(_SEQ_COL).is_in(mod_before[_SEQ_COL].implode()))
        available_mod: list[NodeDiffCategory] = ["modified"]
        counts = {
            "input_rows": indexed.height,
            "output_rows": out_view.frame.height,
            "modified": mod_after.height,
        }
        active = _select_category(category, available_mod, counts)
        sliced_after, total = _paginate_frame(mod_after, page=page, page_size=page_size)
        sliced_before, _ = _paginate_frame(mod_before, page=page, page_size=page_size)
        fill_desc = "填零" if node.config.action == "zero" else "填空文本"
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            available_categories=available_mod,
            active_category=active,
            counts=counts,
            columns=_public_schema(out_view.frame),
            highlight_columns=[col],
            page=page,
            page_size=page_size,
            total=total,
            rows=_modified_rows_from_indexed(
                sliced_before,
                sliced_after,
                before_col=col,
                after_col=col,
                reason=f"空值填充（{fill_desc}）",
            ),
        )

    if isinstance(node, TrimNode | ConvertNode):
        (upstream,) = upstream_states
        out_view = process(node, upstream.view)
        up_frame = upstream.view.frame
        col = node.config.column
        before_indexed = up_frame.with_row_index(_SEQ_COL)
        after_indexed = out_view.frame.with_row_index(_SEQ_COL)
        if up_frame.schema[col] == out_view.frame.schema[col]:
            changed_series = (~up_frame[col].eq_missing(out_view.frame[col])).fill_null(False)
        else:
            changed_series = up_frame[col].is_not_null()
        mod_before = before_indexed.filter(changed_series)
        mod_after = after_indexed.filter(changed_series)
        available_trim: list[NodeDiffCategory] = ["modified"]
        counts = {
            "input_rows": up_frame.height,
            "output_rows": out_view.frame.height,
            "modified": mod_after.height,
        }
        active = _select_category(category, available_trim, counts)
        sliced_after, total = _paginate_frame(mod_after, page=page, page_size=page_size)
        sliced_before, _ = _paginate_frame(mod_before, page=page, page_size=page_size)
        reason = "去除首尾空白变更" if isinstance(node, TrimNode) else f"类型转换为 {node.config.target}"
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            available_categories=available_trim,
            active_category=active,
            counts=counts,
            columns=_public_schema(out_view.frame),
            highlight_columns=[col],
            page=page,
            page_size=page_size,
            total=total,
            rows=_modified_rows_from_indexed(
                sliced_before,
                sliced_after,
                before_col=col,
                after_col=col,
                reason=reason,
            ),
        )

    if isinstance(node, StandardizeNode):
        (upstream,) = upstream_states
        cfg = node.config
        up_frame = upstream.view.frame
        out_frame, stats, changed_mask, unmatched_mask = apply_standardization_with_row_flags(
            up_frame,
            cfg.column,
            cfg.rules,
            output_column=cfg.output_column,
            include_confidence=cfg.include_confidence,
        )
        target_col = cfg.output_column or cfg.column
        has_lookup_rule = any(r.kind in {"exact_map", "fuzzy_synonym"} for r in cfg.rules)
        available_std: list[NodeDiffCategory] = ["modified", "unmatched"] if has_lookup_rule else ["modified"]
        counts = {
            "input_rows": stats.total_rows,
            "output_rows": out_frame.height,
            "modified": stats.changed_rows,
            "unmatched": stats.unmatched_rows,
        }
        active = _select_category(category, available_std, counts)
        before_indexed = up_frame.with_row_index(_SEQ_COL)
        after_indexed = out_frame.with_row_index(_SEQ_COL)
        if active == "unmatched":
            unmatched_idx = after_indexed.filter(unmatched_mask)
            sliced, total = _paginate_frame(unmatched_idx, page=page, page_size=page_size)
            rows = _rows_from_indexed(sliced, category="unmatched", reason="未命中业务标准化映射规则（保留原值）")
        else:
            mod_before = before_indexed.filter(changed_mask)
            mod_after = after_indexed.filter(changed_mask)
            sliced_after, total = _paginate_frame(mod_after, page=page, page_size=page_size)
            sliced_before, _ = _paginate_frame(mod_before, page=page, page_size=page_size)
            rows = _modified_rows_from_indexed(
                sliced_before,
                sliced_after,
                before_col=cfg.column,
                after_col=target_col,
                reason="业务标准化规则映射变更",
            )
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            available_categories=available_std,
            active_category=active,
            counts=counts,
            columns=_public_schema(out_frame),
            highlight_columns=list(dict.fromkeys([cfg.column, target_col])),
            page=page,
            page_size=page_size,
            total=total,
            rows=rows,
        )

    if isinstance(node, CleanNode):
        (upstream,) = upstream_states
        cfg = node.config
        up_frame = upstream.view.frame
        out_view = process(node, upstream.view)
        if cfg.action in {"regex_replace", "regex_extract"}:
            default_col = cfg.column if cfg.action == "regex_replace" else f"{cfg.column}_extracted"
            target_col = cfg.output_column or default_col
            before_indexed = up_frame.with_row_index(_SEQ_COL)
            after_indexed = out_view.frame.with_row_index(_SEQ_COL)
            available_clean: list[NodeDiffCategory]
            if cfg.action == "regex_replace":
                changed_mask = (~up_frame[cfg.column].eq_missing(out_view.frame[target_col])).fill_null(False)
                mod_before = before_indexed.filter(changed_mask)
                mod_after = after_indexed.filter(changed_mask)
                available_clean = ["modified"]
                counts = {
                    "input_rows": up_frame.height,
                    "output_rows": out_view.frame.height,
                    "modified": mod_after.height,
                }
                active = _select_category(category, available_clean, counts)
                sliced_after, total = _paginate_frame(mod_after, page=page, page_size=page_size)
                sliced_before, _ = _paginate_frame(mod_before, page=page, page_size=page_size)
                rows = _modified_rows_from_indexed(
                    sliced_before,
                    sliced_after,
                    before_col=cfg.column,
                    after_col=target_col,
                    reason="正则替换变更",
                )
            else:
                extracted_mask = out_view.frame[target_col].is_not_null()
                unmatched_mask = up_frame[cfg.column].is_not_null() & out_view.frame[target_col].is_null()
                available_clean = ["unmatched", "modified"]
                counts = {
                    "input_rows": up_frame.height,
                    "output_rows": out_view.frame.height,
                    "unmatched": int(unmatched_mask.sum()),
                    "modified": int(extracted_mask.sum()),
                }
                active = _select_category(category, available_clean, counts)
                if active == "unmatched":
                    sliced, total = _paginate_frame(
                        after_indexed.filter(unmatched_mask), page=page, page_size=page_size
                    )
                    rows = _rows_from_indexed(sliced, category="unmatched", reason="正则提取未命中")
                else:
                    sliced_after, total = _paginate_frame(
                        after_indexed.filter(extracted_mask), page=page, page_size=page_size
                    )
                    sliced_before, _ = _paginate_frame(
                        before_indexed.filter(extracted_mask), page=page, page_size=page_size
                    )
                    rows = _modified_rows_from_indexed(
                        sliced_before,
                        sliced_after,
                        before_col=cfg.column,
                        after_col=target_col,
                        reason="正则提取命中",
                    )
            return NodeDiffResultPayload(
                node_id=node.id,
                node_type=node.type,
                supported=True,
                available_categories=available_clean,
                active_category=active,
                counts=counts,
                columns=_public_schema(out_view.frame),
                highlight_columns=list(dict.fromkeys([cfg.column, target_col])),
                page=page,
                page_size=page_size,
                total=total,
                rows=rows,
            )

        # clean.outlier_flag：先在不过滤副本上计算异常标记，确保 filter_outliers=True 时同样可查看被标出/被删除的异常行
        target_col = cfg.output_column or f"{cfg.column}_is_outlier"
        unfiltered_node = node.model_copy(update={"config": cfg.model_copy(update={"filter_outliers": False})})
        flagged_view = process(unfiltered_node, upstream.view)
        flagged_idx = flagged_view.frame.with_row_index(_SEQ_COL).filter(pl.col(target_col).fill_null(False))
        available_outlier: list[NodeDiffCategory] = ["anomalous", "removed"] if cfg.filter_outliers else ["anomalous"]
        counts = {
            "input_rows": up_frame.height,
            "output_rows": out_view.frame.height,
            "anomalous": flagged_idx.height,
            **({"removed": flagged_idx.height} if cfg.filter_outliers else {}),
        }
        active = _select_category(category, available_outlier, counts)
        sliced, total = _paginate_frame(flagged_idx, page=page, page_size=page_size)
        cat_out: NodeDiffCategory = "removed" if active == "removed" else "anomalous"
        method_label = "Z-Score" if cfg.method == "zscore" else "IQR"
        reason = f"{method_label} 异常值被过滤移除" if cat_out == "removed" else f"{method_label} 标记为异常值"
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            available_categories=available_outlier,
            active_category=active,
            counts=counts,
            columns=_public_schema(flagged_view.frame),
            highlight_columns=list(dict.fromkeys([cfg.column, target_col])),
            page=page,
            page_size=page_size,
            total=total,
            rows=_rows_from_indexed(sliced, category=cat_out, reason=reason),
        )

    if isinstance(node, AnomalyDetectNode):
        (upstream,) = upstream_states
        cfg = node.config
        ml_out = apply_ml_op(
            node,
            upstream.view,
            person_aggregate=upstream.person_aggregate,
            grouped=upstream.grouped,
            schema_only=False,
        )
        out_frame = ml_out.view.frame
        anomalous_idx = (
            out_frame.with_row_index(_SEQ_COL)
            .filter(pl.col(cfg.output_flag_column).fill_null(False))
            .sort([cfg.output_score_column, _SEQ_COL], descending=[True, False], nulls_last=True)
        )
        available_anom: list[NodeDiffCategory] = ["anomalous"]
        counts = {
            "input_rows": upstream.view.frame.height,
            "output_rows": out_frame.height,
            "anomalous": anomalous_idx.height,
        }
        active = _select_category(category, available_anom, counts)
        sliced, total = _paginate_frame(anomalous_idx, page=page, page_size=page_size)
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            available_categories=available_anom,
            active_category=active,
            counts=counts,
            columns=_public_schema(out_frame),
            highlight_columns=list(dict.fromkeys([cfg.value_column, cfg.output_score_column, cfg.output_flag_column])),
            page=page,
            page_size=page_size,
            total=total,
            rows=_rows_from_indexed(
                sliced,
                category="anomalous",
                reason=f"异常检测（{cfg.method}）分值超过阈值 {cfg.threshold}",
            ),
        )

    if isinstance(node, OrgMatchNode):
        (upstream,) = upstream_states
        lookup_df = (org_lookups or {}).get(node.id)
        if lookup_df is None:
            raise ValueError("缺少经办/部门匹配授权查找表")
        out_state = apply_org_match(node, upstream, lookup_df)
        out_frame = out_state.view.frame
        out_idx = out_frame.with_row_index(_SEQ_COL)
        cfg = node.config
        if cfg.on_conflict == "mark_pending":
            status_col = f"{cfg.output_prefix}_match_status"
            unmatched_idx = out_idx.filter(pl.col(status_col) != "matched")
        else:
            primary_dst = org_match_payload_columns(cfg)[0][1]
            unmatched_idx = out_idx.filter(pl.col(primary_dst).is_null())
        available_org: list[NodeDiffCategory] = ["unmatched"]
        counts = {
            "input_rows": upstream.view.frame.height,
            "output_rows": out_frame.height,
            "unmatched": unmatched_idx.height,
        }
        active = _select_category(category, available_org, counts)
        sliced, total = _paginate_frame(unmatched_idx, page=page, page_size=page_size)
        rows: list[NodeDiffRowPayload] = []
        if not sliced.is_empty():
            seqs = [int(v) for v in sliced[_SEQ_COL].to_list()]
            dicts = result_rows(_drop_internal(sliced))
            status_col = f"{cfg.output_prefix}_match_status"
            for seq, row_dict in zip(seqs, dicts, strict=True):
                row_reason = (
                    "组织匹配键存在同名冲突（已标为待核对）"
                    if cfg.on_conflict == "mark_pending" and row_dict.get(status_col) == "pending_review"
                    else "未匹配到当前可见组织资料（保留原行）"
                )
                rows.append(
                    NodeDiffRowPayload(
                        row_index=seq + 1,
                        category="unmatched",
                        reason=row_reason,
                        values=row_dict,
                        changes=[],
                    )
                )
        highlight = [cfg.left_key, *(dst for _, dst in org_match_payload_columns(cfg))]
        if cfg.on_conflict == "mark_pending":
            highlight.append(f"{cfg.output_prefix}_match_status")
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            available_categories=available_org,
            active_category=active,
            counts=counts,
            columns=_public_schema(out_frame),
            highlight_columns=list(dict.fromkeys(highlight)),
            page=page,
            page_size=page_size,
            total=total,
            rows=rows,
        )

    if isinstance(node, DropEmptyNode):
        (upstream,) = upstream_states
        frame = upstream.view.frame
        allowed = set(upstream.view.dimensions) | upstream.view.measures
        public_cols = [c for c in frame.columns if c in allowed]
        out_view = process(node, upstream.view)
        if node.config.scope in {"both", "rows_only"} and frame.height > 0 and public_cols:
            row_empty = pl.all_horizontal(
                _cell_empty(c, frame.schema[c], treat_whitespace=node.config.treat_whitespace_as_empty)
                for c in public_cols
            )
            removed_indexed = frame.with_row_index(_SEQ_COL).filter(row_empty)
        else:
            removed_indexed = frame.with_row_index(_SEQ_COL).clear()
        available_de: list[NodeDiffCategory] = ["removed"]
        counts = {
            "input_rows": frame.height,
            "output_rows": out_view.frame.height,
            "removed": removed_indexed.height,
        }
        active = _select_category(category, available_de, counts)
        sliced, total = _paginate_frame(removed_indexed, page=page, page_size=page_size)
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            available_categories=available_de,
            active_category=active,
            counts=counts,
            columns=_public_schema(frame),
            highlight_columns=public_cols[:4],
            page=page,
            page_size=page_size,
            total=total,
            rows=_rows_from_indexed(sliced, category="removed", reason="整行单元格均为空或纯空白（已清理）"),
        )

    if isinstance(node, JoinNode):
        left_state, right_state = upstream_states
        out_state = combine(node, [left_state, right_state], limits)
        left_view, right_view = left_state.view, right_state.view
        pairs = node.config.resolved_key_pairs()
        l_keys_raw = [lk for lk, _ in pairs]
        r_keys_raw = [rk for _, rk in pairs]
        all_dept_or_excel = all(v.scope_kind == "department_domain" for v in (left_view, right_view)) or all(
            v.scope_kind == "local_excel" for v in (left_view, right_view)
        )
        if all_dept_or_excel:
            assert left_view.authorized_departments is not None
            assert right_view.authorized_departments is not None
            common = left_view.authorized_departments & right_view.authorized_departments
            eff_left = _restrict(left_view, common).frame
            eff_right = _restrict(right_view, common).frame
            left_keys = [ROW_DEPARTMENT, *l_keys_raw]
            right_keys = [ROW_DEPARTMENT, *r_keys_raw]
        else:
            eff_left = left_view.frame
            eff_right = right_view.frame
            left_keys = l_keys_raw
            right_keys = r_keys_raw

        left_indexed = eff_left.with_row_index(_SEQ_COL)
        right_indexed = eff_right.with_row_index(_SEQ_COL)
        how = node.config.how

        if node.config.match_mode in {"fuzzy", "asof"}:
            # 模糊/As-Of 仅支持 inner/left：构造左连接定位精确未命中左表行，不丢失重复行身份
            left_probe_node = node.model_copy(update={"config": node.config.model_copy(update={"how": "left"})})
            probe_out = combine(left_probe_node, [left_state, right_state], limits).view.frame
            if node.config.match_mode == "fuzzy":
                unmatched_mask = probe_out[node.config.confidence_column].is_null()
                # 多候选时先按左表原行检查是否完全无命中：借助单候选左连接 1:1 对齐
                if node.config.fuzzy_max_candidates_per_row > 1:
                    single_probe_node = node.model_copy(
                        update={
                            "config": node.config.model_copy(update={"how": "left", "fuzzy_max_candidates_per_row": 1})
                        }
                    )
                    probe_out = combine(single_probe_node, [left_state, right_state], limits).view.frame
                    unmatched_mask = probe_out[node.config.confidence_column].is_null()
                reason = (
                    "左表行未达模糊相似度阈值（内连接已移除）"
                    if how == "inner"
                    else "左表行未达模糊相似度阈值（左连接保留且置信度为空）"
                )
            else:
                right_out_cols = [c for c in probe_out.columns if c not in eff_left.columns and c != ROW_DEPARTMENT]
                unmatched_mask = (
                    pl.all_horizontal(pl.col(c).is_null() for c in right_out_cols) if right_out_cols else pl.lit(False)
                )
                unmatched_mask = probe_out.select(unmatched_mask.alias("__u__"))["__u__"]
                reason = (
                    "左表行在时间区间与容差内无匹配右表记录（内连接已移除）"
                    if how == "inner"
                    else "左表行在时间区间与容差内无匹配右表记录（左连接保留）"
                )
            unmatched_idx = left_indexed.filter(unmatched_mask)
            avail_adv: list[NodeDiffCategory] = ["unmatched", "removed"] if how == "inner" else ["unmatched"]
            counts = {
                "left_input_rows": eff_left.height,
                "right_input_rows": eff_right.height,
                "output_rows": out_state.view.frame.height,
                "unmatched": unmatched_idx.height,
                **({"removed": unmatched_idx.height} if how == "inner" else {}),
            }
            active = _select_category(category, avail_adv, counts)
            sliced, total = _paginate_frame(unmatched_idx, page=page, page_size=page_size)
            out_cat_adv: NodeDiffCategory = "removed" if active == "removed" else "unmatched"
            return NodeDiffResultPayload(
                node_id=node.id,
                node_type=node.type,
                supported=True,
                available_categories=avail_adv,
                active_category=active,
                counts=counts,
                columns=_public_schema(eff_left),
                highlight_columns=l_keys_raw,
                page=page,
                page_size=page_size,
                total=total,
                rows=_rows_from_indexed(sliced, category=out_cat_adv, reason=reason),
            )

        if how in {"inner", "left"}:
            unmatched_idx = _anti_unmatched_indexed(
                left_indexed,
                eff_right,
                self_keys=left_keys,
                other_keys=right_keys,
            )
            cat_join: NodeDiffCategory = "unmatched"
            available_join_lr: list[NodeDiffCategory] = ["unmatched", "removed"] if how == "inner" else ["unmatched"]
            counts = {
                "left_input_rows": eff_left.height,
                "right_input_rows": eff_right.height,
                "output_rows": out_state.view.frame.height,
                "unmatched": unmatched_idx.height,
                **({"removed": unmatched_idx.height} if how == "inner" else {}),
            }
            active = _select_category(category, available_join_lr, counts)
            sliced, total = _paginate_frame(unmatched_idx, page=page, page_size=page_size)
            out_cat: NodeDiffCategory = "removed" if active == "removed" else cat_join
            reason = (
                "左表行在右表无匹配键（内连接已移除）"
                if how == "inner"
                else "左表行在右表无匹配键（左连接保留且右表列为空）"
            )
            return NodeDiffResultPayload(
                node_id=node.id,
                node_type=node.type,
                supported=True,
                available_categories=available_join_lr,
                active_category=active,
                counts=counts,
                columns=_public_schema(eff_left),
                highlight_columns=l_keys_raw,
                page=page,
                page_size=page_size,
                total=total,
                rows=_rows_from_indexed(sliced, category=out_cat, reason=reason),
            )

        if how == "right":
            unmatched_idx = _anti_unmatched_indexed(
                right_indexed,
                eff_left,
                self_keys=right_keys,
                other_keys=left_keys,
            )
            available_join_r: list[NodeDiffCategory] = ["unmatched"]
            counts = {
                "left_input_rows": eff_left.height,
                "right_input_rows": eff_right.height,
                "output_rows": out_state.view.frame.height,
                "unmatched": unmatched_idx.height,
            }
            active = _select_category(category, available_join_r, counts)
            sliced, total = _paginate_frame(unmatched_idx, page=page, page_size=page_size)
            return NodeDiffResultPayload(
                node_id=node.id,
                node_type=node.type,
                supported=True,
                available_categories=available_join_r,
                active_category=active,
                counts=counts,
                columns=_public_schema(eff_right),
                highlight_columns=r_keys_raw,
                page=page,
                page_size=page_size,
                total=total,
                rows=_rows_from_indexed(sliced, category="unmatched", reason="右表行在左表无匹配键"),
            )

        # full outer join：分别统计左表未匹配行与右表未匹配行并按顺序确定性分页
        left_unmatched = _anti_unmatched_indexed(
            left_indexed,
            eff_right,
            self_keys=left_keys,
            other_keys=right_keys,
        )
        right_unmatched = _anti_unmatched_indexed(
            right_indexed,
            eff_left,
            self_keys=right_keys,
            other_keys=left_keys,
        )
        total = left_unmatched.height + right_unmatched.height
        available_join_full: list[NodeDiffCategory] = ["unmatched"]
        counts = {
            "left_input_rows": eff_left.height,
            "right_input_rows": eff_right.height,
            "output_rows": out_state.view.frame.height,
            "left_unmatched": left_unmatched.height,
            "right_unmatched": right_unmatched.height,
            "unmatched": total,
        }
        active = _select_category(category, available_join_full, counts)
        left_pub = _public_schema(eff_left)
        right_pub = _public_schema(eff_right)
        rk_to_lk = {rk: lk for lk, rk in pairs}
        right_rename: dict[str, str] = {}
        for col in right_pub:
            if col in rk_to_lk:
                if col != rk_to_lk[col]:
                    right_rename[col] = rk_to_lk[col]
            elif col in left_pub:
                right_rename[col] = f"right_{col}"
        right_projected = right_unmatched.rename(right_rename) if right_rename else right_unmatched
        merged_schema: dict[str, str] = dict(left_pub)
        for col, dt in right_pub.items():
            mapped = right_rename.get(col, col)
            if mapped not in merged_schema:
                merged_schema[mapped] = dt
        offset = (page - 1) * page_size
        rows = []
        if offset < left_unmatched.height:
            l_take = min(page_size, left_unmatched.height - offset)
            rows.extend(
                _rows_from_indexed(
                    left_unmatched.slice(offset, l_take),
                    category="unmatched",
                    reason="全连接左表未匹配行",
                )
            )
            rem = page_size - l_take
            if rem > 0 and right_projected.height > 0:
                rows.extend(
                    _rows_from_indexed(
                        right_projected.slice(0, rem),
                        category="unmatched",
                        reason="全连接右表未匹配行",
                    )
                )
        elif offset < total:
            r_off = offset - left_unmatched.height
            rows.extend(
                _rows_from_indexed(
                    right_projected.slice(r_off, page_size),
                    category="unmatched",
                    reason="全连接右表未匹配行",
                )
            )
        return NodeDiffResultPayload(
            node_id=node.id,
            node_type=node.type,
            supported=True,
            available_categories=available_join_full,
            active_category=active,
            counts=counts,
            columns=merged_schema,
            highlight_columns=l_keys_raw,
            page=page,
            page_size=page_size,
            total=total,
            rows=rows,
        )

    return NodeDiffResultPayload(
        node_id=node.id,
        node_type=node.type,
        supported=False,
        page=page,
        page_size=page_size,
    )


__all__ = [
    "SUPPORTED_NODE_DIFF_TYPES",
    "NodeDiffCategory",
    "NodeDiffCellChangePayload",
    "NodeDiffRequestedCategory",
    "NodeDiffResultPayload",
    "NodeDiffRowPayload",
    "compute_node_diff",
]
