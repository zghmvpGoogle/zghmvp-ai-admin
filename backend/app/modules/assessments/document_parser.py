"""考核方案文档安全纯文本提取器：支持 .txt / .md / .csv / .xlsx / .docx，防 Zip 炸弹与 XML 实体攻击。

不注册为 AI 工具：仅作为考核方案文档解析内部组件由服务层与异步任务调用。
"""

from __future__ import annotations

import csv
import io
import xml.etree.ElementTree as ET
import zipfile
import zlib
from typing import Final

import openpyxl

from app.core.errors import AppError, ErrorCode

SUPPORTED_SCHEME_DOCUMENT_EXTENSIONS: Final[frozenset[str]] = frozenset({"txt", "md", "csv", "xlsx", "docx"})
MAX_RAW_DOCUMENT_BYTES: Final[int] = 10 * 1024 * 1024  # 10 MB
MAX_ZIP_UNCOMPRESSED_BYTES: Final[int] = 10 * 1024 * 1024  # 10 MB 解压上限（防 Zip 炸弹）
MAX_ZIP_ENTRY_COUNT: Final[int] = 256
MAX_XLSX_SHEETS: Final[int] = 16
MAX_XLSX_ROWS: Final[int] = 2000
MAX_XLSX_COLS: Final[int] = 64
MAX_EXTRACTED_CHARS: Final[int] = 120_000
_ZIP_READ_CHUNK: Final[int] = 65_536

_WORD_NS: Final[str] = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W_P: Final[str] = f"{{{_WORD_NS}}}p"
_W_TBL: Final[str] = f"{{{_WORD_NS}}}tbl"
_W_TR: Final[str] = f"{{{_WORD_NS}}}tr"
_W_TC: Final[str] = f"{{{_WORD_NS}}}tc"
_W_T: Final[str] = f"{{{_WORD_NS}}}t"
_W_TAB: Final[str] = f"{{{_WORD_NS}}}tab"
_W_BR: Final[str] = f"{{{_WORD_NS}}}br"


def _decode_text_bytes(raw_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _validate_zip_archive_safety(raw_bytes: bytes, *, ext: str) -> None:
    """校验 ZIP 容器条目数、头部声明解压大小及真实流式解压总字节数，拦截 Zip 炸弹。"""
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRY_COUNT:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"文档压缩包内文件条目数过多（上限 {MAX_ZIP_ENTRY_COUNT} 个），已拒绝解析",
                    detail={"reason": "zip_entry_limit_exceeded", "max_entries": MAX_ZIP_ENTRY_COUNT},
                )
            declared_total = 0
            for info in infos:
                if info.file_size < 0:
                    raise AppError(ErrorCode.VALIDATION_FAILED, f".{ext} 文档压缩包元数据异常，已拒绝解析")
                declared_total += info.file_size
                if declared_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        f"文档解压后体积超过安全上限（{MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)} MB），已拒绝解析",
                        detail={"reason": "zip_bomb_detected", "max_bytes": MAX_ZIP_UNCOMPRESSED_BYTES},
                    )
            # 真实解压逐块计数，防止恶意构造伪造头信息的 Zip 炸弹
            actual_total = 0
            for info in infos:
                if info.is_dir():
                    continue
                with zf.open(info, mode="r") as member_fp:
                    while True:
                        chunk = member_fp.read(_ZIP_READ_CHUNK)
                        if not chunk:
                            break
                        actual_total += len(chunk)
                        if actual_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                            raise AppError(
                                ErrorCode.VALIDATION_FAILED,
                                f"文档实际解压体积超过安全上限（{MAX_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)} MB），"
                                "已拒绝解析",
                                detail={"reason": "zip_bomb_detected", "max_bytes": MAX_ZIP_UNCOMPRESSED_BYTES},
                            )
    except zipfile.BadZipFile, RuntimeError, zlib.error:
        raise AppError(ErrorCode.VALIDATION_FAILED, f".{ext} 文档格式损坏或已加密，无法解析") from None


def _extract_paragraph_text(p_elem: ET.Element) -> str:
    parts: list[str] = []
    for node in p_elem.iter():
        if node.tag == _W_T and node.text:
            parts.append(node.text)
        elif node.tag == _W_TAB:
            parts.append("\t")
        elif node.tag == _W_BR:
            parts.append("\n")
    return "".join(parts).strip()


