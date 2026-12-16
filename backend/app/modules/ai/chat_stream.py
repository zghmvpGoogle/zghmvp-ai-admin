"""对话流的背压、会话失效、任务回收及分析帧筛选。内部传输逻辑不注册为 AI 工具。"""

import asyncio
import contextlib
import inspect
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import UUID

from pydantic_ai.ui.vercel_ai.response_types import (
    AbortChunk,
    BaseChunk,
    DataChunk,
    DoneChunk,
    ErrorChunk,
    FinishChunk,
    StartChunk,
    TextDeltaChunk,
    TextEndChunk,
    TextStartChunk,
)
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from app.ai.agent import AiRunDeps
from app.ai.protocol import (
    AiErrorPayload,
    AnalysisAnswer,
    AnalysisClarification,
    AnalysisContextSummary,
    AnalysisProposal,
)
from app.ai.tools.registry import verify_live_ai_session_state
from app.auth.sessions import SESSION_CHANGED_CHANNEL
from app.core.cancellation import await_completion
from app.core.errors import AppError, ErrorCode
from app.core.platform_listener import PlatformNotifyListener
from app.db.ai_enums import AiRunStatus

logger = logging.getLogger(__name__)


class ChatStreamingResponse(StreamingResponse):
    """响应拥有租约，首轮迭代后交给受保护的事件流。保留适配器的编码、响应头和后台任务。"""

    def __init__(
        self,
        response: StreamingResponse,
        chunks: AsyncGenerator[BaseChunk],
        finish_setup_failure: Callable[[bool], Awaitable[None]],
    ) -> None:
        super().__init__(
            response.body_iterator,
            status_code=response.status_code,
            media_type=response.media_type,
            background=response.background,
        )
        self.raw_headers = response.raw_headers
        self._chunks = chunks
        self._finish_setup_failure = finish_setup_failure

    async def _close(self, cancelled: bool) -> None:
        # 未开始的生成器直接 aclose 不会进入 finally。发送帧中断时则主动关闭已接管的流。
        if inspect.getasyncgenstate(self._chunks) == inspect.AGEN_CREATED:
            await self._finish_setup_failure(cancelled)
        else:
            await self._chunks.aclose()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        failure: BaseException | None = None
        try:
            await super().__call__(scope, receive, send)
        except BaseException as exc:
            failure = exc
            raise
        finally:
            if inspect.getasyncgenstate(self._chunks) != inspect.AGEN_CLOSED:
                # 旧版 ASGI 也可能在收到断连后正常返回，此时按取消结算。
                await await_completion(
                    self._close(failure is None or isinstance(failure, asyncio.CancelledError)),
                    cancel_sink=[failure] if isinstance(failure, asyncio.CancelledError) else None,
                )


async def _pump_chat_chunks(
    stream: AsyncIterator[BaseChunk], queue: asyncio.Queue[BaseChunk | BaseException | None]
) -> None:
    """生产者被取消时由消费者观察任务终态，避免向无人读取的满队列写入取消异常。"""
    task = asyncio.current_task()
    try:
        async for chunk in stream:
            if task is not None and task.cancelling():
                raise asyncio.CancelledError
            await queue.put(chunk)
    except BaseException as exc:
        if task is not None and task.cancelling():
            raise
        await queue.put(exc)
    else:
        # 即使上游捕获取消后正常结束，也要保留取消终态。
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        await queue.put(None)


