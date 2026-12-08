"""命名空间感知物理存储层：路径安全构造、符号链接拒绝、流式落盘与 12 类内容签名嗅探。

内部模块：仅允许被 app.modules.files.service 及单元测试导入。
"""

import contextlib
import hashlib
import logging
import os
import re
import zipfile
from collections.abc import AsyncIterable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Final
from urllib.parse import quote
from uuid import UUID, uuid4

from app.core.errors import AppError, ErrorCode
from app.db.audit_partitioning import SHANGHAI_TZ
from app.db.tenant.files import FileCategory

logger = logging.getLogger(__name__)

STREAM_CHUNK_SIZE: Final[int] = 65_536
_PROTECTED_FILES_PREFIX: Final[str] = "/_protected_files/"

_UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_CATEGORY_PATTERN = r"(?:export|staged_upload|announcement_asset|business_attachment|ai_attachment)"
_TENANT_KEY_RE: Final[re.Pattern[str]] = re.compile(
    rf"^tenants/{_UUID_PATTERN}/{_CATEGORY_PATTERN}/[0-9]{{4}}/(?:0[1-9]|1[0-2])/{_UUID_PATTERN}$"
)
_PLATFORM_KEY_RE: Final[re.Pattern[str]] = re.compile(
    rf"^platform/{_CATEGORY_PATTERN}/[0-9]{{4}}/(?:0[1-9]|1[0-2])/{_UUID_PATTERN}$"
)
_CONTROL_CHARS_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_EXTENSION_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9]{1,16}$")

_OLE2_MAGIC: Final[bytes] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_OOXML_PREFIX_BY_EXT: Final[dict[str, tuple[str, str]]] = {
    "xlsx": ("xl/", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "docx": ("word/", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "pptx": ("ppt/", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
}


class FileTooLargeError(Exception):
    """流式写入超过单文件字节上限时立即中止并抛出。"""

    def __init__(self, *, max_bytes: int) -> None:
        super().__init__(f"文件大小超过上限 {max_bytes} 字节")
        self.max_bytes = max_bytes


@dataclass(frozen=True, slots=True)
class StorageNamespace:
    """物理存储命名空间（租户命名空间或平台命名空间）。"""

    prefix: str
    is_platform: bool
    tenant_id: UUID | None = None

    @classmethod
    def tenant(cls, tenant_id: UUID) -> StorageNamespace:
        return cls(prefix=f"tenants/{tenant_id}", is_platform=False, tenant_id=tenant_id)

    @classmethod
    def platform(cls) -> StorageNamespace:
        return cls(prefix="platform", is_platform=True, tenant_id=None)


def build_storage_key(
    namespace: StorageNamespace,
    *,
    category: FileCategory,
    file_id: UUID,
    created_at: datetime,
) -> str:
    """按命名空间、类别、上海年月与文件编号生成存储键（绝不包含任何用户输入）。"""
    local_dt = created_at.astimezone(SHANGHAI_TZ)
    return f"{namespace.prefix}/{category.value}/{local_dt.year:04d}/{local_dt.month:02d}/{file_id}"


def validate_storage_key(namespace: StorageNamespace, storage_key: str) -> str:
    """强校验存储键格式与所属命名空间前缀一致，拒绝任何穿越或跨命名空间键。"""
    if not isinstance(storage_key, str) or "\x00" in storage_key:
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件标识异常", detail={"reason": "invalid_storage_key"})
    pattern = _PLATFORM_KEY_RE if namespace.is_platform else _TENANT_KEY_RE
    if pattern.fullmatch(storage_key) is None or not storage_key.startswith(f"{namespace.prefix}/"):
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件标识异常", detail={"reason": "namespace_mismatch"})
    return storage_key


def _reject_symlinks_along_path(root: Path, rel_parts: tuple[str, ...], *, file_id: UUID | None = None) -> None:
    """从 root 起逐段检查已存在的目录与文件，任一段为符号链接立即拒绝。"""
    cur = root
    for part in rel_parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                logger.error(
                    "拒绝访问包含符号链接的存储路径",
                    extra={"file_id": str(file_id) if file_id is not None else None},
                )
                raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "symlink_detected"})
        except OSError:
            logger.error(
                "检查存储路径属性失败",
                extra={"file_id": str(file_id) if file_id is not None else None},
            )
            raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_stat_error"}) from None


def resolve_storage_path(
    storage_root: Path,
    namespace: StorageNamespace,
    storage_key: str,
    *,
    file_id: UUID | None = None,
) -> Path:
    """解析存储键为绝对路径：先验键格式，再逐段拒绝符号链接并强制 is_relative_to(命名空间根)。"""
    validate_storage_key(namespace, storage_key)
    root_resolved = storage_root.resolve()
    rel_parts = tuple(storage_key.split("/"))
    _reject_symlinks_along_path(root_resolved, rel_parts, file_id=file_id)

    ns_root = (root_resolved / namespace.prefix).resolve()
    if not ns_root.is_relative_to(root_resolved):
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "namespace_escape"})

    candidate = (root_resolved / storage_key).resolve()
    if not candidate.is_relative_to(ns_root):
        logger.error(
            "文件路径越出所属命名空间根目录",
            extra={"file_id": str(file_id) if file_id is not None else None},
        )
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_escape"})
    return candidate


