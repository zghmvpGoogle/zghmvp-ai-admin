"""组合节点仅接收经过授权的视图。零行推导与实际执行使用同一算子。"""

from dataclasses import replace
from typing import Literal

import polars as pl

from app.engine.analytics.nodes import JoinNode, LookupNode, UnionNode
from app.engine.analytics.plan import State
from app.engine.analytics.sandbox import (
    COMBINED_BUSINESS_SCOPE,
    DEPARTMENT_KEY,
    DEPARTMENT_MATCH,
    DEPARTMENT_NAME,
    ROW_DEPARTMENT,
    Limits,
    View,
)


class CombinationError(ValueError):
    def __init__(self, code: str, field: str | None = None, *, node_id: str | None = None) -> None:
        super().__init__(code)
        self.node_id = node_id
        self.code = code
        self.field = field


def _restrict(view: View, common: frozenset[str]) -> View:
    key = ROW_DEPARTMENT
    if (
        view.person_key
        or view.department_identity != key
        or view.frame.schema.get(key) != pl.String
        or view.frame[key].null_count()
    ):
        raise CombinationError("missing_department")
    frame = view.frame.lazy().filter(pl.col(key).is_in(list(common))).collect()
    return replace(view, frame=frame, authorized_departments=common)


def check_cardinality(left: View, result: pl.DataFrame, preserve: bool) -> None:
    if result.height > left.frame.height or (preserve and result.height != left.frame.height):
        raise CombinationError("join_cardinality")


def check_lookup_key(key: str) -> None:
    if key != DEPARTMENT_NAME:
        raise CombinationError("lookup_key", "left_key")


def _names(left: View, right: View, rk: str) -> dict[str, str]:
    # 查维列即便是数值，也只能作为固定部门分区的标签，不能进入度量白名单。
    extras = [k for k in right.frame.columns if k != rk and (k in right.dimensions or k in right.measures)]
    names = {k: f"right_{k}" if k in left.frame.columns else k for k in extras}
    if (
        len(set(names.values())) != len(names)
        or set(names.values()).intersection(left.frame.columns)
        or any(len(k) > 63 for k in names.values())
        or len(left.dimensions) + len(left.measures) + len(names) > 64
    ):
        raise CombinationError("join_columns")
    return names


def lookup_table(node: LookupNode, left: View, right: View) -> pl.DataFrame:
    """查维只准备右表。左表授权范围可能来自实际人员行，不参与右表校验、裁剪或诊断。"""
    check_lookup_key(node.config.left_key)
    if not left.person_key or left.lookup is not None or right.person_key:
        raise CombinationError("invalid_lookup")
    if (
        left.scope_kind != "department_domain"
        or right.scope_kind != "department_domain"
        or left.authorized_departments is None
        or right.authorized_departments is None
        or left.department_identity != DEPARTMENT_KEY
        or left.department_domain is None
        or left.department_domain != right.department_domain
    ):
        raise CombinationError("missing_department")
    right = _restrict(right, right.authorized_departments)
    rk = node.config.right_key
    if rk not in right.dimensions and rk not in right.measures:
        raise CombinationError("join_key", "right_key")
    if right.frame.schema[rk] != pl.String:
        raise CombinationError("join_type", "right_key")
    _unique(right, rk)
    names = _names(left, right, rk)
    return right.frame.select(
        pl.col(ROW_DEPARTMENT).alias(DEPARTMENT_KEY),
        pl.col(rk).alias(DEPARTMENT_MATCH),
        *(pl.col(k).alias(v) for k, v in names.items()),
    )


def _unique(right: View, key: str) -> None:
    if right.frame[key].null_count() or right.frame.select(ROW_DEPARTMENT, key).is_duplicated().any():
        raise CombinationError("duplicate_right_key", "right_key")


def _unique_business(right: View, key: str) -> None:
    if right.frame[key].null_count() or right.frame[key].is_duplicated().any():
        raise CombinationError("duplicate_right_key", "right_key")


