"""仅在受限子进程读取无活动内容的普通 XLSX。文件名、XML 和解析器错误均不离开进程。"""

import encodings.cp437  # noqa: F401  ZIP 文件名解码器须在隔离前载入
import io
import re
from itertools import islice
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import polars as pl
from openpyxl import load_workbook
from openpyxl.utils import coordinate_to_tuple
from pydantic import Field

from app.engine.analytics.isolation import LimitExceeded, Pipe
from app.engine.analytics.registry import Strict

SHEET_ROW = "_excel_row"

_PART = re.compile(
    r"\[Content_Types\]\.xml|_rels/\.rels|docProps/(?:app|core|custom)\.xml|"
    r"xl/(?:workbook|styles|sharedStrings|theme/theme\d+|worksheets/sheet\d+)\.xml|"
    r"xl/(?:_rels/workbook|worksheets/_rels/sheet\d+)\.xml\.rels"
)
_DIR = re.compile(r"(?:_rels|docProps|xl|xl/_rels|xl/theme|xl/worksheets|xl/worksheets/_rels)/")


class Selection(Strict):
    sheet: str | None
    header: int = Field(ge=1, le=100)
    rows: int = Field(ge=1, le=10000)


class Layout(Strict):
    sheets: list[str] = Field(min_length=1, max_length=16)
    headers: list[str] = Field(max_length=65)


def _validate(raw: bytes) -> None:
    if len(raw) > 2 * 1024**2 or not raw.startswith(b"PK\x03\x04"):
        raise ValueError("工作簿格式无效")
    with ZipFile(io.BytesIO(raw)) as archive:
        parts = archive.infolist()
        if len(parts) > 64 or sum(p.file_size for p in parts) > 12 * 1024**2:
            raise LimitExceeded
        if len(set(archive.namelist())) != len(parts):
            raise ValueError
        for part in parts:
            if part.is_dir():
                if (
                    not _DIR.fullmatch(part.orig_filename)
                    or part.file_size != 0
                    or part.flag_bits & 1
                    or part.compress_type not in (ZIP_DEFLATED, ZIP_STORED)
                    or archive.read(part) != b""
                ):
                    raise ValueError("不支持的工作簿部件")
                continue
            if (
                not _PART.fullmatch(part.orig_filename)
                or part.flag_bits & 1
                or part.compress_type not in (ZIP_DEFLATED, ZIP_STORED)
            ):
                raise ValueError("不支持的工作簿部件")
            data = archive.read(part)
            # 拒绝 DTD 和其他编码，防止同一 XML 在预检与读取时被不同解释。
            if b"\0" in data or b"<!" in data or re.search(rb"encoding\s*=\s*['\"](?!utf-8)", data[:200], re.I):
                raise ValueError
            root = ET.fromstring(data.decode("utf-8"))
            row = column = 0
            for element in root.iter():
                tag = element.tag.rsplit("}", 1)[-1]
                if tag in {"f", "formula", "formula1", "formula2", "definedName", "externalReference", "hyperlink"}:
                    raise ValueError("工作簿包含活动内容")
                if tag == "Relationship":
                    target = element.get("Target", "")
                    if (
                        element.get("TargetMode", "Internal") != "Internal"
                        or target.startswith("//")
                        or ":" in target
                        or "\\" in target
                        or "external" in element.get("Type", "").lower()
                    ):
                        raise ValueError("工作簿包含活动内容")
                if tag in {"Default", "Override"} and re.search(
                    "macro|vba|external", element.get("ContentType", ""), re.I
                ):
                    raise ValueError
                # 不信任 dimension 缓存，逐个核对实际坐标。乱序和重复行会导致读取器跳行。
                if tag == "row":
                    index = int(element.attrib["r"])
                    if index <= row or index > 10100:
                        raise ValueError
                    row, column = index, 0
                if tag == "c":
                    index, col = coordinate_to_tuple(element.attrib["r"])
                    if index != row or not column < col <= 65 or element.get("t") in {"e", "str"}:
                        raise ValueError
                    column = col


def parse(raw: bytes, selection: Selection) -> tuple[Layout, pl.DataFrame]:
    _validate(raw)
    book = load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
    try:
        names = [s.title for s in book.worksheets if s.sheet_state == "visible"]
        if not names or len(book.worksheets) > 16 or any(len(name) > 31 for name in names):
            raise ValueError
        if selection.sheet is None:
            return Layout(sheets=names, headers=[]), pl.DataFrame()
        if selection.sheet not in names:
            raise ValueError
        sheet = book[selection.sheet]
        sheet.reset_dimensions()
        cells = islice(sheet.values, selection.header - 1, None)
        raw_header = next(cells, None)
        if raw_header is None:
            raise ValueError("表头无效")
        headers = [str(value).strip() if value is not None else "" for value in raw_header]
        while headers and not headers[-1]:
            headers.pop()
        if not headers or not all(headers) or len(set(headers)) != len(headers) or any(len(h) > 128 for h in headers):
            raise ValueError("表头无效")
        # 只做 XLSX 单元格解码。列授权、类型判定和范围检查统一交给父进程的 Polars 表达式。
        rows = []
        numbers = []
        size = 0
        for number, values in enumerate(cells, selection.header + 1):
            trimmed = list(values)
            while trimmed and trimmed[-1] is None:
                trimmed.pop()
            if not trimmed:
                continue
            if len(trimmed) > len(headers):
                raise ValueError("列数超出表头")
            line = [str(v) if v is not None else None for v in trimmed]
            size += sum(len(v) for v in line if v)
            if len(rows) >= selection.rows or size > 2 * 1024**2 or (len(rows) + 1) * len(headers) > 150000:
                raise LimitExceeded
            rows.append(line + [None] * (len(headers) - len(line)))
            numbers.append(number)
        if not rows:
            raise ValueError
        schema = {str(i): pl.String for i in range(1, len(headers) + 1)}
        frame = pl.DataFrame(rows, schema=schema, orient="row").with_columns(
            pl.Series(SHEET_ROW, numbers, dtype=pl.Int64)
        )
        return Layout(sheets=names, headers=headers), frame
    finally:
        book.close()


def worker(pipe: Pipe) -> None:
    selection = Selection.model_validate_json(pipe.receive())
    try:
        layout, frame = parse(pipe.receive(), selection)
    except MemoryError, LimitExceeded, PermissionError:
        raise
    except Exception:
        # 第三方读取器对损坏工作簿会抛出多种异常，统一转换为固定退出码。
        raise ValueError from None
    pipe.send(layout.model_dump_json().encode())
    if selection.sheet is not None:
        pipe.write_frame(frame, selection.rows)
