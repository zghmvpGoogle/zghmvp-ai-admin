"""单次作业的管道与进程组。父进程持有所有进程句柄，计算和 Python 沙箱互为兄弟。"""

import ctypes
import io
import math
import os
import resource
import signal
import struct
import subprocess
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from enum import IntEnum
from functools import cache
from pathlib import Path
from threading import Event, Lock, Thread, stack_size
from time import monotonic
from typing import IO, TYPE_CHECKING, Literal

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from app.engine.analytics.ipc import InvalidStream, check_stream

if TYPE_CHECKING:
    from app.engine.analytics.out_of_core import OutOfCoreWorkspace
    from app.engine.analytics.sandbox import Limits


class IsolationError(ValueError):
    pass


class LimitExceeded(ValueError):
    pass


class Cancelled(Exception):
    pass


class WorkerCrashed(Exception):
    pass


class Exit(IntEnum):
    INVALID = 70
    ISOLATION = 71
    LIMIT = 72
    TIMEOUT = 73
    FAILED = 74


_EXIT_WAIT_SECONDS = 0.2


class Budget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cpu: int = Field(ge=1, le=300)
    memory: int = Field(gt=0, le=1024**3)
    threads: int = Field(ge=1, le=8)
    input_bytes: int = Field(gt=0, le=1024**3)
    output_bytes: int = Field(gt=0, le=1024**3)
    cache_input_bytes: int = Field(default=0, ge=0, le=1024**3)
    workspace_root: str | None = None
    spill_bytes: int = Field(default=0, ge=0, le=16 * 1024**3)


class Pipe:
    """每条消息先验长度再分配。来源通道与节点缓存通道分别独立累计扣减预算，互不挤占。"""

    def __init__(
        self,
        reader: IO[bytes],
        writer: IO[bytes],
        incoming: int,
        outgoing: int,
        *,
        cache_incoming: int = 0,
        cache_outgoing: int = 0,
    ) -> None:
        self.reader, self.writer = reader, writer
        self.incoming, self.outgoing = incoming, outgoing
        self.cache_incoming, self.cache_outgoing = cache_incoming, cache_outgoing
        self.memory: int | None = None
        self.workspace_root: Path | None = None

    def _send_with_budget(self, data: bytes, *, cache: bool) -> None:
        if self.memory is not None:
            _check_rss(self.memory)
        cost = 4 + len(data)
        if cache:
            self.cache_outgoing -= cost
            if self.cache_outgoing < 0:
                raise LimitExceeded("分析节点缓存管道超过字节上限")
        else:
            self.outgoing -= cost
            if self.outgoing < 0:
                raise LimitExceeded("分析管道超过字节上限")
        self.writer.write(struct.pack(">I", len(data)))
        self.writer.write(data)
        self.writer.flush()

    def _receive_with_budget(self, *, cache: bool) -> bytes:
        header = self.reader.read(4)
        if len(header) != 4:
            raise EOFError
        size = int.from_bytes(header)
        cost = 4 + size
        if cache:
            self.cache_incoming -= cost
            if self.cache_incoming < 0:
                raise LimitExceeded("分析节点缓存管道超过字节上限")
        else:
            self.incoming -= cost
            if self.incoming < 0:
                raise LimitExceeded("分析管道超过字节上限")
        data = self.reader.read(size)
        if len(data) != size:
            raise EOFError
        return data

    def send(self, data: bytes) -> None:
        self._send_with_budget(data, cache=False)

    def receive(self) -> bytes:
        return self._receive_with_budget(cache=False)

    def _write_frame_with_budget(self, frame: pl.DataFrame, rows: int, *, cache: bool) -> None:
        if pl.Object in frame.dtypes:
            raise ValueError("不允许传输对象列")
        budget_left = self.cache_outgoing if cache else self.outgoing
        if frame.height > rows or frame.estimated_size() > budget_left:
            raise LimitExceeded("分析节点缓存帧超过行数或字节上限" if cache else "分析表超过行数或字节上限")
        buf = io.BytesIO()
        frame.write_ipc_stream(buf, compression="uncompressed", compat_level=pl.CompatLevel.oldest())
        self._send_with_budget(buf.getvalue(), cache=cache)

    def _read_frame_with_budget(self, rows: int, *, cache: bool) -> pl.DataFrame:
        data = self._receive_with_budget(cache=cache)
        try:
            declared = check_stream(data, rows)
            frame = pl.read_ipc_stream(data, n_rows=rows + 1)
        except KeyboardInterrupt, SystemExit, Cancelled:
            raise
        except (
            InvalidStream,
            struct.error,
            MemoryError,
            ValueError,
            OverflowError,
            pl.exceptions.PanicException,
            pl.exceptions.PolarsError,
        ) as exc:
            raise LimitExceeded("分析数据帧格式或声明长度不符合要求") from exc
        except BaseException as exc:
            # 兜底 Rust/PyO3 FFI 在畸形 IPC 流上抛出的非 Exception 级 panic，避免绕过限制映射变成 500
            if type(exc).__name__ == "PanicException":
                raise LimitExceeded("分析数据帧触发底层解析异常，已中止接收") from exc
            raise
        if (
            frame.height != declared
            or frame.width > 68
            or pl.Object in frame.dtypes
            or frame.estimated_size() > len(data)
        ):
            raise LimitExceeded("分析数据帧不符合要求")
        return frame

    def write_frame(self, frame: pl.DataFrame, rows: int) -> None:
        self._write_frame_with_budget(frame, rows, cache=False)

    def read_frame(self, rows: int) -> pl.DataFrame:
        return self._read_frame_with_budget(rows, cache=False)

    def write_cache_frame(self, frame: pl.DataFrame, rows: int) -> None:
        """经独立节点缓存 IPC 预算发送预加载缓存帧，不扣减来源数据帧的 input_bytes 额度。"""
        self._write_frame_with_budget(frame, rows, cache=True)

    def read_cache_frame(self, rows: int) -> pl.DataFrame:
        """经独立节点缓存 IPC 预算读取预加载缓存帧，不扣减来源数据帧的 input_bytes 额度。"""
        return self._read_frame_with_budget(rows, cache=True)