def _estimate_join_rows(
    left_frame: pl.DataFrame,
    right_frame: pl.DataFrame,
    left_keys: list[str],
    right_keys: list[str],
    how: Literal["inner", "left", "right", "full"],
) -> int:
    """关联前基于纯 Polars 分组键频次乘积精确预估输出行数，防止多对多笛卡尔积爆炸。"""
    norm_keys = [f"__jk_{idx}__" for idx in range(len(left_keys))]
    l_valid = pl.all_horizontal(pl.col(k).is_not_null() for k in left_keys)
    r_valid = pl.all_horizontal(pl.col(k).is_not_null() for k in right_keys)

    l_nulls = int(left_frame.lazy().filter(~l_valid).select(pl.len()).collect().item())
    r_nulls = int(right_frame.lazy().filter(~r_valid).select(pl.len()).collect().item())

    l_counts = (
        left_frame.lazy()
        .filter(l_valid)
        .select(*(pl.col(src).alias(dst) for src, dst in zip(left_keys, norm_keys, strict=True)))
        .group_by(norm_keys)
        .agg(pl.len().cast(pl.Float64).alias("__lc__"))
    )
    r_counts = (
        right_frame.lazy()
        .filter(r_valid)
        .select(*(pl.col(src).alias(dst) for src, dst in zip(right_keys, norm_keys, strict=True)))
        .group_by(norm_keys)
        .agg(pl.len().cast(pl.Float64).alias("__rc__"))
    )

    lc = pl.col("__lc__").fill_null(0.0)
    rc = pl.col("__rc__").fill_null(0.0)
    matched, unmatched_left, unmatched_right = (
        l_counts.join(r_counts, on=norm_keys, how="full", coalesce=True)
        .select(
            (lc * rc).sum().fill_null(0.0).alias("matched"),
            pl.when(rc == 0.0).then(lc).otherwise(0.0).sum().fill_null(0.0).alias("unmatched_left"),
            pl.when(lc == 0.0).then(rc).otherwise(0.0).sum().fill_null(0.0).alias("unmatched_right"),
        )
        .collect()
        .row(0)
    )
    if how == "inner":
        return int(matched)
    if how == "left":
        return int(matched + unmatched_left) + l_nulls
    if how == "right":
        return int(matched + unmatched_right) + r_nulls
    return int(matched + unmatched_left + unmatched_right) + l_nulls + r_nulls


def _join(node: JoinNode, left: View, right: View, limits: Limits) -> View:
    lk, rk = node.config.left_key, node.config.right_key
    if lk not in left.dimensions and lk not in left.measures:
        raise CombinationError("join_key", "left_key")
    if left.frame.schema[lk] != right.frame.schema[rk]:
        raise CombinationError("join_type", "right_key")
    names = _names(left, right, rk)
    how = node.config.how
    many_to_many = node.config.allow_many_to_many
    effective_m2m_limit = min(limits.max_rows, node.config.max_output_rows or limits.max_rows)
    if many_to_many:
        estimated = _estimate_join_rows(left.frame, right.frame, [ROW_DEPARTMENT, lk], [ROW_DEPARTMENT, rk], how)
        if estimated > effective_m2m_limit:
            raise CombinationError("join_cardinality")
    # 先在独立投影中命名，防止 Polars 的自动后缀覆盖同名左列。
    projected = right.frame.lazy().select(
        ROW_DEPARTMENT,
        pl.col(rk).alias("_right_key"),
        *(pl.col(k).alias(v) for k, v in names.items()),
    )
    maintain_order: Literal["left", "right", "left_right"] = (
        "left" if how in ("inner", "left") else "right" if how == "right" else "left_right"
    )
    validate: Literal["m:1", "m:m"] = "m:1" if (not many_to_many and how in ("inner", "left")) else "m:m"
    lf = left.frame.lazy().join(
        projected,
        left_on=[ROW_DEPARTMENT, lk],
        right_on=[ROW_DEPARTMENT, "_right_key"],
        how=how,
        validate=validate,
        coalesce=True,
        maintain_order=maintain_order,
    )
    if how == "right":
        lf = lf.rename({"_right_key": lk})
    frame = lf.select([*left.frame.columns, *names.values()]).collect()
    if many_to_many:
        if frame.height > effective_m2m_limit:
            raise CombinationError("join_cardinality")
    elif how in ("inner", "left"):
        check_cardinality(left, frame, how == "left")
        if node.config.max_output_rows is not None and frame.height > node.config.max_output_rows:
            raise CombinationError("join_cardinality")
    else:
        row_cap = min(limits.source_max_rows, node.config.max_output_rows or limits.source_max_rows)
        if frame.height > row_cap:
            raise CombinationError("join_cardinality")
    dimensions = left.dimensions + tuple(names[k] for k in right.dimensions if k in names)
    measures = left.measures.union(names[k] for k in right.measures if k in names)
    return replace(left, frame=frame, dimensions=dimensions, measures=measures)


