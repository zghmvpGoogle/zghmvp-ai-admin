"""Tiptap JSON 富文本严格白名单 Pydantic 判别联合模型与服务端净化器（#114 / #116）。

安全不变量：
- 仅允许 13 种节点与 6 种标记，未知节点 / 标记 / 属性一律 Fail-Fast 拒绝（绝不静默剥离）；
- link 标记仅允许 https / http / mailto 协议，禁止空白、控制字符、相对链接及 javascript:/data: 等协议，
  并由服务端统一改写 target="_blank"、rel="noopener noreferrer nofollow"、class=null；
- 深度 <= 20、节点 <= 20000、文本总长 <= 100000、序列化 UTF-8 <= 512 KB；
- 保存与读取均经过同一 validate_tiptap_doc 入口。
"""

import json
import re
from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.core.errors import AppError, ErrorCode

MAX_TIPTAP_DEPTH: Final[int] = 20
MAX_TIPTAP_NODES: Final[int] = 20_000
MAX_TIPTAP_TEXT_LEN: Final[int] = 100_000
MAX_TIPTAP_BYTES: Final[int] = 512 * 1024

_ALLOWED_LINK_SCHEMES: Final[frozenset[str]] = frozenset({"https", "http", "mailto"})
_CODE_LANG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9+#-]{1,20}$")
_WHITESPACE_OR_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\s\x00-\x1f\x7f]")

_FORCED_LINK_TARGET: Final[str] = "_blank"
_FORCED_LINK_REL: Final[str] = "noopener noreferrer nofollow"


class _LinkProtocolError(ValueError):
    """内部标记异常：供外层统一映射为字段级码 rich_text_link_protocol。"""


# ---------------------------------------------------------------------------
# 6 种允许标记（Mark）
# ---------------------------------------------------------------------------


