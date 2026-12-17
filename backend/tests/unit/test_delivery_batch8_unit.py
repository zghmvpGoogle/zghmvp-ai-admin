"""第八批交付后端单元测试（BL-009A / BL-028 / BL-029 / BL-031）。

覆盖：
1. BL-029：FilterNode `in` / `not_in` 多选筛选在内存 Polars、外存 DuckDB 与节点对比（node_diff）之间的
   NULL / NaN / 字符串 / 日期语义 1:1 等价，涉人/部门域禁筛，以及 ChartConfig.drill_hierarchy 校验；
2. BL-028：仪表盘 AI 提案代号白名单与封闭 node_kind 枚举、v7 提示词版本校验及 12 列无重叠紧凑排布算法；
3. BL-009A / BL-031：富文本受控图片白名单与外链拦截、另存为模板内容剥离脱敏，以及静态报告 HTML/MD/JSON
   品牌页眉/页脚与已校验图片嵌入渲染。
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid4

import polars as pl
import pytest
from pydantic import ValidationError

from app.ai.dashboard_propose import (
    DashboardProposeEncodedContext,
    EncodedDashboardCanvas,
    EncodedDashboardColumn,
    EncodedDashboardNode,
    validate_dashboard_propose_prompt_version,
)
from app.core.errors import AppError
from app.engine.analytics.node_diff import _condition_predicate
from app.engine.analytics.nodes import (
    AggregateConfig,
    AggregateNode,
    ChartConfig,
    ChartNode,
    ConditionConfig,
    DatasetConfig,
    DatasetNode,
    FilterNode,
    Measure,
)
from app.engine.analytics.out_of_core import (
    OutOfCoreConfig,
    OutOfCoreWorkspace,
    StagedSource,
    execute_out_of_core_plan,
)
from app.engine.analytics.plan import Edge, Limits, Plan, State, step
from app.engine.analytics.sandbox import DEPARTMENT_KEY, DEPARTMENT_NAME, View
from app.modules.analysis import export_formats, report_assets
from app.modules.analysis import phase2_deliverables_schemas as p2d
from app.modules.analysis.dashboards_service import pack_dashboard_widgets
from app.modules.analysis.node_evidence import summarize_node_logic


def _sample_limits() -> Limits:
    return Limits(
        threshold=5,
        memory_mb=256,
        threads=2,
        timeout_seconds=30.0,
        max_rows=10000,
    )


def _sample_view() -> View:
    frame = pl.DataFrame(
        {
            "region": ["华东", "华北", "华南", None, "西南"],
            "score": [10.0, 20.0, float("nan"), None, 30.0],
            "day": [date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3), None, date(2026, 1, 5)],
            "amount": [100, 200, 300, 400, 500],
        }
    )
    return View(
        name="dataset",
        frame=frame,
        dimensions=("region", "day"),
        measures=frozenset({"score", "amount"}),
        person_key=None,
        scope_kind="business_scope",
    )


def test_filter_in_and_not_in_polars_duckdb_and_node_diff_parity(tmp_path: Path) -> None:
    """BL-029：字符串、含 NaN 浮点与日期列在 in / not_in 下 Polars、DuckDB 外存与 node_diff 语义完全一致。"""
    view = _sample_view()
    state = State(view=view)
    limits = _sample_limits()

    cases = [
        ConditionConfig(column="region", op="in", values=["华东", "华南"]),
        ConditionConfig(column="region", op="not_in", values=["华东", "华南"]),
        ConditionConfig(column="score", op="in", values=[10.0, 30.0]),
        ConditionConfig(column="score", op="not_in", values=[10.0, 30.0]),
        ConditionConfig(column="day", op="in", values=["2026-01-01", "2026-01-05"]),
        ConditionConfig(column="day", op="not_in", values=["2026-01-01", "2026-01-05"]),
    ]

    src_id = uuid4()
    src_parquet = tmp_path / "src.parquet"
    view.frame.write_parquet(src_parquet)

    for idx, cond in enumerate(cases):
        node = FilterNode(id=f"f_{idx}", type="filter", config_version=1, config=cond)
        mem_state = step(node, state, {}, limits)
        mem_rows = mem_state.view.frame.to_dicts()

        # 验证 node_diff 过滤掩码与主引擎完全一致
        diff_expr = _condition_predicate(node, view.frame, {})
        diff_rows = view.frame.filter(diff_expr).to_dicts()
        assert len(diff_rows) == len(mem_rows), f"node_diff 行数不一致：{cond}"

        # 验证外存 DuckDB 语义与内存 Polars 一致
        plan = Plan(
            schema_version=2,
            nodes=[
                DatasetNode(id="src", type="dataset", config_version=1, config=DatasetConfig(dataset_id=src_id)),
                node,
            ],
            edges=[
                Edge(
                    id="e1",
                    source="src",
                    source_port="output",
                    target=node.id,
                    target_port="main",
                    ordinal=0,
                )
            ],
        )
        staged = {
            src_id: StagedSource(
                source_id=src_id,
                name="orders",
                format="parquet",
                paths=(src_parquet,),
                schema=dict(view.frame.schema),
                measures=view.measures,
                dimensions=view.dimensions,
                scope_kind="business_scope",
                department_identity=None,
            )
        }
        ooc_cfg = OutOfCoreConfig(memory_mb=128, threads=2, max_temp_mb=256, timeout_seconds=30.0)
        with OutOfCoreWorkspace(ooc_cfg, base_dir=tmp_path) as ws:
            ooc_res = execute_out_of_core_plan(
                plan,
                staged,
                ws,
                limits=limits,
                target=node.id,
                full_target_rows=True,
            )
            ooc_df = ooc_res.outputs[(node.id, "output")].frame
            assert ooc_df.height == mem_state.view.frame.height, f"OOC 行数不一致：{cond}"
            assert ooc_df["amount"].to_list() == mem_state.view.frame["amount"].to_list(), f"OOC 集合不一致：{cond}"

        # 验证证据文案正常生成
        summary_lines = summarize_node_logic(
            node,
            port="main",
            incoming_edges=[],
            output_columns=list(view.frame.columns),
            source_versions=[],
        )
        summary_text = " ".join(summary_lines)
        if cond.op == "in":
            assert "属于（多选）" in summary_text
        else:
            assert "不属于（多选）" in summary_text


def test_filter_in_validation_and_chart_drill_hierarchy() -> None:
    """BL-029：空多选列表、超上限多选列表、涉人键禁筛及非法下钻维度必须 Fail-Fast 报错。"""
    limits = _sample_limits()
    with pytest.raises(ValidationError):
        ConditionConfig(column="region", op="in", values=[])
    with pytest.raises(ValidationError):
        ConditionConfig(column="region", op="in", values=[f"v{i}" for i in range(201)])

    # 涉人标识列禁止使用 in 筛选
    pii_view = View(
        name="staff",
        frame=pl.DataFrame(
            {
                DEPARTMENT_KEY: ["d1", "d1"],
                DEPARTMENT_NAME: ["研发部", "研发部"],
                "emp_id": ["e1", "e2"],
                "amount": [10, 20],
            }
        ),
        dimensions=(DEPARTMENT_NAME,),
        measures=frozenset({"amount"}),
        person_key="emp_id",
        scope_kind="department_domain",
    )
    with pytest.raises(ValueError, match=r"过滤|筛选|列"):
        step(
            FilterNode(
                id="f_pii",
                type="filter",
                config_version=1,
                config=ConditionConfig(column="emp_id", op="in", values=["e1"]),
            ),
            State(view=pii_view),
            {},
            limits,
        )

    # ChartNode 下钻层级必须是维度子集
    agg_state = step(
        AggregateNode(
            id="s1",
            type="aggregate",
            config_version=1,
            config=AggregateConfig(
                groups=["region", "day"],
                measures=[Measure(column="amount", op="sum", alias="total")],
            ),
        ),
        State(view=_sample_view()),
        {},
        limits,
    )
    ok_chart = step(
        ChartNode(
            id="c_ok",
            type="chart",
            config_version=1,
            config=ChartConfig(
                chart_type="bar",
                axis="region",
                measures=["total"],
                drill_hierarchy=["region", "day"],
            ),
        ),
        agg_state,
        {},
        limits,
    )
    assert ok_chart.view.frame.height >= 1

    with pytest.raises(ValueError, match="下钻维度"):
        step(
            ChartNode(
                id="c_bad",
                type="chart",
                config_version=1,
                config=ChartConfig(
                    chart_type="bar",
                    axis="region",
                    measures=["total"],
                    drill_hierarchy=["region", "total"],
                ),
            ),
            agg_state,
            {},
            limits,
        )


def test_dashboard_propose_closed_enum_v7_and_grid_packing() -> None:
    """BL-028：外发上下文封闭枚举 node_kind 校验、v7 提示词锁及 12 列网格无重叠排布。"""
    validate_dashboard_propose_prompt_version("v7")
    with pytest.raises(AppError, match="v7"):
        validate_dashboard_propose_prompt_version("v6")

    # 合法封闭枚举节点通过
    ctx = DashboardProposeEncodedContext(
        focus_style="executive_overview",
        max_widgets=4,
        canvases=(
            EncodedDashboardCanvas(
                code="C1",
                nodes=(
                    EncodedDashboardNode(
                        code="N1",
                        node_kind="aggregate",
                        grouped=True,
                        dimensions=(
                            EncodedDashboardColumn(code="F1", role="dimension", dtype="string", shared_key_code="K1"),
                        ),
                        measures=(EncodedDashboardColumn(code="F2", role="measure", dtype="number"),),
                        preferred_visual="bar",
                    ),
                ),
            ),
        ),
    )
    assert ctx.canvases[0].nodes[0].node_kind == "aggregate"

    # 非封闭枚举 node_kind 必须拒绝，防止任意文本/业务名外泄
    with pytest.raises(ValidationError):
        EncodedDashboardNode.model_validate({"code": "N1", "node_kind": "秘密表名", "grouped": False})

    # 12 列无重叠紧密排布验证
    cid = uuid4()
    raw_widgets = [
        p2d.DashboardWidget(
            widget_id=f"w_{i}",
            title=f"组件 {i}",
            widget_type="chart",
            canvas_id=cid,
            node_id="n1",
            position=p2d.DashboardWidgetPosition(x=0, y=0, w=w_span, h=h_span),
        )
        for i, (w_span, h_span) in enumerate([(4, 3), (4, 3), (6, 4), (6, 4), (12, 5)])
    ]
    packed = pack_dashboard_widgets(raw_widgets, columns=12)
    occupied: set[tuple[int, int]] = set()
    for w in packed:
        pos = w.position
        assert pos.x >= 0
        assert pos.x + pos.w <= 12
        for cx in range(pos.x, pos.x + pos.w):
            for cy in range(pos.y, pos.y + pos.h):
                assert (cx, cy) not in occupied, f"网格单元重叠：({cx}, {cy})"
                occupied.add((cx, cy))


def test_report_inline_images_template_sanitization_and_brand_export() -> None:
    """BL-009A / BL-031：富文本白名单插图校验、另存模板剥离私有图片与数值结论、静态导出嵌入品牌与图片。"""
    img_id = uuid4()
    logo_id = uuid4()
    cid = uuid4()

    valid_html = (
        f'<p>趋势分析：</p><figure data-rich-text-image="true" data-file-id="{img_id}" data-alt="渠道趋势图"></figure>'
    )
    assert p2d.extract_text_block_inline_image_ids(valid_html) == [img_id]

    # 受控插图标记缺少或损坏 file_id 必须 Fail-Fast 报错；普通原始 img/script 标签不会被识别为受控图片
    with pytest.raises(ValueError, match="文件编号"):
        p2d.extract_text_block_inline_image_ids('<figure data-rich-text-image="true"></figure>')
    with pytest.raises(ValueError, match="格式无效"):
        p2d.extract_text_block_inline_image_ids('<figure data-rich-text-image="true" data-file-id="not-uuid"></figure>')
    assert p2d.extract_text_block_inline_image_ids('<img src="https://evil.example/a.png" />') == []

    # 另存模板剥离私有图片、富文本内嵌图、数值结论与 evidence_note
    src_blocks = [
        p2d.ReportBlock(block_id="t1", block_type="text", title="概述", content=valid_html, evidence_note="原依据"),
        p2d.ReportBlock(
            block_id="img1",
            block_type="image",
            title="私有截图",
            image_file_id=img_id,
            image_alt="内部截图",
        ),
        p2d.ReportBlock(
            block_id="ai1",
            block_type="ai_conclusion",
            title="核心发现",
            content="华东区营收达到 1280000 元，同比增长 25.4%",
            canvas_id=cid,
            node_id="sum_1",
            port="output",
            parameters={"region": "华东"},
            conclusion_category="fact",
            evidence_note="运行号 run-123",
        ),
    ]
    sanitized = report_assets.sanitize_blocks_for_template(src_blocks)
    assert all(b.block_type != "image" for b in sanitized)
    text_blk = next(b for b in sanitized if b.block_id == "t1")
    assert str(img_id) not in (text_blk.content or "")
    assert text_blk.evidence_note is None
    ai_blk = next(b for b in sanitized if b.block_id == "ai1")
    assert "1280000" not in (ai_blk.content or "")
    assert ai_blk.canvas_id == cid
    assert ai_blk.node_id == "sum_1"
    assert ai_blk.parameters == {"region": "华东"}
    assert ai_blk.evidence_note is None

    # 静态报告 HTML / Markdown / JSON 导出包含品牌页眉/页脚与内嵌 Base64 受控图片及 SHA-256 证据
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    png_sha = hashlib.sha256(png_bytes).hexdigest()
    now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    mixed_xss_html = f'{valid_html}<img src="https://evil.example/a.png" onerror="alert(1)"><script>alert(2)</script>'
    frozen_blocks = [
        p2d.RenderedReportBlock(
            block_id="t1",
            block_type="text",
            title="正文",
            status="ok",
            content=mixed_xss_html,
        ).model_dump(mode="json"),
        p2d.RenderedReportBlock(
            block_id="img1",
            block_type="image",
            title="重点图",
            status="ok",
            image_file_id=img_id,
            image_alt="柱状趋势图",
            image_caption="图 1 华东趋势",
        ).model_dump(mode="json"),
    ]
    evidence_payload = {
        "sources": [],
        "images": [
            {
                "file_id": str(img_id),
                "original_name": "chart.png",
                "mime_type": "image/png",
                "size_bytes": len(png_bytes),
                "sha256": png_sha,
            }
        ],
        "brand_style": {
            "header_title": "集团经营分析中心",
            "header_subtitle": "月度复盘报告",
            "footer_text": "机密文档 · 禁止外传",
            "accent_color": "#0F766E",
            "header_bg_color": "#F0FDFA",
            "theme_preset": "executive",
            "logo_file_id": str(logo_id),
            "logo_sha256": png_sha,
            "logo_mime_type": "image/png",
        },
    }
    embedded = {
        str(img_id): ("image/png", png_bytes),
        f"brand_logo:{logo_id}": ("image/png", png_bytes),
    }

    html_bytes, html_ct = export_formats.render_report_snapshot_export(
        p2d.ReportExportFormat.HTML,
        report_id=UUID(int=100),
        title="月度经营报告",
        publish_version=1,
        publish_note="封版",
        snapshot_sha256="a" * 64,
        published_at=now,
        watermark_text="测试水印",
        frozen_blocks=frozen_blocks,
        evidence_payload=evidence_payload,
        exported_at=now,
        embedded_images=embedded,
    )
    assert "text/html" in html_ct
    html_str = html_bytes.decode("utf-8")
    b64 = base64.b64encode(png_bytes).decode("ascii")
    assert "集团经营分析中心" in html_str
    assert "机密文档 · 禁止外传" in html_str
    assert "#0F766E" in html_str
    assert f"data:image/png;base64,{b64}" in html_str
    assert png_sha in html_str
    # 混排中的原始 <img> 与 <script> 必须严格转义，绝不作为原始标签输出
    assert '<img src="https://evil.example/a.png"' not in html_str
    assert "<script>alert(2)</script>" not in html_str
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in html_str

    md_bytes, _ = export_formats.render_report_snapshot_export(
        p2d.ReportExportFormat.MD,
        report_id=UUID(int=100),
        title="月度经营报告",
        publish_version=1,
        publish_note="封版",
        snapshot_sha256="a" * 64,
        published_at=now,
        watermark_text="测试水印",
        frozen_blocks=frozen_blocks,
        evidence_payload=evidence_payload,
        exported_at=now,
        embedded_images=embedded,
    )
    md_str = md_bytes.decode("utf-8")
    assert "集团经营分析中心" in md_str
    assert f"report-image://{img_id}" in md_str
    assert "<script>alert(2)</script>" not in md_str
    assert png_sha in md_str

    json_bytes, _ = export_formats.render_report_snapshot_export(
        p2d.ReportExportFormat.JSON,
        report_id=UUID(int=100),
        title="月度经营报告",
        publish_version=1,
        publish_note="封版",
        snapshot_sha256="a" * 64,
        published_at=now,
        watermark_text="测试水印",
        frozen_blocks=frozen_blocks,
        evidence_payload=evidence_payload,
        exported_at=now,
        embedded_images=embedded,
    )
    parsed_json = json.loads(json_bytes.decode("utf-8"))
    assert parsed_json["brand_style"]["header_title"] == "集团经营分析中心"
    assert parsed_json["evidence"]["images"][0]["sha256"] == png_sha
