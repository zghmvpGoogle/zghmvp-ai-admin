"""Q3-01（#386）受控外存计算引擎与临时表格零落盘红线单元测试。"""

from __future__ import annotations

import threading
import time
from fractions import Fraction
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import duckdb
import polars as pl
import pytest

from app.engine.analytics.combine import CombinationError, combine
from app.engine.analytics.isolation import LimitExceeded
from app.engine.analytics.nodes import (
    AggregateConfig,
    AggregateNode,
    ConditionConfig,
    DatasetConfig,
    DatasetNode,
    ExcelConfig,
    ExcelNode,
    FilterNode,
    JoinConfig,
    JoinNode,
    Measure,
    OutputConfig,
    OutputNode,
    RatioConfig,
    RatioNode,
    SelectConfig,
    SelectNode,
    SortConfig,
    SortNode,
    SplitNode,
    UnionConfig,
    UnionNode,
)
from app.engine.analytics.out_of_core import (
    OutOfCoreConfig,
    OutOfCoreError,
    OutOfCoreWorkspace,
    StagedSource,
    execute_out_of_core_plan,
    scan_staged_source_lazy,
)
from app.engine.analytics.plan import Edge, Plan, State, step
from app.engine.analytics.processing import (
    DeduplicateConfig,
    DeduplicateNode,
    ProcessingError,
    UniqueConfig,
    UniqueNode,
)
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits, ScopeKind, View

_DOMAIN_A = UUID("11111111-1111-4111-8111-111111111111")
_SCOPE_TAG = "scope:q3-01-test"


def _limits(*, max_rows: int = 10_000, source_max_rows: int = 2_000_000, memory_mb: int = 128) -> Limits:
    return Limits(
        threshold=5,
        memory_mb=memory_mb,
        threads=2,
        timeout_seconds=30.0,
        max_rows=max_rows,
        source_max_rows=source_max_rows,
    )


def _stage_df(
    ws: OutOfCoreWorkspace,
    *,
    source_id: UUID,
    name: str,
    df: pl.DataFrame,
    measures: frozenset[str],
    dimensions: tuple[str, ...],
    fmt: Literal["parquet", "csv"] = "parquet",
    scope_kind: ScopeKind = "business_scope",
    combine_allowed: bool = True,
    cross_source_combine: bool = True,
    authorized_departments: frozenset[str] | None = None,
) -> StagedSource:
    target_dir = ws.allocate_input_dir(f"src_{source_id.hex[:8]}")
    if fmt == "parquet":
        path = target_dir / "part_000000.parquet"
        df.write_parquet(path)
    else:
        path = target_dir / "part_000000.csv"
        df.write_csv(path)
    return StagedSource(
        source_id=source_id,
        name=name,
        format=fmt,
        paths=(path,),
        schema=dict(df.schema),
        measures=measures,
        dimensions=dimensions,
        scope_kind=scope_kind,
        department_domain=_DOMAIN_A,
        department_identity=ROW_DEPARTMENT if ROW_DEPARTMENT in df.columns else None,
        authorized_departments=authorized_departments or frozenset({_SCOPE_TAG}),
        combine_allowed=combine_allowed,
        cross_source_combine=cross_source_combine,
        code_allowed=True,
        restricted=False,
    )


def _in_memory_view(
    *,
    name: str,
    df: pl.DataFrame,
    measures: frozenset[str],
    dimensions: tuple[str, ...],
    scope_kind: ScopeKind = "business_scope",
    authorized_departments: frozenset[str] | None = None,
) -> View:
    return View(
        name=name,
        frame=df,
        measures=measures,
        dimensions=dimensions,
        person_key=None,
        department_domain=_DOMAIN_A,
        department_identity=ROW_DEPARTMENT if ROW_DEPARTMENT in df.columns else None,
        authorized_departments=authorized_departments or frozenset({_SCOPE_TAG}),
        scope_kind=scope_kind,
        combine_allowed=True,
        cross_source_combine=True,
        code_allowed=True,
        restricted=False,
    )


