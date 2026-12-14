"""转交循环在轮次间使用更新后的配置，显式覆盖仍保持固定。"""

import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.tasks import outbox_relay as relay


@pytest.mark.parametrize("override", [False, True])
def test_relay_reads_current_settings_each_round(override: bool) -> None:
    class Done(Exception):
        pass

    sleep = AsyncMock(side_effect=[None, Done])
    scan = AsyncMock()
    with (
        patch.object(relay, "get_outbox_relay_interval_seconds", side_effect=[1, 3]),
        patch.object(relay, "get_outbox_relay_batch_size", side_effect=[20, 40]),
        patch.object(relay, "relay_all_ready_tenants_once", scan),
        patch.object(relay.asyncio, "sleep", sleep),
        pytest.raises(Done),
    ):
        asyncio.run(
            relay.run_outbox_relay_loop(
                Mock(), interval_seconds=0.5 if override else None, batch_size=7 if override else None
            )
        )
    assert [c.kwargs["batch_size"] for c in scan.await_args_list] == ([7, 7] if override else [20, 40])
    assert [c.args[0] for c in sleep.await_args_list] == ([0.5, 0.5] if override else [1, 3])
