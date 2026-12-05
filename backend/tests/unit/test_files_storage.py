"""文件存储辅助：安全路径、文件名清洗、12 种内容嗅探、Content-Disposition 单元测试。"""

import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.errors import AppError, ErrorCode
from app.db.tenant.files import FileCategory
from app.modules.files.storage import (
    StorageNamespace,
    build_content_disposition,
    build_storage_key,
    resolve_storage_path,
    sanitize_filename,
    sniff_file_content,
    validate_storage_key,
)


def _make_ooxml_bytes(entry_prefix: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types/>')
        zf.writestr(f"{entry_prefix}main.xml", "<root/>")
    return buf.getvalue()


def test_sanitize_filename_and_extension() -> None:
    clean1, ext1 = sanitize_filename("../../etc/passwd.png")
    assert clean1 == "passwd.png"
    assert ext1 == "png"

    with pytest.raises(AppError) as nul_err:
        sanitize_filename("evil\x00.png")
    assert nul_err.value.code is ErrorCode.VALIDATION_FAILED

    clean2, ext2 = sanitize_filename("  员工名单（2026）.XLSX \r\n")
    assert clean2 == "员工名单（2026）.xlsx"
    assert ext2 == "xlsx"

    with pytest.raises(AppError) as no_ext_err:
        sanitize_filename("no_ext")
    assert no_ext_err.value.code is ErrorCode.VALIDATION_FAILED

    with pytest.raises(AppError) as empty_err:
        sanitize_filename("   ")
    assert empty_err.value.code is ErrorCode.VALIDATION_FAILED


def test_storage_key_builders_and_safe_resolve(tmp_path: Path) -> None:
    tenant_id = uuid4()
    other_tenant_id = uuid4()
    file_id = uuid4()
    ts = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)

    tenant_ns = StorageNamespace.tenant(tenant_id)
    other_ns = StorageNamespace.tenant(other_tenant_id)
    platform_ns = StorageNamespace.platform()

    tenant_key = build_storage_key(tenant_ns, category=FileCategory.EXPORT, file_id=file_id, created_at=ts)
    assert tenant_key == f"tenants/{tenant_id}/export/2026/08/{file_id}"
    validate_storage_key(tenant_ns, tenant_key)

    platform_key = build_storage_key(platform_ns, category=FileCategory.EXPORT, file_id=file_id, created_at=ts)
    assert platform_key == f"platform/export/2026/08/{file_id}"
    validate_storage_key(platform_ns, platform_key)

    # 跨租户键必须被拒绝
    with pytest.raises(AppError) as cross_err:
        validate_storage_key(other_ns, tenant_key)
    assert cross_err.value.code is ErrorCode.INTERNAL_ERROR

    resolved = resolve_storage_path(tmp_path, tenant_ns, tenant_key)
    assert resolved == (tmp_path / tenant_key).resolve()

    # 路径穿越必须被拒绝
    with pytest.raises(AppError) as trav_err:
        resolve_storage_path(tmp_path, tenant_ns, "../outside.txt")
    assert trav_err.value.code is ErrorCode.INTERNAL_ERROR

    # 符号链接指向根目录外必须被拒绝
    outside = tmp_path.parent / f"outside-{uuid4().hex}.txt"
    outside.write_text("secret", encoding="utf-8")
    try:
        link_file = tmp_path / tenant_key
        link_file.parent.mkdir(parents=True, exist_ok=True)
        link_file.symlink_to(outside)
        with pytest.raises(AppError) as sym_err:
            resolve_storage_path(tmp_path, tenant_ns, tenant_key)
        assert sym_err.value.code is ErrorCode.INTERNAL_ERROR
    finally:
        outside.unlink(missing_ok=True)


@pytest.mark.parametrize(
    ("ext", "payload", "expected_mime"),
    [
        ("jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 16, "image/jpeg"),
        ("jpeg", b"\xff\xd8\xff\xe1\x00\x10Exif" + b"\x00" * 16, "image/jpeg"),
        ("png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image/png"),
        ("webp", b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 8, "image/webp"),
        ("gif", b"GIF89a" + b"\x00" * 16, "image/gif"),
        ("pdf", b"%PDF-1.7\n%test\n", "application/pdf"),
        ("xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 16, "application/vnd.ms-excel"),
        (
            "xlsx",
            _make_ooxml_bytes("xl/"),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        (
            "docx",
            _make_ooxml_bytes("word/"),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        (
            "pptx",
            _make_ooxml_bytes("ppt/"),
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ),
        ("csv", "姓名,工号\n张三,E001\n".encode(), "text/csv"),
        ("txt", "你好世界".encode("gb18030"), "text/plain"),
    ],
)
def test_sniff_valid_12_file_types(tmp_path: Path, ext: str, payload: bytes, expected_mime: str) -> None:
    target = tmp_path / f"sample.{ext}"
    target.write_bytes(payload)
    assert sniff_file_content(target, ext) == expected_mime


@pytest.mark.parametrize(
    ("ext", "payload"),
    [
        # 改名伪装为 png 的 svg / html / exe / js
        ("png", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
        ("png", b"<!DOCTYPE html><html><body>hi</body></html>"),
        ("png", b"MZ\x90\x00\x03\x00\x00\x00"),
        ("png", b"console.log('evil');"),
        # png 内容伪装为 pdf
        ("pdf", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16),
        # zip 不含 xl/ 伪装为 xlsx
        ("xlsx", _make_ooxml_bytes("word/")),
        # 空字节二进制伪装为 csv / txt
        ("csv", b"a,b\n1,\x002\n"),
        ("txt", b"\x89PNG\r\n\x1a\n\x00\x00"),
    ],
)
def test_sniff_rejects_disguised_files(tmp_path: Path, ext: str, payload: bytes) -> None:
    target = tmp_path / f"bad.{ext}"
    target.write_bytes(payload)
    with pytest.raises(AppError) as err:
        sniff_file_content(target, ext)
    assert err.value.code is ErrorCode.VALIDATION_FAILED


def test_build_content_disposition_ascii_and_utf8() -> None:
    header = build_content_disposition("员工导出_2026.xlsx", ascii_fallback_name="export.xlsx")
    assert 'filename="export.xlsx"' in header
    assert "filename*=UTF-8''" in header
    assert "%E5%91%98%E5%B7%A5" in header
