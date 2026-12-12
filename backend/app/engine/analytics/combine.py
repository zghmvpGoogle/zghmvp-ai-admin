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
    key = DEPARTMENT_KEY if view.person_key else ROW_DEPARTMENT
    if view.department_identity != key or view.frame.schema.get(key) != pl.String or view.frame[key].null_count():
        raise CombinationError("missing_department")
    frame = view.frame.lazy().filter(pl.col(key).is_in(list(common))).collect()
    if view.person_key and frame.height != view.frame.height:
        # 右表授权范围不足时不能裁掉人员或改变保护分区。
        raise CombinationError("lookup_population")
    return replace(view, frame=frame, authorized_departments=common)


def check_cardinality(left: View, result: pl.DataFrame, preserve: bool) -> None:
    if result.height > left.frame.height or (preserve and result.height != left.frame.height):
        raise CombinationError("join_cardinality")
    if left.person_key:
        keys = [left.person_key, DEPARTMENT_KEY, *left.dimensions]
        if not left.frame.select(keys).equals(result.select(keys)):
            raise CombinationError("lookup_population")


def _join(node: JoinNode | LookupNode, left: View, right: View) -> View:
    lookup = isinstance(node, LookupNode)
    lk, rk = node.config.left_key, node.config.right_key
    for view, key, field in [(left, lk, "left_key"), (right, rk, "right_key")]:
        if key not in view.dimensions and key not in view.measures:
            raise CombinationError("join_key", field)
    if lookup and lk == DEPARTMENT_NAME:
        lk = DEPARTMENT_MATCH
    if left.frame.schema[lk] != right.frame.schema[rk]:
        raise CombinationError("join_type", "right_key")
    # 右侧匹配键不重复输出。查维只附加获批度量，不能改变分组白名单。
    extras = [k for k in right.frame.columns if k not in {ROW_DEPARTMENT, rk} and (not lookup or k in right.measures)]
    names = {k: f"right_{k}" if k in left.frame.columns else k for k in extras}
    if (
        len(set(names.values())) != len(names)
        or set(names.values()).intersection(left.frame.columns)
        or any(len(k) > 63 for k in names.values())
        or len(left.dimensions) + len(left.measures) + len(names) > 64
    ):
        raise CombinationError("join_columns")
    how = node.config.how if isinstance(node, JoinNode) else "left"
    # 先在独立投影中命名，防止 Polars 的自动后缀覆盖同名左列。
    projected = right.frame.lazy().select(
        ROW_DEPARTMENT, pl.col(rk).alias("_right_key"), *(pl.col(k).alias(v) for k, v in names.items())
    )
    frame = (
        left.frame.lazy()
        .join(
            projected,
            left_on=[DEPARTMENT_KEY if lookup else ROW_DEPARTMENT, lk],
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
    scopes = [s.view.authorized_departments for s in inputs if s.view.authorized_departments is not None]
    if not scopes or len(scopes) != len(inputs):
        raise CombinationError("missing_department")
    common = frozenset.intersection(*scopes)
    if isinstance(node, JoinNode | LookupNode):
        # 人群中某部门是否有人，不能影响维表重复键的诊断。先在已授权的整份右表上验证唯一性。
        right = inputs[1].view
        key = node.config.right_key
        if ROW_DEPARTMENT not in right.frame.columns:
            raise CombinationError("missing_department")
        if key not in right.dimensions and key not in right.measures:
            raise CombinationError("join_key", "right_key")
        if right.frame[key].null_count() or right.frame.select(ROW_DEPARTMENT, key).is_duplicated().any():
            raise CombinationError("duplicate_right_key", "right_key")
    views = [_restrict(s.view, common) for s in inputs]
    left = views[0]
    if isinstance(node, UnionNode):
        if sum(v.frame.height for v in views) > limits.source_max_rows:
            raise CombinationError("union_limit")
        columns = [k for k in left.frame.columns if k != ROW_DEPARTMENT]
        frame = pl.concat([v.frame.lazy().select(*columns, ROW_DEPARTMENT) for v in views], how="vertical").collect()
        return State(replace(left, frame=frame))
    return State(_join(node, left, views[1]))