async def guarded_event_stream(
    event_stream: AsyncIterator[BaseChunk],
    *,
    deps: AiRunDeps,
    platform_listener: PlatformNotifyListener | None,
    terminate: Callable[[AiRunStatus, str], Awaitable[None]],
    release_lease: Callable[[], Awaitable[None]],
) -> AsyncGenerator[BaseChunk]:
    """在消费期间持有监听器和生产者，退出时先收回任务，再结算并交还租约。"""
    run_id = deps.run_id
    session_id = deps.session_id
    session_invalidated = asyncio.Event()
    invalidation_errors: list[AppError] = []
    stream_done = asyncio.Event()

    def _trigger_session_invalidation(err: AppError) -> None:
        if not invalidation_errors:
            invalidation_errors.append(err)
        session_invalidated.set()

    def _on_session_changed_notify(raw_payload: str) -> None:
        try:
            parsed = json.loads(raw_payload)
        except json.JSONDecodeError:
            logger.warning("忽略无法解析的 session_changed 通知", extra={"session_id": str(session_id)})
            return
        if not isinstance(parsed, dict) or parsed.get("session_id") != str(session_id):
            return
        reason = str(parsed.get("reason") or "revoked")
        if reason == "stale":
            _trigger_session_invalidation(AppError(ErrorCode.AUTH_SESSION_STALE, "会话状态已变更，已中止当前对话生成"))
        elif reason == "tenant_unavailable":
            _trigger_session_invalidation(
                AppError(ErrorCode.TENANT_UNAVAILABLE, "当前工作区已不可用，已中止当前对话生成")
            )
        else:
            _trigger_session_invalidation(
                AppError(ErrorCode.AUTH_SESSION_REVOKED, "当前会话已失效，已中止当前对话生成")
            )

    # 以 session_changed LISTEN 通知为主通道，低频周期看门狗（5 秒）仅作断线兜底校准，避免高频占用平台连接池
    watchdog_poll_seconds = 5.0

    async def _periodic_session_watchdog() -> None:
        while not stream_done.is_set() and not session_invalidated.is_set():
            try:
                await verify_live_ai_session_state(deps, check_announcement_gate=False)
            except AppError as exc:
                _trigger_session_invalidation(exc)
                return
            except Exception:
                # 看门狗只是 LISTEN 主通道的兜底校准：单次校准失败记录后继续下一轮，不中断正在生成的对话
                logger.exception(
                    "AI 对话会话看门狗校准失败",
                    extra={"tenant_id": str(deps.tenant_id), "run_id": str(run_id), "session_id": str(session_id)},
                )
            try:
                await asyncio.wait_for(stream_done.wait(), timeout=watchdog_poll_seconds)
                return
            except TimeoutError:
                continue

    if platform_listener is not None:
        platform_listener.add_channel_observer(SESSION_CHANGED_CHANNEL, _on_session_changed_notify)

    chunk_queue: asyncio.Queue[BaseChunk | BaseException | None] = asyncio.Queue(maxsize=32)

    watchdog_task = asyncio.create_task(
        _periodic_session_watchdog(),
        name=f"ai-chat-session-watchdog-{run_id}",
    )
    producer_task = asyncio.create_task(
        _pump_chat_chunks(event_stream, chunk_queue),
        name=f"ai-chat-stream-producer-{run_id}",
    )
    invalid_wait_task = asyncio.create_task(
        session_invalidated.wait(),
        name=f"ai-chat-session-invalidated-{run_id}",
    )
    emitted_any = False
    get_task: asyncio.Task[BaseChunk | BaseException | None] | None = None
    interruption: BaseException | None = None

    async def _close_stream() -> None:
        try:
            stream_done.set()
            if platform_listener is not None:
                platform_listener.remove_channel_observer(SESSION_CHANGED_CHANNEL, _on_session_changed_notify)
            pending: list[asyncio.Task[Any]] = [invalid_wait_task, watchdog_task, producer_task]
            if get_task is not None:
                pending.append(get_task)
            for bg_task in pending:
                if not bg_task.done():
                    bg_task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if isinstance(interruption, asyncio.CancelledError | GeneratorExit):
                await terminate(AiRunStatus.STOPPED, "cancelled")
            elif interruption is not None:
                await terminate(AiRunStatus.FAILED, "stream_failed")
        finally:
            await release_lease()

    try:
        while True:
            get_task = asyncio.create_task(chunk_queue.get())
            done, _ = await asyncio.wait(
                {get_task, invalid_wait_task, producer_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if invalid_wait_task in done:
                if not get_task.done():
                    get_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await get_task
                producer_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await producer_task
                await terminate(AiRunStatus.STOPPED, "session_invalidated")
                if emitted_any and invalidation_errors:
                    err = invalidation_errors[0]
                    err_payload = AiErrorPayload(code=err.code, message=err.message, detail=err.detail)
                    yield DataChunk(
                        type="data-ai-error",
                        data=err_payload.model_dump(mode="json"),
                    )
                break

            # 上游可能自行取消且没有结束标记。先按序交付缓冲帧，再传播生产者的终态。
            if producer_task in done and not get_task.done() and chunk_queue.empty():
                producer_task.result()
                break
            item = await get_task
            if item is None:
                break
            if isinstance(item, BaseException):
                raise item
            emitted_any = True
            yield item
    except BaseException as exc:
        interruption = exc
        raise
    finally:
        # 收尾在独立任务完成。已有取消由原调用栈传播，后续取消不得抢先中断收尾。
        await await_completion(
            _close_stream(),
            cancel_sink=[interruption] if isinstance(interruption, asyncio.CancelledError) else None,
        )


_PASSTHROUGH_ANALYSIS_ERROR_REASONS = frozenset(
    {
        "model_access_denied",
        "fallback_model_tier_insufficient",
        "fallback_model_not_authorized",
        "tenant_tier_not_allowed",
        "fallback_tenant_tier_not_allowed",
    }
)

_PASSTHROUGH_ANALYSIS_ERROR_CODES = frozenset(
    {
        ErrorCode.PLAN_LIMIT_EXCEEDED,
        ErrorCode.AUTH_REQUIRED,
        ErrorCode.AUTH_SESSION_REVOKED,
        ErrorCode.AUTH_SESSION_STALE,
        ErrorCode.TENANT_SELECTION_REQUIRED,
        ErrorCode.PASSWORD_CHANGE_REQUIRED,
        ErrorCode.TENANT_UNAVAILABLE,
        ErrorCode.OBJECT_VERSION_CONFLICT,
    }
)


def _safe_analysis_error_payload(event: BaseChunk) -> AiErrorPayload:
    if isinstance(event, DataChunk) and event.type == "data-ai-error":
        try:
            parsed = AiErrorPayload.model_validate(event.data)
        except Exception:
            parsed = None
        if parsed is not None:
            reason = parsed.detail.get("reason") if isinstance(parsed.detail, dict) else None
            if parsed.code in _PASSTHROUGH_ANALYSIS_ERROR_CODES or (
                parsed.code is ErrorCode.PERMISSION_DENIED and reason in _PASSTHROUGH_ANALYSIS_ERROR_REASONS
            ):
                return parsed
    return AiErrorPayload(
        code=ErrorCode.AI_UNAVAILABLE,
        message="分析问答未完成，请检查权限或重新运行汇总节点",
    )


async def analysis_event_stream(stream: AsyncGenerator[BaseChunk], *, run_id: UUID) -> AsyncIterator[BaseChunk]:
    # 只放行提交后由服务端生成的答案。工具参数、思考、原始文本和错误绝不进入浏览器。
    async with contextlib.aclosing(stream) as chunks:
        async for event in chunks:
            if isinstance(event, StartChunk):
                yield StartChunk(message_id=str(run_id))
                yield DataChunk(type="data-analysis-progress", data={"stage": "reading"})
            elif isinstance(event, DataChunk) and event.type == "data-analysis-clarification":
                yield DataChunk(
                    type=event.type,
                    data=AnalysisClarification.model_validate(event.data).model_dump(mode="json"),
                )
            elif isinstance(event, DataChunk) and event.type == "data-analysis-proposal":
                yield DataChunk(
                    type=event.type, data=AnalysisProposal.model_validate(event.data).model_dump(mode="json")
                )
            elif isinstance(event, DataChunk) and event.type == "data-analysis-context":
                yield DataChunk(
                    type=event.type,
                    data=AnalysisContextSummary.model_validate(event.data).model_dump(mode="json"),
                )
            elif isinstance(event, DataChunk) and event.type == "data-analysis-answer":
                checked = AnalysisAnswer.model_validate(event.data)
                yield TextStartChunk(id=str(run_id))
                for line in checked.text.splitlines(keepends=True):
                    yield TextDeltaChunk(id=str(run_id), delta=line)
                yield TextEndChunk(id=str(run_id))
                yield event
            elif (isinstance(event, DataChunk) and event.type == "data-ai-error") or isinstance(
                event, ErrorChunk | AbortChunk
            ):
                safe_payload = _safe_analysis_error_payload(event)
                yield DataChunk(
                    type="data-ai-error",
                    data=safe_payload.model_dump(mode="json"),
                )
                yield ErrorChunk(error_text=safe_payload.message)
                yield DoneChunk()
                return
            elif isinstance(event, FinishChunk):
                yield FinishChunk()
            elif isinstance(event, DoneChunk):
                yield DoneChunk()
