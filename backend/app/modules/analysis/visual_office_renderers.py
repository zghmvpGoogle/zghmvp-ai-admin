"""静态图（SVG/PNG）与正式可编辑办公文档（PDF/Word/PPT）后端渲染器（BL-030 / ADR 0025）。

不注册为 AI 工具：本模块仅作为分析结果导出与静态报告快照导出的后端渲染器。
安全与数据忠实底线：
1. 小样本保护触发（suppressed=True）时，SVG/PNG/PDF/DOCX/PPTX 均严禁绘制数值或输出业务明细，仅输出「—」与保护声明；
2. SVG 严格经 xml.sax.saxutils.escape 转义并剔除 XML 1.0 非法控制字符，零外部引用与脚本；
3. 严禁篡改口径与数据语义：维度 0/False/空串与 NULL 严格区分；饼图基于全量分母计算占比（超限归「其他」或拒不完整分母）；
   折线/面积/柱状/漏斗保留空值断点与真实零；热力图与各图型一律按原始全值建键后再做不冲突显示截断；禁止静默替换显式配置的指标列；
4. PNG/PDF 经严格离线 CSP HTML 交由独立隔离渲染服务生成；Word/PPT 含真实页码与显式行列截断提示，无 VBA 宏与外部链接。
"""

from __future__ import annotations

import io
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID
from xml.sax.saxutils import escape as xml_escape

import docx
import polars as pl
import pptx
from docx.document import Document as DocxDocument
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches as DocxInches
from docx.shared import Pt as DocxPt
from docx.shared import RGBColor as DocxRGBColor
from docx.table import _Cell as DocxCell
from docx.text.paragraph import Paragraph as DocxParagraph
from PIL import Image
from pptx.dml.color import RGBColor as PptxRGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.presentation import Presentation as PptxPresentation
from pptx.slide import Slide as PptxSlide
from pptx.util import Inches as PptxInches
from pptx.util import Pt as PptxPt

from app.core.settings import Settings
from app.modules.analysis.renderer_client import render_html_via_isolated_renderer
from app.modules.exports import service as exports_service

SVG_MEDIA_TYPE: Final[str] = "image/svg+xml; charset=utf-8"
PNG_MEDIA_TYPE: Final[str] = "image/png"
PDF_MEDIA_TYPE: Final[str] = "application/pdf"
DOCX_MEDIA_TYPE: Final[str] = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX_MEDIA_TYPE: Final[str] = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

OFFLINE_RENDER_CSP_META: Final[str] = (
    '<meta http-equiv="Content-Security-Policy" '
    "content=\"default-src 'none'; img-src data:; style-src 'unsafe-inline'; "
    "font-src data:; script-src 'none'; object-src 'none'; frame-src 'none'; connect-src 'none';\">"
)
CHINESE_FONT_STACK: Final[str] = (
    "'Noto Sans CJK SC', 'Noto Sans SC', 'Hiragino Sans GB', 'PingFang SC', 'Microsoft YaHei', sans-serif"
)
OFFICE_CHINESE_FONT: Final[str] = "Noto Sans CJK SC"

_XML10_ILLEGAL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SAFE_HEX_COLOR_RE: Final[re.Pattern[str]] = re.compile(r"^#[0-9A-Fa-f]{6}$")
_INLINE_FIGURE_IMG_RE: Final[re.Pattern[str]] = re.compile(
    r"""<figure\b[^>]*data-rich-text-image=["']true["'][^>]*"""
    r"""data-file-id=["']([0-9a-fA-F-]{36})["'][^>]*(?:data-alt=["']([^"']*)["'])?[^>]*>\s*</figure>"""
    r"""|<figure\b[^>]*data-file-id=["']([0-9a-fA-F-]{36})["'][^>]*"""
    r"""data-rich-text-image=["']true["'][^>]*(?:data-alt=["']([^"']*)["'])?[^>]*>\s*</figure>""",
    re.IGNORECASE,
)

_PALETTE: Final[tuple[str, ...]] = (
    "#2563EB",
    "#0D9488",
    "#D97706",
    "#7C3AED",
    "#DC2626",
    "#0284C7",
    "#059669",
    "#DB2777",
    "#4F46E5",
    "#0891B2",
)
_OTHER_SLICE_COLOR: Final[str] = "#94A3B8"
_CONCLUSION_CATEGORY_LABELS: Final[Mapping[str, str]] = {
    "fact": "数据事实",
    "statistical_finding": "统计发现",
    "hypothesis": "推测解释",
    "recommendation": "业务建议",
    "limitation": "分析局限",
}
_VALID_CHART_TYPES: Final[frozenset[str]] = frozenset(
    {"bar", "line", "area", "pie", "scatter", "funnel", "heatmap", "kpi", "table", "boxplot"}
)
_MAX_BOXPLOT_GROUPS: Final[int] = 12
_MAX_SERIES_CATEGORIES: Final[int] = 20
_MAX_CHART_SERIES: Final[int] = 3
_MAX_PIE_DIRECT_SLICES: Final[int] = 10
_MAX_PIE_TOP_WITH_OTHER: Final[int] = 9
_MAX_FUNNEL_STAGES: Final[int] = 10
_MAX_SCATTER_POINTS: Final[int] = 300
_MAX_HEATMAP_X: Final[int] = 12
_MAX_HEATMAP_Y: Final[int] = 10
_MAX_HEATMAP_SCAN_ROWS: Final[int] = 5000
_MAX_KPI_CARDS: Final[int] = 4
_MAX_SVG_TABLE_ROWS: Final[int] = 12
_MAX_SVG_TABLE_COLS: Final[int] = 6
_MAX_DOCUMENT_TABLE_ROWS: Final[int] = 500
_MAX_DOCUMENT_TABLE_COLS: Final[int] = 15
_MAX_PPT_TABLE_ROWS: Final[int] = 12
_MAX_PPT_TABLE_COLS: Final[int] = 7
_MAX_PPT_TEXT_CHARS: Final[int] = 600

type DimKey = tuple[str, str]


@dataclass(frozen=True)
class _VisualSpec:
    chart_type: str
    x_field: str | None
    y_field: str | None
    measures: tuple[str, ...]
    total_measures_count: int
    unrenderable_reason: str | None = None