def resolve_tmp_dir(storage_root: Path, namespace: StorageNamespace) -> Path:
    """解析命名空间内 .tmp 临时目录，并逐段拒绝符号链接。"""
    root_resolved = storage_root.resolve()
    rel_parts = (*namespace.prefix.split("/"), ".tmp")
    _reject_symlinks_along_path(root_resolved, rel_parts)
    tmp_dir = (root_resolved / Path(*rel_parts)).resolve()
    ns_root = (root_resolved / namespace.prefix).resolve()
    if not tmp_dir.is_relative_to(ns_root):
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件存储目录异常")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    _reject_symlinks_along_path(root_resolved, rel_parts)
    return tmp_dir


def sanitize_filename(raw_name: str) -> tuple[str, str]:
    """净化原始文件名并提取小写扩展名；去除路径前缀与控制字符，空名或非法名抛 VALIDATION_FAILED。"""
    if not isinstance(raw_name, str) or "\x00" in raw_name:
        raise _validation_error("filename", "file_name_invalid", "文件名包含非法字符")

    # 取最后一段路径分量（兼容 POSIX / 与 Windows \）
    base = raw_name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _CONTROL_CHARS_RE.sub("", base).strip().strip(".")
    if not cleaned or cleaned in {".", ".."} or len(cleaned) > 255:
        raise _validation_error("filename", "file_name_invalid", "文件名无效或长度超过 255 个字符")

    if "." not in cleaned:
        raise _validation_error("filename", "file_name_invalid", "文件名必须包含有效扩展名")

    stem, raw_ext = cleaned.rsplit(".", 1)
    stem = stem.strip()
    ext = raw_ext.strip().lower()
    if not stem or not ext or _EXTENSION_RE.fullmatch(ext) is None:
        raise _validation_error("filename", "file_name_invalid", "文件名或扩展名格式无效")

    normalized = f"{stem}.{ext}"
    if len(normalized) > 255:
        raise _validation_error("filename", "file_name_invalid", "文件名长度不能超过 255 个字符")
    return normalized, ext


def _validation_error(field: str, code: str, message: str) -> AppError:
    return AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [{"loc": ["body", field], "code": code, "message": message}]},
    )


