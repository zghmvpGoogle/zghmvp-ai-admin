"""需要等到资源释放才能向调用方传播取消的任务。"""

import asyncio
from collections.abc import Coroutine


async def await_completion[T](
    coro: Coroutine[object, object, T],
    *,
    cancel_sink: list[asyncio.CancelledError] | None = None,
) -> T:
    """保留第一次外层取消。多步收尾的调用方传入列表，在最后一步之后自行传播。"""
    task = asyncio.create_task(coro)
    cancellations = [] if cancel_sink is None else cancel_sink
    while not task.done():
        try:
            # 取消等待者不取消被等待的任务。重复取消也必须等到驱动返回或清理完成。
            await asyncio.wait((task,))
        except asyncio.CancelledError as exc:
            if not cancellations:
                cancellations.append(exc)
    if cancel_sink is None and cancellations and not task.cancelled():
        raise cancellations[0] from task.exception()
    return task.result()