def sanitize_xml_text(value: object) -> str:
    """将任意值格式化为不含 XML 1.0 非法控制字符的安全文本。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return ""
        text = f"{value:.6f}".rstrip("0").rstrip(".")
        return "0" if text in {"", "-0"} else text
    if isinstance(value, Decimal):
        if not value.is_finite():
            return ""
        text = format(value.normalize(), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text in {"", "-0"} else text
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return _XML10_ILLEGAL_RE.sub("", str(value))


def _dim_key_and_label(value: object) -> tuple[DimKey, str]:
    """保留原始语义键与展示标签，严格区分 NULL、空串、0、False 与普通文本。"""
    if value is None:
        return ("null", ""), "空值"
    if isinstance(value, bool):
        return ("bool", "true" if value else "false"), ("是" if value else "否")
    if isinstance(value, (int, float, Decimal)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return ("null", ""), "空值"
        if isinstance(value, Decimal) and not value.is_finite():
            return ("null", ""), "空值"
        txt = sanitize_xml_text(value)
        return ("num", txt), txt
    if isinstance(value, str):
        clean = _XML10_ILLEGAL_RE.sub("", value)
        if clean == "":
            return ("empty_str", ""), "（空串）"
        return ("str", clean), clean
    txt = sanitize_xml_text(value)
    return ("other", txt), txt


def _safe_hex(value: object, default: str = "#1D4ED8") -> str:
    if isinstance(value, str) and _SAFE_HEX_COLOR_RE.fullmatch(value.strip()):
        return value.strip().upper()
    return default


def _hex_to_rgb_tuple(hex_color: str) -> tuple[int, int, int]:
    clean = _safe_hex(hex_color, "#1D4ED8").lstrip("#")
    return int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16)


def _to_finite_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, str):
        try:
            f = float(value.strip())
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def _truncate_label(text: str, max_chars: int = 16) -> str:
    clean = sanitize_xml_text(text).replace("\n", " ").strip()
    if len(clean) <= max_chars:
        return clean
    if max_chars <= 2:
        return clean[:max_chars]
    return clean[: max_chars - 1] + "…"


def _make_distinct_display_labels(
    items: Sequence[tuple[DimKey, str]],
    max_chars: int,
) -> dict[DimKey, str]:
    """按原始键生成可视化展示标签：若截断后发生前缀碰撞，保留尾部差异或编号消歧。"""
    unique_items: list[tuple[DimKey, str]] = []
    seen_keys: set[DimKey] = set()
    for key, raw_label in items:
        if key not in seen_keys:
            seen_keys.add(key)
            unique_items.append((key, raw_label.replace("\n", " ").strip() or raw_label))

    initial: dict[DimKey, str] = {key: _truncate_label(lbl, max_chars) for key, lbl in unique_items}
    buckets: dict[str, list[tuple[DimKey, str]]] = {}
    for key, raw_label in unique_items:
        buckets.setdefault(initial[key], []).append((key, raw_label))

    resolved = dict(initial)
    for group in buckets.values():
        if len(group) <= 1:
            continue
        used: set[str] = set()
        head_len = max(2, (max_chars - 1) // 2)
        tail_len = max(2, max_chars - 1 - head_len)
        for idx, (key, raw_label) in enumerate(group, start=1):
            candidate = f"{raw_label[:head_len]}…{raw_label[-tail_len:]}" if len(raw_label) > max_chars else raw_label
            if candidate in used:
                suffix = f"#{idx}"
                base_limit = max(2, max_chars - len(suffix))
                candidate = f"{_truncate_label(raw_label, base_limit)}{suffix}"
            used.add(candidate)
            resolved[key] = candidate
    return resolved


def _format_num_short(value: float) -> str:
    if not math.isfinite(value):
        return "—"
    if value == 0.0:
        return "0"
    if abs(value) >= 100_000_000:
        return f"{value / 100_000_000:.2f}亿"
    if abs(value) >= 10_000:
        return f"{value / 10_000:.2f}万"
    if float(value).is_integer():
        return f"{int(value):,}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _normalize_image_for_office(raw_bytes: bytes) -> tuple[bytes, int, int]:
    """经 Pillow 验证位图合法性并获取像素尺寸；WebP 转为 PNG 以确保 Word/PPT 兼容。"""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()
        width, height = img.size
        fmt = (img.format or "").upper()
        if fmt in {"PNG", "JPEG"}:
            return raw_bytes, max(1, width), max(1, height)
        out = io.BytesIO()
        img.convert("RGBA").save(out, format="PNG")
        return out.getvalue(), max(1, width), max(1, height)


def _extract_visual_spec(
    *,
    columns: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    chart_config: Mapping[str, Any] | None,
    dimensions_hint: Sequence[str] = (),
    measures_hint: Sequence[str] = (),
) -> _VisualSpec:
    """严格推导图型与轴/度量列：显式配置缺失或非法时拒绝静默替换其他指标或图型。"""
    cfg = chart_config or {}
    raw_chart_type = str(cfg.get("chart_type") or "").strip().lower()
    explicit_type = raw_chart_type if raw_chart_type else None

    if explicit_type is not None and explicit_type not in _VALID_CHART_TYPES:
        return _VisualSpec(
            chart_type="unrenderable",
            x_field=None,
            y_field=None,
            measures=(),
            total_measures_count=0,
            unrenderable_reason=f"不支持的图表类型「{explicit_type}」，已拒绝静默切换图型。",
        )

    col_set = set(columns)
    numeric_cols: list[str] = []
    non_numeric_cols: list[str] = []
    sample_window = rows[:300]
    for col in columns:
        sample_vals = [r.get(col) for r in sample_window if r.get(col) is not None]
        if sample_vals and all(_to_finite_float(v) is not None for v in sample_vals):
            numeric_cols.append(col)
        else:
            non_numeric_cols.append(col)

    cfg_x = str(cfg.get("axis") or cfg.get("x_field") or cfg.get("dimension") or "").strip() or None
    cfg_y = str(cfg.get("secondary_axis") or cfg.get("y_field") or cfg.get("secondary_dimension") or "").strip() or None
    cfg_val = str(cfg.get("value_field") or "").strip() or None
    raw_measures = cfg.get("measures")
    cfg_measures: list[str] = []
    if isinstance(raw_measures, Sequence) and not isinstance(raw_measures, (str, bytes)):
        for m in raw_measures:
            ms = str(m).strip()
            if ms and ms not in cfg_measures:
                cfg_measures.append(ms)
    if cfg_val and cfg_val not in cfg_measures:
        cfg_measures.append(cfg_val)

    # 显式配置的轴/度量列缺失时，严禁静默替换为其他列
    if cfg_x is not None and cfg_x not in col_set:
        return _VisualSpec(
            chart_type="unrenderable",
            x_field=None,
            y_field=None,
            measures=(),
            total_measures_count=0,
            unrenderable_reason=f"图表配置的维度列「{cfg_x}」不存在于结果列中，已拒绝静默替换其他列。",
        )
    if cfg_y is not None and cfg_y not in col_set:
        return _VisualSpec(
            chart_type="unrenderable",
            x_field=None,
            y_field=None,
            measures=(),
            total_measures_count=0,
            unrenderable_reason=f"图表配置的次维度列「{cfg_y}」不存在于结果列中，已拒绝静默替换其他列。",
        )
    missing_measures = [m for m in cfg_measures if m not in col_set]
    if missing_measures:
        joined = "、".join(missing_measures)
        return _VisualSpec(
            chart_type="unrenderable",
            x_field=None,
            y_field=None,
            measures=(),
            total_measures_count=0,
            unrenderable_reason=f"图表配置的度量列「{joined}」不存在于结果列中，已拒绝静默替换其他指标。",
        )

    x_field = cfg_x
    if x_field is None:
        x_field = next((d for d in dimensions_hint if d in col_set), None) or (
            non_numeric_cols[0] if non_numeric_cols else (columns[0] if columns else None)
        )

    y_field = cfg_y
    if y_field is None and (explicit_type == "heatmap" or explicit_type is None):
        y_field = next((d for d in dimensions_hint if d in col_set and d != x_field), None) or (
            non_numeric_cols[1] if len(non_numeric_cols) >= 2 else None
        )

    if cfg_measures:
        measures = cfg_measures
    else:
        measures = [m for m in measures_hint if m in col_set and m != x_field]
        if not measures:
            measures = [c for c in numeric_cols if c != x_field]
        if not measures and numeric_cols:
            measures = list(numeric_cols)

    if explicit_type is not None:
        if explicit_type == "scatter" and len(measures) < 2:
            return _VisualSpec(
                chart_type="unrenderable",
                x_field=x_field,
                y_field=y_field,
                measures=tuple(measures),
                total_measures_count=len(measures),
                unrenderable_reason="散点图至少需要 2 个数值度量列，已拒绝静默降级为其他图型。",
            )
        if explicit_type == "heatmap" and (not x_field or not y_field or y_field == x_field or not measures):
            return _VisualSpec(
                chart_type="unrenderable",
                x_field=x_field,
                y_field=y_field,
                measures=tuple(measures),
                total_measures_count=len(measures),
                unrenderable_reason="热力图需要 2 个不同的维度列与 1 个度量列，已拒绝静默降级为其他图型。",
            )
        if explicit_type in {"pie", "funnel", "bar", "line", "area"} and (not x_field or not measures):
            return _VisualSpec(
                chart_type="unrenderable",
                x_field=x_field,
                y_field=y_field,
                measures=tuple(measures),
                total_measures_count=len(measures),
                unrenderable_reason=f"图型「{explicit_type}」缺少可用的维度列或度量列，已拒绝静默替换图型。",
            )
        if explicit_type == "kpi" and not measures:
            return _VisualSpec(
                chart_type="unrenderable",
                x_field=x_field,
                y_field=y_field,
                measures=(),
                total_measures_count=0,
                unrenderable_reason="指标卡缺少可用度量列，已拒绝静默替换图型。",
            )
        if explicit_type == "boxplot" and not measures:
            return _VisualSpec(
                chart_type="unrenderable",
                x_field=x_field,
                y_field=y_field,
                measures=(),
                total_measures_count=0,
                unrenderable_reason="箱线图缺少可用数值度量列，已拒绝静默替换图型。",
            )
        return _VisualSpec(
            chart_type=explicit_type,
            x_field=x_field,
            y_field=y_field,
            measures=tuple(measures),
            total_measures_count=len(measures),
        )

    # 未显式指定 chart_type 时，按列特征安全自动选择（仍保留真实 total_measures_count）
    if len(rows) == 1 and measures:
        inferred = "kpi"
    elif x_field and measures:
        inferred = "bar"
    else:
        inferred = "table"
    return _VisualSpec(
        chart_type=inferred,
        x_field=x_field,
        y_field=y_field,
        measures=tuple(measures),
        total_measures_count=len(measures),
    )


def _svg_header(width: int, height: int, title: str, subtitle: str, watermark: str) -> list[str]:
    safe_title = xml_escape(sanitize_xml_text(title))
    safe_sub = xml_escape(sanitize_xml_text(subtitle))
    safe_wm = xml_escape(_truncate_label(watermark, 56))
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        f"<style>text{{font-family:{CHINESE_FONT_STACK};}}</style>",
        f'<rect width="{width}" height="{height}" fill="#FFFFFF" rx="10" stroke="#E2E8F0" stroke-width="1"/>',
        f'<text x="32" y="40" font-size="20" font-weight="700" fill="#0F172A">{safe_title}</text>',
        f'<text x="32" y="62" font-size="11.5" fill="#64748B">{safe_sub}</text>',
        f'<text x="{width - 28}" y="32" text-anchor="end" font-size="11" fill="#94A3B8">{safe_wm}</text>',
    ]


def _svg_footer(width: int, height: int, watermark: str, provenance_line: str) -> list[str]:
    safe_wm = xml_escape(_truncate_label(watermark, 56))
    safe_prov = xml_escape(sanitize_xml_text(provenance_line))
    return [
        f"<desc>{safe_prov}</desc>",
        f'<text x="{width // 2}" y="{height // 2}" text-anchor="middle" font-size="26" font-weight="600" '
        f'fill="#64748B" fill-opacity="0.10" transform="rotate(-22 {width // 2} {height // 2})">'
        f"{safe_wm}</text>",
        f'<line x1="28" y1="{height - 34}" x2="{width - 28}" y2="{height - 34}" stroke="#E2E8F0" stroke-width="1"/>',
        f'<text x="32" y="{height - 14}" font-size="9" fill="#64748B">{safe_prov}</text>',
        "</svg>",
    ]


def _svg_notice_card(
    *,
    width: int,
    height: int,
    title: str,
    subtitle: str,
    headline: str,
    detail: str,
    watermark_text: str,
    provenance_line: str,
    symbol: str = "!",
    bg_hex: str = "#FFFBEB",
    border_hex: str = "#FCD34D",
    text_hex: str = "#92400E",
) -> str:
    parts = _svg_header(width, height, title, subtitle, watermark_text)
    parts.extend(
        [
            f'<rect x="64" y="136" width="{width - 128}" height="220" rx="10" '
            f'fill="{bg_hex}" stroke="{border_hex}" stroke-width="1.5"/>',
            f'<text x="{width // 2}" y="216" text-anchor="middle" font-size="36" '
            f'font-weight="700" fill="{text_hex}">{xml_escape(symbol)}</text>',
            f'<text x="{width // 2}" y="264" text-anchor="middle" font-size="14.5" '
            f'font-weight="600" fill="{text_hex}">{xml_escape(sanitize_xml_text(headline))}</text>',
            f'<text x="{width // 2}" y="296" text-anchor="middle" font-size="12" '
            f'fill="{text_hex}">{xml_escape(sanitize_xml_text(detail))}</text>',
        ]
    )
    parts.extend(_svg_footer(width, height, watermark_text, provenance_line))
    return "\n".join(parts)


def render_rows_to_svg(
    *,
    title: str,
    columns: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    total_row_count: int,
    suppressed: bool,
    watermark_text: str,
    provenance_line: str,
    chart_config: Mapping[str, Any] | None = None,
    dimensions_hint: Sequence[str] = (),
    measures_hint: Sequence[str] = (),
    width: int = 960,
    height: int = 540,
) -> str:
    """确定性纯标准库 SVG 渲染器：忠实呈现空值、真实零、全量占比分母与各图型真实截断范围。"""
    if suppressed:
        return _svg_notice_card(
            width=width,
            height=height,
            title=title,
            subtitle="最小分组样本数保护已触发",
            headline="该分析结果触发最小分组样本数保护，数值与明细已按规范隐藏",
            detail="严禁在正式静态图导出中绘制受保护分组数值",
            watermark_text=watermark_text,
            provenance_line=provenance_line,
            symbol="—",
        )

    if not rows or not columns:
        parts = _svg_header(width, height, title, "暂无可视化结果行（0 行）", watermark_text)
        parts.append(
            f'<text x="{width // 2}" y="{height // 2}" text-anchor="middle" '
            'font-size="15" fill="#64748B">当前查询结果为空（0 行）</text>'
        )
        parts.extend(_svg_footer(width, height, watermark_text, provenance_line))
        return "\n".join(parts)

    spec = _extract_visual_spec(
        columns=columns,
        rows=rows,
        chart_config=chart_config,
        dimensions_hint=dimensions_hint,
        measures_hint=measures_hint,
    )
    if spec.chart_type == "unrenderable":
        return _svg_notice_card(
            width=width,
            height=height,
            title=title,
            subtitle=f"共 {total_row_count:,} 行 · 配置校验未通过",
            headline=spec.unrenderable_reason or "图表配置与当前结果列不匹配，无法准确绘制",
            detail="请核对图表配置或下载 Excel/CSV/Parquet 原始明细数据",
            watermark_text=watermark_text,
            provenance_line=provenance_line,
        )

    chart_type = spec.chart_type
    x_field = spec.x_field
    y_field = spec.y_field
    measures = spec.measures

    if chart_type == "kpi":
        card_cols = list(measures[:_MAX_KPI_CARDS])
        row0 = rows[0]
        sub_bits = [f"共 {total_row_count:,} 行"]
        if total_row_count > 1:
            sub_bits.append("指标卡仅展示首行摘要")
        if spec.total_measures_count > len(card_cols):
            sub_bits.append(f"展示前 {len(card_cols)} / {spec.total_measures_count} 个指标")
        parts = _svg_header(width, height, title, " · ".join(sub_bits), watermark_text)
        count = max(1, len(card_cols))
        gap = 20
        avail_w = width - 64 - gap * (count - 1)
        card_w = avail_w // count
        for idx, col in enumerate(card_cols):
            cx = 32 + idx * (card_w + gap)
            raw_v = row0.get(col)
            if raw_v is None:
                display = "空值"
            elif isinstance(raw_v, bool):
                display = "是" if raw_v else "否"
            else:
                num_val = _to_finite_float(raw_v)
                display = _format_num_short(num_val) if num_val is not None else sanitize_xml_text(raw_v)
            accent = _PALETTE[idx % len(_PALETTE)]
            parts.extend(
                [
                    f'<rect x="{cx}" y="130" width="{card_w}" height="180" rx="10" '
                    'fill="#F8FAFC" stroke="#E2E8F0" stroke-width="1.2"/>',
                    f'<rect x="{cx}" y="130" width="{card_w}" height="6" rx="3" fill="{accent}"/>',
                    f'<text x="{cx + 20}" y="176" font-size="13" fill="#475569">'
                    f"{xml_escape(_truncate_label(col, 18))}</text>",
                    f'<text x="{cx + 20}" y="242" font-size="30" font-weight="700" fill="#0F172A">'
                    f"{xml_escape(display)}</text>",
                ]
            )
        parts.extend(_svg_footer(width, height, watermark_text, provenance_line))
        return "\n".join(parts)

    if chart_type == "pie" and x_field and measures:
        m_col = measures[0]
        if total_row_count > len(rows):
            return _svg_notice_card(
                width=width,
                height=height,
                title=title,
                subtitle=f"仅获前 {len(rows):,} / {total_row_count:,} 行 · 拒绝按残缺分母计算占比",
                headline="输入数据已被截断，无法基于全量分母准确计算饼图占比",
                detail="请导出全量数据或在画布节点层面重新生成饼图",
                watermark_text=watermark_text,
                provenance_line=provenance_line,
            )

        agg_totals: dict[DimKey, float] = {}
        key_labels: dict[DimKey, str] = {}
        null_rows = 0
        for r in rows:
            val = _to_finite_float(r.get(m_col))
            if val is None:
                null_rows += 1
                continue
            if val < 0:
                return _svg_notice_card(
                    width=width,
                    height=height,
                    title=title,
                    subtitle=f"共 {total_row_count:,} 行 · 度量含负值",
                    headline=f"度量列「{m_col}」包含负值，饼图无法准确表达占比",
                    detail="请改用柱状图展示正负对比或查看原始明细表",
                    watermark_text=watermark_text,
                    provenance_line=provenance_line,
                )
            dkey, dlabel = _dim_key_and_label(r.get(x_field))
            key_labels.setdefault(dkey, dlabel)
            agg_totals[dkey] = agg_totals.get(dkey, 0.0) + val

        full_total_v = sum(agg_totals.values())
        if not agg_totals or full_total_v <= 0.0:
            return _svg_notice_card(
                width=width,
                height=height,
                title=title,
                subtitle=f"共 {total_row_count:,} 行 · 有效正数合计为 0",
                headline=f"度量列「{m_col}」无正数取值，无法计算饼图占比",
                detail="请核对筛选条件或查看明细表",
                watermark_text=watermark_text,
                provenance_line=provenance_line,
            )

        ordered_items = sorted(agg_totals.items(), key=lambda kv: kv[1], reverse=True)
        total_cats = len(ordered_items)
        if total_cats > _MAX_PIE_DIRECT_SLICES:
            top_items = ordered_items[:_MAX_PIE_TOP_WITH_OTHER]
            rest_items = ordered_items[_MAX_PIE_TOP_WITH_OTHER:]
            rest_sum = sum(v for _, v in rest_items)
            disp_map = _make_distinct_display_labels([(k, key_labels[k]) for k, _ in top_items], 14)
            slices: list[tuple[str, float, str]] = [
                (disp_map[k], v, _PALETTE[idx % len(_PALETTE)]) for idx, (k, v) in enumerate(top_items)
            ]
            slices.append((f"其他（含 {len(rest_items)} 项）", rest_sum, _OTHER_SLICE_COLOR))
            sub_bits = [
                f"共 {total_cats} 项（展示前 {_MAX_PIE_TOP_WITH_OTHER} 项 + 其他 {len(rest_items)} 项）",
                f"占比分母为全量合计 {_format_num_short(full_total_v)}",
            ]
        else:
            disp_map = _make_distinct_display_labels([(k, key_labels[k]) for k, _ in ordered_items], 14)
            slices = [(disp_map[k], v, _PALETTE[idx % len(_PALETTE)]) for idx, (k, v) in enumerate(ordered_items)]
            sub_bits = [
                f"共 {total_cats} 项",
                f"占比分母为全量合计 {_format_num_short(full_total_v)}",
            ]
        if null_rows > 0:
            sub_bits.append(f"不含 {null_rows} 行空值")

        parts = _svg_header(width, height, title, " · ".join(sub_bits), watermark_text)
        cx, cy, radius = 280.0, 290.0, 150.0
        start_angle = -math.pi / 2
        positive_slices = [s for s in slices if s[1] > 0]
        for idx, (lbl, val, color) in enumerate(slices):
            frac = val / full_total_v
            if val > 0:
                sweep = frac * 2.0 * math.pi
                if len(positive_slices) == 1:
                    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}" fill="{color}"/>')
                else:
                    end_angle = start_angle + sweep
                    x1 = cx + radius * math.cos(start_angle)
                    y1 = cy + radius * math.sin(start_angle)
                    x2 = cx + radius * math.cos(end_angle)
                    y2 = cy + radius * math.sin(end_angle)
                    large_arc = 1 if sweep > math.pi else 0
                    d_path = (
                        f"M {cx:.1f} {cy:.1f} L {x1:.1f} {y1:.1f} "
                        f"A {radius:.1f} {radius:.1f} 0 {large_arc} 1 {x2:.1f} {y2:.1f} Z"
                    )
                    parts.append(f'<path d="{d_path}" fill="{color}" stroke="#FFFFFF" stroke-width="2"/>')
                    start_angle = end_angle
            ly = 118 + idx * 32
            parts.append(f'<rect x="500" y="{ly}" width="14" height="14" rx="3" fill="{color}"/>')
            parts.append(
                f'<text x="524" y="{ly + 12}" font-size="12.5" fill="#1E293B">'
                f"{xml_escape(lbl)}：{_format_num_short(val)}（{frac * 100:.2f}%）</text>"
            )
        parts.extend(_svg_footer(width, height, watermark_text, provenance_line))
        return "\n".join(parts)

    if chart_type == "funnel" and x_field and measures:
        m_col = measures[0]
        slice_rows = list(rows[:_MAX_FUNNEL_STAGES])
        raw_stage_keys: list[tuple[DimKey, str]] = []
        stage_vals: list[float | None] = []
        for r in slice_rows:
            dkey, dlabel = _dim_key_and_label(r.get(x_field))
            raw_stage_keys.append((dkey, dlabel))
            fv = _to_finite_float(r.get(m_col))
            if fv is not None and fv < 0:
                return _svg_notice_card(
                    width=width,
                    height=height,
                    title=title,
                    subtitle=f"共 {total_row_count:,} 行 · 度量含负值",
                    headline=f"度量列「{m_col}」包含负值，漏斗图无法准确表达转化阶段",
                    detail="请改用柱状图或查看明细表",
                    watermark_text=watermark_text,
                    provenance_line=provenance_line,
                )
            stage_vals.append(fv)

        finite_vals = [v for v in stage_vals if v is not None]
        if not finite_vals:
            return _svg_notice_card(
                width=width,
                height=height,
                title=title,
                subtitle=f"共 {total_row_count:,} 行 · 度量全为空",
                headline=f"度量列「{m_col}」在展示阶段内全为空值，无法绘制漏斗图",
                detail="请核对上游计算逻辑或查看明细表",
                watermark_text=watermark_text,
                provenance_line=provenance_line,
            )

        disp_map = _make_distinct_display_labels(raw_stage_keys, 18)
        null_stage_cnt = sum(1 for v in stage_vals if v is None)
        sub_bits = [f"共 {total_row_count:,} 行"]
        if total_row_count > len(slice_rows):
            sub_bits.append(f"漏斗展示前 {len(slice_rows)} 阶段")
        if null_stage_cnt > 0:
            sub_bits.append(f"含 {null_stage_cnt} 项空值（未按 0 填充）")
        parts = _svg_header(width, height, title, " · ".join(sub_bits), watermark_text)

        max_v = max(finite_vals)
        denom = max_v if max_v > 0 else 1.0
        top_y = 98
        stage_h = min(42, 340 // max(1, len(slice_rows)))
        center_x = width // 2
        for idx, ((dkey, _), val) in enumerate(zip(raw_stage_keys, stage_vals, strict=True)):
            lbl = disp_map[dkey]
            y0 = top_y + idx * (stage_h + 6)
            y1 = y0 + stage_h
            if val is None:
                parts.append(
                    f'<rect x="{center_x - 160}" y="{y0}" width="320" height="{stage_h}" '
                    'rx="4" fill="#F8FAFC" stroke="#94A3B8" stroke-dasharray="6,4" stroke-width="1.4"/>'
                )
                parts.append(
                    f'<text x="{center_x}" y="{y0 + stage_h // 2 + 5}" text-anchor="middle" '
                    f'font-size="12.5" fill="#475569">{xml_escape(lbl)} · 空值（缺失）</text>'
                )
                continue
            w_top = 120 if val == 0.0 else max(140, int((val / denom) * 560))
            next_v = stage_vals[idx + 1] if idx + 1 < len(stage_vals) else None
            if next_v is not None and next_v > 0:
                w_bot = max(100, int((next_v / denom) * 560))
            elif next_v == 0.0:
                w_bot = 100
            else:
                w_bot = max(100, int(w_top * 0.82))
            color = _PALETTE[idx % len(_PALETTE)]
            pts = (
                f"{center_x - w_top // 2},{y0} {center_x + w_top // 2},{y0} "
                f"{center_x + w_bot // 2},{y1} {center_x - w_bot // 2},{y1}"
            )
            parts.append(f'<polygon points="{pts}" fill="{color}" fill-opacity="0.88"/>')
            parts.append(
                f'<text x="{center_x}" y="{y0 + stage_h // 2 + 5}" text-anchor="middle" '
                f'font-size="13" font-weight="600" fill="#FFFFFF">'
                f"{xml_escape(lbl)} · {_format_num_short(val)}</text>"
            )
        parts.extend(_svg_footer(width, height, watermark_text, provenance_line))
        return "\n".join(parts)

    if chart_type == "scatter" and len(measures) >= 2:
        mx, my = measures[0], measures[1]
        sampled = rows[:_MAX_SCATTER_POINTS]
        pts_data: list[tuple[float, float]] = []
        for r in sampled:
            vx, vy = _to_finite_float(r.get(mx)), _to_finite_float(r.get(my))
            if vx is not None and vy is not None:
                pts_data.append((vx, vy))
        skipped_null = len(sampled) - len(pts_data)
        sub_bits = [f"共 {total_row_count:,} 行"]
        if total_row_count > len(sampled):
            sub_bits.append(f"散点采样前 {len(sampled)} 行（有效点 {len(pts_data)} 个）")
        else:
            sub_bits.append(f"有效点 {len(pts_data)} 个")
        if skipped_null > 0:
            sub_bits.append(f"跳过 {skipped_null} 行空坐标")

        if not pts_data:
            return _svg_notice_card(
                width=width,
                height=height,
                title=title,
                subtitle=" · ".join(sub_bits),
                headline="采样范围内无有效数值坐标对，无法绘制散点图",
                detail="请检查维度/度量列空值情况或查看原始明细表",
                watermark_text=watermark_text,
                provenance_line=provenance_line,
            )

        parts = _svg_header(width, height, title, " · ".join(sub_bits), watermark_text)
        plot_l, plot_t, plot_r, plot_b = 88, 96, width - 48, height - 88
        min_x, max_x = min(p[0] for p in pts_data), max(p[0] for p in pts_data)
        min_y, max_y = min(p[1] for p in pts_data), max(p[1] for p in pts_data)
        span_x = (max_x - min_x) or 1.0
        span_y = (max_y - min_y) or 1.0
        parts.append(
            f'<line x1="{plot_l}" y1="{plot_b}" x2="{plot_r}" y2="{plot_b}" stroke="#94A3B8" stroke-width="1.2"/>'
        )
        parts.append(
            f'<line x1="{plot_l}" y1="{plot_t}" x2="{plot_l}" y2="{plot_b}" stroke="#94A3B8" stroke-width="1.2"/>'
        )
        for vx, vy in pts_data:
            px = plot_l + ((vx - min_x) / span_x) * (plot_r - plot_l)
            py = plot_b - ((vy - min_y) / span_y) * (plot_b - plot_t)
            parts.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4.5" fill="#2563EB" fill-opacity="0.72"/>')
        parts.append(
            f'<text x="{(plot_l + plot_r) // 2}" y="{height - 50}" text-anchor="middle" '
            f'font-size="12" fill="#475569">{xml_escape(mx)}</text>'
        )
        parts.append(
            f'<text x="26" y="{(plot_t + plot_b) // 2}" text-anchor="middle" font-size="12" '
            f'fill="#475569" transform="rotate(-90 26 {(plot_t + plot_b) // 2})">'
            f"{xml_escape(my)}</text>"
        )
        parts.extend(_svg_footer(width, height, watermark_text, provenance_line))
        return "\n".join(parts)

    if chart_type == "heatmap" and x_field and y_field and measures:
        m_col = measures[0]
        scanned_rows = rows[:_MAX_HEATMAP_SCAN_ROWS]
        x_all_items: list[tuple[DimKey, str]] = []
        y_all_items: list[tuple[DimKey, str]] = []
        x_seen: set[DimKey] = set()
        y_seen: set[DimKey] = set()
        for r in scanned_rows:
            xk, xl = _dim_key_and_label(r.get(x_field))
            yk, yl = _dim_key_and_label(r.get(y_field))
            if xk not in x_seen:
                x_seen.add(xk)
                x_all_items.append((xk, xl))
            if yk not in y_seen:
                y_seen.add(yk)
                y_all_items.append((yk, yl))

        xs_items = x_all_items[:_MAX_HEATMAP_X]
        ys_items = y_all_items[:_MAX_HEATMAP_Y]
        xs_key_set = {k for k, _ in xs_items}
        ys_key_set = {k for k, _ in ys_items}
        x_disp = _make_distinct_display_labels(xs_items, 10)
        y_disp = _make_distinct_display_labels(ys_items, 12)

        # 按原始全值键 (xk, yk) 写入网格，严禁截断后建键合并
        grid: dict[tuple[DimKey, DimKey], float | None] = {}
        duplicate_cells = 0
        for r in scanned_rows:
            xk, _ = _dim_key_and_label(r.get(x_field))
            yk, _ = _dim_key_and_label(r.get(y_field))
            if xk not in xs_key_set or yk not in ys_key_set:
                continue
            cell_key = (xk, yk)
            if cell_key in grid:
                duplicate_cells += 1
            grid[cell_key] = _to_finite_float(r.get(m_col))

        finite_vals = [v for v in grid.values() if v is not None]
        lo, hi = (min(finite_vals), max(finite_vals)) if finite_vals else (0.0, 1.0)
        span = (hi - lo) or 1.0

        sub_bits = [f"共 {total_row_count:,} 行"]
        if total_row_count > len(scanned_rows):
            sub_bits.append(f"基于前 {len(scanned_rows):,} 行")
        if len(x_all_items) > len(xs_items):
            sub_bits.append(f"X 轴前 {len(xs_items)}/{len(x_all_items)} 项")
        if len(y_all_items) > len(ys_items):
            sub_bits.append(f"Y 轴前 {len(ys_items)}/{len(y_all_items)} 项")
        if duplicate_cells > 0:
            sub_bits.append(f"注：存在 {duplicate_cells} 条重复坐标行")

        parts = _svg_header(width, height, title, " · ".join(sub_bits), watermark_text)
        left_m, top_m = 136, 102
        cell_w = max(44, (width - left_m - 44) // max(1, len(xs_items)))
        cell_h = max(28, (height - top_m - 90) // max(1, len(ys_items)))
        for ci, (xk, _) in enumerate(xs_items):
            parts.append(
                f'<text x="{left_m + ci * cell_w + cell_w // 2}" y="{top_m - 10}" '
                f'text-anchor="middle" font-size="11" fill="#334155">'
                f"{xml_escape(x_disp[xk])}</text>"
            )
        for ri, (yk, _) in enumerate(ys_items):
            ry = top_m + ri * cell_h
            parts.append(
                f'<text x="{left_m - 10}" y="{ry + cell_h // 2 + 4}" text-anchor="end" '
                f'font-size="11" fill="#334155">{xml_escape(y_disp[yk])}</text>'
            )
            for ci, (xk, _) in enumerate(xs_items):
                rx = left_m + ci * cell_w
                has_cell = (xk, yk) in grid
                v = grid.get((xk, yk))
                if v is not None:
                    alpha = 0.18 + 0.72 * ((v - lo) / span)
                    parts.append(
                        f'<rect x="{rx}" y="{ry}" width="{cell_w - 2}" height="{cell_h - 2}" '
                        f'rx="3" fill="#2563EB" fill-opacity="{alpha:.2f}"/>'
                    )
                    txt_color = "#FFFFFF" if alpha > 0.55 else "#0F172A"
                    parts.append(
                        f'<text x="{rx + cell_w // 2}" y="{ry + cell_h // 2 + 4}" '
                        f'text-anchor="middle" font-size="10.5" fill="{txt_color}">'
                        f"{_format_num_short(v)}</text>"
                    )
                else:
                    parts.append(
                        f'<rect x="{rx}" y="{ry}" width="{cell_w - 2}" height="{cell_h - 2}" '
                        'rx="3" fill="#F1F5F9" stroke="#CBD5E1" stroke-dasharray="3,2"/>'
                    )
                    if has_cell:
                        parts.append(
                            f'<text x="{rx + cell_w // 2}" y="{ry + cell_h // 2 + 4}" '
                            'text-anchor="middle" font-size="10" fill="#64748B">空</text>'
                        )
        parts.extend(_svg_footer(width, height, watermark_text, provenance_line))
        return "\n".join(parts)

    if chart_type in {"bar", "line", "area"} and x_field and measures:
        slice_rows = list(rows[:_MAX_SERIES_CATEGORIES])
        raw_x_items = [_dim_key_and_label(r.get(x_field)) for r in slice_rows]
        disp_x_map = _make_distinct_display_labels(raw_x_items, 12)
        labels = [disp_x_map[k] for k, _ in raw_x_items]

        active_measures = list(measures[:_MAX_CHART_SERIES])
        series_list: list[tuple[str, list[float | None]]] = []
        finite_vals: list[float] = []
        null_points = 0
        for m_col in active_measures:
            vals_s: list[float | None] = []
            for r in slice_rows:
                fv = _to_finite_float(r.get(m_col))
                if fv is None:
                    null_points += 1
                    vals_s.append(None)
                else:
                    finite_vals.append(fv)
                    vals_s.append(fv)
            series_list.append((m_col, vals_s))

        if not finite_vals:
            return _svg_notice_card(
                width=width,
                height=height,
                title=title,
                subtitle=f"共 {total_row_count:,} 行 · 度量全为空",
                headline="展示范围内度量列全为空值，无法绘制图表",
                detail="请核对筛选条件或查看原始明细表",
                watermark_text=watermark_text,
                provenance_line=provenance_line,
            )

        sub_bits = [f"共 {total_row_count:,} 行"]
        if total_row_count > len(slice_rows):
            sub_bits.append(f"展示前 {len(slice_rows)} 项")
        if spec.total_measures_count > len(active_measures):
            sub_bits.append(f"度量展示前 {len(active_measures)}/{spec.total_measures_count} 项")
        if null_points > 0:
            gap_desc = "已留空" if chart_type == "bar" else "已断开连线"
            sub_bits.append(f"含 {null_points} 处空值（{gap_desc}）")

        parts = _svg_header(width, height, title, " · ".join(sub_bits), watermark_text)

        min_v = min(0.0, min(finite_vals))
        max_v = max(0.0, max(finite_vals))
        if max_v <= min_v:
            max_v = min_v + 1.0
        span_v = max_v - min_v
        plot_l, plot_t, plot_r, plot_b = 88, 108, width - 40, height - 104
        plot_w = plot_r - plot_l
        plot_h = plot_b - plot_t

        for si, (s_name, _) in enumerate(series_list):
            lx = plot_l + si * 180
            color = _PALETTE[si % len(_PALETTE)]
            parts.append(f'<rect x="{lx}" y="80" width="12" height="12" rx="2" fill="{color}"/>')
            parts.append(
                f'<text x="{lx + 18}" y="90" font-size="11.5" fill="#334155">'
                f"{xml_escape(_truncate_label(s_name, 14))}</text>"
            )

        for tick_i in range(5):
            frac = tick_i / 4.0
            val = min_v + span_v * frac
            ty = plot_b - plot_h * frac
            parts.append(
                f'<line x1="{plot_l}" y1="{ty:.1f}" x2="{plot_r}" y2="{ty:.1f}" stroke="#E2E8F0" stroke-width="1"/>'
            )
            parts.append(
                f'<text x="{plot_l - 10}" y="{ty + 4:.1f}" text-anchor="end" '
                f'font-size="11" fill="#64748B">{_format_num_short(val)}</text>'
            )

        zero_y = plot_b - ((0.0 - min_v) / span_v) * plot_h
        parts.append(
            f'<line x1="{plot_l}" y1="{zero_y:.1f}" x2="{plot_r}" y2="{zero_y:.1f}" '
            'stroke="#94A3B8" stroke-width="1.2"/>'
        )

        n_cats = max(1, len(labels))
        group_w = plot_w / n_cats
        if chart_type == "bar":
            n_ser = max(1, len(series_list))
            bar_w = max(8.0, min(46.0, (group_w * 0.72) / n_ser))
            for ci, lbl in enumerate(labels):
                gx = plot_l + ci * group_w + (group_w - bar_w * n_ser) / 2.0
                for si, (_, vals_s) in enumerate(series_list):
                    v = vals_s[ci]
                    bx = gx + si * bar_w
                    bar_draw_w = max(4.0, bar_w - 2)
                    if v is None:
                        parts.append(
                            f'<line x1="{bx:.1f}" y1="{zero_y - 3:.1f}" '
                            f'x2="{bx + bar_draw_w:.1f}" y2="{zero_y - 3:.1f}" '
                            'stroke="#94A3B8" stroke-dasharray="3,2" stroke-width="1.4"/>'
                        )
                        parts.append(
                            f'<text x="{bx + bar_draw_w / 2:.1f}" y="{zero_y - 8:.1f}" '
                            'text-anchor="middle" font-size="9.5" fill="#94A3B8">空</text>'
                        )
                        continue
                    color = _PALETTE[si % len(_PALETTE)]
                    if v == 0.0:
                        parts.append(
                            f'<rect x="{bx:.1f}" y="{zero_y - 2:.1f}" width="{bar_draw_w:.1f}" '
                            f'height="2.0" fill="{color}" data-zero="true"/>'
                        )
                        if n_cats <= 10 and n_ser == 1:
                            parts.append(
                                f'<text x="{bx + bar_draw_w / 2:.1f}" y="{zero_y - 7:.1f}" '
                                'text-anchor="middle" font-size="10.5" fill="#1E293B">0</text>'
                            )
                        continue
                    vy = plot_b - ((v - min_v) / span_v) * plot_h
                    by = min(vy, zero_y)
                    bh = max(2.0, abs(zero_y - vy))
                    parts.append(
                        f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_draw_w:.1f}" '
                        f'height="{bh:.1f}" rx="3" fill="{color}"/>'
                    )
                    if n_cats <= 10 and n_ser == 1:
                        label_y = by - 6 if v >= 0 else by + bh + 12
                        parts.append(
                            f'<text x="{bx + bar_draw_w / 2:.1f}" y="{label_y:.1f}" '
                            f'text-anchor="middle" font-size="10.5" fill="#1E293B">'
                            f"{_format_num_short(v)}</text>"
                        )
                cx = plot_l + (ci + 0.5) * group_w
                parts.append(
                    f'<text x="{cx:.1f}" y="{plot_b + 20}" text-anchor="middle" '
                    f'font-size="11" fill="#334155">{xml_escape(lbl)}</text>'
                )
        else:
            for si, (_, vals_s) in enumerate(series_list):
                color = _PALETTE[si % len(_PALETTE)]
                segments: list[list[tuple[float, float]]] = []
                cur_seg: list[tuple[float, float]] = []
                for ci, v in enumerate(vals_s):
                    if v is None:
                        if cur_seg:
                            segments.append(cur_seg)
                            cur_seg = []
                        continue
                    px = plot_l + (ci + 0.5) * group_w
                    py = plot_b - ((v - min_v) / span_v) * plot_h
                    cur_seg.append((px, py))
                if cur_seg:
                    segments.append(cur_seg)

                for seg in segments:
                    if len(seg) >= 2:
                        poly_str = " ".join(f"{x:.1f},{y:.1f}" for x, y in seg)
                        if chart_type == "area":
                            area_str = f"{seg[0][0]:.1f},{zero_y:.1f} {poly_str} {seg[-1][0]:.1f},{zero_y:.1f}"
                            parts.append(f'<polygon points="{area_str}" fill="{color}" fill-opacity="0.16"/>')
                        parts.append(f'<polyline points="{poly_str}" fill="none" stroke="{color}" stroke-width="2.4"/>')
                    for px, py in seg:
                        parts.append(
                            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.5" fill="{color}" '
                            'stroke="#FFFFFF" stroke-width="1.2"/>'
                        )
            for ci, lbl in enumerate(labels):
                if n_cats <= 12 or ci % 2 == 0:
                    cx = plot_l + (ci + 0.5) * group_w
                    parts.append(
                        f'<text x="{cx:.1f}" y="{plot_b + 20}" text-anchor="middle" '
                        f'font-size="11" fill="#334155">{xml_escape(lbl)}</text>'
                    )
        parts.extend(_svg_footer(width, height, watermark_text, provenance_line))
        return "\n".join(parts)

    if chart_type == "boxplot" and measures:
        m_col = measures[0]
        grouped: dict[DimKey, list[float]] = {}
        grp_labels: dict[DimKey, str] = {}
        null_cnt = 0
        for r in rows:
            fv = _to_finite_float(r.get(m_col))
            if fv is None:
                null_cnt += 1
                continue
            if x_field:
                dk, dl = _dim_key_and_label(r.get(x_field))
            else:
                dk, dl = ("all", "全体样本"), m_col
            grp_labels.setdefault(dk, dl)
            grouped.setdefault(dk, []).append(fv)

        if not grouped:
            return _svg_notice_card(
                width=width,
                height=height,
                title=title,
                subtitle=f"共 {total_row_count:,} 行 · 度量全为空",
                headline=f"度量列「{m_col}」全为空值，无法绘制箱线图",
                detail="请核对筛选条件或查看明细表",
                watermark_text=watermark_text,
                provenance_line=provenance_line,
            )

        all_gkeys = list(grouped.keys())
        shown_gkeys = all_gkeys[:_MAX_BOXPLOT_GROUPS]
        disp_g = _make_distinct_display_labels([(k, grp_labels[k]) for k in shown_gkeys], 12)

        def _q(sorted_v: list[float], p: float) -> float:
            if len(sorted_v) == 1:
                return sorted_v[0]
            pos = p * (len(sorted_v) - 1)
            lo_i = math.floor(pos)
            hi_i = math.ceil(pos)
            frac = pos - lo_i
            return sorted_v[lo_i] + (sorted_v[hi_i] - sorted_v[lo_i]) * frac

        stats: list[tuple[str, float, float, float, float, float]] = []
        all_box_vals: list[float] = []
        for gk in shown_gkeys:
            sv = sorted(grouped[gk])
            s_min, s_q1, s_med, s_q3, s_max = sv[0], _q(sv, 0.25), _q(sv, 0.5), _q(sv, 0.75), sv[-1]
            stats.append((disp_g[gk], s_min, s_q1, s_med, s_q3, s_max))
            all_box_vals.extend((s_min, s_max))

        sub_bits = [f"共 {total_row_count:,} 行"]
        if total_row_count > len(rows):
            sub_bits.append(f"基于前 {len(rows):,} 行")
        if len(all_gkeys) > len(shown_gkeys):
            sub_bits.append(f"箱线图展示前 {len(shown_gkeys)}/{len(all_gkeys)} 组")
        if null_cnt > 0:
            sub_bits.append(f"不含 {null_cnt} 处空值")
        parts = _svg_header(width, height, title, " · ".join(sub_bits), watermark_text)

        lo_v, hi_v = min(all_box_vals), max(all_box_vals)
        if hi_v <= lo_v:
            hi_v = lo_v + 1.0
        span_b = hi_v - lo_v
        plot_l, plot_t, plot_r, plot_b = 88, 102, width - 44, height - 102
        plot_w, plot_h = plot_r - plot_l, plot_b - plot_t
        for ti in range(5):
            frac = ti / 4.0
            yv = lo_v + span_b * frac
            ty = plot_b - plot_h * frac
            parts.append(
                f'<line x1="{plot_l}" y1="{ty:.1f}" x2="{plot_r}" y2="{ty:.1f}" stroke="#E2E8F0" stroke-width="1"/>'
            )
            parts.append(
                f'<text x="{plot_l - 10}" y="{ty + 4:.1f}" text-anchor="end" '
                f'font-size="11" fill="#64748B">{_format_num_short(yv)}</text>'
            )

        slot_w = plot_w / max(1, len(stats))
        box_w = max(18.0, min(48.0, slot_w * 0.45))

        def _by(val: float) -> float:
            return plot_b - ((val - lo_v) / span_b) * plot_h

        for gi, (lbl, s_min, s_q1, s_med, s_q3, s_max) in enumerate(stats):
            cx = plot_l + (gi + 0.5) * slot_w
            y_min, y_q1, y_med, y_q3, y_max = _by(s_min), _by(s_q1), _by(s_med), _by(s_q3), _by(s_max)
            color = _PALETTE[gi % len(_PALETTE)]
            parts.append(
                f'<line x1="{cx:.1f}" y1="{y_max:.1f}" x2="{cx:.1f}" y2="{y_min:.1f}" '
                f'stroke="{color}" stroke-width="1.6"/>'
            )
            parts.append(
                f'<line x1="{cx - box_w * 0.35:.1f}" y1="{y_max:.1f}" '
                f'x2="{cx + box_w * 0.35:.1f}" y2="{y_max:.1f}" stroke="{color}" stroke-width="1.6"/>'
            )
            parts.append(
                f'<line x1="{cx - box_w * 0.35:.1f}" y1="{y_min:.1f}" '
                f'x2="{cx + box_w * 0.35:.1f}" y2="{y_min:.1f}" stroke="{color}" stroke-width="1.6"/>'
            )
            bh = max(2.0, y_q1 - y_q3)
            parts.append(
                f'<rect x="{cx - box_w / 2:.1f}" y="{y_q3:.1f}" width="{box_w:.1f}" height="{bh:.1f}" '
                f'rx="3" fill="{color}" fill-opacity="0.25" stroke="{color}" stroke-width="1.8"/>'
            )
            parts.append(
                f'<line x1="{cx - box_w / 2:.1f}" y1="{y_med:.1f}" '
                f'x2="{cx + box_w / 2:.1f}" y2="{y_med:.1f}" stroke="#0F172A" stroke-width="2.2"/>'
            )
            parts.append(
                f'<text x="{cx:.1f}" y="{plot_b + 20}" text-anchor="middle" '
                f'font-size="11" fill="#334155">{xml_escape(lbl)}</text>'
            )
        parts.extend(_svg_footer(width, height, watermark_text, provenance_line))
        return "\n".join(parts)

    # 兜底矢量摘要表格视图：按真实显示行列声明截断
    disp_cols = list(columns[:_MAX_SVG_TABLE_COLS])
    disp_rows = list(rows[:_MAX_SVG_TABLE_ROWS])
    row_trunc = total_row_count > len(disp_rows)
    col_trunc = len(columns) > len(disp_cols)
    if row_trunc or col_trunc:
        tbl_sub = (
            f"共 {total_row_count:,} 行 {len(columns)} 列 · "
            f"静态摘要表展示前 {len(disp_rows)} 行、前 {len(disp_cols)} 列"
        )
    else:
        tbl_sub = f"共 {total_row_count:,} 行 {len(columns)} 列 · 静态摘要表（完整展示）"

    parts = _svg_header(width, height, title, tbl_sub, watermark_text)
    left_x, top_y = 32, 92
    col_w = (width - 64) // max(1, len(disp_cols))
    row_h = 30
    parts.append(f'<rect x="{left_x}" y="{top_y}" width="{width - 64}" height="{row_h}" fill="#F1F5F9" rx="4"/>')
    for ci, col in enumerate(disp_cols):
        parts.append(
            f'<text x="{left_x + ci * col_w + 10}" y="{top_y + 20}" font-size="12" '
            f'font-weight="600" fill="#0F172A">{xml_escape(_truncate_label(col, 14))}</text>'
        )
    for ri, row in enumerate(disp_rows):
        ry = top_y + (ri + 1) * row_h
        if ri % 2 == 1:
            parts.append(f'<rect x="{left_x}" y="{ry}" width="{width - 64}" height="{row_h}" fill="#F8FAFC"/>')
        for ci, col in enumerate(disp_cols):
            raw_v = row.get(col)
            cell_txt = "空值" if raw_v is None else sanitize_xml_text(raw_v)
            parts.append(
                f'<text x="{left_x + ci * col_w + 10}" y="{ry + 20}" font-size="11.5" fill="#334155">'
                f"{xml_escape(_truncate_label(cell_txt, 16))}</text>"
            )

    parts.extend(_svg_footer(width, height, watermark_text, provenance_line))
    return "\n".join(parts)


def render_frame_svg_bytes(
    *,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
    chart_config: Mapping[str, Any] | None = None,
) -> bytes:
    """将分析节点结果渲染为确定性纯标准库 SVG 字节串（饼图基于全量分母，不因 head 截断失真）。"""
    canvas_name = str(evidence_payload.get("canvas_name") or "分析结果")
    node_id = str(evidence_payload.get("node_id") or "")
    title = str((chart_config or {}).get("title") or f"{canvas_name} · {node_id}")
    metric_def = evidence_payload.get("metric_definition") or {}
    dims_hint = list(metric_def.get("dimensions") or ()) if isinstance(metric_def, Mapping) else []
    meas_hint = list(metric_def.get("measures") or ()) if isinstance(metric_def, Mapping) else []

    if suppressed:
        rows: list[dict[str, Any]] = []
        total_rows = 0
    else:
        total_rows = frame.height
        req_type = str((chart_config or {}).get("chart_type") or "").strip().lower()
        if req_type == "pie":
            # 饼图需要全量行以计算准确分母；超大规模时仅传递不失真的全量行或交由校验拦截
            rows = frame.to_dicts() if frame.height <= 20_000 else frame.head(20_000).to_dicts()
        elif req_type in {"heatmap", "boxplot"}:
            rows = frame.head(_MAX_HEATMAP_SCAN_ROWS).to_dicts()
        else:
            rows = frame.head(_MAX_SCATTER_POINTS).to_dicts()

    ts_text = exports_service.format_export_datetime(exported_at)
    sha = str(evidence_payload.get("result_sha256") or "")
    prov = f"导出编号：{export_id} · 导出时间：{ts_text} · SHA-256：{sha}"
    svg_str = render_rows_to_svg(
        title=title,
        columns=list(frame.columns),
        rows=rows,
        total_row_count=total_rows,
        suppressed=suppressed,
        watermark_text=watermark_text,
        provenance_line=prov,
        chart_config=chart_config,
        dimensions_hint=dims_hint,
        measures_hint=meas_hint,
    )
    return svg_str.encode("utf-8")


def wrap_svg_for_offline_png_html(svg_str: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN"><head><meta charset="utf-8">\n'
        f"{OFFLINE_RENDER_CSP_META}\n"
        "<style>html,body{margin:0;padding:0;background:#FFFFFF;overflow:hidden;}</style>\n"
        f"</head><body>{svg_str}</body></html>"
    )


def inject_offline_pdf_print_shell(html_bytes: bytes, *, inline_svg_markup: str | None = None) -> str:
    """为语义 HTML 注入严格离线 CSP 与 A4 打印分页样式，供独立 renderer 服务打印 PDF。"""
    raw_html = html_bytes.decode("utf-8")
    print_css = (
        "<style>"
        "@page{size:A4;margin:14mm;@bottom-right{content:'第 ' counter(page) ' 页 / 共 ' counter(pages) ' 页';"
        f"font-family:{CHINESE_FONT_STACK};font-size:9px;color:#64748B;}}}}"
        f"body{{font-family:{CHINESE_FONT_STACK};font-variant-numeric:tabular-nums;}}"
        "thead{display:table-header-group;} tr,section,.block-card{break-inside:avoid;}"
        ".svg-visual-wrap{margin:14px 0;text-align:center;} "
        ".svg-visual-wrap svg{max-width:100%;height:auto;}</style>"
    )
    head_inject = f"{OFFLINE_RENDER_CSP_META}\n{print_css}\n"
    if "</head>" in raw_html:
        raw_html = raw_html.replace("</head>", f"{head_inject}</head>", 1)
    else:
        raw_html = (
            f"<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            f"{head_inject}</head><body>{raw_html}</body></html>"
        )
    if inline_svg_markup and "<h1>" in raw_html:
        idx = raw_html.find("</h1>")
        if idx != -1:
            insert_at = idx + len("</h1>")
            raw_html = (
                f"{raw_html[:insert_at]}\n"
                f'<div class="svg-visual-wrap">{inline_svg_markup}</div>\n'
                f"{raw_html[insert_at:]}"
            )
    return raw_html


async def render_frame_png_bytes(
    *,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
    settings: Settings | None,
    chart_config: Mapping[str, Any] | None = None,
) -> bytes:
    """生成严格离线 CSP HTML 封装的矢量图并经独立隔离渲染服务输出高分 PNG。"""
    svg_str = render_frame_svg_bytes(
        frame=frame,
        suppressed=suppressed,
        watermark_text=watermark_text,
        export_id=export_id,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
        chart_config=chart_config,
    ).decode("utf-8")
    offline_html = wrap_svg_for_offline_png_html(svg_str)
    return await render_html_via_isolated_renderer(
        html_doc=offline_html,
        mode="png",
        settings=settings,
        width=960,
        height=540,
        device_scale_factor=2.0,
    )


async def render_frame_pdf_bytes(
    *,
    html_bytes: bytes,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
    settings: Settings | None,
    chart_config: Mapping[str, Any] | None = None,
) -> bytes:
    """将分析节点语义 HTML + 内嵌静态 SVG 图经独立隔离渲染服务打印为矢量 PDF。"""
    svg_str = render_frame_svg_bytes(
        frame=frame,
        suppressed=suppressed,
        watermark_text=watermark_text,
        export_id=export_id,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
        chart_config=chart_config,
    ).decode("utf-8")
    pdf_html = inject_offline_pdf_print_shell(html_bytes, inline_svg_markup=svg_str)
    return await render_html_via_isolated_renderer(
        html_doc=pdf_html,
        mode="pdf",
        settings=settings,
        width=960,
        height=1358,
        device_scale_factor=2.0,
    )


async def render_report_pdf_bytes(
    *,
    report_html_bytes: bytes,
    frozen_blocks: Sequence[Mapping[str, Any]],
    watermark_text: str,
    snapshot_sha256: str,
    settings: Settings | None,
) -> bytes:
    """将静态报告语义 HTML（含受控图片、品牌页眉、图块内嵌 SVG 与完整复核依据）渲染为矢量 PDF。"""
    raw_html = report_html_bytes.decode("utf-8")
    svg_snippets: list[str] = []
    for idx, block in enumerate(frozen_blocks, start=1):
        if str(block.get("block_type")) != "canvas_chart":
            continue
        b_title = str(block.get("title") or f"图表 {idx}")
        b_suppressed = bool(block.get("suppressed") or str(block.get("status")) == "suppressed")
        cols = list((block.get("columns") or {}).keys())
        rows = list(block.get("rows") or [])
        if not cols and rows and isinstance(rows[0], Mapping):
            cols = [str(k) for k in rows[0]]
        metric_def = block.get("metric_definition")
        dims_hint = list(metric_def.get("dimensions") or ()) if isinstance(metric_def, Mapping) else []
        meas_hint = list(metric_def.get("measures") or ()) if isinstance(metric_def, Mapping) else []
        b_svg = render_rows_to_svg(
            title=b_title,
            columns=cols,
            rows=[r for r in rows if isinstance(r, Mapping)],
            total_row_count=max(int(block.get("row_count") or 0), len(rows)),
            suppressed=b_suppressed,
            watermark_text=watermark_text,
            provenance_line=f"快照摘要：{snapshot_sha256}",
            chart_config=block.get("chart_config") if isinstance(block.get("chart_config"), Mapping) else None,
            dimensions_hint=dims_hint,
            measures_hint=meas_hint,
            width=820,
            height=420,
        )
        svg_snippets.append(f'<div class="svg-visual-wrap">{b_svg}</div>')

    if svg_snippets and "<h2>冻结复核依据</h2>" in raw_html:
        charts_section = (
            '<section class="block-card"><h2>静态图表可视化汇总</h2>' + "\n".join(svg_snippets) + "</section>\n"
        )
        raw_html = raw_html.replace("<h2>冻结复核依据</h2>", f"{charts_section}<h2>冻结复核依据</h2>", 1)

    pdf_html = inject_offline_pdf_print_shell(raw_html.encode("utf-8"))
    return await render_html_via_isolated_renderer(
        html_doc=pdf_html,
        mode="pdf",
        settings=settings,
        width=960,
        height=1358,
        device_scale_factor=2.0,
    )


# ---------------------------------------------------------------------------
# 可编辑 Word（.docx）渲染器
# ---------------------------------------------------------------------------


def _apply_docx_chinese_font(document: DocxDocument) -> None:
    normal_style = document.styles["Normal"]
    normal_style.font.name = OFFICE_CHINESE_FONT
    normal_style.font.size = DocxPt(10.5)
    rpr = normal_style.element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    rfonts.set(qn("w:ascii"), OFFICE_CHINESE_FONT)
    rfonts.set(qn("w:hAnsi"), OFFICE_CHINESE_FONT)
    rfonts.set(qn("w:eastAsia"), OFFICE_CHINESE_FONT)


def _append_docx_field(paragraph: DocxParagraph, field_name: str) -> None:
    """向 Word 段落插入标准 OOXML 动态域（如 PAGE / NUMPAGES），在 Word/LibreOffice 中显示真实页码。"""
    run_begin = paragraph.add_run()
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    run_begin._r.append(fld_begin)

    run_instr = paragraph.add_run()
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = f" {field_name} "
    run_instr._r.append(instr)

    run_sep = paragraph.add_run()
    fld_sep = OxmlElement("w:fldChar")
    fld_sep.set(qn("w:fldCharType"), "separate")
    run_sep._r.append(fld_sep)

    run_end = paragraph.add_run()
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    run_end._r.append(fld_end)


def _set_docx_footer_with_page_numbers(document: DocxDocument, left_text: str) -> None:
    footer_p = document.sections[0].footer.paragraphs[0]
    footer_p.text = ""
    r_left = footer_p.add_run(f"{sanitize_xml_text(left_text)} ｜ 第 ")
    r_left.font.size = DocxPt(8.5)
    _append_docx_field(footer_p, "PAGE")
    r_mid = footer_p.add_run(" 页 / 共 ")
    r_mid.font.size = DocxPt(8.5)
    _append_docx_field(footer_p, "NUMPAGES")
    r_end = footer_p.add_run(" 页")
    r_end.font.size = DocxPt(8.5)


def _shade_docx_cell(cell: DocxCell, fill_hex: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex.lstrip("#")}"/>')
    tc_pr.append(shd)


def _add_docx_table(
    document: DocxDocument,
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> None:
    if not headers:
        return
    table = document.add_table(rows=1 + len(rows), cols=len(headers))
    table.style = "Table Grid"
    for ci, h_text in enumerate(headers):
        cell = table.rows[0].cells[ci]
        cell.text = sanitize_xml_text(h_text)
        _shade_docx_cell(cell, "F1F5F9")
        for p in cell.paragraphs:
            for run in p.runs:
                run.bold = True
                run.font.size = DocxPt(9.5)
    for ri, row in enumerate(rows, start=1):
        for ci, val in enumerate(row):
            cell = table.rows[ri].cells[ci]
            cell.text = sanitize_xml_text(val)
            for p in cell.paragraphs:
                for run in p.runs:
                    run.font.size = DocxPt(9.0)


def _add_docx_picture_fit(
    document: DocxDocument,
    raw_bytes: bytes,
    *,
    max_width_in: float = 5.9,
    max_height_in: float = 4.2,
) -> None:
    norm_bytes, w, h = _normalize_image_for_office(raw_bytes)
    aspect = w / max(1, h)
    target_w = max_width_in
    target_h = target_w / aspect
    if target_h > max_height_in:
        target_h = max_height_in
        target_w = target_h * aspect
    document.add_picture(io.BytesIO(norm_bytes), width=DocxInches(target_w))


def _add_docx_notice(document: DocxDocument, label: str, message: str) -> None:
    p = document.add_paragraph()
    r1 = p.add_run(f"【{sanitize_xml_text(label)}】")
    r1.bold = True
    r1.font.color.rgb = DocxRGBColor(0x92, 0x40, 0x0E)
    r2 = p.add_run(sanitize_xml_text(message))
    r2.font.color.rgb = DocxRGBColor(0x78, 0x35, 0x0F)


async def render_frame_docx_bytes(
    *,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
    settings: Settings | None,
    chart_config: Mapping[str, Any] | None = None,
    embed_visual_png: bool = True,
) -> bytes:
    """将分析节点结果生成真实可编辑 Word（.docx）文档（含页眉水印、动态页码、截断说明与复核依据）。"""
    document = docx.Document()
    _apply_docx_chinese_font(document)

    section = document.sections[0]
    section.header.paragraphs[0].text = sanitize_xml_text(watermark_text)
    _set_docx_footer_with_page_numbers(
        document,
        f"导出编号：{export_id} · 结果摘要：{evidence_payload.get('result_sha256', '')}",
    )

    canvas_name = str(evidence_payload.get("canvas_name") or "分析结果")
    node_id = str(evidence_payload.get("node_id") or "")
    exported_ts = exports_service.format_export_datetime(exported_at)

    document.add_heading(sanitize_xml_text(f"{canvas_name}（节点 {node_id}）"), level=1)
    document.add_paragraph(
        sanitize_xml_text(
            f"画布版本：v{evidence_payload.get('canvas_version', '')} · 导出时间：{exported_ts} · "
            f"有效行数：{0 if suppressed else frame.height:,}"
        )
    )

    if suppressed:
        _add_docx_notice(
            document,
            "小样本保护",
            "该分析结果已触发最小分组样本数保护，数值与业务明细均以「—」隐藏。",
        )
    else:
        if embed_visual_png and frame.height > 0:
            png_bytes = await render_frame_png_bytes(
                frame=frame,
                suppressed=False,
                watermark_text=watermark_text,
                export_id=export_id,
                evidence_payload=evidence_payload,
                exported_at=exported_at,
                settings=settings,
                chart_config=chart_config,
            )
            document.add_heading("可视化图表", level=2)
            _add_docx_picture_fit(document, png_bytes)

        document.add_heading("分析结果明细", level=2)
        all_cols = list(frame.columns)
        shown_cols = all_cols[:_MAX_DOCUMENT_TABLE_COLS]
        preview_rows = frame.head(_MAX_DOCUMENT_TABLE_ROWS).to_dicts()
        if frame.height > len(preview_rows) or len(all_cols) > len(shown_cols):
            _add_docx_notice(
                document,
                "表格截断说明",
                f"总结果共 {frame.height:,} 行 {len(all_cols)} 列，"
                f"Word 文档预览展示前 {len(preview_rows)} 行、前 {len(shown_cols)} 列；"
                "完整数据请下载 Excel/CSV/Parquet。",
            )
        _add_docx_table(
            document,
            shown_cols,
            [[sanitize_xml_text(r.get(c)) for c in shown_cols] for r in preview_rows],
        )

    document.add_heading("复核依据", level=2)
    ev_rows = [
        ("导出编号", str(export_id)),
        ("导出格式", "docx"),
        ("画布编号", str(evidence_payload.get("canvas_id") or "")),
        ("画布版本", str(evidence_payload.get("canvas_version") or "")),
        ("目标节点与端口", f"{node_id} / {evidence_payload.get('port', '')}"),
        ("运行编号", str(evidence_payload.get("run_id") or "")),
        ("结果 SHA-256", str(evidence_payload.get("result_sha256") or "")),
        ("计划 SHA-256", str(evidence_payload.get("plan_sha256") or "")),
        ("小样本保护", "是" if suppressed else "否"),
        ("导出时间", exported_ts),
        (
            "规则与配置版本",
            json.dumps(evidence_payload.get("rule_versions") or {}, ensure_ascii=False, sort_keys=True),
        ),
    ]
    for idx, src in enumerate(evidence_payload.get("sources") or [], start=1):
        if isinstance(src, Mapping):
            compact = {
                "dataset_id": src.get("dataset_id"),
                "name": src.get("name"),
                "version": src.get("version"),
                "input_version": src.get("input_version"),
                "row_scope_mode": src.get("row_scope_mode"),
            }
            ev_rows.append((f"来源数据集 {idx}", json.dumps(compact, ensure_ascii=False, sort_keys=True)))
    _add_docx_table(document, ["复核项目", "复核取值"], ev_rows)

    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


async def render_report_docx_bytes(
    *,
    report_id: UUID,
    title: str,
    publish_version: int,
    publish_note: str | None,
    snapshot_sha256: str,
    published_at: datetime,
    watermark_text: str,
    frozen_blocks: Sequence[Mapping[str, Any]],
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
    embedded_images: Mapping[str, tuple[str, bytes]] | None,
    settings: Settings | None,
) -> bytes:
    """将不可变静态报告快照生成真实可编辑 Word（.docx）文档。"""
    document = docx.Document()
    _apply_docx_chinese_font(document)

    img_map = embedded_images or {}
    raw_brand = evidence_payload.get("brand_style")
    brand_style = raw_brand if isinstance(raw_brand, Mapping) else None
    published_ts = exports_service.format_export_datetime(published_at)
    exported_ts = exports_service.format_export_datetime(exported_at)

    section = document.sections[0]
    header_parts = [watermark_text]
    if brand_style and brand_style.get("header_title"):
        header_parts.insert(0, str(brand_style["header_title"]))
    section.header.paragraphs[0].text = sanitize_xml_text(" ｜ ".join(header_parts))
    footer_text = str(brand_style.get("footer_text")) if (brand_style and brand_style.get("footer_text")) else ""
    footer_left = f"{footer_text} ｜ 快照摘要：{snapshot_sha256}" if footer_text else f"快照摘要：{snapshot_sha256}"
    _set_docx_footer_with_page_numbers(document, footer_left)

    if brand_style and brand_style.get("logo_file_id"):
        logo_key = f"brand_logo:{brand_style['logo_file_id']}"
        if logo_key in img_map:
            _add_docx_picture_fit(document, img_map[logo_key][1], max_width_in=1.6, max_height_in=0.7)

    document.add_heading(sanitize_xml_text(f"{title}（静态发布 v{publish_version}）"), level=1)
    document.add_paragraph(
        sanitize_xml_text(f"发布时间：{published_ts} · 导出时间：{exported_ts} · 快照 SHA-256：{snapshot_sha256}")
    )
    if publish_note:
        _add_docx_notice(document, "发布说明", publish_note)

    for idx, block in enumerate(frozen_blocks, start=1):
        b_title = str(block.get("title") or f"内容块 {idx}")
        b_type = str(block.get("block_type") or "text")
        b_status = str(block.get("status") or "ok")
        b_suppressed = bool(block.get("suppressed") or b_status == "suppressed")
        document.add_heading(sanitize_xml_text(b_title), level=2)

        if b_type == "image":
            img_fid = str(block.get("image_file_id") or "").lower()
            if img_fid and img_fid in img_map:
                _add_docx_picture_fit(document, img_map[img_fid][1])
                if block.get("image_caption"):
                    document.add_paragraph(sanitize_xml_text(f"图注：{block['image_caption']}"))
            else:
                _add_docx_notice(document, "受控图片", f"图片文件编号：{img_fid}")
            continue

        if b_type == "ai_conclusion":
            cat = block.get("conclusion_category")
            if cat:
                cat_label = _CONCLUSION_CATEGORY_LABELS.get(str(cat), str(cat))
                document.add_paragraph(sanitize_xml_text(f"结论分类：{cat_label}"))
            if b_status == "unverified":
                _add_docx_notice(
                    document,
                    "隔离提示",
                    str(block.get("message") or "人工手填未绑定计算依据"),
                )
            else:
                raw_ev = (block.get("metric_definition") or {}).get("conclusion_evidence")
                manual_notice = (
                    str(raw_ev.get("notice"))
                    if isinstance(raw_ev, Mapping) and raw_ev.get("notice")
                    else str(
                        block.get("message")
                        or "以下结论正文为人工编辑文本，所附画布节点计算结果为参考依据，请独立核对。"
                    )
                )
                _add_docx_notice(document, "人工手填说明", manual_notice)

        if block.get("content"):
            raw_content = str(block["content"])
            if b_type == "text":
                pos = 0
                for match in _INLINE_FIGURE_IMG_RE.finditer(raw_content):
                    before = raw_content[pos : match.start()].strip()
                    if before:
                        document.add_paragraph(sanitize_xml_text(before))
                    fid = (match.group(1) or match.group(3) or "").lower()
                    alt = (match.group(2) or match.group(4) or "报告插图").strip() or "报告插图"
                    if fid in img_map:
                        _add_docx_picture_fit(document, img_map[fid][1])
                        document.add_paragraph(sanitize_xml_text(alt))
                    pos = match.end()
                tail = raw_content[pos:].strip()
                if tail:
                    document.add_paragraph(sanitize_xml_text(tail))
            else:
                document.add_paragraph(sanitize_xml_text(raw_content))

        if block.get("evidence_note"):
            document.add_paragraph(sanitize_xml_text(f"口径与局限说明：{block['evidence_note']}"))

        if b_suppressed:
            _add_docx_notice(document, "小样本保护", "该块已触发最小分组样本数保护，数值已以「—」隐藏。")
        else:
            raw_rows = [r for r in (block.get("rows") or []) if isinstance(r, Mapping)]
            cols = list((block.get("columns") or {}).keys())
            if not cols and raw_rows:
                cols = [str(k) for k in raw_rows[0]]
            total_block_rows = max(int(block.get("row_count") or 0), len(raw_rows))
            metric_def = block.get("metric_definition")
            dims_hint = list(metric_def.get("dimensions") or ()) if isinstance(metric_def, Mapping) else []
            meas_hint = list(metric_def.get("measures") or ()) if isinstance(metric_def, Mapping) else []
            if b_type == "canvas_chart" and cols and raw_rows:
                chart_svg = render_rows_to_svg(
                    title=b_title,
                    columns=cols,
                    rows=raw_rows,
                    total_row_count=total_block_rows,
                    suppressed=False,
                    watermark_text=watermark_text,
                    provenance_line=f"快照摘要：{snapshot_sha256}",
                    chart_config=(
                        block.get("chart_config") if isinstance(block.get("chart_config"), Mapping) else None
                    ),
                    dimensions_hint=dims_hint,
                    measures_hint=meas_hint,
                )
                png_chart = await render_html_via_isolated_renderer(
                    html_doc=wrap_svg_for_offline_png_html(chart_svg),
                    mode="png",
                    settings=settings,
                    width=960,
                    height=540,
                    device_scale_factor=2.0,
                )
                _add_docx_picture_fit(document, png_chart)
            if cols and raw_rows:
                shown_cols = cols[:_MAX_DOCUMENT_TABLE_COLS]
                shown_rows = raw_rows[:_MAX_DOCUMENT_TABLE_ROWS]
                if total_block_rows > len(shown_rows) or len(cols) > len(shown_cols):
                    _add_docx_notice(
                        document,
                        "表格截断说明",
                        f"该块共 {total_block_rows:,} 行 {len(cols)} 列，"
                        f"Word 展示前 {len(shown_rows)} 行、前 {len(shown_cols)} 列；"
                        "完整明细请下载原始导出文件。",
                    )
                _add_docx_table(
                    document,
                    shown_cols,
                    [[sanitize_xml_text(r.get(c)) for c in shown_cols] for r in shown_rows],
                )

        if block.get("canvas_id"):
            document.add_paragraph(
                sanitize_xml_text(
                    f"追溯来源：画布 {block.get('canvas_id')}（v{block.get('canvas_version', '')}）· "
                    f"节点 {block.get('node_id', '')} · 结果摘要 {block.get('result_sha256') or ''}"
                )
            )

    document.add_heading("冻结复核依据", level=2)
    ev_rows: list[tuple[str, str]] = [
        ("报告编号", str(report_id)),
        ("发布版本", f"v{publish_version}"),
        ("快照 SHA-256", snapshot_sha256),
        ("发布时间", published_ts),
        ("导出时间", exported_ts),
        (
            "规则与配置版本",
            json.dumps(evidence_payload.get("rule_versions") or {}, ensure_ascii=False, sort_keys=True),
        ),
    ]
    for idx, src in enumerate(evidence_payload.get("sources") or [], start=1):
        if isinstance(src, Mapping):
            ev_rows.append((f"来源证据 {idx}", json.dumps(dict(src), ensure_ascii=False, sort_keys=True)))
    for idx, img_ev in enumerate(evidence_payload.get("images") or [], start=1):
        if isinstance(img_ev, Mapping):
            ev_rows.append((f"受控图片证据 {idx}", json.dumps(dict(img_ev), ensure_ascii=False, sort_keys=True)))
    _add_docx_table(document, ["复核项目", "复核取值"], ev_rows)

    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 可编辑 PowerPoint（.pptx）渲染器
# ---------------------------------------------------------------------------


def _new_widescreen_presentation() -> PptxPresentation:
    prs = pptx.Presentation()
    prs.slide_width = PptxInches(13.333)
    prs.slide_height = PptxInches(7.5)
    return prs


def _stamp_ppt_page_numbers(prs: PptxPresentation) -> None:
    """在全部幻灯片统一落真实页码「第 N / M 页」（含封面与末页）。"""
    total = len(prs.slides)
    for idx, slide in enumerate(prs.slides, start=1):
        pg_box = slide.shapes.add_textbox(PptxInches(11.3), PptxInches(7.02), PptxInches(1.5), PptxInches(0.35))
        pp = pg_box.text_frame.paragraphs[0]
        pp.text = f"第 {idx} / {total} 页"
        pp.font.name = OFFICE_CHINESE_FONT
        pp.font.size = PptxPt(9.5)
        pp.font.color.rgb = PptxRGBColor(0x64, 0x74, 0x8B)


def _add_ppt_slide_chrome(
    slide: PptxSlide,
    *,
    title: str,
    watermark_text: str,
    accent_hex: str = "#1D4ED8",
) -> None:
    r, g, b = _hex_to_rgb_tuple(accent_hex)
    bar = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, PptxInches(0), PptxInches(0), PptxInches(13.333), PptxInches(0.12)
    )
    bar.fill.solid()
    bar.fill.fore_color.rgb = PptxRGBColor(r, g, b)
    bar.line.fill.background()

    title_box = slide.shapes.add_textbox(PptxInches(0.6), PptxInches(0.32), PptxInches(12.1), PptxInches(0.65))
    tf = title_box.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = sanitize_xml_text(title)
    p.font.name = OFFICE_CHINESE_FONT
    p.font.size = PptxPt(22)
    p.font.bold = True
    p.font.color.rgb = PptxRGBColor(0x0F, 0x17, 0x2A)

    wm_box = slide.shapes.add_textbox(PptxInches(0.6), PptxInches(7.02), PptxInches(10.5), PptxInches(0.35))
    wp = wm_box.text_frame.paragraphs[0]
    wp.text = sanitize_xml_text(_truncate_label(watermark_text, 90))
    wp.font.name = OFFICE_CHINESE_FONT
    wp.font.size = PptxPt(9.5)
    wp.font.color.rgb = PptxRGBColor(0x64, 0x74, 0x8B)


def _add_ppt_picture_fit(
    slide: PptxSlide,
    raw_bytes: bytes,
    *,
    left_in: float,
    top_in: float,
    max_w_in: float,
    max_h_in: float,
) -> None:
    norm_bytes, w, h = _normalize_image_for_office(raw_bytes)
    aspect = w / max(1, h)
    target_w = max_w_in
    target_h = target_w / aspect
    if target_h > max_h_in:
        target_h = max_h_in
        target_w = target_h * aspect
    offset_x = left_in + (max_w_in - target_w) / 2.0
    offset_y = top_in + (max_h_in - target_h) / 2.0
    slide.shapes.add_picture(
        io.BytesIO(norm_bytes),
        PptxInches(offset_x),
        PptxInches(offset_y),
        width=PptxInches(target_w),
        height=PptxInches(target_h),
    )


def _add_ppt_truncation_banner(slide: PptxSlide, message: str, *, top_in: float = 6.55) -> None:
    box = slide.shapes.add_textbox(PptxInches(0.6), PptxInches(top_in), PptxInches(12.1), PptxInches(0.4))
    tf = box.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = sanitize_xml_text(f"【截断说明】{message}")
    p.font.name = OFFICE_CHINESE_FONT
    p.font.size = PptxPt(10)
    p.font.bold = True
    p.font.color.rgb = PptxRGBColor(0x92, 0x40, 0x0E)


def _add_ppt_table(
    slide: PptxSlide,
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    total_row_count: int | None = None,
    total_col_count: int | None = None,
    left_in: float = 0.6,
    top_in: float = 1.15,
    width_in: float = 12.1,
    height_in: float = 5.2,
    max_cell_chars: int = 28,
) -> None:
    all_cols_len = total_col_count if total_col_count is not None else len(headers)
    all_rows_len = total_row_count if total_row_count is not None else len(rows)
    cols = list(headers[:_MAX_PPT_TABLE_COLS])
    shown_rows = list(rows[:_MAX_PPT_TABLE_ROWS])
    if not cols:
        return
    table_shape = slide.shapes.add_table(
        1 + len(shown_rows),
        len(cols),
        PptxInches(left_in),
        PptxInches(top_in),
        PptxInches(width_in),
        PptxInches(min(height_in, 0.42 * (1 + len(shown_rows)))),
    )
    tbl = table_shape.table
    for ci, h_text in enumerate(cols):
        cell = tbl.cell(0, ci)
        cell.text = sanitize_xml_text(_truncate_label(h_text, 24))
        cell.fill.solid()
        cell.fill.fore_color.rgb = PptxRGBColor(0xF1, 0xF5, 0xF9)
        for p in cell.text_frame.paragraphs:
            p.font.name = OFFICE_CHINESE_FONT
            p.font.size = PptxPt(11)
            p.font.bold = True
            p.font.color.rgb = PptxRGBColor(0x0F, 0x17, 0x2A)
    for ri, r_vals in enumerate(shown_rows, start=1):
        for ci in range(len(cols)):
            cell = tbl.cell(ri, ci)
            val = r_vals[ci] if ci < len(r_vals) else ""
            cell.text = sanitize_xml_text(_truncate_label(val, max_cell_chars))
            for p in cell.text_frame.paragraphs:
                p.font.name = OFFICE_CHINESE_FONT
                p.font.size = PptxPt(10)
                p.font.color.rgb = PptxRGBColor(0x1E, 0x29, 0x3B)

    if all_rows_len > len(shown_rows) or all_cols_len > len(cols):
        _add_ppt_truncation_banner(
            slide,
            f"表格共 {all_rows_len:,} 行 {all_cols_len} 列，"
            f"本页展示前 {len(shown_rows)} 行、前 {len(cols)} 列；完整明细请下载 Excel/CSV/Parquet。",
        )


def _add_ppt_cover(
    prs: PptxPresentation,
    *,
    title: str,
    subtitle: str,
    watermark_text: str,
    accent_hex: str = "#1D4ED8",
    logo_bytes: bytes | None = None,
) -> None:
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    r, g, b = _hex_to_rgb_tuple(accent_hex)
    side = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, PptxInches(0), PptxInches(0), PptxInches(0.35), PptxInches(7.5))
    side.fill.solid()
    side.fill.fore_color.rgb = PptxRGBColor(r, g, b)
    side.line.fill.background()

    if logo_bytes is not None:
        _add_ppt_picture_fit(slide, logo_bytes, left_in=0.85, top_in=0.75, max_w_in=2.2, max_h_in=0.9)

    title_box = slide.shapes.add_textbox(PptxInches(0.85), PptxInches(2.3), PptxInches(11.6), PptxInches(1.6))
    tf = title_box.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = sanitize_xml_text(title)
    p.font.name = OFFICE_CHINESE_FONT
    p.font.size = PptxPt(34)
    p.font.bold = True
    p.font.color.rgb = PptxRGBColor(0x0F, 0x17, 0x2A)

    sub_box = slide.shapes.add_textbox(PptxInches(0.85), PptxInches(4.05), PptxInches(11.6), PptxInches(1.2))
    stf = sub_box.text_frame
    stf.word_wrap = True
    sp = stf.paragraphs[0]
    sp.text = sanitize_xml_text(subtitle)
    sp.font.name = OFFICE_CHINESE_FONT
    sp.font.size = PptxPt(15)
    sp.font.color.rgb = PptxRGBColor(0x47, 0x55, 0x69)

    wm_box = slide.shapes.add_textbox(PptxInches(0.85), PptxInches(7.02), PptxInches(10.2), PptxInches(0.35))
    wp = wm_box.text_frame.paragraphs[0]
    wp.text = sanitize_xml_text(watermark_text)
    wp.font.name = OFFICE_CHINESE_FONT
    wp.font.size = PptxPt(10)
    wp.font.color.rgb = PptxRGBColor(0x64, 0x74, 0x8B)


async def render_frame_pptx_bytes(
    *,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
    settings: Settings | None,
    chart_config: Mapping[str, Any] | None = None,
) -> bytes:
    """将分析节点结果生成 16:9 可编辑 PowerPoint（.pptx）汇报文件。"""
    prs = _new_widescreen_presentation()
    canvas_name = str(evidence_payload.get("canvas_name") or "分析结果")
    node_id = str(evidence_payload.get("node_id") or "")
    exported_ts = exports_service.format_export_datetime(exported_at)
    effective_rows = 0 if suppressed else frame.height

    _add_ppt_cover(
        prs,
        title=f"{canvas_name} · {node_id}",
        subtitle=(
            f"画布版本 v{evidence_payload.get('canvas_version', '')} ｜ "
            f"导出时间：{exported_ts} ｜ 有效行数：{effective_rows:,}"
        ),
        watermark_text=watermark_text,
    )

    if suppressed:
        s_prot = prs.slides.add_slide(prs.slide_layouts[6])
        _add_ppt_slide_chrome(s_prot, title="小样本保护提示", watermark_text=watermark_text)
        box = s_prot.shapes.add_textbox(PptxInches(1.2), PptxInches(2.4), PptxInches(10.9), PptxInches(2.2))
        p = box.text_frame.paragraphs[0]
        p.text = "—  该分析结果已触发最小分组样本数保护，数值与业务明细已按规范隐藏。"
        p.font.name = OFFICE_CHINESE_FONT
        p.font.size = PptxPt(20)
        p.font.bold = True
        p.font.color.rgb = PptxRGBColor(0x92, 0x40, 0x0E)
    else:
        if frame.height > 0:
            png_bytes = await render_frame_png_bytes(
                frame=frame,
                suppressed=False,
                watermark_text=watermark_text,
                export_id=export_id,
                evidence_payload=evidence_payload,
                exported_at=exported_at,
                settings=settings,
                chart_config=chart_config,
            )
            s_chart = prs.slides.add_slide(prs.slide_layouts[6])
            _add_ppt_slide_chrome(s_chart, title="核心可视化视图", watermark_text=watermark_text)
            _add_ppt_picture_fit(s_chart, png_bytes, left_in=0.7, top_in=1.1, max_w_in=11.9, max_h_in=5.65)

        s_tbl = prs.slides.add_slide(prs.slide_layouts[6])
        all_cols = list(frame.columns)
        shown_cols = all_cols[:_MAX_PPT_TABLE_COLS]
        rows_preview = frame.head(_MAX_PPT_TABLE_ROWS).to_dicts()
        _add_ppt_slide_chrome(
            s_tbl,
            title=(
                f"结果数据摘要（前 {len(rows_preview)}/{frame.height:,} 行 · 前 {len(shown_cols)}/{len(all_cols)} 列）"
            ),
            watermark_text=watermark_text,
        )
        _add_ppt_table(
            s_tbl,
            shown_cols,
            [[sanitize_xml_text(r.get(c)) for c in shown_cols] for r in rows_preview],
            total_row_count=frame.height,
            total_col_count=len(all_cols),
        )

    s_ev = prs.slides.add_slide(prs.slide_layouts[6])
    _add_ppt_slide_chrome(s_ev, title="复核依据与追溯信息", watermark_text=watermark_text)
    ev_rows = [
        ["导出编号", str(export_id)],
        ["导出格式", "pptx"],
        [
            "画布编号 / 版本",
            f"{evidence_payload.get('canvas_id', '')} / v{evidence_payload.get('canvas_version', '')}",
        ],
        ["节点与端口", f"{node_id} / {evidence_payload.get('port', '')}"],
        ["结果 SHA-256", str(evidence_payload.get("result_sha256") or "")],
        ["计划 SHA-256", str(evidence_payload.get("plan_sha256") or "")],
        ["导出时间", exported_ts],
    ]
    _add_ppt_table(s_ev, ["复核项目", "复核取值"], ev_rows, max_cell_chars=256)
    _stamp_ppt_page_numbers(prs)

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


async def render_report_pptx_bytes(
    *,
    report_id: UUID,
    title: str,
    publish_version: int,
    publish_note: str | None,
    snapshot_sha256: str,
    published_at: datetime,
    watermark_text: str,
    frozen_blocks: Sequence[Mapping[str, Any]],
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
    embedded_images: Mapping[str, tuple[str, bytes]] | None,
    settings: Settings | None,
) -> bytes:
    """将不可变静态报告快照生成 16:9 可编辑 PowerPoint（.pptx）演示文档。"""
    prs = _new_widescreen_presentation()
    img_map = embedded_images or {}
    raw_brand = evidence_payload.get("brand_style")
    brand_style = raw_brand if isinstance(raw_brand, Mapping) else None
    accent_hex = _safe_hex(brand_style.get("accent_color") if brand_style else None, "#1D4ED8")
    published_ts = exports_service.format_export_datetime(published_at)
    exported_ts = exports_service.format_export_datetime(exported_at)

    logo_bytes: bytes | None = None
    if brand_style and brand_style.get("logo_file_id"):
        logo_entry = img_map.get(f"brand_logo:{brand_style['logo_file_id']}")
        if logo_entry is not None:
            logo_bytes = logo_entry[1]

    brand_prefix = f"{brand_style['header_title']} ｜ " if (brand_style and brand_style.get("header_title")) else ""
    sub_parts = [f"{brand_prefix}静态发布 v{publish_version}", f"发布时间：{published_ts}"]
    if publish_note:
        sub_parts.append(publish_note)
    _add_ppt_cover(
        prs,
        title=title,
        subtitle=" · ".join(sub_parts),
        watermark_text=watermark_text,
        accent_hex=accent_hex,
        logo_bytes=logo_bytes,
    )

    for idx, block in enumerate(frozen_blocks, start=1):
        b_title = str(block.get("title") or f"内容块 {idx}")
        b_type = str(block.get("block_type") or "text")
        b_status = str(block.get("status") or "ok")
        b_suppressed = bool(block.get("suppressed") or b_status == "suppressed")
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        _add_ppt_slide_chrome(
            slide,
            title=b_title,
            watermark_text=watermark_text,
            accent_hex=accent_hex,
        )

        if b_suppressed:
            tb = slide.shapes.add_textbox(PptxInches(0.9), PptxInches(2.4), PptxInches(11.5), PptxInches(1.8))
            p = tb.text_frame.paragraphs[0]
            p.text = "—  该块已触发最小分组样本数保护，统计数值已按规范隐藏。"
            p.font.name = OFFICE_CHINESE_FONT
            p.font.size = PptxPt(18)
            p.font.bold = True
            p.font.color.rgb = PptxRGBColor(0x92, 0x40, 0x0E)
            continue

        if b_type == "image":
            img_fid = str(block.get("image_file_id") or "").lower()
            if img_fid and img_fid in img_map:
                _add_ppt_picture_fit(slide, img_map[img_fid][1], left_in=0.75, top_in=1.15, max_w_in=11.8, max_h_in=5.2)
                if block.get("image_caption"):
                    cap = slide.shapes.add_textbox(
                        PptxInches(0.75), PptxInches(6.45), PptxInches(11.8), PptxInches(0.45)
                    )
                    cp = cap.text_frame.paragraphs[0]
                    cp.text = sanitize_xml_text(block["image_caption"])
                    cp.font.name = OFFICE_CHINESE_FONT
                    cp.font.size = PptxPt(11)
                    cp.font.color.rgb = PptxRGBColor(0x47, 0x55, 0x69)
            continue

        raw_rows = [r for r in (block.get("rows") or []) if isinstance(r, Mapping)]
        cols = list((block.get("columns") or {}).keys())
        if not cols and raw_rows:
            cols = [str(k) for k in raw_rows[0]]
        total_block_rows = max(int(block.get("row_count") or 0), len(raw_rows))
        metric_def = block.get("metric_definition")
        dims_hint = list(metric_def.get("dimensions") or ()) if isinstance(metric_def, Mapping) else []
        meas_hint = list(metric_def.get("measures") or ()) if isinstance(metric_def, Mapping) else []

        if b_type == "canvas_chart" and cols and raw_rows:
            chart_svg = render_rows_to_svg(
                title=b_title,
                columns=cols,
                rows=raw_rows,
                total_row_count=total_block_rows,
                suppressed=False,
                watermark_text=watermark_text,
                provenance_line=f"快照摘要：{snapshot_sha256}",
                chart_config=(block.get("chart_config") if isinstance(block.get("chart_config"), Mapping) else None),
                dimensions_hint=dims_hint,
                measures_hint=meas_hint,
            )
            png_chart = await render_html_via_isolated_renderer(
                html_doc=wrap_svg_for_offline_png_html(chart_svg),
                mode="png",
                settings=settings,
                width=960,
                height=540,
                device_scale_factor=2.0,
            )
            _add_ppt_picture_fit(slide, png_chart, left_in=0.75, top_in=1.15, max_w_in=11.8, max_h_in=5.55)
            continue

        if b_type in {"canvas_table", "canvas_metric"} and cols and raw_rows:
            shown_cols = cols[:_MAX_PPT_TABLE_COLS]
            _add_ppt_table(
                slide,
                shown_cols,
                [[sanitize_xml_text(r.get(c)) for c in shown_cols] for r in raw_rows],
                total_row_count=total_block_rows,
                total_col_count=len(cols),
            )
            continue

        lines_out: list[str] = []
        if b_type == "ai_conclusion":
            cat = block.get("conclusion_category")
            if cat:
                lines_out.append(f"【{_CONCLUSION_CATEGORY_LABELS.get(str(cat), str(cat))}】")
            if b_status == "unverified":
                lines_out.append(f"隔离提示：{block.get('message') or '人工手填未绑定计算依据'}")
            else:
                raw_ev = (block.get("metric_definition") or {}).get("conclusion_evidence")
                notice_txt = (
                    str(raw_ev.get("notice"))
                    if isinstance(raw_ev, Mapping) and raw_ev.get("notice")
                    else "人工编辑文本，所附画布节点计算结果为参考依据，请独立核对。"
                )
                lines_out.append(f"说明：{notice_txt}")

        inline_img_bytes: bytes | None = None
        if block.get("content"):
            raw_c = str(block["content"])
            if b_type == "text":
                m_first = _INLINE_FIGURE_IMG_RE.search(raw_c)
                if m_first is not None:
                    fid = (m_first.group(1) or m_first.group(3) or "").lower()
                    if fid in img_map:
                        inline_img_bytes = img_map[fid][1]
                plain = _INLINE_FIGURE_IMG_RE.sub("", raw_c).strip()
                if plain:
                    lines_out.append(plain)
            else:
                lines_out.append(raw_c)
        if block.get("evidence_note"):
            lines_out.append(f"口径与局限说明：{block['evidence_note']}")

        text_truncated = False
        text_w = 6.2 if inline_img_bytes is not None else 11.9
        tb = slide.shapes.add_textbox(PptxInches(0.65), PptxInches(1.2), PptxInches(text_w), PptxInches(5.2))
        tf = tb.text_frame
        tf.word_wrap = True
        for li, ln in enumerate(lines_out or ["（无正文内容）"]):
            p = tf.paragraphs[0] if li == 0 else tf.add_paragraph()
            clean_ln = sanitize_xml_text(ln)
            if len(clean_ln) > _MAX_PPT_TEXT_CHARS:
                text_truncated = True
                clean_ln = _truncate_label(clean_ln, _MAX_PPT_TEXT_CHARS)
            p.text = clean_ln
            p.font.name = OFFICE_CHINESE_FONT
            p.font.size = PptxPt(14 if li > 0 else 15)
            p.font.color.rgb = PptxRGBColor(0x92, 0x40, 0x0E) if "隔离提示" in ln else PptxRGBColor(0x1E, 0x29, 0x3B)

        if text_truncated:
            _add_ppt_truncation_banner(slide, "正文超出单页演示容量已截断，完整内容请查看 Word / PDF / HTML 导出。")

        if inline_img_bytes is not None:
            _add_ppt_picture_fit(slide, inline_img_bytes, left_in=7.1, top_in=1.2, max_w_in=5.5, max_h_in=5.2)

    s_ev = prs.slides.add_slide(prs.slide_layouts[6])
    _add_ppt_slide_chrome(
        s_ev,
        title="冻结复核依据",
        watermark_text=watermark_text,
        accent_hex=accent_hex,
    )
    src_count = len(evidence_payload.get("sources") or [])
    img_count = len(evidence_payload.get("images") or [])
    ev_rows = [
        ["报告编号", str(report_id)],
        ["静态发布版本", f"v{publish_version}"],
        ["快照 SHA-256", snapshot_sha256],
        ["发布时间", published_ts],
        ["导出时间", exported_ts],
        ["来源证据数 / 受控图片数", f"{src_count} / {img_count}"],
    ]
    _add_ppt_table(s_ev, ["复核项目", "复核取值"], ev_rows, max_cell_chars=256)
    _stamp_ppt_page_numbers(prs)

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


__all__ = [
    "CHINESE_FONT_STACK",
    "DOCX_MEDIA_TYPE",
    "OFFLINE_RENDER_CSP_META",
    "PDF_MEDIA_TYPE",
    "PNG_MEDIA_TYPE",
    "PPTX_MEDIA_TYPE",
    "SVG_MEDIA_TYPE",
    "inject_offline_pdf_print_shell",
    "render_frame_docx_bytes",
    "render_frame_pdf_bytes",
    "render_frame_png_bytes",
    "render_frame_svg_bytes",
    "render_report_docx_bytes",
    "render_report_pdf_bytes",
    "render_report_pptx_bytes",
    "render_rows_to_svg",
    "sanitize_xml_text",
    "wrap_svg_for_offline_png_html",
]