def test_out_of_core_dedup_dual_branch_market_averages_match_golden_and_polars(tmp_path: Path) -> None:
    """两批门店报价按采集编号去重：单次外存 DAG 双分支均价精确匹配 20.0 与 22.5 及 Polars 内存结果。"""
    # 黄金样例：门店甲(R1=10, R2=20, R2重复行较早版本999被去重丢弃)、门店乙(R3=30)
    # 去重后有效行：R1(甲,10), R2(甲,20), R3(乙,30)
    # 分支1 记录均价 = (10 + 20 + 30) / 3 = 20.0
    # 分支2 门店等权均价 = ((10+20)/2 + 30/1) / 2 = (15 + 30) / 2 = 22.5
    quotes = pl.DataFrame(
        {
            "collect_id": ["R1", "R2", "R2", "R3"],
            "batch_seq": [1, 1, 2, 2],
            "brand": ["星辰", "星辰", "星辰", "星辰"],
            "store_id": ["甲", "甲", "甲", "乙"],
            "price": [10.0, 999.0, 20.0, 30.0],
            ROW_DEPARTMENT: [_SCOPE_TAG] * 4,
        }
    )
    ds_id = uuid4()
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            DeduplicateNode(
                type="deduplicate",
                id="dedup",
                config_version=1,
                config=DeduplicateConfig(keys=["collect_id"], order_by="batch_seq", descending=True),
            ),
            # 分支 1：记录均价
            AggregateNode(
                type="aggregate",
                id="agg_record",
                config_version=1,
                config=AggregateConfig(
                    groups=["brand"],
                    measures=[
                        Measure(op="count", column=None, alias="quote_count"),
                        Measure(op="avg", column="price", alias="record_avg_price"),
                    ],
                ),
            ),
            # 分支 2：先按品牌+门店求门店均价，再按品牌求门店等权均价
            AggregateNode(
                type="aggregate",
                id="agg_store",
                config_version=1,
                config=AggregateConfig(
                    groups=["brand", "store_id"],
                    measures=[Measure(op="avg", column="price", alias="store_avg_price")],
                ),
            ),
            AggregateNode(
                type="aggregate",
                id="agg_equal_weight",
                config_version=1,
                config=AggregateConfig(
                    groups=["brand"],
                    measures=[
                        Measure(op="count", column=None, alias="store_count"),
                        Measure(op="avg", column="store_avg_price", alias="store_equal_avg_price"),
                    ],
                ),
            ),
            OutputNode(type="output", id="out_record", config_version=1, config=OutputConfig(display="table")),
            OutputNode(type="output", id="out_equal", config_version=1, config=OutputConfig(display="table")),
        ],
        edges=[
            Edge(id="e1", source="src", source_port="output", target="dedup", target_port="main", ordinal=0),
            Edge(id="e2", source="dedup", source_port="output", target="agg_record", target_port="main", ordinal=0),
            Edge(id="e3", source="dedup", source_port="output", target="agg_store", target_port="main", ordinal=0),
            Edge(
                id="e4",
                source="agg_store",
                source_port="output",
                target="agg_equal_weight",
                target_port="main",
                ordinal=0,
            ),
            Edge(
                id="e5", source="agg_record", source_port="output", target="out_record", target_port="main", ordinal=0
            ),
            Edge(
                id="e6",
                source="agg_equal_weight",
                source_port="output",
                target="out_equal",
                target_port="main",
                ordinal=0,
            ),
        ],
    )

    ws_root: Path | None = None
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=2, max_temp_mb=256), base_dir=tmp_path) as ws:
        ws_root = ws.root
        staged = _stage_df(
            ws,
            source_id=ds_id,
            name="quotes",
            df=quotes,
            measures=frozenset({"batch_seq", "price"}),
            dimensions=("collect_id", "brand", "store_id"),
        )
        result = execute_out_of_core_plan(plan, {ds_id: staged}, ws, limits=_limits())
        rec_df = result.outputs[("out_record", "output")].frame
        eq_df = result.outputs[("out_equal", "output")].frame

    assert ws_root is not None
    assert not ws_root.exists(), "退出 OutOfCoreWorkspace 后临时溢盘目录必须归零删除"

    # 与精确真值比对
    assert rec_df.to_dicts() == [{"brand": "星辰", "quote_count": 3, "record_avg_price": 20.0}]
    assert eq_df.to_dicts() == [{"brand": "星辰", "store_count": 2, "store_equal_avg_price": 22.5}]

    # 与既有内存 Polars 逐节点执行语义完全一致
    lim = _limits()
    s0 = State(
        _in_memory_view(
            name="dataset",
            df=quotes,
            measures=frozenset({"batch_seq", "price"}),
            dimensions=("collect_id", "brand", "store_id"),
        )
    )
    s_dedup = step(plan.nodes[1], s0, {}, lim)
    s_rec = step(plan.nodes[2], s_dedup, {}, lim)
    s_store = step(plan.nodes[3], s_dedup, {}, lim)
    s_eq = step(plan.nodes[4], s_store, {}, lim)
    assert rec_df.equals(s_rec.visible(False))
    assert eq_df.equals(s_eq.visible(False))


def test_out_of_core_filter_split_nulls_and_sort_parity_with_polars(tmp_path: Path) -> None:
    """筛选、条件分流（matched/unmatched 含 NULL 归属）、排序（NULL 顺序）与既有内存 Polars 100% 一致。"""
    df = pl.DataFrame(
        {
            "region": ["华东", "华南", None, "华东", "华北", None],
            "brand": ["A", "A", "A", "B", "B", "B"],
            "price": [100.0, 200.0, 300.0, None, 50.0, 150.0],
            ROW_DEPARTMENT: [_SCOPE_TAG] * 6,
        }
    )
    ds_id = uuid4()
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            SplitNode(
                type="split",
                id="sp",
                config_version=1,
                config=ConditionConfig(column="region", op="ne", value="华东"),
            ),
            SortNode(
                type="sort", id="sort_matched", config_version=1, config=SortConfig(column="price", descending=True)
            ),
            FilterNode(
                type="filter",
                id="flt_unmatched",
                config_version=1,
                config=ConditionConfig(column="price", op="ge", value=100.0),
            ),
            SortNode(
                type="sort", id="sort_unmatched", config_version=1, config=SortConfig(column="price", descending=False)
            ),
        ],
        edges=[
            Edge(id="e1", source="src", source_port="output", target="sp", target_port="main", ordinal=0),
            Edge(id="e2", source="sp", source_port="matched", target="sort_matched", target_port="main", ordinal=0),
            Edge(id="e3", source="sp", source_port="unmatched", target="flt_unmatched", target_port="main", ordinal=0),
            Edge(
                id="e4",
                source="flt_unmatched",
                source_port="output",
                target="sort_unmatched",
                target_port="main",
                ordinal=0,
            ),
        ],
    )

    lim = _limits()
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=2, max_temp_mb=256), base_dir=tmp_path) as ws:
        staged = _stage_df(
            ws,
            source_id=ds_id,
            name="items",
            df=df,
            measures=frozenset({"price"}),
            dimensions=("region", "brand"),
        )
        res = execute_out_of_core_plan(plan, {ds_id: staged}, ws, limits=lim)
        ooc_matched = res.outputs[("sort_matched", "output")].frame
        ooc_unmatched_raw = res.outputs[("sp", "unmatched")].frame
        ooc_unmatched_flt = res.outputs[("sort_unmatched", "output")].frame

    s0 = State(_in_memory_view(name="items", df=df, measures=frozenset({"price"}), dimensions=("region", "brand")))
    mem_sp_matched = step(plan.nodes[1], s0, {}, lim, port="matched")
    mem_sort_matched = step(plan.nodes[2], mem_sp_matched, {}, lim)
    mem_sp_unmatched = step(plan.nodes[1], s0, {}, lim, port="unmatched")
    mem_flt = step(plan.nodes[3], mem_sp_unmatched, {}, lim)
    mem_sort_unmatched = step(plan.nodes[4], mem_flt, {}, lim)

    assert ooc_matched.equals(mem_sort_matched.visible(False))
    # NULL 在 region != '华东' 中必须落入 unmatched（与 Polars fill_null(False) 一致）
    assert ooc_unmatched_raw.height == mem_sp_unmatched.visible(False).height == 4
    assert ooc_unmatched_raw.filter(pl.col("region").is_null()).height == 2
    assert ooc_unmatched_flt.equals(mem_sort_unmatched.visible(False))


