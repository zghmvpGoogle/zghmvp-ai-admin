"""Q56 按需经办员工与部门匹配纯计算算子。仅使用 Polars 向量化表达式，禁止逐行循环。"""

from dataclasses import replace

import polars as pl

from app.engine.analytics.nodes import OrgMatchConfig, OrgMatchNode
from app.engine.analytics.plan import State
from app.engine.analytics.sandbox import ROW_DEPARTMENT


class OrgMatchError(ValueError):
    """经办/部门匹配确定性校验与运行时错误（仅携带固定错误码和字段名，不泄露列值）。"""

    def __init__(self, code: str, field: str | None = None, *, node_id: str | None = None) -> None:
        super().__init__(code)
        self.node_id = node_id
        self.code = code
        self.field = field


# 隔离进程只回传固定错误标识，由父进程映射字段名，绝不传出组织数据值。
ORG_MATCH_ERRORS: dict[bytes, str | None] = {
    b"org_match_key": "left_key",
    b"org_match_key_type": "left_key",
    b"org_match_column_conflict": "output_prefix",
    b"org_match_ambiguous_department": "left_key",
    b"org_match_duplicate_key": "left_key",
    b"join_cardinality": "left_key",
    b"join_columns": "output_prefix",
    b"person_filter_forbidden": "left_key",
    b"hidden_display_only": None,
}


def org_match_payload_columns(config: OrgMatchConfig) -> tuple[tuple[str, str], ...]:
    """返回查找表列名到输出列名的确定性映射（当前主部门与历史部门严格分列）。"""
    prefix = config.output_prefix
    if config.mode == "employee_no":
        cols: list[tuple[str, str]] = [
            ("employee_no", f"{prefix}_employee_no"),
            ("employee_name", f"{prefix}_employee_name"),
        ]
        if config.include_status:
            cols.append(("employee_status", f"{prefix}_employee_status"))
        if config.include_primary_department:
            cols.append(("current_primary_department", f"{prefix}_current_primary_department"))
        return tuple(cols)
    return (
        ("department_id", f"{prefix}_department_id"),
        ("department_name", f"{prefix}_department_name"),
        ("parent_department_name", f"{prefix}_parent_department_name"),
    )


def org_match_output_columns(config: OrgMatchConfig) -> tuple[str, ...]:
    """返回节点新增的全部输出列名（均作为文本维度列，绝不进入度量白名单）。"""
    names = [dst for _, dst in org_match_payload_columns(config)]
    if config.on_conflict == "mark_pending":
        names.append(f"{config.output_prefix}_match_status")
    return tuple(names)


def empty_org_lookup(config: OrgMatchConfig) -> pl.DataFrame:
    """构造零行强类型组织查找表，用于结构推导阶段（不读取真实组织行）。"""
    schema: dict[str, pl.DataType] = {"_match_key": pl.String()}
    for src, _ in org_match_payload_columns(config):
        schema[src] = pl.String()
    return pl.DataFrame(schema=schema)


