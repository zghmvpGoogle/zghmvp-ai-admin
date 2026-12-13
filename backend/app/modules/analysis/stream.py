"""原执行请求的逐行 JSON 响应。队列只属于本次请求，不写入状态表，也不注册为 AI 工具。"""

import asyncio
from collections.abc import AsyncIterator, Coroutine
from queue import SimpleQueue
from typing import Any, Literal
from uuid import UUID

from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from starlette.types import Receive, Scope, Send

from app.core.errors import AppError, ErrorCode, ErrorResponse
from app.engine.analytics.isolation import LimitExceeded
from app.modules.analysis.schemas import RUN_STREAM_MEDIA_TYPE, AnalysisResult, NodeResult, RunStatus


class _Port(BaseModel):
    type: Literal["port"] = "port"
    run_id: UUID
    node: NodeResult


class _Address(BaseModel):
    node_id: str
    port: str
    evidence: str | None


class _Done(BaseModel):
    type: Literal["done"] = "done"
    run_id: UUID
    status: RunStatus
    candidate: bool
    ports: list[_Address]


class _Failure(BaseModel):
    type: Literal["error"] = "error"
    run_id: UUID
    status_code: int
    error: ErrorResponse


def _line(frame: BaseModel) -> bytes:
    return frame.model_dump_json().encode() + b"\n"


class RunStream:
    def __init__(self, identifier: UUID) -> None:
        self.identifier = identifier
        self._staged: SimpleQueue[bytes] = SimpleQueue()
        self._ready: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._size = 0
        self._terminal: bytes | None = None

    def stage(self, node: NodeResult, budget: int) -> None:
        # 计算线程立即序列化，避免后续签发凭据时修改已排队的内容。
        data = _Port(run_id=self.identifier, node=node).model_dump_json(exclude={"node": {"evidence"}}).encode() + b"\n"
        self._size += len(data)
        if self._size > budget:
            raise LimitExceeded("分析响应超过字节上限")
        self._staged.put(data)

    def flush(self) -> None:
        # 仅在事件循环中、核对取消标记后发布。
        while not self._staged.empty():
            self._ready.put_nowait(self._staged.get_nowait())

    def prepare(self, result: AnalysisResult, status: RunStatus, candidate: bool, budget: int) -> None:
        # 终帧只携带端口顺序和凭据。提交审计前检查整条流的体积，提交后才允许发出。
        data = _line(
            _Done(
                run_id=self.identifier,
                status=status.model_copy(update={"state": "succeeded"}),
                candidate=candidate,
                ports=[_Address(node_id=n.node_id, port=n.port, evidence=n.evidence) for n in result.nodes],
            )
        )
        if self._size + len(data) > budget:
            raise AppError(ErrorCode.ANALYSIS_LIMIT, "分析响应超过字节上限，请缩小范围")
        self._terminal = data

    async def _execute(self, work: Coroutine[Any, Any, AnalysisResult]) -> None:
        try:
            result = await work
            if not result.status or result.status.state != "succeeded" or not self._terminal:
                raise RuntimeError("分析运行缺少成功终态")
            self.flush()
            self._ready.put_nowait(self._terminal)
        finally:
            self._ready.put_nowait(None)

    async def _body(self, first: bytes, task: asyncio.Task[None]) -> AsyncIterator[bytes]:
        yield first
        while (line := await self._ready.get()) is not None:
            yield line
        try:
            task.result()
        except AppError as exc:
            yield _line(
                _Failure(
                    run_id=self.identifier,
                    status_code=exc.status_code,
                    error=ErrorResponse(code=exc.code, message=exc.message, detail=exc.detail),
                )
            )

    async def open(self, work: Coroutine[Any, Any, AnalysisResult]) -> StreamingResponse:
        task = asyncio.create_task(self._execute(work))
        try:
            # 首个已核准端口到达前仍走标准 HTTP 异常处理，保留鉴权、冲突和准入错误码。
            first = await self._ready.get()
            if first is None:
                task.result()
                raise RuntimeError("分析运行未返回端口")
            return _Response(self._body(first, task), task)
        except BaseException:
            await _stop(task)
            raise


async def _stop(task: asyncio.Task[None]) -> None:
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class _Response(StreamingResponse):
    def __init__(self, body: AsyncIterator[bytes], task: asyncio.Task[None]) -> None:
        super().__init__(
            body, media_type=RUN_STREAM_MEDIA_TYPE, headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        )
        self._task = task

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # 断连可能发生在发送响应头或写出一行期间，不能只依赖异步生成器析构。
            await _stop(self._task)