def sniff_file_content(file_path: Path, extension: str) -> str:
    """基于文件头魔数、OOXML ZIP 结构与文本编码对 12 类白名单格式执行内容签名嗅探，返回真实 MIME。"""
    ext = extension.lower()
    try:
        with file_path.open("rb") as fp:
            header = fp.read(16)
    except OSError:
        raise AppError(ErrorCode.INTERNAL_ERROR, "无法读取待校验文件") from None

    if ext in {"jpg", "jpeg"}:
        if header.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        raise _validation_error("file", "file_content_mismatch", "文件内容与图片格式（JPG/JPEG）不匹配")

    if ext == "png":
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        raise _validation_error("file", "file_content_mismatch", "文件内容与 PNG 图片格式不匹配")

    if ext == "gif":
        if header.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        raise _validation_error("file", "file_content_mismatch", "文件内容与 GIF 图片格式不匹配")

    if ext == "webp":
        if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
            return "image/webp"
        raise _validation_error("file", "file_content_mismatch", "文件内容与 WebP 图片格式不匹配")

    if ext == "pdf":
        if header.startswith(b"%PDF-"):
            return "application/pdf"
        raise _validation_error("file", "file_content_mismatch", "文件内容与 PDF 文档格式不匹配")

    if ext == "xls":
        if header.startswith(_OLE2_MAGIC):
            return "application/vnd.ms-excel"
        raise _validation_error("file", "file_content_mismatch", "文件内容与 XLS 表格格式不匹配")

    if ext in _OOXML_PREFIX_BY_EXT:
        required_prefix, mime = _OOXML_PREFIX_BY_EXT[ext]
        if not header.startswith(b"PK\x03\x04"):
            raise _validation_error("file", "file_content_mismatch", f"文件内容与 {ext.upper()} 文档格式不匹配")
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                names = zf.namelist()
        except zipfile.BadZipFile, OSError:
            raise _validation_error(
                "file",
                "file_content_mismatch",
                f"文件内容不是有效的 {ext.upper()} 压缩文档",
            ) from None
        has_content_types = "[Content_Types].xml" in names
        has_main_dir = any(name.startswith(required_prefix) for name in names)
        if not (has_content_types and has_main_dir):
            raise _validation_error("file", "file_content_mismatch", f"文件内容缺少 {ext.upper()} 必需结构")
        return mime

    if ext in {"csv", "txt"}:
        try:
            raw = file_path.read_bytes()
        except OSError:
            raise AppError(ErrorCode.INTERNAL_ERROR, "无法读取待校验文本文件") from None
        if b"\x00" in raw:
            raise _validation_error(
                "file",
                "file_content_mismatch",
                f"文件内容包含二进制空字节，不符合 {ext.upper()} 文本格式",
            )
        decoded_ok = False
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                raw.decode(encoding)
                decoded_ok = True
                break
            except UnicodeDecodeError:
                continue
        if not decoded_ok:
            raise _validation_error(
                "file",
                "file_content_mismatch",
                f"文件内容编码无效，仅支持 UTF-8 或 GB18030 的 {ext.upper()} 文本",
            )
        return "text/csv" if ext == "csv" else "text/plain"

    raise _validation_error("file", "file_type_not_allowed", f"不支持的文件扩展名：.{ext}")


