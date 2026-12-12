"""任务登记表、参数结构版本校验与显式重试策略（ADR 0012 显式豁免机制）。"""

import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any
from uuid import UUID

from procrastinate.jobs import Job
from procrastinate.retry import BaseRetryStrategy, RetryDecision
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

logger = logging.getLogger(__name__)

DEFAULT_QUEUE = "default"
MAX_TASK_NAME_LENGTH = 128

# 任务参数结构版本属于后端方案规定的运行期正确性机制，在 ADR 0012 中被显式豁免，
# 并非开发期兼容层：任务必须按已登记版本号解析参数，遇到未登记版本立即以中文原因失败且不重试。


class TaskError(RuntimeError):
    """平台任务队列底座错误基类。"""


class TaskReconciliationRequired(TaskError):
    """业务提交结果待查，由专用对账流程决定任务中心终态。"""


class TaskNonRetryableError(TaskError):
    """不可重试任务错误基类：命中后由重试策略直接中止，不进入退避重试。"""


class UnregisteredPayloadVersionError(TaskNonRetryableError):
    """任务参数缺少版本号、版本号非法或版本号未登记时抛出。"""


class InvalidTaskPayloadError(TaskNonRetryableError):
    """任务参数无法通过对应版本 Pydantic 模型校验时抛出。"""


class UnknownTaskError(TaskNonRetryableError):
    """查询未登记任务名称时抛出。"""


class TaskPayload(BaseModel):
    """任务参数结构基类：所有平台与租户任务参数必须显式携带正整数 payload_version。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    payload_version: int = Field(ge=1, description="任务参数结构版本号（正整数）")

    @field_validator("payload_version", mode="before")
    @classmethod
    def _reject_bool_version(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("任务参数结构版本号 payload_version 必须为正整数")
        return value


class TenantTaskPayload(TaskPayload):
    """带租户编号的任务参数基类：所有租户发件箱与租户作用域任务参数必须继承此类并绑定来源租户。"""

    tenant_id: UUID = Field(description="目标租户编号（必须与发件箱来源租户及平台派发登记 tenant_id 一致）")


def normalize_task_name(name: str) -> str:
    """校验并返回规范化任务名（非空、长度不超过数据库列上限 128）。"""
    normalized = name.strip()
    if not normalized:
        raise ValueError("任务名称不能为空")
    if len(normalized) > MAX_TASK_NAME_LENGTH:
        raise ValueError(f"任务名称长度不能超过 {MAX_TASK_NAME_LENGTH} 个字符")
    return normalized


def validate_queue_name(queue: str) -> str:
    """按 #26 规格统一限定队列名仅允许为 default。"""
    if not isinstance(queue, str) or queue != DEFAULT_QUEUE:
        raise ValueError(f"当前仅允许使用 {DEFAULT_QUEUE!r} 队列，不支持该队列名称")
    return DEFAULT_QUEUE


def extract_payload_version(task_name: str, raw_payload: Mapping[str, object]) -> int:
    """提取并校验任务参数中的 payload_version，不合法时抛出不含原始入参值的中文错误。"""
    if "payload_version" not in raw_payload:
        raise UnregisteredPayloadVersionError(f"任务 {task_name} 缺少参数结构版本号 payload_version")
    raw_version = raw_payload["payload_version"]
    if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
        raise UnregisteredPayloadVersionError(
            f"任务 {task_name} 参数结构版本号 payload_version 非法（类型 {type(raw_version).__name__}），必须为正整数"
        )
    return raw_version


def serialize_task_payload(task_name: str, payload: TaskPayload | Mapping[str, object]) -> dict[str, Any]:
    """将 TaskPayload 或映射转为严格可 JSON 序列化的字典，同时核对正整数 payload_version。"""
    if isinstance(payload, TaskPayload):
        dumped: dict[str, Any] = payload.model_dump(mode="json")
        extract_payload_version(task_name, dumped)
        try:
            json.dumps(dumped, allow_nan=False)
        except TypeError, ValueError:
            raise ValueError(
                f"任务 {task_name} 参数无法序列化为合法 JSON（禁止 NaN、Infinity 或非 JSON 对象）"
            ) from None
        return dumped
    if not isinstance(payload, Mapping):
        raise TypeError("任务参数必须为 TaskPayload 实例或键值映射")
    as_dict: dict[str, Any] = dict(payload)
    extract_payload_version(task_name, as_dict)
    try:
        json.dumps(as_dict, allow_nan=False)
    except TypeError, ValueError:
        raise ValueError(f"任务 {task_name} 参数无法序列化为合法 JSON（禁止 NaN、Infinity 或非 JSON 对象）") from None
    return as_dict


