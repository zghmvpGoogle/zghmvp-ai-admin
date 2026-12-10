"""通知与公告单元测试：通知模板/渠道/链接校验、TiptapDoc 富文本白名单全矩阵、目标模型与配置声明（A2 / B1 / B3）。"""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config_registry import (
    ANNOUNCEMENT_EXPORT_MAX_ROWS_KEY,
    ANNOUNCEMENT_MAX_MIN_READ_SECONDS_KEY,
    ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES_KEY,
    RETENTION_ANNOUNCEMENT_ACK_DAYS_KEY,
    StricterDirection,
    get_config_declaration,
)
from app.core.errors import AppError, ErrorCode
from app.modules.announcements.schemas import (
    MAX_TIPTAP_BYTES,
    MAX_TIPTAP_DEPTH,
    MAX_TIPTAP_NODES,
    MAX_TIPTAP_TEXT_LEN,
    AnnouncementTargets,
    PlatformAnnouncementTargets,
    extract_tiptap_file_refs,
    rewrite_tiptap_file_ids,
    serialize_tiptap_doc,
    validate_tiptap_doc,
)
from app.notifications.channels import CHANNEL_REGISTRY, RESERVED_CHANNEL_CODES, ChannelCode
from app.notifications.links import LinkTarget, NotificationLink
from app.notifications.templates import TemplateCode, render_template


def test_notification_templates_channels_and_links() -> None:
    """A2 单元：模板变量缺失/多余即抛、仅注册 in_app 渠道、链接目标参数强校验。"""
    # 合法模板渲染
    decl, title, body = render_template(TemplateCode.TASK_SUCCEEDED, {"task_title": "导出员工名单"})
    assert decl.level.value == "normal"
    assert "导出员工名单" in title
    assert "导出员工名单" in body

    decl_f, title_f, body_f = render_template(
        TemplateCode.TASK_FAILED,
        {"task_title": "导出员工名单", "error_message": "行数超过上限"},
    )
    assert decl_f.level.value == "normal"
    assert "失败" in title_f
    assert "行数超过上限" in body_f

    # 缺失变量 -> Fail-Fast
    with pytest.raises(ValidationError):
        render_template(TemplateCode.TASK_FAILED, {"task_title": "导出员工名单"})

    # 多余变量 -> Fail-Fast
    with pytest.raises(ValidationError):
        render_template(TemplateCode.TASK_SUCCEEDED, {"task_title": "导出", "extra_field": "bad"})

    # 高危审批通知模板：approval.pending（important）与 approval.decided（normal），均绑定 approvals.detail
    decl_ap, title_ap, body_ap = render_template(
        TemplateCode.APPROVAL_PENDING,
        {
            "action_label": "封禁平台账号",
            "target_summary": "账号 demo_user（测试账号）",
            "initiator_name": "平台管理员",
        },
    )
    assert decl_ap.level.value == "important"
    assert decl_ap.link_target is LinkTarget.APPROVALS_DETAIL
    assert "封禁平台账号" in title_ap
    assert "平台管理员" in body_ap
    assert "demo_user" in body_ap

    decl_ad, title_ad, body_ad = render_template(
        TemplateCode.APPROVAL_DECIDED,
        {
            "action_label": "授予租户管理员",
            "target_summary": "员工 张明",
            "outcome_label": "批准并执行成功",
        },
    )
    assert decl_ad.level.value == "normal"
    assert decl_ad.link_target is LinkTarget.APPROVALS_DETAIL
    assert "批准并执行成功" in title_ad
    assert "张明" in body_ad

    with pytest.raises(ValidationError):
        render_template(TemplateCode.APPROVAL_PENDING, {"action_label": "封禁平台账号"})
    with pytest.raises(ValidationError):
        render_template(
            TemplateCode.APPROVAL_DECIDED,
            {"action_label": "封禁平台账号", "target_summary": "x", "outcome_label": "拒绝", "extra": 1},
        )

    # 渠道注册表仅含 in_app，其余均为保留码
    assert set(CHANNEL_REGISTRY.keys()) == {ChannelCode.IN_APP}
    assert frozenset({"dingtalk", "email", "sms"}) == RESERVED_CHANNEL_CODES

    # 链接目标参数校验
    valid_link = NotificationLink(target=LinkTarget.TASKS_DETAIL, params={"task_id": str(uuid4())})
    assert valid_link.target is LinkTarget.TASKS_DETAIL

    with pytest.raises(ValueError, match="参数"):
        NotificationLink(target=LinkTarget.TASKS_DETAIL, params={})

    with pytest.raises(ValueError, match="参数"):
        NotificationLink(target=LinkTarget.APPROVALS_DETAIL, params={"task_id": str(uuid4())})


