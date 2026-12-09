"""任务中心底座：任务类型登记、状态机与进度节流、单出口 SSE 推送、手动重试与跨工作区查询。

不注册为 AI 工具：任务中心状态变更与底层派发记录仅供任务执行体与 tasks/tenants/exports 服务调用。
"""

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import PLATFORM_TASK_READ, TASK_ITEM_READ
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount
from app.db.platform.auth_sessions import SessionType
from app.db.platform.task_dispatches import TaskDispatch, TaskStatus, TaskVisibility
from app.db.tenant.employees import Employee
from app.notifications.links import LinkTarget, NotificationLink
from app.notifications.notify import AccountRecipient, EmployeeRecipient, notify, notify_platform
from app.notifications.sse import SseTaskUpdatedData, emit_sse_event_in_session
from app.notifications.templates import TemplateCode
from app.tenancy import open_tenant_session

logger = logging.getLogger(__name__)

SAFE_TECHNICAL_FAILURE_MESSAGE: Final[str] = "系统繁忙，请稍后重试"
PROGRESS_ROW_THROTTLE: Final[int] = 500
PROGRESS_PERCENT_THROTTLE: Final[int] = 5

type TaskResultActionType = Literal["download_export", "open_tenant_progress"]
type UtcClock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TaskWorkspace(StrEnum):
    """任务所属工作区类别（严格隔离平台管理与租户工作区可见性）。"""

    PLATFORM = "platform"
    TENANT = "tenant"


@dataclass(frozen=True, slots=True)
class TaskKindDescriptor:
    """已登记任务类型的展示元数据、工作区归属与交互动作声明。"""

    kind: str
    kind_label: str
    workspace: TaskWorkspace
    default_visibility: TaskVisibility
    progress_total_known: bool
    retry_operation: str | None = None
    result_action_type: TaskResultActionType | None = None


_TASK_KIND_REGISTRY: dict[str, TaskKindDescriptor] = {}


def register_task_kind(descriptor: TaskKindDescriptor) -> TaskKindDescriptor:
    """向全局任务类型登记表注册一种任务类型（重复登记同配置幂等，冲突抛错）。"""
    clean_kind = descriptor.kind.strip()
    if not clean_kind:
        raise ValueError("任务类型 kind 不能为空")
    existing = _TASK_KIND_REGISTRY.get(clean_kind)
    if existing is not None:
        if existing != descriptor:
            raise ValueError(f"任务类型 {clean_kind!r} 已存在不同声明，禁止覆盖")
        return existing
    _TASK_KIND_REGISTRY[clean_kind] = descriptor
    return descriptor


def get_task_kind_descriptor(kind: str) -> TaskKindDescriptor:
    descriptor = _TASK_KIND_REGISTRY.get(kind)
    if descriptor is None:
        raise ValueError(f"任务类型 {kind!r} 未在任务中心登记，禁止投递或展示")
    return descriptor


def find_task_kind_descriptor(kind: str) -> TaskKindDescriptor | None:
    return _TASK_KIND_REGISTRY.get(kind)


def list_registered_task_kinds() -> tuple[TaskKindDescriptor, ...]:
    return tuple(_TASK_KIND_REGISTRY.values())


def _kinds_for_workspace(workspace: TaskWorkspace) -> tuple[str, ...]:
    return tuple(sorted(k for k, desc in _TASK_KIND_REGISTRY.items() if desc.workspace is workspace))


