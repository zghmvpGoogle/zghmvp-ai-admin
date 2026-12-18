"""第三阶段后台定时与触发调度、幂等交付台账与自动定期报告人工复核门禁 DTO 及纯 Python Cron 解析（P3-03 / #350）。

不注册为 AI 工具：本模块仅为调度与人工复核门禁的数据契约与纯 Python 标准库 Cron 计算工具，供服务层、路由与任务层共用。
严禁引入 croniter 等未签定第三方依赖，仅使用 Python 标准库（calendar / datetime / zoneinfo）
完成 5 段标准 Cron 校验与下一次触发计算。
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, JsonValue, StrictInt, field_validator, model_validator

from app.db.tenant.analysis import (
    AnalysisScheduleRunStatus,
    AnalysisScheduleStatus,
    AnalysisScheduleTargetKind,
    AnalysisScheduleTriggerKind,
)
from app.engine.analytics.nodes import Scalar
from app.engine.analytics.registry import Strict
from app.modules.analysis.schemas_common import Identifier, Name, ProjectDescription
from app.tasks.dispatch import TaskPayload, TenantTaskPayload

ANALYSIS_SCHEDULE_TASK_NAME = "analysis.run_schedule"
ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME = "analysis.dispatch_due_schedules"

TriggerSource = Literal["cron", "source_update", "manual"]
ReviewAction = Literal["approve", "reject"]
IdempotencyKey = Annotated[str, Field(min_length=1, max_length=128)]
ReviewNote = Annotated[str, Field(max_length=255)]

_CRON_TOKEN_INT_RE = re.compile(r"^[0-9]+$")
_MAX_CRON_SEARCH_YEARS = 8
_MONTH_MAX_DAYS: dict[int, int] = {
    1: 31,
    2: 29,
    3: 31,
    4: 30,
    5: 31,
    6: 30,
    7: 31,
    8: 31,
    9: 30,
    10: 31,
    11: 30,
    12: 31,
}


@dataclass(frozen=True, slots=True)
class _ParsedCron:
    """解析后的 5 段标准 Cron 集合（分钟、小时、日、月、周几；周日统一归一为 0）。"""

    normalized: str
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days_of_month: tuple[int, ...]
    months: tuple[int, ...]
    days_of_week: tuple[int, ...]
    dom_restricted: bool
    dow_restricted: bool


def validate_timezone(timezone: str) -> ZoneInfo:
    """校验 IANA 时区名称并返回 ZoneInfo 对象，非法时抛出中文 ValueError。"""
    if not isinstance(timezone, str) or not timezone.strip():
        raise ValueError("时区不能为空")
    clean = timezone.strip()
    if len(clean) > 64:
        raise ValueError("时区名称长度不能超过 64 个字符")
    try:
        return ZoneInfo(clean)
    except ZoneInfoNotFoundError, KeyError, ValueError:
        raise ValueError(f"不支持的时区名称：{clean}") from None


def _parse_cron_int(token: str, *, field_label: str, min_value: int, max_value: int) -> int:
    if not _CRON_TOKEN_INT_RE.fullmatch(token):
        raise ValueError(f"Cron {field_label}段包含非法数值：{token}")
    val = int(token)
    if val < min_value or val > max_value:
        raise ValueError(f"Cron {field_label}段取值 {val} 超出范围（{min_value}–{max_value}）")
    return val


def _parse_cron_field(
    raw: str,
    *,
    field_label: str,
    min_value: int,
    max_value: int,
    is_dow: bool = False,
) -> tuple[tuple[int, ...], bool]:
    """解析单个 5 段 Cron 字段，支持 `*`、`*/n`、`a`、`a-b`、`a-b/n`、`a,b`。返回 (排序后的合法值, 是否受限)。"""
    if not raw:
        raise ValueError(f"Cron {field_label}段不能为空")

    # 仅原始字面量 "*" 视为不受限（用于严格实现 Vixie Cron 的 DOM/DOW 组合语义）
    unrestricted = raw == "*"
    effective_wildcard_max = 6 if is_dow else max_value
    values: set[int] = set()

    parts = raw.split(",")
    for part in parts:
        if not part:
            raise ValueError(f"Cron {field_label}段包含空白逗号项")
        if "/" in part:
            pieces = part.split("/")
            if len(pieces) != 2 or not pieces[0] or not pieces[1]:
                raise ValueError(f"Cron {field_label}段步长语法非法：{part}")
            base_expr, step_raw = pieces
            if not _CRON_TOKEN_INT_RE.fullmatch(step_raw):
                raise ValueError(f"Cron {field_label}段步长必须为正整数：{step_raw}")
            step = int(step_raw)
            if step < 1 or step > (max_value - min_value + 1):
                raise ValueError(f"Cron {field_label}段步长 {step} 超出合法范围")
            if base_expr == "*":
                start, end = min_value, effective_wildcard_max
            elif "-" in base_expr:
                bounds = base_expr.split("-")
                if len(bounds) != 2 or not bounds[0] or not bounds[1]:
                    raise ValueError(f"Cron {field_label}段区间语法非法：{base_expr}")
                start = _parse_cron_int(bounds[0], field_label=field_label, min_value=min_value, max_value=max_value)
                end = _parse_cron_int(bounds[1], field_label=field_label, min_value=min_value, max_value=max_value)
                if start > end:
                    raise ValueError(f"Cron {field_label}段区间起点 {start} 不能大于终点 {end}")
            else:
                raise ValueError(f"Cron {field_label}段步长前缀仅支持 `*` 或 `a-b`：{part}")
            for num in range(start, end + 1, step):
                values.add(0 if (is_dow and num == 7) else num)
        elif part == "*":
            for num in range(min_value, effective_wildcard_max + 1):
                values.add(num)
        elif "-" in part:
            bounds = part.split("-")
            if len(bounds) != 2 or not bounds[0] or not bounds[1]:
                raise ValueError(f"Cron {field_label}段区间语法非法：{part}")
            start = _parse_cron_int(bounds[0], field_label=field_label, min_value=min_value, max_value=max_value)
            end = _parse_cron_int(bounds[1], field_label=field_label, min_value=min_value, max_value=max_value)
            if start > end:
                raise ValueError(f"Cron {field_label}段区间起点 {start} 不能大于终点 {end}")
            for num in range(start, end + 1):
                values.add(0 if (is_dow and num == 7) else num)
        else:
            num = _parse_cron_int(part, field_label=field_label, min_value=min_value, max_value=max_value)
            values.add(0 if (is_dow and num == 7) else num)

    if not values:
        raise ValueError(f"Cron {field_label}段未解析出任何有效触发值")
    return tuple(sorted(values)), not unrestricted


def _parse_cron(expr: str) -> _ParsedCron:
    if not isinstance(expr, str):
        raise ValueError("Cron 表达式必须为字符串")
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError("Cron 表达式必须为 5 段标准格式（分 时 日 月 周）")
    normalized = " ".join(parts)
    if len(normalized) > 64:
        raise ValueError("Cron 表达式长度不能超过 64 个字符")

    minutes, _ = _parse_cron_field(parts[0], field_label="分钟", min_value=0, max_value=59)
    hours, _ = _parse_cron_field(parts[1], field_label="小时", min_value=0, max_value=23)
    doms, dom_restricted = _parse_cron_field(parts[2], field_label="日期", min_value=1, max_value=31)
    months, _ = _parse_cron_field(parts[3], field_label="月份", min_value=1, max_value=12)
    dows, dow_restricted = _parse_cron_field(parts[4], field_label="星期", min_value=0, max_value=7, is_dow=True)

    # 拦截永远不可能成立的静态月/日组合（例如 2 月 31 日、4 月 31 日），防止调度永久挂死
    if (
        dom_restricted
        and not dow_restricted
        and not any(day <= _MONTH_MAX_DAYS[month] for month in months for day in doms)
    ):
        raise ValueError("Cron 表达式指定的月份与日期组合在公历中不存在")

    return _ParsedCron(
        normalized=normalized,
        minutes=minutes,
        hours=hours,
        days_of_month=doms,
        months=months,
        days_of_week=dows,
        dom_restricted=dom_restricted,
        dow_restricted=dow_restricted,
    )


def validate_cron_expr(expr: str) -> str:
    """校验 5 段标准 Cron 表达式并返回规范化单空格分隔文本（支持 `*`、`*/n`、`a-b`、`a-b/n`、`a,b`）。"""
    return _parse_cron(expr).normalized


def _cron_day_matches(parsed: _ParsedCron, year: int, month: int, day: int) -> bool:
    dom_ok = day in parsed.days_of_month
    # Python weekday(): 周一=0 .. 周日=6；标准 Cron: 周日=0, 周一=1 .. 周六=6
    cron_dow = (datetime(year, month, day).weekday() + 1) % 7
    dow_ok = cron_dow in parsed.days_of_week
    if parsed.dom_restricted and parsed.dow_restricted:
        return dom_ok or dow_ok
    if parsed.dom_restricted:
        return dom_ok
    if parsed.dow_restricted:
        return dow_ok
    return True


def _next_ge(values: tuple[int, ...], target: int) -> int | None:
    for val in values:
        if val >= target:
            return val
    return None


def compute_next_cron_run(
    expr: str,
    *,
    timezone: str = "Asia/Shanghai",
    after: datetime | None = None,
) -> datetime:
    """基于纯 Python 标准库与 zoneinfo 计算指定时区下严格晚于 `after` 的下一次 UTC 触发时间。"""
    parsed = _parse_cron(expr)
    tz = validate_timezone(timezone)

    base_utc = datetime.now(UTC) if after is None else after
    if base_utc.tzinfo is None:
        raise ValueError("基准时间 after 必须携带时区信息")
    base_utc = base_utc.astimezone(UTC)
    local_start = (base_utc.astimezone(tz).replace(second=0, microsecond=0)) + timedelta(minutes=1)

    year = local_start.year
    month = local_start.month
    day = local_start.day
    hour = local_start.hour
    minute = local_start.minute
    max_year = year + _MAX_CRON_SEARCH_YEARS

    while year <= max_year:
        next_month = _next_ge(parsed.months, month)
        if next_month is None:
            year += 1
            month = parsed.months[0]
            day = 1
            hour = parsed.hours[0]
            minute = parsed.minutes[0]
            continue
        if next_month != month:
            month = next_month
            day = 1
            hour = parsed.hours[0]
            minute = parsed.minutes[0]

        days_in_month = calendar.monthrange(year, month)[1]
        if day > days_in_month:
            month += 1
            if month > 12:
                year += 1
                month = 1
            day = 1
            hour = parsed.hours[0]
            minute = parsed.minutes[0]
            continue

        if not _cron_day_matches(parsed, year, month, day):
            day += 1
            hour = parsed.hours[0]
            minute = parsed.minutes[0]
            continue

        next_hour = _next_ge(parsed.hours, hour)
        if next_hour is None:
            day += 1
            hour = parsed.hours[0]
            minute = parsed.minutes[0]
            continue
        if next_hour != hour:
            hour = next_hour
            minute = parsed.minutes[0]

        next_minute = _next_ge(parsed.minutes, minute)
        if next_minute is None:
            hour += 1
            minute = parsed.minutes[0]
            if hour > 23:
                day += 1
                hour = parsed.hours[0]
            continue
        minute = next_minute

        # 检查本地墙上时间是否存在（规避夏令时春跳空洞）并兼容秋回折双折时间
        for fold in (0, 1):
            local_dt = datetime(year, month, day, hour, minute, tzinfo=tz, fold=fold)
            utc_dt = local_dt.astimezone(UTC)
            roundtrip = utc_dt.astimezone(tz)
            if (
                roundtrip.year == year
                and roundtrip.month == month
                and roundtrip.day == day
                and roundtrip.hour == hour
                and roundtrip.minute == minute
                and utc_dt > base_utc
            ):
                return utc_dt

        # 命中夏令时空洞或已早于基准时间，推进 1 分钟继续搜索
        minute += 1
        if minute > 59:
            minute = 0
            hour += 1
            if hour > 23:
                hour = 0
                day += 1

    raise ValueError("Cron 表达式在可调度日期范围内未找到有效触发时间")


# ---------------------------------------------------------------------------
# 任务载荷模型（租户发件箱投递用）
# ---------------------------------------------------------------------------


class AnalysisScheduleTaskPayload(TenantTaskPayload):
    """分析后台定时与触发调度异步执行任务载荷（v1）。"""

    schedule_id: UUID = Field(description="调度定义编号")
    run_id: UUID = Field(description="调度运行台账编号")
    parameter_overrides: dict[Identifier, Scalar] = Field(
        default_factory=dict,
        max_length=32,
        description="可选：负责人入队时携带的参数覆盖（队列消费时原样透传）",
    )


class PeriodicAnalysisScheduleDispatchPayload(TaskPayload):
    """平台周期扫描并按租户投递到期分析 Cron 调度的任务载荷（v1，兼容 Procrastinate 周期 timestamp）。"""

    payload_version: Literal[1] = Field(default=1, description="任务载荷版本号")
    timestamp: Annotated[StrictInt, Field(ge=0)] | None = Field(
        default=None,
        description="Procrastinate 周期调度注入的非负整数 Unix 秒时间戳",
    )


# ---------------------------------------------------------------------------
# 调度 CRUD、触发、台账与自动定期报告人工复核门禁 DTO
# ---------------------------------------------------------------------------


class CreateScheduleRequest(Strict):
    """创建分析定时/数据更新触发调度请求。"""

    name: Name
    description: ProjectDescription | None = None
    project_id: UUID | None = None
    target_kind: AnalysisScheduleTargetKind
    canvas_id: UUID | None = None
    derived_dataset_id: UUID | None = None
    report_id: UUID | None = None
    report_template_id: UUID | None = None
    trigger_kind: AnalysisScheduleTriggerKind = AnalysisScheduleTriggerKind.CRON
    cron_expr: str | None = Field(default=None, max_length=64)
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=64)
    parameters: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)
    delivery_config: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("调度名称不能为空")
        return clean

    @field_validator("description")
    @classmethod
    def _clean_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None

    @field_validator("timezone")
    @classmethod
    def _validate_tz(cls, value: str) -> str:
        clean = value.strip()
        validate_timezone(clean)
        return clean

    @model_validator(mode="after")
    def _validate_target_and_trigger(self) -> Self:
        if self.target_kind is AnalysisScheduleTargetKind.CANVAS_RUN:
            if (
                self.canvas_id is None
                or self.derived_dataset_id is not None
                or self.report_id is not None
                or self.report_template_id is not None
            ):
                raise ValueError("画布运行调度必须且仅能指定 canvas_id")
        elif self.target_kind is AnalysisScheduleTargetKind.DERIVED_REFRESH:
            if (
                self.derived_dataset_id is None
                or self.canvas_id is not None
                or self.report_id is not None
                or self.report_template_id is not None
            ):
                raise ValueError("派生数据集刷新调度必须且仅能指定 derived_dataset_id")
        elif self.target_kind is AnalysisScheduleTargetKind.AUTO_REPORT:
            has_report = self.report_id is not None
            has_template = self.report_template_id is not None
            if has_report == has_template or self.canvas_id is not None or self.derived_dataset_id is not None:
                raise ValueError("自动定期报告调度必须且仅能指定 report_id 或 report_template_id 之一")

        if self.trigger_kind is AnalysisScheduleTriggerKind.CRON:
            if self.cron_expr is None or not self.cron_expr.strip():
                raise ValueError("定时计划（cron）触发模式必须提供合法的 Cron 表达式")
            self.cron_expr = validate_cron_expr(self.cron_expr)
        else:
            if self.cron_expr is not None and self.cron_expr.strip():
                raise ValueError("数据更新触发（on_source_update）模式不支持设置 Cron 表达式")
            self.cron_expr = None

        if len(self.delivery_config) > 32:
            raise ValueError("交付配置项数量不能超过 32 项")
        return self


class UpdateScheduleRequest(Strict):
    """更新分析调度定义请求（带乐观锁 expected_version）。"""

    expected_version: int = Field(ge=1)
    name: Name | None = None
    description: ProjectDescription | None = None
    trigger_kind: AnalysisScheduleTriggerKind | None = None
    cron_expr: str | None = Field(default=None, max_length=64)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    parameters: dict[Identifier, Scalar] | None = Field(default=None, max_length=32)
    delivery_config: dict[str, JsonValue] | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            raise ValueError("调度名称不能为空")
        return clean

    @field_validator("description")
    @classmethod
    def _clean_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None

    @field_validator("timezone")
    @classmethod
    def _validate_tz(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        validate_timezone(clean)
        return clean

    @field_validator("cron_expr")
    @classmethod
    def _validate_cron(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            return None
        return validate_cron_expr(clean)

    @model_validator(mode="after")
    def _validate_delivery_config(self) -> Self:
        if self.delivery_config is not None and len(self.delivery_config) > 32:
            raise ValueError("交付配置项数量不能超过 32 项")
        return self


class ScheduleItem(Strict):
    """分析调度定义详情。"""

    id: UUID
    project_id: UUID | None = None
    name: str
    description: str | None = None
    target_kind: AnalysisScheduleTargetKind
    canvas_id: UUID | None = None
    derived_dataset_id: UUID | None = None
    report_id: UUID | None = None
    report_template_id: UUID | None = None
    trigger_kind: AnalysisScheduleTriggerKind
    cron_expr: str | None = None
    timezone: str
    status: AnalysisScheduleStatus
    parameters: dict[str, Scalar] = Field(default_factory=dict)
    delivery_config: dict[str, Any] = Field(default_factory=dict)
    owner_account_id: UUID
    owner_employee_id: UUID
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    last_run_status: AnalysisScheduleRunStatus | None = None
    version: int
    can_edit: bool
    created_at: datetime
    updated_at: datetime


class ScheduleListResponse(Strict):
    """当前用户有权查看的分析调度清单。"""

    items: list[ScheduleItem]
    can_create: bool


class ScheduleDeleteResponse(Strict):
    """删除分析调度返回结果。"""

    id: UUID


class TriggerScheduleRequest(Strict):
    """触发调度运行请求（支持显式幂等键、触发来源与仅入队异步投递）。"""

    idempotency_key: IdempotencyKey | None = None
    trigger_source: TriggerSource = "manual"
    enqueue_only: bool = False
    parameter_overrides: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)

    @field_validator("idempotency_key")
    @classmethod
    def _clean_idempotency_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            raise ValueError("幂等键 idempotency_key 不能为空白字符串")
        if clean.lower().startswith("sched:"):
            raise ValueError("幂等键 idempotency_key 禁止使用系统保留前缀 sched:")
        return clean


class ScheduleRunItem(Strict):
    """单次调度运行与幂等交付台账详情。"""

    id: UUID
    schedule_id: UUID
    idempotency_key: str
    trigger_source: TriggerSource
    status: AnalysisScheduleRunStatus
    attempt_count: int
    outbox_id: UUID | None = None
    result_summary: dict[str, Any] = Field(default_factory=dict)
    draft_report_snapshot: dict[str, Any] | None = None
    reviewed_by_employee_id: UUID | None = None
    reviewed_at: datetime | None = None
    published_snapshot_version: int | None = None
    delivered_at: datetime | None = None
    error_code: str | None = None
    error_message: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    deduplicated: bool = False


class ScheduleRunListResponse(Strict):
    """某条调度的历史运行与交付台账列表（不含草稿业务明细行）。"""

    schedule_id: UUID
    items: list[ScheduleRunItem]


class ScheduleRunDraftResponse(Strict):
    """按当前查看者实时权限与范围核验通过的自动报告待复核草稿完整内容。"""

    schedule_id: UUID
    run_id: UUID
    status: AnalysisScheduleRunStatus
    draft_report_snapshot: dict[str, Any]


class ReviewScheduleRunRequest(Strict):
    """自动定期报告人工复核门禁审批请求（approve 发布不可变快照 / reject 驳回不发布）。"""

    action: ReviewAction
    review_note: ReviewNote | None = None

    @field_validator("review_note")
    @classmethod
    def _clean_review_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None


__all__ = [
    "ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME",
    "ANALYSIS_SCHEDULE_TASK_NAME",
    "AnalysisScheduleTaskPayload",
    "CreateScheduleRequest",
    "IdempotencyKey",
    "PeriodicAnalysisScheduleDispatchPayload",
    "ReviewAction",
    "ReviewNote",
    "ReviewScheduleRunRequest",
    "ScheduleDeleteResponse",
    "ScheduleItem",
    "ScheduleListResponse",
    "ScheduleRunDraftResponse",
    "ScheduleRunItem",
    "ScheduleRunListResponse",
    "TriggerScheduleRequest",
    "TriggerSource",
    "UpdateScheduleRequest",
    "compute_next_cron_run",
    "validate_cron_expr",
    "validate_timezone",
]
