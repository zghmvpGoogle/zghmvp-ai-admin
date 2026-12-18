"""第二阶段扩展可复核导出纯函数渲染器与 MIME 映射（Q45 / #339，ADR 0004 / ADR 0024 第六节）。

不注册为 AI 工具：本模块为确定性无状态二进制与文档渲染器，仅由分析导出服务与静态报告导出服务内部调用。
严格安全底线：
1. 小样本保护触发（suppressed=True）时，JSON/Parquet/HTML/Markdown 均绝不写入原始业务行，仅输出规范占位；
2. canvas_json 仅导出画布规范定义、节点/参数/规则版本与来源元数据，绝不包含任何业务数据行；
3. HTML 报告所有文本、表头、单元格与复核依据均严格经 html.escape(..., quote=True) 转义，彻底阻断 XSS；
4. Markdown 报告转义表格分隔符、换行与尖括号，防止表格破坏与原始 HTML 注入；
5. JSON 严格禁用 NaN/Infinity（allow_nan=False），确保输出确定性可复核。
"""

from __future__ import annotations

import base64
import html
import io
import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

import polars as pl
from pydantic import JsonValue

from app.core.errors import AppError, ErrorCode
from app.core.settings import Settings
from app.db.tenant.analysis import AnalysisExportFormat
from app.modules.analysis.phase2_deliverables_schemas import (
    ExtendedAnalysisExportFormat,
    ReportExportFormat,
)
from app.modules.analysis.visual_office_renderers import (
    DOCX_MEDIA_TYPE,
    PDF_MEDIA_TYPE,
    PNG_MEDIA_TYPE,
    PPTX_MEDIA_TYPE,
    SVG_MEDIA_TYPE,
    render_frame_docx_bytes,
    render_frame_pdf_bytes,
    render_frame_png_bytes,
    render_frame_pptx_bytes,
    render_frame_svg_bytes,
    render_report_docx_bytes,
    render_report_pdf_bytes,
    render_report_pptx_bytes,
)
from app.modules.exports import service as exports_service

XLSX_MEDIA_TYPE: Final[str] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV_MEDIA_TYPE: Final[str] = "text/csv; charset=utf-8"
JSON_MEDIA_TYPE: Final[str] = "application/json; charset=utf-8"
PARQUET_MEDIA_TYPE: Final[str] = "application/vnd.apache.parquet"
HTML_MEDIA_TYPE: Final[str] = "text/html; charset=utf-8"
MARKDOWN_MEDIA_TYPE: Final[str] = "text/markdown; charset=utf-8"

_MEDIA_TYPES: Final[Mapping[str, str]] = {
    ExtendedAnalysisExportFormat.XLSX.value: XLSX_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.CSV.value: CSV_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.JSON.value: JSON_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.PARQUET.value: PARQUET_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.CANVAS_JSON.value: JSON_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.HTML.value: HTML_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.MD.value: MARKDOWN_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.SVG.value: SVG_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.PNG.value: PNG_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.PDF.value: PDF_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.DOCX.value: DOCX_MEDIA_TYPE,
    ExtendedAnalysisExportFormat.PPTX.value: PPTX_MEDIA_TYPE,
}

_EXTENDED_FORMATS: Final[frozenset[str]] = frozenset(
    {
        ExtendedAnalysisExportFormat.JSON.value,
        ExtendedAnalysisExportFormat.PARQUET.value,
        ExtendedAnalysisExportFormat.CANVAS_JSON.value,
        ExtendedAnalysisExportFormat.HTML.value,
        ExtendedAnalysisExportFormat.MD.value,
        ExtendedAnalysisExportFormat.SVG.value,
        ExtendedAnalysisExportFormat.PNG.value,
        ExtendedAnalysisExportFormat.PDF.value,
        ExtendedAnalysisExportFormat.DOCX.value,
        ExtendedAnalysisExportFormat.PPTX.value,
    }
)
_SYNC_EXTENDED_FORMATS: Final[frozenset[str]] = frozenset(
    {
        ExtendedAnalysisExportFormat.JSON.value,
        ExtendedAnalysisExportFormat.PARQUET.value,
        ExtendedAnalysisExportFormat.CANVAS_JSON.value,
        ExtendedAnalysisExportFormat.HTML.value,
        ExtendedAnalysisExportFormat.MD.value,
        ExtendedAnalysisExportFormat.SVG.value,
    }
)

_CONCLUSION_CATEGORY_LABELS: Final[Mapping[str, str]] = {
    "fact": "数据事实",
    "statistical_finding": "统计发现",
    "hypothesis": "推测解释",
    "recommendation": "业务建议",
    "limitation": "分析局限",
}

_HTML_STYLE: Final[str] = """
body {
  font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
  color: #1f2937;
  background: #ffffff;
  margin: 0;
  padding: 24px 32px;
  line-height: 1.6;
}
.watermark {
  background: #f8fafc;
  border: 1px solid #cbd5e1;
  border-left: 4px solid #334155;
  padding: 10px 14px;
  font-size: 13px;
  color: #475569;
  margin-bottom: 20px;
}
h1 { font-size: 22px; margin: 0 0 8px 0; color: #0f172a; }
h2 { font-size: 17px; margin: 24px 0 10px 0; color: #1e293b; border-bottom: 1px solid #e2e8f0; padding-bottom: 4px; }
h3 { font-size: 15px; margin: 16px 0 8px 0; color: #334155; }
.meta { font-size: 13px; color: #64748b; margin-bottom: 16px; }
.notice {
  background: #fffbeb;
  border: 1px solid #fcd34d;
  color: #92400e;
  padding: 10px 14px;
  margin: 12px 0;
  font-size: 13px;
}
.block-card {
  border: 1px solid #e2e8f0;
  border-radius: 6px;
  padding: 14px 16px;
  margin: 14px 0;
  background: #ffffff;
}
.badge {
  display: inline-block;
  font-size: 12px;
  padding: 2px 8px;
  border-radius: 999px;
  background: #e2e8f0;
  color: #334155;
  margin-right: 8px;
}
table {
  width: 100%;
  border-collapse: collapse;
  margin: 10px 0 16px 0;
  font-size: 13px;
}
th, td {
  border: 1px solid #cbd5e1;
  padding: 6px 10px;
  text-align: left;
  vertical-align: top;
  word-break: break-word;
}
th { background: #f1f5f9; font-weight: 600; color: #0f172a; }
tr:nth-child(even) td { background: #f8fafc; }
.note { font-size: 12px; color: #475569; margin-top: 6px; }
""".strip()


def _normalize_format_key(fmt: str | AnalysisExportFormat | ExtendedAnalysisExportFormat | ReportExportFormat) -> str:
    raw = (
        fmt.value if isinstance(fmt, (AnalysisExportFormat, ExtendedAnalysisExportFormat, ReportExportFormat)) else fmt
    )
    return str(raw).strip().lower()


