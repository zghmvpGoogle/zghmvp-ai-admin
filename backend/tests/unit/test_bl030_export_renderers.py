"""BL-030 静态图（SVG/PNG）与可编辑办公文档（PDF/Word/PPT）渲染器数据忠实性与隔离安全单测。"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import threading
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import docx
import polars as pl
import pptx
import pytest
from PIL import Image
from pydantic import SecretStr

from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.modules.analysis.renderer_client import render_html_via_isolated_renderer
from app.modules.analysis.visual_office_renderers import (
    OFFLINE_RENDER_CSP_META,
    render_frame_docx_bytes,
    render_frame_pdf_bytes,
    render_frame_png_bytes,
    render_frame_pptx_bytes,
    render_frame_svg_bytes,
    render_report_docx_bytes,
    render_report_pptx_bytes,
    render_rows_to_svg,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_RENDERER_SERVER_PATH = _REPO_ROOT / "deploy" / "renderer" / "renderer_server.py"
_SAMPLE_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"


def _make_settings(
    tmp_path: Path,
    *,
    app_env: AppEnv = AppEnv.TEST,
    renderer_service_url: str | None = None,
) -> Settings:
    return Settings(
        platform_database_url=SecretStr("postgresql+psycopg://postgres:postgres@127.0.0.1:5432/platform_test"),
        token_signing_key=SecretStr("k" * 32),
        config_encryption_key=SecretStr(generate_encryption_key()),
        app_env=app_env,
        file_storage_root=tmp_path,
        renderer_service_url=renderer_service_url,
    )


def _base_evidence() -> dict[str, Any]:
    return {
        "canvas_id": str(uuid4()),
        "canvas_name": "全国市场分析画布",
        "canvas_version": 7,
        "node_id": "n_chart_1",
        "port": "out",
        "run_id": str(uuid4()),
        "result_sha256": _SAMPLE_SHA,
        "plan_sha256": "f" * 64,
        "rule_versions": {"r1": 2},
        "sources": [{"dataset_id": str(uuid4()), "name": "区域销售汇总", "version": 3, "row_scope_mode": "all"}],
    }


def _tiny_png_bytes(color: tuple[int, int, int] = (37, 99, 235)) -> bytes:
    img = Image.new("RGB", (64, 48), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _assert_valid_ooxml_zip(raw_bytes: bytes) -> None:
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        names = zf.namelist()
        assert names
        assert not any(
            "vbaproject" in n.lower()
            or "activex" in n.lower()
            or "embeddings/" in n.lower()
            or "oleobject" in n.lower()
            or (n.lower().endswith(".bin") and "printersettings/" not in n.lower())
            for n in names
        )
        for name in names:
            if name.endswith((".xml", ".rels")):
                ET.fromstring(zf.read(name))


def _svg_elements_by_local(root: ET.Element, local_name: str) -> list[ET.Element]:
    return [el for el in root.iter() if el.tag.rsplit("}", 1)[-1] == local_name]


def _extract_docx_all_text(raw_bytes: bytes) -> str:
    doc = docx.Document(io.BytesIO(raw_bytes))
    chunks: list[str] = []
    for sec in doc.sections:
        chunks.extend(p.text for p in sec.header.paragraphs)
        chunks.extend(p.text for p in sec.footer.paragraphs)
    chunks.extend(p.text for p in doc.paragraphs)
    for tbl in doc.tables:
        for row in tbl.rows:
            chunks.extend(cell.text for cell in row.cells)
    return "\n".join(chunks)


def _extract_pptx_all_text(raw_bytes: bytes) -> tuple[list[str], str]:
    prs = pptx.Presentation(io.BytesIO(raw_bytes))
    per_slide: list[str] = []
    for slide in prs.slides:
        parts: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                parts.append(shape.text_frame.text)
            if shape.has_table:
                for row in shape.table.rows:
                    parts.extend(cell.text for cell in row.cells)
        per_slide.append("\n".join(parts))
    return per_slide, "\n".join(per_slide)


def test_svg_xss_escape_and_xml_well_formed() -> None:
    svg = render_rows_to_svg(
        title='华东<script>alert("xss")</script> & "趋势"\x00\x0b',
        columns=["区域", "销售额"],
        rows=[{"区域": "<img onerror=alert(1)>", "销售额": 1234}],
        total_row_count=1,
        suppressed=False,
        watermark_text="内部机密 <script>bad()</script>",
        provenance_line=f"SHA-256：{_SAMPLE_SHA}",
    )
    root = ET.fromstring(svg.encode())
    assert root.tag.endswith("svg")
    assert not _svg_elements_by_local(root, "script")
    assert "<script>" not in svg
    assert "Noto Sans CJK SC" in svg
    assert _SAMPLE_SHA in svg


def test_pie_11_equal_categories_uses_full_denominator_with_other_slice() -> None:
    rows = [{"cat": f"分类{i:02d}", "val": 100} for i in range(1, 12)]
    svg = render_rows_to_svg(
        title="十一类均分饼图",
        columns=["cat", "val"],
        rows=rows,
        total_row_count=11,
        suppressed=False,
        watermark_text="内部复核",
        provenance_line="test",
        chart_config={"chart_type": "pie", "x_field": "cat", "measures": ["val"]},
    )
    ET.fromstring(svg.encode())
    # 11 个等值分类：单类真实占比 100/1100 = 9.09%，绝不可误报为 10.0% / 10.00%
    assert "9.09%" in svg
    assert "10.00%" not in svg
    assert "10.0%" not in svg
    assert "其他（含 2 项）：200（18.18%）" in svg
    assert "共 11 项（展示前 9 项 + 其他 2 项）" in svg
    assert "占比分母为全量合计 1,100" in svg


def test_pie_refuses_truncated_input_and_negative_values() -> None:
    partial_rows = [{"cat": f"C{i}", "val": 10} for i in range(10)]
    svg_partial = render_rows_to_svg(
        title="截断饼图",
        columns=["cat", "val"],
        rows=partial_rows,
        total_row_count=50,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "pie", "x_field": "cat", "measures": ["val"]},
    )
    root_p = ET.fromstring(svg_partial.encode())
    assert not _svg_elements_by_local(root_p, "path")
    assert "无法基于全量分母准确计算饼图占比" in svg_partial

    neg_svg = render_rows_to_svg(
        title="含负值饼图",
        columns=["cat", "val"],
        rows=[{"cat": "盈利", "val": 100}, {"cat": "亏损", "val": -20}],
        total_row_count=2,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "pie", "x_field": "cat", "measures": ["val"]},
    )
    root_n = ET.fromstring(neg_svg.encode())
    assert not _svg_elements_by_local(root_n, "path")
    assert "包含负值" in neg_svg


def test_pie_frame_export_over_300_rows_keeps_full_denominator() -> None:
    frame = pl.DataFrame(
        {
            "cat": [f"大类{i % 11}" for i in range(352)],
            "val": [10] * 352,
        }
    )
    svg_bytes = render_frame_svg_bytes(
        frame=frame,
        suppressed=False,
        watermark_text="wm",
        export_id=uuid4(),
        evidence_payload=_base_evidence(),
        exported_at=datetime(2026, 12, 18, 8, 0, tzinfo=UTC),
        chart_config={"chart_type": "pie", "x_field": "cat", "measures": ["val"]},
    )
    svg = svg_bytes.decode("utf-8")
    assert "9.09%" in svg
    assert "占比分母为全量合计 3,520" in svg
    assert "无法基于全量分母" not in svg


def test_dimension_zero_false_empty_string_and_null_stay_distinct() -> None:
    rows = [
        {"flag": 0, "cnt": 10},
        {"flag": False, "cnt": 20},
        {"flag": "", "cnt": 30},
        {"flag": None, "cnt": 40},
    ]
    svg_bar = render_rows_to_svg(
        title="维度边界值柱状图",
        columns=["flag", "cnt"],
        rows=rows,
        total_row_count=4,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "bar", "x_field": "flag", "measures": ["cnt"]},
    )
    root = ET.fromstring(svg_bar.encode())
    texts = [el.text for el in _svg_elements_by_local(root, "text") if el.text]
    assert "0" in texts
    assert "否" in texts
    assert "（空串）" in texts
    assert texts.count("空值") == 1

    # KPI 卡片中 0 / False / None 同样严格区分
    svg_kpi = render_rows_to_svg(
        title="KPI 边界值",
        columns=["zero_col", "bool_col", "null_col"],
        rows=[{"zero_col": 0, "bool_col": False, "null_col": None}],
        total_row_count=1,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "kpi", "measures": ["zero_col", "bool_col", "null_col"]},
    )
    kpi_root = ET.fromstring(svg_kpi.encode())
    kpi_texts = [el.text for el in _svg_elements_by_local(kpi_root, "text") if el.text]
    assert "0" in kpi_texts
    assert "否" in kpi_texts
    assert "空值" in kpi_texts


def test_bar_line_area_and_funnel_preserve_null_gaps_and_real_zero() -> None:
    rows = [
        {"step": "阶段1", "val": 100},
        {"step": "阶段2", "val": 0},
        {"step": "阶段3", "val": None},
        {"step": "阶段4", "val": 40},
        {"step": "阶段5", "val": 60},
    ]
    # 折线图：在阶段3处断开，产生 2 段 polyline，仅 4 个圆点，不可用 0 连通
    svg_line = render_rows_to_svg(
        title="空值断点折线图",
        columns=["step", "val"],
        rows=rows,
        total_row_count=5,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "line", "x_field": "step", "measures": ["val"]},
    )
    line_root = ET.fromstring(svg_line.encode())
    assert len(_svg_elements_by_local(line_root, "polyline")) == 2
    assert len(_svg_elements_by_local(line_root, "circle")) == 4
    assert "含 1 处空值（已断开连线）" in svg_line

    # 柱状图：真实 0 绘 data-zero="true" 与数值 0，NULL 绘虚线与「空」
    svg_bar = render_rows_to_svg(
        title="空值与零柱状图",
        columns=["step", "val"],
        rows=rows,
        total_row_count=5,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "bar", "x_field": "step", "measures": ["val"]},
    )
    bar_root = ET.fromstring(svg_bar.encode())
    zero_rects = [el for el in _svg_elements_by_local(bar_root, "rect") if el.attrib.get("data-zero") == "true"]
    assert len(zero_rects) == 1
    assert "含 1 处空值（已留空）" in svg_bar
    assert ">空</text>" in svg_bar

    # 漏斗图：阶段3必须标「空值（缺失）」而非 0，阶段2标「0」
    svg_funnel = render_rows_to_svg(
        title="空值与零漏斗图",
        columns=["step", "val"],
        rows=rows,
        total_row_count=5,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "funnel", "x_field": "step", "measures": ["val"]},
    )
    ET.fromstring(svg_funnel.encode())
    assert "阶段3 · 空值（缺失）" in svg_funnel
    assert "阶段2 · 0" in svg_funnel
    assert "含 1 项空值（未按 0 填充）" in svg_funnel


def test_heatmap_preserves_same_prefix_keys_and_distinguishes_zero_vs_null() -> None:
    x1 = "华东大区核心渠道重点门店A"
    x2 = "华东大区核心渠道重点门店B"
    y1 = "一季度核心品类拉新活动甲"
    y2 = "一季度核心品类拉新活动乙"
    rows = [
        {"store": x1, "camp": y1, "amt": 111},
        {"store": x2, "camp": y1, "amt": 222},
        {"store": x1, "camp": y2, "amt": 0},
        {"store": x2, "camp": y2, "amt": None},
    ]
    svg = render_rows_to_svg(
        title="同前缀热力图",
        columns=["store", "camp", "amt"],
        rows=rows,
        total_row_count=4,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "heatmap", "x_field": "store", "y_field": "camp", "measures": ["amt"]},
    )
    root = ET.fromstring(svg.encode())
    texts = [el.text for el in _svg_elements_by_local(root, "text") if el.text]
    assert "111" in texts
    assert "222" in texts
    assert "0" in texts
    assert "空" in texts
    # 两个同前缀门店的展示刻度也必须相互区分（含尾部 A / B）
    assert any("门店A" in t for t in texts)
    assert any("门店B" in t for t in texts)


def test_chart_specific_truncation_disclosures_and_refusal_to_swap_metrics() -> None:
    # 表格兜底：声明 12 行 6 列而非通用前 20 项
    str_cols = [f"列{i}" for i in range(9)]
    str_rows = [{c: f"值{r}_{c}" for c in str_cols} for r in range(25)]
    svg_tbl = render_rows_to_svg(
        title="多列摘要表",
        columns=str_cols,
        rows=str_rows,
        total_row_count=25,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
    )
    assert "静态摘要表展示前 12 行、前 6 列" in svg_tbl
    assert "前 20 项" not in svg_tbl

    # 显式配置的度量列不存在时拒绝静默替换其他数值列
    svg_bad = render_rows_to_svg(
        title="缺失指标校验",
        columns=["region", "other_metric"],
        rows=[{"region": "华东", "other_metric": 9999}],
        total_row_count=1,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "bar", "x_field": "region", "measures": ["missing_metric"]},
    )
    assert "已拒绝静默替换其他指标" in svg_bad
    assert "9,999" not in svg_bad

    # 散点图仅 1 个度量时拒绝静默降级为柱状图
    svg_bad_scatter = render_rows_to_svg(
        title="非法散点图",
        columns=["region", "only_m"],
        rows=[{"region": "华东", "only_m": 88}],
        total_row_count=1,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "scatter", "measures": ["only_m"]},
    )
    assert "已拒绝静默降级为其他图型" in svg_bad_scatter

    # ChartConfig 正式字段名（axis / secondary_axis / table / boxplot）完整兼容
    svg_box = render_rows_to_svg(
        title="箱线图分布",
        columns=["grp", "score"],
        rows=[
            {"grp": "组A", "score": 10},
            {"grp": "组A", "score": 20},
            {"grp": "组A", "score": 30},
            {"grp": "组A", "score": None},
            {"grp": 0, "score": 0},
            {"grp": 0, "score": 50},
        ],
        total_row_count=6,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "boxplot", "axis": "grp", "measures": ["score"]},
    )
    box_root = ET.fromstring(svg_box.encode())
    assert "不含 1 处空值" in svg_box
    assert "0" in [el.text for el in _svg_elements_by_local(box_root, "text") if el.text]

    svg_explicit_tbl = render_rows_to_svg(
        title="显式表格图型",
        columns=["a", "b"],
        rows=[{"a": 1, "b": 2}],
        total_row_count=1,
        suppressed=False,
        watermark_text="wm",
        provenance_line="prov",
        chart_config={"chart_type": "table", "measures": ["b"]},
    )
    ET.fromstring(svg_explicit_tbl.encode())
    assert "静态摘要表（完整展示）" in svg_explicit_tbl


def test_docx_and_pptx_page_numbers_truncation_banners_full_sha_and_suppression(tmp_path: Path) -> None:
    asyncio.run(_run_docx_and_pptx_page_numbers_truncation_banners_full_sha_and_suppression(tmp_path))


async def _run_docx_and_pptx_page_numbers_truncation_banners_full_sha_and_suppression(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    now = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)

    # 1. Word 超过 500 行、15 列：可见行列截断提示 + OOXML PAGE/NUMPAGES 页码 + 完整 SHA-256 + 剔除非法控制字符
    wide_data = {f"指标列{i}": [f"行{r}\x00值" if i == 0 else r + i for r in range(520)] for i in range(18)}
    wide_frame = pl.DataFrame(wide_data)
    docx_bytes = await render_frame_docx_bytes(
        frame=wide_frame,
        suppressed=False,
        watermark_text="内部机密 · 测试租户",
        export_id=uuid4(),
        evidence_payload=_base_evidence(),
        exported_at=now,
        settings=settings,
        embed_visual_png=False,
    )
    _assert_valid_ooxml_zip(docx_bytes)
    docx_txt = _extract_docx_all_text(docx_bytes)
    assert "表格截断说明" in docx_txt
    assert "前 500 行、前 15 列" in docx_txt
    assert _SAMPLE_SHA in docx_txt
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        footer_xml = b"".join(zf.read(n) for n in zf.namelist() if "footer" in n and n.endswith(".xml")).decode()
        assert "PAGE" in footer_xml
        assert "NUMPAGES" in footer_xml

    # 2. PPTX 超过 12 行、7 列：可见行列截断条 + 全页真实页码「第 i / N 页」+ 完整 SHA-256 不截断
    ppt_data = {f"列{i}": [r * 10 + i for r in range(20)] for i in range(10)}
    ppt_frame = pl.DataFrame(ppt_data)
    pptx_bytes = await render_frame_pptx_bytes(
        frame=ppt_frame,
        suppressed=False,
        watermark_text="内部机密 · 演示水印",
        export_id=uuid4(),
        evidence_payload=_base_evidence(),
        exported_at=now,
        settings=settings,
    )
    _assert_valid_ooxml_zip(pptx_bytes)
    slides_txt, full_ppt_txt = _extract_pptx_all_text(pptx_bytes)
    assert len(slides_txt) == 4
    for idx, st in enumerate(slides_txt, start=1):
        assert f"第 {idx} / 4 页" in st
    assert "【截断说明】表格共 20 行 10 列，本页展示前 12 行、前 7 列" in full_ppt_txt
    assert _SAMPLE_SHA in full_ppt_txt

    # 3. 0 行 PPTX 仍维持准确页码（3 页：第 1/3、2/3、3/3 页，绝无错位页码）
    empty_frame = pl.DataFrame({"a": pl.Series([], dtype=pl.Int64)})
    empty_ppt = await render_frame_pptx_bytes(
        frame=empty_frame,
        suppressed=False,
        watermark_text="wm",
        export_id=uuid4(),
        evidence_payload=_base_evidence(),
        exported_at=now,
        settings=settings,
    )
    empty_slides, _ = _extract_pptx_all_text(empty_ppt)
    assert len(empty_slides) == 3
    for idx, st in enumerate(empty_slides, start=1):
        assert f"第 {idx} / 3 页" in st

    # 4. 小样本保护零泄露（SVG / DOCX / PPTX 均不出现秘密数值 88481234）
    secret_frame = pl.DataFrame({"dept": ["涉密小组"], "salary_sum": [88481234]})
    sup_svg = render_frame_svg_bytes(
        frame=secret_frame,
        suppressed=True,
        watermark_text="wm",
        export_id=uuid4(),
        evidence_payload=_base_evidence(),
        exported_at=now,
    ).decode("utf-8")
    assert "88481234" not in sup_svg
    assert "8,848.12万" not in sup_svg
    assert "—" in sup_svg

    sup_docx = await render_frame_docx_bytes(
        frame=secret_frame,
        suppressed=True,
        watermark_text="wm",
        export_id=uuid4(),
        evidence_payload=_base_evidence(),
        exported_at=now,
        settings=settings,
    )
    assert "88481234" not in _extract_docx_all_text(sup_docx)
    assert "小样本保护" in _extract_docx_all_text(sup_docx)

    sup_pptx = await render_frame_pptx_bytes(
        frame=secret_frame,
        suppressed=True,
        watermark_text="wm",
        export_id=uuid4(),
        evidence_payload=_base_evidence(),
        exported_at=now,
        settings=settings,
    )
    _, sup_ppt_txt = _extract_pptx_all_text(sup_pptx)
    assert "88481234" not in sup_ppt_txt
    assert "小样本保护" in sup_ppt_txt


def test_report_docx_and_pptx_preserve_unverified_isolation_and_truncation_notices(tmp_path: Path) -> None:
    asyncio.run(_run_report_docx_and_pptx_preserve_unverified_isolation_and_truncation_notices(tmp_path))


async def _run_report_docx_and_pptx_preserve_unverified_isolation_and_truncation_notices(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    now = datetime(2026, 12, 18, 9, 30, tzinfo=UTC)
    logo_id = str(uuid4())
    img_id = str(uuid4())
    logo_png = _tiny_png_bytes((29, 78, 216))
    body_png = _tiny_png_bytes((13, 148, 136))
    embedded = {
        f"brand_logo:{logo_id}": ("image/png", logo_png),
        img_id: ("image/png", body_png),
    }
    cols = {f"列{i}": "text" for i in range(9)}
    rows = [{f"列{i}": f"R{r}C{i}" for i in range(9)} for r in range(15)]
    blocks = [
        {
            "title": "未绑定人工结论",
            "block_type": "ai_conclusion",
            "status": "unverified",
            "conclusion_category": "hypothesis",
            "message": "人工手填未绑定计算依据，禁止冒充已验结论",
            "content": "手填正文：" + ("超长说明" * 200),
        },
        {
            "title": "大表格快照块",
            "block_type": "canvas_table",
            "status": "ok",
            "columns": cols,
            "rows": rows,
            "row_count": 620,
        },
        {
            "title": "受控插图块",
            "block_type": "image",
            "status": "ok",
            "image_file_id": img_id,
            "image_caption": "门店看板附图",
        },
    ]
    evidence = {
        "brand_style": {
            "header_title": "星河市场洞察",
            "footer_text": "机密内部汇报",
            "accent_color": "#0F766E",
            "logo_file_id": logo_id,
        },
        "rule_versions": {"r": 1},
        "sources": [{"dataset_id": str(uuid4()), "name": "渠道台账"}],
        "images": [{"file_id": img_id, "sha256": "e" * 64}],
    }

    rep_docx = await render_report_docx_bytes(
        report_id=uuid4(),
        title="季度经营分析报告",
        publish_version=3,
        publish_note="经业务复核签发",
        snapshot_sha256=_SAMPLE_SHA,
        published_at=now,
        watermark_text="内部机密 · 张三",
        frozen_blocks=blocks,
        evidence_payload=evidence,
        exported_at=now,
        embedded_images=embedded,
        settings=settings,
    )
    _assert_valid_ooxml_zip(rep_docx)
    d_txt = _extract_docx_all_text(rep_docx)
    assert "星河市场洞察" in d_txt
    assert "人工手填未绑定计算依据" in d_txt
    assert "表格截断说明" in d_txt
    assert "620 行 9 列" in d_txt
    assert _SAMPLE_SHA in d_txt

    rep_pptx = await render_report_pptx_bytes(
        report_id=uuid4(),
        title="季度经营分析报告",
        publish_version=3,
        publish_note="经业务复核签发",
        snapshot_sha256=_SAMPLE_SHA,
        published_at=now,
        watermark_text="内部机密 · 张三",
        frozen_blocks=blocks,
        evidence_payload=evidence,
        exported_at=now,
        embedded_images=embedded,
        settings=settings,
    )
    _assert_valid_ooxml_zip(rep_pptx)
    p_slides, p_txt = _extract_pptx_all_text(rep_pptx)
    assert len(p_slides) == 5
    for idx, st in enumerate(p_slides, start=1):
        assert f"第 {idx} / 5 页" in st
    assert "隔离提示：人工手填未绑定计算依据" in p_txt
    assert "正文超出单页演示容量已截断" in p_txt
    assert "【截断说明】表格共 620 行 9 列，本页展示前 12 行、前 7 列" in p_txt
    assert _SAMPLE_SHA in p_txt


def test_production_env_rejects_missing_renderer_service_url_fail_fast(tmp_path: Path) -> None:
    asyncio.run(_run_production_env_rejects_missing_renderer_service_url_fail_fast(tmp_path))


async def _run_production_env_rejects_missing_renderer_service_url_fail_fast(tmp_path: Path) -> None:
    prod_settings = _make_settings(tmp_path, app_env=AppEnv.PRODUCTION, renderer_service_url=None)
    html = f"<!DOCTYPE html><html><head>{OFFLINE_RENDER_CSP_META}</head><body>ok</body></html>"
    with pytest.raises(AppError) as exc_info:
        await render_html_via_isolated_renderer(html_doc=html, mode="png", settings=prod_settings)
    assert exc_info.value.code is ErrorCode.ANALYSIS_ISOLATION
    assert exc_info.value.detail is not None
    assert exc_info.value.detail.get("reason") == "production_renderer_service_required"


def test_real_isolated_renderer_sidecar_png_pdf_and_ssrf_zero_hits(tmp_path: Path) -> None:
    asyncio.run(_run_real_isolated_renderer_sidecar_png_pdf_and_ssrf_zero_hits(tmp_path))


async def _run_real_isolated_renderer_sidecar_png_pdf_and_ssrf_zero_hits(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("renderer_server_mod", _RENDERER_SERVER_PATH)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 启动本地 SSRF 探针服务，验证隔离 sidecar 0 命中
    probe_hits: list[str] = []

    class _ProbeHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            probe_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"probe")

        def log_message(self, format: str, *args: object) -> None:
            return

    probe_srv = HTTPServer(("127.0.0.1", 0), _ProbeHandler)
    probe_port = probe_srv.server_address[1]
    probe_thread = threading.Thread(target=probe_srv.serve_forever, daemon=True)
    probe_thread.start()

    renderer_srv = mod.create_renderer_server("127.0.0.1", 0)
    renderer_port = renderer_srv.server_address[1]
    renderer_thread = threading.Thread(target=renderer_srv.serve_forever, daemon=True)
    renderer_thread.start()

    try:
        prod_settings = _make_settings(
            tmp_path,
            app_env=AppEnv.PRODUCTION,
            renderer_service_url=f"http://127.0.0.1:{renderer_port}",
        )
        frame = pl.DataFrame({"区域": ["华东", "华南", "华北"], "营收": [1200, 980, 760]})
        now = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)

        png_bytes = await render_frame_png_bytes(
            frame=frame,
            suppressed=False,
            watermark_text="内部机密 · 生产侧车验证",
            export_id=uuid4(),
            evidence_payload=_base_evidence(),
            exported_at=now,
            settings=prod_settings,
            chart_config={"chart_type": "bar", "x_field": "区域", "measures": ["营收"]},
        )
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        with Image.open(io.BytesIO(png_bytes)) as im:
            assert im.size == (1920, 1080)
            lo, hi = im.convert("L").getextrema()
            assert isinstance(lo, (int, float))
            assert isinstance(hi, (int, float))
            assert hi > lo

        raw_html = (
            "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'></head>"
            "<body><h1>市场分析正式报告</h1><p>中文内容验证</p></body></html>"
        ).encode()
        pdf_bytes = await render_frame_pdf_bytes(
            html_bytes=raw_html,
            frame=frame,
            suppressed=False,
            watermark_text="内部机密 · 生产侧车验证",
            export_id=uuid4(),
            evidence_payload=_base_evidence(),
            exported_at=now,
            settings=prod_settings,
        )
        assert pdf_bytes.startswith(b"%PDF-")
        assert b"%%EOF" in pdf_bytes[-2048:]

        # 含恶意外部图片、脚本、XHR 请求的 HTML 经侧车四层隔离后探针必须 0 命中
        ssrf_html = (
            f"<!DOCTYPE html><html><head><meta charset='utf-8'>{OFFLINE_RENDER_CSP_META}</head><body>"
            f"<img src='http://127.0.0.1:{probe_port}/ssrf-img'/>"
            f"<script src='http://127.0.0.1:{probe_port}/ssrf-js'></script>"
            f"<script>fetch('http://127.0.0.1:{probe_port}/ssrf-fetch');</script>"
            "<p>安全渲染正文</p></body></html>"
        )
        safe_png = await render_html_via_isolated_renderer(
            html_doc=ssrf_html,
            mode="png",
            settings=prod_settings,
            width=400,
            height=200,
            device_scale_factor=1.0,
        )
        assert safe_png.startswith(b"\x89PNG\r\n\x1a\n")
        assert probe_hits == []

        # 缺少离线 CSP 声明被侧车拒绝（400 -> ANALYSIS_ISOLATION）
        with pytest.raises(AppError) as exc_info:
            await render_html_via_isolated_renderer(
                html_doc="<html><body>no csp</body></html>",
                mode="png",
                settings=prod_settings,
            )
        assert exc_info.value.code is ErrorCode.ANALYSIS_ISOLATION
    finally:
        renderer_srv.shutdown()
        renderer_srv.server_close()
        probe_srv.shutdown()
        probe_srv.server_close()