def _join_business(node: JoinNode, left: View, right: View, limits: Limits) -> View:
    """跨来源非涉人业务表关联：各来源已独立裁剪行列，默认严检右表键唯一性，多对多前先预估行数防爆。"""
    lk, rk = node.config.left_key, node.config.right_key
    if lk not in left.dimensions and lk not in left.measures:
        raise CombinationError("join_key", "left_key")
    if rk not in right.dimensions and rk not in right.measures:
        raise CombinationError("join_key", "right_key")
    if left.frame.schema[lk] != right.frame.schema[rk]:
        raise CombinationError("join_type", "right_key")
    how = node.config.how
    many_to_many = node.config.allow_many_to_many
    effective_m2m_limit = min(limits.max_rows, node.config.max_output_rows or limits.max_rows)
    if many_to_many:
        estimated = _estimate_join_rows(left.frame, right.frame, [lk], [rk], how)
        if estimated > effective_m2m_limit:
            raise CombinationError("join_cardinality")
    else:
        _unique_business(right, rk)
    names = _names(left, right, rk)
    projected = right.frame.lazy().select(
        pl.col(rk).alias("_right_key"),
        *(pl.col(k).alias(v) for k, v in names.items()),
    )
    maintain_order: Literal["left", "right", "left_right"] = (
        "left" if how in ("inner", "left") else "right" if how == "right" else "left_right"
    )
    validate: Literal["m:1", "m:m"] = "m:1" if (not many_to_many and how in ("inner", "left")) else "m:m"
    left_public = [c for c in left.frame.columns if c != ROW_DEPARTMENT]
    lf = (
        left.frame.lazy()
        .drop(ROW_DEPARTMENT)
        .join(
            projected,
            left_on=[lk],
            right_on=["_right_key"],
            how=how,
            validate=validate,
            coalesce=True,
            maintain_order=maintain_order,
        )
    )
    if how == "right":
        lf = lf.rename({"_right_key": lk})
    frame = (
        lf.with_columns(pl.lit(COMBINED_BUSINESS_SCOPE, dtype=pl.String).alias(ROW_DEPARTMENT))
        .select([*left_public, *names.values(), ROW_DEPARTMENT])
        .collect()
    )
    if many_to_many:
        if frame.height > effective_m2m_limit:
            raise CombinationError("join_cardinality")
    elif how in ("inner", "left"):
        check_cardinality(left, frame, how == "left")
        if node.config.max_output_rows is not None and frame.height > node.config.max_output_rows:
            raise CombinationError("join_cardinality")
    else:
        row_cap = min(limits.source_max_rows, node.config.max_output_rows or limits.source_max_rows)
        if frame.height > row_cap:
            raise CombinationError("join_cardinality")
    dimensions = left.dimensions + tuple(names[k] for k in right.dimensions if k in names)
    measures = left.measures.union(names[k] for k in right.measures if k in names)
    return replace(left, frame=frame, dimensions=dimensions, measures=measures)


