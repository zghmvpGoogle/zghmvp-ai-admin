"""组合节点仅接收经过授权的视图。零行推导与实际执行使用同一算子。

支持：
- 单键与多字段复合键精确等值关联（inner / left / right / full，含多对多防爆预估）；
- 文本相似度模糊关联（DuckDB 向量化 Jaro-Winkler / 归一化编辑距离，输出置信度列与候选用量防爆）；
- 时间区间 / 有序近邻（As-Of）关联（Polars join_asof，支持分组键、方向与容差）；
- 依 Q32 严禁任何地理空间/坐标/距离/围栏关联。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import timedelta
from typing import Literal

import duckdb
import polars as pl

from app.engine.analytics.arrow import ArrowStreamAdapter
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

_MAX_FUZZY_CANDIDATE_PAIRS = 2_000_000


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


def _names(
    left: View,
    right: View,
    excluded_right_keys: str | Sequence[str],
    *,
    extra_reserved: Sequence[str] = (),
) -> dict[str, str]:
    # 查维列即便是数值，也只能作为固定部门分区的标签，不能进入度量白名单。
    excluded = {excluded_right_keys} if isinstance(excluded_right_keys, str) else set(excluded_right_keys)
    reserved = set(extra_reserved)
    extras = [k for k in right.frame.columns if k not in excluded and (k in right.dimensions or k in right.measures)]
    names = {k: f"right_{k}" if k in left.frame.columns else k for k in extras}
    if (
        len(set(names.values())) != len(names)
        or set(names.values()).intersection(left.frame.columns)
        or set(names.values()).intersection(reserved)
        or any(len(k) > 63 for k in names.values())
        or len(left.dimensions) + len(left.measures) + len(names) + len(reserved) > 64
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
    _unique_keys(right, [rk], include_department=True)
    names = _names(left, right, rk)
    return right.frame.select(
        pl.col(ROW_DEPARTMENT).alias(DEPARTMENT_KEY),
        pl.col(rk).alias(DEPARTMENT_MATCH),
        *(pl.col(k).alias(v) for k, v in names.items()),
    )


def _fresh_col(used: set[str], base: str) -> str:
    candidate = base
    idx = 0
    while candidate in used:
        candidate = f"{base}_{idx}"
        idx += 1
    used.add(candidate)
    return candidate


def _unique_keys(right: View, keys: Sequence[str], *, include_department: bool) -> None:
    if any(right.frame[k].null_count() for k in keys):
        raise CombinationError("duplicate_right_key", "right_key")
    subset = [ROW_DEPARTMENT, *keys] if include_department else list(keys)
    if right.frame.select(subset).is_duplicated().any():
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


def _validate_join_key_pairs(
    node: JoinNode,
    left: View,
    right: View,
) -> tuple[list[str], list[str]]:
    pairs = node.config.resolved_key_pairs()
    left_keys: list[str] = []
    right_keys: list[str] = []
    left_public = set(left.dimensions) | left.measures
    right_public = set(right.dimensions) | right.measures
    for lk, rk in pairs:
        if lk not in left_public:
            raise CombinationError("join_key", "left_key")
        if rk not in right_public:
            raise CombinationError("join_key", "right_key")
        if left.frame.schema[lk] != right.frame.schema[rk]:
            raise CombinationError("join_type", "right_key")
        left_keys.append(lk)
        right_keys.append(rk)
    return left_keys, right_keys


def _join_exact(
    node: JoinNode,
    left: View,
    right: View,
    limits: Limits,
    *,
    use_dept_key: bool,
) -> tuple[View, tuple[str, ...]]:
    l_keys, r_keys = _validate_join_key_pairs(node, left, right)
    how = node.config.how
    many_to_many = node.config.allow_many_to_many
    effective_m2m_limit = min(limits.max_rows, node.config.max_output_rows or limits.max_rows)
    eff_l_keys = [ROW_DEPARTMENT, *l_keys] if use_dept_key else l_keys
    eff_r_keys = [ROW_DEPARTMENT, *r_keys] if use_dept_key else r_keys

    if many_to_many:
        estimated = _estimate_join_rows(left.frame, right.frame, eff_l_keys, eff_r_keys, how)
        if estimated > effective_m2m_limit:
            raise CombinationError("join_cardinality")
    elif not use_dept_key:
        _unique_keys(right, r_keys, include_department=False)

    names = _names(left, right, r_keys)
    used_cols = set(left.frame.columns) | set(right.frame.columns) | set(names.values())
    r_aliases = [_fresh_col(used_cols, f"__rk_{idx}__") for idx in range(len(r_keys))]
    proj_exprs = [pl.col(rk).alias(alias) for rk, alias in zip(r_keys, r_aliases, strict=True)]
    if use_dept_key:
        projected = right.frame.lazy().select(
            ROW_DEPARTMENT,
            *proj_exprs,
            *(pl.col(k).alias(v) for k, v in names.items()),
        )
        left_lf = left.frame.lazy()
        join_left_on = [ROW_DEPARTMENT, *l_keys]
        join_right_on = [ROW_DEPARTMENT, *r_aliases]
    else:
        projected = right.frame.lazy().select(
            *proj_exprs,
            *(pl.col(k).alias(v) for k, v in names.items()),
        )
        left_lf = left.frame.lazy().drop(ROW_DEPARTMENT)
        join_left_on = l_keys
        join_right_on = r_aliases

    maintain_order: Literal["left", "right", "left_right"] = (
        "left" if how in ("inner", "left") else "right" if how == "right" else "left_right"
    )
    validate: Literal["m:1", "m:m"] = "m:1" if (not many_to_many and how in ("inner", "left")) else "m:m"
    lf = left_lf.join(
        projected,
        left_on=join_left_on,
        right_on=join_right_on,
        how=how,
        validate=validate,
        coalesce=True,
        maintain_order=maintain_order,
    )
    if how == "right":
        lf = lf.rename(dict(zip(r_aliases, l_keys, strict=True)))

    if use_dept_key:
        frame = lf.select([*left.frame.columns, *names.values()]).collect()
    else:
        left_public = [c for c in left.frame.columns if c != ROW_DEPARTMENT]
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
    return replace(left, frame=frame, dimensions=dimensions, measures=measures), ()


def _join_fuzzy(
    node: JoinNode,
    left: View,
    right: View,
    limits: Limits,
    *,
    use_dept_key: bool,
) -> tuple[View, tuple[str, ...]]:
    """纯 DuckDB C++ 向量化文本模糊关联（零 Python 行循环、零落盘、输出匹配置信度列）。"""
    cfg = node.config
    l_keys, r_keys = _validate_join_key_pairs(node, left, right)
    lk, rk = l_keys[0], r_keys[0]
    block_l, block_r = l_keys[1:], r_keys[1:]
    if left.frame.schema[lk] != pl.String or right.frame.schema[rk] != pl.String:
        raise CombinationError("join_type", "right_key")

    conf_col = cfg.confidence_column
    if conf_col in left.frame.columns or conf_col in {ROW_DEPARTMENT, "suppressed"}:
        raise CombinationError("join_columns", "confidence_column")

    # 精确分块键被合并，主模糊右键保留供人工核查对应匹配词
    names = _names(left, right, block_r, extra_reserved=(conf_col,))
    eff_block_l = [ROW_DEPARTMENT, *block_l] if use_dept_key else block_l
    eff_block_r = [ROW_DEPARTMENT, *block_r] if use_dept_key else block_r

    if not cfg.allow_many_to_many and not use_dept_key:
        _unique_keys(right, [*block_r, rk], include_department=False)

    left_public = [c for c in left.frame.columns if c != ROW_DEPARTMENT]
    effective_limit = min(
        limits.max_rows if cfg.allow_many_to_many else limits.source_max_rows,
        cfg.max_output_rows or (limits.max_rows if cfg.allow_many_to_many else limits.source_max_rows),
    )

    if left.frame.is_empty() or right.frame.is_empty():
        empty_right_cols = [pl.lit(None, dtype=right.frame.schema[k]).alias(v) for k, v in names.items()]
        empty_conf = pl.lit(None, dtype=pl.Float64).alias(conf_col)
        base = left.frame.clear() if cfg.how == "inner" or left.frame.is_empty() else left.frame
        if use_dept_key:
            frame = base.with_columns(*empty_right_cols, empty_conf).select(
                [*left.frame.columns, *names.values(), conf_col]
            )
        else:
            frame = (
                base.drop(ROW_DEPARTMENT)
                .with_columns(
                    *empty_right_cols,
                    empty_conf,
                    pl.lit(COMBINED_BUSINESS_SCOPE, dtype=pl.String).alias(ROW_DEPARTMENT),
                )
                .select([*left_public, *names.values(), conf_col, ROW_DEPARTMENT])
            )
        if frame.height > effective_limit or (cfg.max_output_rows is not None and frame.height > cfg.max_output_rows):
            raise CombinationError("join_cardinality")
        dimensions = left.dimensions + tuple(names[k] for k in right.dimensions if k in names)
        measures = left.measures.union(names[k] for k in right.measures if k in names) | {conf_col}
        return replace(left, frame=frame, dimensions=dimensions, measures=measures), ()

    used_cols = set(left.frame.columns) | set(right.frame.columns) | set(names.values()) | {conf_col}
    block_aliases = [_fresh_col(used_cols, f"__blk_{idx}__") for idx in range(len(eff_block_l))]
    l_val_col = _fresh_col(used_cols, "__l_val__")
    r_val_col = _fresh_col(used_cols, "__r_val__")
    ord_col = _fresh_col(used_cols, "__left_ord__")
    l_valid = pl.all_horizontal(pl.col(c).is_not_null() for c in [*eff_block_l, lk])
    r_valid = pl.all_horizontal(pl.col(c).is_not_null() for c in [*eff_block_r, rk])

    left_distinct = (
        left.frame.lazy()
        .filter(l_valid)
        .select(
            *(pl.col(src).alias(dst) for src, dst in zip(eff_block_l, block_aliases, strict=True)),
            pl.col(lk).alias(l_val_col),
        )
        .unique()
        .collect()
    )
    right_distinct = (
        right.frame.lazy()
        .filter(r_valid)
        .select(
            *(pl.col(src).alias(dst) for src, dst in zip(eff_block_r, block_aliases, strict=True)),
            pl.col(rk).alias(r_val_col),
        )
        .unique()
        .collect()
    )

    # 跨表相似度比较前按分块精确估算候选比较对数量，防止 O(N×M) 爆炸
    if block_aliases:
        l_blk_cnt = left_distinct.group_by(block_aliases).agg(pl.len().cast(pl.Float64).alias("__lc__"))
        r_blk_cnt = right_distinct.group_by(block_aliases).agg(pl.len().cast(pl.Float64).alias("__rc__"))
        total_pairs = int(
            l_blk_cnt.join(r_blk_cnt, on=block_aliases, how="inner")
            .select((pl.col("__lc__") * pl.col("__rc__")).sum().fill_null(0.0))
            .item()
        )
    else:
        total_pairs = left_distinct.height * right_distinct.height
    if total_pairs > _MAX_FUZZY_CANDIDATE_PAIRS:
        raise CombinationError("join_cardinality")

    if total_pairs == 0:
        mapping = pl.DataFrame(
            schema={
                **{a: left_distinct.schema[a] for a in block_aliases},
                l_val_col: pl.String,
                r_val_col: pl.String,
                conf_col: pl.Float64,
            }
        )
    else:
        if cfg.fuzzy_algorithm == "jaro_winkler":
            sim_sql = f'jaro_winkler_similarity(l."{l_val_col}", r."{r_val_col}")'
        else:
            sim_sql = (
                f'CASE WHEN length(l."{l_val_col}") = 0 AND length(r."{r_val_col}") = 0 THEN 1.0 '
                f'ELSE 1.0 - CAST(levenshtein(l."{l_val_col}", r."{r_val_col}") AS DOUBLE) '
                f'/ GREATEST(length(l."{l_val_col}"), length(r."{r_val_col}"), 1) END'
            )
        blk_select = "".join(f'l."{a}", ' for a in block_aliases)
        blk_part = "".join(f'"{a}", ' for a in block_aliases)
        join_cond = " AND ".join(f'l."{a}" = r."{a}"' for a in block_aliases) if block_aliases else "TRUE"
        threshold_lit = repr(float(cfg.fuzzy_threshold))
        top_k_lit = int(cfg.fuzzy_max_candidates_per_row)
        blk_out = ", ".join(f'"{a}"' for a in block_aliases)
        blk_prefix = f"{blk_out}, " if blk_out else ""
        sql = (
            f"WITH scored AS ("
            f'  SELECT {blk_select} l."{l_val_col}", r."{r_val_col}", CAST({sim_sql} AS DOUBLE) AS __sim__ '
            f"  FROM __fuzzy_left l "
            f"  INNER JOIN __fuzzy_right r ON {join_cond} "
            f"  WHERE CAST({sim_sql} AS DOUBLE) >= {threshold_lit} "
            f"), ranked AS ("
            f"  SELECT *, ROW_NUMBER() OVER ("
            f'    PARTITION BY {blk_part} "{l_val_col}" ORDER BY __sim__ DESC, "{r_val_col}" ASC'
            f"  ) AS __rn__ "
            f"  FROM scored"
            f") "
            f'SELECT {blk_prefix}"{l_val_col}", "{r_val_col}", __sim__ AS "{conf_col}" '
            f"FROM ranked WHERE __rn__ <= {top_k_lit}"
        )
        with duckdb.connect(
            ":memory:",
            config={
                "threads": max(1, min(limits.threads, 2)),
                "async_threads": 1,
                "enable_external_access": False,
                "max_temp_directory_size": "0B",
            },
        ) as con:
            con.register("__fuzzy_left", ArrowStreamAdapter(left_distinct))
            con.register("__fuzzy_right", ArrowStreamAdapter(right_distinct))
            mapping = pl.DataFrame(con.sql(sql))

    # 将唯一键对映射回左表与右表（若开启多对多则精确计算命中行 + 未命中左行 + 空键左行总和防爆）
    left_indexed = left.frame.with_row_index(ord_col)
    left_join_cols = [*eff_block_l, lk]
    map_left_cols = [*block_aliases, l_val_col]
    map_right_cols = [*block_aliases, r_val_col]

    right_proj = right.frame.lazy().select(
        *(pl.col(src).alias(dst) for src, dst in zip(eff_block_r, block_aliases, strict=True)),
        pl.col(rk).alias(r_val_col),
        *(pl.col(k).alias(v) for k, v in names.items()),
    )
    if cfg.allow_many_to_many:
        right_freq = (
            right.frame.lazy()
            .filter(r_valid)
            .select(
                *(pl.col(src).alias(dst) for src, dst in zip(eff_block_r, block_aliases, strict=True)),
                pl.col(rk).alias(r_val_col),
            )
            .group_by(map_right_cols)
            .agg(pl.len().cast(pl.Float64).alias("__rc__"))
        )
        per_left_key_out = (
            mapping.lazy()
            .join(right_freq, on=map_right_cols, how="inner")
            .group_by(map_left_cols)
            .agg(pl.col("__rc__").sum().alias("__out_per_l__"))
        )
        left_freq = (
            left.frame.lazy()
            .filter(l_valid)
            .select(
                *(pl.col(src).alias(dst) for src, dst in zip(eff_block_l, block_aliases, strict=True)),
                pl.col(lk).alias(l_val_col),
            )
            .group_by(map_left_cols)
            .agg(pl.len().cast(pl.Float64).alias("__lc__"))
        )
        l_null_rows = int(left.frame.lazy().filter(~l_valid).select(pl.len()).collect().item())
        est_matched, est_unmatched_valid = (
            left_freq.join(per_left_key_out, on=map_left_cols, how="left")
            .select(
                (pl.col("__lc__") * pl.col("__out_per_l__").fill_null(0.0)).sum().fill_null(0.0).alias("matched"),
                pl.when(pl.col("__out_per_l__").is_null())
                .then(pl.col("__lc__"))
                .otherwise(0.0)
                .sum()
                .fill_null(0.0)
                .alias("unmatched"),
            )
            .collect()
            .row(0)
        )
        est_total = (
            int(est_matched) if cfg.how == "inner" else (int(est_matched) + int(est_unmatched_valid) + l_null_rows)
        )
        if est_total > effective_limit:
            raise CombinationError("join_cardinality")

    mapped_right = (
        mapping.lazy()
        .join(
            right_proj,
            on=map_right_cols,
            how="inner",
            validate="m:1" if not cfg.allow_many_to_many else "m:m",
        )
        .drop(r_val_col)
    )
    joined_lf = (
        left_indexed.lazy()
        .join(
            mapped_right,
            left_on=left_join_cols,
            right_on=map_left_cols,
            how=cfg.how,
            coalesce=True,
            maintain_order="left",
        )
        .sort(ord_col)
        .drop(ord_col)
    )
    if use_dept_key:
        frame = joined_lf.select([*left.frame.columns, *names.values(), conf_col]).collect()
    else:
        frame = (
            joined_lf.drop(ROW_DEPARTMENT)
            .with_columns(pl.lit(COMBINED_BUSINESS_SCOPE, dtype=pl.String).alias(ROW_DEPARTMENT))
            .select([*left_public, *names.values(), conf_col, ROW_DEPARTMENT])
            .collect()
        )

    if cfg.allow_many_to_many:
        if frame.height > effective_limit:
            raise CombinationError("join_cardinality")
    else:
        check_cardinality(left, frame, cfg.how == "left")
        if cfg.max_output_rows is not None and frame.height > cfg.max_output_rows:
            raise CombinationError("join_cardinality")

    matched_cnt = int(frame.select(pl.col(conf_col).is_not_null().sum()).item()) if frame.height else 0
    min_sim = frame.select(pl.col(conf_col).min()).item() if matched_cnt else None
    sim_hint = f"，最低置信度 {float(min_sim):.3f}" if isinstance(min_sim, int | float) else ""
    notes = (
        f"模糊相似度关联（{cfg.fuzzy_algorithm}，阈值 >= {cfg.fuzzy_threshold:.2f}）："
        f"命中 {matched_cnt} / {frame.height} 行{sim_hint}；请复核置信度列「{conf_col}」",
    )
    dimensions = left.dimensions + tuple(names[k] for k in right.dimensions if k in names)
    measures = left.measures.union(names[k] for k in right.measures if k in names) | {conf_col}
    return replace(left, frame=frame, dimensions=dimensions, measures=measures), notes


def _resolve_asof_tolerance(
    dtype: pl.DataType,
    value: int | None,
    unit: Literal["s", "m", "h", "d"],
) -> timedelta | int | float | None:
    if value is None:
        return None
    if dtype == pl.Date:
        if unit != "d":
            raise CombinationError("join_type", "asof_tolerance_unit")
        return timedelta(days=value)
    if isinstance(dtype, pl.Datetime):
        if unit == "s":
            return timedelta(seconds=value)
        if unit == "m":
            return timedelta(minutes=value)
        if unit == "h":
            return timedelta(hours=value)
        return timedelta(days=value)
    if dtype.is_integer():
        return int(value)
    if dtype.is_float():
        return float(value)
    raise CombinationError("join_type", "right_key")


def _join_asof(
    node: JoinNode,
    left: View,
    right: View,
    limits: Limits,
    *,
    use_dept_key: bool,
) -> tuple[View, tuple[str, ...]]:
    """纯 Polars join_asof 时间区间 / 有序近邻关联（严守部门隔离与行数上限）。"""
    cfg = node.config
    l_keys, r_keys = _validate_join_key_pairs(node, left, right)
    lk, rk = l_keys[0], r_keys[0]
    by_l, by_r = l_keys[1:], r_keys[1:]

    key_dtype = left.frame.schema[lk]
    if not (key_dtype == pl.Date or isinstance(key_dtype, pl.Datetime) or key_dtype.is_numeric()):
        raise CombinationError("join_type", "right_key")
    tolerance = _resolve_asof_tolerance(key_dtype, cfg.asof_tolerance_value, cfg.asof_tolerance_unit)

    # 精确分组键（by）不重复输出；右表主时间/序数键保留供核查匹配落点
    names = _names(left, right, by_r)
    eff_by_l = [ROW_DEPARTMENT, *by_l] if use_dept_key else by_l
    eff_by_r = [ROW_DEPARTMENT, *by_r] if use_dept_key else by_r
    left_public = [c for c in left.frame.columns if c != ROW_DEPARTMENT]

    if left.frame.is_empty():
        empty_right = [pl.lit(None, dtype=right.frame.schema[k]).alias(v) for k, v in names.items()]
        if use_dept_key:
            frame = left.frame.clear().with_columns(*empty_right).select([*left.frame.columns, *names.values()])
        else:
            frame = (
                left.frame.clear()
                .drop(ROW_DEPARTMENT)
                .with_columns(
                    *empty_right,
                    pl.lit(COMBINED_BUSINESS_SCOPE, dtype=pl.String).alias(ROW_DEPARTMENT),
                )
                .select([*left_public, *names.values(), ROW_DEPARTMENT])
            )
        dimensions = left.dimensions + tuple(names[k] for k in right.dimensions if k in names)
        measures = left.measures.union(names[k] for k in right.measures if k in names)
        return replace(left, frame=frame, dimensions=dimensions, measures=measures), ()

    used_cols = set(left.frame.columns) | set(right.frame.columns) | set(names.values())
    ord_col = _fresh_col(used_cols, "__left_ord__")
    r_asof_col = _fresh_col(used_cols, "__r_asof_key__")
    matched_col = _fresh_col(used_cols, "__asof_matched__")
    r_by_aliases = [_fresh_col(used_cols, f"__by_{idx}__") for idx in range(len(eff_by_r))]

    left_indexed = left.frame.with_row_index(ord_col)
    l_non_null = pl.all_horizontal(pl.col(c).is_not_null() for c in [*eff_by_l, lk])
    r_non_null = pl.all_horizontal(pl.col(c).is_not_null() for c in [*eff_by_r, rk])

    left_valid = left_indexed.filter(l_non_null).sort([*eff_by_l, lk], maintain_order=True)
    left_null = left_indexed.filter(~l_non_null)

    right_valid = (
        right.frame.filter(r_non_null)
        .select(
            *(pl.col(src).alias(dst) for src, dst in zip(eff_by_r, r_by_aliases, strict=True)),
            pl.col(rk).alias(r_asof_col),
            *(pl.col(k).alias(v) for k, v in names.items()),
            pl.lit(True, dtype=pl.Boolean).alias(matched_col),
        )
        .sort([*r_by_aliases, r_asof_col], maintain_order=True)
    )

    if left_valid.is_empty() or right_valid.is_empty():
        empty_right = [pl.lit(None, dtype=right.frame.schema[k]).alias(v) for k, v in names.items()]
        joined_valid = left_valid.with_columns(*empty_right, pl.lit(False, dtype=pl.Boolean).alias(matched_col))
    else:
        joined_valid = left_valid.join_asof(
            right_valid,
            left_on=lk,
            right_on=r_asof_col,
            by_left=eff_by_l or None,
            by_right=r_by_aliases or None,
            strategy=cfg.asof_strategy,
            tolerance=tolerance,
            check_sortedness=False,
        )
        if r_asof_col in joined_valid.columns:
            joined_valid = joined_valid.drop(r_asof_col)
        for alias in r_by_aliases:
            if alias in joined_valid.columns:
                joined_valid = joined_valid.drop(alias)
        joined_valid = joined_valid.with_columns(pl.col(matched_col).fill_null(False))

    if cfg.how == "inner":
        combined = joined_valid.filter(pl.col(matched_col)).sort(ord_col)
    else:
        if left_null.height > 0:
            null_right = [pl.lit(None, dtype=right.frame.schema[k]).alias(v) for k, v in names.items()]
            null_padded = left_null.with_columns(
                *null_right, pl.lit(False, dtype=pl.Boolean).alias(matched_col)
            ).select(joined_valid.columns)
            combined = pl.concat([joined_valid, null_padded], how="vertical").sort(ord_col)
        else:
            combined = joined_valid.sort(ord_col)

    matched_cnt = int(combined.select(pl.col(matched_col).sum()).item()) if combined.height else 0
    combined = combined.drop([ord_col, matched_col])
    if use_dept_key:
        frame = combined.select([*left.frame.columns, *names.values()])
    else:
        frame = (
            combined.drop(ROW_DEPARTMENT)
            .with_columns(pl.lit(COMBINED_BUSINESS_SCOPE, dtype=pl.String).alias(ROW_DEPARTMENT))
            .select([*left_public, *names.values(), ROW_DEPARTMENT])
        )

    check_cardinality(left, frame, cfg.how == "left")
    if cfg.max_output_rows is not None and frame.height > cfg.max_output_rows:
        raise CombinationError("join_cardinality")

    unit_suffix = cfg.asof_tolerance_unit if (key_dtype == pl.Date or isinstance(key_dtype, pl.Datetime)) else ""
    tol_text = (
        f"，容差 {cfg.asof_tolerance_value}{unit_suffix}" if cfg.asof_tolerance_value is not None else "，不限容差"
    )
    notes = (f"时间区间（As-Of）关联（方向 {cfg.asof_strategy}{tol_text}）：命中 {matched_cnt} / {frame.height} 行",)
    dimensions = left.dimensions + tuple(names[k] for k in right.dimensions if k in names)
    measures = left.measures.union(names[k] for k in right.measures if k in names)
    return replace(left, frame=frame, dimensions=dimensions, measures=measures), notes


def _dispatch_join(
    node: JoinNode,
    left: View,
    right: View,
    limits: Limits,
    *,
    use_dept_key: bool,
) -> tuple[View, tuple[str, ...]]:
    if node.config.match_mode == "fuzzy":
        return _join_fuzzy(node, left, right, limits, use_dept_key=use_dept_key)
    if node.config.match_mode == "asof":
        return _join_asof(node, left, right, limits, use_dept_key=use_dept_key)
    return _join_exact(node, left, right, limits, use_dept_key=use_dept_key)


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
            # 默认在已授权右表上验证唯一性（exact 与 fuzzy）；
            # as-of 允许右表同一键多时间戳，天然每左行最多匹配 1 行。
            right = raw_views[1]
            r_keys = [rk for _, rk in node.config.resolved_key_pairs()]
            if ROW_DEPARTMENT not in right.frame.columns:
                raise CombinationError("missing_department")
            right_public = set(right.dimensions) | right.measures
            if any(k not in right_public for k in r_keys):
                raise CombinationError("join_key", "right_key")
            if node.config.match_mode in {"exact", "fuzzy"} and not node.config.allow_many_to_many:
                _unique_keys(right, r_keys, include_department=True)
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
        joined, join_notes = _dispatch_join(node, left, views[1], limits, use_dept_key=True)
        return State(
            replace(
                joined,
                combine_allowed=combine_allowed,
                cross_source_combine=cross_source_combine,
                code_allowed=code_allowed,
                restricted=restricted,
            ),
            notes=join_notes,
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

    joined, join_notes = _dispatch_join(node, left, raw_views[1], limits, use_dept_key=False)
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
        ),
        notes=join_notes,
    )
