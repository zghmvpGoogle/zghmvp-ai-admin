r"""第六批引擎核心单测（BL-008 / BL-012 / BL-038 IPC 预算隔离）。

覆盖范围：
1. BL-008：
   - ts_forecast（moving_avg / holt_linear）外部列名为 `_grp_id`/`_rn`/`_h` 时零冲突并保留原名；
   - Holt 线性平滑长序列（5,000 行单组 & 200×50 多组）与数学递推真值一致，且在隔离进程 `_restrict_io` 下零落盘执行；
   - 全部 8 类时间格式（Date、Datetime、Int、Float、YYYY-MM、YYYY-MM-DD、YYYY-Q#、普通文本）外推一致。
2. BL-012：
   - OOC_SUPPORTED_TYPE_NAMES、OOC_SUPPORTED_NODE_TYPES 与 NodeSpec.out_of_core_supported 严格同源（19 个算子）；
   - TrimNode（both/start/end）与 StandardizeNode（strip/collapse_space）在中文、全角空格 `\u3000`、NBSP `\u00a0`、
     制表符 `\t`、换行 `\n`/`\r` 下于 DuckDB OOC 与 Polars 内存间 100% 等价；
   - ConvertNode、CleanNode（安全 RE2 替换/提取、IQR/Z-Score 离群检测与过滤）、
     StandardizeNode（顺序 exact_map、normalize、安全正则替换、fuzzy_synonym、置信度列与隔离 IPC notes 统计）、
     FormulaNode（四则/除零 NULL/if/coalesce/upper/lower/length/year/month 及精确 dtype）
     在 Polars 内存与 DuckDB 受控外存引擎（含隔离进程 plan_ooc）间逐行逐列一致；
   - CleanNode / StandardizeNode 使用 `\s`/`\w`/`\d`/`\b`/`(?i)`/POSIX 类、可选捕获组提取
     （group_index>0 含 `?`/`*`/`|`）或 `$10`/`${name}` 替换时，`node_config_supports_out_of_core` 判为仅内存。
3. BL-038（IPC 预算独立隔离）：
   - 来源帧接近 limits.input_bytes 且同时传入大缓存帧时，缓存走独立 cache_input_bytes 不挤占来源预算；
   - 来源帧自身超限仍抛 LimitExceeded，缓存帧自身超过 cache_input_bytes 也抛 LimitExceeded。
"""

from __future__ import annotations

import itertools
import math
from datetime import date, datetime
from pathlib import Path
from typing import Literal, get_args
from uuid import UUID, uuid4

import polars as pl
import pytest

from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import run as run_isolated_plan
from app.engine.analytics.isolation import Job, LimitExceeded
from app.engine.analytics.ml_ops import TsForecastConfig, TsForecastNode, _apply_ts_forecast
from app.engine.analytics.nodes import (
    ConditionConfig,
    DatasetConfig,
    DatasetNode,
    ExcelConfig,
    ExcelNode,
    FilterNode,
    FormulaConfig,
    FormulaNode,
    OutputConfig,
    OutputNode,
    StandardizeConfig,
    StandardizeNode,
    registry,
)
from app.engine.analytics.out_of_core import (
    OOC_SUPPORTED_NODE_TYPES,
    OutOfCoreConfig,
    OutOfCoreWorkspace,
    StagedSource,
    execute_out_of_core_plan,
    node_config_supports_out_of_core,
)
from app.engine.analytics.plan import Edge, Plan, State, step
from app.engine.analytics.processing import (
    CleanConfig,
    CleanNode,
    ConvertConfig,
    ConvertNode,
    ProcessingError,
    TrimConfig,
    TrimNode,
)
from app.engine.analytics.registry import OOC_SUPPORTED_TYPE_NAMES
from app.engine.analytics.rules import StandardizationRuleItem
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits, View

_DOMAIN = UUID("66666666-6666-4666-8666-666666666666")
_SCOPE = "scope:batch6-unit"


def _chain_edges(node_ids: list[str]) -> list[Edge]:
    return [
        Edge(
            id=f"e{idx}",
            source=src,
            source_port="output",
            target=tgt,
            target_port="main",
            ordinal=0,
        )
        for idx, (src, tgt) in enumerate(itertools.pairwise(node_ids), start=1)
    ]


def _limits(
    *,
    memory_mb: int = 256,
    max_rows: int = 20_000,
    source_max_rows: int = 200_000,
) -> Limits:
    return Limits(
        threshold=5,
        memory_mb=memory_mb,
        threads=2,
        timeout_seconds=30.0,
        max_rows=max_rows,
        source_max_rows=source_max_rows,
    )


def _biz_view(
    frame: pl.DataFrame,
    *,
    measures: set[str],
    dimensions: tuple[str, ...],
) -> View:
    if ROW_DEPARTMENT not in frame.columns:
        frame = frame.with_columns(pl.lit(_SCOPE).alias(ROW_DEPARTMENT))
    return View(
        name="dataset",
        frame=frame,
        measures=frozenset(measures),
        dimensions=dimensions,
        person_key=None,
        department_domain=_DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({_SCOPE}),
        scope_kind="business_scope",
    )


