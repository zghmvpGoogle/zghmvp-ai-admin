"""真实管道、命令行、组回收和父进程释放检查。"""

import io
import os
import resource
import signal
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from threading import Timer
from unittest.mock import Mock, patch
from uuid import uuid4

import polars as pl
import pytest

from app.auth import TenantContext
from app.core.config_registry import ANALYSIS_MEMORY_MB_KEY, get_config_declaration
from app.core.errors import AppError, ErrorCode
from app.engine.analytics.isolated_plan import Release, run
from app.engine.analytics.isolation import (
    Cancelled,
    Exit,
    IsolationError,
    Job,
    LimitExceeded,
    Pipe,
    WorkerCrashed,
    _reserve_thread_stack,
)
from app.engine.analytics.plan import step
from app.modules.analysis.validation import _input
from tests.unit.test_analysis_graph import ROOT, check, link
from tests.unit.test_analysis_plan import AGG, LIMITS, PY, SQL, source


@pytest.mark.parametrize(
    ("hard", "reserved", "cap"), [(resource.RLIM_INFINITY, 8, 8), (16 * 1024**2, 16, 8), (4 * 1024**2, 4, 4)]
)
def test_stack_reservation_matches_limit(hard: int, reserved: int, cap: int) -> None:
    with patch.object(resource, "getrlimit", return_value=(hard, hard)), patch.object(resource, "setrlimit") as limit:
        assert _reserve_thread_stack() == reserved * 1024**2
        limit.assert_called_once_with(resource.RLIMIT_STACK, (cap * 1024**2, cap * 1024**2))


def test_worker_reserves_inherited_large_stack() -> None:
    original = resource.getrlimit(resource.RLIMIT_STACK)
    inherited = 16 * 1024**2
    if original[1] != resource.RLIM_INFINITY and original[1] < inherited:
        pytest.skip("宿主栈硬限制不足 16 MiB")
    try:
        resource.setrlimit(resource.RLIMIT_STACK, (inherited, original[1]))
        result = subprocess.check_output(
            [
                sys.executable,
                "-c",
                "from app.engine.analytics.isolation import _reserve_thread_stack; print(_reserve_thread_stack())",
            ]
        )
    finally:
        resource.setrlimit(resource.RLIMIT_STACK, original)
    assert int(result) == inherited


def test_checked_plan_and_python_have_no_inherited_connections_or_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "sensitive-url")
    view = source(6).view
    graph = check([ROOT, PY], [link(ROOT.id, PY.id)], view)
    with patch("app.engine.analytics.isolation.subprocess.Popen", wraps=subprocess.Popen) as spawn:
        result = run(Job(LIMITS), graph, {ROOT.config.dataset_id: view}, "0" * 64, None, lambda *_: None)
    assert result[PY.id, "output"].visible(False).height == 2
    assert spawn.call_count == 2
    for call, kind in zip(spawn.call_args_list, ("plan", "python"), strict=True):
        (command,) = call.args
        assert command[:3] == [sys.executable, "-I", "-B"]
        assert len(command) == 5
        assert command[-2].endswith("/worker.py")
        assert command[-1] == kind
        assert call.kwargs == {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "cwd": "/",
            "start_new_session": True,
            "close_fds": True,
            "env": {
                "POLARS_MAX_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "MALLOC_ARENA_MAX": "1",
                "_RJEM_MALLOC_CONF": "narenas:1,background_thread:false",
            },
        }


def test_proposal_structure_uses_only_empty_frames_and_no_python_process() -> None:
    view = source(6).view
    empty = replace(view, frame=view.frame.clear())
    graph = check([ROOT, AGG, PY], [link("root", n.id) for n in (AGG, PY)], empty)
    with patch("app.engine.analytics.isolation.subprocess.Popen", wraps=subprocess.Popen) as spawn:
        with pytest.raises(ValueError, match="零行输入"):
            run(
                Job(LIMITS),
                graph,
                {ROOT.config.dataset_id: view},
                "0" * 64,
                None,
                lambda *_: None,
                structure_parameters=[],
            )
        spawn.assert_not_called()
        outputs = run(
            Job(LIMITS),
            graph,
            {ROOT.config.dataset_id: empty},
            "0" * 64,
            None,
            lambda *_: None,
            structure_parameters=[],
        )
    assert [call.args[0][-1] for call in spawn.call_args_list] == ["plan"]
    assert outputs.keys() == graph.states.keys()
    for address, output in outputs.items():
        assert output.view.frame.is_empty()
        assert output.visible(True).schema == graph.states[address].shape.visible(True).schema


