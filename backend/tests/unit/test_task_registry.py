"""任务登记表、参数结构版本与重试策略单测。"""

from collections.abc import Awaitable
from typing import Literal
from uuid import uuid4

import pytest
from procrastinate.jobs import Job
from pydantic import ValidationError

from app.tasks.app import sqlalchemy_url_to_psycopg_conninfo
from app.tasks.contracts import TENANT_PROVISION_CONTRACT, TENANT_PROVISION_TASK_NAME, TenantProvisionPayload
from app.tasks.registry import (
    DEFAULT_QUEUE,
    DEFAULT_TASK_REGISTRY,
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


def test_registry_parses_registered_versions_and_rejects_unknown_version_without_leaking_input() -> None:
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

    with pytest.raises(UnregisteredPayloadVersionError, match="未登记的参数结构版本") as exc_unreg:
        registered.parse_payload({"payload_version": 998877, "message": "未来版本"})
    assert "998877" not in str(exc_unreg.value)
    assert "v1、v2" in str(exc_unreg.value)

    with pytest.raises(UnregisteredPayloadVersionError, match="缺少参数结构版本号"):
        registered.parse_payload({"message": "缺版本号"})

    with pytest.raises(UnregisteredPayloadVersionError, match="必须为正整数") as exc_bad_type:
        registered.parse_payload({"payload_version": "SECRET_RAW_VER_TOKEN", "message": "非法字符串版本"})
    assert "SECRET_RAW_VER_TOKEN" not in str(exc_bad_type.value)

    with pytest.raises(InvalidTaskPayloadError, match="校验失败") as exc_invalid:
        registered.parse_payload({"payload_version": 2, "message": "SECRET_PAYLOAD_VALUE"})
    assert "SECRET_PAYLOAD_VALUE" not in str(exc_invalid.value)

    with pytest.raises(InvalidTaskPayloadError, match="未声明") as exc_extra_key:
        registered.parse_payload({"payload_version": 1, "message": "ok", "EXTRA_KEY_MARKER": "secret"})
    assert "EXTRA_KEY_MARKER" not in str(exc_extra_key.value)


def test_registry_rejects_duplicate_invalid_queue_or_sync_task_definitions() -> None:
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

    for bad_queue in ("other", "", " default "):
        with pytest.raises(ValueError, match="仅允许使用 'default' 队列"):
            registry.register(
                name=f"demo.bad_queue.{bad_queue or 'empty'}",
                payload_models={1: _SamplePayloadV1},
                retry_policy=NO_RETRY,
                handler=_handler,
                queue=bad_queue,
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

    assert strategy.get_retry_decision(exception=RuntimeError("临时抖动"), job=_make_job(attempts=0)) is not None
    assert strategy.get_retry_decision(exception=RuntimeError("临时抖动"), job=_make_job(attempts=1)) is not None
    assert strategy.get_retry_decision(exception=RuntimeError("临时抖动"), job=_make_job(attempts=2)) is None

    no_retry_strategy = PlatformRetryStrategy(NO_RETRY)
    assert no_retry_strategy.get_retry_decision(exception=RuntimeError("失败"), job=_make_job(attempts=0)) is None


def test_sqlalchemy_url_to_psycopg_conninfo_hides_raw_url_on_error() -> None:
    secret_pw = "super_secret_url_pw_1234"
    with pytest.raises(ValueError, match="格式无效") as exc_info:
        sqlalchemy_url_to_psycopg_conninfo(f"postgresql+psycopg://user:{secret_pw}@host:badport/db")
    assert secret_pw not in str(exc_info.value)


def test_task_contract_registration_and_tenant_provision_contract_validation() -> None:
    contract = DEFAULT_TASK_REGISTRY.get_contract(TENANT_PROVISION_TASK_NAME)
    assert contract is TENANT_PROVISION_CONTRACT
    assert contract is not None
    assert contract.name == "tenants.provision"
    assert contract.queue == DEFAULT_QUEUE
    assert set(contract.payload_models) == {1}

    tenant_id = uuid4()
    attempt_id = uuid4()
    actor_id = uuid4()
    parsed = contract.parse_payload(
        {
            "payload_version": 1,
            "tenant_id": str(tenant_id),
            "attempt_id": str(attempt_id),
            "initiated_by_account_id": str(actor_id),
        }
    )
    assert isinstance(parsed, TenantProvisionPayload)
    assert parsed.tenant_id == tenant_id
    assert parsed.attempt_id == attempt_id
    assert parsed.initiated_by_account_id == actor_id

    # 绝不允许夹带初始密码或哈希等未声明字段
    with pytest.raises(InvalidTaskPayloadError, match="未声明") as exc_extra:
        contract.parse_payload(
            {
                "payload_version": 1,
                "tenant_id": str(tenant_id),
                "attempt_id": str(attempt_id),
                "initiated_by_account_id": str(actor_id),
                "initial_admin_password": "SECRET_NEVER_LEAK",
            }
        )
    assert "SECRET_NEVER_LEAK" not in str(exc_extra.value)

    with pytest.raises(UnregisteredPayloadVersionError, match="未登记的参数结构版本"):
        contract.parse_payload(
            {
                "payload_version": 2,
                "tenant_id": str(tenant_id),
                "attempt_id": str(attempt_id),
                "initiated_by_account_id": str(actor_id),
            }
        )

    # 本地登记表：先登记契约，后续挂载异步执行体（开通任务模式）必须与契约一致
    local_registry = TaskRegistry()
    local_registry.register_contract(name="demo.contract", payload_models={1: _SamplePayloadV1})
    with pytest.raises(ValueError, match="已登记"):
        local_registry.register_contract(name="demo.contract", payload_models={1: _SamplePayloadV1})

    async def _handler(_payload: TaskPayload) -> None:
        return None

    with pytest.raises(ValueError, match="与已登记契约不一致"):
        local_registry.register(
            name="demo.contract",
            payload_models={1: _SamplePayloadV2},
            retry_policy=NO_RETRY,
            handler=_handler,
        )

    bound = local_registry.register(
        name="demo.contract",
        payload_models={1: _SamplePayloadV1, 2: _SamplePayloadV2},
        retry_policy=NO_RETRY,
        handler=_handler,
    )
    assert bound.name == "demo.contract"

    # 反序场景：先 register() 登记任务体，再 register_contract() 登记契约（开通 worker 导入顺序）
    reverse_registry = TaskRegistry()
    reverse_bound = reverse_registry.register(
        name="demo.reverse",
        payload_models={1: _SamplePayloadV1},
        retry_policy=NO_RETRY,
        handler=_handler,
    )
    contract_before = reverse_registry.get_contract("demo.reverse")
    assert contract_before is not None

    # 一致契约：幂等返回权威同一 TaskContract 对象，不抛错
    contract_after = reverse_registry.register_contract(
        name="demo.reverse",
        payload_models={1: _SamplePayloadV1},
    )
    assert contract_after is contract_before
    assert reverse_registry.get_contract("demo.reverse") is contract_after
    assert reverse_registry.get("demo.reverse") is reverse_bound

    # 重复显式调用 register_contract() 仍必须抛 ValueError
    with pytest.raises(ValueError, match="任务契约已登记"):
        reverse_registry.register_contract(
            name="demo.reverse",
            payload_models={1: _SamplePayloadV1},
        )

    # 先 register() 再 register_contract() 时模型或版本集合不一致 -> 立即 Fail-Fast 抛 ValueError
    mismatch_registry = TaskRegistry()
    mismatch_registry.register(
        name="demo.mismatch",
        payload_models={1: _SamplePayloadV1},
        retry_policy=NO_RETRY,
        handler=_handler,
    )
    with pytest.raises(ValueError, match="与已登记任务不一致"):
        mismatch_registry.register_contract(
            name="demo.mismatch",
            payload_models={1: _SamplePayloadV2},
        )
    with pytest.raises(ValueError, match="参数版本集合与已登记任务不一致"):
        mismatch_registry.register_contract(
            name="demo.mismatch",
            payload_models={1: _SamplePayloadV1, 2: _SamplePayloadV2},
        )

    # 同版本集合先契约后任务体：保持同一权威 TaskContract 对象不覆盖
    same_ver_registry = TaskRegistry()
    c_first = same_ver_registry.register_contract(name="demo.same", payload_models={1: _SamplePayloadV1})
    same_ver_registry.register(
        name="demo.same",
        payload_models={1: _SamplePayloadV1},
        retry_policy=NO_RETRY,
        handler=_handler,
    )
    assert same_ver_registry.get_contract("demo.same") is c_first

    # 双向顺序对称性（#86）：任务体覆盖契约全部版本时，先 register 后 register_contract 同样放行并保留权威契约
    superset_reverse = TaskRegistry()
    superset_reverse.register(
        name="demo.superset",
        payload_models={1: _SamplePayloadV1, 2: _SamplePayloadV2},
        retry_policy=NO_RETRY,
        handler=_handler,
    )
    superset_before = superset_reverse.get_contract("demo.superset")
    assert superset_before is not None
    superset_after = superset_reverse.register_contract(
        name="demo.superset",
        payload_models={1: _SamplePayloadV1},
    )
    assert superset_after is superset_before
    assert set(superset_after.payload_models) == {1, 2}

    # 反方向（契约声明了任务体不支持的版本）两种顺序均必须 Fail-Fast 抛 ValueError
    missing_ver_forward = TaskRegistry()
    missing_ver_forward.register_contract(
        name="demo.missing",
        payload_models={1: _SamplePayloadV1, 2: _SamplePayloadV2},
    )
    with pytest.raises(ValueError, match="参数版本 v2 与已登记契约不一致"):
        missing_ver_forward.register(
            name="demo.missing",
            payload_models={1: _SamplePayloadV1},
            retry_policy=NO_RETRY,
            handler=_handler,
        )


def test_all_registered_periodic_tasks_accept_procrastinate_timestamp_and_dispatch_payload_stays_strict() -> None:
    import procrastinate

    from app.modules.analysis.phase3_schedules_schemas import (
        PeriodicAnalysisScheduleDispatchPayload as ModulePeriodicDispatchPayload,
    )
    from app.tasks.analysis_schedules import (
        ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME,
    )
    from app.tasks.analysis_schedules import (
        PeriodicAnalysisScheduleDispatchPayload as TaskPeriodicDispatchPayload,
    )
    from app.tasks.app import TASK_MODULE_PATHS, bind_tasks_to_app, import_task_modules

    import_task_modules(TASK_MODULE_PATHS)
    proc_app = procrastinate.App(connector=procrastinate.PsycopgConnector())
    bind_tasks_to_app(proc_app, DEFAULT_TASK_REGISTRY)

    periodic_entries = sorted(proc_app.periodic_registry.periodic_tasks.items())
    periodic_names = {task_name for (task_name, _periodic_id), _pt in periodic_entries}
    assert ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME in periodic_names

    # 全部已注册周期任务均能解析 Procrastinate periodic 注入的整型 timestamp 及手工省略形态，且拒绝未声明额外字段
    for (task_name, _periodic_id), periodic_task in periodic_entries:
        registered = DEFAULT_TASK_REGISTRY.get(task_name)
        base_kwargs = dict(periodic_task.configure_kwargs.get("task_kwargs") or {})
        assert base_kwargs == {"payload_version": 1}, f"{task_name} periodic task_kwargs 异常：{base_kwargs!r}"

        parsed_ts = registered.parse_payload({**base_kwargs, "timestamp": 1797578280})
        assert parsed_ts.model_dump()["timestamp"] == 1797578280

        parsed_omitted = registered.parse_payload(base_kwargs)
        assert parsed_omitted.model_dump()["timestamp"] is None

        parsed_none = registered.parse_payload({**base_kwargs, "timestamp": None})
        assert parsed_none.model_dump()["timestamp"] is None

        with pytest.raises(InvalidTaskPayloadError, match="未声明") as exc_extra:
            registered.parse_payload({**base_kwargs, "timestamp": 1797578280, "unexpected_secret": "SECRET_MARKER"})
        assert "SECRET_MARKER" not in str(exc_extra.value)

    # analysis.dispatch_due_schedules 自身（任务注册处与模块 schema 两处定义）严格校验不放宽
    dispatch_task = DEFAULT_TASK_REGISTRY.get(ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME)
    parsed_zero = dispatch_task.parse_payload({"payload_version": 1, "timestamp": 0})
    assert isinstance(parsed_zero, TaskPeriodicDispatchPayload)
    assert parsed_zero.timestamp == 0
    assert ModulePeriodicDispatchPayload.model_validate({"payload_version": 1, "timestamp": 1797578280}).timestamp == (
        1797578280
    )
    assert ModulePeriodicDispatchPayload.model_validate({"payload_version": 1}).timestamp is None
    assert TaskPeriodicDispatchPayload.model_validate({"payload_version": 1, "timestamp": 1797578280}).timestamp == (
        1797578280
    )

    for bad_ts in (True, False, "1797578280", 1797578280.5, -1):
        with pytest.raises(InvalidTaskPayloadError, match="timestamp") as exc_bad_ts:
            dispatch_task.parse_payload({"payload_version": 1, "timestamp": bad_ts})
        assert "1797578280" not in str(exc_bad_ts.value)
        with pytest.raises(ValidationError):
            ModulePeriodicDispatchPayload.model_validate({"payload_version": 1, "timestamp": bad_ts})

    with pytest.raises(UnregisteredPayloadVersionError, match="缺少参数结构版本号"):
        dispatch_task.parse_payload({"timestamp": 1797578280})
    with pytest.raises(UnregisteredPayloadVersionError, match="未登记的参数结构版本"):
        dispatch_task.parse_payload({"payload_version": 2, "timestamp": 1797578280})
    with pytest.raises(UnregisteredPayloadVersionError, match="必须为正整数"):
        dispatch_task.parse_payload({"payload_version": True, "timestamp": 1797578280})