def _extract_docx_text(raw_bytes: bytes) -> str:
    _validate_zip_archive_safety(raw_bytes, ext="docx")
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r") as zf:
            if "word/document.xml" not in zf.namelist():
                raise AppError(ErrorCode.VALIDATION_FAILED, "docx 文档缺少 word/document.xml 正文内容")
            xml_bytes = zf.read("word/document.xml")
    except zipfile.BadZipFile, RuntimeError, zlib.error:
        raise AppError(ErrorCode.VALIDATION_FAILED, "docx 文档格式损坏或已加密，无法解析") from None

    upper_xml = xml_bytes.upper()
    if b"<!DOCTYPE" in upper_xml or b"<!ENTITY" in upper_xml:
        raise AppError(ErrorCode.VALIDATION_FAILED, "docx 文档包含不安全的 XML 实体声明，已拒绝解析")

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        raise AppError(ErrorCode.VALIDATION_FAILED, "docx 正文 XML 解析失败，请检查文档格式") from None

    body = root.find(f"{{{_WORD_NS}}}body")
    if body is None:
        return ""

    lines: list[str] = []
    total_chars = 0
    for child in body:
        if child.tag == _W_P:
            text = _extract_paragraph_text(child)
            if text:
                lines.append(text)
                total_chars += len(text) + 1
        elif child.tag == _W_TBL:
            for tr in child.findall(_W_TR):
                cell_texts: list[str] = []
                for tc in tr.findall(_W_TC):
                    p_texts = [_extract_paragraph_text(p) for p in tc.findall(_W_P)]
                    joined_cell = " ".join(t for t in p_texts if t)
                    cell_texts.append(joined_cell)
                row_line = " | ".join(cell_texts).strip(" |")
                if row_line:
                    lines.append(row_line)
                    total_chars += len(row_line) + 1
        if total_chars >= MAX_EXTRACTED_CHARS:
            break

    return "\n".join(lines)[:MAX_EXTRACTED_CHARS]


def _extract_xlsx_text(raw_bytes: bytes) -> str:
    _validate_zip_archive_safety(raw_bytes, ext="xlsx")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    except Exception:
        raise AppError(ErrorCode.VALIDATION_FAILED, "xlsx 工作簿格式损坏，无法解析") from None

    lines: list[str] = []
    total_chars = 0
    try:
        for sheet_idx, sheet in enumerate(wb.worksheets):
            if sheet_idx >= MAX_XLSX_SHEETS:
                break
            lines.append(f"[工作表: {sheet.title}]")
            total_chars += len(lines[-1]) + 1
            for row_idx, row in enumerate(sheet.iter_rows(values_only=True, max_col=MAX_XLSX_COLS)):
                if row_idx >= MAX_XLSX_ROWS:
                    break
                cells = [str(cell).strip() if cell is not None else "" for cell in row]
                if not any(cells):
                    continue
                row_line = " | ".join(cells).rstrip(" |")
                lines.append(row_line)
                total_chars += len(row_line) + 1
                if total_chars >= MAX_EXTRACTED_CHARS:
                    break
            if total_chars >= MAX_EXTRACTED_CHARS:
                break
    finally:
        wb.close()

    return "\n".join(lines)[:MAX_EXTRACTED_CHARS]


def _extract_csv_text(raw_bytes: bytes) -> str:
    decoded = _decode_text_bytes(raw_bytes)
    reader = csv.reader(io.StringIO(decoded))
    lines: list[str] = []
    total_chars = 0
    for row_idx, row in enumerate(reader):
        if row_idx >= MAX_XLSX_ROWS:
            break
        cells = [cell.strip() for cell in row[:MAX_XLSX_COLS]]
        if not any(cells):
            continue
        line = " | ".join(cells)
        lines.append(line)
        total_chars += len(line) + 1
        if total_chars >= MAX_EXTRACTED_CHARS:
            break
    return "\n".join(lines)[:MAX_EXTRACTED_CHARS]


def extract_document_text(raw_bytes: bytes, *, extension: str) -> str:
    """按扩展名安全提取考核方案纯文本（拒绝不支持格式、超限文件与 Zip 炸弹）。"""
    ext = extension.strip().lower().lstrip(".")
    if ext not in SUPPORTED_SCHEME_DOCUMENT_EXTENSIONS:
        supported = "、".join(sorted(SUPPORTED_SCHEME_DOCUMENT_EXTENSIONS))
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"不支持的考核方案文档格式 .{ext}，当前支持：{supported}",
            detail={"extension": ext},
        )
    if len(raw_bytes) > MAX_RAW_DOCUMENT_BYTES:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"考核方案文档体积超过上限（{MAX_RAW_DOCUMENT_BYTES // (1024 * 1024)} MB）",
            detail={"max_bytes": MAX_RAW_DOCUMENT_BYTES},
        )

    if ext in {"txt", "md"}:
        extracted = _decode_text_bytes(raw_bytes)[:MAX_EXTRACTED_CHARS]
    elif ext == "csv":
        extracted = _extract_csv_text(raw_bytes)
    elif ext == "xlsx":
        extracted = _extract_xlsx_text(raw_bytes)
    else:
        extracted = _extract_docx_text(raw_bytes)

    cleaned = extracted.strip()
    if not cleaned:
        raise AppError(ErrorCode.VALIDATION_FAILED, "考核方案文档未提取到有效文本内容")
    return cleaned


__all__ = [
    "MAX_EXTRACTED_CHARS",
    "MAX_RAW_DOCUMENT_BYTES",
    "MAX_ZIP_ENTRY_COUNT",
    "MAX_ZIP_UNCOMPRESSED_BYTES",
    "SUPPORTED_SCHEME_DOCUMENT_EXTENSIONS",
    "extract_document_text",
]