def media_type_for_export_format(
    fmt: str | AnalysisExportFormat | ExtendedAnalysisExportFormat | ReportExportFormat,
) -> str:
    """返回指定导出格式对应的权威 MIME 类型；未知格式立即 Fail-Fast 报错。"""
    key = _normalize_format_key(fmt)
    media_type = _MEDIA_TYPES.get(key)
    if media_type is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"不支持的导出格式：{fmt}")
    return media_type


def file_extension_for_export_format(
    fmt: str | AnalysisExportFormat | ExtendedAnalysisExportFormat | ReportExportFormat,
) -> str:
    """返回指定导出格式的标准下载文件扩展名（不含前导点号）。"""
    key = _normalize_format_key(fmt)
    if key not in _MEDIA_TYPES:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"不支持的导出格式：{fmt}")
    if key == ExtendedAnalysisExportFormat.CANVAS_JSON.value:
        return "canvas.json"
    return key


def _canonical_decimal_str(value: float | int | Decimal) -> str:
    dec = value if isinstance(value, Decimal) else Decimal(f"{float(value):.9f}")
    normalized = dec.normalize()
    if normalized == 0:
        return "0"
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in {"", "-0"} else text


def _json_safe(value: object) -> JsonValue:
    """将任意输出值规整为严格 JSON 兼容标量/结构（NaN/Inf 转 None，日期/UUID 转文本）。"""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return float(value) if "." in str(value) else int(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


def _json_safe_dict(value: Mapping[str, Any]) -> dict[str, JsonValue]:
    return {str(k): _json_safe(v) for k, v in value.items()}


def _format_display_cell(value: object) -> str:
    """将单元格值转为安全展示文本（用于 HTML 与 Markdown 渲染前）。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return ""
        return _canonical_decimal_str(value)
    if isinstance(value, Decimal):
        return _canonical_decimal_str(value) if value.is_finite() else ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _escape_html(value: object) -> str:
    return html.escape(_format_display_cell(value), quote=True)


def _escape_md_inline(value: object) -> str:
    """转义 Markdown 文本中的尖括号、链接括号与危险控制符，防止原始 HTML 与链接注入。"""
    text = _format_display_cell(value).replace("\r\n", "\n").replace("\r", "\n")
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("(", "\\(")
        .replace(")", "\\)")
    )


def _escape_md_cell(value: object) -> str:
    """转义 Markdown 表格单元格中的管道符、换行符与尖括号。"""
    escaped = _escape_md_inline(value)
    return escaped.replace("|", "\\|").replace("\n", " ")


def _sanitize_evidence_summary(
    evidence_payload: Mapping[str, Any],
    *,
    export_id: UUID,
    watermark_text: str,
    exported_at: datetime,
    suppressed: bool,
) -> dict[str, Any]:
    """提取公开安全的复核依据摘要（不含 plan_snapshot 冗长内部结构或业务原始行）。"""
    rule_versions = evidence_payload.get("rule_versions") or {}
    metric_def = evidence_payload.get("metric_definition") or {}
    raw_sources = evidence_payload.get("sources") or []
    sources: list[dict[str, Any]] = []
    for src in raw_sources:
        if not isinstance(src, Mapping):
            continue
        sources.append(
            {
                "dataset_id": src.get("dataset_id"),
                "name": src.get("name"),
                "kind": src.get("kind"),
                "version": src.get("version"),
                "input_version": src.get("input_version"),
                "row_scope_mode": src.get("row_scope_mode"),
                "row_scope_signature": src.get("row_scope_signature"),
                "required_operations": list(src.get("required_operations") or []),
                "field_levels": dict(src.get("field_levels") or {}),
            }
        )
    return _json_safe_dict(
        {
            "export_id": str(export_id),
            "run_id": evidence_payload.get("run_id"),
            "canvas_id": evidence_payload.get("canvas_id"),
            "canvas_name": evidence_payload.get("canvas_name", ""),
            "canvas_version": evidence_payload.get("canvas_version"),
            "project_id": evidence_payload.get("project_id"),
            "node_id": evidence_payload.get("node_id", ""),
            "port": evidence_payload.get("port", ""),
            "node_type": evidence_payload.get("node_type", ""),
            "export_format": evidence_payload.get("export_format", ""),
            "row_count": 0 if suppressed else int(evidence_payload.get("row_count", 0)),
            "result_sha256": evidence_payload.get("result_sha256", ""),
            "plan_sha256": evidence_payload.get("plan_sha256", ""),
            "parameters": dict(evidence_payload.get("parameters") or {}),
            "rule_versions": dict(rule_versions) if isinstance(rule_versions, Mapping) else {},
            "metric_definition": {
                "columns": dict(metric_def.get("columns") or {}),
                "dimensions": list(metric_def.get("dimensions") or []),
                "measures": list(metric_def.get("measures") or []),
                "suppressed": suppressed,
                "metric_summary": {} if suppressed else dict(metric_def.get("metric_summary") or {}),
            },
            "sources": sources,
            "exported_at": exports_service.format_export_datetime(exported_at),
            "watermark": watermark_text,
        }
    )


def _frame_to_records(frame: pl.DataFrame, *, suppressed: bool) -> list[dict[str, Any]]:
    columns = list(frame.columns)
    if suppressed:
        return [dict.fromkeys(columns, "—")] if columns else []
    if frame.is_empty():
        return []
    text_dates = frame.with_columns(pl.col(pl.Date, pl.Datetime).cast(pl.String))
    return [{col: _json_safe(row.get(col)) for col in columns} for row in text_dates.to_dicts()]


def render_json_export(
    *,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
) -> bytes:
    """渲染可复核 JSON 导出：含完整 evidence 摘要与 rows 记录（受保护小样本抑制时仅输出占位）。"""
    evidence_summary = _sanitize_evidence_summary(
        evidence_payload,
        export_id=export_id,
        watermark_text=watermark_text,
        exported_at=exported_at,
        suppressed=suppressed,
    )
    payload: dict[str, Any] = {
        "schema_version": 1,
        "export_id": str(export_id),
        "exported_at": exports_service.format_export_datetime(exported_at),
        "watermark": watermark_text,
        "suppressed": suppressed,
        "protected_display": "—" if suppressed else None,
        "columns": {col: str(dtype) for col, dtype in frame.schema.items()},
        "row_count": 0 if suppressed else frame.height,
        "evidence": evidence_summary,
        "rows": _frame_to_records(frame, suppressed=suppressed),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode("utf-8")


def render_parquet_export(*, frame: pl.DataFrame, suppressed: bool) -> bytes:
    """渲染 Parquet 二进制导出；小样本抑制时仅输出保留列结构的单行脱敏/空值占位表。"""
    if suppressed:
        if not frame.columns:
            out_frame = pl.DataFrame()
        else:
            placeholder_series = [
                pl.Series(col, ["—"], dtype=pl.String) if dtype == pl.String else pl.Series(col, [None], dtype=dtype)
                for col, dtype in frame.schema.items()
            ]
            out_frame = pl.DataFrame(placeholder_series)
    else:
        out_frame = frame
    buf = io.BytesIO()
    out_frame.write_parquet(buf)
    return buf.getvalue()


def render_canvas_json_export(
    *,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
    plan_snapshot: Mapping[str, Any] | None = None,
) -> bytes:
    """渲染画布规范定义导出（canvas_json）：仅含画布结构、节点/参数/规则与来源元数据，绝不含业务数据行。"""
    resolved_plan = plan_snapshot if plan_snapshot is not None else evidence_payload.get("plan_snapshot")
    if not isinstance(resolved_plan, Mapping):
        raise AppError(ErrorCode.VALIDATION_FAILED, "导出画布定义缺少有效的画布计划快照")

    raw_sources = evidence_payload.get("sources") or []
    source_meta: list[dict[str, Any]] = []
    for src in raw_sources:
        if not isinstance(src, Mapping):
            continue
        source_meta.append(
            {
                "dataset_id": src.get("dataset_id"),
                "name": src.get("name"),
                "kind": src.get("kind"),
                "version": src.get("version"),
                "input_version": src.get("input_version"),
                "row_scope_mode": src.get("row_scope_mode"),
            }
        )

    rule_versions = evidence_payload.get("rule_versions") or {}
    payload: dict[str, Any] = _json_safe_dict(
        {
            "format": ExtendedAnalysisExportFormat.CANVAS_JSON.value,
            "schema_version": 1,
            "contains_business_rows": False,
            "export_id": str(export_id),
            "exported_at": exports_service.format_export_datetime(exported_at),
            "watermark": watermark_text,
            "canvas": {
                "canvas_id": evidence_payload.get("canvas_id"),
                "canvas_name": evidence_payload.get("canvas_name", ""),
                "canvas_version": evidence_payload.get("canvas_version"),
                "project_id": evidence_payload.get("project_id"),
                "is_recipe": bool(evidence_payload.get("is_recipe", False)),
                "target_node_id": evidence_payload.get("node_id"),
                "target_port": evidence_payload.get("port"),
                "plan_sha256": evidence_payload.get("plan_sha256", ""),
            },
            "parameters_declared": list(evidence_payload.get("parameters_declared") or []),
            "parameters_applied": dict(evidence_payload.get("parameters") or {}),
            "rule_versions": dict(rule_versions) if isinstance(rule_versions, Mapping) else {},
            "sources": source_meta,
            "definition": dict(resolved_plan),
        }
    )
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode("utf-8")


def _build_evidence_kv_rows(evidence_summary: Mapping[str, Any]) -> list[tuple[str, str]]:
    rule_versions = evidence_summary.get("rule_versions") or {}
    metric_def = evidence_summary.get("metric_definition") or {}
    sources = evidence_summary.get("sources") or []

    rows: list[tuple[str, str]] = [
        ("导出编号", str(evidence_summary.get("export_id", ""))),
        ("运行标识", str(evidence_summary.get("run_id") or "")),
        ("画布编号", str(evidence_summary.get("canvas_id") or "")),
        ("画布名称", str(evidence_summary.get("canvas_name", ""))),
        ("画布版本", str(evidence_summary.get("canvas_version") or "")),
        ("所属项目编号", str(evidence_summary.get("project_id") or "独立分析")),
        ("目标节点", str(evidence_summary.get("node_id", ""))),
        ("目标端口", str(evidence_summary.get("port", ""))),
        ("节点类型", str(evidence_summary.get("node_type", ""))),
        ("导出行数", str(evidence_summary.get("row_count", 0))),
        ("结果规范化 SHA-256", str(evidence_summary.get("result_sha256", ""))),
        ("计划快照 SHA-256", str(evidence_summary.get("plan_sha256", ""))),
        ("权限策略版本", str(rule_versions.get("auth_policy_revision", 0))),
        (
            "配置版本（平台/租户）",
            f"{rule_versions.get('platform_config_version', 0)} / {rule_versions.get('tenant_config_version', 0)}",
        ),
        ("最小分组保护阈值", str(rule_versions.get("min_group_size", 5))),
        ("是否触发小样本保护", "是" if metric_def.get("suppressed") else "否"),
        ("参数引用", json.dumps(evidence_summary.get("parameters") or {}, ensure_ascii=False, sort_keys=True)),
        ("分组维度", ", ".join(str(d) for d in (metric_def.get("dimensions") or []))),
        ("指标度量", ", ".join(str(m) for m in (metric_def.get("measures") or []))),
        ("导出时间", str(evidence_summary.get("exported_at", ""))),
        ("导出水印", str(evidence_summary.get("watermark", ""))),
    ]
    for idx, src in enumerate(sources, start=1):
        rows.append((f"依赖来源 {idx}", json.dumps(src, ensure_ascii=False, sort_keys=True)))
    return rows


def render_html_export(
    *,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
) -> bytes:
    """渲染自包含语义化 HTML 报告（所有文本与单元格严格 html.escape 防 XSS，附水印与复核依据表）。"""
    evidence_summary = _sanitize_evidence_summary(
        evidence_payload,
        export_id=export_id,
        watermark_text=watermark_text,
        exported_at=exported_at,
        suppressed=suppressed,
    )
    title_text = str(evidence_summary.get("canvas_name") or "分析结果导出报告")
    columns = list(frame.columns)
    records = _frame_to_records(frame, suppressed=suppressed)
    metric_summary = (evidence_summary.get("metric_definition") or {}).get("metric_summary") or {}

    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">',
        f"<title>{_escape_html(title_text)}</title>",
        f"<style>{_HTML_STYLE}</style>",
        "</head>",
        "<body>",
        f'<div class="watermark">{_escape_html(watermark_text)}</div>',
        f"<h1>{_escape_html(title_text)}</h1>",
        (
            '<div class="meta">'
            f"节点：{_escape_html(evidence_summary.get('node_id', ''))} · "
            f"端口：{_escape_html(evidence_summary.get('port', ''))} · "
            f"行数：{_escape_html(evidence_summary.get('row_count', 0))} · "
            f"导出时间：{_escape_html(evidence_summary.get('exported_at', ''))}"
            "</div>"
        ),
    ]

    if suppressed:
        parts.append('<div class="notice">当前结果已触发最小分组样本数保护，明细与数值已按规范以“—”隐藏。</div>')

    if metric_summary and not suppressed:
        parts.append("<h2>核心指标摘要</h2>")
        parts.append(
            "<table><thead><tr><th>度量列</th><th>有效行数</th><th>合计</th><th>最小值</th><th>最大值</th></tr></thead><tbody>"
        )
        for col_name, stats in sorted(metric_summary.items()):
            parts.append(
                "<tr>"
                f"<td>{_escape_html(col_name)}</td>"
                f"<td>{_escape_html(stats.get('count', ''))}</td>"
                f"<td>{_escape_html(stats.get('sum', ''))}</td>"
                f"<td>{_escape_html(stats.get('min', ''))}</td>"
                f"<td>{_escape_html(stats.get('max', ''))}</td>"
                "</tr>"
            )
        parts.append("</tbody></table>")

    parts.append("<h2>分析结果明细</h2>")
    if not columns:
        parts.append("<p>无输出列。</p>")
    else:
        head_cells = "".join(f"<th>{_escape_html(col)}</th>" for col in columns)
        parts.append(f"<table><thead><tr>{head_cells}</tr></thead><tbody>")
        for row in records:
            body_cells = "".join(f"<td>{_escape_html(row.get(col))}</td>" for col in columns)
            parts.append(f"<tr>{body_cells}</tr>")
        parts.append("</tbody></table>")

    parts.append("<h2>复核依据</h2>")
    parts.append("<table><thead><tr><th>复核项目</th><th>复核取值</th></tr></thead><tbody>")
    for key_label, val_text in _build_evidence_kv_rows(evidence_summary):
        parts.append(f"<tr><th>{_escape_html(key_label)}</th><td>{_escape_html(val_text)}</td></tr>")
    parts.append("</tbody></table>")
    parts.append("</body></html>")
    return "\n".join(parts).encode("utf-8")


def render_markdown_export(
    *,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
) -> bytes:
    """渲染规范 Markdown 报告，附水印、指标汇总表、数据表与完整复核依据节。"""
    evidence_summary = _sanitize_evidence_summary(
        evidence_payload,
        export_id=export_id,
        watermark_text=watermark_text,
        exported_at=exported_at,
        suppressed=suppressed,
    )
    title_text = str(evidence_summary.get("canvas_name") or "分析结果导出报告")
    columns = list(frame.columns)
    records = _frame_to_records(frame, suppressed=suppressed)
    metric_summary = (evidence_summary.get("metric_definition") or {}).get("metric_summary") or {}

    lines: list[str] = [
        f"# {_escape_md_inline(title_text)}",
        "",
        f"> 水印：{_escape_md_inline(watermark_text)}",
        "",
    ]

    if suppressed:
        lines.extend(
            [
                "> 提示：当前结果已触发最小分组样本数保护，明细与数值已按规范以“—”隐藏。",
                "",
            ]
        )

    if metric_summary and not suppressed:
        lines.extend(
            [
                "## 核心指标摘要",
                "",
                "| 度量列 | 有效行数 | 合计 | 最小值 | 最大值 |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for col_name, stats in sorted(metric_summary.items()):
            lines.append(
                "| "
                + " | ".join(
                    [
                        _escape_md_cell(col_name),
                        _escape_md_cell(stats.get("count", "")),
                        _escape_md_cell(stats.get("sum", "")),
                        _escape_md_cell(stats.get("min", "")),
                        _escape_md_cell(stats.get("max", "")),
                    ]
                )
                + " |"
            )
        lines.append("")

    lines.extend(["## 分析结果", ""])
    if not columns:
        lines.append("无输出列。")
    else:
        lines.append("| " + " | ".join(_escape_md_cell(col) for col in columns) + " |")
        lines.append("| " + " | ".join("---" for _ in columns) + " |")
        lines.extend("| " + " | ".join(_escape_md_cell(row.get(col)) for col in columns) + " |" for row in records)
    lines.append("")

    lines.extend(
        [
            "## 复核依据",
            "",
            "| 复核项目 | 复核取值 |",
            "| --- | --- |",
        ]
    )
    for key_label, val_text in _build_evidence_kv_rows(evidence_summary):
        lines.append(f"| {_escape_md_cell(key_label)} | {_escape_md_cell(val_text)} |")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


def render_extended_export(
    fmt: str | AnalysisExportFormat | ExtendedAnalysisExportFormat,
    *,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
    plan_snapshot: Mapping[str, Any] | None = None,
    chart_config: Mapping[str, Any] | None = None,
) -> tuple[bytes, str]:
    """统一分派渲染同步扩展可复核导出格式（json / parquet / canvas_json / html / md / svg），返回 (字节内容, MIME)。"""
    key = _normalize_format_key(fmt)
    if key not in _SYNC_EXTENDED_FORMATS:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"不支持同步渲染的扩展导出格式：{fmt}")

    media_type = media_type_for_export_format(key)
    if key == ExtendedAnalysisExportFormat.JSON.value:
        return (
            render_json_export(
                frame=frame,
                suppressed=suppressed,
                watermark_text=watermark_text,
                export_id=export_id,
                evidence_payload=evidence_payload,
                exported_at=exported_at,
            ),
            media_type,
        )
    if key == ExtendedAnalysisExportFormat.PARQUET.value:
        return render_parquet_export(frame=frame, suppressed=suppressed), media_type
    if key == ExtendedAnalysisExportFormat.CANVAS_JSON.value:
        return (
            render_canvas_json_export(
                watermark_text=watermark_text,
                export_id=export_id,
                evidence_payload=evidence_payload,
                exported_at=exported_at,
                plan_snapshot=plan_snapshot,
            ),
            media_type,
        )
    if key == ExtendedAnalysisExportFormat.HTML.value:
        return (
            render_html_export(
                frame=frame,
                suppressed=suppressed,
                watermark_text=watermark_text,
                export_id=export_id,
                evidence_payload=evidence_payload,
                exported_at=exported_at,
            ),
            media_type,
        )
    if key == ExtendedAnalysisExportFormat.SVG.value:
        return (
            render_frame_svg_bytes(
                frame=frame,
                suppressed=suppressed,
                watermark_text=watermark_text,
                export_id=export_id,
                evidence_payload=evidence_payload,
                exported_at=exported_at,
                chart_config=chart_config,
            ),
            media_type,
        )
    return (
        render_markdown_export(
            frame=frame,
            suppressed=suppressed,
            watermark_text=watermark_text,
            export_id=export_id,
            evidence_payload=evidence_payload,
            exported_at=exported_at,
        ),
        media_type,
    )


async def render_extended_export_async(
    fmt: str | AnalysisExportFormat | ExtendedAnalysisExportFormat,
    *,
    frame: pl.DataFrame,
    suppressed: bool,
    watermark_text: str,
    export_id: UUID,
    evidence_payload: Mapping[str, Any],
    exported_at: datetime,
    settings: Settings | None = None,
    plan_snapshot: Mapping[str, Any] | None = None,
    chart_config: Mapping[str, Any] | None = None,
) -> tuple[bytes, str]:
    """统一分派渲染全部扩展可复核导出格式（含隔离渲染 PNG/PDF 与可编辑 DOCX/PPTX）。"""
    key = _normalize_format_key(fmt)
    if key not in _EXTENDED_FORMATS:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"不支持的扩展导出格式：{fmt}")
    if key in _SYNC_EXTENDED_FORMATS:
        return render_extended_export(
            key,
            frame=frame,
            suppressed=suppressed,
            watermark_text=watermark_text,
            export_id=export_id,
            evidence_payload=evidence_payload,
            exported_at=exported_at,
            plan_snapshot=plan_snapshot,
            chart_config=chart_config,
        )

    media_type = media_type_for_export_format(key)
    if key == ExtendedAnalysisExportFormat.PNG.value:
        raw = await render_frame_png_bytes(
            frame=frame,
            suppressed=suppressed,
            watermark_text=watermark_text,
            export_id=export_id,
            evidence_payload=evidence_payload,
            exported_at=exported_at,
            settings=settings,
            chart_config=chart_config,
        )
        return raw, media_type
    if key == ExtendedAnalysisExportFormat.PDF.value:
        html_bytes = render_html_export(
            frame=frame,
            suppressed=suppressed,
            watermark_text=watermark_text,
            export_id=export_id,
            evidence_payload=evidence_payload,
            exported_at=exported_at,
        )
        raw = await render_frame_pdf_bytes(
            html_bytes=html_bytes,
            frame=frame,
            suppressed=suppressed,
            watermark_text=watermark_text,
            export_id=export_id,
            evidence_payload=evidence_payload,
            exported_at=exported_at,
            settings=settings,
            chart_config=chart_config,
        )
        return raw, media_type
    if key == ExtendedAnalysisExportFormat.DOCX.value:
        raw = await render_frame_docx_bytes(
            frame=frame,
            suppressed=suppressed,
            watermark_text=watermark_text,
            export_id=export_id,
            evidence_payload=evidence_payload,
            exported_at=exported_at,
            settings=settings,
            chart_config=chart_config,
        )
        return raw, media_type
    raw = await render_frame_pptx_bytes(
        frame=frame,
        suppressed=suppressed,
        watermark_text=watermark_text,
        export_id=export_id,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
        settings=settings,
        chart_config=chart_config,
    )
    return raw, media_type


_SAFE_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_INLINE_FIGURE_IMG_RE = re.compile(
    r"""<figure\b[^>]*data-rich-text-image=["']true["'][^>]*data-file-id=["']([0-9a-fA-F-]{36})["'][^>]*(?:data-alt=["']([^"']*)["'])?[^>]*>\s*</figure>"""
    r"""|<figure\b[^>]*data-file-id=["']([0-9a-fA-F-]{36})["'][^>]*data-rich-text-image=["']true["'][^>]*(?:data-alt=["']([^"']*)["'])?[^>]*>\s*</figure>""",
    re.IGNORECASE,
)


