"""公告模块内部共用校验、上传解析、配置读取与 SSE 广播辅助函数（租户/平台参数化共用）。"""

import contextlib
import math
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NoReturn
from urllib.parse import quote
from uuid import UUID

from fastapi import Request
from fastapi.responses import Response
from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException

from app.auth.authorization import TenantContext, allowed_domains
from app.auth.object_access import ObjectAccessResult, check_object_access
from app.auth.permissions import ANNOUNCEMENT_ITEM_MANAGE, ANNOUNCEMENT_ITEM_READ
from app.core.config_registry import (
    ANNOUNCEMENT_EXPORT_MAX_ROWS_KEY,
    ANNOUNCEMENT_MAX_MIN_READ_SECONDS_KEY,
    ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES_KEY,
    DEFAULT_ANNOUNCEMENT_EXPORT_MAX_ROWS,
    DEFAULT_ANNOUNCEMENT_MAX_MIN_READ_SECONDS,
    DEFAULT_ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES,
    DEFAULT_RETENTION_ANNOUNCEMENT_ACK_DAYS,
    PAGE_SIZE_MAX_KEY,
    RETENTION_ANNOUNCEMENT_ACK_DAYS_KEY,
)
from app.core.config_store import get_config_value, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.db.announcement_enums import AnnouncementStatus
from app.db.tenant.announcements import Announcement
from app.db.tenant.employees import Employee
from app.db.tenant.object_grants import ObjectGrantObjectType
from app.modules.announcements.schemas import (
    AnnouncementTargets,
    NotificationLevel,
    PlatformAnnouncementTargets,
    TiptapDoc,
    extract_tiptap_file_refs,
    validate_tiptap_doc,
)
from app.modules.exports.schemas import XLSX_MEDIA_TYPE
from app.modules.files import service as files_service
from app.modules.files.schemas import FileStatus
from app.modules.files.service import INLINE_IMAGE_EXTENSIONS, UploadPurpose

ANNOUNCEMENT_OBJECT_TYPE = "announcement"
PLATFORM_ANNOUNCEMENT_OBJECT_TYPE = "platform_announcement"
MULTIPART_OVERHEAD_BYTES = 65_536
UPLOAD_CHUNK_BYTES = 65_536
RECEIPT_BATCH_SIZE = 1000


def raise_field_error(
    loc: Sequence[str | int],
    code: str,
    message: str,
    *,
    path: str | None = None,
) -> NoReturn:
    field_entry: dict[str, JsonValue] = {"loc": list(loc), "code": code, "message": message}
    detail: dict[str, JsonValue] = {"fields": [field_entry]}
    if path is not None:
        detail["path"] = path
    raise AppError(ErrorCode.VALIDATION_FAILED, message, detail=detail)


def raise_state_conflict(*, status: str, reason: str, message: str) -> NoReturn:
    raise AppError(
        ErrorCode.ANNOUNCEMENT_STATE_CONFLICT,
        message,
        detail={"status": status, "reason": reason},
    )


def clamp_page_size(requested: int) -> int:
    raw = get_config_value(PAGE_SIZE_MAX_KEY)
    max_size = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 100
    return min(max(1, requested), max_size)