def write_bytes_to_tmp(
    storage_root: Path,
    namespace: StorageNamespace,
    chunks: Iterable[bytes],
    *,
    max_bytes: int | None = None,
) -> tuple[Path, int, str]:
    """同步流式写入命名空间 .tmp 临时文件并计算 SHA-256；超上限立即中止并删除临时文件。"""
    tmp_dir = resolve_tmp_dir(storage_root, namespace)
    tmp_path = tmp_dir / f"{uuid4().hex}.tmp"
    hasher = hashlib.sha256()
    total = 0
    try:
        with tmp_path.open("wb") as fp:
            for chunk in chunks:
                if not chunk:
                    continue
                next_total = total + len(chunk)
                if max_bytes is not None and next_total > max_bytes:
                    raise FileTooLargeError(max_bytes=max_bytes)
                fp.write(chunk)
                hasher.update(chunk)
                total = next_total
            fp.flush()
            os.fsync(fp.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return tmp_path, total, hasher.hexdigest()


async def write_async_chunks_to_tmp(
    storage_root: Path,
    namespace: StorageNamespace,
    chunks: AsyncIterable[bytes],
    *,
    max_bytes: int | None = None,
) -> tuple[Path, int, str]:
    """异步流式写入命名空间 .tmp 临时文件并计算 SHA-256；超上限立即中止并删除临时文件。"""
    tmp_dir = resolve_tmp_dir(storage_root, namespace)
    tmp_path = tmp_dir / f"{uuid4().hex}.tmp"
    hasher = hashlib.sha256()
    total = 0
    try:
        with tmp_path.open("wb") as fp:
            async for chunk in chunks:
                if not chunk:
                    continue
                next_total = total + len(chunk)
                if max_bytes is not None and next_total > max_bytes:
                    raise FileTooLargeError(max_bytes=max_bytes)
                fp.write(chunk)
                hasher.update(chunk)
                total = next_total
            fp.flush()
            os.fsync(fp.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return tmp_path, total, hasher.hexdigest()


def commit_tmp_file(
    storage_root: Path,
    namespace: StorageNamespace,
    tmp_path: Path,
    storage_key: str,
    *,
    file_id: UUID | None = None,
) -> Path:
    """将已 fsync 的临时文件原子 os.replace 到最终存储位置（创建父目录并拒绝符号链接）。"""
    final_path = resolve_storage_path(storage_root, namespace, storage_key, file_id=file_id)
    final_path.parent.mkdir(parents=True, exist_ok=True)
    # 父目录创建后再次复核无符号链接
    final_path = resolve_storage_path(storage_root, namespace, storage_key, file_id=file_id)
    os.replace(tmp_path, final_path)
    return final_path


def open_file_nofollow(
    storage_root: Path,
    namespace: StorageNamespace,
    storage_key: str,
    *,
    file_id: UUID | None = None,
) -> BinaryIO:
    """安全打开存储文件（逐段拒绝符号链接 + O_NOFOLLOW 防止 TOCTOU 竞态）。"""
    full_path = resolve_storage_path(storage_root, namespace, storage_key, file_id=file_id)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(full_path, flags)
    except OSError:
        logger.error(
            "文件缺失、不可读或为符号链接",
            extra={"file_id": str(file_id) if file_id is not None else None},
        )
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件读取失败，请稍后重试") from None
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def build_content_disposition(download_name: str, *, ascii_fallback_name: str = "download") -> str:
    """构造同时兼容 ASCII 回退与 RFC 5987 UTF-8 中文文件名的 Content-Disposition 响应头。"""
    clean_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", ascii_fallback_name).strip("._") or "download"
    clean_name = _CONTROL_CHARS_RE.sub("", download_name).replace("/", "_").replace("\\", "_").strip() or clean_fallback
    encoded = quote(clean_name, safe="")
    return f"attachment; filename=\"{clean_fallback}\"; filename*=UTF-8''{encoded}"


def build_x_accel_redirect_path(storage_key: str) -> str:
    """构造 Nginx 内部转发路径 /_protected_files/<storage_key>（不含物理根目录）。"""
    return f"{_PROTECTED_FILES_PREFIX}{storage_key}"


def find_orphan_paths(
    storage_root: Path,
    namespace: StorageNamespace,
    known_storage_keys: set[str],
    *,
    min_age_seconds: float,
    now_ts: float,
) -> list[Path]:
    """扫描命名空间内无数据库记录且修改时间早于 min_age_seconds 的孤立磁盘文件（不跟随符号链接）。"""
    root_resolved = storage_root.resolve()
    ns_dir = root_resolved / namespace.prefix
    if not ns_dir.exists() or ns_dir.is_symlink() or not ns_dir.is_dir():
        return []

    cutoff_ts = now_ts - min_age_seconds
    orphans: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(ns_dir, followlinks=False):
        current_dir = Path(dirpath)
        # 跳过任何符号链接子目录，并跳过由分片续传专属留存逻辑接管的 _multipart 目录
        dirnames[:] = [
            d
            for d in dirnames
            if not (current_dir / d).is_symlink() and not (current_dir == ns_dir and d == "_multipart")
        ]
        for fname in filenames:
            candidate = current_dir / fname
            if candidate.is_symlink():
                continue
            try:
                st = candidate.lstat()
            except OSError:
                continue
            if st.st_mtime >= cutoff_ts:
                continue
            rel_key = candidate.relative_to(root_resolved).as_posix()
            if rel_key not in known_storage_keys:
                orphans.append(candidate)
    return sorted(orphans)


_UUID_FULL_RE: Final[re.Pattern[str]] = re.compile(rf"^{_UUID_PATTERN}$")


def remove_tenant_storage_tree(
    storage_root: Path,
    rel_parts: tuple[str, ...],
    *,
    tenant_id: UUID,
) -> bool:
    """安全删除单个已销毁租户的物理存储目录树（拒绝任意层级符号链接，强制路径位于 storage_root 内）。"""
    tid_str = str(tenant_id)
    if _UUID_FULL_RE.fullmatch(tid_str) is None:
        raise AppError(ErrorCode.INTERNAL_ERROR, "租户编号格式异常", detail={"reason": "invalid_tenant_id"})
    allowed_prefixes = (
        ("tenants", tid_str),
        ("pending_cleanup", "tenants", tid_str),
    )
    if rel_parts not in allowed_prefixes:
        raise AppError(ErrorCode.INTERNAL_ERROR, "非法租户存储清理路径", detail={"reason": "namespace_mismatch"})

    try:
        if storage_root.is_symlink():
            logger.error("拒绝在符号链接存储根目录上清理租户目录", extra={"tenant_id": tid_str})
            raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "symlink_detected"})
    except OSError:
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_stat_error"}) from None

    root_resolved = storage_root.resolve()
    cur = root_resolved
    for part in rel_parts:
        cur = cur / part
        try:
            if cur.is_symlink():
                logger.error(
                    "拒绝删除包含符号链接的租户存储路径",
                    extra={"tenant_id": tid_str, "segment": part},
                )
                raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "symlink_detected"})
            if not cur.exists():
                return False
        except OSError:
            logger.error("检查租户存储路径属性失败", extra={"tenant_id": tid_str})
            raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_stat_error"}) from None

    parent_resolved = (root_resolved / Path(*rel_parts[:-1])).resolve()
    target_dir = root_resolved / Path(*rel_parts)
    target_resolved = target_dir.resolve()
    if (
        not parent_resolved.is_relative_to(root_resolved)
        or parent_resolved == root_resolved
        or not target_resolved.is_relative_to(parent_resolved)
        or target_resolved == parent_resolved
        or not target_resolved.is_relative_to(root_resolved)
    ):
        logger.error("租户存储目录解析结果越出根目录边界", extra={"tenant_id": tid_str})
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_escape"})

    if not target_dir.is_dir():
        logger.error("目标租户存储路径不是目录", extra={"tenant_id": tid_str})
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "not_a_directory"})

    files_to_unlink: list[Path] = []
    dirs_bottom_up: list[Path] = []

    def _scan_dir(dir_path: Path) -> None:
        with os.scandir(dir_path) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            entry_path = Path(entry.path)
            if entry.is_symlink():
                logger.error(
                    "租户存储目录树内检测到符号链接，已中止删除",
                    extra={"tenant_id": tid_str},
                )
                raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "symlink_detected"})
            entry_resolved = entry_path.resolve()
            if not entry_resolved.is_relative_to(target_resolved) or entry_resolved == target_resolved:
                logger.error("租户存储子项越出租户目录根", extra={"tenant_id": tid_str})
                raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_escape"})
            if entry.is_dir(follow_symlinks=False):
                _scan_dir(entry_path)
                dirs_bottom_up.append(entry_path)
            else:
                files_to_unlink.append(entry_path)

    _scan_dir(target_dir)

    for file_path in files_to_unlink:
        if file_path.is_symlink():
            raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "symlink_detected"})
        if not file_path.resolve().is_relative_to(target_resolved):
            raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_escape"})
        file_path.unlink(missing_ok=True)

    for sub_dir in dirs_bottom_up:
        if sub_dir.is_symlink():
            raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "symlink_detected"})
        if not sub_dir.resolve().is_relative_to(target_resolved):
            raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_escape"})
        with contextlib.suppress(FileNotFoundError):
            sub_dir.rmdir()

    if target_dir.is_symlink():
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "symlink_detected"})
    if target_dir.resolve() != target_resolved or not target_resolved.is_relative_to(parent_resolved):
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_escape"})
    with contextlib.suppress(FileNotFoundError):
        target_dir.rmdir()
    return True