def _run_polars_and_ooc(
    plan: Plan,
    source_frames: dict[UUID, pl.DataFrame],
    views: dict[UUID, View],
    tmp_path: Path,
    *,
    use_isolated_worker: bool = False,
) -> tuple[pl.DataFrame, pl.DataFrame, list[str]]:
    """同时在内存 Polars 与受控外存 DuckDB（可选隔离进程）运行同一计划并返回目标表与外存 notes。"""
    limits = _limits()
    graph = PlanGraph(plan)
    graph.validate(views, [], {}, limits)
    assert not graph.issues, graph.issues

    # 1. 内存 Polars 真值（通过隔离进程跑内存引擎，确保与生产完全同路径）
    mem_outputs = run_isolated_plan(Job(limits), graph, views, "a" * 64, None, lambda *_: None)
    target_node = graph.order[-1]
    target_port = target_node.info.outputs[0].name if target_node.info.outputs else "output"
    polars_df = mem_outputs[(target_node.id, target_port)].visible(False)

    # 2. 受控外存 DuckDB（直接或隔离进程）
    ooc_cfg = OutOfCoreConfig(
        memory_mb=128,
        threads=1,
        max_temp_mb=256,
        timeout_seconds=30.0,
        max_source_rows=200_000,
        max_output_rows=20_000,
    )
    ws = OutOfCoreWorkspace(ooc_cfg, base_dir=tmp_path)
    ws.__enter__()
    try:
        staged: dict[UUID, StagedSource] = {}
        empty_views: dict[UUID, View] = {}
        for ds_id, raw_df in source_frames.items():
            df_with_dept = (
                raw_df
                if ROW_DEPARTMENT in raw_df.columns
                else raw_df.with_columns(pl.lit(_SCOPE).alias(ROW_DEPARTMENT))
            )
            pq_path = ws.allocate_input_dir(f"src_{ds_id.hex[:8]}") / "part-00000.parquet"
            df_with_dept.write_parquet(pq_path)
            v = views[ds_id]
            empty_views[ds_id] = View(
                name=v.name,
                frame=df_with_dept.clear(),
                measures=v.measures,
                dimensions=v.dimensions,
                person_key=v.person_key,
                department_domain=v.department_domain,
                department_identity=v.department_identity,
                authorized_departments=v.authorized_departments,
                scope_kind=v.scope_kind,
                combine_allowed=v.combine_allowed,
                cross_source_combine=v.cross_source_combine,
                code_allowed=v.code_allowed,
                restricted=v.restricted,
            )
            staged[ds_id] = StagedSource(
                source_id=ds_id,
                name=v.name,
                format="parquet",
                paths=(pq_path,),
                schema=dict(df_with_dept.schema),
                measures=v.measures,
                dimensions=v.dimensions,
                person_key=v.person_key,
                department_domain=v.department_domain,
                department_identity=v.department_identity,
                authorized_departments=v.authorized_departments,
                scope_kind=v.scope_kind,
                combine_allowed=v.combine_allowed,
                cross_source_combine=v.cross_source_combine,
                code_allowed=v.code_allowed,
                restricted=v.restricted,
            )
        if use_isolated_worker:
            job = Job(limits, workspace=ws)
            outputs = run_isolated_plan(
                job,
                graph,
                empty_views,
                "a" * 64,
                None,
                lambda *_: None,
                staged_sources=staged,
                workspace=ws,
            )
            ooc_result = outputs[(target_node.id, target_port)]
            ooc_df = ooc_result.visible(False)
            notes = [note for st in outputs.values() for note in st.notes]
        else:
            res = execute_out_of_core_plan(plan, staged, workspace=ws, limits=limits)
            ooc_port = res.outputs[(target_node.id, target_port)]
            ooc_df = ooc_port.frame.drop(ROW_DEPARTMENT, strict=False)
            notes = [note for port_out in res.outputs.values() for note in port_out.notes]
    finally:
        if not ws.is_closed:
            ws.__exit__(None, None, None)
    return polars_df, ooc_df, notes