# 登记 v1 已签定任务类型（S2 开通、S3A 导出、S5A 留存清理）
for _builtin_kind in (
    TaskKindDescriptor(
        kind="tenants.provision",
        kind_label="租户开通",
        workspace=TaskWorkspace.PLATFORM,
        default_visibility=TaskVisibility.LISTED,
        progress_total_known=True,
        retry_operation="retryTenantProvisioning",
        result_action_type="open_tenant_progress",
    ),
    TaskKindDescriptor(
        kind="tenants.drop_database",
        kind_label="删除租户数据库",
        workspace=TaskWorkspace.PLATFORM,
        default_visibility=TaskVisibility.SYSTEM,
        progress_total_known=False,
    ),
    TaskKindDescriptor(
        kind="exports.generate",
        kind_label="数据导出",
        workspace=TaskWorkspace.TENANT,
        default_visibility=TaskVisibility.LISTED,
        progress_total_known=True,
        retry_operation="retryEmployeeExport",
        result_action_type="download_export",
    ),
    TaskKindDescriptor(
        kind="audit.platform_retention",
        kind_label="平台审计留存清理",
        workspace=TaskWorkspace.PLATFORM,
        default_visibility=TaskVisibility.SYSTEM,
        progress_total_known=False,
    ),
    TaskKindDescriptor(
        kind="retention.tenant_fanout",
        kind_label="租户留存清理分发",
        workspace=TaskWorkspace.PLATFORM,
        default_visibility=TaskVisibility.SYSTEM,
        progress_total_known=False,
    ),
    TaskKindDescriptor(
        kind="retention.tenant_sweep",
        kind_label="租户留存清理",
        workspace=TaskWorkspace.TENANT,
        default_visibility=TaskVisibility.SYSTEM,
        progress_total_known=False,
    ),
    TaskKindDescriptor(
        kind="announcements.publish",
        kind_label="发布公告",
        workspace=TaskWorkspace.TENANT,
        default_visibility=TaskVisibility.LISTED,
        progress_total_known=False,
    ),
    TaskKindDescriptor(
        kind="announcements.platform_publish",
        kind_label="发布平台公告",
        workspace=TaskWorkspace.PLATFORM,
        default_visibility=TaskVisibility.LISTED,
        progress_total_known=False,
    ),
    TaskKindDescriptor(
        kind="ops.health_sweep",
        kind_label="运维健康巡检",
        workspace=TaskWorkspace.PLATFORM,
        default_visibility=TaskVisibility.SYSTEM,
        progress_total_known=False,
    ),
    TaskKindDescriptor(
        kind="ops.daily_backup",
        kind_label="每日自动备份",
        workspace=TaskWorkspace.PLATFORM,
        default_visibility=TaskVisibility.SYSTEM,
        progress_total_known=False,
    ),
    TaskKindDescriptor(
        kind="assessments.extract_formula",
        kind_label="考核方案 AI 提取",
        workspace=TaskWorkspace.TENANT,
        default_visibility=TaskVisibility.LISTED,
        progress_total_known=True,
    ),
    TaskKindDescriptor(
        kind="assessments.run_monthly_calculation",
        kind_label="月度考核计算",
        workspace=TaskWorkspace.TENANT,
        default_visibility=TaskVisibility.LISTED,
        progress_total_known=True,
    ),
    TaskKindDescriptor(
        kind="assessments.export_results",
        kind_label="考核结果导出",
        workspace=TaskWorkspace.TENANT,
        default_visibility=TaskVisibility.LISTED,
        progress_total_known=True,
        retry_operation="retryAssessmentResultExport",
        result_action_type="download_export",
    ),
):
    register_task_kind(_builtin_kind)