class Job:
    def __init__(
        self,
        limits: Limits,
        *,
        deadline: float | None = None,
        workspace: OutOfCoreWorkspace | None = None,
    ) -> None:
        if workspace is not None and (
            workspace.config.max_temp_mb > limits.spill_max_mb
            or workspace.config.memory_mb > limits.memory_mb
            or workspace.config.threads > limits.threads
        ):
            raise IsolationError("外存工作空间预算超过作业资源上限")
        self.limits = limits
        self.deadline = deadline if deadline is not None else monotonic() + limits.timeout_seconds
        self._workspace = workspace
        self._spill_limit_bytes = (
            min(workspace.config.max_temp_bytes, limits.spill_max_mb * 1024**2) if workspace is not None else 0
        )
        self._lock = Lock()
        self._groups: dict[subprocess.Popen[bytes], int | None] = {}
        self._baselines: dict[int, int] = {}
        self.worker_pids: list[int] = []
        self.worker_baseline_rss_bytes: int = 0
        self.peak_worker_rss_bytes: int = 0
        self.peak_worker_delta_rss_bytes: int = 0
        self.peak_disk_bytes: int = 0
        self.peak_spill_bytes: int = 0
        self.cancelled = False
        self._failure: IsolationError | LimitExceeded | None = None
        self._closed = Event()
        self._watchdog = Thread(target=self._watch, daemon=True)

    @property
    def workspace(self) -> OutOfCoreWorkspace | None:
        return self._workspace

    def __enter__(self) -> Job:
        self._watchdog.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._closed.set()
        self._watchdog.join()
        # 先彻底终止并回收全部进程组，再清理独占外存目录，避免进程退出途中残留写入竞态。
        with self._lock:
            remaining = tuple(self._groups)
            for proc in remaining:
                self._kill(proc)
        for proc in remaining:
            with suppress(OSError):
                proc.wait(timeout=1.0)
        if self._workspace is not None:
            self._workspace.cleanup()

    def _stop_watched_group(self, proc: subprocess.Popen[bytes]) -> bool:
        # 看门狗在后台线程执行。把失败交给作业检查点，同时继续清理其他进程组。
        try:
            self._kill(proc)
        except IsolationError, OSError:
            self._failure = IsolationError("无法终止分析进程组")
            return False
        return True

    def _watch(self) -> None:
        tick = 0
        while not self._closed.wait(0.01):
            tick += 1
            with self._lock:
                for proc, cap in tuple(self._groups.items()):
                    if cap is None:
                        continue
                    try:
                        rss = _resident(proc.pid)
                        if rss > self.peak_worker_rss_bytes:
                            self.peak_worker_rss_bytes = rss
                        delta = rss - self._baselines.get(proc.pid, rss)
                        if delta > self.peak_worker_delta_rss_bytes:
                            self.peak_worker_delta_rss_bytes = delta
                        if rss > cap:
                            self._failure = LimitExceeded("分析工作内存超过上限")
                            break
                    except IsolationError as exc:
                        if proc.poll() is not None:
                            continue
                        # Darwin/Linux 退出竞态中常驻记录可能先于退出码消失。监测失败仍立即停组，
                        # 确认正常退出或 worker 已知业务/限额/超时退出码后交回管道还原准确错误。
                        if not self._stop_watched_group(proc):
                            for sibling in tuple(self._groups):
                                if sibling is not proc:
                                    self._stop_watched_group(sibling)
                            return
                        try:
                            if proc.wait(timeout=_EXIT_WAIT_SECONDS) in (
                                0,
                                Exit.INVALID,
                                Exit.LIMIT,
                                Exit.TIMEOUT,
                            ):
                                continue
                        except subprocess.TimeoutExpired, OSError:
                            # 退出状态未知时保留原始监测失败。
                            pass
                        self._failure = exc
                        break
                if (
                    self._failure is None
                    and tick % 2 == 0
                    and self._workspace is not None
                    and not self._workspace.is_closed
                ):
                    spill_used = self._workspace.measure_spill_bytes()
                    disk_used = self._workspace.measure_disk_bytes()
                    if spill_used > self.peak_spill_bytes:
                        self.peak_spill_bytes = spill_used
                    if disk_used > self.peak_disk_bytes:
                        self.peak_disk_bytes = disk_used
                    if disk_used > self._spill_limit_bytes:
                        self._failure = LimitExceeded("分析外存临时目录超过容量上限")
                if self._failure or monotonic() >= self.deadline:
                    for proc in tuple(self._groups):
                        self._stop_watched_group(proc)
                    return

    def check(self) -> None:
        if self.cancelled:
            raise Cancelled
        if self._failure:
            raise self._failure
        if monotonic() >= self.deadline:
            raise TimeoutError("分析运行超时")

    def _kill(self, proc: subprocess.Popen[bytes]) -> None:
        # 持锁登记已发信号的组。取消、超时和管道清理可能并发，创建方始终负责最终回收。
        if proc not in self._groups:
            return
        if proc.returncode is not None:
            del self._groups[proc]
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
        del self._groups[proc]

    def _stop(self) -> None:
        with self._lock:
            for proc in tuple(self._groups):
                self._kill(proc)

    def cancel(self) -> None:
        self.cancelled = True
        self._stop()

    @contextmanager
    def process(
        self,
        kind: Literal["plan", "python", "excel", "plan_ooc", "node_diff"],
        *,
        workspace: OutOfCoreWorkspace | None = None,
        cache_input_bytes: int = 0,
    ) -> Generator[Pipe]:
        self.check()
        limits = self.limits
        threads = 1 if kind == "python" else limits.threads
        if cache_input_bytes < 0 or cache_input_bytes > limits.input_bytes:
            raise IsolationError("分析节点缓存 IPC 预算超出允许上限")
        if cache_input_bytes > 0 and kind != "plan":
            raise IsolationError("仅内存计划执行进程允许挂载独立节点缓存 IPC 预算")
        active_workspace: OutOfCoreWorkspace | None = None
        if kind == "plan_ooc":
            if self._workspace is None or self._workspace.is_closed:
                raise IsolationError("外存隔离进程缺少作业绑定的独占工作空间")
            if workspace is not None and workspace is not self._workspace:
                raise IsolationError("外存隔离进程必须使用作业绑定的同一个独占工作空间")
            active_workspace = self._workspace
            budget = Budget(
                cpu=max(1, math.ceil(self.deadline - monotonic())),
                memory=limits.memory_mb * 1024**2,
                threads=threads,
                input_bytes=limits.input_bytes,
                output_bytes=limits.output_bytes,
                cache_input_bytes=0,
                workspace_root=active_workspace.root.as_posix(),
                spill_bytes=self._spill_limit_bytes,
            )
        else:
            if workspace is not None:
                raise IsolationError("仅外存隔离进程允许挂载独占工作空间")
            budget = Budget(
                cpu=max(1, math.ceil(self.deadline - monotonic())),
                memory=limits.memory_mb * 1024**2,
                threads=threads,
                input_bytes=limits.input_bytes,
                output_bytes=limits.output_bytes,
                cache_input_bytes=cache_input_bytes,
            )
        if sys.platform not in {"darwin", "linux"}:
            raise IsolationError("当前系统无法隔离分析进程")
        proc_env = {
            "POLARS_MAX_THREADS": str(threads),
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MALLOC_ARENA_MAX": "1",
            # 约束 Polars 内置 jemalloc 为单 arena 且关闭后台线程，防止 Linux RLIMIT_AS 误杀正常节点。
            "_RJEM_MALLOC_CONF": "narenas:1,background_thread:false",
        }
        if active_workspace is not None:
            proc_env["POLARS_TEMP_DIR"] = active_workspace.spill_dir.as_posix()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", str(Path(__file__).with_name("worker.py").resolve()), kind],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=proc_env,
                cwd="/",
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            raise IsolationError("无法启动隔离分析进程") from exc
        with self._lock:
            self._groups[proc] = None
            self.worker_pids.append(proc.pid)
        ready = False
        try:
            self.check()
            if proc.stdin is None or proc.stdout is None:
                raise IsolationError("无法建立分析管道")
            pipe = Pipe(
                proc.stdout,
                proc.stdin,
                budget.output_bytes,
                budget.input_bytes,
                cache_outgoing=budget.cache_input_bytes,
            )
            pipe.send(budget.model_dump_json().encode())
            if pipe.receive() != b"ready":
                raise IsolationError("无法确认分析进程隔离")
            # 在任何输入离开父进程之前独立测量常驻基线。不给子进程自报或调高额度的机会。
            with self._lock:
                self.check()
                baseline = _resident(proc.pid)
                if baseline <= 0:
                    raise IsolationError("无法测量分析进程内存")
                self._baselines[proc.pid] = baseline
                if baseline > self.worker_baseline_rss_bytes:
                    self.worker_baseline_rss_bytes = baseline
                if baseline > self.peak_worker_rss_bytes:
                    self.peak_worker_rss_bytes = baseline
                self._groups[proc] = baseline + budget.memory
            ready = True
            yield pipe
            if pipe.receive() != b"done":
                raise ValueError("分析进程未正常结束")
            self.check()
        except TimeoutError:
            raise
        except (EOFError, OSError) as exc:
            self.check()
            if not ready:
                raise IsolationError("无法建立分析进程隔离") from exc
            # 仅用固定退出码区分错误，不读取或传递子进程异常正文。
            with self._lock:
                self.check()
                try:
                    code = proc.wait(timeout=_EXIT_WAIT_SECONDS)
                except subprocess.TimeoutExpired:
                    raise IsolationError("分析进程管道中断") from exc
            if code == Exit.LIMIT:
                raise LimitExceeded("分析超过资源上限") from exc
            if code in (Exit.TIMEOUT, -signal.SIGXCPU):
                raise TimeoutError("分析运行超时") from exc
            if code == Exit.INVALID:
                raise ValueError("分析节点计算失败") from exc
            if code == Exit.ISOLATION:
                raise IsolationError("分析进程隔离失败") from exc
            raise WorkerCrashed("分析进程异常退出") from exc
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