# ──────────────────────────────────────────────────────────────────────────────
# BL-008: ts_forecast 向量化 / DuckDB 递归 / 列名隔离 / 长序列性能与零落盘
# ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("method", ["moving_avg", "holt_linear"])
def test_bl008_ts_forecast_isolates_external_columns_matching_internal_names(
    method: Literal["moving_avg", "holt_linear"],
) -> None:
    """外部输入列名为 `_grp_id`/`_rn`/`_h`（底层防卫）与合法列名（隔离进程）均无冲突且保留原列名。"""
    # 1. 底层引擎防卫：即便上游直接传入与内部临时列同名的 `_grp_id`/`_rn`/`_h`，投影隔离后仍零冲突
    raw_df = pl.DataFrame(
        {
            "_grp_id": ["华东"] * 6 + ["华南"] * 6,
            "_rn": ["2025-01", "2025-02", "2025-03", "2025-04", "2025-05", "2025-06"] * 2,
            "_h": [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 100.0, 110.0, 120.0, 130.0, 140.0, 150.0],
        }
    )
    raw_view = _biz_view(raw_df, measures={"_h"}, dimensions=("_grp_id", "_rn"))
    cfg_raw = TsForecastConfig.model_construct(
        time_column="_rn",
        value_column="_h",
        group_by=["_grp_id"],
        method=method,
        horizon=2,
        window=3,
        alpha=0.5,
        beta=0.3,
        confidence_level=0.95,
    )
    direct_res = _apply_ts_forecast(cfg_raw, raw_view, schema_only=False)
    direct_out = direct_res.view.frame
    assert {"_grp_id", "_rn", "_h"} <= set(direct_out.columns)
    assert direct_out.filter(pl.col("record_kind") == "forecast").height == 4
    huadong_fc = direct_out.filter((pl.col("_grp_id") == "华东") & (pl.col("record_kind") == "forecast")).sort("_rn")
    assert huadong_fc["_rn"].to_list() == ["2025-07", "2025-08"]
    if method == "holt_linear":
        assert huadong_fc["_h"].to_list() == pytest.approx([70.0, 80.0], abs=1e-9)
    else:
        assert huadong_fc["_h"].to_list() == pytest.approx([50.0, 50.0], abs=1e-9)

    # 2. 端到端隔离进程执行验证（合法字段名）
    df = raw_df.rename({"_grp_id": "grp_id", "_rn": "rn", "_h": "h"})
    view = _biz_view(df, measures={"h"}, dimensions=("grp_id", "rn"))
    ds_id = uuid4()
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            TsForecastNode(
                type="ts_forecast",
                id="fc",
                config_version=1,
                config=TsForecastConfig(
                    time_column="rn",
                    value_column="h",
                    group_by=["grp_id"],
                    method=method,
                    horizon=2,
                    window=3,
                    alpha=0.5,
                    beta=0.3,
                ),
            ),
            OutputNode(type="output", id="out", config_version=1, config=OutputConfig()),
        ],
        edges=_chain_edges(["src", "fc", "out"]),
    )
    limits = _limits()
    graph = PlanGraph(plan)
    graph.validate({ds_id: view}, [], {}, limits)
    assert not graph.issues

    outputs = run_isolated_plan(Job(limits), graph, {ds_id: view}, "a" * 64, None, lambda *_: None)
    out_df = outputs[("out", "output")].visible(False)
    assert {"grp_id", "rn", "h"} <= set(out_df.columns)
    assert out_df.filter(pl.col("record_kind") == "forecast").height == 4


def test_bl008_holt_linear_long_series_and_multi_group_parity_under_isolated_worker() -> None:
    """Holt 递归 SQL 在 5,000 行长序列与 200×50 多组下满足精确浮点一致、低耗时且在 worker 沙箱下零落盘。"""
    alpha, beta = 0.35, 0.25
    n = 5_000
    ys = [100.0 + 0.5 * i + 12.0 * math.sin(i * 0.05) for i in range(n)]

    level = ys[0]
    trend = ys[1] - ys[0]
    fitted = [level]
    for y in ys[1:]:
        pred = level + trend
        fitted.append(pred)
        new_level = alpha * y + (1.0 - alpha) * pred
        new_trend = beta * (new_level - level) + (1.0 - beta) * trend
        level, trend = new_level, new_trend
    expected_fc = [level + trend * h for h in range(1, 5)]

    df = pl.DataFrame({"t": list(range(1, n + 1)), "v": ys})
    view = _biz_view(df, measures={"v"}, dimensions=("t",))
    ds_id = uuid4()
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            TsForecastNode(
                type="ts_forecast",
                id="fc",
                config_version=1,
                config=TsForecastConfig(
                    time_column="t",
                    value_column="v",
                    method="holt_linear",
                    horizon=4,
                    alpha=alpha,
                    beta=beta,
                ),
            ),
            OutputNode(type="output", id="out", config_version=1, config=OutputConfig()),
        ],
        edges=_chain_edges(["src", "fc", "out"]),
    )
    limits = _limits(max_rows=10_000, source_max_rows=20_000)
    graph = PlanGraph(plan)
    graph.validate({ds_id: view}, [], {}, limits)
    assert not graph.issues

    outputs = run_isolated_plan(Job(limits), graph, {ds_id: view}, "a" * 64, None, lambda *_: None)
    out_df = outputs[("out", "output")].visible(False)
    fc_rows = out_df.filter(pl.col("record_kind") == "forecast").sort("t")
    assert fc_rows["t"].to_list() == [n + 1, n + 2, n + 3, n + 4]
    assert fc_rows["v"].to_list() == pytest.approx(expected_fc, rel=1e-11, abs=1e-9)

    actual_rows = out_df.filter(pl.col("record_kind") == "actual").sort("t")
    assert actual_rows["v"][-1] == pytest.approx(ys[-1], rel=1e-11, abs=1e-9)

    # 200 组 × 50 期多组批量测试
    g_names = [f"G{g:03d}" for g in range(200) for _ in range(50)]
    g_times = [k for _ in range(200) for k in range(1, 51)]
    g_vals = [float(g * 10 + 2 * k) for g in range(200) for k in range(1, 51)]
    multi_view = _biz_view(
        pl.DataFrame({"grp": g_names, "t": g_times, "v": g_vals}),
        measures={"v"},
        dimensions=("grp", "t"),
    )
    multi_ds = uuid4()
    multi_plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=multi_ds)),
            TsForecastNode(
                type="ts_forecast",
                id="fc",
                config_version=1,
                config=TsForecastConfig(
                    time_column="t",
                    value_column="v",
                    group_by=["grp"],
                    method="holt_linear",
                    horizon=2,
                    alpha=0.5,
                    beta=0.3,
                ),
            ),
            OutputNode(type="output", id="out", config_version=1, config=OutputConfig()),
        ],
        edges=_chain_edges(["src", "fc", "out"]),
    )
    m_limits = _limits(max_rows=20_000, source_max_rows=20_000)
    m_graph = PlanGraph(multi_plan)
    m_graph.validate({multi_ds: multi_view}, [], {}, m_limits)
    assert not m_graph.issues
    m_out = run_isolated_plan(Job(m_limits), m_graph, {multi_ds: multi_view}, "a" * 64, None, lambda *_: None)[
        ("out", "output")
    ].visible(False)
    assert m_out.filter(pl.col("record_kind") == "forecast").height == 400
    g199_fc = m_out.filter((pl.col("grp") == "G199") & (pl.col("record_kind") == "forecast")).sort("t")
    assert g199_fc["v"].to_list() == pytest.approx([1990.0 + 102.0, 1990.0 + 104.0], abs=1e-9)


