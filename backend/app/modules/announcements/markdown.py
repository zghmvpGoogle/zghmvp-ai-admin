"""Markdown ↔ S5B 白名单 TiptapDoc 确定性双向转换（基于 markdown-it-py，#121 / #124）。

安全不变量：
- Markdown → TiptapDoc 仅映射白名单文本/排版节点与标记（h1–h3，h4–h6 降级为 h3；
  HTML 块与内联 HTML 剥离标签为纯文本；图片语法显式拒绝——AI 不得引用文件）；
- 输出强制经 S5B validate_tiptap_doc + serialize_tiptap_doc 复核，与人工编辑保持完全同一校验口径；
- TiptapDoc → Markdown 为确定性树遍历，覆盖全部 13 种白名单节点与 6 种标记。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from markdown_it import MarkdownIt
from markdown_it.token import Token

from app.core.errors import AppError
from app.modules.announcements.tiptap import (
    default_empty_tiptap_doc,
    serialize_tiptap_doc,
    validate_tiptap_doc,
)

_HTML_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")
_CODE_LANG_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9+#-]{1,20}$")


class MarkdownConversionError(ValueError):
    """Markdown 含禁止结构（如图片语法、非法链接协议或超出富文本限制）时抛出。"""


def _create_md_parser() -> MarkdownIt:
    # 使用 CommonMark 基线并开启删除线（~~strike~~），绝不开启原始 HTML 渲染或未知扩展
    return MarkdownIt("commonmark", {"html": True, "breaks": False}).enable("strikethrough")


def _strip_html_tags(raw: str) -> str:
    return _HTML_TAG_RE.sub("", raw)


def _normalize_code_lang(info: str) -> str | None:
    first_token = info.strip().split()[0].lower() if info.strip() else ""
    if not first_token or _CODE_LANG_RE.fullmatch(first_token) is None:
        return None
    return first_token


def _parse_inline_tokens(children: Sequence[Token] | None) -> list[dict[str, Any]]:
    if not children:
        return []
    nodes: list[dict[str, Any]] = []
    mark_stack: list[dict[str, Any]] = []

    def _append_text(raw_text: str, extra_marks: Sequence[dict[str, Any]] = ()) -> None:
        if not raw_text:
            return
        combined = [*mark_stack, *extra_marks]
        node: dict[str, Any] = {"type": "text", "text": raw_text}
        if combined:
            # 按标记类型去重（保留靠后的定义）
            deduped: list[dict[str, Any]] = []
            seen_types: set[str] = set()
            for m in combined:
                mtype = str(m["type"])
                if mtype not in seen_types:
                    seen_types.add(mtype)
                    deduped.append(dict(m))
            node["marks"] = deduped
        nodes.append(node)

    for tok in children:
        ttype = tok.type
        if ttype == "image":
            raise MarkdownConversionError("AI 正文不支持图片语法（![]()），请由人工在编辑器中上传插入图片")
        if ttype == "text":
            _append_text(tok.content)
        elif ttype == "code_inline":
            _append_text(tok.content, extra_marks=({"type": "code"},))
        elif ttype == "softbreak":
            _append_text("\n")
        elif ttype == "hardbreak":
            nodes.append({"type": "hardBreak"})
        elif ttype == "strong_open":
            mark_stack.append({"type": "bold"})
        elif ttype == "strong_close":
            _pop_mark(mark_stack, "bold")
        elif ttype == "em_open":
            mark_stack.append({"type": "italic"})
        elif ttype == "em_close":
            _pop_mark(mark_stack, "italic")
        elif ttype == "s_open":
            mark_stack.append({"type": "strike"})
        elif ttype == "s_close":
            _pop_mark(mark_stack, "strike")
        elif ttype == "link_open":
            href = str(tok.attrGet("href") or "").strip()
            mark_stack.append({"type": "link", "attrs": {"href": href}})
        elif ttype == "link_close":
            _pop_mark(mark_stack, "link")
        elif ttype == "html_inline":
            stripped = _strip_html_tags(tok.content)
            if stripped:
                _append_text(stripped)
        elif tok.content:
            _append_text(tok.content)

    return nodes


def _pop_mark(stack: list[dict[str, Any]], mark_type: str) -> None:
    for idx in range(len(stack) - 1, -1, -1):
        if stack[idx].get("type") == mark_type:
            stack.pop(idx)
            return


def _parse_block_tokens(tokens: Sequence[Token], start: int, end: int) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    idx = start
    while idx < end:
        tok = tokens[idx]
        ttype = tok.type

        if ttype == "paragraph_open":
            close_idx = _find_matching_close(tokens, idx, "paragraph_open", "paragraph_close")
            inline_nodes: list[dict[str, Any]] = []
            for inner in range(idx + 1, close_idx):
                if tokens[inner].type == "inline":
                    inline_nodes.extend(_parse_inline_tokens(tokens[inner].children))
            para: dict[str, Any] = {"type": "paragraph"}
            if inline_nodes:
                para["content"] = inline_nodes
            blocks.append(para)
            idx = close_idx + 1
            continue

        if ttype == "heading_open":
            close_idx = _find_matching_close(tokens, idx, "heading_open", "heading_close")
            raw_level = int(tok.tag[1:]) if len(tok.tag) >= 2 and tok.tag[1:].isdigit() else 1
            # 标题仅支持 1–3 级，4 级及以上降级为 3 级
            level = max(1, min(3, raw_level))
            inline_nodes = []
            for inner in range(idx + 1, close_idx):
                if tokens[inner].type == "inline":
                    inline_nodes.extend(_parse_inline_tokens(tokens[inner].children))
            heading: dict[str, Any] = {"type": "heading", "attrs": {"level": level}}
            if inline_nodes:
                heading["content"] = inline_nodes
            blocks.append(heading)
            idx = close_idx + 1
            continue

        if ttype == "blockquote_open":
            close_idx = _find_matching_close(tokens, idx, "blockquote_open", "blockquote_close")
            inner_blocks = _parse_block_tokens(tokens, idx + 1, close_idx)
            if not inner_blocks:
                inner_blocks = [{"type": "paragraph"}]
            blocks.append({"type": "blockquote", "content": inner_blocks})
            idx = close_idx + 1
            continue

        if ttype == "bullet_list_open":
            close_idx = _find_matching_close(tokens, idx, "bullet_list_open", "bullet_list_close")
            items = _parse_list_items(tokens, idx + 1, close_idx)
            if items:
                blocks.append({"type": "bulletList", "content": items})
            idx = close_idx + 1
            continue

        if ttype == "ordered_list_open":
            close_idx = _find_matching_close(tokens, idx, "ordered_list_open", "ordered_list_close")
            items = _parse_list_items(tokens, idx + 1, close_idx)
            raw_start = tok.attrGet("start")
            start_num = int(raw_start) if isinstance(raw_start, (int, str)) and str(raw_start).isdigit() else 1
            if items:
                node: dict[str, Any] = {"type": "orderedList", "content": items}
                if start_num > 1:
                    node["attrs"] = {"start": start_num}
                blocks.append(node)
            idx = close_idx + 1
            continue

        if ttype in {"fence", "code_block"}:
            code_text = tok.content.rstrip("\n")
            lang = _normalize_code_lang(tok.info) if ttype == "fence" else None
            code_node: dict[str, Any] = {"type": "codeBlock"}
            if lang is not None:
                code_node["attrs"] = {"language": lang}
            if code_text:
                code_node["content"] = [{"type": "text", "text": code_text}]
            blocks.append(code_node)
            idx += 1
            continue

        if ttype == "hr":
            blocks.append({"type": "horizontalRule"})
            idx += 1
            continue

        if ttype == "html_block":
            # HTML 块剥离标签为纯文本段落，绝不保留原始标签
            plain = _strip_html_tags(tok.content).strip()
            if plain:
                blocks.append({"type": "paragraph", "content": [{"type": "text", "text": plain}]})
            idx += 1
            continue

        idx += 1

    return blocks


def _parse_list_items(tokens: Sequence[Token], start: int, end: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    idx = start
    while idx < end:
        if tokens[idx].type == "list_item_open":
            close_idx = _find_matching_close(tokens, idx, "list_item_open", "list_item_close")
            inner_blocks = _parse_block_tokens(tokens, idx + 1, close_idx)
            if not inner_blocks:
                inner_blocks = [{"type": "paragraph"}]
            items.append({"type": "listItem", "content": inner_blocks})
            idx = close_idx + 1
        else:
            idx += 1
    return items


def _find_matching_close(tokens: Sequence[Token], open_idx: int, open_type: str, close_type: str) -> int:
    depth = 0
    for idx in range(open_idx, len(tokens)):
        if tokens[idx].type == open_type:
            depth += 1
        elif tokens[idx].type == close_type:
            depth -= 1
            if depth == 0:
                return idx
    return len(tokens) - 1


def markdown_to_tiptap(markdown_text: str) -> dict[str, Any]:
    """将 Markdown 文本转换为严格通过 S5B 白名单校验的 TiptapDoc JSON 字典。"""
    if not isinstance(markdown_text, str):
        raise MarkdownConversionError("正文内容必须为 Markdown 字符串")
    parser = _create_md_parser()
    tokens = parser.parse(markdown_text)
    blocks = _parse_block_tokens(tokens, 0, len(tokens))
    raw_doc: dict[str, Any] = {"type": "doc", "content": blocks} if blocks else default_empty_tiptap_doc()
    try:
        validated = validate_tiptap_doc(raw_doc)
    except AppError as exc:
        raise MarkdownConversionError(exc.message) from None
    return serialize_tiptap_doc(validated)


# ---------------------------------------------------------------------------
# TiptapDoc → Markdown（确定性树遍历，覆盖全部 13 种白名单节点与 6 种标记）
# ---------------------------------------------------------------------------


def _render_inline_node(node: Mapping[str, Any]) -> str:
    ntype = str(node.get("type") or "")
    if ntype == "hardBreak":
        return "  \n"
    if ntype == "image":
        raw_attrs = node.get("attrs")
        attrs = raw_attrs if isinstance(raw_attrs, Mapping) else {}
        alt = str(attrs.get("alt") or "").strip()
        return f"[图片：{alt}]" if alt else "[图片]"
    if ntype == "fileAttachment":
        raw_attrs = node.get("attrs")
        attrs = raw_attrs if isinstance(raw_attrs, Mapping) else {}
        name = str(attrs.get("name") or "").strip()
        return f"[附件：{name}]" if name else "[附件]"
    if ntype != "text":
        return ""

    text = str(node.get("text") or "")
    marks = node.get("marks")
    if not isinstance(marks, list) or not marks:
        return text

    # 按确定顺序包裹标记：code -> bold -> italic -> strike -> link（underline 无标准 Markdown 语法保留纯文本）
    mark_by_type: dict[str, Mapping[str, Any]] = {}
    for m in marks:
        if isinstance(m, Mapping) and isinstance(m.get("type"), str):
            mark_by_type[m["type"]] = m

    rendered = text
    if "code" in mark_by_type:
        ticks = "``" if "`" in rendered else "`"
        rendered = f"{ticks}{rendered}{ticks}"
    if "bold" in mark_by_type:
        rendered = f"**{rendered}**"
    if "italic" in mark_by_type:
        rendered = f"*{rendered}*"
    if "strike" in mark_by_type:
        rendered = f"~~{rendered}~~"
    if "link" in mark_by_type:
        attrs = mark_by_type["link"].get("attrs")
        href = str(attrs.get("href") or "").strip() if isinstance(attrs, Mapping) else ""
        if href:
            rendered = f"[{rendered}]({href})"
    return rendered


def _render_inline_children(content: object) -> str:
    if not isinstance(content, list):
        return ""
    return "".join(_render_inline_node(child) for child in content if isinstance(child, Mapping))


def _render_block_node(node: Mapping[str, Any]) -> str:
    ntype = str(node.get("type") or "")
    content = node.get("content")

    if ntype == "paragraph":
        return _render_inline_children(content)

    if ntype == "heading":
        raw_attrs = node.get("attrs")
        attrs = raw_attrs if isinstance(raw_attrs, Mapping) else {}
        raw_level = attrs.get("level", 1)
        level = max(1, min(3, int(raw_level))) if isinstance(raw_level, int) else 1
        return f"{'#' * level} {_render_inline_children(content)}".rstrip()

    if ntype == "horizontalRule":
        return "---"

    if ntype == "codeBlock":
        raw_attrs = node.get("attrs")
        attrs = raw_attrs if isinstance(raw_attrs, Mapping) else {}
        lang = str(attrs.get("language") or "").strip()
        body = ""
        if isinstance(content, list):
            body = "".join(str(c.get("text") or "") for c in content if isinstance(c, Mapping))
        return f"```{lang}\n{body}\n```"

    if ntype == "blockquote":
        inner = _render_blocks(content)
        lines = inner.splitlines() if inner else [""]
        return "\n".join(f"> {line}" if line else ">" for line in lines)

    if ntype == "bulletList":
        if not isinstance(content, list):
            return ""
        rendered_items: list[str] = []
        for item in content:
            if not isinstance(item, Mapping):
                continue
            item_md = _render_blocks(item.get("content"))
            lines = item_md.splitlines() if item_md else [""]
            first = f"- {lines[0]}" if lines else "-"
            rest = [f"  {line}" if line else "" for line in lines[1:]]
            rendered_items.append("\n".join([first, *rest]))
        return "\n".join(rendered_items)

    if ntype == "orderedList":
        if not isinstance(content, list):
            return ""
        raw_attrs = node.get("attrs")
        attrs = raw_attrs if isinstance(raw_attrs, Mapping) else {}
        raw_start = attrs.get("start", 1)
        start_num = int(raw_start) if isinstance(raw_start, int) and raw_start >= 1 else 1
        rendered_items = []
        for offset, item in enumerate(content):
            if not isinstance(item, Mapping):
                continue
            num = start_num + offset
            prefix = f"{num}. "
            indent = " " * len(prefix)
            item_md = _render_blocks(item.get("content"))
            lines = item_md.splitlines() if item_md else [""]
            first = f"{prefix}{lines[0]}" if lines else prefix.rstrip()
            rest = [f"{indent}{line}" if line else "" for line in lines[1:]]
            rendered_items.append("\n".join([first, *rest]))
        return "\n".join(rendered_items)

    if ntype == "listItem":
        return _render_blocks(content)

    return ""


def _render_blocks(blocks: object) -> str:
    if not isinstance(blocks, list):
        return ""
    rendered = [_render_block_node(node) for node in blocks if isinstance(node, Mapping)]
    return "\n\n".join(part for part in rendered if part is not None)


def tiptap_to_markdown(doc: Mapping[str, Any] | None) -> str:
    """将通过 S5B 白名单校验的 TiptapDoc 确定性转换为 Markdown 字符串。"""
    if doc is None:
        return ""
    validated = serialize_tiptap_doc(validate_tiptap_doc(doc))
    return _render_blocks(validated.get("content")).strip()


__all__ = [
    "MarkdownConversionError",
    "markdown_to_tiptap",
    "tiptap_to_markdown",
]