@dataclass(frozen=True)
class TaskRetryPolicy:
    """单类任务的显式重试声明：必须明确最大重试次数与退避间隔（max_retries=0 表示不自动重试）。"""

    max_retries: int
    wait_seconds: int = 0
    linear_wait_seconds: int = 0
    exponential_wait_seconds: int = 0
    retry_exceptions: tuple[type[Exception], ...] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.max_retries, bool) or self.max_retries < 0:
            raise ValueError("最大重试次数 max_retries 不能为负数")
        if (
            isinstance(self.wait_seconds, bool)
            or self.wait_seconds < 0
            or isinstance(self.linear_wait_seconds, bool)
            or self.linear_wait_seconds < 0
            or isinstance(self.exponential_wait_seconds, bool)
            or self.exponential_wait_seconds < 0
        ):
            raise ValueError("退避间隔不能为负数")

    def backoff_seconds(self, completed_attempts: int) -> int:
        exp_part = self.exponential_wait_seconds ** (completed_attempts + 1) if self.exponential_wait_seconds > 0 else 0
        return self.wait_seconds + self.linear_wait_seconds * completed_attempts + exp_part


NO_RETRY = TaskRetryPolicy(max_retries=0)


class PlatformRetryStrategy(BaseRetryStrategy):
    """平台队列统一重试策略：不可重试错误立即终态失败，其余按任务声明的最大重试次数与退避重试。"""

    def __init__(self, policy: TaskRetryPolicy) -> None:
        self.policy = policy

    def get_retry_decision(self, *, exception: BaseException, job: Job) -> RetryDecision | None:
        if isinstance(exception, TaskNonRetryableError):
            return None
        if job.attempts >= self.policy.max_retries:
            return None
        if self.policy.retry_exceptions is not None and not isinstance(exception, self.policy.retry_exceptions):
            return None
        return RetryDecision(retry_in={"seconds": self.policy.backoff_seconds(job.attempts)})


type TaskHandler = Callable[..., Awaitable[object]]


def _validate_payload_models(
    normalized_name: str,
    payload_models: Mapping[int, type[TaskPayload]],
) -> Mapping[int, type[TaskPayload]]:
    if not payload_models:
        raise ValueError(f"任务 {normalized_name} 必须至少登记一个参数结构版本模型")
    validated_models: dict[int, type[TaskPayload]] = {}
    for version, model_cls in payload_models.items():
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError(f"任务 {normalized_name} 参数结构版本号非法，必须为正整数")
        if not (isinstance(model_cls, type) and issubclass(model_cls, TaskPayload)):
            raise TypeError(f"任务 {normalized_name} 版本 v{version} 的模型必须继承 TaskPayload")
        validated_models[version] = model_cls
    return MappingProxyType(validated_models)


def _parse_versioned_payload(
    task_name: str,
    payload_models: Mapping[int, type[TaskPayload]],
    raw_payload: Mapping[str, object],
) -> TaskPayload:
    """按已登记版本映射解析参数；未登记版本或结构不符均立即以不含敏感入参的中文原因失败且不重试。"""
    version = extract_payload_version(task_name, raw_payload)
    model_cls = payload_models.get(version)
    if model_cls is None:
        registered_versions = "、".join(f"v{ver}" for ver in sorted(payload_models))
        raise UnregisteredPayloadVersionError(
            f"任务 {task_name} 收到未登记的参数结构版本（已登记版本：{registered_versions}）"
        )
    try:
        parsed = model_cls.model_validate(raw_payload)
    except ValidationError as exc:
        declared_fields = set(model_cls.model_fields)
        safe_fields = sorted(
            {
                str(err["loc"][0])
                for err in exc.errors()
                if err.get("type") != "extra_forbidden" and err.get("loc") and str(err["loc"][0]) in declared_fields
            }
        )
        has_extra_fields = any(err.get("type") == "extra_forbidden" for err in exc.errors())
        if safe_fields and has_extra_fields:
            fields_display = "、".join(safe_fields)
            raise InvalidTaskPayloadError(
                f"任务 {task_name} 参数结构（v{version}）校验失败：包含未声明字段且字段 {fields_display} 非法"
            ) from None
        if has_extra_fields:
            raise InvalidTaskPayloadError(
                f"任务 {task_name} 参数结构（v{version}）校验失败：包含未声明的额外字段"
            ) from None
        if safe_fields:
            raise InvalidTaskPayloadError(
                f"任务 {task_name} 参数结构（v{version}）校验失败，非法字段：{'、'.join(safe_fields)}"
            ) from None
        raise InvalidTaskPayloadError(f"任务 {task_name} 参数结构（v{version}）校验失败") from None
    if parsed.payload_version != version:
        raise InvalidTaskPayloadError(f"任务 {task_name} 参数结构版本号与模型声明不一致")
    return parsed


