"""第一阶段市场采集金标准合成样本与千万行容量基准工具（P1-03 / #310）。

不注册为 AI 工具：本模块仅用于开发验收测试、容量基线实测与离线运维脚本，不直接暴露为 AI 租户能力。
"""

import multiprocessing
import os
import platform
import resource
import signal
import sys
import time
from dataclasses import asdict, dataclass
from fractions import Fraction
from multiprocessing.synchronize import Event as MpEvent
from typing import Any, Literal

import polars as pl

from app.core.config_registry import (
    ANALYSIS_MEMORY_MB_KEY,
    ANALYSIS_SOURCE_MAX_ROWS_KEY,
    ANALYSIS_TIMEOUT_SECONDS_KEY,
    get_config_declaration,
)
from app.engine.analytics.nodes import LOCAL_EXCEL_DEPARTMENT, LOCAL_EXCEL_DOMAIN
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View

GOLDEN_SEED = 20261215
GOLDEN_CITY = "华东一城"
GOLDEN_BRAND = "星辰"
GOLDEN_MONTH = "2026-11"


@dataclass(frozen=True, slots=True)
class GoldenExpectation:
    """门店采集金标准可手工复算的已知真值（见 04-实施与验收.md）。"""

    deduplicated_rows: int = 3
    total_price: float = 60.0
    record_avg_price: float = 20.0
    store_avg_prices: tuple[tuple[str, float], ...] = (("甲", 15.0), ("乙", 30.0))
    equal_weight_store_avg_price: float = 22.5


@dataclass(frozen=True, slots=True)
class ScaleBenchmarkResult:
    """单档规模实测结果，全部字段均为真实观测与纯 Python Fraction 独立闭式真值核对。"""

    rows_input: int
    seed: int
    duplicate_rate: float
    row_width_columns: int
    estimated_bytes_per_row: float
    source_kind: Literal["memory_polars_lazy"]
    concurrency: str
    hardware: dict[str, Any]
    current_config_limits: dict[str, int]
    exceeds_current_source_row_limit: bool
    meets_current_limits: bool
    compliance_verdict: str
    deduplicated_rows: int
    expected_deduplicated_rows: int
    joined_matched_rows: int
    group_count: int
    record_avg_price: float
    expected_record_avg_price: float
    equal_weight_store_avg_price: float
    expected_equal_weight_store_avg_price: float
    truth_verified: bool
    timings_seconds: dict[str, float]
    peak_rss_mb: float
    spilled_to_disk: bool


@dataclass(frozen=True, slots=True)
class CancellationProbeResult:
    """独立子进程中途取消实测结果。"""

    rows_input: int
    cancelled_in_seconds: float
    terminated_cleanly: bool
    exit_code: int | None