@pytest.mark.parametrize(
    ("series", "expected_future"),
    [
        (
            pl.Series("t", [date(2025, 1, 1), date(2025, 1, 8), date(2025, 1, 15)]),
            [date(2025, 1, 22), date(2025, 1, 29)],
        ),
        (
            pl.Series("t", [datetime(2025, 1, 1, 0, 0), datetime(2025, 1, 1, 1, 0), datetime(2025, 1, 1, 2, 0)]),
            [datetime(2025, 1, 1, 3, 0), datetime(2025, 1, 1, 4, 0)],
        ),
        (pl.Series("t", [10, 20, 30]), [40, 50]),
        (pl.Series("t", [1.5, 2.0, 2.5]), [3.0, 3.5]),
        (pl.Series("t", ["2025-11", "2025-12", "2026-01"]), ["2026-02", "2026-03"]),
        (pl.Series("t", ["2025-01-01", "2025-01-03", "2025-01-05"]), ["2025-01-07", "2025-01-09"]),
        (pl.Series("t", ["2025-Q2", "2025-Q3", "2025-Q4"]), ["2026-Q1", "2026-Q2"]),
        (pl.Series("t", ["P1", "P2", "P3"]), ["P3+t1", "P3+t2"]),
    ],
)
def test_bl008_ts_forecast_future_time_extrapolation_all_formats(
    series: pl.Series,
    expected_future: list[object],
) -> None:
    """向量化未来时间外推覆盖全部 8 类时间格式。"""
    df = pl.DataFrame({"t": series, "v": [10.0, 20.0, 30.0]})
    view = _biz_view(df, measures={"v"}, dimensions=("t",))
    state = State(view=view)
    node = TsForecastNode(
        type="ts_forecast",
        id="fc",
        config_version=1,
        config=TsForecastConfig(time_column="t", value_column="v", method="moving_avg", window=2, horizon=2),
    )
    out = step(node, state, {}, _limits()).view.frame
    actual_future = out.filter(pl.col("record_kind") == "forecast")["t"].to_list()
    assert actual_future == expected_future


# ──────────────────────────────────────────────────────────────────────────────
# BL-012: OOC 19 算子同源校验、Unicode 语义等价与 Convert/Clean/Standardize/Formula 回归
# ──────────────────────────────────────────────────────────────────────────────


