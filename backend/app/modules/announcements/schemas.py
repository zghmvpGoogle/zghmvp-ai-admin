"""公告管理与收件人阅读确认接口模型、目标模型、草稿补丁与发布任务载荷（#114–#117）。"""

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.db.platform.announcements import AnnouncementStatus, AnnouncementVersionStatus
from app.db.tenant.object_grants import ObjectGrantAccessLevel, ObjectGrantGranteeType
from app.modules.announcements.tiptap import (
    MAX_TIPTAP_BYTES,
    MAX_TIPTAP_DEPTH,
    MAX_TIPTAP_NODES,
    MAX_TIPTAP_TEXT_LEN,
    BlockNode,
    BlockquoteNode,
    BoldMark,
    BulletListNode,
    CodeBlockAttrs,
    CodeBlockNode,
    CodeMark,
    FileAttachmentAttrs,
    FileAttachmentNode,
    HardBreakNode,
    HeadingAttrs,
    HeadingNode,
    HorizontalRuleNode,
    ImageAttrs,
    ImageNode,
    InlineNode,
    ItalicMark,
    LinkMark,
    LinkMarkAttrs,
    ListItemNode,
    OrderedListAttrs,
    OrderedListNode,
    ParagraphNode,
    StrikeMark,
    TextNode,
    TiptapDoc,
    TiptapMark,
    UnderlineMark,
    default_empty_tiptap_doc,
    extract_tiptap_file_refs,
    rewrite_tiptap_file_ids,
    serialize_tiptap_doc,
    validate_tiptap_doc,
)
from app.modules.notifications.schemas import NotificationLevel
from app.tasks.dispatch import TaskPayload, TenantTaskPayload

ANNOUNCEMENT_PUBLISH_TASK_NAME = "announcements.publish"
PLATFORM_ANNOUNCEMENT_PUBLISH_TASK_NAME = "announcements.platform_publish"

type AnnouncementSource = Literal["tenant", "platform"]


class AnnouncementTargetOptionType(StrEnum):
    """租户公告发送目标候选类型。"""

    DEPARTMENT = "department"
    ROLE = "role"
    GROUP = "group"
    EMPLOYEE = "employee"


class RecipientReadStatusFilter(StrEnum):
    """公告阅读名单状态筛选。"""

    ALL = "all"
    UNVIEWED = "unviewed"
    VIEWED = "viewed"
    ACKNOWLEDGED = "acknowledged"
    UNACKNOWLEDGED = "unacknowledged"


class UploadedAnnouncementAssetResponse(BaseModel):
    """公告素材暂存上传响应（图片或附件）。"""

    file_id: UUID = Field(description="暂存文件编号")
    original_name: str = Field(description="净化后的原始文件名")
    extension: str = Field(description="小写文件扩展名")
    mime_type: str = Field(description="服务端内容嗅探确认的 MIME 类型")
    size_bytes: int = Field(ge=0, description="文件大小（字节）")
    purpose: Literal["inline_image", "attachment"] = Field(description="上传用途")


class DepartmentTargetItem(BaseModel):
    """部门目标条目（支持可选包含下级部门）。"""

    model_config = ConfigDict(extra="forbid")

    department_id: UUID = Field(description="部门编号")
    include_descendants: bool = Field(default=True, description="是否包含下级子部门")


class AnnouncementTargets(BaseModel):
    """租户公告目标范围声明。"""

    model_config = ConfigDict(extra="forbid")

    all: bool = Field(default=False, description="是否发送给全租户有效成员")
    departments: list[DepartmentTargetItem] = Field(default_factory=list, description="目标部门列表")
    roles: list[UUID] = Field(default_factory=list, description="目标角色编号列表")
    groups: list[UUID] = Field(default_factory=list, description="目标用户组编号列表")
    employees: list[UUID] = Field(default_factory=list, description="目标员工编号列表")


