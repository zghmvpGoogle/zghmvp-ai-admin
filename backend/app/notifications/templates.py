"""通知模板声明登记处与纯文本渲染器（Fail-Fast 校验模板变量）。

不注册为 AI 工具：通知模板声明由代码登记并仅供 app/notifications/notify.py 调用。
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from app.db.tenant.notification_preferences import NotificationLevel
from app.notifications.links import LinkTarget

MAX_NOTIFICATION_TITLE_LEN: Final[int] = 200
MAX_NOTIFICATION_BODY_LEN: Final[int] = 2000


class TemplateCode(StrEnum):
    """v1 代码登记通知模板枚举。"""

    TASK_SUCCEEDED = "task.succeeded"
    TASK_FAILED = "task.failed"
    APPROVAL_PENDING = "approval.pending"
    APPROVAL_DECIDED = "approval.decided"
    OPS_ALERT_CRITICAL = "ops.alert_critical"
    OPS_ALERT_WARNING = "ops.alert_warning"
    OPS_ALERT_RESOLVED = "ops.alert_resolved"
    ACCESS_REVIEW_STARTED = "access_review.started"
    ASSESSMENT_RUN_FAILED = "assessment_run.failed"


class TaskSucceededVariables(BaseModel):
    """task.succeeded 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_title: str = Field(min_length=1, max_length=200)


class TaskFailedVariables(BaseModel):
    """task.failed 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_title: str = Field(min_length=1, max_length=200)
    error_message: str = Field(min_length=1, max_length=500)


class ApprovalPendingVariables(BaseModel):
    """approval.pending 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action_label: str = Field(min_length=1, max_length=100)
    target_summary: str = Field(min_length=1, max_length=300)
    initiator_name: str = Field(min_length=1, max_length=100)


class ApprovalDecidedVariables(BaseModel):
    """approval.decided 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action_label: str = Field(min_length=1, max_length=100)
    target_summary: str = Field(min_length=1, max_length=300)
    outcome_label: str = Field(min_length=1, max_length=100)


class OpsAlertVariables(BaseModel):
    """ops.alert_critical / ops.alert_warning 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    alert_title: str = Field(min_length=1, max_length=150)
    alert_summary: str = Field(min_length=1, max_length=1000)


class OpsAlertResolvedVariables(BaseModel):
    """ops.alert_resolved 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    alert_title: str = Field(min_length=1, max_length=150)
    alert_summary: str = Field(min_length=1, max_length=1000)


class AccessReviewStartedVariables(BaseModel):
    """access_review.started 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    period_code: str = Field(min_length=1, max_length=32)
    campaign_title: str = Field(min_length=1, max_length=120)
    total_items: int = Field(ge=0)