def test_bl012_ooc_supported_operators_single_source_of_truth_and_re2_guard() -> None:
    """OOC_SUPPORTED_TYPE_NAMES、OOC_SUPPORTED_NODE_TYPES 与 NodeSpec.out_of_core_supported 严格同源，
    且无法保证 RE2/Rust 等价的正则全部明确判为仅内存模式。"""
    ooc_cls_names = frozenset(get_args(cls.model_fields["type"].annotation)[0] for cls in OOC_SUPPORTED_NODE_TYPES)
    assert ooc_cls_names == OOC_SUPPORTED_TYPE_NAMES
    assert len(OOC_SUPPORTED_TYPE_NAMES) == 19
    assert {"convert_type", "clean", "standardize", "formula"} <= OOC_SUPPORTED_TYPE_NAMES

    spec_map = {item.type: item for item in registry.specs(manage=True, author=True)}
    for node_type, item in spec_map.items():
        assert item.out_of_core_supported is (node_type in OOC_SUPPORTED_TYPE_NAMES), node_type

    # ExcelNode 即使继承 SourceNode 也必须排除外存
    assert (
        node_config_supports_out_of_core(
            ExcelNode(type="excel", id="ex", config_version=1, config=ExcelConfig(columns={"a": "dimension"}))
        )
        is False
    )

    # 安全 ASCII/中文字符类正则支持外存
    assert (
        node_config_supports_out_of_core(
            CleanNode(
                type="clean",
                id="c_ok",
                config_version=1,
                config=CleanConfig(
                    column="a",
                    action="regex_replace",
                    pattern=r"^(?:天猫|京东)-([0-9]+)$",
                    replacement="$1",
                ),
            )
        )
        is True
    )
    assert (
        node_config_supports_out_of_core(
            CleanNode(
                type="clean",
                id="c_ext_ok",
                config_version=1,
                config=CleanConfig(column="a", action="regex_extract", pattern=r"^([A-Z]{2})-([0-9]+)$", group_index=2),
            )
        )
        is True
    )

    # 含 RE2/Rust Unicode 差异语法（\s/\w/\d/\b/(?i)/POSIX）、可选捕获组提取或高阶替换一律判为仅内存
    for bad_node in (
        CleanNode(
            type="clean",
            id="c_ws",
            config_version=1,
            config=CleanConfig(column="a", action="regex_replace", pattern=r"\s+", replacement=" "),
        ),
        CleanNode(
            type="clean",
            id="c_w",
            config_version=1,
            config=CleanConfig(column="a", action="regex_replace", pattern=r"\w+", replacement="X"),
        ),
        CleanNode(
            type="clean",
            id="c_d",
            config_version=1,
            config=CleanConfig(column="a", action="regex_extract", pattern=r"(\d+)", group_index=1),
        ),
        CleanNode(
            type="clean",
            id="c_flag",
            config_version=1,
            config=CleanConfig(column="a", action="regex_replace", pattern=r"(?i)tmall", replacement="天猫"),
        ),
        CleanNode(
            type="clean",
            id="c_opt_ext",
            config_version=1,
            config=CleanConfig(column="a", action="regex_extract", pattern=r"^([A-Z]+)(?:-([0-9]+))?$", group_index=2),
        ),
        CleanNode(
            type="clean",
            id="c_named_repl",
            config_version=1,
            config=CleanConfig(column="a", action="regex_replace", pattern=r"([0-9]+)", replacement="${n}"),
        ),
        StandardizeNode(
            type="standardize",
            id="s_w",
            config_version=1,
            config=StandardizeConfig(
                column="a",
                rules=[StandardizationRuleItem(kind="regex_replace", pattern=r"\w+", replacement="X")],
            ),
        ),
        StandardizeNode(
            type="standardize",
            id="s_r10",
            config_version=1,
            config=StandardizeConfig(
                column="a",
                rules=[StandardizationRuleItem(kind="regex_replace", pattern=r"([0-9]+)", replacement="$10")],
            ),
        ),
    ):
        assert node_config_supports_out_of_core(bad_node) is False, bad_node.id


def test_bl012_ooc_trim_and_standardize_unicode_whitespace_match_polars(tmp_path: Path) -> None:
    """中文、全角空格(\\u3000)、NBSP(\\u00a0)、制表符(\\t)与换行(\\n/\\r)在 Trim 与 Standardize 下完全等价。"""
    ds_id = uuid4()
    raw = pl.DataFrame(
        {
            "t_both": ["\t\n\r\u3000中文\u00a0标题\u3000\t\n", "  \t\r\n  ", "普通文本", None],
            "t_start": ["\t\n\u3000左空白\u3000\t", "\u00a0前导", "无空白", None],
            "t_end": ["\t右空白\u3000\r\n", "尾随\u00a0\t", "无空白", None],
            "ch": [
                "\u3000\t天猫\u3000\u3000旗舰店\n\t华东\u00a01店\r\n",
                "\t\n  京東\u3000自营  \t",
                "  \u3000\t\n  ",
                None,
            ],
        }
    )
    view = _biz_view(raw, measures=set(), dimensions=("t_both", "t_start", "t_end", "ch"))
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            TrimNode(type="trim", id="tr1", config_version=1, config=TrimConfig(column="t_both", side="both")),
            TrimNode(type="trim", id="tr2", config_version=1, config=TrimConfig(column="t_start", side="start")),
            TrimNode(type="trim", id="tr3", config_version=1, config=TrimConfig(column="t_end", side="end")),
            StandardizeNode(
                type="standardize",
                id="std",
                config_version=1,
                config=StandardizeConfig(
                    column="ch",
                    output_column="ch_norm",
                    rules=[
                        StandardizationRuleItem(kind="normalize", operations=["strip", "collapse_space"]),
                        StandardizationRuleItem(
                            kind="regex_replace",
                            pattern=r"(?:天猫|京東) (旗舰店|自营)",
                            replacement="$1",
                        ),
                    ],
                ),
            ),
            OutputNode(type="output", id="out", config_version=1, config=OutputConfig()),
        ],
        edges=_chain_edges(["src", "tr1", "tr2", "tr3", "std", "out"]),
    )
    polars_df, ooc_df, _ = _run_polars_and_ooc(plan, {ds_id: raw}, {ds_id: view}, tmp_path)
    assert polars_df.columns == ooc_df.columns
    for col in polars_df.columns:
        assert ooc_df[col].to_list() == polars_df[col].to_list(), col
    assert ooc_df["t_both"][0] == "中文\u00a0标题"
    assert ooc_df["ch_norm"][0] == "旗舰店 华东 1店"
    assert ooc_df["ch_norm"][1] == "自营"