def test_out_of_core_join_unique_key_collision_rename_union_and_errors(tmp_path: Path) -> None:
    """关联（inner/left/right/full + 同名列 right_ 重命名 + 右键重复/空键拒绝 + 多对多防爆）与追加合并语义等价。"""
    left_df = pl.DataFrame(
        {
            "store_id": ["S1", "S2", "S3", None],
            "region": ["华东", "华东", "华南", "未知"],
            "price": [10.0, 20.0, 30.0, 40.0],
            ROW_DEPARTMENT: [_SCOPE_TAG] * 4,
        }
    )
    right_df = pl.DataFrame(
        {
            "store_id": ["S1", "S2", "S4"],
            "region": ["R_东", "R_东", "R_北"],
            "tier": ["核心", "标准", "核心"],
            ROW_DEPARTMENT: [_SCOPE_TAG] * 3,
        }
    )
    left_id, right_id = uuid4(), uuid4()
    lim = _limits()

    for how in ("inner", "left", "right", "full"):
        join_node = JoinNode(
            type="join",
            id="j",
            config_version=1,
            config=JoinConfig(left_key="store_id", right_key="store_id", how=how),
        )
        sort_node = SortNode(
            type="sort", id="s", config_version=1, config=SortConfig(column="store_id", descending=False)
        )
        plan = Plan(
            schema_version=2,
            nodes=[
                DatasetNode(type="dataset", id="l", config_version=1, config=DatasetConfig(dataset_id=left_id)),
                DatasetNode(type="dataset", id="r", config_version=1, config=DatasetConfig(dataset_id=right_id)),
                join_node,
                sort_node,
            ],
            edges=[
                Edge(id="e1", source="l", source_port="output", target="j", target_port="left", ordinal=0),
                Edge(id="e2", source="r", source_port="output", target="j", target_port="right", ordinal=0),
                Edge(id="e3", source="j", source_port="output", target="s", target_port="main", ordinal=0),
            ],
        )
        with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=2, max_temp_mb=256), base_dir=tmp_path) as ws:
            sl = _stage_df(
                ws,
                source_id=left_id,
                name="left",
                df=left_df,
                measures=frozenset({"price"}),
                dimensions=("store_id", "region"),
            )
            sr = _stage_df(
                ws,
                source_id=right_id,
                name="right",
                df=right_df,
                measures=frozenset(),
                dimensions=("store_id", "region", "tier"),
            )
            ooc = (
                execute_out_of_core_plan(plan, {left_id: sl, right_id: sr}, ws, limits=lim)
                .outputs[("s", "output")]
                .frame
            )

        vl = _in_memory_view(name="left", df=left_df, measures=frozenset({"price"}), dimensions=("store_id", "region"))
        vr = _in_memory_view(name="right", df=right_df, measures=frozenset(), dimensions=("store_id", "region", "tier"))
        mem_j = combine(join_node, [State(vl), State(vr)], lim)
        mem = step(sort_node, mem_j, {}, lim).visible(False)

        assert ooc.columns == mem.columns == ["store_id", "region", "price", "right_region", "tier"], f"how={how}"
        assert ooc.sort(ooc.columns, nulls_last=True).equals(mem.sort(mem.columns, nulls_last=True)), f"how={how}"

    # 右表键重复必须抛 duplicate_right_key
    dup_right = pl.DataFrame(
        {"store_id": ["S1", "S1"], "tier": ["核心", "标准"], ROW_DEPARTMENT: [_SCOPE_TAG, _SCOPE_TAG]}
    )
    bad_join_plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="l", config_version=1, config=DatasetConfig(dataset_id=left_id)),
            DatasetNode(type="dataset", id="r", config_version=1, config=DatasetConfig(dataset_id=right_id)),
            JoinNode(
                type="join",
                id="j",
                config_version=1,
                config=JoinConfig(left_key="store_id", right_key="store_id", how="left"),
            ),
        ],
        edges=[
            Edge(id="e1", source="l", source_port="output", target="j", target_port="left", ordinal=0),
            Edge(id="e2", source="r", source_port="output", target="j", target_port="right", ordinal=0),
        ],
    )
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=2, max_temp_mb=256), base_dir=tmp_path) as ws:
        sl = _stage_df(
            ws,
            source_id=left_id,
            name="left",
            df=left_df,
            measures=frozenset({"price"}),
            dimensions=("store_id", "region"),
        )
        sr = _stage_df(
            ws,
            source_id=right_id,
            name="dup_right",
            df=dup_right,
            measures=frozenset(),
            dimensions=("store_id", "tier"),
        )
        with pytest.raises(CombinationError) as exc_info:
            execute_out_of_core_plan(bad_join_plan, {left_id: sl, right_id: sr}, ws, limits=lim)
        assert exc_info.value.code == "duplicate_right_key"

    # 去重空键必须抛 missing_key；唯一性校验重复键必须抛 duplicate_key
    null_key_df = pl.DataFrame({"k": ["a", None], "v": [1.0, 2.0], ROW_DEPARTMENT: [_SCOPE_TAG, _SCOPE_TAG]})
    dedup_bad_plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=left_id)),
            DeduplicateNode(
                type="deduplicate", id="d", config_version=1, config=DeduplicateConfig(keys=["k"], order_by="v")
            ),
        ],
        edges=[Edge(id="e1", source="src", source_port="output", target="d", target_port="main", ordinal=0)],
    )
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=2, max_temp_mb=256), base_dir=tmp_path) as ws:
        sn = _stage_df(ws, source_id=left_id, name="n", df=null_key_df, measures=frozenset({"v"}), dimensions=("k",))
        with pytest.raises(ProcessingError) as p_exc:
            execute_out_of_core_plan(dedup_bad_plan, {left_id: sn}, ws, limits=lim)
        assert p_exc.value.code == "missing_key"

    dup_key_df = pl.DataFrame({"k": ["a", "a"], "v": [1.0, 2.0], ROW_DEPARTMENT: [_SCOPE_TAG, _SCOPE_TAG]})
    uniq_bad_plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=left_id)),
            UniqueNode(type="validate_unique", id="u", config_version=1, config=UniqueConfig(keys=["k"])),
        ],
        edges=[Edge(id="e1", source="src", source_port="output", target="u", target_port="main", ordinal=0)],
    )
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=2, max_temp_mb=256), base_dir=tmp_path) as ws:
        sd = _stage_df(ws, source_id=left_id, name="d", df=dup_key_df, measures=frozenset({"v"}), dimensions=("k",))
        with pytest.raises(ProcessingError) as u_exc:
            execute_out_of_core_plan(uniq_bad_plan, {left_id: sd}, ws, limits=lim)
        assert u_exc.value.code == "duplicate_key"

    # Union + Select + Ratio 等价验证
    u1 = pl.DataFrame(
        {"brand": ["A", "B"], "sales": [10.0, 20.0], "cost": [5.0, 0.0], ROW_DEPARTMENT: [_SCOPE_TAG] * 2}
    )
    u2 = pl.DataFrame(
        {"brand": ["A", "B"], "sales": [30.0, 40.0], "cost": [15.0, 10.0], ROW_DEPARTMENT: [_SCOPE_TAG] * 2}
    )
    union_plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="s1", config_version=1, config=DatasetConfig(dataset_id=left_id)),
            DatasetNode(type="dataset", id="s2", config_version=1, config=DatasetConfig(dataset_id=right_id)),
            UnionNode(type="union", id="u", config_version=1, config=UnionConfig()),
            AggregateNode(
                type="aggregate",
                id="a",
                config_version=1,
                config=AggregateConfig(
                    groups=["brand"],
                    measures=[
                        Measure(op="sum", column="sales", alias="total_sales"),
                        Measure(op="sum", column="cost", alias="total_cost"),
                    ],
                ),
            ),
            RatioNode(
                type="post_calc",
                id="rat",
                config_version=1,
                config=RatioConfig(numerator="total_sales", denominator="total_cost", alias="roi"),
            ),
            SelectNode(
                type="select_rename",
                id="sel",
                config_version=1,
                config=SelectConfig(columns={"brand": "品牌", "roi": "投入产出比"}),
            ),
            SortNode(type="sort", id="srt", config_version=1, config=SortConfig(column="品牌", descending=False)),
        ],
        edges=[
            Edge(id="e1", source="s1", source_port="output", target="u", target_port="main", ordinal=0),
            Edge(id="e2", source="s2", source_port="output", target="u", target_port="main", ordinal=1),
            Edge(id="e3", source="u", source_port="output", target="a", target_port="main", ordinal=0),
            Edge(id="e4", source="a", source_port="output", target="rat", target_port="main", ordinal=0),
            Edge(id="e5", source="rat", source_port="output", target="sel", target_port="main", ordinal=0),
            Edge(id="e6", source="sel", source_port="output", target="srt", target_port="main", ordinal=0),
        ],
    )
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=2, max_temp_mb=256), base_dir=tmp_path) as ws:
        su1 = _stage_df(
            ws, source_id=left_id, name="u1", df=u1, measures=frozenset({"sales", "cost"}), dimensions=("brand",)
        )
        su2 = _stage_df(
            ws, source_id=right_id, name="u2", df=u2, measures=frozenset({"sales", "cost"}), dimensions=("brand",)
        )
        ooc_u = (
            execute_out_of_core_plan(union_plan, {left_id: su1, right_id: su2}, ws, limits=lim)
            .outputs[("srt", "output")]
            .frame
        )
    assert ooc_u.to_dicts() == [
        {"品牌": "A", "投入产出比": 2.0},
        {"品牌": "B", "投入产出比": 6.0},
    ]