class PlatformAnnouncementTargets(BaseModel):
    """平台公告目标范围声明。"""

    model_config = ConfigDict(extra="forbid")

    all_tenants: bool = Field(default=False, description="是否发送给全部就绪租户的有效成员")
    tenant_ids: list[UUID] = Field(default_factory=list, description="指定目标租户编号列表")


class DraftPatch(BaseModel):
    """公告草稿增量更新补丁（全字段可选；供租户保存与 S6 announcement_update_draft 复用）。"""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=120, description="公告标题")
    summary: str | None = Field(default=None, max_length=300, description="公告摘要")
    content: dict[str, Any] | None = Field(default=None, description="Tiptap JSON 富文本正文")
    level: NotificationLevel | None = Field(default=None, description="提醒级别")
    enforced: bool | None = Field(default=None, description="是否开启强制模式（仅 urgent 可开启）")
    min_read_seconds: int | None = Field(default=None, ge=0, le=300, description="最短阅读秒数")
    targets: AnnouncementTargets | None = Field(default=None, description="租户发送目标")
    scheduled_at: datetime | None = Field(default=None, description="定时发布时间（UTC/带时区）")
    expires_at: datetime | None = Field(default=None, description="到期时间（UTC/带时区）")
    pinned: bool | None = Field(default=None, description="是否置顶")


class PlatformDraftPatch(BaseModel):
    """平台公告草稿增量更新补丁（全字段可选）。"""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=120, description="公告标题")
    summary: str | None = Field(default=None, max_length=300, description="公告摘要")
    content: dict[str, Any] | None = Field(default=None, description="Tiptap JSON 富文本正文")
    level: NotificationLevel | None = Field(default=None, description="提醒级别")
    enforced: bool | None = Field(default=None, description="是否开启强制模式（仅 urgent 可开启）")
    min_read_seconds: int | None = Field(default=None, ge=0, le=300, description="最短阅读秒数")
    targets: PlatformAnnouncementTargets | None = Field(default=None, description="平台发送目标")
    scheduled_at: datetime | None = Field(default=None, description="定时发布时间（UTC/带时区）")
    expires_at: datetime | None = Field(default=None, description="到期时间（UTC/带时区）")
    pinned: bool | None = Field(default=None, description="是否置顶")


class CreateAnnouncementDraftRequest(BaseModel):
    """新建租户公告草稿请求。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=120, description="公告标题")
    summary: str | None = Field(default=None, max_length=300, description="公告摘要")
    content: dict[str, Any] | None = Field(default=None, description="Tiptap JSON 富文本正文")
    level: NotificationLevel = Field(default=NotificationLevel.NORMAL, description="提醒级别")
    enforced: bool = Field(default=False, description="是否开启强制模式")
    min_read_seconds: int = Field(default=0, ge=0, le=300, description="最短阅读秒数")
    targets: AnnouncementTargets = Field(default_factory=AnnouncementTargets, description="发送目标")
    scheduled_at: datetime | None = Field(default=None, description="定时发布时间")
    expires_at: datetime | None = Field(default=None, description="到期时间")
    pinned: bool = Field(default=False, description="是否置顶")


class CreatePlatformAnnouncementDraftRequest(BaseModel):
    """新建平台公告草稿请求。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=120, description="公告标题")
    summary: str | None = Field(default=None, max_length=300, description="公告摘要")
    content: dict[str, Any] | None = Field(default=None, description="Tiptap JSON 富文本正文")
    level: NotificationLevel = Field(default=NotificationLevel.NORMAL, description="提醒级别")
    enforced: bool = Field(default=False, description="是否开启强制模式")
    min_read_seconds: int = Field(default=0, ge=0, le=300, description="最短阅读秒数")
    targets: PlatformAnnouncementTargets = Field(
        default_factory=PlatformAnnouncementTargets,
        description="平台发送目标",
    )
    scheduled_at: datetime | None = Field(default=None, description="定时发布时间")
    expires_at: datetime | None = Field(default=None, description="到期时间")
    pinned: bool = Field(default=False, description="是否置顶")