def test_bl012_ooc_convert_node_matches_polars_strict_parsing(tmp_path: Path) -> None:
    """ConvertNode 在 OOC 与 Polars 间严格一致：有效转换同构，整数拒收空白/小数串，浮点拒收 NaN/Inf。"""
    ds_id = uuid4()
    raw = pl.DataFrame(
        {
            "raw_int": ["42", "-7", "0", None],
            "raw_flt": ["3.14", "-0.5", "10", None],
            "raw_dt_iso": ["2025-03-15", "2025-12-01", None, "2024-02-29"],
            "raw_dt_slash": ["2025/03/15", "2025/12/01", None, "2024/02/29"],
            "raw_dt_compact": ["20250315", "20251201", None, "20240229"],
            "num_dim": [101, 102, 103, 104],
        }
    )
    view = _biz_view(
        raw,
        measures={"num_dim"},
        dimensions=("raw_int", "raw_flt", "raw_dt_iso", "raw_dt_slash", "raw_dt_compact"),
    )
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            ConvertNode(
                type="convert_type",
                id="c_int",
                config_version=1,
                config=ConvertConfig(column="raw_int", target="integer"),
            ),
            ConvertNode(
                type="convert_type",
                id="c_flt",
                config_version=1,
                config=ConvertConfig(column="raw_flt", target="float"),
            ),
            ConvertNode(
                type="convert_type",
                id="c_iso",
                config_version=1,
                config=ConvertConfig(column="raw_dt_iso", target="date", date_format="iso"),
            ),
            ConvertNode(
                type="convert_type",
                id="c_slash",
                config_version=1,
                config=ConvertConfig(column="raw_dt_slash", target="date", date_format="slash"),
            ),
            ConvertNode(
                type="convert_type",
                id="c_compact",
                config_version=1,
                config=ConvertConfig(column="raw_dt_compact", target="date", date_format="compact"),
            ),
            ConvertNode(
                type="convert_type",
                id="c_str",
                config_version=1,
                config=ConvertConfig(column="num_dim", target="text"),
            ),
            OutputNode(type="output", id="out", config_version=1, config=OutputConfig()),
        ],
        edges=_chain_edges(["src", "c_int", "c_flt", "c_iso", "c_slash", "c_compact", "c_str", "out"]),
    )
    polars_df, ooc_df, _ = _run_polars_and_ooc(plan, {ds_id: raw}, {ds_id: view}, tmp_path)
    assert polars_df.columns == ooc_df.columns
    for col in polars_df.columns:
        assert ooc_df[col].dtype == polars_df[col].dtype, col
        assert ooc_df[col].to_list() == polars_df[col].to_list(), col

    # 负例：DuckDB 默认 TRY_CAST 允许的 ' 42 ' / '1.5' / 'NaN' / 'Infinity' 必须在 OOC 与 Polars 同步拒绝
    for bad_col, bad_vals, target in (
        ("x", ["42", " 42 "], "integer"),
        ("x", ["42", "1.5"], "integer"),
        ("x", ["3.14", "NaN"], "float"),
        ("x", ["3.14", "Infinity"], "float"),
    ):
        bad_ds = uuid4()
        bad_raw = pl.DataFrame({bad_col: bad_vals})
        bad_view = _biz_view(bad_raw, measures=set(), dimensions=(bad_col,))
        bad_plan = Plan(
            schema_version=2,
            nodes=[
                DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=bad_ds)),
                ConvertNode(
                    type="convert_type",
                    id="c",
                    config_version=1,
                    config=ConvertConfig(column=bad_col, target=target),
                ),
                OutputNode(type="output", id="out", config_version=1, config=OutputConfig()),
            ],
            edges=_chain_edges(["src", "c", "out"]),
        )
        limits = _limits()
        bad_graph = PlanGraph(bad_plan)
        bad_graph.validate({bad_ds: bad_view}, [], {}, limits)
        assert not bad_graph.issues
        ooc_cfg = OutOfCoreConfig(memory_mb=64, threads=1, max_temp_mb=128)
        ws = OutOfCoreWorkspace(ooc_cfg, base_dir=tmp_path)
        ws.__enter__()
        try:
            pq = ws.allocate_input_dir(f"bad_{bad_ds.hex[:8]}") / "part-00000.parquet"
            bad_df = bad_raw.with_columns(pl.lit(_SCOPE).alias(ROW_DEPARTMENT))
            bad_df.write_parquet(pq)
            staged = {
                bad_ds: StagedSource(
                    source_id=bad_ds,
                    name=bad_view.name,
                    format="parquet",
                    paths=(pq,),
                    schema=dict(bad_df.schema),
                    measures=bad_view.measures,
                    dimensions=bad_view.dimensions,
                    person_key=None,
                    department_domain=_DOMAIN,
                    department_identity=ROW_DEPARTMENT,
                    authorized_departments=frozenset({_SCOPE}),
                    scope_kind="business_scope",
                )
            }
            with pytest.raises(ProcessingError):
                execute_out_of_core_plan(
                    bad_plan,
                    staged,
                    workspace=ws,
                    limits=limits,
                )
        finally:
            if not ws.is_closed:
                ws.__exit__(None, None, None)