def test_announcement_config_declarations_present_and_bounded() -> None:
    """B6 单元：4 项公告/留存配置均已登记，且 retention.announcement_ack_days 租户只允许调大。"""
    decl_read = get_config_declaration(ANNOUNCEMENT_MAX_MIN_READ_SECONDS_KEY)
    assert decl_read.default == 60
    assert decl_read.allow_tenant_override is True

    decl_ack = get_config_declaration(RETENTION_ANNOUNCEMENT_ACK_DAYS_KEY)
    assert decl_ack.default == 730
    assert decl_ack.allow_tenant_override is True
    assert decl_ack.stricter_direction is StricterDirection.HIGHER

    decl_exp = get_config_declaration(ANNOUNCEMENT_EXPORT_MAX_ROWS_KEY)
    assert decl_exp.default == 10000

    decl_rem = get_config_declaration(ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES_KEY)
    assert decl_rem.default == 10


def test_tiptap_doc_valid_all_13_nodes_and_6_marks_and_link_rewrite() -> None:
    """B1 正例：覆盖全部 13 种节点、6 种标记，并验证 link 的 target/rel/class 被服务端强制改写。"""
    img_id = uuid4()
    att_id = uuid4()
    raw = {
        "type": "doc",
        "content": [
            {
                "type": "heading",
                "attrs": {"level": 2},
                "content": [{"type": "text", "text": "季度安全公告"}],
            },
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "粗体", "marks": [{"type": "bold"}]},
                    {"type": "text", "text": "斜体", "marks": [{"type": "italic"}]},
                    {"type": "text", "text": "下划线", "marks": [{"type": "underline"}]},
                    {"type": "text", "text": "删除线", "marks": [{"type": "strike"}]},
                    {"type": "text", "text": "code", "marks": [{"type": "code"}]},
                    {"type": "hardBreak"},
                    {
                        "type": "text",
                        "text": "帮助文档",
                        "marks": [
                            {
                                "type": "link",
                                "attrs": {
                                    "href": "https://example.com/docs",
                                    "target": "_self",
                                    "rel": "opener",
                                    "class": "evil",
                                },
                            }
                        ],
                    },
                    {
                        "type": "text",
                        "text": "联系邮箱",
                        "marks": [{"type": "link", "attrs": {"href": "mailto:sec@example.com"}}],
                    },
                ],
            },
            {
                "type": "bulletList",
                "content": [
                    {
                        "type": "listItem",
                        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "项1"}]}],
                    }
                ],
            },
            {
                "type": "orderedList",
                "attrs": {"start": 2},
                "content": [
                    {
                        "type": "listItem",
                        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "项2"}]}],
                    }
                ],
            },
            {
                "type": "blockquote",
                "content": [{"type": "paragraph", "content": [{"type": "text", "text": "引用"}]}],
            },
            {
                "type": "codeBlock",
                "attrs": {"language": "python"},
                "content": [{"type": "text", "text": "print(1)"}],
            },
            {"type": "horizontalRule"},
            {"type": "image", "attrs": {"fileId": str(img_id), "alt": "示意图"}},
            {"type": "fileAttachment", "attrs": {"fileId": str(att_id), "name": "手册.pdf"}},
        ],
    }

    doc = validate_tiptap_doc(raw)
    serialized = serialize_tiptap_doc(doc)

    # 验证 link 属性被服务端改写
    link_text_node = serialized["content"][1]["content"][6]
    link_attrs = link_text_node["marks"][0]["attrs"]
    assert link_attrs == {
        "href": "https://example.com/docs",
        "target": "_blank",
        "rel": "noopener noreferrer nofollow",
        "class": None,
    }

    # 验证文件引用提取与复制重写
    images, attachments = extract_tiptap_file_refs(doc)
    assert len(images) == 1
    assert images[0][0] == img_id
    assert len(attachments) == 1
    assert attachments[0][0] == att_id

    new_img_id = uuid4()
    new_att_id = uuid4()
    rewritten = rewrite_tiptap_file_ids(serialized, {img_id: new_img_id, att_id: new_att_id})
    rewritten_doc = validate_tiptap_doc(rewritten)
    new_imgs, new_atts = extract_tiptap_file_refs(rewritten_doc)
    assert new_imgs[0][0] == new_img_id
    assert new_atts[0][0] == new_att_id


def _first_field_code(err: AppError) -> str:
    assert isinstance(err.detail, dict)
    fields = err.detail["fields"]
    assert isinstance(fields, list)
    assert fields
    first = fields[0]
    assert isinstance(first, dict)
    code = first["code"]
    assert isinstance(code, str)
    return code