class UpdateAnnouncementDraftRequest(DraftPatch):
    """保存租户公告草稿请求（携带乐观锁版本号）。"""

    expected_version: int = Field(ge=1, description="客户端当前持有的草稿版本号")


class UpdatePlatformAnnouncementDraftRequest(PlatformDraftPatch):
    """保存平台公告草稿请求（携带乐观锁版本号）。"""

    expected_version: int = Field(ge=1, description="客户端当前持有的草稿版本号")


class CollaboratorGrantItem(BaseModel):
    """公告协作者授权项。"""

    model_config = ConfigDict(extra="forbid")

    grantee_type: ObjectGrantGranteeType = Field(description="受权主体类型：employee 或 department")
    grantee_id: UUID = Field(description="员工或部门编号")
    access_level: ObjectGrantAccessLevel = Field(description="授权级别：read 或 edit")
    include_descendants: bool = Field(default=True, description="部门受权时是否包含下级部门")


class CollaboratorGrantView(CollaboratorGrantItem):
    """公告协作者展示项（附带名称）。"""

    grantee_name: str = Field(description="员工姓名或部门名称")


class UpdateAnnouncementCollaboratorsRequest(BaseModel):
    """全量替换公告协作者请求。"""

    model_config = ConfigDict(extra="forbid")

    grants: list[CollaboratorGrantItem] = Field(default_factory=list, max_length=200, description="协作者授权列表")


class UpdateAnnouncementCollaboratorsResponse(BaseModel):
    """更新公告协作者响应。"""

    announcement_id: UUID = Field(description="公告编号")
    collaborators: list[CollaboratorGrantView] = Field(description="最新协作者授权列表")


class AnnouncementVersionSummary(BaseModel):
    """公告版本摘要。"""

    version_id: UUID = Field(description="版本编号")
    version_no: int = Field(ge=1, description="版本号")
    title: str = Field(description="版本标题")
    level: NotificationLevel = Field(description="提醒级别")
    enforced: bool = Field(description="是否开启强制模式")
    min_read_seconds: int = Field(ge=0, description="最短阅读秒数")
    status: AnnouncementVersionStatus = Field(description="版本状态")
    recipient_count: int = Field(ge=0, description="收件快照人数")
    scheduled_at: datetime | None = Field(default=None, description="定时发布时间")
    expires_at: datetime | None = Field(default=None, description="到期时间")
    publish_requested_at: datetime = Field(description="发起发布时间")
    activated_at: datetime | None = Field(default=None, description="实际生效时间")
    superseded_at: datetime | None = Field(default=None, description="被新版本替代时间")
    revoked_at: datetime | None = Field(default=None, description="撤回时间")


class AnnouncementVersionDetail(AnnouncementVersionSummary):
    """公告版本完整快照详情。"""

    announcement_id: UUID = Field(description="所属公告编号")
    summary: str | None = Field(default=None, description="版本摘要")
    content: dict[str, Any] = Field(description="经白名单复核的 Tiptap JSON 正文")
    targets: dict[str, Any] = Field(description="发布时目标范围快照")
    pinned: bool = Field(description="是否置顶")
    file_ids: list[UUID] = Field(description="该版本引用的素材文件编号列表")