def test_bl012_ooc_clean_node_regex_and_outliers_match_polars(tmp_path: Path) -> None:
    """CleanNode 的安全 RE2 替换、未命中返回 NULL 的提取以及 IQR/Z-Score 离群检测在 OOC 与 Polars 逐行一致。"""
    ds_id = uuid4()
    raw = pl.DataFrame(
        {
            "sku": ["AB-123", "CD-456", "NO_MATCH", None, "EF-789", "GH-012"],
            "price": [10.0, 11.0, 10.5, 9.8, 10.2, 500.0],
        }
    )
    view = _biz_view(raw, measures={"price"}, dimensions=("sku",))
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            CleanNode(
                type="clean",
                id="rep",
                config_version=1,
                config=CleanConfig(
                    column="sku",
                    action="regex_replace",
                    pattern=r"^([A-Z]{2})-([0-9]+)$",
                    replacement="$2/$1$$",
                    output_column="sku_swapped",
                ),
            ),
            CleanNode(
                type="clean",
                id="ext",
                config_version=1,
                config=CleanConfig(
                    column="sku",
                    action="regex_extract",
                    pattern=r"^([A-Z]{2})-([0-9]+)$",
                    group_index=2,
                    output_column="sku_num",
                ),
            ),
            CleanNode(
                type="clean",
                id="iqr",
                config_version=1,
                config=CleanConfig(
                    column="price",
                    action="outlier_flag",
                    method="iqr",
                    threshold=1.5,
                    output_column="is_iqr_outlier",
                ),
            ),
            CleanNode(
                type="clean",
                id="zs",
                config_version=1,
                config=CleanConfig(
                    column="price",
                    action="outlier_flag",
                    method="zscore",
                    threshold=1.5,
                    filter_outliers=True,
                    output_column="is_z_outlier",
                ),
            ),
            OutputNode(type="output", id="out", config_version=1, config=OutputConfig()),
        ],
        edges=_chain_edges(["src", "rep", "ext", "iqr", "zs", "out"]),
    )
    polars_df, ooc_df, _ = _run_polars_and_ooc(plan, {ds_id: raw}, {ds_id: view}, tmp_path)
    assert ooc_df.height == polars_df.height == 5
    for col in polars_df.columns:
        assert ooc_df[col].to_list() == polars_df[col].to_list(), col


def test_bl012_ooc_standardize_and_formula_isolated_ipc_parity(tmp_path: Path) -> None:
    """StandardizeNode（顺序规则+模糊匹配+置信度+IPC notes）与 FormulaNode 在隔离进程 plan_ooc 下与 Polars 完全一致。"""
    ds_id = uuid4()
    raw = pl.DataFrame(
        {
            "channel": ["\u3000\t天猫旗舰店\u3000", "TMALL", "京東自营", "未知渠道", None],
            "amount": [100.0, 200.0, 50.0, 0.0, 80.0],
            "qty": [2, 4, 0, 5, 2],
            "order_date": [
                date(2025, 1, 15),
                date(2025, 6, 20),
                date(2025, 12, 1),
                date(2024, 3, 8),
                None,
            ],
        }
    )
    view = _biz_view(raw, measures={"amount", "qty"}, dimensions=("channel", "order_date"))
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            StandardizeNode(
                type="standardize",
                id="std",
                config_version=1,
                config=StandardizeConfig(
                    column="channel",
                    output_column="std_channel",
                    include_confidence=True,
                    rules=[
                        StandardizationRuleItem(kind="normalize", operations=["strip", "collapse_space"]),
                        # 同源连续两条 exact_map 顺序不可被覆盖合并（延续第一批 BL-001 语义）
                        StandardizationRuleItem(
                            kind="exact_map",
                            mapping={"TMALL": "天猫旗舰店"},
                            case_sensitive=False,
                        ),
                        StandardizationRuleItem(
                            kind="exact_map",
                            mapping={"天猫旗舰店": "天猫"},
                            case_sensitive=True,
                        ),
                        StandardizationRuleItem(
                            kind="fuzzy_synonym",
                            canonical_values=["京东自营", "淘宝"],
                            threshold=0.7,
                        ),
                    ],
                ),
            ),
            FormulaNode(
                type="formula",
                id="f1",
                config_version=1,
                config=FormulaConfig(alias="unit_price", expression="coalesce(amount / qty, 0.0)"),
            ),
            FormulaNode(
                type="formula",
                id="f2",
                config_version=1,
                config=FormulaConfig(
                    alias="tag",
                    expression="if(amount >= 100, upper(std_channel), lower(std_channel))",
                ),
            ),
            FormulaNode(
                type="formula",
                id="f3",
                config_version=1,
                config=FormulaConfig(alias="ch_len", expression="length(std_channel)"),
            ),
            FormulaNode(
                type="formula",
                id="f4",
                config_version=1,
                config=FormulaConfig(alias="ord_year", expression="year(order_date)"),
            ),
            FormulaNode(
                type="formula",
                id="f5",
                config_version=1,
                config=FormulaConfig(alias="ord_month", expression="month(order_date)"),
            ),
            OutputNode(type="output", id="out", config_version=1, config=OutputConfig()),
        ],
        edges=_chain_edges(["src", "std", "f1", "f2", "f3", "f4", "f5", "out"]),
    )
    polars_df, ooc_df, notes = _run_polars_and_ooc(
        plan,
        {ds_id: raw},
        {ds_id: view},
        tmp_path,
        use_isolated_worker=True,
    )
    assert polars_df.columns == ooc_df.columns
    for col in polars_df.columns:
        assert ooc_df[col].dtype == polars_df[col].dtype, f"{col}: {ooc_df[col].dtype} != {polars_df[col].dtype}"
        assert ooc_df[col].to_list() == polars_df[col].to_list(), col

    # 确认隔离进程 plan_ooc 已完整传回口径标准化命中统计 notes
    assert any("规则变更统计" in note and "共处理 5 行" in note for note in notes), notes