class BoldMark(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["bold"] = "bold"


class ItalicMark(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["italic"] = "italic"


class UnderlineMark(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["underline"] = "underline"


class StrikeMark(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["strike"] = "strike"


class CodeMark(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["code"] = "code"


class LinkMarkAttrs(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    href: str = Field(min_length=1, max_length=2048, description="链接地址（仅允许 https / http / mailto）")
    target: str | None = Field(default=_FORCED_LINK_TARGET, description="服务端统一改写为 _blank")
    rel: str | None = Field(default=_FORCED_LINK_REL, description="服务端统一改写为 noopener noreferrer nofollow")
    class_: str | None = Field(default=None, alias="class", description="服务端统一置空")

    @field_validator("href", mode="before")
    @classmethod
    def _validate_href(cls, value: object) -> str:
        if not isinstance(value, str):
            raise _LinkProtocolError("链接地址必须为字符串")
        cleaned = value.strip()
        if not cleaned:
            raise _LinkProtocolError("链接地址不能为空")
        if _WHITESPACE_OR_CTRL_RE.search(cleaned):
            raise _LinkProtocolError("链接地址不得包含空白或控制字符")
        if ":" not in cleaned:
            raise _LinkProtocolError("链接地址必须包含允许的协议（https / http / mailto），不支持相对链接")
        parsed = urlsplit(cleaned)
        scheme = (parsed.scheme or "").lower()
        if scheme not in _ALLOWED_LINK_SCHEMES:
            raise _LinkProtocolError(f"不允许的链接协议：{scheme or '未知'}，仅支持 https、http 与 mailto")
        if scheme in {"http", "https"} and not parsed.netloc:
            raise _LinkProtocolError("http/https 链接必须包含有效主机地址")
        if scheme == "mailto" and not parsed.path:
            raise _LinkProtocolError("mailto 链接必须包含有效邮箱地址")
        return cleaned

    @field_validator("target", mode="after")
    @classmethod
    def _force_target(cls, _value: str | None) -> str:
        return _FORCED_LINK_TARGET

    @field_validator("rel", mode="after")
    @classmethod
    def _force_rel(cls, _value: str | None) -> str:
        return _FORCED_LINK_REL

    @field_validator("class_", mode="after")
    @classmethod
    def _force_class_null(cls, _value: str | None) -> None:
        return None


class LinkMark(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["link"] = "link"
    attrs: LinkMarkAttrs


TiptapMark = Annotated[
    BoldMark | ItalicMark | UnderlineMark | StrikeMark | CodeMark | LinkMark,
    Field(discriminator="type"),
]


# ---------------------------------------------------------------------------
# 13 种允许节点（Node）
# ---------------------------------------------------------------------------


class TextNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["text"] = "text"
    text: str = Field(min_length=1, description="文本内容（非空）")
    marks: list[TiptapMark] | None = None


class HardBreakNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["hardBreak"] = "hardBreak"


class ImageAttrs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fileId: UUID = Field(description="本系统文件编号")
    alt: str | None = Field(default=None, max_length=200, description="图片替代文本")


class ImageNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["image"] = "image"
    attrs: ImageAttrs


class FileAttachmentAttrs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fileId: UUID = Field(description="本系统文件编号")
    name: str = Field(min_length=1, max_length=255, description="附件展示名称")


class FileAttachmentNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["fileAttachment"] = "fileAttachment"
    attrs: FileAttachmentAttrs


InlineNode = Annotated[
    TextNode | HardBreakNode | ImageNode | FileAttachmentNode,
    Field(discriminator="type"),
]


class ParagraphNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["paragraph"] = "paragraph"
    content: list[InlineNode] | None = None


class HeadingAttrs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: Literal[1, 2, 3] = Field(description="标题级别（仅允许 1–3）")


class HeadingNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["heading"] = "heading"
    attrs: HeadingAttrs
    content: list[InlineNode] | None = None


class HorizontalRuleNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["horizontalRule"] = "horizontalRule"


class CodeBlockAttrs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: str | None = Field(default=None, description="代码块语言标识")

    @field_validator("language", mode="before")
    @classmethod
    def _validate_language(cls, value: object) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValueError("代码块语言标识必须为字符串")
        cleaned = value.strip().lower()
        if not cleaned:
            return None
        if _CODE_LANG_RE.fullmatch(cleaned) is None:
            raise ValueError("代码块语言标识仅允许 1–20 位小写字母、数字及 + # -")
        return cleaned


class CodeBlockNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["codeBlock"] = "codeBlock"
    attrs: CodeBlockAttrs | None = None
    content: list[TextNode] | None = None


class ListItemNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["listItem"] = "listItem"
    content: list[BlockNode] = Field(min_length=1)


class BulletListNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["bulletList"] = "bulletList"
    content: list[ListItemNode] = Field(min_length=1)


class OrderedListAttrs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start: int = Field(default=1, ge=1, le=10000, description="有序列表起始编号（1–10000）")


class OrderedListNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["orderedList"] = "orderedList"
    attrs: OrderedListAttrs | None = None
    content: list[ListItemNode] = Field(min_length=1)


class BlockquoteNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["blockquote"] = "blockquote"
    content: list[BlockNode] = Field(min_length=1)


BlockNode = Annotated[
    ParagraphNode
    | HeadingNode
    | BulletListNode
    | OrderedListNode
    | BlockquoteNode
    | CodeBlockNode
    | HorizontalRuleNode
    | ImageNode
    | FileAttachmentNode,
    Field(discriminator="type"),
]


class TiptapDoc(BaseModel):
    """Tiptap 富文本文档根节点（严格白名单）。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["doc"] = "doc"
    content: list[BlockNode] = Field(default_factory=list)


ListItemNode.model_rebuild()
BlockquoteNode.model_rebuild()
TiptapDoc.model_rebuild()


def default_empty_tiptap_doc() -> dict[str, Any]:
    """新建公告草稿的默认空 Tiptap 文档。"""
    return {"type": "doc", "content": [{"type": "paragraph"}]}


def _format_json_path(loc: tuple[object, ...]) -> str:
    parts: list[str] = ["$"]
    for segment in loc:
        if isinstance(segment, int):
            parts.append(f"[{segment}]")
        else:
            seg_str = str(segment)
            # 跳过 Pydantic 判别联合内部类型名段（如 "paragraph" / "link"）以保持真实 JSON 路径可读
            if seg_str in {
                "doc",
                "paragraph",
                "heading",
                "text",
                "bulletList",
                "orderedList",
                "listItem",
                "blockquote",
                "codeBlock",
                "horizontalRule",
                "hardBreak",
                "image",
                "fileAttachment",
                "bold",
                "italic",
                "underline",
                "strike",
                "code",
                "link",
            }:
                continue
            parts.append(f".{seg_str}")
    return "".join(parts)


def _raise_rich_text_error(code: str, message: str, *, path: str) -> None:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={
            "path": path,
            "fields": [
                {
                    "loc": ["body", "content"],
                    "code": code,
                    "message": message,
                }
            ],
        },
    )


def _check_raw_structure_limits(raw: object) -> None:
    """在 Pydantic 递归解析前先检查字节体积、深度、节点数与文本总长，防栈溢出与超大载荷 DoS。"""
    if not isinstance(raw, Mapping):
        _raise_rich_text_error("rich_text_invalid", "公告正文必须为合法的 Tiptap JSON 对象", path="$")
    try:
        serialized = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except TypeError, ValueError:
        _raise_rich_text_error("rich_text_invalid", "公告正文无法序列化为合法 JSON", path="$")
    if len(serialized) > MAX_TIPTAP_BYTES:
        _raise_rich_text_error(
            "rich_text_too_large",
            f"公告正文体积超过上限（最大 {MAX_TIPTAP_BYTES // 1024} KB）",
            path="$",
        )

    # 显式栈遍历核对深度、节点总数与文本总长
    node_count = 0
    text_len = 0
    stack: list[tuple[object, int, str]] = [(raw, 1, "$")]
    while stack:
        current, depth, path = stack.pop()
        if depth > MAX_TIPTAP_DEPTH:
            _raise_rich_text_error(
                "rich_text_too_large",
                f"公告正文嵌套深度超过上限（最大 {MAX_TIPTAP_DEPTH} 层）",
                path=path,
            )
        if not isinstance(current, Mapping):
            continue
        node_count += 1
        if node_count > MAX_TIPTAP_NODES:
            _raise_rich_text_error(
                "rich_text_too_large",
                f"公告正文节点总数超过上限（最大 {MAX_TIPTAP_NODES} 个）",
                path=path,
            )
        raw_text = current.get("text")
        if isinstance(raw_text, str):
            text_len += len(raw_text)
            if text_len > MAX_TIPTAP_TEXT_LEN:
                _raise_rich_text_error(
                    "rich_text_too_large",
                    f"公告正文文本总长度超过上限（最大 {MAX_TIPTAP_TEXT_LEN} 字）",
                    path=f"{path}.text",
                )
        children = current.get("content")
        if isinstance(children, list):
            stack.extend(
                (children[idx], depth + 1, f"{path}.content[{idx}]") for idx in range(len(children) - 1, -1, -1)
            )


def validate_tiptap_doc(raw: object) -> TiptapDoc:
    """严格白名单校验并规范化 Tiptap JSON 文档（保存与读取共用唯一入口）。"""
    if isinstance(raw, TiptapDoc):
        raw_dict: object = raw.model_dump(mode="json", by_alias=True, exclude_none=True)
    else:
        raw_dict = raw

    _check_raw_structure_limits(raw_dict)
    try:
        doc = TiptapDoc.model_validate(raw_dict)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = tuple(first.get("loc", ()))
        path = _format_json_path(loc)
        ctx_err = first.get("ctx", {}).get("error") if isinstance(first.get("ctx"), dict) else None
        is_link_proto = isinstance(ctx_err, _LinkProtocolError) or (
            "href" in loc and first.get("type") in {"value_error", "string_type", "string_too_short"}
        )
        code = "rich_text_link_protocol" if is_link_proto else "rich_text_invalid"
        msg = str(ctx_err) if isinstance(ctx_err, _LinkProtocolError) else "公告正文包含不允许的富文本结构或属性"
        _raise_rich_text_error(code, msg, path=path)
    return doc


def serialize_tiptap_doc(doc: TiptapDoc) -> dict[str, Any]:
    """将已净化的 TiptapDoc 序列化为 JSONB 存储字典（保留 link.attrs 的 target/rel/class=null）。"""

    def _dump_node(node: BaseModel) -> dict[str, Any]:
        if isinstance(node, TextNode):
            out: dict[str, Any] = {"type": "text", "text": node.text}
            if node.marks:
                dumped_marks: list[dict[str, Any]] = []
                for mark in node.marks:
                    if isinstance(mark, LinkMark):
                        dumped_marks.append(
                            {
                                "type": "link",
                                "attrs": {
                                    "href": mark.attrs.href,
                                    "target": _FORCED_LINK_TARGET,
                                    "rel": _FORCED_LINK_REL,
                                    "class": None,
                                },
                            }
                        )
                    else:
                        dumped_marks.append({"type": mark.type})
                out["marks"] = dumped_marks
            return out
        if isinstance(node, ImageNode):
            attrs: dict[str, Any] = {"fileId": str(node.attrs.fileId)}
            if node.attrs.alt is not None:
                attrs["alt"] = node.attrs.alt
            return {"type": "image", "attrs": attrs}
        if isinstance(node, FileAttachmentNode):
            return {
                "type": "fileAttachment",
                "attrs": {"fileId": str(node.attrs.fileId), "name": node.attrs.name},
            }
        if isinstance(node, (HardBreakNode, HorizontalRuleNode)):
            return {"type": node.type}
        if isinstance(node, HeadingNode):
            res: dict[str, Any] = {"type": "heading", "attrs": {"level": node.attrs.level}}
            if node.content is not None:
                res["content"] = [_dump_node(child) for child in node.content]
            return res
        if isinstance(node, CodeBlockNode):
            res = {"type": "codeBlock"}
            if node.attrs is not None and node.attrs.language is not None:
                res["attrs"] = {"language": node.attrs.language}
            if node.content is not None:
                res["content"] = [_dump_node(child) for child in node.content]
            return res
        if isinstance(node, OrderedListNode):
            res = {"type": "orderedList"}
            if node.attrs is not None:
                res["attrs"] = {"start": node.attrs.start}
            res["content"] = [_dump_node(child) for child in node.content]
            return res
        if isinstance(node, (ParagraphNode, BulletListNode, ListItemNode, BlockquoteNode, TiptapDoc)):
            res = {"type": node.type}
            if node.content is not None:
                res["content"] = [_dump_node(child) for child in node.content]
            return res
        return node.model_dump(mode="json", by_alias=True, exclude_none=True)

    return _dump_node(doc)


def extract_tiptap_file_refs(doc: TiptapDoc) -> tuple[list[tuple[UUID, str]], list[tuple[UUID, str]]]:
    """提取文档中全部 image 与 fileAttachment 引用的 (file_id, json_path) 列表。"""
    images: list[tuple[UUID, str]] = []
    attachments: list[tuple[UUID, str]] = []

    stack: list[tuple[BaseModel, str]] = [(doc, "$")]
    while stack:
        current, path = stack.pop()
        if isinstance(current, ImageNode):
            images.append((current.attrs.fileId, f"{path}.attrs.fileId"))
            continue
        if isinstance(current, FileAttachmentNode):
            attachments.append((current.attrs.fileId, f"{path}.attrs.fileId"))
            continue
        children = getattr(current, "content", None)
        if isinstance(children, list):
            stack.extend((children[idx], f"{path}.content[{idx}]") for idx in range(len(children) - 1, -1, -1))

    return images, attachments


def rewrite_tiptap_file_ids(raw_doc: Mapping[str, Any], id_map: Mapping[UUID, UUID]) -> dict[str, Any]:
    """复制公告时按旧->新文件编号映射重写 Tiptap JSON 中的 image / fileAttachment.attrs.fileId。"""
    str_map = {str(old): str(new) for old, new in id_map.items()}

    def _walk(obj: object) -> object:
        if isinstance(obj, dict):
            node_type = obj.get("type")
            copied = {k: _walk(v) for k, v in obj.items()}
            attrs_val = copied.get("attrs")
            if node_type in {"image", "fileAttachment"} and isinstance(attrs_val, dict):
                old_fid = attrs_val.get("fileId")
                if isinstance(old_fid, str) and old_fid in str_map:
                    attrs_val["fileId"] = str_map[old_fid]
            return copied
        if isinstance(obj, list):
            return [_walk(item) for item in obj]
        return obj

    walked = _walk(raw_doc)
    assert isinstance(walked, dict)
    return walked


__all__ = [
    "MAX_TIPTAP_BYTES",
    "MAX_TIPTAP_DEPTH",
    "MAX_TIPTAP_NODES",
    "MAX_TIPTAP_TEXT_LEN",
    "BlockNode",
    "BlockquoteNode",
    "BoldMark",
    "BulletListNode",
    "CodeBlockAttrs",
    "CodeBlockNode",
    "CodeMark",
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
    "OrderedListAttrs",
    "OrderedListNode",
    "ParagraphNode",
    "StrikeMark",
    "TextNode",
    "TiptapDoc",
    "TiptapMark",
    "UnderlineMark",
    "default_empty_tiptap_doc",
    "extract_tiptap_file_refs",
    "rewrite_tiptap_file_ids",
    "serialize_tiptap_doc",
    "validate_tiptap_doc",
]
