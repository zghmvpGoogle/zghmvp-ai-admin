"""单次作业的管道与进程组。父进程持有所有进程句柄，计算和 Python 沙箱互为兄弟。"""

import io
import math
import os
import resource
import signal
import struct
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Lock, Thread, Timer
from time import monotonic, sleep
from typing import IO, TYPE_CHECKING, Literal

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from app.engine.analytics.sandbox import Limits


class IsolationError(ValueError):
    pass


class LimitExceeded(ValueError):
    pass


class Cancelled(Exception):
    pass


class Budget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cpu: int = Field(ge=1, le=60)
    memory: int = Field(gt=0, le=1024**3)
    threads: int = Field(ge=1, le=8)
    input_bytes: int = Field(gt=0, le=1024**3)
    output_bytes: int = Field(gt=0, le=1024**3)


class Pipe:
    """每条消息先验长度再分配。整个方向累计扣减，包括 JSON 和 Python 中间帧。"""

    def __init__(self, reader: IO[bytes], writer: IO[bytes], incoming: int, outgoing: int) -> None:
        self.reader, self.writer = reader, writer
        self.incoming, self.outgoing = incoming, outgoing
        self.memory: int | None = None

    def send(self, data: bytes) -> None:
        if self.memory is not None:
            _check_rss(self.memory)
        self.outgoing -= 4 + len(data)
        if self.outgoing < 0:
            raise LimitExceeded("分析管道超过字节上限")
        self.writer.write(struct.pack(">I", len(data)))
        self.writer.write(data)
        self.writer.flush()

    def receive(self) -> bytes:
        header = self.reader.read(4)
        if len(header) != 4:
            raise EOFError
        size = int.from_bytes(header)
        self.incoming -= 4 + size
        if self.incoming < 0:
            raise LimitExceeded("分析管道超过字节上限")
        data = self.reader.read(size)
        if len(data) != size:
            raise EOFError
        return data

    def write_frame(self, frame: pl.DataFrame, rows: int) -> None:
        if pl.Object in frame.dtypes:
            raise ValueError("不允许传输对象列")
        if frame.height > rows or frame.estimated_size() > self.outgoing:
            raise LimitExceeded("分析表超过行数或字节上限")
        buf = io.BytesIO()
        frame.write_ipc(buf)
        self.send(buf.getvalue())

    def read_frame(self, rows: int) -> pl.DataFrame:
        data = self.receive()
        if data == b"!limit":
            raise LimitExceeded("分析表超过行数或字节上限")
        if not data.startswith(b"ARROW1") or not data.endswith(b"ARROW1"):
            raise ValueError("无效的分析数据帧")
        frame = pl.read_ipc(io.BytesIO(data), n_rows=rows + 1)
        if frame.height > rows or frame.width > 68 or pl.Object in frame.dtypes:
            raise LimitExceeded("分析数据帧不符合要求")
        return frame


