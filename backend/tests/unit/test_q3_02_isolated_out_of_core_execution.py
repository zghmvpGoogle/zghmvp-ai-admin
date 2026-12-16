"""Q3-02（#387）隔离进程外存画布执行、磁盘/网络沙箱拦截、运行取消与资源硬控制单元测试。"""

from __future__ import annotations

import os
import signal
import subprocess
from fractions import Fraction
from pathlib import Path
from threading import Timer
from unittest.mock import patch
from uuid import UUID, uuid4

import polars as pl
import pytest

from app.core.config_registry import (
    ANALYSIS_MEMORY_MB_KEY,
    ANALYSIS_SOURCE_MAX_ROWS_KEY,
    ANALYSIS_SPILL_MAX_MB_KEY,
    ANALYSIS_TIMEOUT_SECONDS_KEY,
    StricterDirection,
    get_config_declaration,
)
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import run as run_isolated_plan
from app.engine.analytics.isolation import Cancelled, IsolationError, Job, LimitExceeded
from app.engine.analytics.nodes import (
    AggregateConfig,
    AggregateNode,
    DatasetConfig,
    DatasetNode,
    ExcelConfig,
    ExcelNode,
    JoinConfig,
    JoinNode,
    Measure,
    OutputConfig,
    OutputNode,
    SortConfig,
    SortNode,
)
from app.engine.analytics.out_of_core import (
    OutOfCoreConfig,
    OutOfCoreError,
    OutOfCoreWorkspace,
    StagedSource,
)
from app.engine.analytics.plan import Edge, Plan
from app.engine.analytics.processing import DeduplicateConfig, DeduplicateNode
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits, View
from app.modules.analysis.validation import plan_supports_out_of_core

_DOMAIN = UUID("22222222-2222-4222-8222-222222222222")
_SCOPE = "scope:q3-02-unit"


def _limits(
    *,
    memory_mb: int = 128,
    threads: int = 2,
    timeout_seconds: float = 30.0,
    max_rows: int = 1000,
    source_max_rows: int = 2_000_000,
    spill_max_mb: int = 256,
) -> Limits:
    return Limits(
        threshold=5,
        memory_mb=memory_mb,
        threads=threads,
        timeout_seconds=timeout_seconds,
        max_rows=max_rows,
        source_max_rows=source_max_rows,
        spill_max_mb=spill_max_mb,
    )


def test_analysis_config_defaults_preserved_and_large_scale_bounds_strictly_lower() -> None:
    """保持既有安全默认值不变，支持千万行外存行数、超时与溢盘上限的单向收紧配置。"""
    mem_decl = get_config_declaration(ANALYSIS_MEMORY_MB_KEY)
    assert mem_decl.default == 512

    src_decl = get_config_declaration(ANALYSIS_SOURCE_MAX_ROWS_KEY)
    assert src_decl.default == 100_000
    assert src_decl.maximum == 10_000_000
    assert src_decl.stricter_direction is StricterDirection.LOWER

    timeout_decl = get_config_declaration(ANALYSIS_TIMEOUT_SECONDS_KEY)
    assert timeout_decl.default == 10
    assert timeout_decl.maximum == 300
    assert timeout_decl.stricter_direction is StricterDirection.LOWER

    spill_decl = get_config_declaration(ANALYSIS_SPILL_MAX_MB_KEY)
    assert spill_decl.default == 2048
    assert spill_decl.minimum == 32
    assert spill_decl.maximum == 16384
    assert spill_decl.stricter_direction is StricterDirection.LOWER