class AnnouncementListItem(BaseModel):
    """公告管理列表单行。"""

    id: UUID = Field(description="公告编号")
    status: AnnouncementStatus = Field(description="公告状态")
    version: int = Field(ge=1, description="草稿乐观锁版本号")
    title: str = Field(description="标题")
    summary: str | None = Field(default=None, description="摘要")
    level: NotificationLevel = Field(description="提醒级别")
    enforced: bool = Field(description="是否强制模式")
    min_read_seconds: int = Field(ge=0, description="最短阅读秒数")
    pinned: bool = Field(description="是否置顶")
    current_version_no: int = Field(ge=0, description="当前生效版本号（未发布为 0）")
    current_version_id: UUID | None = Field(default=None, description="最新版本编号")
    current_version_status: AnnouncementVersionStatus | None = Field(default=None, description="最新版本状态")
    recipient_count: int = Field(ge=0, description="最新版本收件人数")
    viewed_count: int = Field(ge=0, description="最新版本已查看人数")
    acknowledged_count: int = Field(ge=0, description="最新版本已确认人数")
    scheduled_at: datetime | None = Field(default=None, description="定时发布时间")
    activated_at: datetime | None = Field(default=None, description="生效时间")
    expires_at: datetime | None = Field(default=None, description="到期时间")
    owner_name: str = Field(description="创建人姓名")
    updated_at: datetime = Field(description="最后更新时间")
    created_at: datetime = Field(description="创建时间")


class AnnouncementListResponse(BaseModel):
    """公告管理分页列表响应。"""

    items: list[AnnouncementListItem] = Field(description="公告列表")
    total: int = Field(ge=0, description="符合条件的总数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="每页条数")


class AnnouncementDetailResponse(BaseModel):
    """公告完整详情（草稿工作区 + 历史版本 + 协作者）。"""

    id: UUID = Field(description="公告编号")
    status: AnnouncementStatus = Field(description="公告状态")
    version: int = Field(ge=1, description="草稿乐观锁版本号")
    title: str = Field(description="草稿标题")
    summary: str | None = Field(default=None, description="草稿摘要")
    content: dict[str, Any] = Field(description="经白名单复核的草稿 Tiptap JSON 正文")
    level: NotificationLevel = Field(description="草稿提醒级别")
    enforced: bool = Field(description="草稿是否强制模式")
    min_read_seconds: int = Field(ge=0, description="草稿最短阅读秒数")
    targets: dict[str, Any] = Field(description="草稿发送目标")
    scheduled_at: datetime | None = Field(default=None, description="草稿定时发布时间")
    expires_at: datetime | None = Field(default=None, description="草稿到期时间")
    pinned: bool = Field(description="草稿是否置顶")
    current_version_no: int = Field(ge=0, description="当前生效版本号")
    owner_id: UUID = Field(description="所有者编号（租户为员工编号，平台为账号编号）")
    owner_name: str = Field(description="所有者姓名")
    can_edit: bool = Field(description="当前用户是否可编辑草稿")
    can_manage_collaborators: bool = Field(description="当前用户是否可管理协作者")
    revoked_at: datetime | None = Field(default=None, description="撤回时间")
    revoke_reason: str | None = Field(default=None, description="撤回原因")
    created_at: datetime = Field(description="创建时间")
    updated_at: datetime = Field(description="更新时间")
    versions: list[AnnouncementVersionSummary] = Field(description="历史发布版本列表（按版本号倒序）")
    collaborators: list[CollaboratorGrantView] = Field(default_factory=list, description="协作者列表（平台公告为空）")


class AnnouncementDeleteResponse(BaseModel):
    """删除公告草稿响应。"""

    deleted_id: UUID = Field(description="已删除的公告编号")


class TargetOptionItem(BaseModel):
    """发送目标可选项（仅编号与名称，不含敏感信息）。"""

    id: UUID = Field(description="目标编号")
    name: str = Field(description="目标名称")
    subtitle: str | None = Field(default=None, description="辅助标识（如部门路径或租户编码）")


class AnnouncementTargetOptionsResponse(BaseModel):
    """发送目标可选项列表响应。"""

    items: list[TargetOptionItem] = Field(description="匹配的可选项列表")


class EstimateAnnouncementRecipientsRequest(BaseModel):
    """预计收件人数请求（可选覆盖草稿目标）。"""

    model_config = ConfigDict(extra="forbid")

    targets: AnnouncementTargets | None = Field(default=None, description="待评估目标（为空时使用草稿当前目标）")


class EstimatePlatformAnnouncementRecipientsRequest(BaseModel):
    """平台公告预计收件人数请求。"""

    model_config = ConfigDict(extra="forbid")

    targets: PlatformAnnouncementTargets | None = Field(
        default=None,
        description="待评估目标（为空时使用草稿当前目标）",
    )


class EstimateRecipientsResponse(BaseModel):
    """预计收件人数响应。"""

    estimated_count: int = Field(ge=0, description="预计收件去重人数")
    target_tenant_count: int | None = Field(default=None, description="目标就绪租户数量（仅平台公告返回）")


class PublishAnnouncementRequest(BaseModel):
    """发布或发布修订版请求。"""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, description="客户端当前持有的草稿版本号")