class Job:
    def __init__(self, limits: Limits, *, deadline: float | None = None) -> None:
        self.limits = limits
        self.deadline = deadline if deadline is not None else monotonic() + limits.timeout_seconds
        self._lock = Lock()
        self._groups: set[subprocess.Popen[bytes]] = set()
        self.cancelled = False
        self._timer = Timer(limits.timeout_seconds, self._stop)

    def __enter__(self) -> Job:
        self._timer.interval = max(0, self.deadline - monotonic())
        self._timer.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._timer.cancel()
        self._timer.join()

    def check(self) -> None:
        if self.cancelled:
            raise Cancelled
        if monotonic() >= self.deadline:
            raise TimeoutError("分析运行超时")

    def _kill(self, proc: subprocess.Popen[bytes]) -> None:
        # 持锁登记已发信号的组。取消、超时和管道清理可能并发，只有创建方负责 wait。
        if proc not in self._groups:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except PermissionError:
            # Darwin 在组退出途中也可能返回 EPERM。必须确认退出，不能仅凭一次 poll 判定。
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired as exc:
                raise IsolationError("无法终止分析进程组") from exc
        except ProcessLookupError:
            # 进程组已退出，仍由创建方 wait 回收。
            pass
        self._groups.remove(proc)

    def _stop(self) -> None:
        with self._lock:
            for proc in tuple(self._groups):
                self._kill(proc)

    def cancel(self) -> None:
        self.cancelled = True
        self._stop()

    @contextmanager
    def process(self, kind: Literal["plan", "python"]) -> Generator[Pipe]:
        self.check()
        limits = self.limits
        threads = 1 if kind == "python" else limits.threads
        budget = Budget(
            cpu=max(1, math.ceil(self.deadline - monotonic())),
            memory=limits.memory_mb * 1024**2,
            threads=threads,
            input_bytes=limits.input_bytes,
            output_bytes=limits.output_bytes,
        )
        if sys.platform not in {"darwin", "linux"}:
            raise IsolationError("当前系统无法隔离分析进程")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", str(Path(__file__).with_name("worker.py").resolve()), kind],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={
                    "POLARS_MAX_THREADS": str(threads),
                    "OMP_NUM_THREADS": "1",
                    "OPENBLAS_NUM_THREADS": "1",
                    "MALLOC_ARENA_MAX": "1",
                },
                cwd="/",
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            raise IsolationError("无法启动隔离分析进程") from exc
        with self._lock:
            self._groups.add(proc)
        ready = False
        try:
            self.check()
            if proc.stdin is None or proc.stdout is None:
                raise IsolationError("无法建立分析管道")
            pipe = Pipe(proc.stdout, proc.stdin, budget.output_bytes, budget.input_bytes)
            pipe.send(budget.model_dump_json().encode())
            if pipe.receive() != b"ready":
                raise IsolationError("无法确认分析进程隔离")
            ready = True
            yield pipe
            if pipe.receive() != b"done":
                raise ValueError("分析进程未正常结束")
            self.check()
        except (EOFError, OSError) as exc:
            self.check()
            if not ready:
                raise IsolationError("无法建立分析进程隔离") from exc
            raise LimitExceeded("分析计算失败或超过资源上限") from exc
        finally:
            with self._lock:
                self._kill(proc)
            proc.wait()
            if proc.stdin:
                # 子进程被终止时管道可能还有未发送的缓冲区。
                with suppress(BrokenPipeError):
                    proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()


def _check_rss(cap: int) -> None:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if (peak * 1024 if sys.platform == "linux" else peak) > cap:
        os._exit(72)


def _monitor(cap: int) -> None:
    while True:
        _check_rss(cap)
        sleep(0.01)


def _restrict_io(event: str, _args: tuple[object, ...]) -> None:
    if event in {"open", "import"} or event.startswith(("socket.", "os.", "subprocess.", "ctypes.")):
        raise PermissionError("分析进程禁止访问外部资源")


def restrict() -> Pipe:
    pipe = Pipe(sys.stdin.buffer, sys.stdout.buffer, 1024, 0)
    budget = Budget.model_validate_json(pipe.receive())
    if os.getpgrp() != os.getpid() or pl.thread_pool_size() != budget.threads:
        raise IsolationError("分析进程组或线程数无效")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (budget.cpu, budget.cpu))
    if sys.platform == "linux":
        # DuckDB 和 Polars 加载时的文件映射与保留地址也计入地址空间，尚未占用物理内存。
        # 取数前固定这部分基线，新映射限制为剩余额度，同时独立检查绝对常驻峰值。
        virtual, resident = map(int, Path("/proc/self/statm").read_text().split()[:2])
        cap = budget.memory + (virtual - resident) * os.sysconf("SC_PAGE_SIZE")
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    elif sys.platform != "darwin":
        raise IsolationError("不支持当前系统")
    _check_rss(budget.memory)
    Thread(target=_monitor, args=(budget.memory,), daemon=True).start()
    sys.addaudithook(_restrict_io)
    pipe.incoming += budget.input_bytes - 1024
    pipe.outgoing = budget.output_bytes
    pipe.memory = budget.memory
    pipe.send(b"ready")
    return pipe