def test_out_of_core_spills_under_tight_memory_limit_matches_fraction_truth_and_cleans_up(tmp_path: Path) -> None:
    """受限 96MiB 工作内存（DuckDB 内部预算 57MiB）下触发真实外存溢盘，结果与 Fraction 真值一致且退出零残留。"""
    # 1,000,000 原始报价行 -> 500,000 唯一采集编号（每个编号 2 批，batch_seq=2 胜出）
    # 构造确定性整数价格以便用 Python Fraction 闭式精确计算真值：
    # 对唯一键 cid in [0, 500_000):
    #   brand = f"B{cid % 10}"
    #   store_id = f"S{cid % 100}"  (注意 store_id % 10 == brand index，每品牌恰好 10 家门店)
    #   batch_seq=1 价格为 9999.0（被去重淘汰），batch_seq=2 价格为 float((cid % 50) + 1)
    #   附加 64 字节 payload 使内存足迹远超 96MiB 工作内存与 DuckDB 57MiB 内部预算，强制触发外存溢盘！
    ds_id = uuid4()
    ws_root: Path | None = None
    peak_spill_bytes = 0

    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=96, threads=2, max_temp_mb=512), base_dir=tmp_path) as ws:
        ws_root = ws.root
        in_dir = ws.allocate_input_dir("big_market")
        pq_path = in_dir / "part_000000.parquet"
        gen = duckdb.connect(":memory:")
        try:
            gen.execute(
                f"""
                COPY (
                    SELECT
                        ('C' || (i % 500000)::VARCHAR) AS collect_id,
                        (CASE WHEN i < 500000 THEN 1 ELSE 2 END)::BIGINT AS batch_seq,
                        ('B' || ((i % 500000) % 10)::VARCHAR) AS brand,
                        ('S' || ((i % 500000) % 100)::VARCHAR) AS store_id,
                        (repeat('x', 64) || i::VARCHAR) AS payload,
                        (CASE WHEN i < 500000 THEN 9999.0 ELSE (((i % 500000) % 50) + 1)::DOUBLE END) AS price,
                        '{_SCOPE_TAG}'::VARCHAR AS "{ROW_DEPARTMENT}"
                    FROM range(1000000) t(i)
                ) TO '{pq_path.as_posix()}' (FORMAT PARQUET)
                """
            )
        finally:
            gen.close()

        staged = StagedSource(
            source_id=ds_id,
            name="big_market",
            format="parquet",
            paths=(pq_path,),
            schema={
                "collect_id": pl.String(),
                "batch_seq": pl.Int64(),
                "brand": pl.String(),
                "store_id": pl.String(),
                "payload": pl.String(),
                "price": pl.Float64(),
                ROW_DEPARTMENT: pl.String(),
            },
            measures=frozenset({"batch_seq", "price"}),
            dimensions=("collect_id", "brand", "store_id", "payload"),
            scope_kind="business_scope",
            department_domain=_DOMAIN_A,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE_TAG}),
            combine_allowed=True,
            cross_source_combine=True,
        )

        plan = Plan(
            schema_version=2,
            nodes=[
                DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
                DeduplicateNode(
                    type="deduplicate",
                    id="dedup",
                    config_version=1,
                    config=DeduplicateConfig(keys=["collect_id"], order_by="batch_seq", descending=True),
                ),
                AggregateNode(
                    type="aggregate",
                    id="agg_rec",
                    config_version=1,
                    config=AggregateConfig(
                        groups=["brand"],
                        measures=[
                            Measure(op="count", column=None, alias="cnt"),
                            Measure(op="avg", column="price", alias="rec_avg"),
                        ],
                    ),
                ),
                AggregateNode(
                    type="aggregate",
                    id="agg_store",
                    config_version=1,
                    config=AggregateConfig(
                        groups=["brand", "store_id"],
                        measures=[Measure(op="avg", column="price", alias="store_avg")],
                    ),
                ),
                AggregateNode(
                    type="aggregate",
                    id="agg_eq",
                    config_version=1,
                    config=AggregateConfig(
                        groups=["brand"],
                        measures=[Measure(op="avg", column="store_avg", alias="eq_avg")],
                    ),
                ),
            ],
            edges=[
                Edge(id="e1", source="src", source_port="output", target="dedup", target_port="main", ordinal=0),
                Edge(id="e2", source="dedup", source_port="output", target="agg_rec", target_port="main", ordinal=0),
                Edge(id="e3", source="dedup", source_port="output", target="agg_store", target_port="main", ordinal=0),
                Edge(id="e4", source="agg_store", source_port="output", target="agg_eq", target_port="main", ordinal=0),
            ],
        )

        # 后台采样溢盘目录峰值字节，验证确实在受限内存下触发真实外存溢盘
        stop = threading.Event()

        def _watch_spill() -> None:
            nonlocal peak_spill_bytes
            while not stop.is_set():
                cur = ws.measure_spill_bytes()
                if cur > peak_spill_bytes:
                    peak_spill_bytes = cur
                time.sleep(0.01)

        watcher = threading.Thread(target=_watch_spill, daemon=True)
        watcher.start()
        try:
            result = execute_out_of_core_plan(plan, {ds_id: staged}, ws, limits=_limits(memory_mb=96))
        finally:
            stop.set()
            watcher.join()

        rec_df = result.outputs[("agg_rec", "output")].frame.sort("brand")
        eq_df = result.outputs[("agg_eq", "output")].frame.sort("brand")

    assert ws_root is not None
    assert not ws_root.exists(), "退出后临时目录必须彻底清理"
    assert peak_spill_bytes > 0, "96MiB 受限内存处理百万行高基数去重应真实触发外存溢盘"

    # 独立 Fraction 真值校验：
    # 对品牌 b in 0..9：所有 cid % 10 == b 的 cid，cid % 50 均匀覆盖 {b, b+10, b+20, b+30, b+40}
    # 价格为 (cid % 50) + 1，五项精确均值 = Fraction(5*b + 105, 5) = b + 21
    for b in range(10):
        expected_frac = Fraction(sum((b + 10 * k) + 1 for k in range(5)), 5)
        rec_row = rec_df.filter(pl.col("brand") == f"B{b}").to_dicts()[0]
        eq_row = eq_df.filter(pl.col("brand") == f"B{b}").to_dicts()[0]
        assert rec_row["cnt"] == 50_000
        assert abs(rec_row["rec_avg"] - float(expected_frac)) < 1e-12
        assert abs(eq_row["eq_avg"] - float(expected_frac)) < 1e-12


