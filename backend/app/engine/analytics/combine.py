"""组合节点仅接收经过授权的视图。零行推导与实际执行使用同一算子。"""

from dataclasses import replace

import polars as pl

from app.engine.analytics.nodes import JoinNode, LookupNode, UnionNode
from app.engine.analytics.plan import State
from app.engine.analytics.sandbox import DEPARTMENT_KEY, DEPARTMENT_MATCH, DEPARTMENT_NAME, ROW_DEPARTMENT, Limits, View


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
        left.authorized_departments is None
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


def _join(node: JoinNode, left: View, right: View) -> View:
    lk, rk = node.config.left_key, node.config.right_key
    if lk not in left.dimensions and lk not in left.measures:
        raise CombinationError("join_key", "left_key")
    if left.frame.schema[lk] != right.frame.schema[rk]:
        raise CombinationError("join_type", "right_key")
    names = _names(left, right, rk)
    how = node.config.how
    # 先在独立投影中命名，防止 Polars 的自动后缀覆盖同名左列。
    projected = right.frame.lazy().select(
        ROW_DEPARTMENT,
        pl.col(rk).alias("_right_key"),
        *(pl.col(k).alias(v) for k, v in names.items()),
    )
    frame = (
        left.frame.lazy()
        .join(
            projected,
            left_on=[ROW_DEPARTMENT, lk],
            right_on=[ROW_DEPARTMENT, "_right_key"],
            how=how,
            validate="m:1",
            coalesce=True,
            maintain_order="left",
        )
        .collect()
    )
    check_cardinality(left, frame, how == "left")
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
                left.view, lookup=table, lookup_source=left.view, dimensions=(*left.view.dimensions, *table.columns[2:])
            )
        )
    if any(s.view.person_key or s.person_aggregate for s in inputs):
        raise CombinationError("person_combination")
    scopes = [s.view.authorized_departments for s in inputs if s.view.authorized_departments is not None]
    if not scopes or len(scopes) != len(inputs):
        raise CombinationError("missing_department")
    common = frozenset.intersection(*scopes)
    if isinstance(node, JoinNode):
        # 在已授权的整份右表上验证唯一性。
        right = inputs[1].view
        key = node.config.right_key
        if ROW_DEPARTMENT not in right.frame.columns:
            raise CombinationError("missing_department")
        if key not in right.dimensions and key not in right.measures:
            raise CombinationError("join_key", "right_key")
        _unique(right, key)
    views = [_restrict(s.view, common) for s in inputs]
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
        return State(replace(left, frame=frame))
    return State(_join(node, left, views[1]))