def apply_org_match(
    node: OrgMatchNode,
    state: State,
    lookup: pl.DataFrame,
    *,
    schema_only: bool = False,
) -> State:
    """以业务表为左表执行精确左关联，保留左表原行，绝不展开倍增行数或覆盖已有列。"""
    v = state.view
    if v.person_key is not None or state.person_aggregate:
        raise OrgMatchError("person_filter_forbidden", "left_key", node_id=node.id)
    if state.hidden:
        raise OrgMatchError("hidden_display_only", node_id=node.id)

    config = node.config
    lk = config.left_key
    allowed_cols = set(v.dimensions) | v.measures
    if lk not in v.frame.columns or lk not in allowed_cols:
        raise OrgMatchError("org_match_key", "left_key", node_id=node.id)
    # 严禁将数值列隐式转为整型或字符串匹配，防止工号前导零（如 "001"）丢失。
    if v.frame.schema[lk] != pl.String:
        raise OrgMatchError("org_match_key_type", "left_key", node_id=node.id)

    payload = org_match_payload_columns(config)
    new_cols = org_match_output_columns(config)
    expected_lookup_cols = {"_match_key", *(src for src, _ in payload)}
    if not expected_lookup_cols <= set(lookup.columns) or any(
        lookup.schema[c] != pl.String for c in expected_lookup_cols
    ):
        raise OrgMatchError("org_match_key", "left_key", node_id=node.id)

    existing_cols = set(v.frame.columns)
    # 严禁覆盖左表原有业务列或历史经办部门列。
    if existing_cols.intersection(new_cols):
        raise OrgMatchError("org_match_column_conflict", "output_prefix", node_id=node.id)
    if any(len(c) > 63 for c in new_cols):
        raise OrgMatchError("join_columns", "output_prefix", node_id=node.id)
    public_count = len(v.dimensions) + len(v.measures)
    if public_count + len(new_cols) > 64:
        raise OrgMatchError("join_columns", "output_prefix", node_id=node.id)

    next_dims = (*v.dimensions, *new_cols)
    if schema_only:
        frame = v.frame.clear().with_columns([pl.lit(None, dtype=pl.String).alias(c) for c in new_cols])
        return replace(state, view=replace(v, frame=frame, dimensions=next_dims, restricted=True))

    left_frame = v.frame
    valid_lookup = lookup.lazy().filter(pl.col("_match_key").is_not_null() & (pl.col("_match_key") != ""))
    dup_keys = (
        valid_lookup.group_by("_match_key")
        .agg(pl.len().alias("_dup_count"))
        .filter(pl.col("_dup_count") > 1)
        .select("_match_key")
        .collect()
    )

    if dup_keys.height > 0 and config.on_conflict == "reject":
        if config.mode == "department" and config.department_match_by == "name":
            # 不同父部门下同名部门命中业务行时硬拦截，禁止静默选首条。
            has_conflict = (
                left_frame.lazy()
                .select(pl.col(lk).is_in(dup_keys["_match_key"].implode()).fill_null(False).any())
                .collect()
                .item()
            )
            if has_conflict:
                raise OrgMatchError("org_match_ambiguous_department", "left_key", node_id=node.id)
        else:
            raise OrgMatchError("org_match_duplicate_key", "left_key", node_id=node.id)

    unique_lookup = valid_lookup.join(dup_keys.lazy(), on="_match_key", how="anti").select(
        pl.col("_match_key").alias("_org_match_right_key"),
        pl.lit(True).alias("_org_match_hit"),
        *(pl.col(src).cast(pl.String).alias(dst) for src, dst in payload),
    )

    joined = left_frame.lazy().join(
        unique_lookup,
        left_on=lk,
        right_on="_org_match_right_key",
        how="left",
        validate="m:1",
        maintain_order="left",
    )

    if config.on_conflict == "mark_pending":
        status_col = f"{config.output_prefix}_match_status"
        is_conflict = (
            pl.col(lk).is_in(dup_keys["_match_key"].implode()).fill_null(False)
            if dup_keys.height > 0
            else pl.lit(False)
        )
        # 未授权行与不存在行均不在查找表中，统一落入 "unmatched" 且匹配列全空，绝不区分泄露。
        joined = joined.with_columns(
            pl.when(is_conflict)
            .then(pl.lit("pending_review", dtype=pl.String))
            .when(pl.col("_org_match_hit").fill_null(False))
            .then(pl.lit("matched", dtype=pl.String))
            .otherwise(pl.lit("unmatched", dtype=pl.String))
            .alias(status_col)
        )

    result = joined.drop("_org_match_hit").collect()
    if result.height != left_frame.height:
        raise OrgMatchError("join_cardinality", "left_key", node_id=node.id)
    if ROW_DEPARTMENT in left_frame.columns and ROW_DEPARTMENT not in result.columns:
        raise OrgMatchError("org_match_key", "left_key", node_id=node.id)
    return replace(state, view=replace(v, frame=result, dimensions=next_dims, restricted=True))
