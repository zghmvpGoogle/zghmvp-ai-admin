"""任务登记表、参数结构版本与重试策略单测。"""

from collections.abc import Awaitable
from typing import Literal

import pytest
from procrastinate.jobs import Job
from pydantic import ValidationError

from app.tasks.registry import (
    DEFAULT_QUEUE,
    NO_RETRY,
    InvalidTaskPayloadError,
    PlatformRetryStrategy,
    TaskPayload,
    TaskRegistry,
    TaskRetryPolicy,
    UnknownTaskError,
    UnregisteredPayloadVersionError,
)


class _SamplePayloadV1(TaskPayload):
    payload_version: Literal[1] = 1
    message: str


class _SamplePayloadV2(TaskPayload):
    payload_version: Literal[2] = 2
    message: str
    count: int


def _make_job(*, attempts: int) -> Job:
    return Job(
        id=1,
        queue=DEFAULT_QUEUE,
        lock=None,
        queueing_lock=None,
        task_name="sample.task",
        attempts=attempts,
    )


def test_task_payload_rejects_non_positive_or_bool_version() -> None:
    with pytest.raises(ValidationError):
        TaskPayload(payload_version=0)
    with pytest.raises(ValidationError):
        TaskPayload(payload_version=-1)
    with pytest.raises(ValidationError):
        TaskPayload.model_validate({"payload_version": True})


def test_registry_parses_registered_versions_and_rejects_unknown_version_in_chinese() -> None:
    registry = TaskRegistry()

    async def _handler(_payload: TaskPayload) -> None:
        return None

    registered = registry.register(
        name="demo.versioned",
        payload_models={1: _SamplePayloadV1, 2: _SamplePayloadV2},
        retry_policy=TaskRetryPolicy(max_retries=3, wait_seconds=5),
        handler=_handler,
    )

    assert registered.queue == DEFAULT_QUEUE
    v1 = registered.parse_payload({"payload_version": 1, "message": "你好"})
    assert isinstance(v1, _SamplePayloadV1)
    assert v1.message == "你好"

    v2 = registered.parse_payload({"payload_version": 2, "message": "世界", "count": 3})
    assert isinstance(v2, _SamplePayloadV2)
    assert v2.count == 3

    with pytest.raises(UnregisteredPayloadVersionError, match="未登记的参数结构版本 v99"):
        registered.parse_payload({"payload_version": 99, "message": "未来版本"})

    with pytest.raises(UnregisteredPayloadVersionError, match="缺少参数结构版本号"):
        registered.parse_payload({"message": "缺版本号"})

    with pytest.raises(UnregisteredPayloadVersionError, match="必须为正整数"):
        registered.parse_payload({"payload_version": True, "message": "布尔值"})

    with pytest.raises(InvalidTaskPayloadError, match="校验失败"):
        registered.parse_payload({"payload_version": 2, "message": "缺 count"})


def test_registry_rejects_duplicate_or_invalid_task_definitions() -> None:
    registry = TaskRegistry()

    async def _handler(_payload: TaskPayload) -> None:
        return None

    def _sync_handler(_payload: TaskPayload) -> Awaitable[object]:
        raise AssertionError("同步函数不应被登记或调用")

    registry.register(
        name="demo.unique",
        payload_models={1: _SamplePayloadV1},
        retry_policy=NO_RETRY,
        handler=_handler,
    )

    with pytest.raises(ValueError, match="已登记"):
        registry.register(
            name="demo.unique",
            payload_models={1: _SamplePayloadV1},
            retry_policy=NO_RETRY,
            handler=_handler,
        )

    with pytest.raises(ValueError, match="至少登记一个"):
        registry.register(
            name="demo.empty_models",
            payload_models={},
            retry_policy=NO_RETRY,
            handler=_handler,
        )

    with pytest.raises(TypeError, match="异步函数"):
        registry.register(
            name="demo.sync",
            payload_models={1: _SamplePayloadV1},
            retry_policy=NO_RETRY,
            handler=_sync_handler,
        )

    with pytest.raises(UnknownTaskError, match="未登记的任务"):
        registry.get("demo.nonexistent")


def test_retry_policy_backoff_and_non_retryable_short_circuit() -> None:
    with pytest.raises(ValueError, match="不能为负数"):
        TaskRetryPolicy(max_retries=-1)
    with pytest.raises(ValueError, match="不能为负数"):
        TaskRetryPolicy(max_retries=1, wait_seconds=-1)

    policy = TaskRetryPolicy(max_retries=2, wait_seconds=2, linear_wait_seconds=3, exponential_wait_seconds=2)
    assert policy.backoff_seconds(0) == 2 + 0 + 2
    assert policy.backoff_seconds(1) == 2 + 3 + 4

    strategy = PlatformRetryStrategy(policy)
    # 不可重试错误（如未登记参数版本）必须立即终止，绝不进入重试
    assert (
        strategy.get_retry_decision(
            exception=UnregisteredPayloadVersionError("未登记版本"),
            job=_make_job(attempts=0),
        )
        is None
    )
    assert (
        strategy.get_retry_decision(
            exception=InvalidTaskPayloadError("参数非法"),
            job=_make_job(attempts=0),
        )
        is None
    )

    # 可重试错误遵守 max_retries 上限
    assert strategy.get_retry_decision(exception=RuntimeError("临时抖动"), job=_make_job(attempts=0)) is not None
    assert strategy.get_retry_decision(exception=RuntimeError("临时抖动"), job=_make_job(attempts=1)) is not None
    assert strategy.get_retry_decision(exception=RuntimeError("临时抖动"), job=_make_job(attempts=2)) is None

    # NO_RETRY（max_retries=0）首轮失败即不重试
    no_retry_strategy = PlatformRetryStrategy(NO_RETRY)
    assert no_retry_strategy.get_retry_decision(exception=RuntimeError("失败"), job=_make_job(attempts=0)) is None