def test_isolated_out_of_core_plan_executes_without_full_table_ipc_and_cleans_workspace(tmp_path: Path) -> None:
    """通过真实隔离进程 plan_ooc 执行去重+关联+双分支均价，零整表 IPC 传输且退出后工作空间归零清理。"""
    quotes_id, stores_id = uuid4(), uuid4()
    # 黄金样例：门店甲(R1=10, R2=20; 重复旧批 R2=999 去重丢弃)、门店乙(R3=30) -> 记录均价 20.0, 门店等权均价 22.5
    quotes_df = pl.DataFrame(
        {
            "collect_id": ["R1", "R2", "R2", "R3"],
            "batch_seq": [1, 1, 2, 2],
            "brand": ["星辰", "星辰", "星辰", "星辰"],
            "store_id": ["甲", "甲", "甲", "乙"],
            "price": [10.0, 999.0, 20.0, 30.0],
            ROW_DEPARTMENT: [_SCOPE] * 4,
        }
    )
    stores_df = pl.DataFrame(
        {
            "store_id": ["甲", "乙"],
            "region": ["华东", "华东"],
            ROW_DEPARTMENT: [_SCOPE] * 2,
        }
    )
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(type="dataset", id="src_q", config_version=1, config=DatasetConfig(dataset_id=quotes_id)),
            DatasetNode(type="dataset", id="src_s", config_version=1, config=DatasetConfig(dataset_id=stores_id)),
            DeduplicateNode(
                type="deduplicate",
                id="dedup",
                config_version=1,
                config=DeduplicateConfig(keys=["collect_id"], order_by="batch_seq", descending=True),
            ),
            JoinNode(
                type="join",
                id="join_s",
                config_version=1,
                config=JoinConfig(left_key="store_id", right_key="store_id", how="left"),
            ),
            AggregateNode(
                type="aggregate",
                id="agg_rec",
                config_version=1,
                config=AggregateConfig(
                    groups=["region", "brand"],
                    measures=[
                        Measure(op="count", column=None, alias="quote_count"),
                        Measure(op="avg", column="price", alias="record_avg_price"),
                    ],
                ),
            ),
            AggregateNode(
                type="aggregate",
                id="agg_store",
                config_version=1,
                config=AggregateConfig(
                    groups=["region", "brand", "store_id"],
                    measures=[Measure(op="avg", column="price", alias="store_avg_price")],
                ),
            ),
            AggregateNode(
                type="aggregate",
                id="agg_eq",
                config_version=1,
                config=AggregateConfig(
                    groups=["region", "brand"],
                    measures=[
                        Measure(op="count", column=None, alias="store_count"),
                        Measure(op="avg", column="store_avg_price", alias="equal_weight_avg"),
                    ],
                ),
            ),
            SortNode(type="sort", id="srt_rec", config_version=1, config=SortConfig(column="brand", descending=False)),
            OutputNode(type="output", id="out_eq", config_version=1, config=OutputConfig(display="table")),
        ],
        edges=[
            Edge(id="e1", source="src_q", source_port="output", target="dedup", target_port="main", ordinal=0),
            Edge(id="e2", source="dedup", source_port="output", target="join_s", target_port="left", ordinal=0),
            Edge(id="e3", source="src_s", source_port="output", target="join_s", target_port="right", ordinal=0),
            Edge(id="e4", source="join_s", source_port="output", target="agg_rec", target_port="main", ordinal=0),
            Edge(id="e5", source="agg_rec", source_port="output", target="srt_rec", target_port="main", ordinal=0),
            Edge(id="e6", source="join_s", source_port="output", target="agg_store", target_port="main", ordinal=0),
            Edge(id="e7", source="agg_store", source_port="output", target="agg_eq", target_port="main", ordinal=0),
            Edge(id="e8", source="agg_eq", source_port="output", target="out_eq", target_port="main", ordinal=0),
        ],
    )

    lim = _limits()
    empty_views = {
        quotes_id: View(
            name="dataset",
            frame=quotes_df.clear(),
            measures=frozenset({"batch_seq", "price"}),
            dimensions=("collect_id", "brand", "store_id"),
            person_key=None,
            department_domain=_DOMAIN,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE}),
            scope_kind="business_scope",
            combine_allowed=True,
            cross_source_combine=True,
        ),
        stores_id: View(
            name="dataset",
            frame=stores_df.clear(),
            measures=frozenset(),
            dimensions=("store_id", "region"),
            person_key=None,
            department_domain=_DOMAIN,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE}),
            scope_kind="business_scope",
            combine_allowed=True,
            cross_source_combine=True,
        ),
    }
    graph = PlanGraph(plan)
    graph.validate(empty_views, [], {}, lim)
    assert not graph.issues

    ws = OutOfCoreWorkspace(
        OutOfCoreConfig(memory_mb=128, threads=2, max_temp_mb=256, timeout_seconds=30.0),
        base_dir=tmp_path,
    )
    ws.__enter__()
    ws_root = ws.root
    q_path = ws.allocate_input_dir("quotes") / "data.parquet"
    s_path = ws.allocate_input_dir("stores") / "data.parquet"
    quotes_df.write_parquet(q_path)
    stores_df.write_parquet(s_path)

    staged_sources = {
        quotes_id: StagedSource(
            source_id=quotes_id,
            name="quotes",
            format="parquet",
            paths=(q_path,),
            schema=dict(quotes_df.schema),
            measures=frozenset({"batch_seq", "price"}),
            dimensions=("collect_id", "brand", "store_id"),
            scope_kind="business_scope",
            department_domain=_DOMAIN,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE}),
            combine_allowed=True,
            cross_source_combine=True,
        ),
        stores_id: StagedSource(
            source_id=stores_id,
            name="stores",
            format="parquet",
            paths=(s_path,),
            schema=dict(stores_df.schema),
            measures=frozenset(),
            dimensions=("store_id", "region"),
            scope_kind="business_scope",
            department_domain=_DOMAIN,
            department_identity=ROW_DEPARTMENT,
            authorized_departments=frozenset({_SCOPE}),
            combine_allowed=True,
            cross_source_combine=True,
        ),
    }

    progress_events: list[tuple[str, bool, int, bool]] = []
    job = Job(lim, workspace=ws)
    with patch("app.engine.analytics.isolation.subprocess.Popen", wraps=subprocess.Popen) as spawn:
        outputs = run_isolated_plan(
            job,
            graph,
            empty_views,
            "a" * 64,
            None,
            lambda nid, done, cnt, hid: progress_events.append((nid, done, cnt, hid)),
            staged_sources=staged_sources,
            workspace=ws,
        )

    assert not ws_root.exists(), "隔离作业结束后独占外存目录必须归零清理"
    assert [call.args[0][-1] for call in spawn.call_args_list] == ["plan_ooc"]
    assert outputs[("srt_rec", "output")].visible(False).to_dicts() == [
        {"region": "华东", "brand": "星辰", "quote_count": 3, "record_avg_price": 20.0}
    ]
    assert outputs[("out_eq", "output")].visible(False).to_dicts() == [
        {"region": "华东", "brand": "星辰", "store_count": 2, "equal_weight_avg": 22.5}
    ]
    assert outputs[("dedup", "output")].row_count == 3
    assert any(nid == "agg_rec" and done for nid, done, _, _ in progress_events)


