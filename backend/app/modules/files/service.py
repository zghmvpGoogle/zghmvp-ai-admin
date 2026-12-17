"""文件管理核心服务：暂存上传校验、系统生成落盘、绑定/释放/物理清理、配额并发扣减与校准、统一下载出口。

不注册为 AI 工具：文件上传、下载与存储用量查询涉及批量字节流与文件权限边界，不向 AI 智能体开放。
"""

import asyncio
import contextlib
import hashlib
import hmac
import logging
import math
from collections.abc import AsyncIterable, Awaitable, Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, Final, Literal
from uuid import UUID, uuid4
from weakref import WeakKeyDictionary

from fastapi.responses import Response, StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext, align_read_grants_to_snapshot, allowed_domains, scope_filter
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import FILE_ITEM_READ, FILE_ITEM_UPLOAD
from app.auth.tenant_audit import TenantAuditAction, TenantAuditActorType, TenantAuditOutcome, write_tenant_audit
from app.core.cancellation import await_completion
from app.core.config_registry import (
    DEFAULT_UPLOAD_MULTIPART_MAX_SIZE_MB,
    DEFAULT_UPLOAD_MULTIPART_SESSION_TTL_HOURS,
    RETENTION_DELETED_ATTACHMENT_DAYS_KEY,
    UPLOAD_ALLOWED_EXTENSIONS_KEY,
    UPLOAD_MAX_FILE_MB_KEY,
    UPLOAD_MAX_INLINE_IMAGE_MB_KEY,
    UPLOAD_MULTIPART_MAX_SIZE_MB_KEY,
    UPLOAD_MULTIPART_SESSION_TTL_HOURS_KEY,
    parse_upload_extensions,
)
from app.core.config_store import get_config_value, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.core.settings import FileDeliveryMode
from app.db.platform.files import PlatformStoredFile
from app.db.platform.plans import Plan
from app.db.platform.tenants import Tenant
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import (
    FileCategory,
    FileStatus,
    MultipartUploadPart,
    MultipartUploadSession,
    MultipartUploadStatus,
    StoredFile,
    TenantStorageUsage,
)
from app.modules.files.schemas import (
    AbortMultipartUploadResponse,
    CompleteMultipartUploadResponse,
    FileBoundObjectSummary,
    FileListSort,
    FileOwnerSummary,
    InitMultipartUploadRequest,
    InitMultipartUploadResponse,
    ListTenantFilesQuery,
    MultipartUploadCategory,
    MultipartUploadedPartItem,
    MultipartUploadSessionResponse,
    StorageCategoryUsageItem,
    TenantFileListItem,
    TenantFileListResponse,
    TenantStorageUsageResponse,
    UploadMultipartPartResponse,
)
from app.modules.files.storage import (
    STREAM_CHUNK_SIZE,
    FileTooLargeError,
    StorageNamespace,
    assemble_multipart_to_tmp,
    build_content_disposition,
    build_storage_key,
    build_x_accel_redirect_path,
    commit_tmp_file,
    find_orphan_paths,
    open_file_nofollow,
    purge_tenant_storage_dirs,
    remove_multipart_session_dir,
    remove_tenant_storage_tree,
    resolve_storage_path,
    sanitize_filename,
    scan_orphan_multipart_dirs,
    scan_stale_tenant_storage_candidates,
    sniff_file_content,
    write_async_chunks_to_tmp,
    write_bytes_to_tmp,
    write_multipart_part_bytes,
)
from app.tasks.dispatch import find_inflight_tenant_drop_ids

logger = logging.getLogger(__name__)

type UploadPurpose = Literal["general", "inline_image"]

_BYTES_PER_MB: Final[int] = 1024 * 1024
_BYTES_PER_GB: Final[int] = 1024 * 1024 * 1024
INLINE_IMAGE_EXTENSIONS: Final[frozenset[str]] = frozenset({"jpg", "jpeg", "png", "webp", "gif"})


@dataclass(frozen=True, slots=True)
class VerifiedBoundFile:
    """经过流式 SHA-256 与非符号链接校验的已绑定租户存储文件句柄元信息。"""

    file_id: UUID
    path: Path
    sha256: str
    size_bytes: int
    device: int
    inode: int


@dataclass(frozen=True, slots=True)
class StorageCalibrationResult:
    """存储用量校准结果。"""

    previous_used_bytes: int
    previous_file_count: int
    actual_used_bytes: int
    actual_file_count: int
    calibrated_at: datetime

    @property
    def drifted(self) -> bool:
        return self.previous_used_bytes != self.actual_used_bytes or self.previous_file_count != self.actual_file_count


def _validation_error(field: str, code: str, message: str) -> AppError:
    return AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [{"loc": ["body", field], "code": code, "message": message}]},
    )


def _get_platform_upload_extensions() -> frozenset[str]:
    raw = get_config_value(UPLOAD_ALLOWED_EXTENSIONS_KEY)
    if not isinstance(raw, str) or not raw.strip():
        raise RuntimeError(f"配置项 {UPLOAD_ALLOWED_EXTENSIONS_KEY} 无效")
    return frozenset(tok for tok in parse_upload_extensions(raw) if tok)


def _get_platform_upload_max_bytes(*, purpose: UploadPurpose) -> int:
    key = UPLOAD_MAX_INLINE_IMAGE_MB_KEY if purpose == "inline_image" else UPLOAD_MAX_FILE_MB_KEY
    raw = get_config_value(key)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise RuntimeError(f"配置项 {key} 必须为正整数")
    return raw * _BYTES_PER_MB


def _get_platform_deleted_attachment_days() -> int:
    raw = get_config_value(RETENTION_DELETED_ATTACHMENT_DAYS_KEY)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise RuntimeError(f"配置项 {RETENTION_DELETED_ATTACHMENT_DAYS_KEY} 必须为正整数")
    return raw


def get_upload_max_bytes(tenant_id: UUID | None, *, purpose: UploadPurpose) -> int:
    """获取当前租户或平台级生效的上传大小上限（字节）。"""
    if tenant_id is None:
        return _get_platform_upload_max_bytes(purpose=purpose)
    return _get_tenant_upload_max_bytes(tenant_id, purpose=purpose)


def _get_tenant_upload_extensions(tenant_id: UUID) -> frozenset[str]:
    raw = get_tenant_config_value(UPLOAD_ALLOWED_EXTENSIONS_KEY, tenant_id)
    if not isinstance(raw, str) or not raw.strip():
        raise RuntimeError(f"配置项 {UPLOAD_ALLOWED_EXTENSIONS_KEY} 无效")
    return frozenset(tok for tok in parse_upload_extensions(raw) if tok)


def _get_tenant_upload_max_bytes(tenant_id: UUID, *, purpose: UploadPurpose) -> int:
    key = UPLOAD_MAX_INLINE_IMAGE_MB_KEY if purpose == "inline_image" else UPLOAD_MAX_FILE_MB_KEY
    raw = get_tenant_config_value(key, tenant_id)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise RuntimeError(f"配置项 {key} 必须为正整数")
    return raw * _BYTES_PER_MB


def _get_tenant_deleted_attachment_days(tenant_id: UUID) -> int:
    raw = get_tenant_config_value(RETENTION_DELETED_ATTACHMENT_DAYS_KEY, tenant_id)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise RuntimeError(f"配置项 {RETENTION_DELETED_ATTACHMENT_DAYS_KEY} 必须为正整数")
    return raw


async def _read_tenant_storage_quota_bytes(platform_session: AsyncSession, tenant_id: UUID) -> int:
    """从平台库实时读取租户当前套餐存储配额（字节）；必须在获取租户库行锁前执行以维持 P -> T 顺序。"""
    quota_gb = (
        await platform_session.execute(
            select(Plan.storage_quota_gb).join(Tenant, Tenant.plan_id == Plan.id).where(Tenant.id == tenant_id)
        )
    ).scalar_one_or_none()
    if quota_gb is None:
        raise RuntimeError(f"无法读取租户 {tenant_id} 的套餐存储配额")
    return int(quota_gb) * _BYTES_PER_GB