@pytest.mark.parametrize("memory", [64, 96, 256, 384, 512])
def test_working_memory_after_imports(memory: int) -> None:
    assert get_config_declaration(ANALYSIS_MEMORY_MB_KEY).default == 512
    limits = replace(LIMITS, memory_mb=memory, threads=2 if memory == 512 else 1, timeout_seconds=15)
    view = source(6).view
    graph = check([ROOT, AGG, SQL, PY], [link(ROOT.id, n.id) for n in (AGG, SQL, PY)], view)
    result = run(Job(limits), graph, {ROOT.config.dataset_id: view}, "0" * 64, None, lambda *_: None)
    assert result[AGG.id, "output"].visible(False)["people"].sort().to_list() == [5, 6]
    assert result[SQL.id, "output"].visible(False).height == 2
    assert result[PY.id, "output"].visible(False)["average"].to_list() == [10, 10]


@pytest.mark.parametrize(("memory", "threads"), [(64, 2), (64, 4), (64, 8), (256, 2), (256, 8)])
def test_working_memory_sql_and_python_across_thread_counts(memory: int, threads: int) -> None:
    limits = replace(LIMITS, memory_mb=memory, threads=threads, timeout_seconds=15)
    view = source(6).view
    graph = check([ROOT, AGG, SQL, PY], [link(ROOT.id, n.id) for n in (AGG, SQL, PY)], view)
    result = run(Job(limits), graph, {ROOT.config.dataset_id: view}, "0" * 64, None, lambda *_: None)
    assert result[AGG.id, "output"].visible(False)["people"].sort().to_list() == [5, 6]
    assert result[SQL.id, "output"].visible(False).height == 2
    assert result[PY.id, "output"].visible(False)["average"].to_list() == [10, 10]


@pytest.mark.parametrize(("memory", "alloc_mb"), [(64, 96), (256, 320)])
def test_over_budget_allocation_fails_with_limit_exceeded(tmp_path: Path, memory: int, alloc_mb: int) -> None:
    worker = tmp_path / "worker.py"
    backend_root = Path(__file__).resolve().parents[2]
    worker.write_text(
        "\n".join(
            [
                "import os, sys",
                f"sys.path.insert(0, {str(backend_root)!r})",
                "from app.engine.analytics.isolation import Exit, restrict",
                "pipe = restrict()",
                "mb = int(pipe.receive().decode())",
                "try:",
                "    buf = bytearray(mb * 1024 * 1024)",
                "    for idx in range(0, len(buf), 4096):",
                "        buf[idx] = 1",
                "    pipe.send(b'ok')",
                "except MemoryError:",
                "    os._exit(Exit.LIMIT)",
            ]
        ),
        encoding="utf-8",
    )
    job = Job(replace(LIMITS, memory_mb=memory, threads=2, timeout_seconds=15))

    def _allocate() -> None:
        with job, job.process("plan") as pipe:
            pipe.send(str(alloc_mb).encode())
            pipe.receive()

    with patch("app.engine.analytics.isolation.__file__", str(worker)), pytest.raises(LimitExceeded):
        _allocate()


def test_parent_kills_over_budget_worker() -> None:
    worker = Path(__file__).resolve().parents[1] / "fixtures/analysis_memory/worker.py"
    job = Job(replace(LIMITS, memory_mb=64, timeout_seconds=10))
    processes: list[subprocess.Popen[bytes]] = []

    def allocate() -> None:
        with job, job.process("plan") as pipe:
            processes.extend(job._groups)
            pipe.send(b"start")
            pipe.receive()

    with (
        patch("app.engine.analytics.isolation.__file__", str(worker)),
        patch("os.killpg", wraps=os.killpg) as kill,
        pytest.raises(LimitExceeded, match="工作内存"),
    ):
        allocate()
    (proc,) = processes
    kill.assert_called_once_with(proc.pid, signal.SIGKILL)
    assert proc.returncode == -signal.SIGKILL
    assert not job._groups