def test_out_of_core_workspace_cleans_up_on_error_and_spill_cap(tmp_path: Path) -> None:
    """反例 3：业务异常与外存空间超限失败时，作业独占临时溢盘目录必须归零清理，零残留。"""
    err_root: Path | None = None

    def _run_failing_workspace() -> None:
        nonlocal err_root
        with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=128), base_dir=tmp_path) as ws:
            err_root = ws.root
            (ws.spill_dir / "temp_block.tmp").write_bytes(b"x" * 4096)
            assert ws.measure_spill_bytes() == 4096
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _run_failing_workspace()
    assert err_root is not None
    assert not err_root.exists()

    # 磁盘配额超限（max_temp_mb=16，写入 >16MB 立即抛 LimitExceeded 并归零清理）
    cap_root: Path | None = None

    def _run_oversized_workspace() -> None:
        nonlocal cap_root
        with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=16), base_dir=tmp_path) as ws:
            cap_root = ws.root
            (ws.outputs_dir / "oversized.bin").write_bytes(b"0" * (17 * 1024 * 1024))
            ws.assert_disk_budget()

    with pytest.raises(LimitExceeded):
        _run_oversized_workspace()
    assert cap_root is not None
    assert not cap_root.exists()


def test_duckdb_out_of_core_sandbox_blocks_host_files_sibling_files_network_and_unlock(tmp_path: Path) -> None:
    """DuckDB 外存会话必须锁定安全配置：仅允许访问授权单文件与作业目录，拒绝同目录兄弟文件、主机文件与外网。"""
    store_dir = tmp_path / "tenant_store"
    store_dir.mkdir()
    allowed_pq = store_dir / "allowed.parquet"
    forbidden_sibling_pq = store_dir / "other_tenant_or_file.parquet"
    pl.DataFrame({"k": ["a"], "v": [1.0]}).write_parquet(allowed_pq)
    pl.DataFrame({"k": ["secret"], "v": [999.0]}).write_parquet(forbidden_sibling_pq)

    with (
        OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=128), base_dir=tmp_path) as ws,
        ws.open_duckdb(allowed_files=[allowed_pq]) as con,
    ):
        assert con.execute(f"SELECT count(*) FROM read_parquet('{allowed_pq.as_posix()}')").fetchall() == [(1,)]
        # 1. 同目录未授权兄弟文件必须被拒绝
        with pytest.raises(duckdb.PermissionException):
            con.execute(f"SELECT * FROM read_parquet('{forbidden_sibling_pq.as_posix()}')").fetchall()
        # 2. 主机任意文件必须被拒绝
        with pytest.raises(duckdb.PermissionException):
            con.execute("SELECT * FROM read_csv('/etc/hosts')").fetchall()
        # 3. 外部网络地址必须被拒绝
        with pytest.raises(duckdb.PermissionException):
            con.execute("SELECT * FROM read_parquet('https://example.com/a.parquet')").fetchall()
        # 4. 尝试解锁配置必须被拒绝
        with pytest.raises(duckdb.InvalidInputException):
            con.execute("SET enable_external_access = true")