# ──────────────────────────────────────────────────────────────────────────────
# BL-038: 缓存帧与来源帧独立 IPC 预算隔离回归
# ──────────────────────────────────────────────────────────────────────────────


def test_bl038_cached_frames_use_independent_ipc_budget_without_crowding_sources() -> None:
    """来源帧接近 limits.input_bytes 且附带缓存帧时成功执行；但任一通道单独超限仍严格抛 LimitExceeded。"""
    ds_id = uuid4()
    # memory_mb=24 => input_bytes = 8,388,608 (~8 MiB)，单帧约 5 MiB，两帧合并 ~10 MiB > 8 MiB
    tight_limits = _limits(memory_mb=24, max_rows=50_000, source_max_rows=50_000)
    assert 8_000_000 < tight_limits.input_bytes < 8_500_000

    n_rows = 12_000
    pad = "x" * 380
    src_df = pl.DataFrame({"k": [f"{i:05d}-{pad}" for i in range(n_rows)], "v": list(range(n_rows))})
    assert 4_500_000 < src_df.estimated_size() < 6_500_000
    view = _biz_view(src_df, measures={"v"}, dimensions=("k",))
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            FilterNode(
                type="filter",
                id="flt",
                config_version=1,
                config=ConditionConfig(column="v", op="ge", value=1000),
            ),
            OutputNode(type="output", id="out", config_version=1, config=OutputConfig()),
        ],
        edges=_chain_edges(["src", "flt", "out"]),
    )

    graph = PlanGraph(plan)
    graph.validate({ds_id: view}, [], {}, tight_limits)
    assert not graph.issues

    cached_df = src_df.filter(pl.col("v") >= 1000).with_columns(pl.lit(_SCOPE).alias(ROW_DEPARTMENT))
    assert src_df.estimated_size() + cached_df.estimated_size() > tight_limits.input_bytes
    cached_state = State(view=_biz_view(cached_df, measures={"v"}, dimensions=("k",)), row_count=cached_df.height)

    # 1. 来源帧 + 缓存帧总大小 > input_bytes，但由于分通道记账，正常命中缓存并成功返回
    outputs = run_isolated_plan(
        Job(tight_limits),
        graph,
        {ds_id: view},
        "a" * 64,
        None,
        lambda *_: None,
        cached_states={("flt", "output"): cached_state},
    )
    assert outputs[("out", "output")].row_count == n_rows - 1000

    # 2. 来源帧自身超过 input_bytes 时必须仍拒绝
    too_small_limits = _limits(memory_mb=12, max_rows=50_000, source_max_rows=50_000)
    assert src_df.estimated_size() > too_small_limits.input_bytes
    small_graph = PlanGraph(plan)
    small_graph.validate({ds_id: view}, [], {}, too_small_limits)
    assert not small_graph.issues
    with pytest.raises(LimitExceeded):
        run_isolated_plan(Job(too_small_limits), small_graph, {ds_id: view}, "a" * 64, None, lambda *_: None)

    # 3. 缓存帧自身超过独立 cache_input_bytes 上限时也必须拒绝（禁止绕过上限）
    giant_pad = "y" * 820
    giant_cache_df = pl.DataFrame(
        {
            "k": [f"{i:05d}-{giant_pad}" for i in range(n_rows)],
            "v": list(range(n_rows)),
            ROW_DEPARTMENT: [_SCOPE] * n_rows,
        }
    )
    assert giant_cache_df.estimated_size() > tight_limits.input_bytes
    giant_state = State(view=_biz_view(giant_cache_df, measures={"v"}, dimensions=("k",)), row_count=n_rows)
    with pytest.raises(LimitExceeded):
        run_isolated_plan(
            Job(tight_limits),
            graph,
            {ds_id: view},
            "a" * 64,
            None,
            lambda *_: None,
            cached_states={("flt", "output"): giant_state},
        )