@pytest.mark.parametrize("compressed", ["zstd", "lz4"])
def test_compressed_ipc_rejected_before_decode(compressed: str) -> None:
    frame = pl.DataFrame({"text": ["x" * 1024**2]})
    stream = io.BytesIO()
    frame.write_ipc_stream(
        stream, compression="zstd" if compressed == "zstd" else "lz4", compat_level=pl.CompatLevel.oldest()
    )
    payload = stream.getvalue()
    assert len(payload) < 8192 < frame.estimated_size()
    with patch("polars.read_ipc_stream") as decode:
        for budget in (LIMITS.input_bytes, LIMITS.output_bytes):
            wire = io.BytesIO(len(payload).to_bytes(4) + payload)
            with pytest.raises(LimitExceeded):
                Pipe(wire, io.BytesIO(), min(budget, 8192), 0).read_frame(1)
        decode.assert_not_called()


def test_ipc_decode_panic_becomes_limit_error() -> None:
    stream = io.BytesIO()
    pl.DataFrame({"n": [1]}).write_ipc_stream(stream, compat_level=pl.CompatLevel.oldest())
    payload = stream.getvalue()
    wire = io.BytesIO(len(payload).to_bytes(4) + payload)
    with (
        patch("polars.read_ipc_stream", side_effect=pl.exceptions.PanicException) as decode,
        pytest.raises(LimitExceeded),
    ):
        Pipe(wire, io.BytesIO(), 4096, 0).read_frame(1)
    decode.assert_called_once()


def test_ipc_checks_declared_body_before_decode() -> None:
    stream = io.BytesIO()
    pl.DataFrame({"n": [1, 2, 3]}).write_ipc_stream(stream)
    payload = stream.getvalue()[:-16]
    wire = io.BytesIO(len(payload).to_bytes(4) + payload)
    with patch("polars.read_ipc_stream") as decode, pytest.raises(LimitExceeded):
        Pipe(wire, io.BytesIO(), 4096, 0).read_frame(3)
    decode.assert_not_called()


def test_pipe_checks_length_before_allocation_and_cumulative_budget() -> None:
    stream = io.BytesIO((2**31).to_bytes(4) + b"untouched")
    pipe = Pipe(stream, io.BytesIO(), 12, 12)
    with pytest.raises(LimitExceeded):
        pipe.receive()
    assert stream.tell() == 4
    pipe.send(b"abc")
    with pytest.raises(LimitExceeded):
        pipe.send(b"ab")
    with pytest.raises(LimitExceeded):
        pipe.write_frame(pl.DataFrame({"x": [1, 2]}), 1)
    with pytest.raises(ValueError, match="数据帧"):
        Pipe(io.BytesIO((2).to_bytes(4) + b"{}"), io.BytesIO(), 100, 100).read_frame(1)


@pytest.mark.parametrize("cancel", [True, False])
def test_group_stopped_and_reaped(cancel: bool) -> None:
    # 两个进程都在管道阻塞，只有组终止能唤醒读取。检查进程组消失且子进程已 wait。
    job = Job(replace(LIMITS, timeout_seconds=10 if cancel else 3))
    pids: list[int] = []

    def wait_for_stop() -> None:
        with job, job.process("plan"), job.process("python") as pipe:
            pids.extend(p.pid for p in job._groups)
            assert len(pids) == 2
            assert all(os.getpgid(pid) == pid for pid in pids)
            if cancel:
                Timer(0.05, job.cancel).start()
            pipe.receive()

    with patch("os.killpg", wraps=os.killpg) as kill, pytest.raises(Cancelled if cancel else TimeoutError):
        wait_for_stop()
    assert len(pids) == 2
    assert sorted(call.args for call in kill.call_args_list) == [(pid, signal.SIGKILL) for pid in sorted(pids)]
    assert not job._groups
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)


def test_invalid_python_request_is_not_a_resource_error() -> None:
    def send_invalid_request() -> None:
        with Job(LIMITS) as job, job.process("python") as pipe:
            pipe.send(b"{}")
            pipe.receive()

    with pytest.raises(ValueError, match="分析节点计算失败") as failure:
        send_invalid_request()
    assert not isinstance(failure.value, LimitExceeded)


def test_refuse_if_memory_monitor_is_unavailable() -> None:
    with (
        patch("app.engine.analytics.isolation._resident", side_effect=IsolationError("无法监测")),
        pytest.raises(IsolationError, match="无法监测"),
        Job(LIMITS) as job,
        job.process("plan"),
    ):
        pytest.fail("未监测工作内存时不得发送输入")
    assert not job._groups


def test_refuse_if_process_creation_fails() -> None:
    with (
        patch("app.engine.analytics.isolation.subprocess.Popen", side_effect=OSError),
        pytest.raises(IsolationError),
        Job(LIMITS) as job,
        job.process("plan"),
    ):
        pytest.fail("禁止降级到进程内执行")