def escape_like(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def read_positive_int_config(key: str, default: int, *, tenant_id: UUID | None = None) -> int:
    raw = get_config_value(key) if tenant_id is None else get_tenant_config_value(key, tenant_id)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return default
    return raw


def read_non_negative_int_config(key: str, default: int, *, tenant_id: UUID | None = None) -> int:
    raw = get_config_value(key) if tenant_id is None else get_tenant_config_value(key, tenant_id)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return default
    return raw


def get_max_min_read_seconds(tenant_id: UUID | None = None) -> int:
    return read_non_negative_int_config(
        ANNOUNCEMENT_MAX_MIN_READ_SECONDS_KEY,
        DEFAULT_ANNOUNCEMENT_MAX_MIN_READ_SECONDS,
        tenant_id=tenant_id,
    )


def get_announcement_export_max_rows(tenant_id: UUID | None = None) -> int:
    return read_positive_int_config(
        ANNOUNCEMENT_EXPORT_MAX_ROWS_KEY,
        DEFAULT_ANNOUNCEMENT_EXPORT_MAX_ROWS,
        tenant_id=tenant_id,
    )


def get_remind_min_interval_minutes(tenant_id: UUID | None = None) -> int:
    return read_positive_int_config(
        ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES_KEY,
        DEFAULT_ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES,
        tenant_id=tenant_id,
    )


def get_announcement_ack_retention_days(tenant_id: UUID | None = None) -> int:
    return read_positive_int_config(
        RETENTION_ANNOUNCEMENT_ACK_DAYS_KEY,
        DEFAULT_RETENTION_ANNOUNCEMENT_ACK_DAYS,
        tenant_id=tenant_id,
    )


def normalize_tz_datetime(value: datetime | None, *, field_name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise_field_error(("body", field_name), f"invalid_{field_name}", "时间字段必须包含时区信息")
    return value.astimezone(UTC)


def validate_draft_fields(
    *,
    title: str,
    summary: str | None,
    level: NotificationLevel,
    enforced: bool,
    min_read_seconds: int,
    scheduled_at: datetime | None,
    expires_at: datetime | None,
) -> tuple[str, str | None, datetime | None, datetime | None]:
    if "\x00" in title:
        raise_field_error(("body", "title"), "invalid_title", "公告标题不能包含非法空字符")
    clean_title = title.strip()
    if len(clean_title) > 120:
        raise_field_error(("body", "title"), "invalid_title", "公告标题长度不能超过 120 个字符")

    clean_summary: str | None = None
    if summary is not None:
        if "\x00" in summary:
            raise_field_error(("body", "summary"), "invalid_summary", "公告摘要不能包含非法空字符")
        stripped = summary.strip()
        if len(stripped) > 300:
            raise_field_error(("body", "summary"), "invalid_summary", "公告摘要长度不能超过 300 个字符")
        clean_summary = stripped or None

    if enforced and level is not NotificationLevel.URGENT:
        raise_field_error(
            ("body", "enforced"),
            "enforced_requires_urgent",
            "仅紧急（urgent）级别公告允许开启强制模式",
        )
    if min_read_seconds < 0 or min_read_seconds > 300:
        raise_field_error(
            ("body", "min_read_seconds"),
            "min_read_seconds_out_of_range",
            "最短阅读时长必须在 0–300 秒范围内",
        )
    norm_scheduled = normalize_tz_datetime(scheduled_at, field_name="scheduled_at")
    norm_expires = normalize_tz_datetime(expires_at, field_name="expires_at")
    return clean_title, clean_summary, norm_scheduled, norm_expires


def validate_publish_constraints(
    *,
    title: str,
    level: NotificationLevel,
    enforced: bool,
    min_read_seconds: int,
    scheduled_at: datetime | None,
    expires_at: datetime | None,
    has_targets: bool,
    max_min_read_seconds: int,
    now: datetime,
) -> None:
    if not title.strip():
        raise_field_error(("body", "title"), "title_required", "发布公告前必须填写标题")
    if enforced and level is not NotificationLevel.URGENT:
        raise_field_error(
            ("body", "enforced"),
            "enforced_requires_urgent",
            "仅紧急（urgent）级别公告允许开启强制模式",
        )
    if level is not NotificationLevel.URGENT and min_read_seconds != 0:
        raise_field_error(
            ("body", "min_read_seconds"),
            "min_read_seconds_out_of_range",
            "非紧急公告的最短阅读时长必须为 0 秒",
        )
    if min_read_seconds < 0 or min_read_seconds > max_min_read_seconds:
        raise_field_error(
            ("body", "min_read_seconds"),
            "min_read_seconds_out_of_range",
            f"最短阅读时长须在 0–{max_min_read_seconds} 秒范围内",
        )
    if level is NotificationLevel.BANNER and expires_at is None:
        raise_field_error(
            ("body", "expires_at"),
            "banner_requires_expiry",
            "横幅（banner）级别公告必须设置到期时间",
        )
    effective_publish_at = scheduled_at if (scheduled_at is not None and scheduled_at > now) else now
    if expires_at is not None and expires_at <= effective_publish_at:
        raise_field_error(
            ("body", "expires_at"),
            "expires_before_publish",
            "公告到期时间必须晚于生效时间",
        )
    if not has_targets:
        raise_field_error(("body", "targets"), "announcement_targets_empty", "发布公告必须至少选择一个目标范围")


def tenant_targets_non_empty(targets: AnnouncementTargets) -> bool:
    return bool(targets.all or targets.departments or targets.roles or targets.groups or targets.employees)


def platform_targets_non_empty(targets: PlatformAnnouncementTargets) -> bool:
    return bool(targets.all_tenants or targets.tenant_ids)


def summarize_tenant_targets(targets: AnnouncementTargets) -> str:
    if targets.all:
        return "全租户成员"
    parts: list[str] = []
    if targets.departments:
        parts.append(f"部门({len(targets.departments)})")
    if targets.roles:
        parts.append(f"角色({len(targets.roles)})")
    if targets.groups:
        parts.append(f"用户组({len(targets.groups)})")
    if targets.employees:
        parts.append(f"人员({len(targets.employees)})")
    return "、".join(parts) if parts else "空"


def summarize_platform_targets(targets: PlatformAnnouncementTargets) -> str:
    if targets.all_tenants:
        return "全部就绪租户"
    if targets.tenant_ids:
        return f"指定租户({len(targets.tenant_ids)})"
    return "空"


def validate_file_refs_against_records(
    doc: TiptapDoc,
    records_by_id: Mapping[UUID, Any],
    *,
    object_type: str,
    object_id: str,
    owner_attr: Literal["owner_employee_id", "owner_account_id"],
    actor_owner_id: UUID,
) -> tuple[list[UUID], list[UUID]]:
    """校验 TiptapDoc 中所有图片与附件 fileId 引用权限与类型，返回 (全部引用去重列表, 待绑定暂存文件列表)。"""
    image_refs, attachment_refs = extract_tiptap_file_refs(doc)
    all_referenced: list[UUID] = []
    seen_all: set[UUID] = set()
    staged_to_bind: list[UUID] = []
    seen_staged: set[UUID] = set()

    def _check_one(fid: UUID, path: str, *, require_image: bool) -> None:
        row = records_by_id.get(fid)
        if row is None or row.status in {FileStatus.DELETED.value, FileStatus.PURGED.value}:
            raise_field_error(
                ("body", "content"),
                "rich_text_file_ref_invalid",
                "正文引用的素材文件不存在或已失效",
                path=path,
            )
        is_bound_here = (
            row.status == FileStatus.BOUND.value
            and row.bound_object_type == object_type
            and row.bound_object_id == object_id
        )
        is_own_staged = row.status == FileStatus.STAGED.value and getattr(row, owner_attr) == actor_owner_id
        if not (is_bound_here or is_own_staged):
            raise_field_error(
                ("body", "content"),
                "rich_text_file_ref_invalid",
                "正文不能引用他人暂存或已绑定到其他对象的素材文件",
                path=path,
            )
        if require_image and (
            row.extension.lower() not in INLINE_IMAGE_EXTENSIONS or not str(row.mime_type).startswith("image/")
        ):
            raise_field_error(
                ("body", "content"),
                "rich_text_file_ref_invalid",
                "图片节点只能引用合法的图片类型素材文件",
                path=path,
            )
        if fid not in seen_all:
            seen_all.add(fid)
            all_referenced.append(fid)
        if is_own_staged and fid not in seen_staged:
            seen_staged.add(fid)
            staged_to_bind.append(fid)

    for fid, path in image_refs:
        _check_one(fid, path, require_image=True)
    for fid, path in attachment_refs:
        _check_one(fid, path, require_image=False)

    return all_referenced, staged_to_bind


def compute_ack_available_at(
    *,
    level: str,
    first_viewed_at: datetime | None,
    min_read_seconds: int,
) -> datetime | None:
    if level != NotificationLevel.URGENT.value or first_viewed_at is None:
        return None
    return first_viewed_at + timedelta(seconds=min_read_seconds)


def compute_remaining_seconds(*, now: datetime, ack_available_at: datetime) -> int:
    delta = (ack_available_at - now).total_seconds()
    return max(1, math.ceil(delta))


def revalidate_stored_tiptap(raw_content: object) -> dict[str, Any]:
    """读取公告草稿或版本快照时再次经过 TiptapDoc 白名单模型，防止历史数据漂移。"""
    doc = validate_tiptap_doc(raw_content)
    from app.modules.announcements.schemas import serialize_tiptap_doc

    return serialize_tiptap_doc(doc)


def build_xlsx_download_response(content: bytes, *, filename: str) -> Response:
    encoded = quote(filename, safe="")
    headers = {
        "Content-Disposition": f"attachment; filename=\"export.xlsx\"; filename*=UTF-8''{encoded}",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    }
    return Response(content=content, media_type=XLSX_MEDIA_TYPE, headers=headers)


async def _iter_upload_chunks(upload: UploadFile) -> AsyncIterator[bytes]:
    while True:
        chunk = await upload.read(UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        yield chunk


async def parse_single_asset_upload(
    request: Request,
    *,
    tenant_id: UUID | None,
) -> tuple[Literal["inline_image", "attachment"], UploadPurpose, UploadFile, Any]:
    """统一解析并前置校验单文件 multipart/form-data 上传（max_files=1、max_fields=2、Content-Length 预检）。"""
    max_general_bytes = files_service.get_upload_max_bytes(purpose="general", tenant_id=tenant_id)
    max_inline_bytes = files_service.get_upload_max_bytes(purpose="inline_image", tenant_id=tenant_id)
    outer_limit = max(max_general_bytes, max_inline_bytes) + MULTIPART_OVERHEAD_BYTES

    raw_cl = request.headers.get("content-length")
    if raw_cl is not None:
        try:
            declared_len = int(raw_cl)
        except ValueError:
            raise_field_error(("body", "file"), "invalid_multipart", "非法的 Content-Length 请求头")
        if declared_len > outer_limit:
            max_mb = max(max_general_bytes, max_inline_bytes) // (1024 * 1024)
            raise_field_error(("body", "file"), "file_too_large", f"文件大小超过上限（最大 {max_mb} MB）")

    try:
        form = await request.form(max_files=1, max_fields=2)
    except MultiPartException:
        raise_field_error(("body", "file"), "invalid_multipart", "单次仅允许上传 1 个文件且表单字段不得超过 2 个")
    except Exception:
        raise_field_error(("body", "file"), "invalid_multipart", "无法解析 multipart/form-data 上传请求")

    try:
        raw_purpose = form.get("purpose")
        if not isinstance(raw_purpose, str) or raw_purpose not in {"inline_image", "attachment"}:
            raise_field_error(
                ("body", "purpose"),
                "invalid_purpose",
                "上传用途 purpose 仅允许 inline_image 或 attachment",
            )
        purpose_label: Literal["inline_image", "attachment"] = (
            "inline_image" if raw_purpose == "inline_image" else "attachment"
        )
        upload_purpose: UploadPurpose = "inline_image" if purpose_label == "inline_image" else "general"

        file_items = [value for value in form.getlist("file") if isinstance(value, UploadFile)]
        all_uploads = [value for _, value in form.multi_items() if isinstance(value, UploadFile)]
        if len(all_uploads) != 1 or len(file_items) != 1:
            raise_field_error(("body", "file"), "invalid_multipart", "请通过 file 字段上传单个文件")
        upload = file_items[0]

        purpose_limit = max_inline_bytes if upload_purpose == "inline_image" else max_general_bytes
        if upload.size is not None and upload.size > purpose_limit:
            max_mb = purpose_limit // (1024 * 1024)
            raise_field_error(("body", "file"), "file_too_large", f"文件大小超过上限（最大 {max_mb} MB）")
        return purpose_label, upload_purpose, upload, form
    except BaseException:
        with contextlib.suppress(Exception):
            await form.close()
        raise


def iter_upload_chunks(upload: UploadFile) -> AsyncIterator[bytes]:
    return _iter_upload_chunks(upload)


async def check_tenant_announcement_access(
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    ann: Announcement,
) -> ObjectAccessResult:
    """判定租户公告读/编辑访问权限：排障会话严格隔离草稿并按创建人主部门域只读放行。"""
    if ctx.is_support_session:
        if ann.status == AnnouncementStatus.DRAFT.value:
            return ObjectAccessResult(can_read=False, can_edit=False, is_owner=False, via_manage_permission=False)
        readable_domains = allowed_domains(ctx, ANNOUNCEMENT_ITEM_READ)
        if not readable_domains:
            return ObjectAccessResult(can_read=False, can_edit=False, is_owner=False, via_manage_permission=False)
        owner_dept_id = (
            await tenant_session.execute(
                select(Employee.primary_department_id).where(Employee.id == ann.owner_employee_id)
            )
        ).scalar_one_or_none()
        can_read = owner_dept_id is not None and owner_dept_id in readable_domains
        return ObjectAccessResult(can_read=can_read, can_edit=False, is_owner=False, via_manage_permission=False)

    return await check_object_access(
        tenant_session,
        ctx=ctx,
        object_type=ObjectGrantObjectType.ANNOUNCEMENT,
        object_id=ann.id,
        owner_employee_id=ann.owner_employee_id,
        manage_permission=ANNOUNCEMENT_ITEM_MANAGE,
    )


def compute_version_ended_at(
    *,
    status: str,
    revoked_at: datetime | None,
    superseded_at: datetime | None,
    expires_at: datetime | None,
    now: datetime,
) -> datetime | None:
    """计算公告版本是否已结束及其最早结束时间（用于留存清理判定）。"""
    candidates: list[datetime] = []
    if status == "revoked" and revoked_at is not None:
        candidates.append(revoked_at)
    if status == "superseded" and superseded_at is not None:
        candidates.append(superseded_at)
    if expires_at is not None and expires_at <= now:
        candidates.append(expires_at)
    if not candidates:
        return None
    return min(candidates)