def test_local_excel_strictly_rejected_from_out_of_core_with_zero_disk_writes(tmp_path: Path) -> None:
    """反例 3（临时分析输入零落盘红线）：ExcelNode 与 scope_kind='local_excel' 严禁进入外存暂存目录。"""
    # 1. StagedSource 构造阶段直接拒绝 local_excel
    dummy_pq = tmp_path / "dummy.parquet"
    pl.DataFrame({"a": [1.0]}).write_parquet(dummy_pq)
    with pytest.raises(OutOfCoreError) as exc_src:
        StagedSource(
            source_id=uuid4(),
            name="temp_excel",
            format="parquet",
            paths=(dummy_pq,),
            schema={"a": pl.Float64()},
            measures=frozenset({"a"}),
            dimensions=(),
            scope_kind="local_excel",
        )
    assert exc_src.value.code == "local_excel_forbidden"

    # 2. 计划含 ExcelNode 时在外存执行入口立即拒绝，且作业目录内零文件写入
    excel_node = ExcelNode(
        type="excel",
        id="xl_1",
        config_version=1,
        config=ExcelConfig(columns={"brand": "dimension", "price": "measure"}),
    )
    plan = Plan(schema_version=2, nodes=[excel_node], edges=[])
    ws_base = tmp_path / "ooc_base"
    ws_base.mkdir()
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=64), base_dir=ws_base) as ws:
        with pytest.raises(OutOfCoreError) as exc_plan:
            execute_out_of_core_plan(plan, {}, ws, limits=_limits())
        assert exc_plan.value.code == "local_excel_forbidden"
        assert list(ws.inputs_dir.iterdir()) == []
        assert list(ws.spill_dir.iterdir()) == []
        assert list(ws.outputs_dir.iterdir()) == []
    assert list(ws_base.iterdir()) == []


def test_polars_lazy_scan_parquet_and_csv_streaming_parity(tmp_path: Path) -> None:
    """持久文件 Parquet 与 CSV 均支持 Polars 惰性扫描与流式外存执行，结果与 DuckDB 外存引擎一致。"""
    df = pl.DataFrame(
        {
            "brand": ["星辰", "星辰", "极光", "极光"],
            "price": [10.0, 30.0, 25.0, 35.0],
            ROW_DEPARTMENT: [_SCOPE_TAG] * 4,
        }
    )
    ds_id = uuid4()
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=2, max_temp_mb=128), base_dir=tmp_path) as ws:
        for fmt in ("parquet", "csv"):
            staged = _stage_df(
                ws,
                source_id=ds_id,
                name=f"src_{fmt}",
                df=df,
                measures=frozenset({"price"}),
                dimensions=("brand",),
                fmt=fmt,
            )
            lf = scan_staged_source_lazy(staged)
            assert isinstance(lf, pl.LazyFrame)
            with ws.polars_streaming_env():
                streamed = (
                    lf.group_by("brand")
                    .agg(pl.col("price").mean().alias("avg_price"))
                    .sort("brand")
                    .collect(engine="streaming")
                )
            assert streamed.to_dicts() == [
                {"brand": "星辰", "avg_price": 20.0},
                {"brand": "极光", "avg_price": 30.0},
            ]