def purge_tenant_storage_dirs(storage_root: Path, *, tenant_id: UUID) -> tuple[bool, bool]:
    """安全移除已删租户的 tenants/<tenant_id> 与 pending_cleanup/tenants/<tenant_id> 两个目录。"""
    tid_str = str(tenant_id)
    removed_main = remove_tenant_storage_tree(storage_root, ("tenants", tid_str), tenant_id=tenant_id)
    removed_pending = remove_tenant_storage_tree(
        storage_root,
        ("pending_cleanup", "tenants", tid_str),
        tenant_id=tenant_id,
    )
    return removed_main, removed_pending


def scan_stale_tenant_storage_candidates(
    storage_root: Path,
    *,
    min_age_seconds: float,
    now_ts: float,
) -> list[tuple[UUID, tuple[str, ...]]]:
    """扫描 tenants/ 与 pending_cleanup/tenants/ 下修改时间超过 min_age_seconds 的非符号链接租户目录候选。"""
    try:
        if not storage_root.exists() or storage_root.is_symlink() or not storage_root.is_dir():
            return []
    except OSError:
        return []

    root_resolved = storage_root.resolve()
    cutoff_ts = now_ts - min_age_seconds
    candidates: list[tuple[UUID, tuple[str, ...]]] = []

    for prefix_parts in (("tenants",), ("pending_cleanup", "tenants")):
        cur = root_resolved
        valid_prefix = True
        for part in prefix_parts:
            cur = cur / part
            try:
                if not cur.exists() or cur.is_symlink() or not cur.is_dir():
                    valid_prefix = False
                    break
            except OSError:
                valid_prefix = False
                break
        if not valid_prefix:
            continue

        parent_resolved = cur.resolve()
        if not parent_resolved.is_relative_to(root_resolved) or parent_resolved == root_resolved:
            continue

        try:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue

        for entry in entries:
            if entry.is_symlink():
                logger.warning("跳过符号链接租户目录候选", extra={"dir_name": entry.name})
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue
            if _UUID_FULL_RE.fullmatch(entry.name) is None:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_mtime >= cutoff_ts:
                continue
            candidates.append((UUID(entry.name), (*prefix_parts, entry.name)))

    return candidates