@cache
def _libproc() -> ctypes.CDLL:
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    return lib


def _resident(pid: int) -> int:
    try:
        if sys.platform == "linux":
            pages = int(Path(f"/proc/{pid}/statm").read_text().split()[1])
            return pages * os.sysconf("SC_PAGE_SIZE")
        # Darwin sys/proc_info.h 的 PROC_PIDTASKINFO = 4，第二个 uint64 为当前常驻字节数。
        info = ctypes.create_string_buffer(96)
        if _libproc().proc_pidinfo(pid, 4, 0, info, len(info)) != len(info):
            raise IsolationError("无法读取分析进程内存")
        return struct.unpack_from("=Q", info, 8)[0]
    except OSError, AttributeError, IndexError, ValueError:
        raise IsolationError("无法监测分析进程内存") from None


def _peak() -> int:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak * 1024 if sys.platform == "linux" else peak


def _check_rss(cap: int) -> None:
    if _peak() > cap:
        os._exit(Exit.LIMIT)


def _restrict_io(event: str, _args: tuple[object, ...]) -> None:
    if event in {"open", "import"} or event.startswith(("socket.", "os.", "subprocess.", "ctypes.")):
        raise PermissionError("分析进程禁止访问外部资源")


_OOC_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_OOC_READONLY_OS_EVENTS = frozenset({"os.walk", "os.scandir", "os.listdir"})
_OOC_MUTATE_OS_EVENTS = frozenset({"os.remove", "os.rmdir", "os.mkdir", "os.chmod"})
_OOC_PASSTHROUGH_OS_EVENTS = frozenset({"os.urandom"})
_OOC_BLOCKED_PREFIXES = (
    "socket.",
    "subprocess.",
    "ctypes.",
    "urllib.",
    "http.",
    "ftplib.",
    "webbrowser.",
    "winreg.",
    "shutil.",
)


