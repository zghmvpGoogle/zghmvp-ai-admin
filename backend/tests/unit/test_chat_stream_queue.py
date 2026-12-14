"""验证对话流背压时的取消和异常传播。"""

import asyncio
from collections.abc import AsyncIterator

from pydantic_ai.ui.vercel_ai.response_types import BaseChunk, DoneChunk

from app.modules.ai.chat_stream import _pump_chat_chunks


def test_chat_producer_cancels_even_when_queue_is_full() -> None:
    async def check() -> None:
        full = asyncio.Event()
        queue: asyncio.Queue[BaseChunk | BaseException | None] = asyncio.Queue(32)

        async def stream() -> AsyncIterator[BaseChunk]:
            for _ in range(32):
                yield DoneChunk()
            full.set()
            yield DoneChunk()

        producer = asyncio.create_task(_pump_chat_chunks(stream(), queue))
        await full.wait()
        assert queue.full()
        producer.cancel()
        done, _ = await asyncio.wait({producer}, timeout=1)
        assert producer in done
        assert producer.cancelled()
        assert queue.full()

    asyncio.run(check())


def test_chat_producer_delivers_upstream_error_after_buffered_chunks() -> None:
    async def check() -> None:
        queue: asyncio.Queue[BaseChunk | BaseException | None] = asyncio.Queue(1)
        failure = RuntimeError("上游流中断")

        async def stream() -> AsyncIterator[BaseChunk]:
            yield DoneChunk()
            raise failure

        producer = asyncio.create_task(_pump_chat_chunks(stream(), queue))
        assert isinstance(await queue.get(), DoneChunk)
        assert await queue.get() is failure
        await producer

    asyncio.run(check())


def test_upstream_ending_on_cancel_does_not_wait_for_a_full_queue() -> None:
    async def check() -> None:
        queue: asyncio.Queue[BaseChunk | BaseException | None] = asyncio.Queue(1)
        waiting = asyncio.Event()

        async def stream() -> AsyncIterator[BaseChunk]:
            yield DoneChunk()
            waiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return

        producer = asyncio.create_task(_pump_chat_chunks(stream(), queue))
        await waiting.wait()
        producer.cancel()
        done, _ = await asyncio.wait({producer}, timeout=1)
        assert producer in done
        assert producer.cancelled()
        assert queue.full()

    asyncio.run(check())