@pytest.mark.parametrize(
    "bad_href",
    [
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "file:///etc/passwd",
        "/relative/path",
        "https://example.com/has space",
        "https://example.com/\x00bad",
        "https://example.com/\nbad",
        "https://",
        "mailto:",
    ],
)
def test_tiptap_doc_rejects_bad_link_protocols_with_path(bad_href: str) -> None:
    """B1 反例：危险协议、相对链接、含空白/控制字符链接一律拒绝并带 detail.path。"""
    raw = {
        "type": "doc",
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {
                        "type": "text",
                        "text": "点我",
                        "marks": [{"type": "link", "attrs": {"href": bad_href}}],
                    }
                ],
            }
        ],
    }
    with pytest.raises(AppError) as exc_info:
        validate_tiptap_doc(raw)
    err = exc_info.value
    assert err.code is ErrorCode.VALIDATION_FAILED
    assert isinstance(err.detail, dict)
    assert "path" in err.detail
    assert _first_field_code(err) == "rich_text_link_protocol"


@pytest.mark.parametrize(
    ("raw_doc", "expected_code"),
    [
        # 未知节点类型
        ({"type": "doc", "content": [{"type": "table"}]}, "rich_text_invalid"),
        # 未知标记类型
        (
            {
                "type": "doc",
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "x", "marks": [{"type": "textStyle"}]}]}
                ],
            },
            "rich_text_invalid",
        ),
        # heading.level = 4 超出白名单 1..3
        (
            {"type": "doc", "content": [{"type": "heading", "attrs": {"level": 4}}]},
            "rich_text_invalid",
        ),
        # 未知属性（image 传 src）
        (
            {
                "type": "doc",
                "content": [{"type": "image", "attrs": {"fileId": str(uuid4()), "src": "https://a.com/1.png"}}],
            },
            "rich_text_invalid",
        ),
        # paragraph 传未知属性
        (
            {"type": "doc", "content": [{"type": "paragraph", "attrs": {"textAlign": "center"}}]},
            "rich_text_invalid",
        ),
        # codeBlock language 非法字符
        (
            {"type": "doc", "content": [{"type": "codeBlock", "attrs": {"language": "py<script>"}}]},
            "rich_text_invalid",
        ),
    ],
)
def test_tiptap_doc_rejects_unknown_nodes_marks_attrs_with_path(
    raw_doc: dict[str, object],
    expected_code: str,
) -> None:
    """B1 反例：未知节点/标记/属性/非法 heading level 一律拒绝且带 detail.path。"""
    with pytest.raises(AppError) as exc_info:
        validate_tiptap_doc(raw_doc)
    err = exc_info.value
    assert err.code is ErrorCode.VALIDATION_FAILED
    assert isinstance(err.detail, dict)
    assert "path" in err.detail
    assert _first_field_code(err) == expected_code


def test_tiptap_doc_rejects_excess_depth_nodes_text_and_bytes() -> None:
    """B1 反例：超深度、超节点数、超文本总长、超字节体积均被拒绝且带 detail.path。"""
    # 1. 超深度
    nested: dict[str, object] = {"type": "paragraph"}
    for _ in range(MAX_TIPTAP_DEPTH + 2):
        nested = {"type": "blockquote", "content": [nested]}
    with pytest.raises(AppError) as exc_depth:
        validate_tiptap_doc({"type": "doc", "content": [nested]})
    assert isinstance(exc_depth.value.detail, dict)
    assert _first_field_code(exc_depth.value) == "rich_text_too_large"
    assert "path" in exc_depth.value.detail

    # 2. 超节点数
    many_nodes = {"type": "doc", "content": [{"type": "paragraph"} for _ in range(MAX_TIPTAP_NODES + 5)]}
    with pytest.raises(AppError) as exc_nodes:
        validate_tiptap_doc(many_nodes)
    assert _first_field_code(exc_nodes.value) == "rich_text_too_large"

    # 3. 超文本总长
    long_text = {
        "type": "doc",
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "中" * (MAX_TIPTAP_TEXT_LEN + 1)}]}],
    }
    with pytest.raises(AppError) as exc_text:
        validate_tiptap_doc(long_text)
    assert _first_field_code(exc_text.value) == "rich_text_too_large"

    # 4. 超序列化字节体积
    huge_payload = {
        "type": "doc",
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "a" * (MAX_TIPTAP_BYTES + 100)}]}],
    }
    with pytest.raises(AppError) as exc_bytes:
        validate_tiptap_doc(huge_payload)
    assert _first_field_code(exc_bytes.value) == "rich_text_too_large"


def test_target_models_forbid_extra_fields() -> None:
    """B3 单元：租户与平台目标模型拒绝未知字段。"""
    t = AnnouncementTargets(all=True)
    assert t.all is True
    with pytest.raises(ValidationError):
        AnnouncementTargets.model_validate({"all": True, "unknown": 1})

    pt = PlatformAnnouncementTargets(all_tenants=True)
    assert pt.all_tenants is True
    with pytest.raises(ValidationError):
        PlatformAnnouncementTargets.model_validate({"all_tenants": True, "extra": []})