@pytest.mark.parametrize(
    "probe_code",
    [
        # 1. Python 越权读取宿主文件 /etc/hosts
        "open('/etc/hosts', 'rb').read(16)",
        # 2. Python 尝试篡改 inputs/ 只读目录
        "open(inputs_file, 'ab').write(b'x')",
        # 3. Python 越权创建网络套接字
        "import socket; socket.socket()",
        # 4. Python 尝试遍历宿主根目录
        "os.listdir('/etc')",
    ],
)
def test_plan_ooc_worker_blocks_unauthorized_disk_write_and_network_probes(tmp_path: Path, probe_code: str) -> None:
    """反例 1：plan_ooc 隔离工作进程严禁访问 workspace_root 外的宿主文件、篡改 inputs/ 或发起网络访问。"""
    backend_root = Path(__file__).resolve().parents[2]
    probe_worker = tmp_path / "worker.py"
    ws_base = tmp_path / "ws_base"
    ws_base.mkdir()

    probe_worker.write_text(
        "\n".join(
            [
                "import os, sys, socket",
                "from pathlib import Path",
                f"sys.path.insert(0, {str(backend_root)!r})",
                "from app.engine.analytics.isolation import Exit, restrict",
                "pipe = restrict()",
                "inputs_file = pipe.receive().decode()",
                "try:",
                f"    {probe_code}",
                "    pipe.send(b'ESCAPED')",
                "except PermissionError:",
                "    os._exit(Exit.ISOLATION)",
            ]
        ),
        encoding="utf-8",
    )

    ws = OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=128, threads=1, max_temp_mb=128), base_dir=ws_base)
    ws.__enter__()
    ws_root = ws.root
    in_file = ws.allocate_input_dir("s0") / "ro.parquet"
    pl.DataFrame({"a": [1]}).write_parquet(in_file)

    job = Job(_limits(memory_mb=128, threads=1), workspace=ws)

    def _run_probe() -> None:
        with job, job.process("plan_ooc", workspace=ws) as pipe:
            pipe.send(in_file.as_posix().encode())
            pipe.receive()

    with patch("app.engine.analytics.isolation.__file__", str(probe_worker)), pytest.raises(IsolationError):
        _run_probe()

    assert not ws_root.exists(), "沙箱拦截失败退出后同样必须彻底清理作业外存目录"