def _resolve_audit_path(raw: object) -> str:
    if isinstance(raw, int) or raw is None:
        raise PermissionError("分析进程禁止使用文件描述符访问外部路径")
    if not isinstance(raw, (str, bytes, os.PathLike)):
        raise PermissionError("分析进程路径参数无效")
    decoded = os.fsdecode(raw)
    if not decoded or "\x00" in decoded:
        raise PermissionError("分析进程路径包含非法字符")
    return os.path.realpath(decoded)


def _is_within_dir(real_path: str, base_dir: str, base_prefix: str) -> bool:
    return real_path == base_dir or real_path.startswith(base_prefix)


def _make_ooc_restrict_io(resolved_root: Path) -> Callable[[str, tuple[object, ...]], None]:
    """外存隔离进程专用审计钩子：严禁网络/子进程/动态导入，文件访问严格锁定独占作业目录且 inputs/ 只读。"""
    root_str = os.path.realpath(str(resolved_root))
    root_prefix = root_str + os.sep
    spill_str = os.path.realpath(str(resolved_root / "spill"))
    spill_prefix = spill_str + os.sep
    outputs_str = os.path.realpath(str(resolved_root / "outputs"))
    outputs_prefix = outputs_str + os.sep

    def _is_writable_target(real_path: str) -> bool:
        return _is_within_dir(real_path, spill_str, spill_prefix) or _is_within_dir(
            real_path, outputs_str, outputs_prefix
        )

    def _hook(event: str, args: tuple[object, ...]) -> None:
        if event == "import" or event.startswith(_OOC_BLOCKED_PREFIXES):
            raise PermissionError("分析进程禁止访问外部资源")
        if event == "open":
            if not args:
                raise PermissionError("分析进程禁止无路径打开文件")
            real = _resolve_audit_path(args[0])
            if not _is_within_dir(real, root_str, root_prefix):
                raise PermissionError("分析进程禁止访问作业目录外的文件")
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else 0
            is_write = (isinstance(mode, str) and any(ch in mode for ch in ("w", "a", "x", "+"))) or (
                isinstance(flags, int) and bool(flags & _OOC_WRITE_FLAGS)
            )
            if is_write and not _is_writable_target(real):
                raise PermissionError("分析进程禁止写入只读输入目录或作业根目录")
            return
        if event.startswith("os."):
            if event in _OOC_PASSTHROUGH_OS_EVENTS:
                return
            if event in _OOC_READONLY_OS_EVENTS:
                if not args:
                    raise PermissionError("分析进程禁止无路径目录访问")
                if event == "os.walk" and len(args) >= 4 and bool(args[3]):
                    raise PermissionError("分析进程禁止沿符号链接遍历目录")
                real = _resolve_audit_path(args[0])
                if not _is_within_dir(real, root_str, root_prefix):
                    raise PermissionError("分析进程禁止遍历作业目录外的路径")
                return
            if event in _OOC_MUTATE_OS_EVENTS:
                if not args:
                    raise PermissionError("分析进程禁止无路径目录修改")
                fd_idx = 2 if event in {"os.mkdir", "os.chmod"} else 1
                if len(args) > fd_idx and args[fd_idx] not in (None, -1):
                    raise PermissionError("分析进程禁止通过目录描述符修改路径")
                real = _resolve_audit_path(args[0])
                if not _is_writable_target(real):
                    raise PermissionError("分析进程禁止修改只读输入目录或作业根目录")
                return
            if event == "os.rename":
                if len(args) < 2:
                    raise PermissionError("分析进程重命名参数无效")
                if (len(args) > 2 and args[2] not in (None, -1)) or (len(args) > 3 and args[3] not in (None, -1)):
                    raise PermissionError("分析进程禁止通过目录描述符重命名")
                src_real = _resolve_audit_path(args[0])
                dst_real = _resolve_audit_path(args[1])
                if not (_is_writable_target(src_real) and _is_writable_target(dst_real)):
                    raise PermissionError("分析进程禁止在可写外存子目录之外重命名文件")
                return
            raise PermissionError("分析进程禁止该系统调用")

    return _hook