@pytest.mark.parametrize("collision", [True, False])
def test_view_validation_fails_with_accurate_fixed_message(collision: bool) -> None:
    ctx = Mock(spec=TenantContext, tenant_id=uuid4())
    frame = pl.DataFrame(
        {"department_name": ["内部名称", "内部名称"], "department_key": ["one", "two"], "person": [1, 2]}
    )
    with pytest.raises(AppError) as failure:
        _input(
            ctx,
            frame,
            {"department_name": "dimension"},
            "person" if collision else "department_key",
            frozenset({"one", "two"}),
        )
    assert failure.value.code == ErrorCode.VALIDATION_FAILED
    expected = "部门编号与展示名称不一致" if collision else "涉人视图的部门分区与公开列冲突"
    assert failure.value.message == expected


def test_parent_rejects_wrong_partition_and_values_in_hidden_result() -> None:
    state = source(6)
    aggregate = step(AGG, state, {}, LIMITS)
    frame = aggregate.visible(False)
    with pytest.raises(ValueError, match="分区"):
        Release(state.view, 5).verify(aggregate, frame.head(1))
    with pytest.raises(ValueError, match="隐藏"):
        Release(state.view, 6).verify(aggregate, frame.head(1))


@pytest.mark.parametrize("exit_code", [0, Exit.INVALID, Exit.LIMIT, Exit.TIMEOUT, -signal.SIGKILL, 99, None])
def test_monitor_preserves_pipe_result_only_after_confirmed_exit(exit_code: int | None) -> None:
    """模拟常驻记录先于退出状态消失，同时覆盖活进程监测失败和退出状态未知。"""
    job = Job(LIMITS)
    proc = Mock(spec=subprocess.Popen, pid=123, returncode=None)
    proc.poll.return_value = None
    if exit_code is None:
        proc.wait.side_effect = subprocess.TimeoutExpired("worker", 0.2)
    else:
        proc.wait.return_value = exit_code
    job._groups[proc] = 1024
    with (
        patch.object(job._closed, "wait", side_effect=[False, True]),
        patch("app.engine.analytics.isolation._resident", side_effect=IsolationError("无法监测")),
        patch("os.killpg") as kill,
    ):
        job._watch()
    kill.assert_called_once_with(proc.pid, signal.SIGKILL)
    assert not job._groups
    if exit_code in (0, Exit.INVALID, Exit.LIMIT, Exit.TIMEOUT):
        job.check()
    else:
        with pytest.raises(IsolationError, match="无法监测"):
            job.check()


def test_zero_exit_without_done_is_still_a_broken_pipe() -> None:
    """正常退出码只解决监测竞态，不能替代管道结束帧。"""
    proc = Mock(spec=subprocess.Popen, pid=123, returncode=0)
    proc.stdin = io.BytesIO()
    proc.stdout = io.BytesIO((5).to_bytes(4) + b"ready")
    proc.wait.return_value = 0
    with (
        patch("app.engine.analytics.isolation.subprocess.Popen", return_value=proc),
        patch("app.engine.analytics.isolation._resident", return_value=1024),
        pytest.raises(WorkerCrashed),
        Job(LIMITS) as job,
        job.process("plan"),
    ):
        pass
    assert not job._groups
    assert proc.stdin.closed
    assert proc.stdout.closed


def test_monitor_failure_still_stops_sibling_when_first_group_cannot_exit() -> None:
    job = Job(LIMITS)
    first = Mock(spec=subprocess.Popen, pid=123, returncode=None)
    second = Mock(spec=subprocess.Popen, pid=456, returncode=None)
    first.poll.return_value = None
    first.wait.side_effect = subprocess.TimeoutExpired("worker", 1)
    job._groups = {first: 1024, second: 1024}

    def stop(pid: int, sig: int) -> None:
        assert sig == signal.SIGKILL
        if pid == first.pid:
            raise PermissionError

    with (
        patch.object(job._closed, "wait", return_value=False),
        patch("app.engine.analytics.isolation._resident", side_effect=IsolationError("无法监测")),
        patch("os.killpg", side_effect=stop) as kill,
    ):
        job._watch()
    with pytest.raises(IsolationError, match="无法终止分析进程组"):
        job.check()
    assert [call.args[0] for call in kill.call_args_list] == [first.pid, second.pid]
    assert list(job._groups) == [first]