def _safe_hex_color(value: object, default: str) -> str:
    if isinstance(value, str) and _SAFE_HEX_COLOR_RE.fullmatch(value.strip()):
        return value.strip().upper()
    return default


def _render_text_content_html_with_images(
    raw_content: str,
    embedded_images: Mapping[str, tuple[str, bytes]],
) -> str:
    """安全渲染文本块正文：按字面转义文本，并将受控内嵌图片节点替换为已校验位图 data URI。"""
    parts: list[str] = []
    pos = 0
    for match in _INLINE_FIGURE_IMG_RE.finditer(raw_content):
        before = raw_content[pos : match.start()]
        if before.strip():
            parts.append(f"<p>{_escape_html(before)}</p>")
        file_id = (match.group(1) or match.group(3) or "").lower()
        alt = (match.group(2) or match.group(4) or "报告插图").strip() or "报告插图"
        img_entry = embedded_images.get(file_id)
        if img_entry is not None:
            mime, raw_bytes = img_entry
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            parts.append(
                "<figure>"
                f'<img src="data:{_escape_html(mime)};base64,{b64}" alt="{_escape_html(alt)}" '
                'style="max-width:100%;height:auto;border-radius:6px;border:1px solid #e2e8f0;" />'
                f'<figcaption class="note">{_escape_html(alt)}</figcaption>'
                "</figure>"
            )
        else:
            parts.append(
                f'<div class="notice">受控内嵌图片（{_escape_html(alt)}，文件编号 {_escape_html(file_id)}）</div>'
            )
        pos = match.end()
    tail = raw_content[pos:]
    if tail.strip():
        parts.append(f"<p>{_escape_html(tail)}</p>")
    return "".join(parts) if parts else f"<p>{_escape_html(raw_content)}</p>"


