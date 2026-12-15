"""仅在受限子进程读取无宏、未加密的 .xlsx / .csv / .tsv 表格。

文件名、原始 XML 和第三方解析器异常均不离开子进程，仅通过固定枚举错误码回报失败类别。
"""

from __future__ import annotations

import csv
import encodings.cp437
import encodings.gb18030
import encodings.utf_8_sig  # noqa: F401  编码器须在隔离前载入
import io
import re
from datetime import date, datetime
from typing import Literal
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

import polars as pl
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet
from pydantic import Field, model_validator

from app.engine.analytics.isolation import LimitExceeded, Pipe
from app.engine.analytics.registry import Strict

SHEET_ROW = "_excel_row"

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_MAX_RAW_BYTES = 2 * 1024**2
_MAX_UNZIPPED_BYTES = 12 * 1024**2
_MAX_ARCHIVE_PARTS = 128
_MAX_SHEETS = 32
_MAX_COLUMNS = 65
_MAX_CELLS = 150000
_PREVIEW_GRID_ROWS = 15
_PREVIEW_CELL_CHARS = 64

_FORBIDDEN_PART = re.compile(
    r"(?:^|/)(?:vbaProject|activeX|embeddings|macros|externalLinks)(?:/|$|\.)|"
    r"\.(?:bin|exe|dll|scr|vbs|js|ps1|bat|cmd)$",
    re.I,
)
_XML_CHECK_PART = re.compile(
    r"\[Content_Types\]\.xml|_rels/\.rels|xl/workbook\.xml|xl/_rels/workbook\.xml\.rels|"
    r"xl/worksheets/sheet\d+\.xml|xl/sharedStrings\.xml"
)
_DANGEROUS_CONTENT_TYPE = re.compile(r"macro|vba|activeX|oleObject|externalLink", re.I)

type ErrorReason = Literal[
    "invalid_format",
    "macro_or_encrypted",
    "unsafe_xml",
    "no_visible_sheet",
    "sheet_not_found",
    "invalid_header_range",
    "empty_header",
    "duplicate_header",
    "empty_data",
    "uncomputed_formula",
    "formula_error",
    "too_many_columns",
    "corrupted_file",
]

ERROR_MESSAGES: dict[ErrorReason, str] = {
    "invalid_format": "文件格式不受支持，请上传 .xlsx、.csv 或 .tsv 表格文件",
    "macro_or_encrypted": (
        "不支持含宏、外部工作簿连接、嵌入对象、旧版 .xls 或密码加密的文件，请另存为无宏未加密的 .xlsx 或 .csv"
    ),
    "unsafe_xml": "工作簿 XML 结构不符合安全要求，已拒绝解析",
    "no_visible_sheet": "工作簿中没有可用的可见工作表，或工作表数量超过上限（最多 32 张）",
    "sheet_not_found": "指定的工作表不存在或处于隐藏状态，请重新选择工作表",
    "invalid_header_range": "表头行范围或数据起始行配置无效，请确认表头结束行不小于起始行且数据起始行在表头之后",
    "empty_header": "所选表头行缺少有效列名（或存在无表头的数据列），请调整表头行范围",
    "duplicate_header": "拼接后的表头存在重复列名，请调整多行表头范围或修正重复列标题",
    "empty_data": "选定数据区域内没有有效数据行，请检查数据起始行与跳过末尾行数设置",
    "uncomputed_formula": "工作表存在缺少缓存计算值的公式单元格，请先用 Excel 或 WPS 打开并保存一次",
    "formula_error": "工作表存在公式错误值（如 #DIV/0!、#N/A），请修正或开启「公式错误转为空值」",
    "too_many_columns": "工作表有效列数超过 65 列上限，请精简列数后重试",
    "corrupted_file": "表格文件已损坏或字符编码无法识别，请重新导出为标准 .xlsx 或 UTF-8 .csv",
}


class ExcelParseError(ValueError):
    """隔离解析器可控失败，仅向父进程传递固定枚举原因码。"""

    def __init__(self, code: ErrorReason, message: str | None = None) -> None:
        super().__init__(message or ERROR_MESSAGES[code])
        self.code: ErrorReason = code