class TaskCenterMeta(BaseModel):
    """任务中心元数据契约：投递平台或租户异步任务时必填，kind 必须已登记。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str = Field(min_length=1, max_length=64, description="已登记任务类型键")
    title: str = Field(min_length=1, max_length=200, description="任务中文短标题")
    visibility: TaskVisibility | None = Field(default=None, description="可见性（缺省取类型声明默认值）")
    initiator_account_id: UUID | None = Field(default=None, description="发起人平台账号编号（系统任务为 null）")
    initiator_employee_id: UUID | None = Field(default=None, description="发起人租户员工编号（平台/系统任务为 null）")
    subject_type: str | None = Field(default=None, max_length=64, description="关联业务对象类型")
    subject_id: str | None = Field(default=None, max_length=128, description="关联业务对象编号")
    progress_total: int | None = Field(default=None, ge=0, description="已知任务总进度数")
    stage_label: str | None = Field(default=None, max_length=64, description="初始中文阶段文案")

    @field_validator("kind")
    @classmethod
    def _validate_registered_kind(cls, value: str) -> str:
        clean = value.strip()
        if clean not in _TASK_KIND_REGISTRY:
            raise ValueError(f"任务类型 {clean!r} 未在任务中心登记")
        return clean

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("任务标题不能为空")
        return clean

    def resolved_visibility(self) -> TaskVisibility:
        if self.visibility is not None:
            return self.visibility
        return get_task_kind_descriptor(self.kind).default_visibility

    def to_storage_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "title": self.title,
            "visibility": self.resolved_visibility().value,
            "initiator_account_id": str(self.initiator_account_id) if self.initiator_account_id is not None else None,
            "initiator_employee_id": (
                str(self.initiator_employee_id) if self.initiator_employee_id is not None else None
            ),
            "subject_type": self.subject_type,
            "subject_id": self.subject_id,
            "progress_total": self.progress_total,
            "stage_label": self.stage_label,
        }

    @classmethod
    def from_storage_dict(cls, raw: object) -> TaskCenterMeta:
        if not isinstance(raw, dict):
            raise ValueError("发件箱 task_meta 必须为 JSON 对象")
        return cls.model_validate(raw)


# ---------------------------------------------------------------------------
# 进度百分比计算与节流判定（纯函数，便于单测与业务调用）
# ---------------------------------------------------------------------------


def compute_progress_percent(done: int, total: int | None) -> int | None:
    """按已完成与总进度计算整数百分比（0–100）；总数未知或 <= 0 返回 None。"""
    if total is None or total <= 0:
        return None
    clamped_done = max(0, min(done, total))
    return int((clamped_done * 100) // total)


def should_flush_progress(
    *,
    previous_done: int,
    previous_total: int | None,
    previous_stage_label: str | None,
    new_done: int,
    new_total: int | None,
    new_stage_label: str | None,
) -> bool:
    """进度上报节流判定：每 500 行、进度变化 >= 5%、阶段变化或首次完成时立即刷库并推送。"""
    if new_stage_label != previous_stage_label:
        return True
    if new_total != previous_total:
        return True
    if new_total is not None and new_total > 0 and new_done >= new_total and previous_done < new_total:
        return True
    if abs(new_done - previous_done) >= PROGRESS_ROW_THROTTLE:
        return True
    old_pct = compute_progress_percent(previous_done, previous_total)
    new_pct = compute_progress_percent(new_done, new_total)
    return old_pct is not None and new_pct is not None and abs(new_pct - old_pct) >= PROGRESS_PERCENT_THROTTLE


# ---------------------------------------------------------------------------
# 单一提交后钩子（经 PostgreSQL 同事务 pg_notify 保证严格提交后广播）
# ---------------------------------------------------------------------------


async def emit_task_updated_after_commit(platform_session: AsyncSession, dispatch: TaskDispatch) -> None:
    """任务中心唯一提交后钩子：对 listed 任务向平台库 sse_event 频道发出 task.updated（仅事务 COMMIT 后送达）。"""
    if dispatch.visibility != TaskVisibility.LISTED.value:
        return
    descriptor = find_task_kind_descriptor(dispatch.kind)
    if descriptor is None:
        return
    percent = compute_progress_percent(dispatch.progress_done, dispatch.progress_total)
    event_data = SseTaskUpdatedData(
        task_id=dispatch.business_op_id,
        kind=dispatch.kind,
        status=TaskStatus(dispatch.status),
        state_version=dispatch.state_version,
        progress_percent=percent,
        subject_type=dispatch.subject_type,
        subject_id=dispatch.subject_id,
    )
    account_ids = (dispatch.initiator_account_id,) if dispatch.initiator_account_id is not None else None
    if descriptor.workspace is TaskWorkspace.PLATFORM:
        await emit_sse_event_in_session(
            platform_session,
            target_scope="platform",
            tenant_id=None,
            event_type="task.updated",
            data=event_data,
            account_ids=account_ids,
            required_capability=PLATFORM_TASK_READ,
        )
    else:
        if dispatch.tenant_id is None:
            return
        await emit_sse_event_in_session(
            platform_session,
            target_scope="tenant",
            tenant_id=dispatch.tenant_id,
            event_type="task.updated",
            data=event_data,
            account_ids=account_ids,
            required_capability=TASK_ITEM_READ,
        )


# ---------------------------------------------------------------------------
# 状态写入入口（mark_running / report_progress / mark_succeeded / mark_failed）
# ---------------------------------------------------------------------------


async def _find_dispatch_for_update(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID | None,
    business_op_id: UUID,
) -> TaskDispatch | None:
    tenant_filter = TaskDispatch.tenant_id.is_(None) if tenant_id is None else TaskDispatch.tenant_id == tenant_id
    stmt = (
        select(TaskDispatch)
        .where(tenant_filter, TaskDispatch.business_op_id == business_op_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await platform_session.execute(stmt)).scalar_one_or_none()


async def _find_dispatch_by_job_id_for_update(
    platform_session: AsyncSession,
    *,
    procrastinate_job_id: int,
) -> TaskDispatch | None:
    stmt = (
        select(TaskDispatch)
        .where(TaskDispatch.procrastinate_job_id == procrastinate_job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await platform_session.execute(stmt)).scalar_one_or_none()


async def mark_running(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID | None,
    business_op_id: UUID,
    stage_label: str | None = None,
    progress_total: int | None = None,
    increment_attempts: bool = True,
    clock: UtcClock = _utc_now,
) -> TaskDispatch | None:
    """标记任务进入 running 状态（自动重试期间保持 running 并累计 attempts），提交后广播 task.updated。"""
    dispatch = await _find_dispatch_for_update(
        platform_session,
        tenant_id=tenant_id,
        business_op_id=business_op_id,
    )
    if dispatch is None:
        return None
    now = clock()
    dispatch.status = TaskStatus.RUNNING.value
    if dispatch.started_at is None:
        dispatch.started_at = now
    dispatch.finished_at = None
    dispatch.error_message = None
    dispatch.retryable = False
    if increment_attempts:
        dispatch.attempts += 1
    if stage_label is not None:
        dispatch.stage_label = stage_label[:64]
    if progress_total is not None:
        dispatch.progress_total = max(0, progress_total)
    dispatch.state_version += 1
    dispatch.updated_at = now
    await platform_session.flush()
    await emit_task_updated_after_commit(platform_session, dispatch)
    return dispatch


async def mark_running_by_job_id(
    platform_session: AsyncSession,
    *,
    procrastinate_job_id: int,
    clock: UtcClock = _utc_now,
) -> TaskDispatch | None:
    """按 Procrastinate 作业编号推进任务到 running 并累计 attempts（供 worker 统一钩子调用）。"""
    dispatch = await _find_dispatch_by_job_id_for_update(
        platform_session,
        procrastinate_job_id=procrastinate_job_id,
    )
    if dispatch is None:
        return None
    now = clock()
    dispatch.status = TaskStatus.RUNNING.value
    if dispatch.started_at is None:
        dispatch.started_at = now
    dispatch.finished_at = None
    dispatch.error_message = None
    dispatch.retryable = False
    dispatch.attempts += 1
    dispatch.state_version += 1
    dispatch.updated_at = now
    await platform_session.flush()
    await emit_task_updated_after_commit(platform_session, dispatch)
    return dispatch


async def report_progress(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID | None,
    business_op_id: UUID,
    done: int,
    total: int | None = None,
    stage_label: str | None = None,
    force: bool = False,
    clock: UtcClock = _utc_now,
) -> bool:
    """按节流规则（500 行 / >=5% / 阶段变化）上报任务进度；若命中节流或记录已终态则跳过写库返回 False。"""
    dispatch = await _find_dispatch_for_update(
        platform_session,
        tenant_id=tenant_id,
        business_op_id=business_op_id,
    )
    if dispatch is None:
        return False
    # 终态单调不可逆：已成功或已失败（含被业务层回收）的记录不再回退为执行中
    if dispatch.status in (TaskStatus.SUCCEEDED.value, TaskStatus.FAILED.value):
        return False
    effective_done = max(0, done)
    effective_total = dispatch.progress_total if total is None else max(0, total)
    effective_stage = dispatch.stage_label if stage_label is None else stage_label[:64]

    if not force and not should_flush_progress(
        previous_done=dispatch.progress_done,
        previous_total=dispatch.progress_total,
        previous_stage_label=dispatch.stage_label,
        new_done=effective_done,
        new_total=effective_total,
        new_stage_label=effective_stage,
    ):
        return False

    now = clock()
    dispatch.status = TaskStatus.RUNNING.value
    if dispatch.started_at is None:
        dispatch.started_at = now
    dispatch.progress_done = effective_done
    dispatch.progress_total = effective_total
    dispatch.stage_label = effective_stage
    dispatch.state_version += 1
    dispatch.updated_at = now
    await platform_session.flush()
    await emit_task_updated_after_commit(platform_session, dispatch)
    return True


async def _emit_task_terminal_notification(
    platform_session: AsyncSession,
    dispatch: TaskDispatch,
    *,
    succeeded: bool,
    now: datetime,
    tenant_session: AsyncSession | None = None,
) -> None:
    """任务终态通知钩子：对 listed 且有发起人的任务写去重站内通知（去重键 task:<op>:<run_no>:<status>）。"""
    if dispatch.visibility != TaskVisibility.LISTED.value or dispatch.initiator_account_id is None:
        return
    descriptor = find_task_kind_descriptor(dispatch.kind)
    if descriptor is None:
        return

    terminal_tag = "succeeded" if succeeded else "failed"
    dedupe_key = f"task:{dispatch.business_op_id}:{dispatch.run_no}:{terminal_tag}"
    link = NotificationLink(target=LinkTarget.TASKS_DETAIL, params={"task_id": str(dispatch.business_op_id)})
    if succeeded:
        template = TemplateCode.TASK_SUCCEEDED
        variables: dict[str, str | int] = {"task_title": dispatch.title}
    else:
        template = TemplateCode.TASK_FAILED
        variables = {
            "task_title": dispatch.title,
            "error_message": dispatch.error_message or SAFE_TECHNICAL_FAILURE_MESSAGE,
        }

    if descriptor.workspace is TaskWorkspace.PLATFORM:
        # 平台任务在当前 platform_session 事务内直接写入 platform_notifications 并经同事务 pg_notify 提示
        account_exists = (
            await platform_session.execute(
                select(PlatformAccount.id).where(PlatformAccount.id == dispatch.initiator_account_id)
            )
        ).scalar_one_or_none()
        if account_exists is None:
            return
        await notify_platform(
            platform_session,
            recipients=(AccountRecipient(account_id=dispatch.initiator_account_id),),
            template=template,
            variables=variables,
            dedupe_key=dedupe_key,
            link=link,
            now=now,
        )
        return

    # 租户任务：优先复用调用方租户会话，否则经当前运行上下文连接池打开短命租户会话
    if dispatch.tenant_id is None or dispatch.initiator_employee_id is None:
        return

    recipient = EmployeeRecipient(
        employee_id=dispatch.initiator_employee_id,
        account_id=dispatch.initiator_account_id,
    )
    if tenant_session is not None:
        await notify(
            tenant_session,
            recipients=(recipient,),
            template=template,
            variables=variables,
            dedupe_key=dedupe_key,
            link=link,
            tenant_id=dispatch.tenant_id,
            platform_session=platform_session,
            now=now,
        )
        return

    from app.tasks.tenant_context import get_current_task_runtime

    runtime = get_current_task_runtime()
    engine_pool = runtime.engine_pool if runtime is not None else None
    try:
        async with (
            open_tenant_session(
                dispatch.tenant_id,
                platform_session=platform_session,
                engine_pool=engine_pool,
                now=now,
            ) as t_sess,
            t_sess.begin(),
        ):
            emp_exists = (
                await t_sess.execute(select(Employee.id).where(Employee.id == dispatch.initiator_employee_id))
            ).scalar_one_or_none()
            if emp_exists is None:
                return
            await notify(
                t_sess,
                recipients=(recipient,),
                template=template,
                variables=variables,
                dedupe_key=dedupe_key,
                link=link,
                tenant_id=dispatch.tenant_id,
                platform_session=platform_session,
                now=now,
            )
    except Exception as exc:
        logger.warning(
            "写入租户任务终态通知失败，不影响任务终态落库",
            extra={
                "tenant_id": str(dispatch.tenant_id),
                "task_id": str(dispatch.business_op_id),
                "error_type": type(exc).__name__,
            },
        )


async def mark_succeeded(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID | None,
    business_op_id: UUID,
    stage_label: str | None = None,
    progress_done: int | None = None,
    progress_total: int | None = None,
    clock: UtcClock = _utc_now,
    tenant_session: AsyncSession | None = None,
) -> TaskDispatch | None:
    """标记任务成功完成、发送终态去重通知并广播 task.updated。"""
    dispatch = await _find_dispatch_for_update(
        platform_session,
        tenant_id=tenant_id,
        business_op_id=business_op_id,
    )
    if dispatch is None:
        return None
    now = clock()
    dispatch.status = TaskStatus.SUCCEEDED.value
    if dispatch.started_at is None:
        dispatch.started_at = now
    dispatch.finished_at = now
    dispatch.error_message = None
    dispatch.retryable = False
    if progress_total is not None:
        dispatch.progress_total = max(0, progress_total)
    if progress_done is not None:
        dispatch.progress_done = max(0, progress_done)
    elif dispatch.progress_total is not None:
        dispatch.progress_done = dispatch.progress_total
    if stage_label is not None:
        dispatch.stage_label = stage_label[:64]
    dispatch.state_version += 1
    dispatch.updated_at = now
    await platform_session.flush()
    await emit_task_updated_after_commit(platform_session, dispatch)
    await _emit_task_terminal_notification(
        platform_session,
        dispatch,
        succeeded=True,
        now=now,
        tenant_session=tenant_session,
    )
    return dispatch


async def mark_succeeded_by_job_id(
    platform_session: AsyncSession,
    *,
    procrastinate_job_id: int,
    clock: UtcClock = _utc_now,
) -> TaskDispatch | None:
    """若业务函数未自行写终态，worker 在作业成功返回后兜底标记 succeeded 并发送终态通知。"""
    dispatch = await _find_dispatch_by_job_id_for_update(
        platform_session,
        procrastinate_job_id=procrastinate_job_id,
    )
    if dispatch is None or dispatch.status in {TaskStatus.SUCCEEDED.value, TaskStatus.FAILED.value}:
        return dispatch
    now = clock()
    dispatch.status = TaskStatus.SUCCEEDED.value
    if dispatch.started_at is None:
        dispatch.started_at = now
    dispatch.finished_at = now
    dispatch.error_message = None
    dispatch.retryable = False
    if dispatch.progress_total is not None:
        dispatch.progress_done = dispatch.progress_total
    dispatch.state_version += 1
    dispatch.updated_at = now
    await platform_session.flush()
    await emit_task_updated_after_commit(platform_session, dispatch)
    await _emit_task_terminal_notification(platform_session, dispatch, succeeded=True, now=now)
    return dispatch


async def mark_failed(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID | None,
    business_op_id: UUID,
    error_message: str,
    retryable: bool,
    stage_label: str | None = None,
    clock: UtcClock = _utc_now,
    tenant_session: AsyncSession | None = None,
    only_if_unfinished: bool = False,
) -> TaskDispatch | None:
    """标记任务失败（区分可手动重试与不可重试；调用方须提供安全中文提示，不得外泄异常堆栈）。

    only_if_unfinished=True 时仅在记录仍为排队或执行中时标记，已终态记录原样返回 None（不重复发终态通知）。
    """
    dispatch = await _find_dispatch_for_update(
        platform_session,
        tenant_id=tenant_id,
        business_op_id=business_op_id,
    )
    if dispatch is None:
        return None
    if only_if_unfinished and dispatch.status not in (TaskStatus.QUEUED.value, TaskStatus.RUNNING.value):
        return None
    now = clock()
    clean_message = error_message.strip() or SAFE_TECHNICAL_FAILURE_MESSAGE
    dispatch.status = TaskStatus.FAILED.value
    if dispatch.started_at is None:
        dispatch.started_at = now
    dispatch.finished_at = now
    dispatch.error_message = clean_message
    descriptor = find_task_kind_descriptor(dispatch.kind)
    supports_manual_retry = descriptor is not None and descriptor.retry_operation is not None
    dispatch.retryable = bool(retryable) and supports_manual_retry
    if stage_label is not None:
        dispatch.stage_label = stage_label[:64]
    dispatch.state_version += 1
    dispatch.updated_at = now
    await platform_session.flush()
    await emit_task_updated_after_commit(platform_session, dispatch)
    await _emit_task_terminal_notification(
        platform_session,
        dispatch,
        succeeded=False,
        now=now,
        tenant_session=tenant_session,
    )
    return dispatch


async def mark_failed_by_job_id(
    platform_session: AsyncSession,
    *,
    procrastinate_job_id: int,
    error_message: str,
    retryable: bool,
    clock: UtcClock = _utc_now,
) -> TaskDispatch | None:
    """按 Procrastinate 作业编号兜底标记 failed（当重试用尽或命中 TaskNonRetryableError 时调用）。"""
    dispatch = await _find_dispatch_by_job_id_for_update(
        platform_session,
        procrastinate_job_id=procrastinate_job_id,
    )
    if dispatch is None or dispatch.status == TaskStatus.FAILED.value:
        return dispatch
    now = clock()
    clean_message = error_message.strip() or SAFE_TECHNICAL_FAILURE_MESSAGE
    dispatch.status = TaskStatus.FAILED.value
    if dispatch.started_at is None:
        dispatch.started_at = now
    dispatch.finished_at = now
    dispatch.error_message = clean_message
    descriptor = find_task_kind_descriptor(dispatch.kind)
    supports_manual_retry = descriptor is not None and descriptor.retry_operation is not None
    dispatch.retryable = bool(retryable) and supports_manual_retry
    dispatch.state_version += 1
    dispatch.updated_at = now
    await platform_session.flush()
    await emit_task_updated_after_commit(platform_session, dispatch)
    await _emit_task_terminal_notification(platform_session, dispatch, succeeded=False, now=now)
    return dispatch


# ---------------------------------------------------------------------------
# 手动重试校验（TASK_NOT_RETRYABLE）
# ---------------------------------------------------------------------------


def assert_task_retryable(dispatch: TaskDispatch) -> TaskKindDescriptor:
    """强校验任务记录满足手动重试前置条件（status == failed ∧ retryable == true），否则抛 TASK_NOT_RETRYABLE。"""
    if dispatch.status != TaskStatus.FAILED.value:
        raise AppError(
            ErrorCode.TASK_NOT_RETRYABLE,
            "仅失败状态的任务允许手动重试",
            detail={"status": dispatch.status, "reason": "not_failed"},
        )
    descriptor = find_task_kind_descriptor(dispatch.kind)
    if not dispatch.retryable or descriptor is None or descriptor.retry_operation is None:
        raise AppError(
            ErrorCode.TASK_NOT_RETRYABLE,
            "该任务失败原因不可手动重试，请修正前置条件后重新发起",
            detail={"status": dispatch.status, "reason": "non_retryable"},
        )
    return descriptor


@dataclass(frozen=True, slots=True)
class PreparedTenantRetry:
    """租户任务手动重试预检结果：返回下一个运行序号与复用元数据供业务模块写发件箱。"""

    business_op_id: UUID
    next_run_no: int
    meta: TaskCenterMeta


async def prepare_tenant_task_retry(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    business_op_id: UUID,
) -> PreparedTenantRetry:
    """在平台库校验租户任务当前为 failed ∧ retryable，并返回下一运行序号与原任务元数据。"""
    dispatch = await _find_dispatch_for_update(
        platform_session,
        tenant_id=tenant_id,
        business_op_id=business_op_id,
    )
    if dispatch is None:
        raise AppError(ErrorCode.NOT_FOUND, "任务记录不存在")
    assert_task_retryable(dispatch)
    meta = TaskCenterMeta(
        kind=dispatch.kind,
        title=dispatch.title,
        visibility=TaskVisibility(dispatch.visibility),
        initiator_account_id=dispatch.initiator_account_id,
        initiator_employee_id=dispatch.initiator_employee_id,
        subject_type=dispatch.subject_type,
        subject_id=dispatch.subject_id,
        progress_total=dispatch.progress_total,
        stage_label="已重新排队，等待执行",
    )
    return PreparedTenantRetry(
        business_op_id=dispatch.business_op_id,
        next_run_no=dispatch.run_no + 1,
        meta=meta,
    )


# ---------------------------------------------------------------------------
# 查询结果 DTO 与工作区隔离查询入口（供 app.modules.tasks.service 调用）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TaskRecord:
    """任务中心单条只读视图（脱耦底层 ORM 模型，供 tasks.service 拼装 OpenAPI 响应）。"""

    task_id: UUID
    kind: str
    kind_label: str
    title: str
    status: TaskStatus
    progress_done: int
    progress_total: int | None
    progress_percent: int | None
    stage_label: str | None
    error_message: str | None
    retryable: bool
    retry_operation: str | None
    result_action_type: TaskResultActionType | None
    subject_type: str | None
    subject_id: str | None
    initiator_account_id: UUID | None
    initiator_display_name: str | None
    run_no: int
    attempts: int
    state_version: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


def _row_to_task_record(row: TaskDispatch, initiator_names: dict[UUID, str]) -> TaskRecord:
    descriptor = find_task_kind_descriptor(row.kind)
    kind_label = descriptor.kind_label if descriptor is not None else row.kind
    retry_op = (
        descriptor.retry_operation
        if descriptor is not None and row.status == TaskStatus.FAILED.value and row.retryable
        else None
    )
    result_action = (
        descriptor.result_action_type
        if descriptor is not None and row.status == TaskStatus.SUCCEEDED.value and row.subject_id is not None
        else None
    )
    return TaskRecord(
        task_id=row.business_op_id,
        kind=row.kind,
        kind_label=kind_label,
        title=row.title,
        status=TaskStatus(row.status),
        progress_done=row.progress_done,
        progress_total=row.progress_total,
        progress_percent=compute_progress_percent(row.progress_done, row.progress_total),
        stage_label=row.stage_label,
        error_message=row.error_message,
        retryable=bool(row.retryable),
        retry_operation=retry_op,
        result_action_type=result_action,
        subject_type=row.subject_type,
        subject_id=row.subject_id,
        initiator_account_id=row.initiator_account_id,
        initiator_display_name=(
            initiator_names.get(row.initiator_account_id) if row.initiator_account_id is not None else None
        ),
        run_no=row.run_no,
        attempts=row.attempts,
        state_version=row.state_version,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


async def _load_initiator_names(platform_session: AsyncSession, rows: list[TaskDispatch]) -> dict[UUID, str]:
    account_ids = sorted({row.initiator_account_id for row in rows if row.initiator_account_id is not None})
    if not account_ids:
        return {}
    pairs = (
        await platform_session.execute(
            select(PlatformAccount.id, PlatformAccount.display_name).where(PlatformAccount.id.in_(account_ids))
        )
    ).all()
    return {aid: str(name) for aid, name in pairs}


async def _paginate_task_query(
    platform_session: AsyncSession,
    base_stmt: Select[Any],
    *,
    status: TaskStatus | None,
    kind: str | None,
    page: int,
    page_size: int,
) -> tuple[list[TaskRecord], int]:
    stmt = base_stmt.where(TaskDispatch.visibility == TaskVisibility.LISTED.value)
    if status is not None:
        stmt = stmt.where(TaskDispatch.status == status.value)
    if kind is not None:
        stmt = stmt.where(TaskDispatch.kind == kind)

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = int((await platform_session.execute(count_stmt)).scalar_one())
    if total == 0:
        return [], 0

    offset = (page - 1) * page_size
    rows: list[TaskDispatch] = list(
        (
            await platform_session.execute(
                stmt.order_by(TaskDispatch.created_at.desc(), TaskDispatch.id.desc()).offset(offset).limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    names = await _load_initiator_names(platform_session, rows)
    return [_row_to_task_record(row, names) for row in rows], total


async def list_my_tasks(
    platform_session: AsyncSession,
    *,
    session_type: SessionType,
    account_id: UUID,
    tenant_id: UUID | None,
    status: TaskStatus | None = None,
    kind: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[TaskRecord], int]:
    """查询当前工作区下由本人发起的 listed 任务（待选租户会话固定返回空列表）。"""
    if session_type is SessionType.PENDING_TENANT:
        return [], 0
    if session_type is SessionType.PLATFORM:
        platform_kinds = _kinds_for_workspace(TaskWorkspace.PLATFORM)
        if not platform_kinds:
            return [], 0
        stmt = select(TaskDispatch).where(
            TaskDispatch.initiator_account_id == account_id,
            TaskDispatch.kind.in_(platform_kinds),
        )
        return await _paginate_task_query(
            platform_session,
            stmt,
            status=status,
            kind=kind,
            page=page,
            page_size=page_size,
        )
    if session_type is SessionType.TENANT:
        if tenant_id is None:
            return [], 0
        tenant_kinds = _kinds_for_workspace(TaskWorkspace.TENANT)
        if not tenant_kinds:
            return [], 0
        stmt = select(TaskDispatch).where(
            TaskDispatch.initiator_account_id == account_id,
            TaskDispatch.tenant_id == tenant_id,
            TaskDispatch.kind.in_(tenant_kinds),
        )
        return await _paginate_task_query(
            platform_session,
            stmt,
            status=status,
            kind=kind,
            page=page,
            page_size=page_size,
        )
    return [], 0


async def get_my_task(
    platform_session: AsyncSession,
    *,
    session_type: SessionType,
    account_id: UUID,
    tenant_id: UUID | None,
    task_id: UUID,
) -> TaskRecord:
    """按 task_id (= business_op_id) 查询当前工作区下本人发起的单条 listed 任务，否则 404。"""
    if session_type is SessionType.PENDING_TENANT:
        raise AppError(ErrorCode.NOT_FOUND, "任务不存在")
    if session_type is SessionType.PLATFORM:
        platform_kinds = _kinds_for_workspace(TaskWorkspace.PLATFORM)
        stmt = select(TaskDispatch).where(
            TaskDispatch.business_op_id == task_id,
            TaskDispatch.initiator_account_id == account_id,
            TaskDispatch.visibility == TaskVisibility.LISTED.value,
            TaskDispatch.kind.in_(platform_kinds),
        )
    elif session_type is SessionType.TENANT and tenant_id is not None:
        tenant_kinds = _kinds_for_workspace(TaskWorkspace.TENANT)
        stmt = select(TaskDispatch).where(
            TaskDispatch.business_op_id == task_id,
            TaskDispatch.initiator_account_id == account_id,
            TaskDispatch.tenant_id == tenant_id,
            TaskDispatch.visibility == TaskVisibility.LISTED.value,
            TaskDispatch.kind.in_(tenant_kinds),
        )
    else:
        raise AppError(ErrorCode.NOT_FOUND, "任务不存在")

    row = (await platform_session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "任务不存在")
    names = await _load_initiator_names(platform_session, [row])
    return _row_to_task_record(row, names)


async def list_tenant_tasks(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    status: TaskStatus | None = None,
    kind: str | None = None,
    initiator_employee_id: UUID | None = None,
    allowed_initiator_employee_ids: Collection[UUID] | None = None,
    include_unowned: bool = True,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[TaskRecord], int]:
    """查询本租户受控数据范围内的 listed 业务任务（严禁混入系统任务或其他租户/平台任务）。"""
    tenant_kinds = _kinds_for_workspace(TaskWorkspace.TENANT)
    if not tenant_kinds:
        return [], 0
    stmt = select(TaskDispatch).where(
        TaskDispatch.tenant_id == tenant_id,
        TaskDispatch.kind.in_(tenant_kinds),
    )
    if allowed_initiator_employee_ids is not None:
        scope_clauses = []
        if allowed_initiator_employee_ids:
            ordered_ids = tuple(sorted(set(allowed_initiator_employee_ids), key=str))
            scope_clauses.append(TaskDispatch.initiator_employee_id.in_(ordered_ids))
        if include_unowned:
            scope_clauses.append(TaskDispatch.initiator_employee_id.is_(None))
        if not scope_clauses:
            return [], 0
        stmt = stmt.where(or_(*scope_clauses))
    if initiator_employee_id is not None:
        stmt = stmt.where(TaskDispatch.initiator_employee_id == initiator_employee_id)
    return await _paginate_task_query(
        platform_session,
        stmt,
        status=status,
        kind=kind,
        page=page,
        page_size=page_size,
    )


async def list_platform_tasks(
    platform_session: AsyncSession,
    *,
    status: TaskStatus | None = None,
    kind: str | None = None,
    initiator_account_id: UUID | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[TaskRecord], int]:
    """查询平台级全部 listed 任务（严禁包含任何租户业务任务或系统任务）。"""
    platform_kinds = _kinds_for_workspace(TaskWorkspace.PLATFORM)
    if not platform_kinds:
        return [], 0
    stmt = select(TaskDispatch).where(TaskDispatch.kind.in_(platform_kinds))
    if initiator_account_id is not None:
        stmt = stmt.where(TaskDispatch.initiator_account_id == initiator_account_id)
    return await _paginate_task_query(
        platform_session,
        stmt,
        status=status,
        kind=kind,
        page=page,
        page_size=page_size,
    )
