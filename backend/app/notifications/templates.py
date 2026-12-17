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
    ANALYSIS_COMMENT_MENTION = "analysis.comment_mention"
    ANALYSIS_DELIVERABLE_REVIEW_PENDING = "analysis.deliverable_review_pending"
    ANALYSIS_DELIVERABLE_REVIEW_DECIDED = "analysis.deliverable_review_decided"
    AI_USER_BUDGET_WARNING = "ai.user_budget_warning"
    AI_PROJECT_BUDGET_WARNING = "ai.project_budget_warning"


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


class AnalysisCommentMentionVariables(BaseModel):
    """analysis.comment_mention 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    actor_name: str = Field(min_length=1, max_length=100)
    canvas_name: str = Field(min_length=1, max_length=120)
    node_id: str = Field(min_length=1, max_length=64)
    excerpt: str = Field(min_length=1, max_length=200)


class AnalysisDeliverableReviewPendingVariables(BaseModel):
    """analysis.deliverable_review_pending 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    requester_name: str = Field(min_length=1, max_length=100)
    target_kind_label: str = Field(min_length=1, max_length=32)
    target_title: str = Field(min_length=1, max_length=120)
    target_version: int = Field(ge=1)


class AnalysisDeliverableReviewDecidedVariables(BaseModel):
    """analysis.deliverable_review_decided 模板变量模型。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decider_name: str = Field(min_length=1, max_length=100)
    target_kind_label: str = Field(min_length=1, max_length=32)
    target_title: str = Field(min_length=1, max_length=120)
    outcome_label: str = Field(min_length=1, max_length=32)


class AiUserBudgetWarningVariables(BaseModel):
    """ai.user_budget_warning 模板变量模型（BL-032D）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    month: str = Field(min_length=7, max_length=7)
    used_cny: str = Field(min_length=1, max_length=32)
    budget_cny: str = Field(min_length=1, max_length=32)
    warn_percent: int = Field(ge=50, le=99)


class AiProjectBudgetWarningVariables(BaseModel):
    """ai.project_budget_warning 模板变量模型（BL-032D）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    project_name: str = Field(min_length=1, max_length=100)
    month: str = Field(min_length=7, max_length=7)
    used_cny: str = Field(min_length=1, max_length=32)
    budget_cny: str = Field(min_length=1, max_length=32)
    warn_percent: int = Field(ge=50, le=99)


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
        code=TemplateCode.ANALYSIS_COMMENT_MENTION,
        level=NotificationLevel.NORMAL,
        title="分析画布评论提及：{canvas_name}",
        body="{actor_name} 在画布「{canvas_name}」节点 {node_id} 的评论中提及了您：{excerpt}",
        variables_model=AnalysisCommentMentionVariables,
        link_target=None,
    ),
    TemplateDeclaration(
        code=TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_PENDING,
        level=NotificationLevel.IMPORTANT,
        title="待审核分析成果：{target_title}",
        body=(
            "{requester_name} 提交了{target_kind_label}「{target_title}」（v{target_version}）"
            "审核申请，请及时前往工作台复核。"
        ),
        variables_model=AnalysisDeliverableReviewPendingVariables,
        link_target=None,
    ),
    TemplateDeclaration(
        code=TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_DECIDED,
        level=NotificationLevel.NORMAL,
        title="分析成果审核结果：{target_title}（{outcome_label}）",
        body="{decider_name} 已对{target_kind_label}「{target_title}」作出审核决定：{outcome_label}。",
        variables_model=AnalysisDeliverableReviewDecidedVariables,
        link_target=None,
    ),
    TemplateDeclaration(
        code=TemplateCode.AI_USER_BUDGET_WARNING,
        level=NotificationLevel.IMPORTANT,
        title="个人月度 AI 预算预警（{month}）",
        body=(
            "您在 {month} 月的 AI 调用累计费用已达 ¥{used_cny}，"
            "达到个人月度预算上限（¥{budget_cny}）的 {warn_percent}% 预警阈值。"
            "超额后将自动拦截新增模型调用，请合理规划分析任务。"
        ),
        variables_model=AiUserBudgetWarningVariables,
        link_target=None,
    ),
    TemplateDeclaration(
        code=TemplateCode.AI_PROJECT_BUDGET_WARNING,
        level=NotificationLevel.IMPORTANT,
        title="分析项目月度 AI 预算预警：{project_name}（{month}）",
        body=(
            "分析项目「{project_name}」在 {month} 月的 AI 调用累计费用已达 ¥{used_cny}，"
            "达到项目月度预算上限（¥{budget_cny}）的 {warn_percent}% 预警阈值。"
            "超额后该项目下将自动拦截新增模型调用，请及时核查或调整项目预算。"
        ),
        variables_model=AiProjectBudgetWarningVariables,
        link_target=None,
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
    "AiProjectBudgetWarningVariables",
    "AiUserBudgetWarningVariables",
    "AnalysisCommentMentionVariables",
    "AnalysisDeliverableReviewDecidedVariables",
    "AnalysisDeliverableReviewPendingVariables",
    "ApprovalDecidedVariables",
    "ApprovalPendingVariables",
    "OpsAlertResolvedVariables",
    "OpsAlertVariables",
    "TaskFailedVariables",
    "TaskSucceededVariables",
    "TemplateCode",
    "TemplateDeclaration",
    "get_template_declaration",
    "render_template",
]