class AssessmentRunFailedVariables(BaseModel):
    """assessment_run.failed 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scheme_name: str = Field(min_length=1, max_length=120)
    assessment_month: str = Field(min_length=7, max_length=7)
    issue_count: int = Field(ge=0)
    error_summary: str = Field(min_length=1, max_length=500)


@dataclass(frozen=True, slots=True)
class TemplateDeclaration:
    """单条通知模板声明元数据。"""

    code: TemplateCode
    level: NotificationLevel
    title: str
    body: str
    variables_model: type[BaseModel]
    link_target: LinkTarget | None = None


_REGISTERED_TEMPLATES: Final[tuple[TemplateDeclaration, ...]] = (
    TemplateDeclaration(
        code=TemplateCode.TASK_SUCCEEDED,
        level=NotificationLevel.NORMAL,
        title="任务已完成：{task_title}",
        body="您发起的任务「{task_title}」已执行完成，可前往任务中心查看结果。",
        variables_model=TaskSucceededVariables,
        link_target=LinkTarget.TASKS_DETAIL,
    ),
    TemplateDeclaration(
        code=TemplateCode.TASK_FAILED,
        level=NotificationLevel.NORMAL,
        title="任务执行失败：{task_title}",
        body="您发起的任务「{task_title}」执行失败：{error_message}",
        variables_model=TaskFailedVariables,
        link_target=LinkTarget.TASKS_DETAIL,
    ),
    TemplateDeclaration(
        code=TemplateCode.APPROVAL_PENDING,
        level=NotificationLevel.IMPORTANT,
        title="待复核高危审批：{action_label}",
        body="{initiator_name} 发起高危操作「{action_label}」（目标：{target_summary}），请及时前往审批中心复核。",
        variables_model=ApprovalPendingVariables,
        link_target=LinkTarget.APPROVALS_DETAIL,
    ),
    TemplateDeclaration(
        code=TemplateCode.APPROVAL_DECIDED,
        level=NotificationLevel.NORMAL,
        title="高危审批已{outcome_label}：{action_label}",
        body="您发起的高危操作「{action_label}」（目标：{target_summary}）审批结果：{outcome_label}。",
        variables_model=ApprovalDecidedVariables,
        link_target=LinkTarget.APPROVALS_DETAIL,
    ),
    TemplateDeclaration(
        code=TemplateCode.OPS_ALERT_CRITICAL,
        level=NotificationLevel.IMPORTANT,
        title="【严重告警】{alert_title}",
        body="系统巡检检测到严重异常：{alert_summary}。请尽快通过运维接口或主机检查处理。",
        variables_model=OpsAlertVariables,
        link_target=None,
    ),
    TemplateDeclaration(
        code=TemplateCode.OPS_ALERT_WARNING,
        level=NotificationLevel.NORMAL,
        title="【运维提醒】{alert_title}",
        body="系统巡检检测到异常提醒：{alert_summary}。请及时关注并评估处置。",
        variables_model=OpsAlertVariables,
        link_target=None,
    ),
    TemplateDeclaration(
        code=TemplateCode.OPS_ALERT_RESOLVED,
        level=NotificationLevel.NORMAL,
        title="【已恢复】{alert_title}",
        body="运维告警已恢复正常：{alert_summary}。",
        variables_model=OpsAlertResolvedVariables,
        link_target=None,
    ),
    TemplateDeclaration(
        code=TemplateCode.ACCESS_REVIEW_STARTED,
        level=NotificationLevel.IMPORTANT,
        title="权限复核待确认：{campaign_title}",
        body=(
            "周期 {period_code} 的权限复核批次「{campaign_title}」已生成（共 {total_items} 条待复核），"
            "请及时确认是否继续保留相关权限。"
        ),
        variables_model=AccessReviewStartedVariables,
        link_target=LinkTarget.ACCESS_REVIEWS_DETAIL,
    ),
    TemplateDeclaration(
        code=TemplateCode.ASSESSMENT_RUN_FAILED,
        level=NotificationLevel.IMPORTANT,
        title="月度考核计算失败：{scheme_name}（{assessment_month}）",
        body=(
            "方案「{scheme_name}」{assessment_month} 月度考核计算未通过（共 {issue_count} 项问题）："
            "{error_summary}。请前往计算批次详情查看问题清单并通知数据清洗人员修正后重新发起计算。"
        ),
        variables_model=AssessmentRunFailedVariables,
        link_target=LinkTarget.ASSESSMENT_RUNS_DETAIL,
    ),
)


def _build_template_registry(
    declarations: tuple[TemplateDeclaration, ...],
) -> Mapping[TemplateCode, TemplateDeclaration]:
    registry: dict[TemplateCode, TemplateDeclaration] = {}
    for decl in declarations:
        if decl.code in registry:
            raise ValueError(f"通知模板代码重复登记：{decl.code.value}")
        if not decl.title.strip() or not decl.body.strip():
            raise ValueError(f"通知模板 {decl.code.value} 标题或正文不能为空")
        registry[decl.code] = decl
    return MappingProxyType(registry)


TEMPLATE_REGISTRY: Final[Mapping[TemplateCode, TemplateDeclaration]] = _build_template_registry(_REGISTERED_TEMPLATES)


def get_template_declaration(code: TemplateCode) -> TemplateDeclaration:
    decl = TEMPLATE_REGISTRY.get(code)
    if decl is None:
        raise KeyError(f"未登记的通知模板代码：{code}")
    return decl


def render_template(
    code: TemplateCode,
    variables: Mapping[str, str | int],
) -> tuple[TemplateDeclaration, str, str]:
    """用模板对应 Pydantic 模型严格校验变量（缺项/多余即抛）并渲染纯文本标题与正文。"""
    decl = get_template_declaration(code)
    validated = decl.variables_model.model_validate(dict(variables))
    params = validated.model_dump()
    rendered_title = decl.title.format(**params).strip()
    rendered_body = decl.body.format(**params).strip()
    if len(rendered_title) > MAX_NOTIFICATION_TITLE_LEN:
        rendered_title = rendered_title[: MAX_NOTIFICATION_TITLE_LEN - 1] + "…"
    if len(rendered_body) > MAX_NOTIFICATION_BODY_LEN:
        rendered_body = rendered_body[: MAX_NOTIFICATION_BODY_LEN - 1] + "…"
    if not rendered_title or not rendered_body:
        raise ValueError(f"通知模板 {code.value} 渲染后标题或正文不能为空")
    return decl, rendered_title, rendered_body


__all__ = [
    "MAX_NOTIFICATION_BODY_LEN",
    "MAX_NOTIFICATION_TITLE_LEN",
    "TEMPLATE_REGISTRY",
    "AccessReviewStartedVariables",
    "ApprovalDecidedVariables",
    "ApprovalPendingVariables",
    "AssessmentRunFailedVariables",
    "OpsAlertResolvedVariables",
    "OpsAlertVariables",
    "TaskFailedVariables",
    "TaskSucceededVariables",
    "TemplateCode",
    "TemplateDeclaration",
    "get_template_declaration",
    "render_template",
]