_UNSAFE_FIELD_CHARS = re.compile(r"[^a-zA-Z0-9_\u4e00-\u9fff]+")


def sanitize_field_name(raw_header: str, used: set[str]) -> str:
    """将任意原始表头规范为安全中英文字段名，保留汉字与英文，剔除特殊字符并保证唯一。"""
    cleaned = _UNSAFE_FIELD_CHARS.sub("_", raw_header.strip()).strip("_")
    if not cleaned:
        cleaned = "col"
    elif cleaned[0].isdigit():
        cleaned = f"c_{cleaned}"
    if cleaned == "suppressed":
        cleaned = "suppressed_col"
    base = cleaned[:58]
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


class Selection(Strict):
    sheet: str | None = None
    header: int = Field(1, ge=1, le=100)
    header_end: int | None = Field(None, ge=1, le=100)
    header_separator: str = Field("_", min_length=1, max_length=8)
    data_start: int | None = Field(None, ge=2, le=200)
    skip_tail_rows: int = Field(0, ge=0, le=50)
    fill_merged_cells: bool = True
    ignore_hidden: bool = False
    formula_errors_as_null: bool = True
    rows: int = Field(10000, ge=1, le=10000)
    file_format: Literal["auto", "xlsx", "csv"] = "auto"
    include_grid: bool = False

    @model_validator(mode="after")
    def _check_bounds(self) -> Selection:
        end = self.header_end if self.header_end is not None else self.header
        if end < self.header:
            raise ValueError("表头结束行不能小于表头起始行")
        if self.data_start is not None and self.data_start <= end:
            raise ValueError("数据起始行必须位于表头结束行之后")
        return self

    @property
    def effective_header_end(self) -> int:
        return self.header_end if self.header_end is not None else self.header

    @property
    def effective_data_start(self) -> int:
        return self.data_start if self.data_start is not None else self.effective_header_end + 1


class MergedSpan(Strict):
    start_row: int
    end_row: int
    start_col: int
    end_col: int


class GridRow(Strict):
    row_number: int
    cells: list[str]


class Layout(Strict):
    sheets: list[str] = Field(min_length=1, max_length=_MAX_SHEETS)
    headers: list[str] = Field(max_length=_MAX_COLUMNS)
    column_letters: list[str] = Field(default_factory=list, max_length=_MAX_COLUMNS)
    total_rows: int = 0
    grid: list[GridRow] = Field(default_factory=list, max_length=_PREVIEW_GRID_ROWS)
    merged_spans: list[MergedSpan] = Field(default_factory=list, max_length=64)
    detected_format: Literal["xlsx", "csv"] = "xlsx"
    header_warning: str | None = None


def _detect_format(raw: bytes, requested: Literal["auto", "xlsx", "csv"]) -> Literal["xlsx", "csv"]:
    if len(raw) > _MAX_RAW_BYTES or not raw:
        raise ExcelParseError("invalid_format")
    if raw.startswith(_OLE2_MAGIC):
        raise ExcelParseError("macro_or_encrypted")
    is_zip = raw.startswith(b"PK\x03\x04")
    if requested == "xlsx":
        if not is_zip:
            raise ExcelParseError("invalid_format")
        return "xlsx"
    if requested == "csv":
        if is_zip or b"\0" in raw:
            raise ExcelParseError("invalid_format")
        return "csv"
    if is_zip:
        return "xlsx"
    if b"\0" in raw:
        raise ExcelParseError("invalid_format")
    return "csv"


