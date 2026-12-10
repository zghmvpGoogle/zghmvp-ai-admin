"""公告域 AI 只读工具、首个受控写入工具 announcement_update_draft 与页面 AI 规格（#121 / #124）。

安全不变量：
- 全仓仅注册 announcement_update_draft 这一个 CONFIRM_WRITE 工具（requires_approval=True，retries=0）；
- 严禁注册发布、撤回、删除、协作者管理或强制模式修改工具；
- <AiFill> 严禁填写强制模式（enforced）、最短阅读、协作者与指定人员目标（employees）；
- 写作辅助绝不自动保存草稿，正文经 Markdown ↔ 公告富文本白名单 TiptapDoc 严格复核。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.ai.agent import AiRunDeps
from app.ai.egress import scrub_pii_text
from app.ai.protocol import AiConfirmationCardField
from app.ai.tools.registry import (
    FormFillContextBundle,
    TargetPrecheckResult,
    ToolCardDescription,
    ToolRisk,
    WritingAssistContextBundle,
    ai_form_fill,
    ai_tool,
    ai_writing_assist,
)
from app.auth.permissions import ANNOUNCEMENT_DRAFT_EDIT
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiScene
from app.modules.announcements import service as announcements_service
from app.modules.announcements.markdown import MarkdownConversionError, markdown_to_tiptap, tiptap_to_markdown
from app.modules.announcements.schemas import (
    AnnouncementStatus,
    AnnouncementTargetOptionType,
    DraftPatch,
    NotificationLevel,
    validate_tiptap_doc,
)
from app.tenancy import open_tenant_session

# ---------------------------------------------------------------------------
# 助手只读工具：announcement_list_drafts / announcement_get_draft
# ---------------------------------------------------------------------------


class AnnouncementListDraftsParams(BaseModel):
    """announcement_list_drafts 工具入参。"""

    model_config = ConfigDict(extra="forbid")

    keyword: str | None = Field(default=None, max_length=100, description="按公告标题关键字筛选（选填）")
    limit: int = Field(default=10, ge=1, le=20, description="最多返回条数（1–20）")


class AiAnnouncementDraftSummary(BaseModel):
    """公告草稿列表出参白名单项。"""

    model_config = ConfigDict(extra="forbid")

    announcement_id: UUID = Field(description="公告草稿编号")
    title: str = Field(description="草稿标题")
    version: int = Field(ge=1, description="草稿乐观锁版本号")
    updated_at: datetime = Field(description="最近修改时间")


class AnnouncementListDraftsOutput(BaseModel):
    """announcement_list_drafts 工具出参白名单模型。"""

    model_config = ConfigDict(extra="forbid")

    items: list[AiAnnouncementDraftSummary] = Field(description="当前用户具备对象编辑权的草稿公告列表")
    total: int = Field(ge=0, description="可编辑草稿总数")


class AnnouncementGetDraftParams(BaseModel):
    """announcement_get_draft 工具入参。"""

    model_config = ConfigDict(extra="forbid")

    announcement_id: UUID = Field(description="待读取的公告草稿编号")


class AiAnnouncementDraftDetail(BaseModel):
    """announcement_get_draft 工具出参白名单模型（正文转 Markdown，外发前经 PII 脱敏）。"""

    model_config = ConfigDict(extra="forbid")

    announcement_id: UUID = Field(description="公告草稿编号")
    title: str = Field(description="草稿标题")
    summary: str | None = Field(default=None, description="草稿摘要")
    content_markdown: str = Field(description="由白名单 TiptapDoc 转换后的 Markdown 正文")
    version: int = Field(ge=1, description="草稿乐观锁版本号")
    status: str = Field(description="公告状态（恒为 draft）")
    updated_at: datetime = Field(description="最近修改时间")


@ai_tool(
    name="announcement_list_drafts",
    title="列出可编辑公告草稿",
    description="列出当前用户有对象编辑权限的草稿状态（draft）公告标题、版本号与更新时间（最多 20 条）。",
    params=AnnouncementListDraftsParams,
    output=AnnouncementListDraftsOutput,
    permission=ANNOUNCEMENT_DRAFT_EDIT,
    risk=ToolRisk.READ_ONLY,
    scenes=(AiScene.ASSISTANT_CHAT,),
)
async def announcement_list_drafts_tool(
    deps: AiRunDeps,
    params: AnnouncementListDraftsParams,
) -> AnnouncementListDraftsOutput:
    now = deps.now()
    editable_items: list[AiAnnouncementDraftSummary] = []
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        listed = await announcements_service.list_announcements(
            deps.tenant_context,
            t_sess,
            status=AnnouncementStatus.DRAFT,
            keyword=params.keyword,
            page=1,
            page_size=50,
        )
        for item in listed.items:
            try:
                detail = await announcements_service.get_announcement(deps.tenant_context, t_sess, item.id)
            except AppError:
                continue
            if not detail.can_edit or detail.status is not AnnouncementStatus.DRAFT:
                continue
            editable_items.append(
                AiAnnouncementDraftSummary(
                    announcement_id=detail.id,
                    title=detail.title,
                    version=detail.version,
                    updated_at=detail.updated_at,
                )
            )
    capped = editable_items[: params.limit]
    return AnnouncementListDraftsOutput(items=capped, total=len(editable_items))


@ai_tool(
    name="announcement_get_draft",
    title="读取公告草稿详情",
    description="按编号读取当前用户有编辑权限的草稿状态公告标题、摘要、Markdown 正文与当前版本号。",
    params=AnnouncementGetDraftParams,
    output=AiAnnouncementDraftDetail,
    permission=ANNOUNCEMENT_DRAFT_EDIT,
    risk=ToolRisk.READ_ONLY,
    scenes=(AiScene.ASSISTANT_CHAT,),
)
async def announcement_get_draft_tool(
    deps: AiRunDeps,
    params: AnnouncementGetDraftParams,
) -> AiAnnouncementDraftDetail:
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        detail = await announcements_service.get_announcement(deps.tenant_context, t_sess, params.announcement_id)
    if not detail.can_edit or detail.status is not AnnouncementStatus.DRAFT:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权限或非草稿公告")
    md_body = tiptap_to_markdown(detail.content)
    return AiAnnouncementDraftDetail(
        announcement_id=detail.id,
        title=detail.title,
        summary=detail.summary,
        content_markdown=md_body,
        version=detail.version,
        status=detail.status.value,
        updated_at=detail.updated_at,
    )


# ---------------------------------------------------------------------------
# 首个受控写入工具：announcement_update_draft（ADR 0008 + ADR 0014 §8）
# ---------------------------------------------------------------------------


class AnnouncementUpdateDraftParams(BaseModel):
    """announcement_update_draft 写入工具入参（须经一次性确认凭证批准后方可执行）。"""

    model_config = ConfigDict(extra="forbid")

    announcement_id: UUID = Field(description="待更新的公告草稿编号")
    expected_version: int = Field(ge=1, description="修改前读取到的草稿乐观锁版本号")
    title: str = Field(min_length=1, max_length=120, description="更新后的公告标题（1–120 字）")
    content_markdown: str = Field(
        min_length=1,
        max_length=50_000,
        description="更新后的公告 Markdown 正文（仅支持文本/标题/列表/引用/代码块/链接，禁止图片语法）",
    )
    summary: str | None = Field(default=None, max_length=300, description="更新后的公告摘要（选填，最多 300 字）")


class AnnouncementUpdateDraftOutput(BaseModel):
    """announcement_update_draft 写入成功出参白名单模型。"""

    model_config = ConfigDict(extra="forbid")

    ok: bool = Field(description="草稿保存是否成功")
    announcement_id: UUID = Field(description="已更新的公告草稿编号")
    title: str = Field(description="保存后的公告标题")
    version: int = Field(ge=1, description="保存后的新草稿版本号（expected_version + 1）")
    updated_at: datetime = Field(description="保存时间")


async def _resolve_announcement_draft_target(
    deps: AiRunDeps,
    params: AnnouncementUpdateDraftParams,
) -> TargetPrecheckResult:
    """目标解析器（暂停预检与消费前复检共用）：校验 Markdown 可映射性、草稿存在性、对象编辑权、草稿状态与版本。"""
    try:
        markdown_to_tiptap(params.content_markdown)
    except MarkdownConversionError as exc:
        return TargetPrecheckResult(
            ok=False,
            target_type="announcement",
            target_id=str(params.announcement_id),
            void_reason="state_invalid",
            detail_message=str(exc),
        )

    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        try:
            detail = await announcements_service.get_announcement(deps.tenant_context, t_sess, params.announcement_id)
        except AppError as exc:
            if exc.code is ErrorCode.NOT_FOUND:
                return TargetPrecheckResult(
                    ok=False,
                    target_type="announcement",
                    target_id=str(params.announcement_id),
                    void_reason="not_found",
                    detail_message="目标公告草稿不存在或您无权查看",
                )
            return TargetPrecheckResult(
                ok=False,
                target_type="announcement",
                target_id=str(params.announcement_id),
                void_reason="permission_denied",
                detail_message=exc.message,
            )
        has_embedded_assets = await announcements_service.draft_has_embedded_assets(
            t_sess,
            announcement_id=detail.id,
            content=detail.content,
        )

    if not detail.can_edit:
        return TargetPrecheckResult(
            ok=False,
            target_type="announcement",
            target_id=str(detail.id),
            target_version=detail.version,
            target_display_name=detail.title or "未命名公告",
            void_reason="permission_denied",
            detail_message="您没有该公告草稿的对象编辑权限",
        )
    if detail.status is not AnnouncementStatus.DRAFT:
        return TargetPrecheckResult(
            ok=False,
            target_type="announcement",
            target_id=str(detail.id),
            target_version=detail.version,
            target_display_name=detail.title or "未命名公告",
            void_reason="state_invalid",
            detail_message="仅草稿状态的公告支持经 AI 修改，已发布或已撤回公告不可修改",
        )
    if detail.version != params.expected_version:
        return TargetPrecheckResult(
            ok=False,
            target_type="announcement",
            target_id=str(detail.id),
            target_version=detail.version,
            target_display_name=detail.title or "未命名草稿",
            void_reason="version_conflict",
            detail_message=f"该草稿当前版本为 v{detail.version}，与提交版本 v{params.expected_version} 不一致",
        )
    if has_embedded_assets:
        return TargetPrecheckResult(
            ok=False,
            target_type="announcement",
            target_id=str(detail.id),
            target_version=detail.version,
            target_display_name=detail.title or "未命名草稿",
            void_reason="state_invalid",
            detail_message=(
                "该草稿包含已上传的内嵌图片或附件，AI 整篇覆盖正文会导致原有素材被移除，"
                "请在富文本编辑器中使用写作辅助局部修改"
            ),
        )

    return TargetPrecheckResult(
        ok=True,
        target_type="announcement",
        target_id=str(detail.id),
        target_version=detail.version,
        target_display_name=detail.title or "未命名草稿",
    )


def _build_announcement_update_card(
    params: AnnouncementUpdateDraftParams,
    precheck: TargetPrecheckResult,
) -> ToolCardDescription:
    preview = scrub_pii_text(params.content_markdown.strip().replace("\n", " "))
    if len(preview) > 120:
        preview = preview[:120] + "…"
    fields: list[AiConfirmationCardField] = [
        AiConfirmationCardField(
            label="目标草稿",
            value=precheck.target_display_name or str(params.announcement_id),
        ),
        AiConfirmationCardField(label="目标版本号", value=f"v{params.expected_version}"),
        AiConfirmationCardField(label="新标题", value=scrub_pii_text(params.title)),
    ]
    if params.summary:
        fields.append(AiConfirmationCardField(label="新摘要", value=scrub_pii_text(params.summary)))
    fields.append(AiConfirmationCardField(label="正文要点", value=preview))
    return ToolCardDescription(
        description="更新公告草稿的标题、摘要与正文内容（仅保存草稿，不自动发布）",
        fields=tuple(fields),
        target_display_name=precheck.target_display_name or scrub_pii_text(params.title),
    )


@ai_tool(
    name="announcement_update_draft",
    title="修改公告草稿",
    description=(
        "更新指定草稿状态（draft）公告的标题、摘要与 Markdown 正文（需用户经确认卡片批准后才执行保存，不会自动发布）。"
    ),
    params=AnnouncementUpdateDraftParams,
    output=AnnouncementUpdateDraftOutput,
    permission=ANNOUNCEMENT_DRAFT_EDIT,
    risk=ToolRisk.CONFIRM_WRITE,
    scenes=(AiScene.ASSISTANT_CHAT,),
    target=_resolve_announcement_draft_target,
    card=_build_announcement_update_card,
)
async def announcement_update_draft_tool(
    deps: AiRunDeps,
    params: AnnouncementUpdateDraftParams,
) -> AnnouncementUpdateDraftOutput:
    try:
        tiptap_doc = markdown_to_tiptap(params.content_markdown)
    except MarkdownConversionError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, str(exc)) from None

    storage_root = deps.storage_root if deps.storage_root is not None else Path(".dev-data/storage")
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        # 复核公告仍为 draft 状态且未绑定内嵌图片或附件（防发布/加素材并发窗口）
        current = await announcements_service.get_announcement(deps.tenant_context, t_sess, params.announcement_id)
        if current.status is not AnnouncementStatus.DRAFT:
            raise AppError(ErrorCode.ANNOUNCEMENT_STATE_CONFLICT, "该公告已不再是草稿状态，无法更新")
        if await announcements_service.draft_has_embedded_assets(
            t_sess,
            announcement_id=current.id,
            content=current.content,
        ):
            raise AppError(
                ErrorCode.ANNOUNCEMENT_STATE_CONFLICT,
                "该草稿包含已上传的内嵌图片或附件，AI 整篇覆盖正文会导致原有素材被移除，"
                "请在富文本编辑器中使用写作辅助局部修改",
            )
        # 结束前面的只读隐式事务，确保 save_draft 的写守卫在干净事务中执行
        if t_sess.in_transaction():
            await t_sess.rollback()
        if p_sess.in_transaction():
            await p_sess.rollback()

        updated = await announcements_service.save_draft(
            deps.tenant_context,
            t_sess,
            p_sess,
            params.announcement_id,
            expected_version=params.expected_version,
            patch=DraftPatch(
                title=params.title,
                summary=params.summary,
                content=tiptap_doc,
            ),
            storage_root=storage_root,
            forbid_dropping_bound_assets=True,
            clock=deps.clock,
        )
    return AnnouncementUpdateDraftOutput(
        ok=True,
        announcement_id=updated.id,
        title=updated.title,
        version=updated.version,
        updated_at=updated.updated_at,
    )


# ---------------------------------------------------------------------------
# <AiFill> 规格：announcements.edit（场景 form_fill）
# ---------------------------------------------------------------------------


class AnnouncementFormFillProposal(BaseModel):
    """模型产出的公告表单预填建议（绝不含强制模式、最短阅读、协作者与指定人员目标）。"""

    title: str | None = Field(default=None, max_length=120, description="建议公告标题")
    summary: str | None = Field(default=None, max_length=300, description="建议公告摘要")
    level: NotificationLevel | None = Field(default=None, description="建议提醒级别：normal / important / urgent")
    all_members: bool | None = Field(default=None, description="是否发送给全租户有效成员")
    department_names: list[str] = Field(default_factory=list, description="目标部门名称或编号列表")
    role_names: list[str] = Field(default_factory=list, description="目标角色名称或编号列表")
    group_names: list[str] = Field(default_factory=list, description="目标用户组名称或编号列表")
    scheduled_at: datetime | None = Field(default=None, description="建议定时发布时间（ISO-8601）")
    expires_at: datetime | None = Field(default=None, description="建议到期时间（ISO-8601）")
    pinned: bool | None = Field(default=None, description="是否置顶")
    unresolved: list[str] = Field(default_factory=list, description="无法解析或禁止 AI 填写的意图片段")


_FORBIDDEN_FILL_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("强制", "强制模式（enforced）禁止由 AI 自动填写，请在确认权限后手动开启"),
    ("最短阅读", "最短阅读秒数（min_read_seconds）禁止由 AI 自动填写，请手动设置"),
    ("协作者", "公告协作者（collaborators）禁止由 AI 自动填写，请手动配置"),
)


@ai_form_fill(
    "announcements.edit",
    permission=ANNOUNCEMENT_DRAFT_EDIT,
    title="公告表单自然语言预填",
    description="根据中文描述生成公告标题、摘要、级别、可见目标与时间建议；严禁填写强制模式、最短阅读、协作者与指定人员。",
)
async def prepare_announcement_form_fill(
    deps: AiRunDeps,
    user_input: str,
    current_values: Mapping[str, Any],
) -> FormFillContextBundle:
    now = deps.now()
    async with (
        deps.platform_session_factory() as p_sess,
        open_tenant_session(
            deps.tenant_id,
            platform_session=p_sess,
            engine_pool=deps.engine_pool,
            now=now,
        ) as t_sess,
    ):
        dept_opts = await announcements_service.list_announcement_target_options(
            deps.tenant_context,
            t_sess,
            p_sess,
            target_type=AnnouncementTargetOptionType.DEPARTMENT,
            limit=100,
        )
        role_opts = await announcements_service.list_announcement_target_options(
            deps.tenant_context,
            t_sess,
            p_sess,
            target_type=AnnouncementTargetOptionType.ROLE,
            limit=100,
        )
        group_opts = await announcements_service.list_announcement_target_options(
            deps.tenant_context,
            t_sess,
            p_sess,
            target_type=AnnouncementTargetOptionType.GROUP,
            limit=100,
        )

    dept_by_name = {item.name: str(item.id) for item in dept_opts.items}
    dept_by_id = {str(item.id): str(item.id) for item in dept_opts.items}
    role_by_name = {item.name: str(item.id) for item in role_opts.items}
    role_by_id = {str(item.id): str(item.id) for item in role_opts.items}
    group_by_name = {item.name: str(item.id) for item in group_opts.items}
    group_by_id = {str(item.id): str(item.id) for item in group_opts.items}

    form_schema = [
        {"field": "title", "label": "公告标题", "type": "string", "description": "最多 120 字"},
        {"field": "summary", "label": "公告摘要", "type": "string", "description": "最多 300 字"},
        {
            "field": "level",
            "label": "提醒级别",
            "type": "enum",
            "enum_values": ["normal", "important", "urgent"],
            "description": "urgent 仅为建议值，发布仍按权限校验",
        },
        {"field": "targets", "label": "发送目标", "type": "object", "description": "仅支持全租户、部门、角色、用户组"},
        {"field": "scheduled_at", "label": "定时发布时间", "type": "datetime", "description": "可选 ISO-8601"},
        {"field": "expires_at", "label": "到期时间", "type": "datetime", "description": "可选 ISO-8601"},
        {"field": "pinned", "label": "是否置顶", "type": "boolean", "description": "布尔值"},
    ]
    safe_current = {
        k: v
        for k, v in current_values.items()
        if k in {"title", "summary", "level", "targets", "scheduled_at", "expires_at", "pinned"}
    }
    egress_payload: dict[str, Any] = {
        "form_key": "announcements.edit",
        "form_schema": form_schema,
        "rules": (
            "严禁填写 enforced、min_read_seconds、collaborators 与指定人员目标（employees）；"
            "遇到此类需求请写入 unresolved。"
        ),
        "user_input": user_input,
        "current_values": safe_current,
        "available_options": {
            "departments": [{"id": str(i.id), "name": i.name} for i in dept_opts.items],
            "roles": [{"id": str(i.id), "name": i.name, "subtitle": i.subtitle} for i in role_opts.items],
            "groups": [{"id": str(i.id), "name": i.name, "subtitle": i.subtitle} for i in group_opts.items],
        },
    }

    def _validate(raw_output: BaseModel) -> tuple[dict[str, Any], list[str]]:
        assert isinstance(raw_output, AnnouncementFormFillProposal)
        unresolved = [item.strip() for item in raw_output.unresolved if isinstance(item, str) and item.strip()]

        # 若用户输入显式要求禁止字段，确保在 unresolved 中明确提示用户手动设置
        for kw, hint in _FORBIDDEN_FILL_KEYWORDS:
            if kw in user_input and not any(kw in u for u in unresolved):
                unresolved.append(hint)

        values: dict[str, Any] = {}
        if raw_output.title is not None and raw_output.title.strip():
            values["title"] = raw_output.title.strip()[:120]
        if raw_output.summary is not None and raw_output.summary.strip():
            values["summary"] = raw_output.summary.strip()[:300]
        if raw_output.level is not None:
            values["level"] = raw_output.level.value
        if raw_output.scheduled_at is not None:
            values["scheduled_at"] = raw_output.scheduled_at.isoformat()
        if raw_output.expires_at is not None:
            values["expires_at"] = raw_output.expires_at.isoformat()
        if raw_output.pinned is not None:
            values["pinned"] = bool(raw_output.pinned)

        # 解析目标（只允许 all / departments / roles / groups；绝不输出 employees）
        has_target_input = (
            raw_output.all_members is not None
            or bool(raw_output.department_names)
            or bool(raw_output.role_names)
            or bool(raw_output.group_names)
        )
        if has_target_input:
            resolved_depts: list[dict[str, Any]] = []
            seen_dept_ids: set[str] = set()
            for raw_dep in raw_output.department_names:
                key = raw_dep.strip()
                dep_id = dept_by_id.get(key) or dept_by_name.get(key)
                if dep_id is None:
                    unresolved.append(f"未找到可见目标部门「{key}」")
                elif dep_id not in seen_dept_ids:
                    seen_dept_ids.add(dep_id)
                    resolved_depts.append({"department_id": dep_id, "include_descendants": True})

            resolved_roles: list[str] = []
            seen_role_ids: set[str] = set()
            for raw_role in raw_output.role_names:
                key = raw_role.strip()
                rid = role_by_id.get(key) or role_by_name.get(key)
                if rid is None:
                    unresolved.append(f"未找到目标角色「{key}」")
                elif rid not in seen_role_ids:
                    seen_role_ids.add(rid)
                    resolved_roles.append(rid)

            resolved_groups: list[str] = []
            seen_group_ids: set[str] = set()
            for raw_grp in raw_output.group_names:
                key = raw_grp.strip()
                gid = group_by_id.get(key) or group_by_name.get(key)
                if gid is None:
                    unresolved.append(f"未找到目标用户组「{key}」")
                elif gid not in seen_group_ids:
                    seen_group_ids.add(gid)
                    resolved_groups.append(gid)

            values["targets"] = {
                "all": bool(raw_output.all_members) if raw_output.all_members is not None else False,
                "departments": resolved_depts,
                "roles": resolved_roles,
                "groups": resolved_groups,
                "employees": [],
            }

        # 终极安全保障：强行剔除任何禁止由 AI 填写的字段
        for forbidden_key in ("enforced", "min_read_seconds", "collaborators"):
            values.pop(forbidden_key, None)

        return values, unresolved

    return FormFillContextBundle(
        egress_payload=egress_payload,
        output_model=AnnouncementFormFillProposal,
        validate_proposal=_validate,
    )


# ---------------------------------------------------------------------------
# 写作辅助规格：announcements.edit（场景 announcement_draft）
# ---------------------------------------------------------------------------


class AnnouncementWritingProposal(BaseModel):
    """模型产出的公告写作辅助建议（正文须再经 markdown_to_tiptap 与公告富文本 TiptapDoc 校验）。"""

    content_markdown: str = Field(
        min_length=1,
        max_length=50_000,
        description="生成的公告 Markdown 正文（禁止图片语法）",
    )
    title_suggestion: str | None = Field(default=None, max_length=120, description="可选标题建议")
    summary_suggestion: str | None = Field(default=None, max_length=300, description="可选摘要建议")


@ai_writing_assist(
    "announcements.edit",
    permission=ANNOUNCEMENT_DRAFT_EDIT,
    title="公告写作辅助",
    description="支持起草、润色、改写、总结公告正文，返回通过白名单校验的 TiptapDoc，不自动保存。",
)
async def prepare_announcement_writing_assist(
    deps: AiRunDeps,
    mode: str,
    instruction: str,
    current: Mapping[str, Any],
) -> WritingAssistContextBundle:
    _ = deps
    raw_content = current.get("content")
    content_markdown = ""
    if raw_content is not None:
        # 先过公告富文本 TiptapDoc 校验再转 Markdown，确保前端提交内容合法
        validate_tiptap_doc(raw_content)
        content_markdown = scrub_pii_text(tiptap_to_markdown(raw_content))

    raw_targets = current.get("targets")
    target_names = (
        [scrub_pii_text(str(item).strip()) for item in raw_targets if str(item).strip()][:50]
        if isinstance(raw_targets, list)
        else []
    )

    egress_payload: dict[str, Any] = {
        "mode": mode,
        "instruction": scrub_pii_text(instruction),
        "title": scrub_pii_text(str(current.get("title") or "")),
        "summary": scrub_pii_text(str(current.get("summary") or "")) if current.get("summary") else None,
        "level": str(current.get("level") or "normal"),
        "target_names": target_names,
        "content_markdown": content_markdown,
    }

    def _finalize(raw_output: BaseModel) -> tuple[dict[str, Any], str, str | None, str | None]:
        assert isinstance(raw_output, AnnouncementWritingProposal)
        clean_md = raw_output.content_markdown.strip()
        tiptap_doc = markdown_to_tiptap(clean_md)
        title_sugg = raw_output.title_suggestion.strip()[:120] if raw_output.title_suggestion else None
        summary_sugg = raw_output.summary_suggestion.strip()[:300] if raw_output.summary_suggestion else None
        return tiptap_doc, clean_md, title_sugg or None, summary_sugg or None

    return WritingAssistContextBundle(
        egress_payload=egress_payload,
        output_model=AnnouncementWritingProposal,
        finalize_output=_finalize,
    )
