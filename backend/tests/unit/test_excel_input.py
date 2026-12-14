"""工作簿安全子集、绑定与短期凭据。"""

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
from app.engine.analytics.excel import SHEET_ROW, Layout, Selection, parse
from app.engine.analytics.isolation import Job, LimitExceeded
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits
from app.modules.analysis.excel import EMPTY, Binding, Departments, consume, inspect, preview
from app.modules.analysis.schemas import Classification, DepartmentMode, ExcelInspection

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
        "customXml/",
    ],
)
def test_forbidden_parts(part: str) -> None:
    output = BytesIO(save(make_book()))
    with ZipFile(output, "a") as archive:
        archive.writestr(part, b"" if part.endswith("/") else b"blocked")
    with pytest.raises(ValueError, match="不支持的工作簿部件"):
        parse(output.getvalue(), SELECT)


def test_standard_zip_directory_entries_and_trailing_empty_columns() -> None:
    book = make_book()
    sheet = book.worksheets[0]
    # 模拟 Excel/WPS 右侧带格式空列：表头和数据行末尾的空白单元格应自动忽略
    sheet["C1"] = None
    sheet["C2"] = None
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
        for info in src.infolist():
            dst.writestr(info, src.read(info))
    layout, frame = parse(repacked.getvalue(), SELECT)
    assert layout.sheets == ["Sheet"]
    assert layout.headers == ["部门编号", "金额"]
    assert frame.to_dicts() == [{"1": "a", "2": "12", SHEET_ROW: 2}]

    # 伪装成目录项但携带非空字节载荷时必须拒绝
    spoofed = BytesIO(raw)
    with ZipFile(spoofed, "a") as archive:
        archive.writestr("xl/", b"non-empty-payload")
    with pytest.raises(ValueError, match="不支持的工作簿部件"):
        parse(spoofed.getvalue(), SELECT)

    # 数据列超出非空表头列数、或中间存在空表头时仍严格拒绝
    bad_extra = make_book()
    bad_extra.worksheets[0]["C2"] = "越界值"
    with pytest.raises(ValueError, match="列数超出表头"):
        parse(save(bad_extra), SELECT)

    bad_gap = Workbook()
    bad_gap.worksheets[0].append(["部门编号", None, "金额"])
    bad_gap.worksheets[0].append(["a", None, 12])
    with pytest.raises(ValueError, match="表头无效"):
        parse(save(bad_gap), SELECT)


def test_entire_book_checked_including_hidden_formulas_and_links() -> None:
    book = make_book()
    sheet = book.create_sheet("隐藏")
    sheet.sheet_state = "hidden"
    sheet["B1"] = "=1+1"
    with pytest.raises(ValueError, match="工作簿包含活动内容"):
        parse(save(book), SELECT)
    sheet["B1"] = "链接"
    sheet["B1"].hyperlink = "https://example.invalid/"
    with pytest.raises(ValueError, match="工作簿包含活动内容"):
        parse(save(book), SELECT)
    with pytest.raises(ValueError, match="工作簿格式无效"):
        parse(b"not excel", SELECT)


def test_size_and_header() -> None:
    book = make_book()
    book.worksheets[0].append(["a", 20])
    with pytest.raises(LimitExceeded):
        parse(save(book), SELECT.model_copy(update={"rows": 1}))
    book.worksheets[0]["B1"] = "部门编号"
    with pytest.raises(ValueError, match="表头无效"):
        parse(save(book), SELECT)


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
                    inspect(Mock(), Mock(), Limits(5, 64, 1, 2, 100), Mock(), AsyncMock(return_value=True)), timeout=3
                )
            assert released.is_set()

    asyncio.run(exercise())


def directory(*records: tuple[str, str, str]) -> Departments:
    return Departments(pl.DataFrame(records, schema=["uuid", "name", "path"], orient="row"))


@pytest.mark.parametrize(("mode", "cell"), [("uuid", "a"), ("name", "运营"), ("path", "总部/运营")])
def test_expiry_scope_binding_and_types(mode: DepartmentMode, cell: str) -> None:
    ctx = Mock(spec=TenantContext, tenant_id=uuid4(), employee_id=uuid4(), session_id=uuid4(), session_version=1)
    ctx.require_human_account_id.return_value = uuid4()
    binding = Binding(uuid4(), "file", uuid4(), 1)
    payload = ExcelInspection(
        run_id=binding.run,
        node_id=binding.node,
        dataset_id=binding.dataset,
        version=1,
        xlsx="unused",
        sheet="Sheet",
        department=1,
        department_mode=mode,
        mapping={"amount": 2},
    )
    fields: dict[str, Classification] = {"amount": "measure"}
    allowed = directory(("a", "运营", "总部/运营"))
    box = SecretBox(generate_encryption_key())
    now = datetime.now(UTC)
    layout = Layout(sheets=["Sheet"], headers=["部门编号", "金额"])
    data = pl.DataFrame({"1": [cell], "2": ["18.2"], SHEET_ROW: [7]})
    result = preview(ctx, payload, fields, layout, data, allowed, box, lambda: now)
    assert result.types == {"amount": "数值"}
    assert result.rows == [{"amount": 18.2}]
    ticket = result.ticket
    assert ticket
    limits = Limits(5, 64, 1, 2, 100)

    def read(key: Binding = binding, scope: Departments = allowed, time: datetime = now) -> pl.DataFrame:
        return consume(ctx, key, ticket, fields, scope, limits, box, lambda: time)

    assert read().to_dicts() == [{"amount": 18.2, ROW_DEPARTMENT: "a"}]
    if mode == "name":
        with pytest.raises(AppError, match=r"第 7 行.*重名"):
            read(scope=directory(("a", "运营", "总部/运营"), ("b", "运营", "总部/分部/运营")))
    if mode != "uuid":
        with pytest.raises(AppError, match=r"第 7 行.*已变化"):
            read(scope=directory(("b", "运营", "总部/运营")))
        with pytest.raises(AppError, match=r"第 7 行.*无法匹配"):
            read(scope=directory(("a", "业务", "总部/业务")))
    for key in (
        replace(binding, run=uuid4()),
        replace(binding, node="other"),
        replace(binding, version=2),
        replace(binding, dataset=uuid4()),
    ):
        with pytest.raises(AppError):
            read(key)
    with pytest.raises(AppError):
        read(time=now + timedelta(minutes=4))
    with pytest.raises(AppError, match=r"第 7 行.*无法匹配"):
        read(scope=EMPTY)
    ctx.tenant_id = uuid4()
    with pytest.raises(AppError):
        read()
    for value in ("NaN", "inf", "非数值"):
        with pytest.raises(AppError):
            preview(
                ctx, payload, fields, layout, data.with_columns(pl.lit(value).alias("2")), allowed, box, lambda: now
            )