def golden_market_batches(
    *,
    include_other_region: bool = False,
    include_collector: bool = True,
    reverse_columns: bool = False,
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """构造 04-实施与验收.md 规定的两批门店报价合成采集样本。

    Batch A: R1(甲, 10, 001), R2(甲, 20, 001)
    Batch B: R1(甲, 10, 001), R3(乙, 30, None)
    可选附加异地记录（华南二城）用于区域受限用户的越权隔离验收。
    """
    rows_a: dict[str, list[Any]] = {
        "batch": ["A", "A"],
        "city": [GOLDEN_CITY, GOLDEN_CITY],
        "brand": [GOLDEN_BRAND, GOLDEN_BRAND],
        "month": [GOLDEN_MONTH, GOLDEN_MONTH],
        "collect_id": ["R1", "R2"],
        "store": ["甲", "甲"],
        "price": [10.0, 20.0],
    }
    rows_b: dict[str, list[Any]] = {
        "batch": ["B", "B"],
        "city": [GOLDEN_CITY, GOLDEN_CITY],
        "brand": [GOLDEN_BRAND, GOLDEN_BRAND],
        "month": [GOLDEN_MONTH, GOLDEN_MONTH],
        "collect_id": ["R1", "R3"],
        "store": ["甲", "乙"],
        "price": [10.0, 30.0],
    }
    if include_collector:
        rows_a["collector_emp_no"] = ["001", "001"]
        rows_b["collector_emp_no"] = ["001", None]
    if include_other_region:
        rows_b["batch"].append("B")
        rows_b["city"].append("华南二城")
        rows_b["brand"].append(GOLDEN_BRAND)
        rows_b["month"].append(GOLDEN_MONTH)
        rows_b["collect_id"].append("R4")
        rows_b["store"].append("丙")
        rows_b["price"].append(90.0)
        if include_collector:
            rows_b["collector_emp_no"].append("002")

    frame_a = pl.DataFrame(rows_a)
    frame_b = pl.DataFrame(rows_b)
    if reverse_columns:
        cols = list(reversed(frame_a.columns))
        frame_a = frame_a.select(cols)
        frame_b = frame_b.select(cols)
    return frame_a, frame_b


def golden_edge_case_tables() -> dict[str, pl.DataFrame]:
    """构造 Q56 与跨源组合边界验收反例表（合成数据，不含任何真实人员信息）。"""
    return {
        "duplicate_name_departments": pl.DataFrame(
            {
                "department_id": ["dept-east-ops", "dept-south-ops"],
                "parent_department_name": ["华东大区", "华南大区"],
                "department_name": ["市场组", "市场组"],
            }
        ),
        "duplicate_name_employees": pl.DataFrame(
            {
                "employee_no": ["001", "009"],
                "display_name": ["张敏", "张敏"],
                "current_department_id": ["dept-east-ops", "dept-south-ops"],
            }
        ),
        "transferred_employee_records": pl.DataFrame(
            {
                "collect_id": ["T1", "T2"],
                "collector_emp_no": ["001", "001"],
                "recorded_department_name": ["旧华北大区", "华东大区"],
                "current_primary_department_name": ["华东大区", "华东大区"],
                "price": [18.0, 22.0],
            }
        ),
        "duplicate_right_key_lookup": pl.DataFrame(
            {
                "store": ["甲", "甲", "乙"],
                "channel": ["商超", "便利店", "商超"],
            }
        ),
        "cross_tenant_same_emp_no": pl.DataFrame(
            {
                "tenant_code": ["tenant_alpha", "tenant_beta"],
                "employee_no": ["001", "001"],
                "department_name": ["华东市场部", "竞品独立租户部"],
            }
        ),
    }


def compute_dual_branch_averages(batch_a: pl.DataFrame, batch_b: pl.DataFrame) -> dict[str, Any]:
    """使用纯 Polars Lazy 表达式计算去重后的双分支均价（记录均价 vs 门店等权均价）。"""
    aligned_cols = batch_a.columns
    combined = pl.concat([batch_a.lazy(), batch_b.lazy().select(aligned_cols)], how="vertical")
    deduped = combined.sort(["collect_id", "batch"]).unique(subset=["collect_id"], keep="first", maintain_order=True)
    record_stats = deduped.select(
        pl.len().alias("deduplicated_rows"),
        pl.col("price").sum().alias("total_price"),
        pl.col("price").mean().alias("record_avg_price"),
    ).collect()
    store_branch = (
        deduped.group_by("store")
        .agg(pl.col("price").mean().alias("store_avg_price"), pl.len().alias("store_records"))
        .sort("store")
        .collect()
    )
    equal_weight = store_branch.lazy().select(pl.col("store_avg_price").mean().alias("equal_weight_avg")).collect()
    return {
        "deduplicated_rows": int(record_stats["deduplicated_rows"][0]),
        "total_price": float(record_stats["total_price"][0]),
        "record_avg_price": float(record_stats["record_avg_price"][0]),
        "store_avg_prices": tuple(
            (str(store), float(avg))
            for store, avg in zip(
                store_branch["store"].to_list(),
                store_branch["store_avg_price"].to_list(),
                strict=True,
            )
        ),
        "equal_weight_store_avg_price": float(equal_weight["equal_weight_avg"][0]),
    }


def golden_excel_view(frame: pl.DataFrame, *, name: str = "dataset") -> View:
    """将无部门本地采集表封装为当前分析引擎可执行的本地域 View（供引擎端到端金标准测试复用）。"""
    dims = tuple(col for col, dtype in frame.schema.items() if not dtype.is_numeric())
    measures = frozenset(col for col, dtype in frame.schema.items() if dtype.is_numeric())
    tagged = frame.with_columns(pl.lit(LOCAL_EXCEL_DEPARTMENT, dtype=pl.String).alias(ROW_DEPARTMENT))
    return View(
        name=name,
        frame=tagged,
        person_key=None,
        dimensions=dims,
        measures=measures,
        department_domain=LOCAL_EXCEL_DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({LOCAL_EXCEL_DEPARTMENT}),
    )


def _current_rss_mb() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS 返回字节，Linux 返回 KiB。
    divisor = (1024 * 1024) if sys.platform == "darwin" else 1024
    return round(usage / divisor, 2)


def _hardware_snapshot() -> dict[str, Any]:
    return {
        "os": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "python_version": platform.python_version(),
        "polars_version": pl.__version__,
    }


def _current_analysis_config_limits() -> dict[str, int]:
    limits: dict[str, int] = {}
    for key in (ANALYSIS_SOURCE_MAX_ROWS_KEY, ANALYSIS_MEMORY_MB_KEY, ANALYSIS_TIMEOUT_SECONDS_KEY):
        decl = get_config_declaration(key)
        assert isinstance(decl.default, int)
        limits[f"{key}.default"] = decl.default
        if decl.maximum is not None:
            limits[f"{key}.max"] = int(decl.maximum)
    return limits


def _closed_form_scale_truth(
    unique_rows: int,
    *,
    seed: int,
    store_count: int,
) -> dict[str, float | int]:
    """不依赖 Polars，仅用纯 Python 整数与 Fraction 精确闭式复算偏斜样本真值。

    样本生成规则：
    - 对唯一编号 k ∈ [0, unique_rows)，令 slot = k % 3，group_idx = k // 3，seed_offset = seed % 7；
    - half_stores = max(store_count // 2, 1)，upper_stores = max(store_count - half_stores, 1)；
    - slot ∈ {0, 1}：落入低价高频门店 low_store = (group_idx * 2 + slot + seed_offset) % half_stores，
      价格 = 12.0 + (group_idx % 4) * 0.5；
    - slot == 2：落入高价低频门店 high_store = half_stores + (group_idx + seed_offset) % upper_stores，
      价格 = 30.0 + (group_idx % 4) * 0.5。
    """
    half_stores = max(store_count // 2, 1)
    upper_stores = max(store_count - half_stores, 1)
    seed_offset = seed % 7

    full_triplets, rem = divmod(unique_rows, 3)
    n0 = full_triplets + (1 if rem >= 1 else 0)
    n1 = full_triplets + (1 if rem >= 2 else 0)
    n2 = full_triplets

    def _cycle_sum(count: int) -> int:
        blocks, tail = divmod(count, 4)
        return blocks * 6 + (tail * (tail - 1) // 2)

    # 1. 精确总价与记录均价（O(1) Fraction）
    total_price = (
        Fraction(12) * (n0 + n1)
        + Fraction(30) * n2
        + Fraction(1, 2) * (_cycle_sum(n0) + _cycle_sum(n1) + _cycle_sum(n2))
    )
    record_avg = total_price / Fraction(unique_rows)

    # 2. 按 (store_id, cycle) 周期精确累计各门店总价与记录数（O(store_count) Fraction）
    store_sum: dict[int, Fraction] = {}
    store_cnt: dict[int, int] = {}

    period_low = 4 * half_stores
    for j in range(period_low):
        price = Fraction(24 + (j % 4), 2)
        if j < n0:
            cnt0 = (n0 - 1 - j) // period_low + 1
            s0 = (2 * j + seed_offset) % half_stores
            store_sum[s0] = store_sum.get(s0, Fraction(0)) + price * cnt0
            store_cnt[s0] = store_cnt.get(s0, 0) + cnt0
        if j < n1:
            cnt1 = (n1 - 1 - j) // period_low + 1
            s1 = (2 * j + 1 + seed_offset) % half_stores
            store_sum[s1] = store_sum.get(s1, Fraction(0)) + price * cnt1
            store_cnt[s1] = store_cnt.get(s1, 0) + cnt1

    period_high = 4 * upper_stores
    for j in range(period_high):
        if j < n2:
            cnt2 = (n2 - 1 - j) // period_high + 1
            s2 = half_stores + ((j + seed_offset) % upper_stores)
            price = Fraction(60 + (j % 4), 2)
            store_sum[s2] = store_sum.get(s2, Fraction(0)) + price * cnt2
            store_cnt[s2] = store_cnt.get(s2, 0) + cnt2

    active_stores = len(store_cnt)
    equal_weight_avg = sum(
        (store_sum[s] / Fraction(store_cnt[s]) for s in store_cnt),
        start=Fraction(0),
    ) / Fraction(active_stores)

    return {
        "deduplicated_rows": unique_rows,
        "record_avg_price": float(record_avg),
        "equal_weight_store_avg_price": float(equal_weight_avg),
    }


def generate_market_scale_frames(
    rows_input: int,
    *,
    seed: int = GOLDEN_SEED,
    duplicate_rate: float = 0.2,
    store_count: int = 1000,
) -> tuple[pl.DataFrame, pl.DataFrame, dict[str, float | int]]:
    """纯 Polars 向量化生成大规模合成市场采集表与唯一门店维表，并给出独立闭式 Fraction 真值。

    生成规则：
    - 前 `unique_rows` 条采集编号为 `0 .. unique_rows-1`，后续 `dup_rows` 条复用前 `dup_rows` 条采集编号；
    - 偏斜门店分布（3 条一组）：`slot = collect_id % 3`，`group_idx = collect_id // 3`：
      - `slot < 2` 落入低价高频组（前一半门店），价格为 `12.0 + (group_idx % 4) * 0.5`；
      - `slot == 2` 落入高价低频组（后一半门店），价格为 `30.0 + (group_idx % 4) * 0.5`；
    - 预期真值由 `_closed_form_scale_truth` 以纯 Python `Fraction` 独立闭式计算，不经过 Polars 分组。
    """
    if rows_input < 10:
        raise ValueError("rows_input 至少为 10")
    if not (0.0 <= duplicate_rate < 0.9):
        raise ValueError("duplicate_rate 必须在 [0.0, 0.9) 范围内")
    if store_count < 1:
        raise ValueError("store_count 必须为正整数")

    dup_rows = int(rows_input * duplicate_rate)
    unique_rows = rows_input - dup_rows
    if dup_rows > unique_rows:
        dup_rows = unique_rows
        unique_rows = rows_input - dup_rows

    # 向量化构造唯一批次与重复批次，避免任何 Python 逐行循环。
    unique_ids = pl.int_range(0, unique_rows, eager=True, dtype=pl.Int64)
    dup_ids = pl.int_range(0, dup_rows, eager=True, dtype=pl.Int64)
    all_ids = pl.concat([unique_ids, dup_ids])
    batch_col = pl.concat(
        [
            pl.repeat("A", unique_rows, eager=True, dtype=pl.String),
            pl.repeat("B", dup_rows, eager=True, dtype=pl.String),
        ]
    )
    # 构造偏斜门店分布（3 条一组：2 条落入低价高频组、1 条落入高价低频组），
    # 保证记录均价与门店等权均价显式不等，且具备确定闭式解析真值。
    half_stores = max(store_count // 2, 1)
    upper_stores = max(store_count - half_stores, 1)
    seed_offset = seed % 7
    cid = pl.col("collect_id")
    slot = cid % 3
    group_idx = cid // 3
    low_store = ((group_idx * 2 + slot + seed_offset) % half_stores).cast(pl.Int32)
    high_store = (half_stores + ((group_idx + seed_offset) % upper_stores)).cast(pl.Int32)
    store_expr = pl.when(slot < 2).then(low_store).otherwise(high_store).alias("store_id")
    cycle_idx = (group_idx % 4).cast(pl.Float64)
    price_expr = pl.when(slot == 2).then(30.0 + cycle_idx * 0.5).otherwise(12.0 + cycle_idx * 0.5).alias("price")

    facts = (
        pl.DataFrame({"collect_id": all_ids, "batch": batch_col})
        .lazy()
        .with_columns(store_expr, price_expr, ((cid % 5) + 1).cast(pl.Int16).alias("qty"))
        .with_columns(
            (pl.col("store_id") % 10).cast(pl.Int16).alias("city_code"),
            (pl.col("store_id") % 5).cast(pl.Int16).alias("brand_code"),
        )
        .select("collect_id", "batch", "store_id", "city_code", "brand_code", "price", "qty")
        .collect()
    )

    stores = pl.DataFrame(
        {
            "store_id": pl.int_range(0, store_count, eager=True, dtype=pl.Int32),
            "region_group": (pl.int_range(0, store_count, eager=True, dtype=pl.Int32) % 4).cast(pl.Int8),
            "tier": (pl.int_range(0, store_count, eager=True, dtype=pl.Int32) % 3).cast(pl.Int8),
        }
    )

    expected = _closed_form_scale_truth(unique_rows, seed=seed, store_count=store_count)
    return facts, stores, expected


def run_market_scale_benchmark(
    rows_input: int,
    *,
    seed: int = GOLDEN_SEED,
    duplicate_rate: float = 0.2,
    store_count: int = 1000,
) -> ScaleBenchmarkResult:
    """运行可重复的去重、唯一键左关联、分组汇总与双分支均价容量基准并核对闭式真值。"""
    t0 = time.perf_counter()
    facts, stores, expected = generate_market_scale_frames(
        rows_input,
        seed=seed,
        duplicate_rate=duplicate_rate,
        store_count=store_count,
    )
    t_gen = time.perf_counter() - t0
    est_bytes_per_row = round(facts.estimated_size("b") / max(rows_input, 1), 2)

    # 1. 去重（按 collect_id，同键取 A 批首行）
    t1 = time.perf_counter()
    deduped = facts.lazy().unique(subset=["collect_id"], keep="first")
    # 2. 唯一键左关联门店维表（验证 m:1 唯一键不增行）
    joined = deduped.join(stores.lazy(), on="store_id", how="left", validate="m:1")
    # 在单次 materialize 上同时复用去重+关联结果做双分支汇总，测量各阶段耗时
    materialized = joined.collect()
    t_dedup_join = time.perf_counter() - t1

    # 3. 分支一：按记录均价 + 区域分组统计
    t2 = time.perf_counter()
    record_agg = (
        materialized.lazy()
        .select(
            pl.len().alias("rows"),
            pl.col("region_group").is_not_null().sum().alias("matched_rows"),
            pl.col("price").mean().alias("record_avg_price"),
        )
        .collect()
    )
    grouped_regions = (
        materialized.lazy()
        .group_by(["region_group", "brand_code"])
        .agg(pl.col("price").mean().alias("avg_price"), pl.len().alias("cnt"))
        .collect()
    )
    t_branch_record = time.perf_counter() - t2

    # 4. 分支二：先按门店求均价，再按门店等权平均
    t3 = time.perf_counter()
    equal_weight_agg = (
        materialized.lazy()
        .group_by("store_id")
        .agg(pl.col("price").mean().alias("store_avg_price"))
        .select(pl.col("store_avg_price").mean().alias("equal_weight_avg"))
        .collect()
    )
    t_branch_store = time.perf_counter() - t3

    dedup_rows = int(record_agg["rows"][0])
    matched_rows = int(record_agg["matched_rows"][0])
    record_avg = float(record_agg["record_avg_price"][0])
    equal_avg = float(equal_weight_agg["equal_weight_avg"][0])

    exp_dedup = int(expected["deduplicated_rows"])
    exp_rec = float(expected["record_avg_price"])
    exp_eq = float(expected["equal_weight_store_avg_price"])
    verified = (
        dedup_rows == exp_dedup
        and matched_rows == exp_dedup
        and abs(record_avg - exp_rec) < 1e-9
        and abs(equal_avg - exp_eq) < 1e-9
    )

    limits = _current_analysis_config_limits()
    peak_rss = _current_rss_mb()
    exceeds_rows = rows_input > limits[f"{ANALYSIS_SOURCE_MAX_ROWS_KEY}.max"]
    exceeds_mem_default = peak_rss > limits[f"{ANALYSIS_MEMORY_MB_KEY}.default"]
    exceeds_mem_max = peak_rss > limits[f"{ANALYSIS_MEMORY_MB_KEY}.max"]
    meets_limits = not (exceeds_rows or exceeds_mem_default or exceeds_mem_max)
    verdict = (
        "达标（在现行配置上限内并通过独立闭式真值核对）"
        if meets_limits and verified
        else "未达标（超出现行配置上限，且在隔离执行外纯内存观测，仅作容量摸底）"
        if verified
        else "未达标（真值核对失败）"
    )
    return ScaleBenchmarkResult(
        rows_input=rows_input,
        seed=seed,
        duplicate_rate=duplicate_rate,
        row_width_columns=len(facts.columns),
        estimated_bytes_per_row=est_bytes_per_row,
        source_kind="memory_polars_lazy",
        concurrency="single_process_single_task (1)",
        hardware=_hardware_snapshot(),
        current_config_limits=limits,
        exceeds_current_source_row_limit=exceeds_rows,
        meets_current_limits=meets_limits,
        compliance_verdict=verdict,
        deduplicated_rows=dedup_rows,
        expected_deduplicated_rows=exp_dedup,
        joined_matched_rows=matched_rows,
        group_count=grouped_regions.height,
        record_avg_price=round(record_avg, 9),
        expected_record_avg_price=round(exp_rec, 9),
        equal_weight_store_avg_price=round(equal_avg, 9),
        expected_equal_weight_store_avg_price=round(exp_eq, 9),
        truth_verified=verified,
        timings_seconds={
            "generate": round(t_gen, 4),
            "dedup_and_join": round(t_dedup_join, 4),
            "record_branch_and_groupby": round(t_branch_record, 4),
            "store_equal_weight_branch": round(t_branch_store, 4),
            "compute_total": round(t_dedup_join + t_branch_record + t_branch_store, 4),
        },
        peak_rss_mb=peak_rss,
        spilled_to_disk=False,
    )


def _cancellation_worker(rows_input: int, ready_event: MpEvent) -> None:
    """独立子进程工作函数：通知就绪后持续执行大规模分组计算直至收到取消信号。"""
    facts, stores, _ = generate_market_scale_frames(rows_input)
    ready_event.set()
    # 循环执行真实 Polars 计算直到被外部取消信号终止，模拟长耗时分析任务。
    while True:
        _ = (
            facts.lazy()
            .unique(subset=["collect_id"], keep="first")
            .join(stores.lazy(), on="store_id", how="left", validate="m:1")
            .group_by("store_id")
            .agg(pl.col("price").mean())
            .collect()
        )


def run_cancellation_probe(rows_input: int = 200_000, *, wait_ready_seconds: float = 15.0) -> CancellationProbeResult:
    """在独立 spawn 子进程中验证大规模分析计算的中途可取消性。"""
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    proc = ctx.Process(target=_cancellation_worker, args=(rows_input, ready))
    proc.start()
    try:
        if not ready.wait(timeout=wait_ready_seconds):
            proc.kill()
            proc.join(timeout=5.0)
            raise RuntimeError("取消探针子进程启动超时")
        t_cancel = time.perf_counter()
        if proc.pid is not None:
            os.kill(proc.pid, signal.SIGTERM)
        proc.join(timeout=5.0)
        elapsed = time.perf_counter() - t_cancel
        clean = not proc.is_alive()
        if not clean:
            proc.kill()
            proc.join(timeout=5.0)
        return CancellationProbeResult(
            rows_input=rows_input,
            cancelled_in_seconds=round(elapsed, 4),
            terminated_cleanly=clean,
            exit_code=proc.exitcode,
        )
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join(timeout=5.0)


def benchmark_result_to_dict(result: ScaleBenchmarkResult | CancellationProbeResult) -> dict[str, Any]:
    return asdict(result)