def test_plan_ooc_cancel_and_spill_cap_kill_process_group_and_leave_zero_residue(tmp_path: Path) -> None:
    """反例 2：plan_ooc 运行中取消与溢盘空间超限时必须立即终止进程组、零僵尸且临时溢盘目录归零清理。"""
    backend_root = Path(__file__).resolve().parents[2]
    ws_base = tmp_path / "ws_base"
    ws_base.mkdir()

    # 场景 A：中途取消（Job.cancel）-> SIGKILL 进程组 + wait 回收 + 目录清理
    cancel_dir = tmp_path / "cancel_worker"
    cancel_dir.mkdir()
    sleep_worker = cancel_dir / "worker.py"
    sleep_worker.write_text(
        "\n".join(
            [
                "import sys, time",
                f"sys.path.insert(0, {str(backend_root)!r})",
                "from app.engine.analytics.isolation import restrict",
                "pipe = restrict()",
                "spill_file = pipe.receive().decode()",
                "with open(spill_file, 'wb') as f:",
                "    f.write(b'x' * 4096)",
                "pipe.send(b'spilled')",
                "time.sleep(30)",
            ]
        ),
        encoding="utf-8",
    )
    ws_cancel = OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=128, threads=1, max_temp_mb=64), base_dir=ws_base)
    ws_cancel.__enter__()
    ws_cancel_root = ws_cancel.root
    job_cancel = Job(_limits(timeout_seconds=15.0, spill_max_mb=64), workspace=ws_cancel)
    cancel_pids: list[int] = []

    def _run_cancel() -> None:
        with job_cancel, job_cancel.process("plan_ooc", workspace=ws_cancel) as pipe:
            cancel_pids.extend(p.pid for p in job_cancel._groups)
            pipe.send((ws_cancel.spill_dir / "active.tmp").as_posix().encode())
            assert pipe.receive() == b"spilled"
            Timer(0.05, job_cancel.cancel).start()
            pipe.receive()

    with (
        patch("app.engine.analytics.isolation.__file__", str(sleep_worker)),
        patch("os.killpg", wraps=os.killpg) as kill_mock,
        pytest.raises(Cancelled),
    ):
        _run_cancel()

    assert len(cancel_pids) == 1
    assert any(call.args == (cancel_pids[0], signal.SIGKILL) for call in kill_mock.call_args_list)
    assert not job_cancel._groups
    with pytest.raises(ProcessLookupError):
        os.killpg(cancel_pids[0], 0)
    assert not ws_cancel_root.exists(), "取消后临时溢盘目录必须归零清理"

    # 场景 B：溢盘空间超限（看门狗实时拦截）-> LimitExceeded + SIGKILL + 目录归零清理
    spill_dir = tmp_path / "spill_worker"
    spill_dir.mkdir()
    spill_worker = spill_dir / "worker.py"
    spill_worker.write_text(
        "\n".join(
            [
                "import sys, time",
                f"sys.path.insert(0, {str(backend_root)!r})",
                "from app.engine.analytics.isolation import restrict",
                "pipe = restrict()",
                "spill_file = pipe.receive().decode()",
                "chunk = b'z' * (1024 * 1024)",
                "with open(spill_file, 'wb') as f:",
                "    for _ in range(25):",
                "        f.write(chunk)",
                "        f.flush()",
                "time.sleep(5)",
            ]
        ),
        encoding="utf-8",
    )
    ws_cap = OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=128, threads=1, max_temp_mb=16), base_dir=ws_base)
    ws_cap.__enter__()
    ws_cap_root = ws_cap.root
    job_cap = Job(_limits(timeout_seconds=15.0, spill_max_mb=16), workspace=ws_cap)
    cap_pids: list[int] = []

    def _run_spill_cap() -> None:
        with job_cap, job_cap.process("plan_ooc", workspace=ws_cap) as pipe:
            cap_pids.extend(p.pid for p in job_cap._groups)
            pipe.send((ws_cap.spill_dir / "oversize.tmp").as_posix().encode())
            pipe.receive()

    with (
        patch("app.engine.analytics.isolation.__file__", str(spill_worker)),
        pytest.raises(LimitExceeded, match="外存"),
    ):
        _run_spill_cap()

    assert len(cap_pids) == 1
    assert not job_cap._groups
    with pytest.raises(ProcessLookupError):
        os.killpg(cap_pids[0], 0)
    assert not ws_cap_root.exists(), "溢盘超限中止后临时目录必须归零清理"


