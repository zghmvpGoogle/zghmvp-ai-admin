"""真实管道、命令行、组回收和父进程释放检查。"""

import io
import os
import signal
import subprocess
import sys
from dataclasses import replace
from threading import Timer
from unittest.mock import Mock, patch
from uuid import uuid4

import polars as pl
import pytest

from app.auth import TenantContext
from app.core.errors import AppError, ErrorCode
from app.engine.analytics.isolated_plan import Release, run
from app.engine.analytics.isolation import Cancelled, IsolationError, Job, LimitExceeded, Pipe
from app.engine.analytics.plan import step
from app.modules.analysis.service import _input
from tests.unit.test_analysis_graph import ROOT, check, link
from tests.unit.test_analysis_plan import AGG, LIMITS, PY, source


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
            },
        }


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
        _input(ctx, frame, {"department_name": "dimension"}, "person" if collision else "department_key", None)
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