def combine(node: JoinNode | LookupNode | UnionNode, inputs: list[State], limits: Limits) -> State:
    if isinstance(node, LookupNode):
        left, right = inputs
        table = lookup_table(node, left.view, right.view)
        # 不在人员行上匹配，连空值分布也不进入保护判断。人员键、行数和部门分区原样保留。
        return State(
            replace(
                left.view,
                lookup=table,
                lookup_source=left.view,
                dimensions=(*left.view.dimensions, *table.columns[2:]),
                combine_allowed=False,
                cross_source_combine=False,
                code_allowed=left.view.code_allowed and right.view.code_allowed,
                restricted=left.view.restricted or right.view.restricted,
            )
        )
    if any(s.view.person_key or s.person_aggregate for s in inputs):
        raise CombinationError("person_combination")

    raw_views = [s.view for s in inputs]
    all_dept = all(v.scope_kind == "department_domain" for v in raw_views)
    all_excel = all(v.scope_kind == "local_excel" for v in raw_views)
    combine_allowed = all(v.combine_allowed for v in raw_views)
    cross_source_combine = all(v.cross_source_combine for v in raw_views)
    code_allowed = all(v.code_allowed for v in raw_views)
    restricted = any(v.restricted for v in raw_views)

    if isinstance(node, JoinNode) and node.config.allow_many_to_many and not combine_allowed:
        raise CombinationError("combine_forbidden")

    if all_dept or all_excel:
        scopes = [v.authorized_departments for v in raw_views if v.authorized_departments is not None]
        if (
            not scopes
            or len(scopes) != len(raw_views)
            or any(v.department_domain != raw_views[0].department_domain for v in raw_views)
        ):
            raise CombinationError("missing_department")
        common = frozenset.intersection(*scopes)
        if isinstance(node, JoinNode):
            # 默认在已授权的整份右表上验证唯一性；显式多对多时由 _join 关联前频次预估防爆。
            right = raw_views[1]
            key = node.config.right_key
            if ROW_DEPARTMENT not in right.frame.columns:
                raise CombinationError("missing_department")
            if key not in right.dimensions and key not in right.measures:
                raise CombinationError("join_key", "right_key")
            if not node.config.allow_many_to_many:
                _unique(right, key)
        views = [_restrict(v, common) for v in raw_views]
        left = views[0]
        if isinstance(node, UnionNode):
            if sum(v.frame.height for v in views) > limits.source_max_rows:
                raise CombinationError("union_limit")
            columns = [k for k in left.frame.columns if k != ROW_DEPARTMENT]
            try:
                frame = pl.concat(
                    [v.frame.lazy().select(*columns, ROW_DEPARTMENT) for v in views], how="vertical"
                ).collect()
            except pl.exceptions.SchemaError, pl.exceptions.InvalidOperationError, pl.exceptions.ShapeError:
                raise CombinationError("union_schema") from None
            return State(
                replace(
                    left,
                    frame=frame,
                    combine_allowed=combine_allowed,
                    cross_source_combine=cross_source_combine,
                    code_allowed=code_allowed,
                    restricted=restricted,
                )
            )
        joined = _join(node, left, views[1], limits)
        return State(
            replace(
                joined,
                combine_allowed=combine_allowed,
                cross_source_combine=cross_source_combine,
                code_allowed=code_allowed,
                restricted=restricted,
            )
        )

    # 业务范围 / 跨来源非涉人组合：未显式获准跨源组合的部门域表与跨租户来源一律拒绝。
    if any(
        v.department_identity != ROW_DEPARTMENT
        or ROW_DEPARTMENT not in v.frame.columns
        or v.authorized_departments is None
        or (v.scope_kind == "department_domain" and not v.cross_source_combine)
        for v in raw_views
    ):
        raise CombinationError("missing_department")
    tenant_domains = {v.department_domain for v in raw_views if v.scope_kind != "local_excel"}
    if None in tenant_domains or len(tenant_domains) > 1:
        raise CombinationError("missing_department")
    target_domain = next(iter(tenant_domains), raw_views[0].department_domain)
    target_scope = frozenset({COMBINED_BUSINESS_SCOPE})
    left = raw_views[0]

    if isinstance(node, UnionNode):
        if sum(v.frame.height for v in raw_views) > limits.source_max_rows:
            raise CombinationError("union_limit")
        columns = [k for k in left.frame.columns if k != ROW_DEPARTMENT]
        try:
            frame = pl.concat(
                [
                    v.frame.lazy().select(
                        *columns, pl.lit(COMBINED_BUSINESS_SCOPE, dtype=pl.String).alias(ROW_DEPARTMENT)
                    )
                    for v in raw_views
                ],
                how="vertical",
            ).collect()
        except pl.exceptions.SchemaError, pl.exceptions.InvalidOperationError, pl.exceptions.ShapeError:
            raise CombinationError("union_schema") from None
        return State(
            replace(
                left,
                frame=frame,
                department_domain=target_domain,
                department_identity=ROW_DEPARTMENT,
                authorized_departments=target_scope,
                scope_kind="business_scope",
                combine_allowed=combine_allowed,
                cross_source_combine=cross_source_combine,
                code_allowed=code_allowed,
                restricted=restricted,
            )
        )

    joined = _join_business(node, left, raw_views[1], limits)
    return State(
        replace(
            joined,
            department_domain=target_domain,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=target_scope,
            scope_kind="business_scope",
            combine_allowed=combine_allowed,
            cross_source_combine=cross_source_combine,
            code_allowed=code_allowed,
            restricted=restricted,
        )
    )