def _validate_xlsx(raw: bytes) -> None:
    try:
        archive = ZipFile(io.BytesIO(raw))
    except BadZipFile:
        raise ExcelParseError("corrupted_file") from None
    with archive:
        parts = archive.infolist()
        if len(parts) > _MAX_ARCHIVE_PARTS or sum(p.file_size for p in parts) > _MAX_UNZIPPED_BYTES:
            raise LimitExceeded
        if len(set(archive.namelist())) != len(parts):
            raise ExcelParseError("corrupted_file")
        for part in parts:
            name = part.orig_filename
            if name.startswith(("/", "\\")) or ".." in name.split("/") or "\\" in name:
                raise ExcelParseError("macro_or_encrypted")
            if part.flag_bits & 1 or part.compress_type not in (ZIP_DEFLATED, ZIP_STORED):
                raise ExcelParseError("macro_or_encrypted")
            if _FORBIDDEN_PART.search(name):
                raise ExcelParseError("macro_or_encrypted")
            if part.is_dir():
                if part.file_size != 0 or archive.read(part) != b"":
                    raise ExcelParseError("corrupted_file")
                continue
            if not _XML_CHECK_PART.fullmatch(name):
                continue
            data = archive.read(part)
            # 拒绝 DTD 和非 UTF-8 声明，防止预检与读取出现 XML 解释偏差。
            if b"\0" in data or b"<!" in data or re.search(rb"encoding\s*=\s*['\"](?!utf-8)", data[:200], re.I):
                raise ExcelParseError("unsafe_xml")
            try:
                root = ET.fromstring(data.decode("utf-8"))
            except UnicodeDecodeError, ET.ParseError:
                raise ExcelParseError("corrupted_file") from None
            if name == "[Content_Types].xml":
                for element in root.iter():
                    tag = element.tag.rsplit("}", 1)[-1]
                    if tag in {"Default", "Override"} and _DANGEROUS_CONTENT_TYPE.search(
                        element.get("ContentType", "")
                    ):
                        raise ExcelParseError("macro_or_encrypted")
            elif name == "xl/_rels/workbook.xml.rels":
                for element in root.iter():
                    if (
                        element.tag.rsplit("}", 1)[-1] == "Relationship"
                        and "externallink" in element.get("Type", "").lower()
                    ):
                        raise ExcelParseError("macro_or_encrypted")