class PublishAnnouncementResponse(BaseModel):
    """公告发布受理响应。"""

    announcement_id: UUID = Field(description="公告编号")
    version_id: UUID = Field(description="新生成的版本编号")
    version_no: int = Field(ge=1, description="新生成的版本号")
    status: AnnouncementVersionStatus = Field(description="版本当前状态（publishing 或 scheduled）")
    scheduled_at: datetime | None = Field(default=None, description="定时发布时间")


class RevokeAnnouncementRequest(BaseModel):
    """撤回公告请求。"""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(description="撤回原因（必填，1–200 字）")


class RevokeAnnouncementResponse(BaseModel):
    """撤回公告响应。"""

    announcement_id: UUID = Field(description="公告编号")
    status: AnnouncementStatus = Field(description="最新公告状态（revoked）")
    revoked_at: datetime = Field(description="撤回时间")
    revoke_reason: str = Field(description="撤回原因")
    revoked_version_count: int = Field(ge=0, description="一并撤回的生效/待发版本数")


class AnnouncementVersionStatsResponse(BaseModel):
    """公告版本阅读与确认统计。"""

    announcement_id: UUID = Field(description="公告编号")
    version_id: UUID = Field(description="版本编号")
    version_no: int = Field(ge=1, description="版本号")
    status: AnnouncementVersionStatus = Field(description="版本状态")
    level: NotificationLevel = Field(description="提醒级别")
    enforced: bool = Field(description="是否强制模式")
    total_recipients: int = Field(ge=0, description="收件快照总人数")
    viewed_count: int = Field(ge=0, description="已查看人数")
    unviewed_count: int = Field(ge=0, description="未查看人数")
    acknowledged_count: int = Field(ge=0, description="已确认人数")
    unacknowledged_count: int = Field(ge=0, description="未确认人数")
    dismissed_count: int = Field(ge=0, description="已收起横幅人数")
    view_rate: float = Field(ge=0.0, le=1.0, description="查看率（0–1）")
    ack_rate: float = Field(ge=0.0, le=1.0, description="确认率（0–1）")
    last_reminded_at: datetime | None = Field(default=None, description="最近一次再提醒时间")


class AnnouncementRecipientItem(BaseModel):
    """公告阅读名单单条记录。"""

    recipient_id: UUID = Field(description="收件人编号（租户为员工编号，平台为账号编号）")
    display_name: str = Field(description="收件人姓名")
    employee_no: str | None = Field(default=None, description="工号（租户公告返回）")
    username: str | None = Field(default=None, description="登录用户名（平台公告返回）")
    department_name: str | None = Field(default=None, description="所属主部门名称（租户公告返回）")
    first_viewed_at: datetime | None = Field(default=None, description="首次查看时间")
    acknowledged_at: datetime | None = Field(default=None, description="确认时间")
    dismissed_at: datetime | None = Field(default=None, description="横幅收起时间")
    remind_count: int = Field(ge=0, description="累计再提醒次数")
    last_reminded_at: datetime | None = Field(default=None, description="最近再提醒时间")