async def _lock_and_reserve_quota(
    tenant_session: AsyncSession,
    *,
    quota_bytes: int,
    required_bytes: int,
    now: datetime,
) -> TenantStorageUsage:
    """在租户库事务内行锁 tenant_storage_usage 单行并原子校验、扣减配额。"""
    usage = (
        await tenant_session.execute(
            select(TenantStorageUsage)
            .where(TenantStorageUsage.id == 1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if usage is None:
        raise RuntimeError("租户库缺少 tenant_storage_usage 初始用量行")
    if usage.used_bytes + required_bytes > quota_bytes:
        raise AppError(
            ErrorCode.PLAN_LIMIT_EXCEEDED,
            "本租户存储空间已达到套餐上限，请清理历史文件或联系平台管理员升级套餐",
            detail={
                "quota": "storage",
                "used_bytes": int(usage.used_bytes),
                "limit_bytes": int(quota_bytes),
                "required_bytes": int(required_bytes),
            },
        )
    usage.used_bytes = int(usage.used_bytes) + required_bytes
    usage.file_count = int(usage.file_count) + 1
    usage.updated_at = now
    await tenant_session.flush()
    return usage


# 不注册为 AI 工具：文件上传属于用户直接上传与配额控制流程。
async def stage_upload(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    owner_account_id: UUID,
    owner_employee_id: UUID | None,
    purpose: UploadPurpose,
    filename: str,
    declared_content_type: str | None,
    chunks: Iterable[bytes] | AsyncIterable[bytes],
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> tuple[StoredFile, Path]:
    """暂存上传文件：文件名净化 -> 扩展名白名单 -> 流式写临时文件与大小上限 -> 内容嗅探 -> 配额扣减 -> 原子落盘。

    注意：绝不自行提交事务；调用方若后续回滚应删除返回的物理路径。
    """
    _ = declared_content_type  # 以服务端内容嗅探结果为准，不信任客户端声明 Content-Type
    now = read_clock(clock)
    clean_name, ext = sanitize_filename(filename)

    allowed_exts = _get_tenant_upload_extensions(tenant_id)
    if purpose == "inline_image":
        allowed_exts = allowed_exts & INLINE_IMAGE_EXTENSIONS
    if ext not in allowed_exts:
        raise _validation_error("file", "file_type_not_allowed", f"不允许上传 .{ext} 类型的文件")

    max_bytes = _get_tenant_upload_max_bytes(tenant_id, purpose=purpose)
    namespace = StorageNamespace.tenant(tenant_id)

    # 先按 P -> T 顺序读取实时配额上限，避免持租户锁后再查平台库
    quota_bytes = await _read_tenant_storage_quota_bytes(platform_session, tenant_id)

    tmp_path: Path | None = None
    final_path: Path | None = None
    try:
        try:
            if isinstance(chunks, AsyncIterable):
                tmp_path, size_bytes, sha256 = await write_async_chunks_to_tmp(
                    storage_root,
                    namespace,
                    chunks,
                    max_bytes=max_bytes,
                )
            else:
                tmp_path, size_bytes, sha256 = write_bytes_to_tmp(
                    storage_root,
                    namespace,
                    chunks,
                    max_bytes=max_bytes,
                )
        except FileTooLargeError:
            max_mb = max_bytes // _BYTES_PER_MB
            raise _validation_error("file", "file_too_large", f"文件大小超过上限（最大 {max_mb} MB）") from None

        sniffed_mime = sniff_file_content(tmp_path, ext)

        await _lock_and_reserve_quota(
            tenant_session,
            quota_bytes=quota_bytes,
            required_bytes=size_bytes,
            now=now,
        )

        file_id = uuid4()
        storage_key = build_storage_key(
            namespace,
            category=FileCategory.STAGED_UPLOAD,
            file_id=file_id,
            created_at=now,
        )
        final_path = commit_tmp_file(storage_root, namespace, tmp_path, storage_key, file_id=file_id)
        tmp_path = None

        record = StoredFile(
            id=file_id,
            category=FileCategory.STAGED_UPLOAD.value,
            status=FileStatus.STAGED.value,
            owner_account_id=owner_account_id,
            owner_employee_id=owner_employee_id,
            bound_object_type=None,
            bound_object_id=None,
            original_name=clean_name,
            extension=ext,
            mime_type=sniffed_mime,
            size_bytes=size_bytes,
            sha256=sha256,
            storage_key=storage_key,
            created_at=now,
        )
        tenant_session.add(record)
        await tenant_session.flush()
        return record, final_path
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        raise


# 不注册为 AI 工具：系统生成文件落盘仅供后端业务模块（如导出服务）内部调用。
async def store_generated(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    category: FileCategory,
    owner_account_id: UUID,
    owner_employee_id: UUID | None,
    filename: str,
    mime_type: str,
    data: bytes | Iterable[bytes],
    storage_root: Path,
    bound_object_type: str | None = None,
    bound_object_id: str | None = None,
    purge_after: datetime | None = None,
    now: datetime | None = None,
) -> tuple[StoredFile, Path]:
    """系统生成文件落盘（不受上传扩展名白名单与单文件上限限制，仍受租户存储配额约束并记录 SHA-256）。"""
    effective_now = utc_now() if now is None else now
    clean_name, ext = sanitize_filename(filename)
    if (bound_object_type is None) != (bound_object_id is None):
        raise ValueError("bound_object_type 与 bound_object_id 必须同时提供或同时为空")

    namespace = StorageNamespace.tenant(tenant_id)
    quota_bytes = await _read_tenant_storage_quota_bytes(platform_session, tenant_id)
    chunks: Iterable[bytes] = (data,) if isinstance(data, bytes) else data

    tmp_path: Path | None = None
    final_path: Path | None = None
    try:
        tmp_path, size_bytes, sha256 = write_bytes_to_tmp(storage_root, namespace, chunks, max_bytes=None)
        await _lock_and_reserve_quota(
            tenant_session,
            quota_bytes=quota_bytes,
            required_bytes=size_bytes,
            now=effective_now,
        )

        file_id = uuid4()
        storage_key = build_storage_key(
            namespace,
            category=category,
            file_id=file_id,
            created_at=effective_now,
        )
        final_path = commit_tmp_file(storage_root, namespace, tmp_path, storage_key, file_id=file_id)
        tmp_path = None

        is_bound = bound_object_type is not None and bound_object_id is not None
        record = StoredFile(
            id=file_id,
            category=category.value,
            status=FileStatus.BOUND.value if is_bound else FileStatus.STAGED.value,
            owner_account_id=owner_account_id,
            owner_employee_id=owner_employee_id,
            bound_object_type=bound_object_type,
            bound_object_id=bound_object_id,
            original_name=clean_name,
            extension=ext,
            mime_type=mime_type,
            size_bytes=size_bytes,
            sha256=sha256,
            storage_key=storage_key,
            created_at=effective_now,
            bound_at=effective_now if is_bound else None,
            purge_after=purge_after,
        )
        tenant_session.add(record)
        await tenant_session.flush()
        return record, final_path
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        raise


# 不注册为 AI 工具：文件生命周期绑定由业务写入服务在同事务内调用。
async def bind_files(
    tenant_session: AsyncSession,
    *,
    file_ids: Sequence[UUID],
    owner_account_id: UUID,
    object_type: str,
    object_id: str,
    target_category: FileCategory | None = None,
    tenant_id: UUID | None = None,
    storage_root: Path | None = None,
    now: datetime | None = None,
) -> list[StoredFile]:
    """将调用方本人上传的暂存文件（staged）绑定至指定业务对象（staged -> bound），支持按需变更文件类别。"""
    if not file_ids:
        return []
    effective_now = utc_now() if now is None else now
    clean_obj_type = object_type.strip()
    clean_obj_id = object_id.strip()
    if not clean_obj_type or not clean_obj_id:
        raise ValueError("绑定对象类型与编号不能为空")

    unique_ids = list(dict.fromkeys(file_ids))
    rows = list(
        (
            await tenant_session.execute(
                select(StoredFile)
                .where(StoredFile.id.in_(unique_ids))
                .order_by(StoredFile.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    rows_by_id = {row.id: row for row in rows}
    bound: list[StoredFile] = []
    moved_files: list[tuple[Path, Path]] = []
    try:
        for fid in unique_ids:
            row = rows_by_id.get(fid)
            if row is None or row.owner_account_id != owner_account_id or row.status != FileStatus.STAGED.value:
                raise AppError(ErrorCode.NOT_FOUND, "指定的暂存文件不存在或不可绑定")
            row.status = FileStatus.BOUND.value
            row.bound_object_type = clean_obj_type
            row.bound_object_id = clean_obj_id
            row.bound_at = effective_now
            row.purge_after = None
            if (
                target_category is not None
                and row.category != target_category.value
                and tenant_id is not None
                and storage_root is not None
            ):
                namespace = StorageNamespace.tenant(tenant_id)
                old_path = resolve_storage_path(storage_root, namespace, row.storage_key, file_id=row.id)
                new_key = build_storage_key(
                    namespace,
                    category=target_category,
                    file_id=row.id,
                    created_at=row.created_at,
                )
                new_path = commit_tmp_file(storage_root, namespace, old_path, new_key, file_id=row.id)
                moved_files.append((old_path, new_path))
                row.category = target_category.value
                row.storage_key = new_key
            bound.append(row)
        await tenant_session.flush()
        return bound
    except BaseException:
        for old_path, new_path in reversed(moved_files):
            with contextlib.suppress(OSError):
                if new_path.exists() and not old_path.exists():
                    old_path.parent.mkdir(parents=True, exist_ok=True)
                    new_path.replace(old_path)
        raise


# 不注册为 AI 工具：释放已不再被引用的指定已绑定文件仅供业务保存草稿时内部调用。
async def release_specific_files(
    tenant_session: AsyncSession,
    *,
    file_ids: Sequence[UUID],
    tenant_id: UUID,
    object_type: str,
    object_id: str,
    now: datetime | None = None,
) -> int:
    """将指定编号且绑定到给定业务对象的文件标记为 deleted 并设置计划清理时间。"""
    unique_ids = list(dict.fromkeys(file_ids))
    if not unique_ids:
        return 0
    effective_now = utc_now() if now is None else now
    retention_days = _get_tenant_deleted_attachment_days(tenant_id)
    purge_after = effective_now + timedelta(days=retention_days)

    rows = list(
        (
            await tenant_session.execute(
                select(StoredFile)
                .where(
                    StoredFile.id.in_(unique_ids),
                    StoredFile.bound_object_type == object_type,
                    StoredFile.bound_object_id == object_id,
                    StoredFile.status == FileStatus.BOUND.value,
                )
                .order_by(StoredFile.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        row.status = FileStatus.DELETED.value
        row.bound_object_type = None
        row.bound_object_id = None
        row.deleted_at = effective_now
        row.purge_after = purge_after
    if rows:
        await tenant_session.flush()
    return len(rows)


def sanitize_attachment_filename(filename: str) -> tuple[str, str]:
    """净化上传或保存的业务文件名，返回 (安全文件名, 小写扩展名)。"""
    return sanitize_filename(filename)


# 不注册为 AI 工具：按文件编号批量读取字节大小仅供受控业务服务内部展示元数据。
async def get_file_sizes_by_ids(
    tenant_session: AsyncSession,
    file_ids: Sequence[UUID],
) -> dict[UUID, int]:
    """批量查询指定租户文件的字节数映射。"""
    unique_ids = list(dict.fromkeys(file_ids))
    if not unique_ids:
        return {}
    rows = (
        await tenant_session.execute(select(StoredFile.id, StoredFile.size_bytes).where(StoredFile.id.in_(unique_ids)))
    ).all()
    return {file_id: int(size_bytes) for file_id, size_bytes in rows}


def _verify_bound_file_sync(
    *,
    storage_root: Path,
    namespace: StorageNamespace,
    storage_key: str,
    file_id: UUID,
    expected_sf_sha256: str,
    expected_sha256: str | None,
    check_cancelled: Callable[[], None] | None,
) -> VerifiedBoundFile:
    import os

    resolved_path = resolve_storage_path(storage_root, namespace, storage_key, file_id=file_id)
    hasher = hashlib.sha256()
    total_size = 0
    try:
        with open_file_nofollow(storage_root, namespace, storage_key, file_id=file_id) as handle:
            st = os.fstat(handle.fileno())
            while True:
                if check_cancelled is not None:
                    check_cancelled()
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                total_size += len(chunk)
    except OSError:
        raise AppError(ErrorCode.INTERNAL_ERROR, "绑定存储文件不可读，请联系管理员") from None

    digest = hasher.hexdigest()
    if not hmac.compare_digest(digest, expected_sf_sha256):
        raise AppError(ErrorCode.INTERNAL_ERROR, "绑定存储文件完整性校验失败")
    if expected_sha256 is not None and not hmac.compare_digest(digest, expected_sha256):
        raise AppError(ErrorCode.INTERNAL_ERROR, "绑定存储文件完整性校验失败")

    # 二次核验路径未被符号链接或外部替换（防 TOCTOU）
    try:
        after_st = os.lstat(resolved_path)
    except OSError:
        raise AppError(ErrorCode.INTERNAL_ERROR, "绑定存储文件不可读，请联系管理员") from None
    if resolved_path.is_symlink() or (after_st.st_dev, after_st.st_ino, after_st.st_size) != (
        st.st_dev,
        st.st_ino,
        total_size,
    ):
        raise AppError(ErrorCode.INTERNAL_ERROR, "绑定存储文件在校验期间发生变更")

    return VerifiedBoundFile(
        file_id=file_id,
        path=resolved_path,
        sha256=digest,
        size_bytes=total_size,
        device=st.st_dev,
        inode=st.st_ino,
    )


# 不注册为 AI 工具：流式分块校验已绑定文件的 SHA-256 并返回受控只读路径，供外存/惰性 Parquet 扫描调用。
async def verify_and_resolve_bound_file_path(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    file_id: UUID,
    object_type: str,
    object_id: str,
    storage_root: Path,
    expected_sha256: str | None = None,
    check_cancelled: Callable[[], None] | None = None,
    run_sync: Callable[[Callable[[], Any]], Awaitable[Any]] | None = None,
) -> VerifiedBoundFile:
    """在独立工作线程中按租户命名空间流式分块核验已绑定文件 SHA-256（不阻塞事件循环）并返回非符号链接路径。"""
    sf = await tenant_session.get(StoredFile, file_id)
    if (
        sf is None
        or sf.status != FileStatus.BOUND.value
        or sf.bound_object_type != object_type
        or sf.bound_object_id != object_id
    ):
        raise AppError(ErrorCode.INTERNAL_ERROR, "绑定文件存储状态异常")
    namespace = StorageNamespace.tenant(tenant_id)

    def _work() -> VerifiedBoundFile:
        return _verify_bound_file_sync(
            storage_root=storage_root,
            namespace=namespace,
            storage_key=sf.storage_key,
            file_id=sf.id,
            expected_sf_sha256=sf.sha256,
            expected_sha256=expected_sha256,
            check_cancelled=check_cancelled,
        )

    if run_sync is not None:
        return await run_sync(_work)
    return await asyncio.to_thread(_work)


# 不注册为 AI 工具：读取已绑定对象原始字节仅供持久文件数据集等受控业务服务内部调用。
async def read_bound_file_bytes(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    file_id: UUID,
    object_type: str,
    object_id: str,
    storage_root: Path,
) -> bytes:
    """按租户命名空间读取已绑定至指定业务对象的文件字节，并核验绑定关系与 SHA-256 完整性。"""
    sf = await tenant_session.get(StoredFile, file_id)
    if (
        sf is None
        or sf.status != FileStatus.BOUND.value
        or sf.bound_object_type != object_type
        or sf.bound_object_id != object_id
    ):
        raise AppError(ErrorCode.INTERNAL_ERROR, "绑定文件存储状态异常")
    namespace = StorageNamespace.tenant(tenant_id)
    try:
        with open_file_nofollow(storage_root, namespace, sf.storage_key, file_id=sf.id) as handle:
            raw = handle.read()
    except OSError:
        raise AppError(ErrorCode.INTERNAL_ERROR, "绑定存储文件不可读，请联系管理员") from None
    if hashlib.sha256(raw).hexdigest() != sf.sha256:
        raise AppError(ErrorCode.INTERNAL_ERROR, "绑定存储文件完整性校验失败")
    return raw


# 不注册为 AI 工具：复制已绑定文件并计入租户配额仅供复制公告草稿等业务服务内部调用。
async def duplicate_files(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    file_ids: Sequence[UUID],
    owner_account_id: UUID,
    owner_employee_id: UUID | None,
    object_type: str,
    object_id: str,
    category: FileCategory,
    storage_root: Path,
    now: datetime | None = None,
) -> tuple[dict[UUID, StoredFile], list[Path]]:
    """复制一组租户文件至新业务对象（按真实字节数扣减配额，返回旧编号 -> 新记录映射与新建物理路径列表）。"""
    unique_ids = list(dict.fromkeys(file_ids))
    if not unique_ids:
        return {}, []
    effective_now = utc_now() if now is None else now
    quota_bytes = await _read_tenant_storage_quota_bytes(platform_session, tenant_id)
    namespace = StorageNamespace.tenant(tenant_id)

    sources = list(
        (
            await tenant_session.execute(
                select(StoredFile).where(StoredFile.id.in_(unique_ids)).order_by(StoredFile.id.asc())
            )
        )
        .scalars()
        .all()
    )
    src_by_id = {row.id: row for row in sources}

    created_map: dict[UUID, StoredFile] = {}
    created_paths: list[Path] = []
    try:
        for old_id in unique_ids:
            src = src_by_id.get(old_id)
            if src is None or src.status == FileStatus.PURGED.value:
                raise AppError(ErrorCode.NOT_FOUND, "源公告引用的素材文件已失效，无法复制")
            with open_file_nofollow(storage_root, namespace, src.storage_key, file_id=src.id) as fp:
                tmp_path, size_bytes, sha256 = write_bytes_to_tmp(
                    storage_root,
                    namespace,
                    _iter_file_chunks(fp),
                    max_bytes=None,
                )
            try:
                await _lock_and_reserve_quota(
                    tenant_session,
                    quota_bytes=quota_bytes,
                    required_bytes=size_bytes,
                    now=effective_now,
                )
                new_file_id = uuid4()
                new_key = build_storage_key(
                    namespace,
                    category=category,
                    file_id=new_file_id,
                    created_at=effective_now,
                )
                final_path = commit_tmp_file(storage_root, namespace, tmp_path, new_key, file_id=new_file_id)
                tmp_path = None
                created_paths.append(final_path)
            except BaseException:
                if tmp_path is not None:
                    with contextlib.suppress(OSError):
                        tmp_path.unlink()
                raise

            cloned = StoredFile(
                id=new_file_id,
                category=category.value,
                status=FileStatus.BOUND.value,
                owner_account_id=owner_account_id,
                owner_employee_id=owner_employee_id,
                bound_object_type=object_type,
                bound_object_id=object_id,
                original_name=src.original_name,
                extension=src.extension,
                mime_type=src.mime_type,
                size_bytes=size_bytes,
                sha256=sha256,
                storage_key=new_key,
                created_at=effective_now,
                bound_at=effective_now,
            )
            tenant_session.add(cloned)
            created_map[old_id] = cloned
        await tenant_session.flush()
        return created_map, created_paths
    except BaseException:
        for path in created_paths:
            with contextlib.suppress(OSError):
                path.unlink()
        raise


# 不注册为 AI 工具：业务对象删除时释放关联附件由业务服务内部调用。
async def release_bound_files(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    object_type: str,
    object_id: str,
    now: datetime | None = None,
) -> int:
    """对象删除时将已绑定附件标记为 deleted 并设置计划清理时间（bound -> deleted）。"""
    effective_now = utc_now() if now is None else now
    retention_days = _get_tenant_deleted_attachment_days(tenant_id)
    purge_after = effective_now + timedelta(days=retention_days)

    rows = list(
        (
            await tenant_session.execute(
                select(StoredFile)
                .where(
                    StoredFile.bound_object_type == object_type,
                    StoredFile.bound_object_id == object_id,
                    StoredFile.status == FileStatus.BOUND.value,
                )
                .order_by(StoredFile.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        row.status = FileStatus.DELETED.value
        row.bound_object_type = None
        row.bound_object_id = None
        row.deleted_at = effective_now
        row.purge_after = purge_after
    if rows:
        await tenant_session.flush()
    return len(rows)


# 不注册为 AI 工具：事务内标记文件 purged 并回减用量，返回待提交后物理删除的路径（由调用方在提交后清理）。
async def purge_file_defer_unlink(
    tenant_session: AsyncSession,
    *,
    file_record: StoredFile,
    tenant_id: UUID,
    storage_root: Path,
    now: datetime | None = None,
) -> tuple[bool, Path | None]:
    """在事务内标记单个文件为 purged 并回减存储用量，不提前删除磁盘文件；返回 (是否变更, 提交后待删路径)。"""
    if file_record.status == FileStatus.PURGED.value:
        return False, None
    effective_now = utc_now() if now is None else now
    usage = (
        await tenant_session.execute(
            select(TenantStorageUsage)
            .where(TenantStorageUsage.id == 1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if usage is None:
        raise RuntimeError("租户库缺少 tenant_storage_usage 初始用量行")

    namespace = StorageNamespace.tenant(tenant_id)
    deferred_path: Path | None = None
    try:
        deferred_path = resolve_storage_path(storage_root, namespace, file_record.storage_key, file_id=file_record.id)
    except AppError:
        logger.warning("清理文件时存储路径校验异常，继续标记为已清理", extra={"file_id": str(file_record.id)})

    file_record.status = FileStatus.PURGED.value
    file_record.bound_object_type = None
    file_record.bound_object_id = None
    file_record.purged_at = effective_now
    usage.used_bytes = max(0, int(usage.used_bytes) - int(file_record.size_bytes))
    usage.file_count = max(0, int(usage.file_count) - 1)
    usage.updated_at = effective_now
    await tenant_session.flush()
    return True, deferred_path


# 不注册为 AI 工具：物理清理文件并回减用量仅供留存清理服务调用。
async def purge_file(
    tenant_session: AsyncSession,
    *,
    file_record: StoredFile,
    tenant_id: UUID,
    storage_root: Path,
    now: datetime | None = None,
) -> bool:
    """物理删除单个文件、标记状态为 purged 并在同事务内回减存储用量（幂等）。"""
    changed, full_path = await purge_file_defer_unlink(
        tenant_session,
        file_record=file_record,
        tenant_id=tenant_id,
        storage_root=storage_root,
        now=now,
    )
    if not changed:
        return False
    if full_path is not None:
        with contextlib.suppress(FileNotFoundError):
            full_path.unlink()
    return True


# 不注册为 AI 工具：用量校准任务仅供留存清理与恢复对账服务调用。
async def recalculate_usage(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    now: datetime | None = None,
) -> StorageCalibrationResult:
    """按 stored_files 中所有非 purged 行重算租户存储用量并纠正漂移（偏差写结构化日志）。"""
    effective_now = utc_now() if now is None else now
    usage = (
        await tenant_session.execute(
            select(TenantStorageUsage)
            .where(TenantStorageUsage.id == 1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if usage is None:
        raise RuntimeError("租户库缺少 tenant_storage_usage 初始用量行")

    agg = (
        await tenant_session.execute(
            select(
                func.coalesce(func.sum(StoredFile.size_bytes), 0),
                func.count(StoredFile.id),
            ).where(StoredFile.status != FileStatus.PURGED.value)
        )
    ).one()
    reserved_multipart_bytes = int(
        (
            await tenant_session.execute(
                select(func.coalesce(func.sum(MultipartUploadSession.total_size_bytes), 0)).where(
                    MultipartUploadSession.status == MultipartUploadStatus.INITIATED.value
                )
            )
        ).scalar_one()
    )
    actual_bytes = int(agg[0]) + reserved_multipart_bytes
    actual_count = int(agg[1])

    prev_bytes = int(usage.used_bytes)
    prev_count = int(usage.file_count)
    if prev_bytes != actual_bytes or prev_count != actual_count:
        logger.warning(
            "检测到租户存储用量漂移，已按实际文件记录校准",
            extra={
                "tenant_id": str(tenant_id),
                "previous_used_bytes": prev_bytes,
                "actual_used_bytes": actual_bytes,
                "previous_file_count": prev_count,
                "actual_file_count": actual_count,
            },
        )

    usage.used_bytes = actual_bytes
    usage.file_count = actual_count
    usage.updated_at = effective_now
    usage.calibrated_at = effective_now
    await tenant_session.flush()
    return StorageCalibrationResult(
        previous_used_bytes=prev_bytes,
        previous_file_count=prev_count,
        actual_used_bytes=actual_bytes,
        actual_file_count=actual_count,
        calibrated_at=effective_now,
    )


# 不注册为 AI 工具：孤立文件扫描仅供留存清理与运维对账服务调用。
async def find_orphan_disk_files(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    storage_root: Path,
    min_age_seconds: float = 86_400.0,
    now: datetime | None = None,
) -> list[Path]:
    """查询租户命名空间磁盘上无有效数据库记录且超过 min_age_seconds 的孤立文件。"""
    effective_now = utc_now() if now is None else now
    known_keys = set(
        (
            await tenant_session.execute(
                select(StoredFile.storage_key).where(StoredFile.status != FileStatus.PURGED.value)
            )
        )
        .scalars()
        .all()
    )
    return find_orphan_paths(
        storage_root,
        StorageNamespace.tenant(tenant_id),
        known_keys,
        min_age_seconds=min_age_seconds,
        now_ts=effective_now.timestamp(),
    )


@dataclass(frozen=True, slots=True)
class TenantFilesRestoreReport:
    """单租户恢复第 10 步（reconcile_files）文件卷对账结果摘要。"""

    pending_cleanup_count: int
    pending_cleanup_relpaths: tuple[str, ...]
    purged_missing_disk_count: int
    purged_file_ids: tuple[str, ...]
    previous_used_bytes: int
    actual_used_bytes: int
    actual_file_count: int
    quarantined_anomaly_count: int = 0
    quarantined_anomalies: tuple[dict[str, str], ...] = ()


# 不注册为 AI 工具：单租户恢复文件卷对账仅供运维恢复 CLI 服务调用。
async def reconcile_tenant_files_after_restore(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    storage_root: Path,
    restore_run_id: UUID,
    now: datetime | None = None,
) -> TenantFilesRestoreReport:
    """单租户恢复文件卷三方对账：磁盘多出文件移入待清理目录，库有磁盘无置 purged，隔离非法路径异常并重算用量。"""
    import shutil

    effective_now = utc_now() if now is None else now
    root_resolved = storage_root.resolve()
    pending_root = root_resolved / "pending_cleanup" / "tenants" / str(tenant_id) / str(restore_run_id)

    # 1. 复用文件模块孤立文件识别（min_age_seconds=-60.0 确保刚产生的新增磁盘文件亦被识别）
    orphan_paths = await find_orphan_disk_files(
        tenant_session,
        tenant_id=tenant_id,
        storage_root=root_resolved,
        min_age_seconds=-60.0,
        now=effective_now,
    )
    moved_relpaths: list[str] = []
    for orphan in orphan_paths:
        if not orphan.exists() and not orphan.is_symlink():
            continue
        rel = orphan.relative_to(root_resolved)
        dest = pending_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(orphan), str(dest))
        moved_relpaths.append(rel.as_posix())

    # 2. 数据库中非 purged 记录逐条解析物理路径：
    #    - 磁盘实体确实不存在 -> 记为缺失物理文件置 purged；
    #    - 命名空间不符、非法存储键或命中符号链接/越界 -> 单独记入安全隔离异常清单并置 purged 解绑，避免阻断恢复续跑。
    active_rows = list(
        (
            await tenant_session.execute(
                select(StoredFile)
                .where(StoredFile.status != FileStatus.PURGED.value)
                .order_by(StoredFile.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    purged_ids: list[str] = []
    quarantined_anomalies: list[dict[str, str]] = []
    tenant_ns = StorageNamespace.tenant(tenant_id)
    for row in active_rows:
        anomaly_reason: str | None = None
        disk_path: Path | None = None
        try:
            disk_path = resolve_storage_path(root_resolved, tenant_ns, row.storage_key, file_id=row.id)
        except AppError as exc:
            raw_reason = exc.detail.get("reason") if isinstance(exc.detail, dict) else None
            anomaly_reason = str(raw_reason) if isinstance(raw_reason, str) and raw_reason else "storage_path_rejected"
        except ValueError:
            anomaly_reason = "invalid_storage_key"

        if anomaly_reason is not None:
            logger.warning(
                "恢复对账隔离异常文件存储记录",
                extra={
                    "tenant_id": str(tenant_id),
                    "restore_run_id": str(restore_run_id),
                    "file_id": str(row.id),
                    "reason": anomaly_reason,
                },
            )
            row.status = FileStatus.PURGED.value
            row.bound_object_type = None
            row.bound_object_id = None
            if row.deleted_at is None:
                row.deleted_at = effective_now
            row.purged_at = effective_now
            quarantined_anomalies.append(
                {
                    "file_id": str(row.id),
                    "reason": anomaly_reason,
                }
            )
            continue

        if disk_path is None or not disk_path.is_file():
            row.status = FileStatus.PURGED.value
            row.bound_object_type = None
            row.bound_object_id = None
            if row.deleted_at is None:
                row.deleted_at = effective_now
            row.purged_at = effective_now
            purged_ids.append(str(row.id))

    await tenant_session.flush()

    # 3. 复用文件模块用量校准重算存储用量
    calibration = await recalculate_usage(tenant_session, tenant_id=tenant_id, now=effective_now)
    return TenantFilesRestoreReport(
        pending_cleanup_count=len(moved_relpaths),
        pending_cleanup_relpaths=tuple(moved_relpaths),
        purged_missing_disk_count=len(purged_ids),
        purged_file_ids=tuple(purged_ids),
        previous_used_bytes=calibration.previous_used_bytes,
        actual_used_bytes=calibration.actual_used_bytes,
        actual_file_count=calibration.actual_file_count,
        quarantined_anomaly_count=len(quarantined_anomalies),
        quarantined_anomalies=tuple(quarantined_anomalies),
    )


# 不注册为 AI 工具：查询到期/超期文件列表仅供留存清理服务调用。
async def list_files_for_retention(
    tenant_session: AsyncSession,
    *,
    now: datetime,
    staged_cutoff: datetime,
) -> tuple[list[StoredFile], list[StoredFile], list[StoredFile]]:
    """一次性查出待物理清理的三类文件：(到期导出文件, 超期暂存文件, 到期已删附件)。"""
    expired_exports = list(
        (
            await tenant_session.execute(
                select(StoredFile)
                .where(
                    StoredFile.category == FileCategory.EXPORT.value,
                    StoredFile.status != FileStatus.PURGED.value,
                    StoredFile.purge_after.is_not(None),
                    StoredFile.purge_after <= now,
                )
                .order_by(StoredFile.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    expired_staged = list(
        (
            await tenant_session.execute(
                select(StoredFile)
                .where(
                    StoredFile.status == FileStatus.STAGED.value,
                    StoredFile.created_at <= staged_cutoff,
                )
                .order_by(StoredFile.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    expired_deleted = list(
        (
            await tenant_session.execute(
                select(StoredFile)
                .where(
                    StoredFile.status == FileStatus.DELETED.value,
                    StoredFile.purge_after.is_not(None),
                    StoredFile.purge_after <= now,
                )
                .order_by(StoredFile.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    return expired_exports, expired_staged, expired_deleted


# 不注册为 AI 工具：按文件编号获取租户文件记录仅供后端业务模块（如导出下载）内部调用。
async def get_stored_file_by_id(tenant_session: AsyncSession, file_id: UUID) -> StoredFile | None:
    return (await tenant_session.execute(select(StoredFile).where(StoredFile.id == file_id))).scalar_one_or_none()


# 不注册为 AI 工具：按文件编号集合批量查询租户文件记录仅供公告白名单引用校验内部调用。
async def get_stored_files_by_ids(
    tenant_session: AsyncSession,
    file_ids: Sequence[UUID],
    *,
    for_update: bool = False,
) -> dict[UUID, StoredFile]:
    unique_ids = sorted(set(file_ids))
    if not unique_ids:
        return {}
    stmt = select(StoredFile).where(StoredFile.id.in_(unique_ids)).order_by(StoredFile.id.asc())
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    rows = (await tenant_session.execute(stmt)).scalars().all()
    return {row.id: row for row in rows}


# 不注册为 AI 工具：查询绑定到指定业务对象的全部活跃租户文件编号（用于草稿文件引用差集释放）。
async def list_bound_file_ids(
    tenant_session: AsyncSession,
    *,
    object_type: str,
    object_id: str,
) -> set[UUID]:
    rows = (
        (
            await tenant_session.execute(
                select(StoredFile.id).where(
                    StoredFile.bound_object_type == object_type,
                    StoredFile.bound_object_id == object_id,
                    StoredFile.status == FileStatus.BOUND.value,
                )
            )
        )
        .scalars()
        .all()
    )
    return set(rows)


# ---------------------------------------------------------------------------
# 平台命名空间文件服务（与租户命名空间共用同一校验、落盘与交付管线，不扣租户配额）
# ---------------------------------------------------------------------------


# 不注册为 AI 工具：平台公告素材暂存上传仅供平台上传接口调用。
async def stage_platform_upload(
    platform_session: AsyncSession,
    *,
    owner_account_id: UUID,
    purpose: UploadPurpose,
    filename: str,
    declared_content_type: str | None,
    chunks: Iterable[bytes] | AsyncIterable[bytes],
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> tuple[PlatformStoredFile, Path]:
    """平台命名空间暂存上传：复用同一文件名净化、扩展名白名单与内容嗅探管线，不扣租户配额。"""
    _ = declared_content_type
    now = read_clock(clock)
    clean_name, ext = sanitize_filename(filename)

    allowed_exts = _get_platform_upload_extensions()
    if purpose == "inline_image":
        allowed_exts = allowed_exts & INLINE_IMAGE_EXTENSIONS
    if ext not in allowed_exts:
        raise _validation_error("file", "file_type_not_allowed", f"不允许上传 .{ext} 类型的文件")

    max_bytes = _get_platform_upload_max_bytes(purpose=purpose)
    namespace = StorageNamespace.platform()

    tmp_path: Path | None = None
    final_path: Path | None = None
    try:
        try:
            if isinstance(chunks, AsyncIterable):
                tmp_path, size_bytes, sha256 = await write_async_chunks_to_tmp(
                    storage_root,
                    namespace,
                    chunks,
                    max_bytes=max_bytes,
                )
            else:
                tmp_path, size_bytes, sha256 = write_bytes_to_tmp(
                    storage_root,
                    namespace,
                    chunks,
                    max_bytes=max_bytes,
                )
        except FileTooLargeError:
            max_mb = max_bytes // _BYTES_PER_MB
            raise _validation_error("file", "file_too_large", f"文件大小超过上限（最大 {max_mb} MB）") from None

        sniffed_mime = sniff_file_content(tmp_path, ext)

        file_id = uuid4()
        storage_key = build_storage_key(
            namespace,
            category=FileCategory.STAGED_UPLOAD,
            file_id=file_id,
            created_at=now,
        )
        final_path = commit_tmp_file(storage_root, namespace, tmp_path, storage_key, file_id=file_id)
        tmp_path = None

        record = PlatformStoredFile(
            id=file_id,
            category=FileCategory.STAGED_UPLOAD.value,
            status=FileStatus.STAGED.value,
            owner_account_id=owner_account_id,
            bound_object_type=None,
            bound_object_id=None,
            original_name=clean_name,
            extension=ext,
            mime_type=sniffed_mime,
            size_bytes=size_bytes,
            sha256=sha256,
            storage_key=storage_key,
            created_at=now,
        )
        platform_session.add(record)
        await platform_session.flush()
        return record, final_path
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        raise


# 不注册为 AI 工具：平台文件绑定仅供平台公告服务在同事务内调用。
async def bind_platform_files(
    platform_session: AsyncSession,
    *,
    file_ids: Sequence[UUID],
    owner_account_id: UUID,
    object_type: str,
    object_id: str,
    target_category: FileCategory | None = None,
    storage_root: Path | None = None,
    now: datetime | None = None,
) -> list[PlatformStoredFile]:
    """将平台管理员本人上传的暂存文件绑定至指定平台业务对象。"""
    if not file_ids:
        return []
    effective_now = utc_now() if now is None else now
    clean_obj_type = object_type.strip()
    clean_obj_id = object_id.strip()
    if not clean_obj_type or not clean_obj_id:
        raise ValueError("绑定对象类型与编号不能为空")

    unique_ids = list(dict.fromkeys(file_ids))
    rows = list(
        (
            await platform_session.execute(
                select(PlatformStoredFile)
                .where(PlatformStoredFile.id.in_(unique_ids))
                .order_by(PlatformStoredFile.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    rows_by_id = {row.id: row for row in rows}
    bound: list[PlatformStoredFile] = []
    moved_files: list[tuple[Path, Path]] = []
    namespace = StorageNamespace.platform()
    try:
        for fid in unique_ids:
            row = rows_by_id.get(fid)
            if row is None or row.owner_account_id != owner_account_id or row.status != FileStatus.STAGED.value:
                raise AppError(ErrorCode.NOT_FOUND, "指定的暂存文件不存在或不可绑定")
            row.status = FileStatus.BOUND.value
            row.bound_object_type = clean_obj_type
            row.bound_object_id = clean_obj_id
            row.bound_at = effective_now
            row.purge_after = None
            if target_category is not None and row.category != target_category.value and storage_root is not None:
                old_path = resolve_storage_path(storage_root, namespace, row.storage_key, file_id=row.id)
                new_key = build_storage_key(
                    namespace,
                    category=target_category,
                    file_id=row.id,
                    created_at=row.created_at,
                )
                new_path = commit_tmp_file(storage_root, namespace, old_path, new_key, file_id=row.id)
                moved_files.append((old_path, new_path))
                row.category = target_category.value
                row.storage_key = new_key
            bound.append(row)
        await platform_session.flush()
        return bound
    except BaseException:
        for old_path, new_path in reversed(moved_files):
            with contextlib.suppress(OSError):
                if new_path.exists() and not old_path.exists():
                    old_path.parent.mkdir(parents=True, exist_ok=True)
                    new_path.replace(old_path)
        raise


# 不注册为 AI 工具：释放平台业务对象已绑定附件仅供平台业务服务调用。
async def release_platform_bound_files(
    platform_session: AsyncSession,
    *,
    object_type: str,
    object_id: str,
    now: datetime | None = None,
) -> int:
    effective_now = utc_now() if now is None else now
    retention_days = _get_platform_deleted_attachment_days()
    purge_after = effective_now + timedelta(days=retention_days)
    rows = list(
        (
            await platform_session.execute(
                select(PlatformStoredFile)
                .where(
                    PlatformStoredFile.bound_object_type == object_type,
                    PlatformStoredFile.bound_object_id == object_id,
                    PlatformStoredFile.status == FileStatus.BOUND.value,
                )
                .order_by(PlatformStoredFile.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        row.status = FileStatus.DELETED.value
        row.bound_object_type = None
        row.bound_object_id = None
        row.deleted_at = effective_now
        row.purge_after = purge_after
    if rows:
        await platform_session.flush()
    return len(rows)


# 不注册为 AI 工具：释放平台业务对象中不再被引用的指定附件。
async def release_specific_platform_files(
    platform_session: AsyncSession,
    *,
    file_ids: Sequence[UUID],
    object_type: str,
    object_id: str,
    now: datetime | None = None,
) -> int:
    unique_ids = list(dict.fromkeys(file_ids))
    if not unique_ids:
        return 0
    effective_now = utc_now() if now is None else now
    retention_days = _get_platform_deleted_attachment_days()
    purge_after = effective_now + timedelta(days=retention_days)
    rows = list(
        (
            await platform_session.execute(
                select(PlatformStoredFile)
                .where(
                    PlatformStoredFile.id.in_(unique_ids),
                    PlatformStoredFile.bound_object_type == object_type,
                    PlatformStoredFile.bound_object_id == object_id,
                    PlatformStoredFile.status == FileStatus.BOUND.value,
                )
                .order_by(PlatformStoredFile.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        row.status = FileStatus.DELETED.value
        row.bound_object_type = None
        row.bound_object_id = None
        row.deleted_at = effective_now
        row.purge_after = purge_after
    if rows:
        await platform_session.flush()
    return len(rows)


# 不注册为 AI 工具：复制平台命名空间已绑定文件仅供复制平台公告草稿调用。
async def duplicate_platform_files(
    platform_session: AsyncSession,
    *,
    file_ids: Sequence[UUID],
    owner_account_id: UUID,
    object_type: str,
    object_id: str,
    category: FileCategory,
    storage_root: Path,
    now: datetime | None = None,
) -> tuple[dict[UUID, PlatformStoredFile], list[Path]]:
    unique_ids = list(dict.fromkeys(file_ids))
    if not unique_ids:
        return {}, []
    effective_now = utc_now() if now is None else now
    namespace = StorageNamespace.platform()

    sources = list(
        (
            await platform_session.execute(
                select(PlatformStoredFile)
                .where(PlatformStoredFile.id.in_(unique_ids))
                .order_by(PlatformStoredFile.id.asc())
            )
        )
        .scalars()
        .all()
    )
    src_by_id = {row.id: row for row in sources}

    created_map: dict[UUID, PlatformStoredFile] = {}
    created_paths: list[Path] = []
    try:
        for old_id in unique_ids:
            src = src_by_id.get(old_id)
            if src is None or src.status == FileStatus.PURGED.value:
                raise AppError(ErrorCode.NOT_FOUND, "源平台公告引用的素材文件已失效，无法复制")
            with open_file_nofollow(storage_root, namespace, src.storage_key, file_id=src.id) as fp:
                tmp_path, size_bytes, sha256 = write_bytes_to_tmp(
                    storage_root,
                    namespace,
                    _iter_file_chunks(fp),
                    max_bytes=None,
                )
            try:
                new_file_id = uuid4()
                new_key = build_storage_key(
                    namespace,
                    category=category,
                    file_id=new_file_id,
                    created_at=effective_now,
                )
                final_path = commit_tmp_file(storage_root, namespace, tmp_path, new_key, file_id=new_file_id)
                tmp_path = None
                created_paths.append(final_path)
            except BaseException:
                if tmp_path is not None:
                    with contextlib.suppress(OSError):
                        tmp_path.unlink()
                raise

            cloned = PlatformStoredFile(
                id=new_file_id,
                category=category.value,
                status=FileStatus.BOUND.value,
                owner_account_id=owner_account_id,
                bound_object_type=object_type,
                bound_object_id=object_id,
                original_name=src.original_name,
                extension=src.extension,
                mime_type=src.mime_type,
                size_bytes=size_bytes,
                sha256=sha256,
                storage_key=new_key,
                created_at=effective_now,
                bound_at=effective_now,
            )
            platform_session.add(cloned)
            created_map[old_id] = cloned
        await platform_session.flush()
        return created_map, created_paths
    except BaseException:
        for path in created_paths:
            with contextlib.suppress(OSError):
                path.unlink()
        raise


# 不注册为 AI 工具：按文件编号获取平台文件记录。
async def get_platform_stored_file_by_id(
    platform_session: AsyncSession,
    file_id: UUID,
) -> PlatformStoredFile | None:
    return (
        await platform_session.execute(select(PlatformStoredFile).where(PlatformStoredFile.id == file_id))
    ).scalar_one_or_none()


# 不注册为 AI 工具：按文件编号集合批量查询平台文件记录。
async def get_platform_stored_files_by_ids(
    platform_session: AsyncSession,
    file_ids: Sequence[UUID],
) -> dict[UUID, PlatformStoredFile]:
    unique_ids = list(dict.fromkeys(file_ids))
    if not unique_ids:
        return {}
    rows = (
        (await platform_session.execute(select(PlatformStoredFile).where(PlatformStoredFile.id.in_(unique_ids))))
        .scalars()
        .all()
    )
    return {row.id: row for row in rows}


# 不注册为 AI 工具：查询绑定到指定平台业务对象的全部活跃文件编号。
async def list_platform_bound_file_ids(
    platform_session: AsyncSession,
    *,
    object_type: str,
    object_id: str,
) -> set[UUID]:
    rows = (
        (
            await platform_session.execute(
                select(PlatformStoredFile.id).where(
                    PlatformStoredFile.bound_object_type == object_type,
                    PlatformStoredFile.bound_object_id == object_id,
                    PlatformStoredFile.status == FileStatus.BOUND.value,
                )
            )
        )
        .scalars()
        .all()
    )
    return set(rows)


# 不注册为 AI 工具：查询平台命名空间待清理的超期暂存文件与到期已删附件。
async def list_platform_files_for_retention(
    platform_session: AsyncSession,
    *,
    now: datetime,
    staged_cutoff: datetime,
) -> tuple[list[PlatformStoredFile], list[PlatformStoredFile]]:
    expired_staged = list(
        (
            await platform_session.execute(
                select(PlatformStoredFile)
                .where(
                    PlatformStoredFile.status == FileStatus.STAGED.value,
                    PlatformStoredFile.created_at <= staged_cutoff,
                )
                .order_by(PlatformStoredFile.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    expired_deleted = list(
        (
            await platform_session.execute(
                select(PlatformStoredFile)
                .where(
                    PlatformStoredFile.status == FileStatus.DELETED.value,
                    PlatformStoredFile.purge_after.is_not(None),
                    PlatformStoredFile.purge_after <= now,
                )
                .order_by(PlatformStoredFile.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    return expired_staged, expired_deleted


# 不注册为 AI 工具：物理清理单个平台文件。
async def purge_platform_file(
    platform_session: AsyncSession,
    *,
    file_record: PlatformStoredFile,
    storage_root: Path,
    now: datetime | None = None,
) -> bool:
    if file_record.status == FileStatus.PURGED.value:
        return False
    effective_now = utc_now() if now is None else now
    namespace = StorageNamespace.platform()
    try:
        full_path = resolve_storage_path(storage_root, namespace, file_record.storage_key, file_id=file_record.id)
        with contextlib.suppress(FileNotFoundError):
            full_path.unlink()
    except AppError:
        logger.warning("清理平台文件时存储路径校验异常，继续标记为已清理", extra={"file_id": str(file_record.id)})
    file_record.status = FileStatus.PURGED.value
    file_record.bound_object_type = None
    file_record.bound_object_id = None
    file_record.purged_at = effective_now
    await platform_session.flush()
    return True


# 不注册为 AI 工具：扫描平台命名空间 24h 孤立磁盘文件。
async def find_platform_orphan_disk_files(
    platform_session: AsyncSession,
    *,
    storage_root: Path,
    min_age_seconds: float = 86_400.0,
    now: datetime | None = None,
) -> list[Path]:
    effective_now = utc_now() if now is None else now
    known_keys = set(
        (
            await platform_session.execute(
                select(PlatformStoredFile.storage_key).where(PlatformStoredFile.status != FileStatus.PURGED.value)
            )
        )
        .scalars()
        .all()
    )
    return find_orphan_paths(
        storage_root,
        StorageNamespace.platform(),
        known_keys,
        min_age_seconds=min_age_seconds,
        now_ts=effective_now.timestamp(),
    )


# 不注册为 AI 工具：物理清理已确认删库的租户存储目录，仅供租户销毁与后台删库任务调用。
def purge_deleted_tenant_storage_dirs(
    storage_root: Path,
    *,
    tenant_id: UUID,
) -> tuple[bool, bool]:
    """安全移除已确认物理删库的租户目录 tenants/<tenant_id> 与 pending_cleanup/tenants/<tenant_id>。"""
    return purge_tenant_storage_dirs(storage_root, tenant_id=tenant_id)


# 不注册为 AI 工具：平台每日留存任务兜底扫描并清理无租户行且无在途删库任务的 24h 孤儿租户目录。
async def sweep_orphan_tenant_storage_dirs(
    platform_session: AsyncSession,
    *,
    storage_root: Path,
    min_age_seconds: float = 86_400.0,
    now: datetime | None = None,
) -> int:
    """扫描超过 min_age_seconds、平台库无租户行且无在途删库任务的孤儿租户目录并安全移除。"""
    effective_now = utc_now() if now is None else now
    candidates = await asyncio.to_thread(
        scan_stale_tenant_storage_candidates,
        storage_root,
        min_age_seconds=min_age_seconds,
        now_ts=effective_now.timestamp(),
    )
    if not candidates:
        return 0

    candidate_ids = {tid for tid, _ in candidates}
    existing_ids = set(
        (await platform_session.execute(select(Tenant.id).where(Tenant.id.in_(candidate_ids)))).scalars().all()
    )
    inflight_drop_ids = await find_inflight_tenant_drop_ids(
        platform_session,
        candidate_tenant_ids=candidate_ids - existing_ids,
    )
    if platform_session.in_transaction():
        await platform_session.rollback()

    protected_ids = existing_ids | inflight_drop_ids
    deleted_dirs = 0
    for cand_tid, rel_parts in candidates:
        if cand_tid in protected_ids:
            continue
        try:
            if await asyncio.to_thread(remove_tenant_storage_tree, storage_root, rel_parts, tenant_id=cand_tid):
                deleted_dirs += 1
        except AppError, OSError:
            logger.warning(
                "清理孤儿租户存储目录失败，已跳过并在后续留存周期复查",
                extra={"tenant_id": str(cand_tid), "rel_path": "/".join(rel_parts)},
            )
    return deleted_dirs


def _iter_file_chunks(fp: BinaryIO) -> Iterator[bytes]:
    try:
        while True:
            chunk = fp.read(STREAM_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk
    finally:
        fp.close()


_MAX_CONCURRENT_FILE_HASH_CHECKS: Final[int] = 8
_LOOP_FILE_HASH_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


def _get_file_hash_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _LOOP_FILE_HASH_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_MAX_CONCURRENT_FILE_HASH_CHECKS)
        _LOOP_FILE_HASH_SEMAPHORES[loop] = sem
    return sem


def _verify_file_sha256_sync(fp: BinaryIO, expected_sha256: str) -> bool:
    hasher = hashlib.sha256()
    while True:
        chunk = fp.read(STREAM_CHUNK_SIZE)
        if not chunk:
            break
        hasher.update(chunk)
    matched = hmac.compare_digest(hasher.hexdigest(), expected_sha256)
    if matched:
        fp.seek(0)
    return matched


async def _deliver_in_namespace(
    stored_file: StoredFile | PlatformStoredFile,
    *,
    namespace: StorageNamespace,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
    download_name: str | None = None,
    ascii_fallback_name: str = "download",
    verify_integrity: bool = True,
) -> Response:
    if stored_file.status == FileStatus.PURGED.value:
        logger.error("尝试下载已物理清理的文件", extra={"file_id": str(stored_file.id)})
        raise AppError(ErrorCode.INTERNAL_ERROR, "文件已清理或不可用")

    fp = open_file_nofollow(storage_root, namespace, stored_file.storage_key, file_id=stored_file.id)
    try:
        if verify_integrity:
            async with _get_file_hash_semaphore():
                matched = await asyncio.to_thread(_verify_file_sha256_sync, fp, stored_file.sha256)
            if not matched:
                logger.error(
                    "文件 SHA-256 完整性校验不匹配",
                    extra={"file_id": str(stored_file.id), "namespace": namespace.prefix},
                )
                raise AppError(ErrorCode.INTERNAL_ERROR, "文件完整性校验失败，请重新生成或上传")

        effective_name = download_name or stored_file.original_name
        headers: dict[str, str] = {
            "Content-Disposition": build_content_disposition(
                effective_name,
                ascii_fallback_name=ascii_fallback_name,
            ),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        }

        if delivery_mode is FileDeliveryMode.X_ACCEL:
            fp.close()
            headers["X-Accel-Redirect"] = build_x_accel_redirect_path(stored_file.storage_key)
            return Response(
                content=b"",
                status_code=200,
                media_type=stored_file.mime_type,
                headers=headers,
            )

        stream_fp = fp
        return StreamingResponse(
            _iter_file_chunks(stream_fp),
            media_type=stored_file.mime_type,
            headers=headers,
        )
    except BaseException:
        with contextlib.suppress(OSError):
            fp.close()
        raise


# 不注册为 AI 工具：统一下载出口仅供已通过业务鉴权的路由服务调用。
async def deliver(
    stored_file: StoredFile,
    *,
    tenant_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
    download_name: str | None = None,
    ascii_fallback_name: str = "download",
    verify_integrity: bool = True,
) -> Response:
    """租户命名空间统一下载出口：核对状态、符号链接与 SHA-256，按 FILE_DELIVERY_MODE 输出 X-Accel-Redirect 或直出流。"""
    return await _deliver_in_namespace(
        stored_file,
        namespace=StorageNamespace.tenant(tenant_id),
        storage_root=storage_root,
        delivery_mode=delivery_mode,
        download_name=download_name,
        ascii_fallback_name=ascii_fallback_name,
        verify_integrity=verify_integrity,
    )


# 不注册为 AI 工具：平台命名空间统一下载出口仅供已通过业务鉴权的平台/收件人下载路由调用。
async def deliver_platform(
    stored_file: PlatformStoredFile,
    *,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
    download_name: str | None = None,
    ascii_fallback_name: str = "download",
    verify_integrity: bool = True,
) -> Response:
    """平台命名空间统一下载出口：与租户下载共用同一完整性校验与交付实现。"""
    return await _deliver_in_namespace(
        stored_file,
        namespace=StorageNamespace.platform(),
        storage_root=storage_root,
        delivery_mode=delivery_mode,
        download_name=download_name,
        ascii_fallback_name=ascii_fallback_name,
        verify_integrity=verify_integrity,
    )


# 不注册为 AI 工具：租户存储用量管理接口仅供文件管理页面使用。
async def get_tenant_storage_usage(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
) -> TenantStorageUsageResponse:
    """查询本租户存储空间用量、套餐配额与按类别分布。"""
    quota_bytes = await _read_tenant_storage_quota_bytes(platform_session, ctx.tenant_id)
    usage = (
        await tenant_session.execute(select(TenantStorageUsage).where(TenantStorageUsage.id == 1))
    ).scalar_one_or_none()
    used_bytes = int(usage.used_bytes) if usage is not None else 0
    file_count = int(usage.file_count) if usage is not None else 0
    calibrated_at = usage.calibrated_at if usage is not None else None

    cat_rows = (
        await tenant_session.execute(
            select(
                StoredFile.category,
                func.coalesce(func.sum(StoredFile.size_bytes), 0),
                func.count(StoredFile.id),
            )
            .where(StoredFile.status != FileStatus.PURGED.value)
            .group_by(StoredFile.category)
        )
    ).all()
    by_cat_map = {str(r[0]): (int(r[1]), int(r[2])) for r in cat_rows}
    by_category = [
        StorageCategoryUsageItem(
            category=cat,
            bytes=by_cat_map.get(cat.value, (0, 0))[0],
            count=by_cat_map.get(cat.value, (0, 0))[1],
        )
        for cat in FileCategory
        if cat.value in by_cat_map
    ]
    return TenantStorageUsageResponse(
        used_bytes=used_bytes,
        quota_bytes=quota_bytes,
        file_count=file_count,
        by_category=by_category,
        calibrated_at=calibrated_at,
    )


# 不注册为 AI 工具：租户文件清单只读元数据查询仅供文件管理页面使用。
async def list_tenant_files(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    query: ListTenantFilesQuery,
) -> TenantFileListResponse:
    """分页查询本租户受控数据范围内的文件元数据清单（不含下载入口、不返回存储键与 SHA-256）。"""
    if query.created_from is not None and query.created_to is not None and query.created_from > query.created_to:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "创建起始时间不能晚于截止时间",
            detail={
                "fields": [
                    {
                        "loc": ["query", "created_from"],
                        "code": "invalid_time_range",
                        "message": "创建起始时间不能晚于截止时间",
                    }
                ]
            },
        )

    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    effective_page_size = clamp_page_size(query.page_size)

    member_scope_clause = scope_filter(
        aligned_ctx,
        FILE_ITEM_READ,
        domain_column=Employee.primary_department_id,
        owner_column=StoredFile.owner_employee_id,
    )
    root_dept_id = (
        await tenant_session.execute(select(Department.id).where(Department.parent_id.is_(None)))
    ).scalar_one_or_none()
    if root_dept_id is not None and root_dept_id in allowed_domains(aligned_ctx, FILE_ITEM_READ):
        visibility_clause = or_(
            member_scope_clause,
            StoredFile.owner_employee_id.is_(None),
            Employee.employee_type == EmployeeType.SYSTEM.value,
        )
    else:
        visibility_clause = member_scope_clause

    conditions = [visibility_clause]
    if query.category is not None:
        conditions.append(StoredFile.category == query.category.value)
    if query.status is not None:
        conditions.append(StoredFile.status == query.status.value)
    if query.owner_employee_id is not None:
        conditions.append(StoredFile.owner_employee_id == query.owner_employee_id)
    if query.keyword and query.keyword.strip():
        escaped = query.keyword.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append(StoredFile.original_name.ilike(f"%{escaped}%", escape="\\"))
    if query.created_from is not None:
        conditions.append(StoredFile.created_at >= query.created_from)
    if query.created_to is not None:
        conditions.append(StoredFile.created_at <= query.created_to)

    total = int(
        (
            await tenant_session.execute(
                select(func.count(StoredFile.id))
                .select_from(StoredFile)
                .outerjoin(Employee, Employee.id == StoredFile.owner_employee_id)
                .where(*conditions)
            )
        ).scalar_one()
    )

    if query.sort is FileListSort.CREATED_AT_ASC:
        order_clauses = (StoredFile.created_at.asc(), StoredFile.id.asc())
    elif query.sort is FileListSort.SIZE_DESC:
        order_clauses = (StoredFile.size_bytes.desc(), StoredFile.id.desc())
    elif query.sort is FileListSort.SIZE_ASC:
        order_clauses = (StoredFile.size_bytes.asc(), StoredFile.id.asc())
    else:
        order_clauses = (StoredFile.created_at.desc(), StoredFile.id.desc())

    offset = (query.page - 1) * effective_page_size
    rows = list(
        (
            await tenant_session.execute(
                select(StoredFile)
                .outerjoin(Employee, Employee.id == StoredFile.owner_employee_id)
                .where(*conditions)
                .order_by(*order_clauses)
                .offset(offset)
                .limit(effective_page_size)
            )
        )
        .scalars()
        .all()
    )

    emp_ids = {row.owner_employee_id for row in rows if row.owner_employee_id is not None}
    emp_map: dict[UUID, tuple[str, str | None]] = {}
    if emp_ids:
        emp_rows = (
            await tenant_session.execute(
                select(Employee.id, Employee.display_name, Employee.employee_no).where(Employee.id.in_(emp_ids))
            )
        ).all()
        emp_map = {r[0]: (str(r[1]), str(r[2]) if r[2] is not None else None) for r in emp_rows}

    items: list[TenantFileListItem] = []
    for row in rows:
        if row.owner_employee_id is not None and row.owner_employee_id in emp_map:
            emp_name, emp_no = emp_map[row.owner_employee_id]
            owner = FileOwnerSummary(
                employee_id=row.owner_employee_id,
                display_name=emp_name,
                employee_no=emp_no,
            )
        else:
            owner = FileOwnerSummary(employee_id=None, display_name="系统", employee_no=None)

        bound_object = (
            FileBoundObjectSummary(object_type=row.bound_object_type, object_id=row.bound_object_id)
            if row.bound_object_type is not None and row.bound_object_id is not None
            else None
        )
        items.append(
            TenantFileListItem(
                file_id=row.id,
                category=FileCategory(row.category),
                status=FileStatus(row.status),
                original_name=row.original_name,
                extension=row.extension,
                size_bytes=int(row.size_bytes),
                owner=owner,
                bound_object=bound_object,
                created_at=row.created_at,
                purge_after=row.purge_after,
            )
        )

    return TenantFileListResponse(
        items=items,
        total=total,
        page=query.page,
        page_size=effective_page_size,
    )


# ---------------------------------------------------------------------------
# 分片续传服务（初始化预占配额、断点续传、流式合并嗅探与过期清理）
# ---------------------------------------------------------------------------

_MULTIPART_SERVICE_ACCOUNT_FORBIDDEN_MSG: Final[str] = "服务账号不支持发起个人分片上传"
_MULTIPART_SESSION_NOT_FOUND_MSG: Final[str] = "分片上传会话不存在或无权访问"
_MULTIPART_MAX_PARTS: Final[int] = 10_000
_FORBIDDEN_DECLARED_MIMES: Final[frozenset[str]] = frozenset(
    {
        "image/svg+xml",
        "text/html",
        "application/xhtml+xml",
        "application/javascript",
        "text/javascript",
        "application/x-javascript",
        "application/x-msdownload",
        "application/x-dosexec",
        "application/x-executable",
    }
)


def _get_tenant_multipart_max_bytes(tenant_id: UUID) -> int:
    raw = get_tenant_config_value(UPLOAD_MULTIPART_MAX_SIZE_MB_KEY, tenant_id)
    max_mb = (
        raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1 else DEFAULT_UPLOAD_MULTIPART_MAX_SIZE_MB
    )
    return max_mb * _BYTES_PER_MB


def _get_tenant_multipart_ttl_hours(tenant_id: UUID) -> int:
    raw = get_tenant_config_value(UPLOAD_MULTIPART_SESSION_TTL_HOURS_KEY, tenant_id)
    return (
        raw
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1
        else DEFAULT_UPLOAD_MULTIPART_SESSION_TTL_HOURS
    )


async def _rollback_multipart_sessions(*sessions: AsyncSession) -> None:
    for sess in sessions:
        if sess.in_transaction():
            with contextlib.suppress(Exception):
                await sess.rollback()


async def _lock_and_reserve_multipart_quota(
    tenant_session: AsyncSession,
    *,
    quota_bytes: int,
    required_bytes: int,
    now: datetime,
) -> TenantStorageUsage:
    """在租户库事务内行锁 tenant_storage_usage 单行并原子预占分片上传配额（暂不增加 file_count）。"""
    usage = (
        await tenant_session.execute(
            select(TenantStorageUsage)
            .where(TenantStorageUsage.id == 1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if usage is None:
        raise RuntimeError("租户库缺少 tenant_storage_usage 初始用量行")
    if int(usage.used_bytes) + required_bytes > quota_bytes:
        raise AppError(
            ErrorCode.PLAN_LIMIT_EXCEEDED,
            "本租户存储空间已达到套餐上限，请清理历史文件或联系平台管理员升级套餐",
            detail={
                "quota": "storage",
                "used_bytes": int(usage.used_bytes),
                "limit_bytes": int(quota_bytes),
                "required_bytes": int(required_bytes),
            },
        )
    usage.used_bytes = int(usage.used_bytes) + required_bytes
    usage.updated_at = now
    await tenant_session.flush()
    return usage


async def _lock_and_release_multipart_quota(
    tenant_session: AsyncSession,
    *,
    release_bytes: int,
    now: datetime,
) -> TenantStorageUsage:
    """行锁 tenant_storage_usage 并释放取消/失败/过期分片会话预占的字节配额。"""
    usage = (
        await tenant_session.execute(
            select(TenantStorageUsage)
            .where(TenantStorageUsage.id == 1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if usage is None:
        raise RuntimeError("租户库缺少 tenant_storage_usage 初始用量行")
    usage.used_bytes = max(0, int(usage.used_bytes) - int(release_bytes))
    usage.updated_at = now
    await tenant_session.flush()
    return usage


# 不注册为 AI 工具：大文件分片上传初始化涉及存储配额原子预占，仅供前端上传组件调用。
async def init_multipart_upload(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: InitMultipartUploadRequest,
    clock: UtcClock = utc_now,
) -> InitMultipartUploadResponse:
    """初始化分片续传会话：校验文件名/扩展名/MIME 白名单与体积上限，行锁原子预占租户配额。"""
    actor_account_id = ctx.require_human_account_id(_MULTIPART_SERVICE_ACCOUNT_FORBIDDEN_MSG)
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=FILE_ITEM_UPLOAD,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        fresh_ctx.require_human_account_id(_MULTIPART_SERVICE_ACCOUNT_FORBIDDEN_MSG)
        now = read_clock(clock)

        clean_name, ext = sanitize_filename(payload.original_name)
        allowed_exts = _get_tenant_upload_extensions(fresh_ctx.tenant_id)
        if ext not in allowed_exts:
            raise _validation_error("original_name", "file_type_not_allowed", f"不允许上传 .{ext} 类型的文件")

        if payload.declared_mime_type is not None:
            mime_base = payload.declared_mime_type.split(";", 1)[0].strip().lower()
            if mime_base in _FORBIDDEN_DECLARED_MIMES:
                raise _validation_error("declared_mime_type", "file_type_not_allowed", "不允许上传该 MIME 类型的文件")

        max_bytes = _get_tenant_multipart_max_bytes(fresh_ctx.tenant_id)
        if payload.total_size_bytes > max_bytes:
            max_mb = max_bytes // _BYTES_PER_MB
            raise _validation_error(
                "total_size_bytes",
                "file_too_large",
                f"文件大小超过分片上传上限（最大 {max_mb} MB）",
            )

        total_parts = math.ceil(payload.total_size_bytes / payload.part_size_bytes)
        if total_parts < 1 or total_parts > _MULTIPART_MAX_PARTS:
            raise _validation_error(
                "part_size_bytes",
                "too_many_parts",
                f"分片总数必须在 1 至 {_MULTIPART_MAX_PARTS} 之间，请增大单片大小",
            )

        # P -> T 顺序读取实时套餐配额，再行锁租户用量表原子预占
        quota_bytes = await _read_tenant_storage_quota_bytes(platform_session, fresh_ctx.tenant_id)
        await _lock_and_reserve_multipart_quota(
            tenant_session,
            quota_bytes=quota_bytes,
            required_bytes=payload.total_size_bytes,
            now=now,
        )

        ttl_hours = _get_tenant_multipart_ttl_hours(fresh_ctx.tenant_id)
        expires_at = now + timedelta(hours=ttl_hours)
        session_id = uuid4()
        session_row = MultipartUploadSession(
            id=session_id,
            category=payload.category.value,
            owner_account_id=actor_account_id,
            owner_employee_id=fresh_ctx.employee_id,
            original_name=clean_name,
            extension=ext,
            declared_mime_type=payload.declared_mime_type,
            total_size_bytes=payload.total_size_bytes,
            part_size_bytes=payload.part_size_bytes,
            total_parts=total_parts,
            expected_sha256=payload.expected_sha256,
            status=MultipartUploadStatus.INITIATED.value,
            result_file_id=None,
            expires_at=expires_at,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(session_row)
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.MULTIPART_UPLOAD_INITIATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="multipart_upload_session",
            target_id=session_id,
            detail={
                "category": payload.category.value,
                "extension": ext,
                "total_size_bytes": int(payload.total_size_bytes),
                "total_parts": total_parts,
            },
        )
        await tenant_session.commit()
        if platform_session.in_transaction():
            await platform_session.rollback()

        return InitMultipartUploadResponse(
            session_id=session_id,
            category=payload.category,
            original_name=clean_name,
            extension=ext,
            total_size_bytes=payload.total_size_bytes,
            part_size_bytes=payload.part_size_bytes,
            total_parts=total_parts,
            status=MultipartUploadStatus.INITIATED,
            expires_at=expires_at,
        )
    except BaseException:
        await _rollback_multipart_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：上传单个二进制分片仅供前端分片上传组件流式传输。
async def upload_multipart_part(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    session_id: UUID,
    part_number: int,
    body_stream: AsyncIterable[bytes],
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> UploadMultipartPartResponse:
    """上传单个分片：核验本人会话、未过期、精确字节长度，受控落盘并幂等登记分片记录。"""
    actor_account_id = ctx.require_human_account_id(_MULTIPART_SERVICE_ACCOUNT_FORBIDDEN_MSG)
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=FILE_ITEM_UPLOAD,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        fresh_ctx.require_human_account_id(_MULTIPART_SERVICE_ACCOUNT_FORBIDDEN_MSG)
        now = read_clock(clock)

        session_row = (
            await tenant_session.execute(
                select(MultipartUploadSession)
                .where(MultipartUploadSession.id == session_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if session_row is None or session_row.owner_account_id != actor_account_id:
            raise AppError(ErrorCode.NOT_FOUND, _MULTIPART_SESSION_NOT_FOUND_MSG)
        if session_row.status != MultipartUploadStatus.INITIATED.value:
            raise AppError(ErrorCode.MULTIPART_UPLOAD_STATE_CONFLICT, "该分片上传会话已结束，无法继续上传分片")
        if session_row.expires_at <= now:
            raise AppError(ErrorCode.MULTIPART_UPLOAD_STATE_CONFLICT, "该分片上传会话已过期，请重新发起上传")

        if part_number < 1 or part_number > int(session_row.total_parts):
            raise _validation_error(
                "part_number",
                "invalid_part_number",
                f"分片序号必须在 1 至 {session_row.total_parts} 之间",
            )

        if part_number < int(session_row.total_parts):
            expected_len = int(session_row.part_size_bytes)
        else:
            expected_len = int(session_row.total_size_bytes) - int(session_row.part_size_bytes) * (
                int(session_row.total_parts) - 1
            )

        buf = bytearray()
        async for chunk in body_stream:
            if not chunk:
                continue
            if len(buf) + len(chunk) > expected_len:
                raise _validation_error(
                    "part",
                    "part_size_mismatch",
                    f"第 {part_number} 片字节大小超过预期（应为 {expected_len} 字节）",
                )
            buf.extend(chunk)
        if len(buf) != expected_len:
            raise _validation_error(
                "part",
                "part_size_mismatch",
                f"第 {part_number} 片字节大小不符（期望 {expected_len} 字节，实际 {len(buf)} 字节）",
            )

        _part_path, written_size, part_sha256 = await asyncio.to_thread(
            write_multipart_part_bytes,
            storage_root,
            fresh_ctx.tenant_id,
            session_id,
            part_number,
            bytes(buf),
        )

        upsert_stmt = (
            pg_insert(MultipartUploadPart)
            .values(
                id=uuid4(),
                session_id=session_id,
                part_number=part_number,
                size_bytes=written_size,
                sha256=part_sha256,
                uploaded_at=now,
            )
            .on_conflict_do_update(
                constraint="uq_multipart_upload_parts_session_part",
                set_={
                    "size_bytes": written_size,
                    "sha256": part_sha256,
                    "uploaded_at": now,
                },
            )
        )
        await tenant_session.execute(upsert_stmt)
        session_row.updated_at = now
        await tenant_session.commit()
        if platform_session.in_transaction():
            await platform_session.rollback()

        return UploadMultipartPartResponse(
            session_id=session_id,
            part_number=part_number,
            size_bytes=written_size,
            sha256=part_sha256,
            uploaded_at=now,
        )
    except BaseException:
        await _rollback_multipart_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：查询本人分片上传进度仅供断点续传组件使用。
async def get_multipart_upload_session(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    session_id: UUID,
) -> MultipartUploadSessionResponse:
    """查询本人分片上传会话元数据及已上传分片列表（按 part_number 升序，用于断点续传）。"""
    actor_account_id = ctx.require_human_account_id(_MULTIPART_SERVICE_ACCOUNT_FORBIDDEN_MSG)
    _ = await align_read_grants_to_snapshot(ctx, tenant_session)

    session_row = (
        await tenant_session.execute(select(MultipartUploadSession).where(MultipartUploadSession.id == session_id))
    ).scalar_one_or_none()
    if session_row is None or session_row.owner_account_id != actor_account_id:
        raise AppError(ErrorCode.NOT_FOUND, _MULTIPART_SESSION_NOT_FOUND_MSG)

    parts = list(
        (
            await tenant_session.execute(
                select(MultipartUploadPart)
                .where(MultipartUploadPart.session_id == session_id)
                .order_by(MultipartUploadPart.part_number.asc())
            )
        )
        .scalars()
        .all()
    )
    return MultipartUploadSessionResponse(
        session_id=session_row.id,
        category=MultipartUploadCategory(session_row.category),
        original_name=session_row.original_name,
        extension=session_row.extension,
        declared_mime_type=session_row.declared_mime_type,
        total_size_bytes=int(session_row.total_size_bytes),
        part_size_bytes=int(session_row.part_size_bytes),
        total_parts=int(session_row.total_parts),
        expected_sha256=session_row.expected_sha256,
        status=MultipartUploadStatus(session_row.status),
        result_file_id=session_row.result_file_id,
        expires_at=session_row.expires_at,
        created_at=session_row.created_at,
        uploaded_parts=[
            MultipartUploadedPartItem(
                part_number=int(p.part_number),
                size_bytes=int(p.size_bytes),
                sha256=p.sha256,
                uploaded_at=p.uploaded_at,
            )
            for p in parts
        ],
    )


# 不注册为 AI 工具：合并分片落盘与内容魔数校验仅供前端上传组件调用。
async def complete_multipart_upload(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    session_id: UUID,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> CompleteMultipartUploadResponse:
    """完成分片上传：校验分片齐全 -> 顺序流式合并 -> SHA-256 与 12 类魔数嗅探 -> 落盘为 staged StoredFile。

    若 SHA-256 或内容签名嗅探失败：立即删除临时与分片文件、释放预占配额、标记会话为 aborted 并返回中文校验错误。
    """
    actor_account_id = ctx.require_human_account_id(_MULTIPART_SERVICE_ACCOUNT_FORBIDDEN_MSG)
    tmp_path: Path | None = None
    final_path: Path | None = None
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=FILE_ITEM_UPLOAD,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        fresh_ctx.require_human_account_id(_MULTIPART_SERVICE_ACCOUNT_FORBIDDEN_MSG)
        now = read_clock(clock)

        session_row = (
            await tenant_session.execute(
                select(MultipartUploadSession)
                .where(MultipartUploadSession.id == session_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if session_row is None or session_row.owner_account_id != actor_account_id:
            raise AppError(ErrorCode.NOT_FOUND, _MULTIPART_SESSION_NOT_FOUND_MSG)
        if session_row.status != MultipartUploadStatus.INITIATED.value:
            raise AppError(ErrorCode.MULTIPART_UPLOAD_STATE_CONFLICT, "该分片上传会话已结束，无法重复合并")
        if session_row.expires_at <= now:
            raise AppError(ErrorCode.MULTIPART_UPLOAD_STATE_CONFLICT, "该分片上传会话已过期，无法完成合并")

        parts = list(
            (
                await tenant_session.execute(
                    select(MultipartUploadPart)
                    .where(MultipartUploadPart.session_id == session_id)
                    .order_by(MultipartUploadPart.part_number.asc())
                )
            )
            .scalars()
            .all()
        )
        expected_part_numbers = list(range(1, int(session_row.total_parts) + 1))
        actual_part_numbers = [int(p.part_number) for p in parts]
        if actual_part_numbers != expected_part_numbers:
            missing = sorted(set(expected_part_numbers) - set(actual_part_numbers))
            preview = "、".join(str(n) for n in missing[:5])
            raise _validation_error(
                "parts",
                "incomplete_parts",
                f"尚有 {len(missing)} 个分片未上传完成（缺失分片：{preview}），请补传后再完成合并",
            )

        tmp_path, assembled_size, full_sha256 = await asyncio.to_thread(
            assemble_multipart_to_tmp,
            storage_root,
            fresh_ctx.tenant_id,
            session_id,
            int(session_row.total_parts),
        )

        validation_failure: AppError | None = None
        sniffed_mime: str | None = None
        if assembled_size != int(session_row.total_size_bytes):
            validation_failure = _validation_error(
                "total_size_bytes",
                "assembled_size_mismatch",
                f"合并后的文件大小与声明不符（声明 {session_row.total_size_bytes} 字节，实际 {assembled_size} 字节）",
            )
        elif session_row.expected_sha256 is not None and not hmac.compare_digest(
            full_sha256, session_row.expected_sha256
        ):
            validation_failure = _validation_error(
                "expected_sha256",
                "sha256_mismatch",
                "合并后的文件 SHA-256 校验值与预期不一致，上传会话已中止并释放配额",
            )
        else:
            try:
                sniffed_mime = await asyncio.to_thread(sniff_file_content, tmp_path, session_row.extension)
            except AppError as exc:
                validation_failure = exc

        if validation_failure is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            tmp_path = None
            with contextlib.suppress(OSError, AppError):
                await asyncio.to_thread(remove_multipart_session_dir, storage_root, fresh_ctx.tenant_id, session_id)

            session_row.status = MultipartUploadStatus.ABORTED.value
            session_row.updated_at = now
            await _lock_and_release_multipart_quota(
                tenant_session,
                release_bytes=int(session_row.total_size_bytes),
                now=now,
            )
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.MULTIPART_UPLOAD_ABORTED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=actor_account_id,
                actor_employee_id=fresh_ctx.employee_id,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="multipart_upload_session",
                target_id=session_id,
                detail={
                    "category": session_row.category,
                    "total_size_bytes": int(session_row.total_size_bytes),
                    "reason": "validation_failed",
                },
            )
            await tenant_session.commit()
            if platform_session.in_transaction():
                await platform_session.rollback()
            raise validation_failure

        assert sniffed_mime is not None
        file_id = uuid4()
        category_enum = FileCategory(session_row.category)
        namespace = StorageNamespace.tenant(fresh_ctx.tenant_id)
        storage_key = build_storage_key(
            namespace,
            category=category_enum,
            file_id=file_id,
            created_at=now,
        )
        final_path = await asyncio.to_thread(
            commit_tmp_file,
            storage_root,
            namespace,
            tmp_path,
            storage_key,
            file_id=file_id,
        )
        tmp_path = None

        usage = (
            await tenant_session.execute(
                select(TenantStorageUsage)
                .where(TenantStorageUsage.id == 1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if usage is None:
            raise RuntimeError("租户库缺少 tenant_storage_usage 初始用量行")
        usage.file_count = int(usage.file_count) + 1
        usage.updated_at = now

        stored_record = StoredFile(
            id=file_id,
            category=category_enum.value,
            status=FileStatus.STAGED.value,
            owner_account_id=actor_account_id,
            owner_employee_id=fresh_ctx.employee_id,
            bound_object_type=None,
            bound_object_id=None,
            original_name=session_row.original_name,
            extension=session_row.extension,
            mime_type=sniffed_mime,
            size_bytes=assembled_size,
            sha256=full_sha256,
            storage_key=storage_key,
            created_at=now,
        )
        tenant_session.add(stored_record)
        await tenant_session.flush()

        session_row.status = MultipartUploadStatus.COMPLETED.value
        session_row.result_file_id = file_id
        session_row.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.MULTIPART_UPLOAD_COMPLETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="multipart_upload_session",
            target_id=session_id,
            detail={
                "category": category_enum.value,
                "extension": session_row.extension,
                "total_size_bytes": assembled_size,
                "result_file_id": str(file_id),
            },
        )
        # 提交应答丢失时数据库也可能已经落盘。进入提交阶段后只由留存任务核对
        # 超过 24 小时且未被引用的文件，避免在提交结果未知时误删成品。
        final_path = None
        await await_completion(tenant_session.commit())
        if platform_session.in_transaction():
            await platform_session.rollback()

        try:
            await asyncio.to_thread(remove_multipart_session_dir, storage_root, fresh_ctx.tenant_id, session_id)
        except (OSError, AppError) as exc:
            logger.warning(
                "分片合并完成后清理临时分片目录失败，将由留存清理任务兜底回收",
                extra={
                    "tenant_id": str(fresh_ctx.tenant_id),
                    "session_id": str(session_id),
                    "error": type(exc).__name__,
                },
            )

        return CompleteMultipartUploadResponse(
            session_id=session_id,
            file_id=file_id,
            category=category_enum,
            status=FileStatus.STAGED,
            original_name=session_row.original_name,
            extension=session_row.extension,
            mime_type=sniffed_mime,
            size_bytes=assembled_size,
            sha256=full_sha256,
            created_at=now,
        )
    except BaseException:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        await _rollback_multipart_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：取消分片上传会话并释放预占配额仅供前端上传组件调用。
async def abort_multipart_upload(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    session_id: UUID,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> AbortMultipartUploadResponse:
    """主动取消进行中的分片上传会话：标记 aborted、释放预占存储配额并删除临时分片目录。"""
    actor_account_id = ctx.require_human_account_id(_MULTIPART_SERVICE_ACCOUNT_FORBIDDEN_MSG)
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=FILE_ITEM_UPLOAD,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        fresh_ctx.require_human_account_id(_MULTIPART_SERVICE_ACCOUNT_FORBIDDEN_MSG)
        now = read_clock(clock)

        session_row = (
            await tenant_session.execute(
                select(MultipartUploadSession)
                .where(MultipartUploadSession.id == session_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if session_row is None or session_row.owner_account_id != actor_account_id:
            raise AppError(ErrorCode.NOT_FOUND, _MULTIPART_SESSION_NOT_FOUND_MSG)
        if session_row.status != MultipartUploadStatus.INITIATED.value:
            raise AppError(ErrorCode.MULTIPART_UPLOAD_STATE_CONFLICT, "该分片上传会话已结束，无法取消")

        released_bytes = int(session_row.total_size_bytes)
        session_row.status = MultipartUploadStatus.ABORTED.value
        session_row.updated_at = now
        await _lock_and_release_multipart_quota(
            tenant_session,
            release_bytes=released_bytes,
            now=now,
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.MULTIPART_UPLOAD_ABORTED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="multipart_upload_session",
            target_id=session_id,
            detail={
                "category": session_row.category,
                "total_size_bytes": released_bytes,
                "reason": "user_aborted",
            },
        )
        await tenant_session.commit()
        if platform_session.in_transaction():
            await platform_session.rollback()

        try:
            await asyncio.to_thread(remove_multipart_session_dir, storage_root, fresh_ctx.tenant_id, session_id)
        except (OSError, AppError) as exc:
            logger.warning(
                "取消分片会话后删除临时分片目录失败，将由留存清理任务兜底回收",
                extra={
                    "tenant_id": str(fresh_ctx.tenant_id),
                    "session_id": str(session_id),
                    "error": type(exc).__name__,
                },
            )

        return AbortMultipartUploadResponse(
            session_id=session_id,
            status=MultipartUploadStatus.ABORTED,
            released_bytes=released_bytes,
        )
    except BaseException:
        await _rollback_multipart_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：清理过期分片上传会话与 24h 孤立分片目录仅供留存清理任务调用。
async def sweep_expired_multipart_uploads(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    storage_root: Path,
    now: datetime | None = None,
    orphan_min_age_seconds: float = 86_400.0,
) -> tuple[int, int]:
    """在调用方事务内将到期的 initiated 分片会话置 expired、释放配额并物理删除临时分片目录及 24h 孤立目录。"""
    effective_now = utc_now() if now is None else now
    expired_rows = list(
        (
            await tenant_session.execute(
                select(MultipartUploadSession)
                .where(
                    MultipartUploadSession.status == MultipartUploadStatus.INITIATED.value,
                    MultipartUploadSession.expires_at <= effective_now,
                )
                .order_by(MultipartUploadSession.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    expired_ids: list[UUID] = []
    released_total = 0
    for row in expired_rows:
        row.status = MultipartUploadStatus.EXPIRED.value
        row.updated_at = effective_now
        released_total += int(row.total_size_bytes)
        expired_ids.append(row.id)

    if released_total > 0:
        await _lock_and_release_multipart_quota(
            tenant_session,
            release_bytes=released_total,
            now=effective_now,
        )
    if expired_rows:
        await tenant_session.flush()

    for sid in expired_ids:
        try:
            await asyncio.to_thread(remove_multipart_session_dir, storage_root, tenant_id, sid)
        except (OSError, AppError) as exc:
            logger.warning(
                "清理过期分片会话目录失败，将在下一轮留存任务重试",
                extra={"tenant_id": str(tenant_id), "session_id": str(sid), "error": type(exc).__name__},
            )

    active_ids = set(
        (
            await tenant_session.execute(
                select(MultipartUploadSession.id).where(
                    MultipartUploadSession.status == MultipartUploadStatus.INITIATED.value
                )
            )
        )
        .scalars()
        .all()
    )
    orphan_ids = await asyncio.to_thread(
        scan_orphan_multipart_dirs,
        storage_root,
        tenant_id,
        active_ids,
        min_age_seconds=orphan_min_age_seconds,
        now_ts=effective_now.timestamp(),
    )
    orphan_deleted = 0
    for sid in orphan_ids:
        try:
            if await asyncio.to_thread(remove_multipart_session_dir, storage_root, tenant_id, sid):
                orphan_deleted += 1
        except (OSError, AppError) as exc:
            logger.warning(
                "清理孤立分片目录失败，将在下一轮留存任务重试",
                extra={"tenant_id": str(tenant_id), "session_id": str(sid), "error": type(exc).__name__},
            )
    return len(expired_ids), orphan_deleted


__all__ = [
    "INLINE_IMAGE_EXTENSIONS",
    "StorageCalibrationResult",
    "UploadPurpose",
    "abort_multipart_upload",
    "bind_files",
    "bind_platform_files",
    "complete_multipart_upload",
    "deliver",
    "deliver_platform",
    "duplicate_files",
    "duplicate_platform_files",
    "find_orphan_disk_files",
    "find_platform_orphan_disk_files",
    "get_multipart_upload_session",
    "get_platform_stored_file_by_id",
    "get_platform_stored_files_by_ids",
    "get_stored_file_by_id",
    "get_stored_files_by_ids",
    "get_tenant_storage_usage",
    "get_upload_max_bytes",
    "init_multipart_upload",
    "list_bound_file_ids",
    "list_files_for_retention",
    "list_platform_bound_file_ids",
    "list_platform_files_for_retention",
    "list_tenant_files",
    "purge_deleted_tenant_storage_dirs",
    "purge_file",
    "purge_platform_file",
    "recalculate_usage",
    "release_bound_files",
    "release_platform_bound_files",
    "release_specific_files",
    "release_specific_platform_files",
    "stage_platform_upload",
    "stage_upload",
    "store_generated",
    "sweep_expired_multipart_uploads",
    "sweep_orphan_tenant_storage_dirs",
    "upload_multipart_part",
]
