"""工作簿安全子集、复杂表结构（多行表头/合并单元格/CSV/公式缓存值）、绑定与短期凭据。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4
from zipfile import ZipFile

import polars as pl
import pytest
from openpyxl import Workbook

from app.auth import TenantContext
from app.core.errors import AppError
from app.core.secret_box import SecretBox, generate_encryption_key
from app.engine.analytics.excel import SHEET_ROW, ExcelParseError, Layout, Selection, parse, sanitize_field_name
from app.engine.analytics.isolation import Job, LimitExceeded
from app.engine.analytics.nodes import LOCAL_EXCEL_DEPARTMENT
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits
from app.modules.analysis.excel import Binding, consume, inspect, preview, schema_digest
from app.modules.analysis.schemas import Classification, ExcelInspection, ExcelSelectedColumn

SELECT = Selection(sheet="Sheet", header=1, rows=100)


def make_book() -> Workbook:
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.append(["部门编号", "金额"])
    sheet.append(["a", 12])
    return book


def save(book: Workbook) -> bytes:
    output = BytesIO()
    book.save(output)
    return output.getvalue()


@pytest.mark.parametrize(
    "part",
    [
        "xl/vbaProject.bin",
        "xl/externalLinks/externalLink1.xml",
        "xl/embeddings/data.bin",
        "xl/externalLinks/",
        "xl/embeddings/",
        "xl/activeX/activeX1.xml",
    ],
)
def test_forbidden_parts(part: str) -> None:
    output = BytesIO(save(make_book()))
    with ZipFile(output, "a") as archive:
        archive.writestr(part, b"" if part.endswith("/") else b"blocked")
    with pytest.raises(ExcelParseError) as exc:
        parse(output.getvalue(), SELECT)
    assert exc.value.code == "macro_or_encrypted"


def test_hyperlink_and_benign_decoration_parts_allowed_while_unsafe_xml_and_uncomputed_formula_rejected() -> None:
    # 1. 普通单元格超链接与常见装饰部件（批注/图片/目录项）不再阻塞读取，仅取纯文本
    book = make_book()
    sheet = book.worksheets[0]
    sheet["C1"] = "链接列"
    sheet["C2"] = "联系邮箱"
    sheet["C2"].hyperlink = "mailto:test@example.invalid"
    raw = save(book)
    repacked = BytesIO()
    with ZipFile(BytesIO(raw), "r") as src, ZipFile(repacked, "w") as dst:
        for directory in (
            "_rels/",
            "docProps/",
            "xl/",
            "xl/_rels/",
            "xl/theme/",
            "xl/worksheets/",
            "xl/worksheets/_rels/",
        ):
            dst.writestr(directory, b"")
        dst.writestr("xl/media/image1.png", b"\x89PNG\r\n\x1a\n")
        dst.writestr("xl/comments1.xml", b"<comments/>")
        for info in src.infolist():
            dst.writestr(info, src.read(info))
    layout, frame = parse(repacked.getvalue(), SELECT)
    assert layout.headers == ["部门编号", "金额", "链接列"]
    assert frame.to_dicts() == [{"1": "a", "2": "12", "3": "联系邮箱", SHEET_ROW: 2}]

    # 2. 目标工作表含未计算（无缓存值 <v>）的公式时明确报 uncomputed_formula
    formula_book = make_book()
    formula_book.worksheets[0]["B2"] = "=1+1"
    with pytest.raises(ExcelParseError) as exc:
        parse(save(formula_book), SELECT)
    assert exc.value.code == "uncomputed_formula"

    # 3. 含缓存计算值 <v> 的公式直接读取静态缓存值
    raw_formula = save(formula_book)
    cached_buf = BytesIO()
    with ZipFile(BytesIO(raw_formula), "r") as src, ZipFile(cached_buf, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b"<f>1+1</f>", b"<f>1+1</f><v>2</v>")
            dst.writestr(info, data)
    _, cached_frame = parse(cached_buf.getvalue(), SELECT)
    assert cached_frame.to_dicts() == [{"1": "a", "2": "2", SHEET_ROW: 2}]

    # 4. 伪装目录项携带非空字节、DTD 注入、旧版 .xls 魔数、指定 xlsx 格式传入非 zip 均拒绝
    spoofed = BytesIO(raw)
    with ZipFile(spoofed, "a") as archive:
        archive.writestr("xl/", b"non-empty-payload")
    with pytest.raises(ExcelParseError) as exc:
        parse(spoofed.getvalue(), SELECT)
    assert exc.value.code == "corrupted_file"

    dtd_buf = BytesIO()
    with ZipFile(BytesIO(raw), "r") as src, ZipFile(dtd_buf, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "xl/workbook.xml":
                data = b"<!DOCTYPE foo>" + data
            dst.writestr(info, data)
    with pytest.raises(ExcelParseError) as exc:
        parse(dtd_buf.getvalue(), SELECT)
    assert exc.value.code == "unsafe_xml"

    with pytest.raises(ExcelParseError) as exc:
        parse(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1rest", SELECT)
    assert exc.value.code == "macro_or_encrypted"

    with pytest.raises(ExcelParseError) as exc:
        parse(b"not excel", SELECT.model_copy(update={"file_format": "xlsx"}))
    assert exc.value.code == "invalid_format"


def test_multi_row_headers_merged_cells_skip_tail_and_hidden() -> None:
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.title = "季度报表"
    # 第 1 行：大标题
    sheet["A1"] = "2026 年第一季度业务台账"
    # 第 2~3 行：多行合并表头（A 列为空边距，E 列隐藏）
    sheet.merge_cells("B2:B3")
    sheet["B2"] = "部门名称"
    sheet.merge_cells("C2:D2")
    sheet["C2"] = "2026Q1"
    sheet["C3"] = "预算"
    sheet["D3"] = "实际"
    sheet["E2"] = "隐藏列"
    sheet["E3"] = "隐藏列"
    sheet.column_dimensions["E"].hidden = True
    # 第 4 行：单位说明（通过 data_start=5 跳过）
    sheet["B4"] = "单位：万元"
    # 第 5~6 行：数据区，部门列纵向合并
    sheet.merge_cells("B5:B6")
    sheet["B5"] = "销售一部"
    sheet["C5"] = "1,000"
    sheet["D5"] = "¥850.5"
    sheet["E5"] = "skip"
    sheet["C6"] = "2,000"
    sheet["D6"] = "1,900"
    # 第 7 行：隐藏行
    sheet["B7"] = "隐藏部门"
    sheet["C7"] = "999"
    sheet["D7"] = "999"
    sheet.row_dimensions[7].hidden = True
    # 第 8 行：末尾合计行（通过 skip_tail_rows=1 跳过）
    sheet["B8"] = "合计"
    sheet["C8"] = "3,000"
    sheet["D8"] = "2,750.5"

    layout, frame = parse(
        save(book),
        Selection(
            sheet="季度报表",
            header=2,
            header_end=3,
            data_start=5,
            skip_tail_rows=1,
            fill_merged_cells=True,
            ignore_hidden=True,
            include_grid=True,
            rows=100,
        ),
    )
    assert layout.headers == ["部门名称", "2026Q1_预算", "2026Q1_实际"]
    assert layout.column_letters == ["B", "C", "D"]
    assert layout.total_rows == 2
    assert len(layout.grid) > 0
    assert len(layout.merged_spans) >= 2
    assert frame.to_dicts() == [
        {"1": "销售一部", "2": "1,000", "3": "¥850.5", SHEET_ROW: 5},
        {"1": "销售一部", "2": "2,000", "3": "1,900", SHEET_ROW: 6},
    ]


def test_csv_utf8_bom_gb18030_and_tsv() -> None:
    utf8_bom = "\ufeff部门名称,金额\n销售一部,100\n销售二部,200\n".encode()
    l1, f1 = parse(utf8_bom, Selection(sheet="CSV", header=1, rows=100))
    assert l1.detected_format == "csv"
    assert l1.headers == ["部门名称", "金额"]
    assert f1.to_dicts() == [
        {"1": "销售一部", "2": "100", SHEET_ROW: 2},
        {"1": "销售二部", "2": "200", SHEET_ROW: 3},
    ]

    gbk_bytes = "说明行,\n部门名称,金额\n销售一部,300\n合计,300\n".encode("gb18030")
    l2, f2 = parse(gbk_bytes, Selection(sheet="CSV", header=2, skip_tail_rows=1, rows=100))
    assert l2.headers == ["部门名称", "金额"]
    assert f2.to_dicts() == [{"1": "销售一部", "2": "300", SHEET_ROW: 3}]

    tsv_bytes = "部门名称\t金额\n销售一部\t88.5%\n".encode()
    l3, f3 = parse(tsv_bytes, Selection(sheet="CSV", header=1, rows=100))
    assert l3.headers == ["部门名称", "金额"]
    assert f3.to_dicts() == [{"1": "销售一部", "2": "88.5%", SHEET_ROW: 2}]


def test_size_and_header() -> None:
    book = make_book()
    book.worksheets[0].append(["a", 20])
    with pytest.raises(LimitExceeded):
        parse(save(book), SELECT.model_copy(update={"rows": 1}))

    # 重复表头在非网格模式下严格拒绝；在结构预览网格模式下返回告警供用户调整
    book.worksheets[0]["B1"] = "部门编号"
    with pytest.raises(ExcelParseError) as exc:
        parse(save(book), SELECT)
    assert exc.value.code == "duplicate_header"
    grid_layout, _ = parse(save(book), SELECT.model_copy(update={"include_grid": True}))
    assert grid_layout.header_warning is not None

    # 无表头但存在数据时严格拒绝
    bad_extra = make_book()
    bad_extra.worksheets[0]["C2"] = "越界值"
    with pytest.raises(ExcelParseError) as exc:
        parse(save(bad_extra), SELECT)
    assert exc.value.code == "empty_header"

    # 全空分隔列自动跳过，不阻塞解析
    gap_book = Workbook()
    gap_book.worksheets[0].append(["部门编号", None, "金额"])
    gap_book.worksheets[0].append(["a", None, 12])
    gap_layout, gap_frame = parse(save(gap_book), SELECT)
    assert gap_layout.headers == ["部门编号", "金额"]
    assert gap_layout.column_letters == ["A", "C"]
    assert gap_frame.to_dicts() == [{"1": "a", "2": "12", SHEET_ROW: 2}]


def test_disconnect_cancels_and_joins_parser() -> None:
    async def exercise() -> None:
        released = asyncio.Event()

        async def supervise(job: Job, _work: object) -> None:
            while not job.cancelled:
                await asyncio.sleep(0.005)
            released.set()

        with patch("app.modules.analysis.excel.RunTracker") as tracker:
            tracker.return_value.__aenter__.return_value.supervise = supervise
            with pytest.raises(AppError, match="已取消"):
                await asyncio.wait_for(
                    inspect(Mock(), Mock(), Mock(), Limits(5, 64, 1, 2, 100), Mock(), AsyncMock(return_value=True)),
                    timeout=3,
                )
            assert released.is_set()

    asyncio.run(exercise())


def test_sanitize_chinese_and_special_field_names() -> None:
    used: set[str] = set()
    assert sanitize_field_name("销售区域", used) == "销售区域"
    assert sanitize_field_name("2026Q1 / 预算(万元)", used) == "c_2026Q1_预算_万元"
    assert sanitize_field_name("销售区域", used) == "销售区域_2"
    assert sanitize_field_name("   ", used) == "col"
    assert sanitize_field_name("suppressed", used) == "suppressed_col"


def test_expiry_schema_binding_and_types() -> None:
    ctx = Mock(spec=TenantContext, tenant_id=uuid4(), employee_id=uuid4(), session_id=uuid4(), session_version=1)
    ctx.require_human_account_id.return_value = uuid4()
    fields: dict[str, Classification] = {"区域": "dimension", "金额": "measure", "达成率": "measure"}
    binding = Binding(uuid4(), "file", schema_digest(fields))
    payload = ExcelInspection(
        run_id=binding.run,
        node_id=binding.node,
        xlsx="unused",
        sheet="Sheet",
        selected_columns=[
            ExcelSelectedColumn(index=1, name="区域", kind="dimension"),
            ExcelSelectedColumn(index=2, name="金额", kind="measure"),
            ExcelSelectedColumn(index=3, name="达成率", kind="measure"),
        ],
    )
    box = SecretBox(generate_encryption_key())
    now = datetime.now(UTC)
    layout = Layout(sheets=["Sheet"], headers=["区域", "2026Q1_金额", "达成率"])
    data = pl.DataFrame({"1": ["华东"], "2": ["¥1,234.50"], "3": ["85.5%"], SHEET_ROW: [7]})

    # 1. 结构探测阶段返回自动识别的中文字段名与维度/度量建议
    probe = preview(
        ctx,
        ExcelInspection(run_id=binding.run, node_id=binding.node, xlsx="unused", sheet="Sheet"),
        layout,
        data,
        box,
        lambda: now,
    )
    assert [(s.name, s.kind) for s in probe.suggested_columns] == [
        ("区域", "dimension"),
        ("c_2026Q1_金额", "measure"),
        ("达成率", "measure"),
    ]
    assert probe.ticket is None

    # 2. 确认列配置后签发短期凭据并规范化数值格式
    result = preview(ctx, payload, layout, data, box, lambda: now)
    assert result.types == {"区域": "文本", "金额": "数值", "达成率": "数值"}
    assert result.rows == [{"区域": "华东", "金额": 1234.5, "达成率": pytest.approx(0.855)}]
    assert result.grid == []
    ticket = result.ticket
    assert ticket
    limits = Limits(5, 64, 1, 2, 100)

    def read(key: Binding = binding, time: datetime = now) -> pl.DataFrame:
        return consume(ctx, key, ticket, fields, limits, box, lambda: time)

    consumed = read().to_dicts()
    assert consumed[0]["区域"] == "华东"
    assert consumed[0]["金额"] == 1234.5
    assert consumed[0]["达成率"] == pytest.approx(0.855)
    assert consumed[0][ROW_DEPARTMENT] == LOCAL_EXCEL_DEPARTMENT

    # JSONB 落库后可能按字节长度与字典序重排列定义键，consume 须按规范摘要与列名集合重排而非误判失效
    reordered_fields: dict[str, Classification] = {"达成率": "measure", "区域": "dimension", "金额": "measure"}
    reordered_binding = Binding(binding.run, binding.node, schema_digest(reordered_fields))
    reordered_df = consume(ctx, reordered_binding, ticket, reordered_fields, limits, box, lambda: now)
    assert reordered_df.columns == ["达成率", "区域", "金额", ROW_DEPARTMENT]
    assert reordered_df.to_dicts()[0]["金额"] == 1234.5

    for key in (
        replace(binding, run=uuid4()),
        replace(binding, node="other"),
        replace(binding, digest="different"),
    ):
        with pytest.raises(AppError):
            read(key)
    with pytest.raises(AppError):
        read(time=now + timedelta(minutes=4))
    ctx.tenant_id = uuid4()
    with pytest.raises(AppError):
        read()
    for value in ("NaN", "inf", "非数值"):
        with pytest.raises(AppError, match=r"第 7 行"):
            preview(ctx, payload, layout, data.with_columns(pl.lit(value).alias("2")), box, lambda: now)