class AnnouncementRecipientListResponse(BaseModel):
    """公告阅读名单分页响应。"""

    items: list[AnnouncementRecipientItem] = Field(description="收件人阅读状态列表")
    total: int = Field(ge=0, description="符合条件的总人数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="每页条数")


class RemindAnnouncementResponse(BaseModel):
    """再次提醒未查看收件人响应。"""

    announcement_id: UUID = Field(description="公告编号")
    version_id: UUID = Field(description="版本编号")
    reminded_count: int = Field(ge=0, description="本次提醒的未查看人数")
    reminded_at: datetime = Field(description="本次提醒时间")


# ---------------------------------------------------------------------------
# 收件人侧 7 个接口模型（#117 S5B-P3）
# ---------------------------------------------------------------------------


class MyAnnouncementItem(BaseModel):
    """收件人侧公告列表项与待处理项。"""

    source: AnnouncementSource = Field(description="公告来源：tenant 或 platform")
    announcement_id: UUID = Field(description="公告主记录编号")
    version_id: UUID = Field(description="版本编号")
    version_no: int = Field(ge=1, description="版本号")
    title: str = Field(description="标题")
    summary: str | None = Field(default=None, description="摘要")
    level: NotificationLevel = Field(description="提醒级别")
    enforced: bool = Field(description="是否开启强制模式")
    min_read_seconds: int = Field(ge=0, description="最短阅读秒数")
    pinned: bool = Field(description="是否置顶")
    status: AnnouncementVersionStatus = Field(description="版本状态")
    activated_at: datetime | None = Field(default=None, description="生效时间")
    expires_at: datetime | None = Field(default=None, description="到期时间")
    first_viewed_at: datetime | None = Field(default=None, description="本人首次查看时间")
    acknowledged_at: datetime | None = Field(default=None, description="本人确认时间")
    dismissed_at: datetime | None = Field(default=None, description="本人收起横幅时间")
    ack_available_at: datetime | None = Field(default=None, description="允许点击确认的最早服务端时间")


class MyAnnouncementListResponse(BaseModel):
    """收件人侧公告分页列表响应。"""

    items: list[MyAnnouncementItem] = Field(description="我的公告列表")
    total: int = Field(ge=0, description="总数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="每页条数")


class PendingAnnouncementsResponse(BaseModel):
    """收件人待处理公告汇总（含服务端时钟用于前端倒计时校准）。"""

    server_now: datetime = Field(description="服务端当前 UTC 时间")
    urgent_pending: list[MyAnnouncementItem] = Field(description="待确认的生效中紧急公告（强制优先）")
    important_unread: list[MyAnnouncementItem] = Field(description="未查看的生效中重要公告")
    active_banners: list[MyAnnouncementItem] = Field(description="生效中且未收起的横幅公告")


class MyAnnouncementDetailResponse(MyAnnouncementItem):
    """收件人侧单条公告完整详情。"""

    content: dict[str, Any] = Field(description="经白名单复核的 Tiptap JSON 正文")
    server_now: datetime = Field(description="服务端当前 UTC 时间")


class RecordAnnouncementViewResponse(BaseModel):
    """记录首次查看响应（幂等）。"""

    version_id: UUID = Field(description="版本编号")
    first_viewed_at: datetime = Field(description="服务端记录的首次查看时间")
    ack_available_at: datetime | None = Field(default=None, description="允许确认的最早服务端时间（紧急公告返回）")
    server_now: datetime = Field(description="服务端当前 UTC 时间")


class AcknowledgeAnnouncementResponse(BaseModel):
    """确认紧急公告响应（幂等）。"""

    version_id: UUID = Field(description="版本编号")
    acknowledged_at: datetime = Field(description="服务端记录的确认时间")


class DismissAnnouncementBannerResponse(BaseModel):
    """收起横幅公告响应（幂等）。"""

    version_id: UUID = Field(description="版本编号")
    dismissed_at: datetime = Field(description="服务端记录的收起时间")


# ---------------------------------------------------------------------------
# 后台发布任务载荷契约
# ---------------------------------------------------------------------------


class AnnouncementPublishPayload(TenantTaskPayload):
    """租户公告收件快照生成与激活任务载荷（v1）。"""

    version_id: UUID


class PlatformAnnouncementPublishPayload(TaskPayload):
    """平台公告跨租户收件快照生成与激活任务载荷（v1）。"""

    version_id: UUID


__all__ = [
    "ANNOUNCEMENT_PUBLISH_TASK_NAME",
    "MAX_TIPTAP_BYTES",
    "MAX_TIPTAP_DEPTH",
    "MAX_TIPTAP_NODES",
    "MAX_TIPTAP_TEXT_LEN",
    "PLATFORM_ANNOUNCEMENT_PUBLISH_TASK_NAME",
    "AcknowledgeAnnouncementResponse",
    "AnnouncementDeleteResponse",
    "AnnouncementDetailResponse",
    "AnnouncementListItem",
    "AnnouncementListResponse",
    "AnnouncementPublishPayload",
    "AnnouncementRecipientItem",
    "AnnouncementRecipientListResponse",
    "AnnouncementSource",
    "AnnouncementStatus",
    "AnnouncementTargetOptionType",
    "AnnouncementTargetOptionsResponse",
    "AnnouncementTargets",
    "AnnouncementVersionDetail",
    "AnnouncementVersionStatsResponse",
    "AnnouncementVersionStatus",
    "AnnouncementVersionSummary",
    "BlockNode",
    "BlockquoteNode",
    "BoldMark",
    "BulletListNode",
    "CodeBlockAttrs",
    "CodeBlockNode",
    "CodeMark",
    "CollaboratorGrantItem",
    "CollaboratorGrantView",
    "CreateAnnouncementDraftRequest",
    "CreatePlatformAnnouncementDraftRequest",
    "DepartmentTargetItem",
    "DismissAnnouncementBannerResponse",
    "DraftPatch",
    "EstimateAnnouncementRecipientsRequest",
    "EstimatePlatformAnnouncementRecipientsRequest",
    "EstimateRecipientsResponse",
    "FileAttachmentAttrs",
    "FileAttachmentNode",
    "HardBreakNode",
    "HeadingAttrs",
    "HeadingNode",
    "HorizontalRuleNode",
    "ImageAttrs",
    "ImageNode",
    "InlineNode",
    "ItalicMark",
    "LinkMark",
    "LinkMarkAttrs",
    "ListItemNode",
    "MyAnnouncementDetailResponse",
    "MyAnnouncementItem",
    "MyAnnouncementListResponse",
    "NotificationLevel",
    "OrderedListAttrs",
    "OrderedListNode",
    "ParagraphNode",
    "PendingAnnouncementsResponse",
    "PlatformAnnouncementPublishPayload",
    "PlatformAnnouncementTargets",
    "PlatformDraftPatch",
    "PublishAnnouncementRequest",
    "PublishAnnouncementResponse",
    "RecipientReadStatusFilter",
    "RecordAnnouncementViewResponse",
    "RemindAnnouncementResponse",
    "RevokeAnnouncementRequest",
    "RevokeAnnouncementResponse",
    "StrikeMark",
    "TargetOptionItem",
    "TextNode",
    "TiptapDoc",
    "TiptapMark",
    "UnderlineMark",
    "UpdateAnnouncementCollaboratorsRequest",
    "UpdateAnnouncementCollaboratorsResponse",
    "UpdateAnnouncementDraftRequest",
    "UpdatePlatformAnnouncementDraftRequest",
    "UploadedAnnouncementAssetResponse",
    "default_empty_tiptap_doc",
    "extract_tiptap_file_refs",
    "rewrite_tiptap_file_ids",
    "serialize_tiptap_doc",
    "validate_tiptap_doc",
]
