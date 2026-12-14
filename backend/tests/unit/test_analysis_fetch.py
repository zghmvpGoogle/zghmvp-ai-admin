"""外表读取的同步驱动退出前，外层协程必须继续持有分析名额。"""

import asyncio
from threading import Event
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import polars as pl
import pytest

from app.modules.data_sources import service


@pytest.mark.parametrize("fail", [False, True])
def test_cancelled_fetch_finishes_after_connection_cleanup(fail: bool) -> None:
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()
        closed = Event()

        def query(*_args: object, **_options: object) -> pl.DataFrame:
            try:
                loop.call_soon_threadsafe(started.set)
                assert release.wait(5)
                if fail:
                    raise OSError("模拟驱动退出时异常")
                return pl.DataFrame({"value": [1]})
            finally:
                closed.set()

        with (
            patch.object(service, "_prepare_readonly_fetch_context", new=AsyncMock(return_value=Mock())),
            patch.object(service, "_execute_readonly_fetch_sync", side_effect=query),
        ):
            task = asyncio.create_task(
                service.extract_analysis_columns(
                    Mock(),
                    tenant_id=uuid4(),
                    source_id=uuid4(),
                    secret_box=Mock(),
                    settings=Mock(),
                    table="metrics",
                    columns=["value"],
                    timeout=1,
                    max_rows=1,
                )
            )
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done()
                    assert not closed.is_set()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert closed.is_set()

    asyncio.run(scenario())