_MULTIPART_DIR_NAME: Final[str] = "_multipart"


def resolve_multipart_root_dir(
    storage_root: Path,
    tenant_id: UUID,
    *,
    create: bool = False,
) -> Path:
    """解析租户命名空间内的 _multipart 根目录（仅 UUID 段，拒绝任何符号链接与路径穿越）。"""
    tid_str = str(tenant_id)
    if _UUID_FULL_RE.fullmatch(tid_str) is None:
        raise AppError(ErrorCode.INTERNAL_ERROR, "租户编号格式异常", detail={"reason": "invalid_tenant_id"})
    root_resolved = storage_root.resolve()
    rel_parts = ("tenants", tid_str, _MULTIPART_DIR_NAME)
    _reject_symlinks_along_path(root_resolved, rel_parts)
    ns_root = (root_resolved / "tenants" / tid_str).resolve()
    if not ns_root.is_relative_to(root_resolved):
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "namespace_escape"})
    mp_root = (root_resolved / Path(*rel_parts)).resolve()
    if not mp_root.is_relative_to(ns_root):
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_escape"})
    if create:
        mp_root.mkdir(parents=True, exist_ok=True)
        _reject_symlinks_along_path(root_resolved, rel_parts)
    return mp_root


def resolve_multipart_session_dir(
    storage_root: Path,
    tenant_id: UUID,
    session_id: UUID,
    *,
    create: bool = False,
) -> Path:
    """解析单个分片上传会话临时目录 tenants/<tenant_id>/_multipart/<session_id>。"""
    tid_str = str(tenant_id)
    sid_str = str(session_id)
    if _UUID_FULL_RE.fullmatch(tid_str) is None or _UUID_FULL_RE.fullmatch(sid_str) is None:
        raise AppError(ErrorCode.INTERNAL_ERROR, "上传会话标识异常", detail={"reason": "invalid_session_id"})
    root_resolved = storage_root.resolve()
    mp_root = resolve_multipart_root_dir(storage_root, tenant_id, create=create)
    rel_parts = ("tenants", tid_str, _MULTIPART_DIR_NAME, sid_str)
    _reject_symlinks_along_path(root_resolved, rel_parts)
    session_dir = (mp_root / sid_str).resolve()
    if not session_dir.is_relative_to(mp_root) or session_dir == mp_root:
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_escape"})
    if create:
        session_dir.mkdir(parents=True, exist_ok=True)
        _reject_symlinks_along_path(root_resolved, rel_parts)
    return session_dir


def resolve_multipart_part_path(
    storage_root: Path,
    tenant_id: UUID,
    session_id: UUID,
    part_number: int,
    *,
    create_dir: bool = False,
) -> Path:
    """解析单个分片文件路径 tenants/<tenant_id>/_multipart/<session_id>/<part_number>.part。"""
    if isinstance(part_number, bool) or not isinstance(part_number, int) or part_number < 1:
        raise AppError(ErrorCode.INTERNAL_ERROR, "分片序号格式异常", detail={"reason": "invalid_part_number"})
    session_dir = resolve_multipart_session_dir(storage_root, tenant_id, session_id, create=create_dir)
    part_name = f"{part_number}.part"
    part_path = (session_dir / part_name).resolve()
    if part_path.parent != session_dir or part_path.is_symlink():
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_escape"})
    return part_path