def test_csv_preserves_leading_zeros_on_string_codes_without_auto_detect_merging(tmp_path: Path) -> None:
    """CSV 声明为字符串的数字编码（如 00123/0123/01/1）必须按 schema 严格读取，严禁丢前导零或合并分组。"""
    ds_id = uuid4()
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            AggregateNode(
                type="aggregate",
                id="agg",
                config_version=1,
                config=AggregateConfig(
                    groups=["store_code"],
                    measures=[
                        Measure(op="count", column=None, alias="cnt"),
                        Measure(op="sum", column="price", alias="total_price"),
                    ],
                ),
            ),
            SortNode(type="sort", id="srt", config_version=1, config=SortConfig(column="store_code", descending=False)),
        ],
        edges=[
            Edge(id="e1", source="src", source_port="output", target="agg", target_port="main", ordinal=0),
            Edge(id="e2", source="agg", source_port="output", target="srt", target_port="main", ordinal=0),
        ],
    )
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=128), base_dir=tmp_path) as ws:
        in_dir = ws.allocate_input_dir("csv_codes")
        csv_path = in_dir / "codes.csv"
        csv_path.write_text(
            f"store_code,price,{ROW_DEPARTMENT}\n"
            f"00123,10.0,{_SCOPE_TAG}\n"
            f"0123,20.0,{_SCOPE_TAG}\n"
            f"01,30.0,{_SCOPE_TAG}\n"
            f"1,40.0,{_SCOPE_TAG}\n",
            encoding="utf-8",
        )
        staged = StagedSource(
            source_id=ds_id,
            name="csv_codes",
            format="csv",
            paths=(csv_path,),
            schema={"store_code": pl.String(), "price": pl.Float64(), ROW_DEPARTMENT: pl.String()},
            measures=frozenset({"price"}),
            dimensions=("store_code",),
            scope_kind="business_scope",
            department_domain=_DOMAIN_A,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE_TAG}),
        )
        # DuckDB 外存路径：四个前导零编码不得被合并或丢零
        res = execute_out_of_core_plan(plan, {ds_id: staged}, ws, limits=_limits()).outputs[("srt", "output")].frame
        assert res.schema["store_code"] == pl.String
        assert res.to_dicts() == [
            {"store_code": "00123", "cnt": 1, "total_price": 10.0},
            {"store_code": "01", "cnt": 1, "total_price": 30.0},
            {"store_code": "0123", "cnt": 1, "total_price": 20.0},
            {"store_code": "1", "cnt": 1, "total_price": 40.0},
        ]
        # Polars 惰性扫描路径：同样保留全部前导零
        lazy_codes = (
            scan_staged_source_lazy(staged).sort("store_code").collect(engine="streaming")["store_code"].to_list()
        )
        assert lazy_codes == ["00123", "01", "0123", "1"]


def test_dataset_node_enforces_department_filtering_and_rejects_null_department(tmp_path: Path) -> None:
    """DatasetNode 必须在引擎内强制按 authorized_departments 裁剪行，不依赖调用方口头承诺，且拒绝空部门行。"""
    ds_id = uuid4()
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            AggregateNode(
                type="aggregate",
                id="agg",
                config_version=1,
                config=AggregateConfig(
                    groups=["brand"],
                    measures=[
                        Measure(op="count", column=None, alias="cnt"),
                        Measure(op="sum", column="price", alias="total_price"),
                    ],
                ),
            ),
        ],
        edges=[Edge(id="e1", source="src", source_port="output", target="agg", target_port="main", ordinal=0)],
    )
    mixed_dept_df = pl.DataFrame(
        {
            "brand": ["星辰", "星辰", "星辰"],
            "price": [10.0, 20.0, 9999.0],
            ROW_DEPARTMENT: ["dept_allowed", "dept_allowed", "dept_forbidden"],
        }
    )
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=128), base_dir=tmp_path) as ws:
        staged = _stage_df(
            ws,
            source_id=ds_id,
            name="dept_mixed",
            df=mixed_dept_df,
            measures=frozenset({"price"}),
            dimensions=("brand",),
            scope_kind="department_domain",
            authorized_departments=frozenset({"dept_allowed"}),
        )
        out = execute_out_of_core_plan(plan, {ds_id: staged}, ws, limits=_limits())
        assert out.outputs[("src", "output")].row_count == 2
        assert out.outputs[("agg", "output")].frame.to_dicts() == [{"brand": "星辰", "cnt": 2, "total_price": 30.0}]

        # 含 NULL 部门归属行时必须立即拒绝（missing_department）
        null_dept_df = pl.DataFrame(
            {"brand": ["星辰", "星辰"], "price": [10.0, 20.0], ROW_DEPARTMENT: ["dept_allowed", None]}
        )
        staged_null = _stage_df(
            ws,
            source_id=ds_id,
            name="dept_null",
            df=null_dept_df,
            measures=frozenset({"price"}),
            dimensions=("brand",),
            scope_kind="department_domain",
            authorized_departments=frozenset({"dept_allowed"}),
        )
        with pytest.raises(CombinationError) as exc:
            execute_out_of_core_plan(plan, {ds_id: staged_null}, ws, limits=_limits())
        assert exc.value.code == "missing_department"