@dataclass(frozen=True)
class TaskContract:
    """已登记任务契约（仅含任务名、参数版本映射与队列，供投递校验与后续任务实现共享）。"""

    name: str
    payload_models: Mapping[int, type[TaskPayload]]
    queue: str = DEFAULT_QUEUE

    def parse_payload(self, raw_payload: Mapping[str, object]) -> TaskPayload:
        """按已登记版本映射校验参数，绝不在错误信息中暴露原始入参值。"""
        return _parse_versioned_payload(self.name, self.payload_models, raw_payload)


@dataclass(frozen=True)
class RegisteredTask:
    """已登记任务元数据：绑定“参数版本号 -> 模型”、显式重试策略与异步执行体。"""

    name: str
    payload_models: Mapping[int, type[TaskPayload]]
    retry_policy: TaskRetryPolicy
    handler: TaskHandler
    queue: str = DEFAULT_QUEUE
    lock: str | None = None
    lock_mode: str | None = None
    pass_context: bool = False
    periodic_cron: str | None = None
    periodic_tz: str = "Asia/Shanghai"

    def parse_payload(self, raw_payload: Mapping[str, object]) -> TaskPayload:
        """按已登记版本映射解析参数；未登记版本或结构不符均立即以不含敏感入参的中文原因失败且不重试。"""
        return _parse_versioned_payload(self.name, self.payload_models, raw_payload)