def write_multipart_part_bytes(
    storage_root: Path,
    tenant_id: UUID,
    session_id: UUID,
    part_number: int,
    data: bytes,
) -> tuple[Path, int, str]:
    """原子写入单个分片文件并返回 (物理路径, 字节数, SHA-256)。"""
    part_path = resolve_multipart_part_path(storage_root, tenant_id, session_id, part_number, create_dir=True)
    tmp_path = part_path.parent / f".{part_number}.{uuid4().hex}.tmp"
    hasher = hashlib.sha256()
    try:
        with tmp_path.open("wb") as fp:
            fp.write(data)
            fp.flush()
            os.fsync(fp.fileno())
        hasher.update(data)
        os.replace(tmp_path, part_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return part_path, len(data), hasher.hexdigest()


def assemble_multipart_to_tmp(
    storage_root: Path,
    tenant_id: UUID,
    session_id: UUID,
    total_parts: int,
) -> tuple[Path, int, str]:
    """顺序流式合并 1..total_parts 分片为命名空间 .tmp 临时文件，计算整文件总字节数与 SHA-256。"""
    namespace = StorageNamespace.tenant(tenant_id)
    tmp_dir = resolve_tmp_dir(storage_root, namespace)
    tmp_path = tmp_dir / f"{uuid4().hex}.tmp"
    hasher = hashlib.sha256()
    total_size = 0
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        with tmp_path.open("wb") as out_fp:
            for part_no in range(1, total_parts + 1):
                part_path = resolve_multipart_part_path(storage_root, tenant_id, session_id, part_no, create_dir=False)
                try:
                    fd = os.open(part_path, flags)
                except OSError:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        f"第 {part_no} 片文件缺失，请重新上传该分片",
                        detail={"part_number": part_no},
                    ) from None
                try:
                    with os.fdopen(fd, "rb") as in_fp:
                        while True:
                            chunk = in_fp.read(STREAM_CHUNK_SIZE)
                            if not chunk:
                                break
                            out_fp.write(chunk)
                            hasher.update(chunk)
                            total_size += len(chunk)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                    raise
            out_fp.flush()
            os.fsync(out_fp.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return tmp_path, total_size, hasher.hexdigest()


def remove_multipart_session_dir(
    storage_root: Path,
    tenant_id: UUID,
    session_id: UUID,
) -> bool:
    """安全删除单个分片上传会话目录 tenants/<tenant_id>/_multipart/<session_id>（拒绝符号链接）。"""
    session_dir = resolve_multipart_session_dir(storage_root, tenant_id, session_id, create=False)
    if not session_dir.exists():
        return False
    if session_dir.is_symlink() or not session_dir.is_dir():
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "symlink_detected"})

    with os.scandir(session_dir) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        entry_path = Path(entry.path)
        if entry.is_symlink():
            raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "symlink_detected"})
        resolved = entry_path.resolve()
        if not resolved.is_relative_to(session_dir) or resolved == session_dir:
            raise AppError(ErrorCode.INTERNAL_ERROR, "文件访问异常", detail={"reason": "path_escape"})
        if entry.is_dir(follow_symlinks=False):
            with contextlib.suppress(OSError):
                entry_path.rmdir()
        else:
            entry_path.unlink(missing_ok=True)
    with contextlib.suppress(FileNotFoundError):
        session_dir.rmdir()
    return True


def scan_orphan_multipart_dirs(
    storage_root: Path,
    tenant_id: UUID,
    active_session_ids: set[UUID],
    *,
    min_age_seconds: float,
    now_ts: float,
) -> list[UUID]:
    """扫描租户 _multipart/ 下无活跃会话且修改时间超过 min_age_seconds 的孤立会话目录。"""
    mp_root = resolve_multipart_root_dir(storage_root, tenant_id, create=False)
    if not mp_root.exists() or mp_root.is_symlink() or not mp_root.is_dir():
        return []
    cutoff_ts = now_ts - min_age_seconds
    orphans: list[UUID] = []
    try:
        with os.scandir(mp_root) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            continue
        if _UUID_FULL_RE.fullmatch(entry.name) is None:
            continue
        sid = UUID(entry.name)
        if sid in active_session_ids:
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if st.st_mtime >= cutoff_ts:
            continue
        orphans.append(sid)
    return orphans