def _format_cell(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        if value.hour == 0 and value.minute == 0 and value.second == 0 and value.microsecond == 0:
            return value.date().isoformat()
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    return text if text != "" else None


def _clip_preview(value: str | None) -> str:
    if not value:
        return ""
    text = value.replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= _PREVIEW_CELL_CHARS else text[: _PREVIEW_CELL_CHARS - 1] + "…"


def _check_uncomputed_formulas(raw: bytes, sheet_index_1based: int, min_row: int, max_row: int) -> None:
    """检查选中工作表目标区域是否存在无缓存值 `<v>` 的公式单元格。"""
    target = f"xl/worksheets/sheet{sheet_index_1based}.xml"
    with ZipFile(io.BytesIO(raw)) as archive:
        if target not in archive.namelist():
            return
        data = archive.read(target)
    try:
        root = ET.fromstring(data.decode("utf-8"))
    except UnicodeDecodeError, ET.ParseError:
        return
    for row_el in root.iter():
        if row_el.tag.rsplit("}", 1)[-1] != "row":
            continue
        r_attr = row_el.attrib.get("r")
        if r_attr and r_attr.isdigit():
            row_num = int(r_attr)
            if row_num < min_row or row_num > max_row:
                continue
        for cell_el in row_el:
            if cell_el.tag.rsplit("}", 1)[-1] != "c":
                continue
            has_formula = False
            has_value = False
            for child in cell_el:
                local = child.tag.rsplit("}", 1)[-1]
                if local == "f":
                    has_formula = True
                elif local in {"v", "is"} and (child.text is not None or len(child) > 0):
                    has_value = True
            if has_formula and not has_value:
                raise ExcelParseError("uncomputed_formula")


def _extract_table(
    matrix: list[tuple[int, list[str | None]]],
    col_letters_all: list[str],
    merged_ranges: list[tuple[int, int, int, int]],
    selection: Selection,
    sheets: list[str],
    detected_format: Literal["xlsx", "csv"],
) -> tuple[Layout, pl.DataFrame]:
    header_start = selection.header
    header_end = selection.effective_header_end
    data_start = selection.effective_data_start

    # 将 (row_number -> cells) 建索引；支持跳过隐藏行后的稀疏行号
    by_row: dict[int, list[str | None]] = dict(matrix)
    total_cols = len(col_letters_all)

    # 展开合并单元格查找表：(r, c_0based) -> (min_r, min_c_0based)
    merged_header_map: dict[tuple[int, int], tuple[int, int]] = {}
    merged_data_map: dict[tuple[int, int], tuple[int, int]] = {}
    for r1, c1, r2, c2 in merged_ranges:
        # 表头区域始终展开合并单元格以支持多行合并表头
        if r1 <= header_end and r2 >= header_start:
            for r in range(max(r1, header_start), min(r2, header_end) + 1):
                for c in range(c1, c2 + 1):
                    merged_header_map[(r, c)] = (r1, c1)
        if selection.fill_merged_cells and r2 >= data_start:
            for r in range(max(r1, data_start), r2 + 1):
                for c in range(c1, c2 + 1):
                    merged_data_map[(r, c)] = (r1, c1)

    def _cell_at(r: int, c: int, merge_map: dict[tuple[int, int], tuple[int, int]]) -> str | None:
        src_r, src_c = merge_map.get((r, c), (r, c))
        row_cells = by_row.get(src_r)
        if row_cells is None or src_c >= len(row_cells):
            return None
        return row_cells[src_c]

    # 1. 拼接每列多行表头
    raw_headers: list[str] = []
    for c in range(total_cols):
        parts: list[str] = []
        for r in range(header_start, header_end + 1):
            val = _cell_at(r, c, merged_header_map)
            if val is None:
                continue
            cleaned = val.strip()
            if not cleaned:
                continue
            if not parts or parts[-1] != cleaned:
                parts.append(cleaned)
        raw_headers.append(selection.header_separator.join(parts))

    # 2. 提取数据区有效行
    raw_data_rows: list[tuple[int, list[str | None]]] = []
    for row_num, _ in matrix:
        if row_num < data_start:
            continue
        line = [_cell_at(row_num, c, merged_data_map) for c in range(total_cols)]
        if all(v is None or v.strip() == "" for v in line):
            continue
        raw_data_rows.append((row_num, line))

    if selection.skip_tail_rows > 0:
        raw_data_rows = raw_data_rows[: max(0, len(raw_data_rows) - selection.skip_tail_rows)]

    # 3. 自动剔除“无表头且无数据”的空白列（前导/中间/尾部空列）
    active_cols: list[int] = []
    header_warning: str | None = None
    has_blank_header = False
    for c in range(total_cols):
        has_header = bool(raw_headers[c])
        has_data = any(bool(v and v.strip()) for _, row_vals in raw_data_rows for v in (row_vals[c],))
        if not has_header and not has_data:
            continue
        if not has_header and has_data:
            if not selection.include_grid:
                raise ExcelParseError("empty_header")
            has_blank_header = True
        active_cols.append(c)

    if not active_cols:
        if selection.include_grid:
            # 结构探测阶段仍展示原始非空列，方便用户可视化调整表头行范围
            active_cols = [
                c
                for c in range(total_cols)
                if any(bool(v and v.strip()) for _, cells in matrix[:_PREVIEW_GRID_ROWS] for v in (cells[c],))
            ]
            has_blank_header = True
        if not active_cols:
            raise ExcelParseError("empty_header")
    if len(active_cols) > _MAX_COLUMNS:
        raise ExcelParseError("too_many_columns")

    headers = [raw_headers[c] for c in active_cols]
    if any(len(h) > 128 for h in headers):
        raise ExcelParseError("empty_header")
    non_empty_headers = [h for h in headers if h]
    has_duplicate = len(set(non_empty_headers)) != len(non_empty_headers)
    if has_duplicate and not selection.include_grid:
        raise ExcelParseError("duplicate_header")
    if has_blank_header:
        header_warning = "当前表头行存在空表头列，请在上方调整表头起止行（可点选多行合并表头）"
    elif has_duplicate:
        header_warning = "拼接后的表头存在重复列名，请调整表头起止行范围或修改重复列标题"
    active_letters = [col_letters_all[c] for c in active_cols]

    # 4. 构造可选的前 15 行原始结构预览网格（仅未映射结构探测阶段返回）
    grid: list[GridRow] = []
    preview_spans: list[MergedSpan] = []
    if selection.include_grid:
        col_remap = {orig_c: idx + 1 for idx, orig_c in enumerate(active_cols)}
        preview_rows = matrix[:_PREVIEW_GRID_ROWS]
        max_preview_row = preview_rows[-1][0] if preview_rows else 0
        for row_num, cells in preview_rows:
            grid.append(
                GridRow(
                    row_number=row_num,
                    cells=[_clip_preview(cells[c] if c < len(cells) else None) for c in active_cols],
                )
            )
        for r1, c1, r2, c2 in merged_ranges:
            if r1 > max_preview_row:
                continue
            mapped_cols = [col_remap[c] for c in range(c1, c2 + 1) if c in col_remap]
            if not mapped_cols:
                continue
            preview_spans.append(
                MergedSpan(
                    start_row=r1,
                    end_row=min(r2, max_preview_row),
                    start_col=min(mapped_cols),
                    end_col=max(mapped_cols),
                )
            )
            if len(preview_spans) >= 64:
                break

    # 5. 构造 Polars DataFrame（仅当存在数据行或非仅预览时校验空数据）
    if not raw_data_rows:
        if selection.include_grid:
            layout = Layout(
                sheets=sheets,
                headers=headers,
                column_letters=active_letters,
                total_rows=0,
                grid=grid,
                merged_spans=preview_spans,
                detected_format=detected_format,
                header_warning=header_warning or "当前数据起始行下方没有数据行，请调整数据起始行或跳过末尾行数",
            )
            empty_schema: dict[str, pl.DataType | type[pl.DataType]] = {
                **{str(i): pl.String for i in range(1, len(headers) + 1)},
                SHEET_ROW: pl.Int64,
            }
            return layout, pl.DataFrame(schema=empty_schema)
        raise ExcelParseError("empty_data")

    rows: list[list[str | None]] = []
    numbers: list[int] = []
    size = 0
    for row_num, full_line in raw_data_rows:
        line = [full_line[c] for c in active_cols]
        size += sum(len(v) for v in line if v)
        if len(rows) >= selection.rows or size > _MAX_RAW_BYTES or (len(rows) + 1) * len(headers) > _MAX_CELLS:
            raise LimitExceeded
        rows.append(line)
        numbers.append(row_num)

    schema = {str(i): pl.String for i in range(1, len(headers) + 1)}
    frame = pl.DataFrame(rows, schema=schema, orient="row").with_columns(pl.Series(SHEET_ROW, numbers, dtype=pl.Int64))
    layout = Layout(
        sheets=sheets,
        headers=headers,
        column_letters=active_letters,
        total_rows=len(rows),
        grid=grid,
        merged_spans=preview_spans,
        detected_format=detected_format,
        header_warning=header_warning,
    )
    return layout, frame


def _parse_xlsx(raw: bytes, selection: Selection) -> tuple[Layout, pl.DataFrame]:
    _validate_xlsx(raw)
    try:
        book = load_workbook(io.BytesIO(raw), read_only=False, data_only=True, keep_links=False)
    except Exception:
        raise ExcelParseError("corrupted_file") from None
    try:
        visible_sheets: list[tuple[int, Worksheet]] = [
            (idx, ws) for idx, ws in enumerate(book.worksheets, 1) if ws.sheet_state == "visible"
        ]
        names = [ws.title for _, ws in visible_sheets]
        if not names or len(book.worksheets) > _MAX_SHEETS or any(len(name) > 31 for name in names):
            raise ExcelParseError("no_visible_sheet")
        if selection.sheet is None:
            return Layout(sheets=names, headers=[], detected_format="xlsx"), pl.DataFrame()
        matched = next(((idx, ws) for idx, ws in visible_sheets if ws.title == selection.sheet), None)
        if matched is None:
            raise ExcelParseError("sheet_not_found")
        sheet_idx, sheet = matched
        row_cap = selection.rows + selection.effective_data_start + selection.skip_tail_rows + 20
        max_row = min(sheet.max_row or 0, row_cap)
        max_col = min(sheet.max_column or 0, 200)
        if max_row == 0 or max_col == 0:
            raise ExcelParseError("empty_header")

        # 确定保留的原始列号（1-based），按需忽略隐藏列
        kept_raw_cols: list[int] = []
        col_letters_all: list[str] = []
        for col_idx in range(1, max_col + 1):
            letter = get_column_letter(col_idx)
            if selection.ignore_hidden and sheet.column_dimensions[letter].hidden:
                continue
            kept_raw_cols.append(col_idx)
            col_letters_all.append(letter)
        raw_col_to_idx = {raw_c: i for i, raw_c in enumerate(kept_raw_cols)}

        # 读取合并区间并映射到保留列索引
        merged_ranges: list[tuple[int, int, int, int]] = []
        raw_ranges = getattr(sheet.merged_cells, "ranges", ())
        for rng in raw_ranges:
            c1_raw, r1_raw, c2_raw, r2_raw = rng.bounds
            mapped = [raw_col_to_idx[c] for c in range(int(c1_raw), int(c2_raw) + 1) if c in raw_col_to_idx]
            if not mapped:
                continue
            merged_ranges.append((int(r1_raw), min(mapped), int(r2_raw), max(mapped)))

        # 逐行提取静态值并处理公式错误值
        matrix: list[tuple[int, list[str | None]]] = []
        for row_num in range(1, max_row + 1):
            if selection.ignore_hidden and sheet.row_dimensions[row_num].hidden:
                continue
            row_values: list[str | None] = []
            for col_idx in kept_raw_cols:
                cell = sheet.cell(row=row_num, column=col_idx)
                if cell.data_type == "e":
                    if selection.formula_errors_as_null:
                        row_values.append(None)
                    else:
                        raise ExcelParseError("formula_error")
                else:
                    row_values.append(_format_cell(cell.value))
            matrix.append((row_num, row_values))

        # 若数据区存在公式无缓存值，尽早给出明确提示
        _check_uncomputed_formulas(raw, sheet_idx, selection.header, max_row)
        return _extract_table(matrix, col_letters_all, merged_ranges, selection, names, "xlsx")
    finally:
        book.close()


def _decode_csv_text(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ExcelParseError("corrupted_file")


def _parse_csv(raw: bytes, selection: Selection) -> tuple[Layout, pl.DataFrame]:
    text = _decode_csv_text(raw)
    sheets = ["CSV"]
    if selection.sheet is None:
        return Layout(sheets=sheets, headers=[], detected_format="csv"), pl.DataFrame()
    if selection.sheet != "CSV":
        raise ExcelParseError("sheet_not_found")
    sample = "\n".join(text.splitlines()[:20])
    delimiter = ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
        delimiter = dialect.delimiter
    except csv.Error:
        if "\t" in sample and "," not in sample:
            delimiter = "\t"
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    raw_rows: list[list[str | None]] = []
    max_cols = 0
    limit_rows = selection.rows + selection.effective_data_start + selection.skip_tail_rows + 20
    for row in reader:
        if len(raw_rows) >= limit_rows:
            break
        cleaned = [cell if cell != "" else None for cell in row]
        max_cols = max(max_cols, len(cleaned))
        raw_rows.append(cleaned)
    if not raw_rows or max_cols == 0:
        raise ExcelParseError("empty_header")
    if max_cols > 200:
        raise ExcelParseError("too_many_columns")
    matrix: list[tuple[int, list[str | None]]] = [
        (idx, row + [None] * (max_cols - len(row))) for idx, row in enumerate(raw_rows, 1)
    ]
    col_letters = [get_column_letter(i) for i in range(1, max_cols + 1)]
    return _extract_table(matrix, col_letters, [], selection, sheets, "csv")


def parse(raw: bytes, selection: Selection) -> tuple[Layout, pl.DataFrame]:
    fmt = _detect_format(raw, selection.file_format)
    if fmt == "csv":
        return _parse_csv(raw, selection)
    return _parse_xlsx(raw, selection)


def worker(pipe: Pipe) -> None:
    selection = Selection.model_validate_json(pipe.receive())
    try:
        layout, frame = parse(pipe.receive(), selection)
    except MemoryError, LimitExceeded, PermissionError:
        raise
    except ExcelParseError as exc:
        pipe.send(f"err:{exc.code}".encode())
        return
    except Exception:
        # 第三方读取器对损坏工作簿会抛出多种异常，统一转换为固定枚举错误码。
        pipe.send(b"err:corrupted_file")
        return
    pipe.send(b"ok")
    pipe.send(layout.model_dump_json().encode())
    if selection.sheet is not None:
        pipe.write_frame(frame, selection.rows)