def _reserve_thread_stack() -> int:
    inherited, hard = resource.getrlimit(resource.RLIMIT_STACK)
    size = 8 * 1024**2
    if hard != resource.RLIM_INFINITY:
        size = min(size, hard)
    resource.setrlimit(resource.RLIMIT_STACK, (size, size))
    # glibc 在 exec 时就按继承的软限制确定 pthread 默认栈。此处再限制主线程不会改变它。
    # 无穷大时 glibc 使用架构默认值，按 8 MiB 预留。
    return 8 * 1024**2 if inherited == resource.RLIM_INFINITY else max(inherited, size)


def restrict() -> Pipe:
    pipe = Pipe(sys.stdin.buffer, sys.stdout.buffer, 4096, 0)
    budget = Budget.model_validate_json(pipe.receive())
    if os.getpgrp() != os.getpid() or pl.thread_pool_size() != budget.threads:
        raise IsolationError("分析进程组或线程数无效")
    resolved_ws: Path | None = None
    if budget.workspace_root is not None:
        if len(sys.argv) < 2 or sys.argv[1] != "plan_ooc":
            raise IsolationError("非外存工作进程禁止挂载独占目录")
        raw_ws = Path(budget.workspace_root)
        if raw_ws.is_symlink():
            raise IsolationError("外存工作目录禁止为符号链接")
        try:
            resolved_ws = raw_ws.resolve(strict=True)
        except OSError as exc:
            raise IsolationError("外存工作目录不存在") from exc
        if resolved_ws.is_symlink() or not resolved_ws.is_dir():
            raise IsolationError("外存工作目录无效")
        for sub_name in ("inputs", "spill", "outputs"):
            sub = resolved_ws / sub_name
            if sub.is_symlink() or not sub.is_dir():
                raise IsolationError("外存工作子目录无效")
        # 预热 DuckDB（在加 import 拦截与采集基线内存前完成动态加载，防止误判工作内存）
        import duckdb

        with duckdb.connect(":memory:") as warm_con:
            warm_con.execute("SELECT 1").fetchall()
    # 在设定 RLIMIT_AS 与采集内存基线前预热 Polars 惰性引擎线程池，避免首次执行把固定线程栈误算进工作内存。
    pl.DataFrame({"_": [0]}).lazy().group_by("_").len().collect()
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (budget.cpu, budget.cpu))
    stack_size(1024**2)
    if sys.platform == "linux":
        if resolved_ws is None:
            virtual = int(Path("/proc/self/statm").read_text().split()[0]) * os.sysconf("SC_PAGE_SIZE")
            # Polars 线程池已就绪。为 DuckDB 查询池、异步池各预留受限栈，计时线程 1 MiB。
            stacks = 2 * budget.threads * _reserve_thread_stack() + 1024**2
            cap = virtual + budget.memory + stacks
            resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    elif sys.platform != "darwin":
        raise IsolationError("不支持当前系统")
    if resolved_ws is not None:
        sys.addaudithook(_make_ooc_restrict_io(resolved_ws))
        pipe.workspace_root = resolved_ws
    else:
        sys.addaudithook(_restrict_io)
    pipe.incoming += budget.input_bytes - 4096
    pipe.cache_incoming = budget.cache_input_bytes
    pipe.outgoing = budget.output_bytes
    pipe.memory = _peak() + budget.memory
    pipe.send(b"ready")
    return pipe