class TaskRegistry:
    """任务登记表：集中登记任务名称、参数版本模型与重试策略（契约与任务体登记顺序无关）。"""

    def __init__(self) -> None:
        self._tasks: dict[str, RegisteredTask] = {}
        self._contracts: dict[str, TaskContract] = {}
        self._explicit_contracts: set[str] = set()

    def register_contract(
        self,
        *,
        name: str,
        payload_models: Mapping[int, type[TaskPayload]],
        queue: str = DEFAULT_QUEUE,
    ) -> TaskContract:
        """登记任务契约（任务名、参数结构版本映射与队列），与 register() 导入顺序无关。

        - 重复显式调用 register_contract(name, ...) 仍 Fail-Fast 抛 ValueError；
        - 若同名任务体已先经 register() 登记，严格核对 queue 与全部版本号 payload_models 完全一致后，
          幂等返回已登记的权威 TaskContract 对象，任一不一致立即抛 ValueError。
        """
        normalized_name = normalize_task_name(name)
        if normalized_name in self._explicit_contracts:
            raise ValueError(f"任务契约已登记：{normalized_name}")
        validated_queue = validate_queue_name(queue)
        validated_models = _validate_payload_models(normalized_name, payload_models)

        existing_task = self._tasks.get(normalized_name)
        if existing_task is not None:
            if existing_task.queue != validated_queue:
                raise ValueError(
                    f"任务 {normalized_name} 契约队列与已登记任务不一致：{validated_queue!r} vs {existing_task.queue!r}"
                )
            if not set(validated_models).issubset(set(existing_task.payload_models)):
                raise ValueError(f"任务 {normalized_name} 契约参数版本集合与已登记任务不一致")
            for ver, contract_model in validated_models.items():
                if existing_task.payload_models.get(ver) is not contract_model:
                    raise ValueError(f"任务 {normalized_name} 参数版本 v{ver} 与已登记任务不一致")
            existing_contract = self._contracts[normalized_name]
            self._explicit_contracts.add(normalized_name)
            return existing_contract

        contract = TaskContract(
            name=normalized_name,
            payload_models=validated_models,
            queue=validated_queue,
        )
        self._contracts[normalized_name] = contract
        self._explicit_contracts.add(normalized_name)
        return contract

    def register(
        self,
        *,
        name: str,
        payload_models: Mapping[int, type[TaskPayload]],
        retry_policy: TaskRetryPolicy,
        handler: TaskHandler,
        queue: str = DEFAULT_QUEUE,
        lock: str | None = None,
        lock_mode: str | None = None,
        pass_context: bool = False,
        periodic_cron: str | None = None,
        periodic_tz: str = "Asia/Shanghai",
    ) -> RegisteredTask:
        normalized_name = normalize_task_name(name)
        if normalized_name in self._tasks:
            raise ValueError(f"任务已登记：{normalized_name}")
        validated_queue = validate_queue_name(queue)
        validated_models = _validate_payload_models(normalized_name, payload_models)
        if not isinstance(retry_policy, TaskRetryPolicy):
            raise TypeError(f"任务 {normalized_name} 必须显式提供 TaskRetryPolicy 重试声明")
        if not inspect.iscoroutinefunction(handler):
            raise TypeError(f"任务 {normalized_name} 执行函数必须为异步函数（async def）")

        existing_contract = self._contracts.get(normalized_name)
        if existing_contract is not None:
            if existing_contract.queue != validated_queue:
                raise ValueError(
                    f"任务 {normalized_name} 队列与已登记契约不一致：{validated_queue!r} vs {existing_contract.queue!r}"
                )
            for ver, contract_model in existing_contract.payload_models.items():
                if validated_models.get(ver) is not contract_model:
                    raise ValueError(f"任务 {normalized_name} 参数版本 v{ver} 与已登记契约不一致")

        registered = RegisteredTask(
            name=normalized_name,
            payload_models=validated_models,
            retry_policy=retry_policy,
            handler=handler,
            queue=validated_queue,
            lock=lock,
            lock_mode=lock_mode,
            pass_context=pass_context,
            periodic_cron=periodic_cron,
            periodic_tz=periodic_tz,
        )
        self._tasks[normalized_name] = registered
        if existing_contract is not None and dict(existing_contract.payload_models) == dict(validated_models):
            self._contracts[normalized_name] = existing_contract
        else:
            self._contracts[normalized_name] = TaskContract(
                name=normalized_name,
                payload_models=validated_models,
                queue=validated_queue,
            )
        return registered

    def get(self, name: str) -> RegisteredTask:
        task = self._tasks.get(name)
        if task is None:
            raise UnknownTaskError(f"未登记的任务：{name}")
        return task

    def get_contract(self, name: str) -> TaskContract | None:
        return self._contracts.get(name)

    def validate_payload(self, name: str, raw_payload: Mapping[str, object]) -> TaskPayload:
        return self.get(name).parse_payload(raw_payload)

    def list_tasks(self) -> tuple[RegisteredTask, ...]:
        return tuple(self._tasks.values())

    def list_contracts(self) -> tuple[TaskContract, ...]:
        return tuple(self._contracts.values())


DEFAULT_TASK_REGISTRY = TaskRegistry()


def register_task(
    *,
    name: str,
    payload_models: Mapping[int, type[TaskPayload]],
    retry_policy: TaskRetryPolicy,
    queue: str = DEFAULT_QUEUE,
    lock: str | None = None,
    lock_mode: str | None = None,
    pass_context: bool = False,
    periodic_cron: str | None = None,
    periodic_tz: str = "Asia/Shanghai",
) -> Callable[[TaskHandler], RegisteredTask]:
    """向全局默认登记表注册平台或租户异步任务的装饰器。"""

    def _decorator(handler: TaskHandler) -> RegisteredTask:
        return DEFAULT_TASK_REGISTRY.register(
            name=name,
            payload_models=payload_models,
            retry_policy=retry_policy,
            handler=handler,
            queue=queue,
            lock=lock,
            lock_mode=lock_mode,
            pass_context=pass_context,
            periodic_cron=periodic_cron,
            periodic_tz=periodic_tz,
        )

    return _decorator