def test_restricted_detail_never_exposed_and_row_limits_enforced(tmp_path: Path) -> None:
    """受限来源明细不外显（仅汇总可见）；非受限明细按样本截断；max_source_rows 与 max_output_rows 实际生效。"""
    ds_id = uuid4()
    df = pl.DataFrame(
        {
            "brand": [f"B{i % 4}" for i in range(60)],
            "price": [float(i + 1) for i in range(60)],
            ROW_DEPARTMENT: [_SCOPE_TAG] * 60,
        }
    )
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            AggregateNode(
                type="aggregate",
                id="agg",
                config_version=1,
                config=AggregateConfig(
                    groups=["brand"],
                    measures=[Measure(op="count", column=None, alias="cnt")],
                ),
            ),
        ],
        edges=[Edge(id="e1", source="src", source_port="output", target="agg", target_port="main", ordinal=0)],
    )

    # 1. 受限来源：即便请求 full_target_rows=True，未汇总明细端口也严禁外显任何行；下游汇总端口正常返回
    with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=128), base_dir=tmp_path) as ws:
        in_dir = ws.allocate_input_dir("restricted_src")
        pq = in_dir / "part_000000.parquet"
        df.write_parquet(pq)
        staged_restricted = StagedSource(
            source_id=ds_id,
            name="restricted_src",
            format="parquet",
            paths=(pq,),
            schema=dict(df.schema),
            measures=frozenset({"price"}),
            dimensions=("brand",),
            scope_kind="business_scope",
            department_domain=_DOMAIN_A,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE_TAG}),
            restricted=True,
        )
        res_detail = execute_out_of_core_plan(
            plan, {ds_id: staged_restricted}, ws, limits=_limits(), target="src", full_target_rows=True
        )
        src_out = res_detail.outputs[("src", "output")]
        assert src_out.schema_only is True
        assert src_out.restricted is True
        assert src_out.frame.height == 0
        assert src_out.frame.columns == ["brand", "price"]

        res_full = execute_out_of_core_plan(plan, {ds_id: staged_restricted}, ws, limits=_limits())
        assert res_full.outputs[("src", "output")].frame.height == 0
        assert res_full.outputs[("src", "output")].schema_only is True
        assert res_full.outputs[("agg", "output")].frame.height == 4
        assert res_full.outputs[("agg", "output")].schema_only is False

        # 2. 非受限 60 行明细在不设 full_target_rows 时按样本上限 50 截断，同时保留真实 row_count=60
        staged_normal = _stage_df(
            ws, source_id=ds_id, name="normal_60", df=df, measures=frozenset({"price"}), dimensions=("brand",)
        )
        res_normal = execute_out_of_core_plan(plan, {ds_id: staged_normal}, ws, limits=_limits())
        assert res_normal.outputs[("src", "output")].row_count == 60
        assert res_normal.outputs[("src", "output")].frame.height == 50

    # 3. OutOfCoreConfig.max_source_rows 实际生效（60 行 > max_source_rows=50 -> LimitExceeded）
    with OutOfCoreWorkspace(
        OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=128, max_source_rows=50), base_dir=tmp_path
    ) as ws:
        staged_over = _stage_df(
            ws, source_id=ds_id, name="over_src", df=df, measures=frozenset({"price"}), dimensions=("brand",)
        )
        with pytest.raises(LimitExceeded, match="输入超过行数上限"):
            execute_out_of_core_plan(plan, {ds_id: staged_over}, ws, limits=_limits(source_max_rows=1000))

    # 4. OutOfCoreConfig.max_output_rows 实际生效（4 组汇总 > max_output_rows=3 -> LimitExceeded）
    with OutOfCoreWorkspace(
        OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=128, max_output_rows=3), base_dir=tmp_path
    ) as ws:
        staged_agg_over = _stage_df(
            ws, source_id=ds_id, name="over_out", df=df, measures=frozenset({"price"}), dimensions=("brand",)
        )
        with pytest.raises(LimitExceeded, match="结果超过行数上限"):
            execute_out_of_core_plan(plan, {ds_id: staged_agg_over}, ws, limits=_limits(max_rows=1000))


def test_out_of_core_deduplicate_preserves_exact_processing_maintain_order(tmp_path: Path) -> None:
    """外存去重输出行顺序必须与 processing.py sort(..., nulls_last=True).unique(..., maintain_order=True) 逐行一致。"""
    df = pl.DataFrame(
        {
            "k": ["k3", "k1", "k2", "k1", "k4", "k2", "k4"],
            "rank_val": [None, 20.0, 20.0, 10.0, 50.0, 20.0, None],
            "tie": ["z", "b", "a", "a", "m", "c", "a"],
            ROW_DEPARTMENT: [_SCOPE_TAG] * 7,
        }
    )
    ds_id = uuid4()
    lim = _limits()
    for descending in (True, False):
        plan = Plan(
            schema_version=2,
            nodes=[
                DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
                DeduplicateNode(
                    type="deduplicate",
                    id="dedup",
                    config_version=1,
                    config=DeduplicateConfig(keys=["k"], order_by="rank_val", descending=descending),
                ),
            ],
            edges=[Edge(id="e1", source="src", source_port="output", target="dedup", target_port="main", ordinal=0)],
        )
        with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=128), base_dir=tmp_path) as ws:
            staged = _stage_df(
                ws, source_id=ds_id, name="ord_dedup", df=df, measures=frozenset({"rank_val"}), dimensions=("k", "tie")
            )
            ooc = execute_out_of_core_plan(plan, {ds_id: staged}, ws, limits=lim).outputs[("dedup", "output")].frame

        s0 = State(_in_memory_view(name="ord_dedup", df=df, measures=frozenset({"rank_val"}), dimensions=("k", "tie")))
        mem = step(plan.nodes[1], s0, {}, lim).visible(False)
        # 严格不额外排序直接比对逐行顺序完全一致
        assert ooc.equals(mem), f"descending={descending}:\nooc={ooc}\nmem={mem}"