def _render_text_content_md_with_images(raw_content: str) -> str:
    parts: list[str] = []
    pos = 0
    for match in _INLINE_FIGURE_IMG_RE.finditer(raw_content):
        before = raw_content[pos : match.start()]
        if before:
            parts.append(_escape_md_inline(before))
        file_id = (match.group(1) or match.group(3) or "").lower()
        alt = (match.group(2) or match.group(4) or "报告插图").strip() or "报告插图"
        parts.append(f"\n\n![{_escape_md_inline(alt)}](report-image://{_escape_md_inline(file_id)})\n\n")
        pos = match.end()
    tail = raw_content[pos:]
    if tail:
        parts.append(_escape_md_inline(tail))
    return "".join(parts) if parts else _escape_md_inline(raw_content)


def render_report_snapshot_export(
    fmt: str | ReportExportFormat,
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
    embedded_images: Mapping[str, tuple[str, bytes]] | None = None,
) -> tuple[bytes, str]:
    """将不可变静态报告快照渲染为可复核 HTML / Markdown / JSON 文档（含品牌页眉、受控图片与水印复核节）。"""
    key = _normalize_format_key(fmt)
    if key not in {ReportExportFormat.HTML.value, ReportExportFormat.MD.value, ReportExportFormat.JSON.value}:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"不支持的报告快照导出格式：{fmt}")

    media_type = media_type_for_export_format(key)
    published_ts = exports_service.format_export_datetime(published_at)
    exported_ts = exports_service.format_export_datetime(exported_at)
    img_map = embedded_images or {}
    raw_brand = evidence_payload.get("brand_style")
    brand_style = raw_brand if isinstance(raw_brand, Mapping) else None

    if key == ReportExportFormat.JSON.value:
        doc = _json_safe(
            {
                "schema_version": 1,
                "report_id": str(report_id),
                "title": title,
                "publish_version": publish_version,
                "publish_note": publish_note,
                "snapshot_sha256": snapshot_sha256,
                "published_at": published_ts,
                "exported_at": exported_ts,
                "watermark": watermark_text,
                "brand_style": dict(brand_style) if brand_style is not None else None,
                "frozen_blocks": list(frozen_blocks),
                "evidence": dict(evidence_payload),
            }
        )
        return json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode(
            "utf-8"
        ), media_type

    sources = evidence_payload.get("sources") or []
    rule_versions = evidence_payload.get("rule_versions") or {}
    images_ev = evidence_payload.get("images") or []

    if key == ReportExportFormat.HTML.value:
        accent_hex = _safe_hex_color(brand_style.get("accent_color") if brand_style else None, "#1D4ED8")
        header_bg_hex = _safe_hex_color(brand_style.get("header_bg_color") if brand_style else None, "#F8FAFC")
        brand_css = (
            f".brand-header{{background:{header_bg_hex};border-left:4px solid {accent_hex};"
            "padding:14px 18px;border-radius:8px;margin-bottom:16px;display:flex;align-items:center;gap:14px;}"
            f".brand-title{{font-size:15px;font-weight:700;color:{accent_hex};margin:0;}}"
            ".brand-sub{font-size:12px;color:#475569;margin:2px 0 0;}"
            ".brand-footer{margin-top:24px;padding-top:12px;border-top:1px solid #cbd5e1;font-size:12px;color:#64748b;}"
        )
        parts: list[str] = [
            "<!DOCTYPE html>",
            '<html lang="zh-CN">',
            "<head>",
            '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1.0">',
            f"<title>{_escape_html(title)}（v{publish_version}）</title>",
            f"<style>{_HTML_STYLE}\n{brand_css}</style>",
            "</head>",
            "<body>",
            f'<div class="watermark">{_escape_html(watermark_text)}</div>',
        ]
        if brand_style and (
            brand_style.get("header_title") or brand_style.get("header_subtitle") or brand_style.get("logo_file_id")
        ):
            parts.append('<header class="brand-header">')
            logo_id = brand_style.get("logo_file_id")
            if logo_id and f"brand_logo:{logo_id}" in img_map:
                logo_mime, logo_bytes = img_map[f"brand_logo:{logo_id}"]
                logo_b64 = base64.b64encode(logo_bytes).decode("ascii")
                parts.append(
                    f'<img src="data:{_escape_html(logo_mime)};base64,{logo_b64}" alt="品牌图标" '
                    'style="height:36px;width:auto;object-fit:contain;" />'
                )
            parts.append("<div>")
            if brand_style.get("header_title"):
                parts.append(f'<p class="brand-title">{_escape_html(brand_style["header_title"])}</p>')
            if brand_style.get("header_subtitle"):
                parts.append(f'<p class="brand-sub">{_escape_html(brand_style["header_subtitle"])}</p>')
            parts.append("</div></header>")

        parts.extend(
            [
                f"<h1>{_escape_html(title)}</h1>",
                (
                    '<div class="meta">'
                    f"静态发布版本：v{publish_version} · "
                    f"发布时间：{_escape_html(published_ts)} · "
                    f"快照摘要：{_escape_html(snapshot_sha256)}"
                    "</div>"
                ),
            ]
        )
        if publish_note:
            parts.append(f'<div class="notice">发布说明：{_escape_html(publish_note)}</div>')

        for idx, block in enumerate(frozen_blocks, start=1):
            b_title = str(block.get("title") or f"内容块 {idx}")
            b_type = str(block.get("block_type", "text"))
            b_status = str(block.get("status", "ok"))
            parts.append('<section class="block-card">')
            parts.append(f"<h2>{_escape_html(b_title)}</h2>")
            if b_type == "image":
                img_fid = str(block.get("image_file_id") or "").lower()
                img_alt = str(block.get("image_alt") or b_title)
                img_caption = block.get("image_caption")
                if img_fid and img_fid in img_map:
                    mime, raw_bytes = img_map[img_fid]
                    b64 = base64.b64encode(raw_bytes).decode("ascii")
                    parts.append("<figure>")
                    parts.append(
                        f'<img src="data:{_escape_html(mime)};base64,{b64}" alt="{_escape_html(img_alt)}" '
                        'style="max-width:100%;height:auto;border-radius:6px;border:1px solid #e2e8f0;" />'
                    )
                    if img_caption:
                        parts.append(f'<figcaption class="note">{_escape_html(img_caption)}</figcaption>')
                    parts.append("</figure>")
                else:
                    parts.append(
                        f'<div class="notice">受控报告图片（{_escape_html(img_alt)}，'
                        f"文件编号 {_escape_html(img_fid)}）</div>"
                    )
                if block.get("evidence_note"):
                    parts.append(f'<p class="note">说明：{_escape_html(block.get("evidence_note"))}</p>')
                parts.append("</section>")
                continue
            if b_type == "ai_conclusion":
                cat = block.get("conclusion_category")
                if cat:
                    cat_label = _CONCLUSION_CATEGORY_LABELS.get(str(cat), str(cat))
                    parts.append(f'<div><span class="badge">{_escape_html(cat_label)}</span></div>')
                if b_status == "unverified":
                    unverified_msg = str(block.get("message") or "人工手填未绑定计算依据")
                    parts.append(f'<div class="notice"><strong>隔离提示：</strong>{_escape_html(unverified_msg)}</div>')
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
                    parts.append(
                        f'<div class="notice"><strong>人工手填说明：</strong>{_escape_html(manual_notice)}</div>'
                    )
                    if isinstance(raw_ev, Mapping):
                        ev_bits: list[str] = []
                        if raw_ev.get("run_id"):
                            ev_bits.append(f"运行号：{raw_ev['run_id']}")
                        if raw_ev.get("port"):
                            ev_bits.append(f"端口：{raw_ev['port']}")
                        if isinstance(raw_ev.get("parameter_values"), Mapping) and raw_ev["parameter_values"]:
                            params_str = json.dumps(
                                _json_safe(raw_ev["parameter_values"]), ensure_ascii=False, sort_keys=True
                            )
                            ev_bits.append(f"生效参数：{params_str}")
                        if ev_bits:
                            parts.append(f'<p class="note">同次运行依据：{_escape_html(" · ".join(ev_bits))}</p>')
            if block.get("content"):
                if b_type == "text":
                    parts.append(_render_text_content_html_with_images(str(block["content"]), img_map))
                else:
                    parts.append(f"<p>{_escape_html(block.get('content'))}</p>")
            if block.get("evidence_note"):
                parts.append(f'<p class="note">口径与局限说明：{_escape_html(block.get("evidence_note"))}</p>')
            if b_status == "suppressed" or block.get("suppressed"):
                parts.append('<div class="notice">该块已触发最小分组样本数保护，数值已以“—”隐藏。</div>')
            elif block.get("rows"):
                cols = list((block.get("columns") or {}).keys())
                if not cols and isinstance(block["rows"][0], Mapping):
                    cols = [str(k) for k in block["rows"][0]]
                if cols:
                    thead = "".join(f"<th>{_escape_html(c)}</th>" for c in cols)
                    parts.append(f"<table><thead><tr>{thead}</tr></thead><tbody>")
                    for r in block["rows"]:
                        if isinstance(r, Mapping):
                            tds = "".join(f"<td>{_escape_html(r.get(c))}</td>" for c in cols)
                            parts.append(f"<tr>{tds}</tr>")
                    parts.append("</tbody></table>")
            metric_def = block.get("metric_definition") or {}
            metric_summary = metric_def.get("metric_summary") or {}
            if metric_summary and not block.get("suppressed"):
                parts.append("<h3>指标摘要</h3>")
                parts.append(
                    "<table><thead><tr><th>度量列</th><th>有效行数</th><th>合计</th><th>最小值</th><th>最大值</th></tr></thead><tbody>"
                )
                for col_name, stats in sorted(metric_summary.items()):
                    if isinstance(stats, Mapping):
                        parts.append(
                            "<tr>"
                            f"<td>{_escape_html(col_name)}</td>"
                            f"<td>{_escape_html(stats.get('count', ''))}</td>"
                            f"<td>{_escape_html(stats.get('sum', ''))}</td>"
                            f"<td>{_escape_html(stats.get('min', ''))}</td>"
                            f"<td>{_escape_html(stats.get('max', ''))}</td>"
                            "</tr>"
                        )
                parts.append("</tbody></table>")
            if block.get("canvas_id"):
                cid_html = _escape_html(block.get("canvas_id"))
                cver_html = _escape_html(block.get("canvas_version", ""))
                nid_html = _escape_html(block.get("node_id", ""))
                sha_html = _escape_html(block.get("result_sha256") or "")
                parts.append(
                    '<p class="note">'
                    f"来源画布：{cid_html}（v{cver_html}） · "
                    f"节点：{nid_html} · "
                    f"结果摘要：{sha_html}"
                    "</p>"
                )
            parts.append("</section>")

        parts.append("<h2>冻结复核依据</h2>")
        parts.append("<table><thead><tr><th>复核项目</th><th>复核取值</th></tr></thead><tbody>")
        ev_rows: list[tuple[str, str]] = [
            ("报告编号", str(report_id)),
            ("发布版本", str(publish_version)),
            ("快照 SHA-256", snapshot_sha256),
            ("发布时间", published_ts),
            ("导出时间", exported_ts),
            ("规则与配置版本", json.dumps(_json_safe(rule_versions), ensure_ascii=False, sort_keys=True)),
        ]
        for idx, src in enumerate(sources, start=1):
            if isinstance(src, Mapping):
                compact = {
                    "canvas_id": src.get("canvas_id"),
                    "canvas_version": src.get("canvas_version"),
                    "dataset_id": src.get("dataset_id"),
                    "dataset_version": src.get("dataset_version"),
                    "input_version": src.get("input_version"),
                    "row_scope_mode": src.get("row_scope_mode"),
                    "required_operations": src.get("required_operations"),
                }
                ev_rows.append((f"来源证据 {idx}", json.dumps(_json_safe(compact), ensure_ascii=False, sort_keys=True)))
        for idx, img_ev in enumerate(images_ev, start=1):
            if isinstance(img_ev, Mapping):
                ev_rows.append(
                    (
                        f"受控图片证据 {idx}",
                        json.dumps(
                            _json_safe(
                                {
                                    "file_id": img_ev.get("file_id"),
                                    "sha256": img_ev.get("sha256"),
                                    "mime_type": img_ev.get("mime_type"),
                                    "retention_policy": img_ev.get("retention_policy"),
                                }
                            ),
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                    )
                )
        for k_label, v_text in ev_rows:
            parts.append(f"<tr><th>{_escape_html(k_label)}</th><td>{_escape_html(v_text)}</td></tr>")
        parts.append("</tbody></table>")
        if brand_style and brand_style.get("footer_text"):
            parts.append(f'<footer class="brand-footer">{_escape_html(brand_style["footer_text"])}</footer>')
        parts.append("</body></html>")
        return "\n".join(parts).encode("utf-8"), media_type

    # Markdown 格式
    md_lines: list[str] = []
    if brand_style and (brand_style.get("header_title") or brand_style.get("header_subtitle")):
        brand_bits = [str(brand_style[k]) for k in ("header_title", "header_subtitle") if brand_style.get(k)]
        md_lines.extend([f"> 品牌页眉：{' · '.join(_escape_md_inline(b) for b in brand_bits)}", ""])
    md_lines.extend(
        [
            f"# {_escape_md_inline(title)}（静态发布 v{publish_version}）",
            "",
            f"> 水印：{_escape_md_inline(watermark_text)}",
            f"> 发布时间：{_escape_md_inline(published_ts)} ｜ 快照摘要：`{_escape_md_inline(snapshot_sha256)}`",
            "",
        ]
    )
    if publish_note:
        md_lines.extend([f"> 发布说明：{_escape_md_inline(publish_note)}", ""])

    for idx, block in enumerate(frozen_blocks, start=1):
        b_title = str(block.get("title") or f"内容块 {idx}")
        md_lines.append(f"## {_escape_md_inline(b_title)}")
        md_lines.append("")
        if block.get("block_type") == "image":
            img_fid = str(block.get("image_file_id") or "")
            img_alt = str(block.get("image_alt") or b_title)
            md_lines.append(f"![{_escape_md_inline(img_alt)}](report-image://{_escape_md_inline(img_fid)})")
            md_lines.append("")
            if block.get("image_caption"):
                md_lines.append(f"*{_escape_md_inline(block['image_caption'])}*")
                md_lines.append("")
            continue
        if block.get("block_type") == "ai_conclusion":
            if block.get("conclusion_category"):
                cat = str(block["conclusion_category"])
                md_lines.append(f"**结论分类**：{_escape_md_inline(_CONCLUSION_CATEGORY_LABELS.get(cat, cat))}")
                md_lines.append("")
            if str(block.get("status", "ok")) == "unverified":
                unverified_msg = str(block.get("message") or "人工手填未绑定计算依据")
                md_lines.append(f"> **隔离提示**：{_escape_md_inline(unverified_msg)}")
                md_lines.append("")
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
                md_lines.append(f"> **人工手填说明**：{_escape_md_inline(manual_notice)}")
                if isinstance(raw_ev, Mapping):
                    ev_bits_md: list[str] = []
                    if raw_ev.get("run_id"):
                        ev_bits_md.append(f"运行号 `{raw_ev['run_id']}`")
                    if raw_ev.get("port"):
                        ev_bits_md.append(f"端口 `{raw_ev['port']}`")
                    if isinstance(raw_ev.get("parameter_values"), Mapping) and raw_ev["parameter_values"]:
                        params_str = json.dumps(
                            _json_safe(raw_ev["parameter_values"]), ensure_ascii=False, sort_keys=True
                        )
                        ev_bits_md.append(f"生效参数 `{params_str}`")
                    if ev_bits_md:
                        md_lines.append(f"> 同次运行依据：{' · '.join(_escape_md_inline(b) for b in ev_bits_md)}")
                md_lines.append("")
        if block.get("content"):
            if block.get("block_type") == "text":
                md_lines.append(_render_text_content_md_with_images(str(block["content"])))
            else:
                md_lines.append(_escape_md_inline(block["content"]))
            md_lines.append("")
        if block.get("evidence_note"):
            md_lines.append(f"*口径与局限说明：{_escape_md_inline(block['evidence_note'])}*")
            md_lines.append("")
        if block.get("suppressed") or block.get("status") == "suppressed":
            md_lines.extend(["> 该块已触发最小分组样本数保护，数值已以“—”隐藏。", ""])
        elif block.get("rows"):
            cols = list((block.get("columns") or {}).keys())
            if not cols and isinstance(block["rows"][0], Mapping):
                cols = [str(k) for k in block["rows"][0]]
            if cols:
                md_lines.append("| " + " | ".join(_escape_md_cell(c) for c in cols) + " |")
                md_lines.append("| " + " | ".join("---" for _ in cols) + " |")
                md_lines.extend(
                    "| " + " | ".join(_escape_md_cell(r.get(c)) for c in cols) + " |"
                    for r in block["rows"]
                    if isinstance(r, Mapping)
                )
                md_lines.append("")
        if block.get("canvas_id"):
            md_lines.append(
                f"- 追溯来源：画布 `{_escape_md_inline(block.get('canvas_id'))}` "
                f"(v{_escape_md_inline(block.get('canvas_version', ''))}) / "
                f"节点 `{_escape_md_inline(block.get('node_id', ''))}` / "
                f"结果摘要 `{_escape_md_inline(block.get('result_sha256') or '')}`"
            )
            md_lines.append("")

    rules_text = json.dumps(_json_safe(rule_versions), ensure_ascii=False, sort_keys=True)
    md_lines.extend(
        [
            "## 冻结复核依据",
            "",
            "| 复核项目 | 复核取值 |",
            "| --- | --- |",
            f"| 报告编号 | {_escape_md_cell(report_id)} |",
            f"| 发布版本 | {publish_version} |",
            f"| 快照 SHA-256 | {_escape_md_cell(snapshot_sha256)} |",
            f"| 发布时间 | {_escape_md_cell(published_ts)} |",
            f"| 导出时间 | {_escape_md_cell(exported_ts)} |",
            f"| 规则与配置版本 | {_escape_md_cell(rules_text)} |",
        ]
    )
    for idx, src in enumerate(sources, start=1):
        if isinstance(src, Mapping):
            compact = {
                "canvas_id": src.get("canvas_id"),
                "canvas_version": src.get("canvas_version"),
                "dataset_id": src.get("dataset_id"),
                "dataset_version": src.get("dataset_version"),
                "input_version": src.get("input_version"),
                "row_scope_mode": src.get("row_scope_mode"),
                "required_operations": src.get("required_operations"),
            }
            compact_text = json.dumps(_json_safe(compact), ensure_ascii=False, sort_keys=True)
            md_lines.append(f"| 来源证据 {idx} | {_escape_md_cell(compact_text)} |")
    for idx, img_ev in enumerate(images_ev, start=1):
        if isinstance(img_ev, Mapping):
            img_compact = json.dumps(
                _json_safe(
                    {
                        "file_id": img_ev.get("file_id"),
                        "sha256": img_ev.get("sha256"),
                        "mime_type": img_ev.get("mime_type"),
                        "retention_policy": img_ev.get("retention_policy"),
                    }
                ),
                ensure_ascii=False,
                sort_keys=True,
            )
            md_lines.append(f"| 受控图片证据 {idx} | {_escape_md_cell(img_compact)} |")
    if brand_style and brand_style.get("footer_text"):
        md_lines.extend(["", "---", "", _escape_md_inline(brand_style["footer_text"])])
    md_lines.append("")
    return "\n".join(md_lines).encode("utf-8"), media_type


async def render_report_snapshot_export_async(
    fmt: str | ReportExportFormat,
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
    embedded_images: Mapping[str, tuple[str, bytes]] | None = None,
    settings: Settings | None = None,
) -> tuple[bytes, str]:
    """将不可变静态报告快照渲染为全部 6 种正式导出格式（HTML / Markdown / JSON / PDF / Word / PPT）。"""
    key = _normalize_format_key(fmt)
    if key in {ReportExportFormat.HTML.value, ReportExportFormat.MD.value, ReportExportFormat.JSON.value}:
        return render_report_snapshot_export(
            key,
            report_id=report_id,
            title=title,
            publish_version=publish_version,
            publish_note=publish_note,
            snapshot_sha256=snapshot_sha256,
            published_at=published_at,
            watermark_text=watermark_text,
            frozen_blocks=frozen_blocks,
            evidence_payload=evidence_payload,
            exported_at=exported_at,
            embedded_images=embedded_images,
        )
    if key not in {ReportExportFormat.PDF.value, ReportExportFormat.DOCX.value, ReportExportFormat.PPTX.value}:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"不支持的报告快照导出格式：{fmt}")

    media_type = media_type_for_export_format(key)
    if key == ReportExportFormat.PDF.value:
        html_bytes, _ = render_report_snapshot_export(
            ReportExportFormat.HTML,
            report_id=report_id,
            title=title,
            publish_version=publish_version,
            publish_note=publish_note,
            snapshot_sha256=snapshot_sha256,
            published_at=published_at,
            watermark_text=watermark_text,
            frozen_blocks=frozen_blocks,
            evidence_payload=evidence_payload,
            exported_at=exported_at,
            embedded_images=embedded_images,
        )
        raw = await render_report_pdf_bytes(
            report_html_bytes=html_bytes,
            frozen_blocks=frozen_blocks,
            watermark_text=watermark_text,
            snapshot_sha256=snapshot_sha256,
            settings=settings,
        )
        return raw, media_type
    if key == ReportExportFormat.DOCX.value:
        raw = await render_report_docx_bytes(
            report_id=report_id,
            title=title,
            publish_version=publish_version,
            publish_note=publish_note,
            snapshot_sha256=snapshot_sha256,
            published_at=published_at,
            watermark_text=watermark_text,
            frozen_blocks=frozen_blocks,
            evidence_payload=evidence_payload,
            exported_at=exported_at,
            embedded_images=embedded_images,
            settings=settings,
        )
        return raw, media_type
    raw = await render_report_pptx_bytes(
        report_id=report_id,
        title=title,
        publish_version=publish_version,
        publish_note=publish_note,
        snapshot_sha256=snapshot_sha256,
        published_at=published_at,
        watermark_text=watermark_text,
        frozen_blocks=frozen_blocks,
        evidence_payload=evidence_payload,
        exported_at=exported_at,
        embedded_images=embedded_images,
        settings=settings,
    )
    return raw, media_type


__all__ = [
    "CSV_MEDIA_TYPE",
    "DOCX_MEDIA_TYPE",
    "HTML_MEDIA_TYPE",
    "JSON_MEDIA_TYPE",
    "MARKDOWN_MEDIA_TYPE",
    "PARQUET_MEDIA_TYPE",
    "PDF_MEDIA_TYPE",
    "PNG_MEDIA_TYPE",
    "PPTX_MEDIA_TYPE",
    "SVG_MEDIA_TYPE",
    "XLSX_MEDIA_TYPE",
    "file_extension_for_export_format",
    "media_type_for_export_format",
    "render_canvas_json_export",
    "render_extended_export",
    "render_extended_export_async",
    "render_html_export",
    "render_json_export",
    "render_markdown_export",
    "render_parquet_export",
    "render_report_snapshot_export",
    "render_report_snapshot_export_async",
]