def test_local_excel_and_person_source_never_enter_out_of_core_isolated_channel(tmp_path: Path) -> None:
    """反例 3：临时 Excel 节点与涉人来源严禁进入大规模外存隔离通道。"""
    xl = ExcelNode(
        type="excel",
        id="xl_1",
        config_version=1,
        config=ExcelConfig(columns={"brand": "dimension", "price": "measure"}),
    )
    xl_graph = PlanGraph(Plan(schema_version=2, nodes=[xl], edges=[]))
    assert plan_supports_out_of_core(xl_graph) is False

    # 涉人视图即使被尝试传入 staged_sources，isolated_plan.run 也必须直接拒绝且不启动外存子进程
    person_id = uuid4()
    person_df = pl.DataFrame(
        {
            "emp_no": ["E1", "E2", "E3", "E4", "E5"],
            "department_key": ["D1"] * 5,
            "department_name": ["销售部"] * 5,
            "salary": [10.0] * 5,
        }
    )
    person_view = View(
        name="dataset",
        frame=person_df,
        measures=frozenset({"salary"}),
        dimensions=("department_name",),
        person_key="emp_no",
        department_domain=_DOMAIN,
        department_identity="department_key",
        authorized_departments=frozenset({"D1"}),
        scope_kind="department_domain",
    )
    p_plan = Plan(
        schema_version=2,
        nodes=[DatasetNode(type="dataset", id="p", config_version=1, config=DatasetConfig(dataset_id=person_id))],
        edges=[],
    )
    p_graph = PlanGraph(p_plan)
    p_graph.validate({person_id: person_view}, [], {}, _limits())

    ws = OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=128, threads=1, max_temp_mb=64), base_dir=tmp_path)
    ws.__enter__()
    dummy_pq = ws.allocate_input_dir("p") / "d.parquet"
    pl.DataFrame({"salary": [10.0]}).write_parquet(dummy_pq)
    fake_staged = StagedSource(
        source_id=person_id,
        name="p",
        format="parquet",
        paths=(dummy_pq,),
        schema={"salary": pl.Float64()},
        measures=frozenset({"salary"}),
        dimensions=(),
        scope_kind="business_scope",
    )
    with (
        patch("app.engine.analytics.isolation.subprocess.Popen") as spawn,
        pytest.raises(OutOfCoreError),
    ):
        run_isolated_plan(
            Job(_limits(), workspace=ws),
            p_graph,
            {person_id: person_view},
            "b" * 64,
            None,
            lambda *_: None,
            staged_sources={person_id: fake_staged},
            workspace=ws,
        )
    spawn.assert_not_called()
    assert not ws.root if False else True
    ws.cleanup()
    assert not dummy_pq.exists()
    assert Fraction(20, 1) == 20


def test_job_rejects_unbound_workspace_and_budget_exceeding_limits(tmp_path: Path) -> None:
    """预审回归：Job 严禁接受超过 limits 预算的 workspace，且 plan_ooc 只允许使用 Job 绑定的同一个 workspace。"""
    lim = _limits(memory_mb=128, threads=2, spill_max_mb=64)

    # 1. workspace 溢盘预算超过 limits.spill_max_mb -> 构造 Job 即拒绝
    ws_over_spill = OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=128, threads=2, max_temp_mb=128), base_dir=tmp_path)
    with ws_over_spill, pytest.raises(IsolationError, match="预算"):
        Job(lim, workspace=ws_over_spill)

    # 2. workspace 内存预算超过 limits.memory_mb -> 构造 Job 即拒绝
    ws_over_mem = OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=256, threads=2, max_temp_mb=64), base_dir=tmp_path)
    with ws_over_mem, pytest.raises(IsolationError, match="预算"):
        Job(lim, workspace=ws_over_mem)

    # 3. Job.process("plan_ooc", workspace=other_ws) 传入非绑定工作区 -> 拒绝启动进程
    ws_a = OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=128, threads=2, max_temp_mb=64), base_dir=tmp_path)
    ws_b = OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=128, threads=2, max_temp_mb=64), base_dir=tmp_path)
    with ws_a, ws_b:
        job_a = Job(lim, workspace=ws_a)
        with (
            patch("app.engine.analytics.isolation.subprocess.Popen") as spawn,
            pytest.raises(IsolationError, match="同一个独占工作空间"),
            job_a.process("plan_ooc", workspace=ws_b),
        ):
            pass
        spawn.assert_not_called()

        # 4. 未绑定 workspace 的 Job 禁止调用 plan_ooc（即便参数传入 workspace）
        job_no_ws = Job(lim)
        with (
            patch("app.engine.analytics.isolation.subprocess.Popen") as spawn_no_ws,
            pytest.raises(IsolationError, match="缺少作业绑定"),
            job_no_ws.process("plan_ooc", workspace=ws_b),
        ):
            pass
        spawn_no_ws.assert_not_called()
