"""第四阶段默认关闭的外部只读分享链接与受控 iframe 嵌入服务（Q47 / P4-03 / #363）。

不注册为 AI 工具：外部只读分享链接、受控 iframe 嵌入白名单、即时撤销与匿名公开访问属于高风险数据外发与
访问凭证治理边界，严禁开放给 AI 智能体调用。

核心安全不变量：
1. 默认关闭与即时熔断：租户未在系统设置中显式开启 `analysis.external_sharing_modes` 时一律拒绝创建与访问；
   平台或租户随时切回 `none`（或从 `link,embed` 收紧为 `link`）后，存量外链即时阻断并记录拒绝台账与审计；
2. 零明文留痕：高熵令牌（`shr_` + 256-bit 随机）仅在创建时返回一次，库表仅存 SHA-256 哈希与展示前缀
   `token_prefix`（绝不用于查找）；列表、台账、审计与日志绝不出现明文令牌、令牌哈希或明文客户端 IP；
3. 创建前深度校验：阻断排障会话与服务账号，校验 `ANALYSIS_CANVAS_MANAGE`、强制有效期上限、套餐配额
   （`pg_advisory_xact_lock` + `Plan.max_analysis_share_links`）、HTTPS `frame_ancestors` 严格白名单、
   禁止临时 `ExcelNode` 与未保护涉人明细，并要求所有上游来源满足 `read ∩ run ∩ export` 与 `code`/`combine`；
4. 公开访问实时权限复核：每次公开只读访问均基于平台库与租户库实时重建创建者 `TenantContext`，核验账号、
   租户成员、员工状态、项目/对象读权与上游 `read ∩ run ∩ export` 授权（含字段未降权、行范围未收窄、
   派生血缘与组织匹配范围未收窄）；创建者停用/撤权/降权后存量外链即刻失效；
5. 安全响应头与访问台账：无论成功或失败均附带 `Cache-Control: no-store`、`Referrer-Policy: no-referrer`、
   `X-Content-Type-Options: nosniff` 与严格的 `Content-Security-Policy`（默认 `frame-ancestors 'none'` +
   `X-Frame-Options: DENY`；仅有效且租户允许嵌入的外链下发精确白名单 `frame-ancestors`）；每次命中外链的
   放行与拒绝均独立落库 `AnalysisShareLinkAccessLog` 与 `ANALYSIS_SHARE_LINK_ACCESS` 审计；外链只撤销不物理删除。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import logging
import math
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NoReturn
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    EffectiveDatasetAccess,
    evaluate_dataset_access,
    evaluate_project_access,
    intersect_dataset_access,
)
from app.auth.authorization import align_read_grants_to_snapshot, load_tenant_grants
from app.auth.field_policy import FieldPolicyLevel, is_field_level_at_least
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_admins import is_active_tenant_admin
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import (
    ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS_KEY,
    ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
    parse_analysis_external_sharing_modes,
)
from app.core.config_store import (
    ConfigStoreNotReady,
    ensure_tenant_config_loaded,
    get_active_config_store,
)
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.analysis_runtime import PublicShareRateLimitHit
from app.db.platform.config import PlatformConfigState
from app.db.platform.plans import Plan as PlatformPlan
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDashboard,
    AnalysisDataset,
    AnalysisProjectRole,
    AnalysisReport,
    AnalysisReportSnapshot,
    AnalysisShareAccessOutcome,
    AnalysisShareLink,
    AnalysisShareLinkAccessLog,
    AnalysisShareTargetKind,
)
from app.db.tenant.config import TenantConfigState
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import FileStatus
from app.engine.analytics.nodes import DatasetNode, ExcelNode, Scalar
from app.engine.analytics.plan import Parameter, Plan
from app.modules.analysis import (
    dashboards_service,
    export_service,
    quotas_service,
    report_assets,
    reports_service,
    scope_verify,
)
from app.modules.analysis import phase2_deliverables_schemas as p2d
from app.modules.analysis import phase4_shares_schemas as dto
from app.modules.analysis.dataset_meta import readable, visible_fields_for_definition
from app.modules.analysis.validation import (
    canvas_access,
    has_permission,
    require_permission,
    stored_plan,
)
from app.modules.files import service as files_service
from app.tenancy.routing import TenantEnginePool, open_tenant_session
from app.tenancy.schema_version import get_tenant_schema_head
from app.tenancy.status import evaluate_tenant_access

logger = logging.getLogger(__name__)

_SHARE_TOKEN_PREFIX = "shr_"
_SHARE_TOKEN_DISPLAY_PREFIX_LEN = 8
_CLIENT_IP_HMAC_DOMAIN = b"zghmvp:analysis_share:client_ip_hmac:v1"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
PUBLIC_SHARE_MAX_INLINE_IMAGE_BYTES: int = 2 * 1024 * 1024
PUBLIC_SHARE_MAX_INLINE_TOTAL_BYTES: int = 6 * 1024 * 1024
_IMAGE_EXT_TO_MIME: dict[str, Literal["image/png", "image/jpeg", "image/webp", "image/gif"]] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}
_ACCESS_LOG_PAGE_LIMIT = 200
_PUBLIC_DASHBOARD_MAX_ROWS_PER_WIDGET = 500
_PUBLIC_RATE_LIMIT_MAX_REQUESTS = 60
_PUBLIC_RATE_LIMIT_WINDOW_SECONDS = 60
_PUBLIC_RATE_LIMIT_BUCKET_MAX_LEN = 160


def _build_rate_limit_bucket_key(tenant_code: str, client_ip_hash: str | None) -> str:
    raw = f"{tenant_code.lower()}:{client_ip_hash or 'anonymous'}"
    if len(raw) <= _PUBLIC_RATE_LIMIT_BUCKET_MAX_LEN:
        return raw
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _check_public_share_rate_limit(
    platform_session: AsyncSession,
    *,
    tenant_code: str,
    client_ip_hash: str | None,
    now: datetime,
    headers: Mapping[str, str],
    max_requests: int = _PUBLIC_RATE_LIMIT_MAX_REQUESTS,
    window_seconds: int = _PUBLIC_RATE_LIMIT_WINDOW_SECONDS,
) -> None:
    """基于平台 PostgreSQL 18 滑窗表与按桶咨询锁的跨实例公开外链限流（默认每分钟 60 次，BL-034）。

    使用独立短事务提交命中记录，确保外链 404/403 探针同样累计计数且不干扰调用方平台库事务。
    """
    platform_engine = quotas_service.extract_async_engine(platform_session)
    if platform_engine is None:
        raise RuntimeError("公开外链跨实例限流缺少平台数据库连接引擎")

    bucket_key = _build_rate_limit_bucket_key(tenant_code, client_ip_hash)
    lock_name = f"public_share_rl:{bucket_key}"
    cutoff = now - timedelta(seconds=float(window_seconds))

    async with platform_engine.begin() as conn:
        await conn.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_name, 0))"),
            {"lock_name": lock_name},
        )
        await conn.execute(
            sa.delete(PublicShareRateLimitHit).where(
                PublicShareRateLimitHit.bucket_key == bucket_key,
                PublicShareRateLimitHit.hit_at <= cutoff,
            )
        )
        row = (
            await conn.execute(
                sa.select(
                    sa.func.count(PublicShareRateLimitHit.id),
                    sa.func.min(PublicShareRateLimitHit.hit_at),
                ).where(
                    PublicShareRateLimitHit.bucket_key == bucket_key,
                    PublicShareRateLimitHit.hit_at > cutoff,
                )
            )
        ).one()
        count = int(row[0] or 0)
        oldest: datetime | None = row[1]

        if count >= max_requests:
            if oldest is not None:
                remaining = (oldest + timedelta(seconds=float(window_seconds)) - now).total_seconds()
                retry_after = max(1, min(window_seconds, math.ceil(remaining)))
            else:
                retry_after = max(1, window_seconds)
            rate_headers = {**headers, "Retry-After": str(retry_after)}
            raise AppError(
                ErrorCode.RATE_LIMITED,
                "外部访问过于频繁，请稍后再试",
                detail={"retry_after_seconds": retry_after},
                headers=rate_headers,
            )

        await conn.execute(
            sa.insert(PublicShareRateLimitHit).values(
                id=uuid4(),
                bucket_key=bucket_key,
                hit_at=now,
            )
        )


# 不注册为 AI 工具：清理平台库过期公开外链限流滑窗记录仅供平台留存任务调用。
async def cleanup_stale_public_share_rate_limit_hits(
    platform: AsyncSession,
    *,
    now: datetime,
    retention_seconds: int = 3600,
) -> int:
    """清理早于保留窗口的公开外链限流命中记录，防止平台表无限增长。"""
    cutoff = now - timedelta(seconds=max(60, int(retention_seconds)))
    res = await platform.execute(
        sa.delete(PublicShareRateLimitHit)
        .where(PublicShareRateLimitHit.hit_at <= cutoff)
        .returning(PublicShareRateLimitHit.id)
    )
    return len(res.scalars().all())


# 不注册为 AI 工具：外链与访问日志有序留存清理仅供租户留存清理作业调用（BL-034）。
async def cleanup_expired_share_links_and_logs(
    db: AsyncSession,
    *,
    log_cutoff: datetime,
    link_cutoff: datetime,
    limit: int = 5000,
) -> tuple[int, int]:
    """严格遵循 ON DELETE RESTRICT 外键约束的二阶段有序外链留存清理（BL-034）：

    1) 先删除早于 log_cutoff 的过期公开外链访问日志（保留留存期内的近期日志）；
    2) 再删除已过期/已撤销/次数已耗尽且早于 link_cutoff、并且已无任何残留访问日志的外链记录
       （绝不删除仍在有效期内的活跃外链，也不违反 access_logs -> share_links RESTRICT 外键）。
    """
    if type(limit) is not int or limit < 1:
        raise ValueError("limit 必须为正整数")

    # 阶段 1：先清理过期访问日志
    expired_log_ids = list(
        (
            await db.execute(
                sa.select(AnalysisShareLinkAccessLog.id)
                .where(AnalysisShareLinkAccessLog.accessed_at < log_cutoff)
                .order_by(AnalysisShareLinkAccessLog.accessed_at.asc(), AnalysisShareLinkAccessLog.id.asc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    purged_logs = 0
    if expired_log_ids:
        await db.execute(
            sa.delete(AnalysisShareLinkAccessLog).where(AnalysisShareLinkAccessLog.id.in_(expired_log_ids))
        )
        await db.flush()
        purged_logs = len(expired_log_ids)

    # 阶段 2：仅删除已失活超期且已无任何访问日志引用的外链
    inactive_and_aged = sa.or_(
        sa.and_(AnalysisShareLink.revoked_at.is_not(None), AnalysisShareLink.revoked_at < link_cutoff),
        AnalysisShareLink.expires_at < link_cutoff,
        sa.and_(
            AnalysisShareLink.max_views.is_not(None),
            AnalysisShareLink.view_count >= AnalysisShareLink.max_views,
            sa.func.coalesce(
                AnalysisShareLink.last_accessed_at,
                AnalysisShareLink.updated_at,
                AnalysisShareLink.created_at,
            )
            < link_cutoff,
        ),
    )
    has_remaining_logs = sa.exists(
        sa.select(sa.literal(1)).where(AnalysisShareLinkAccessLog.share_link_id == AnalysisShareLink.id)
    )
    deletable_link_ids = list(
        (
            await db.execute(
                sa.select(AnalysisShareLink.id)
                .where(inactive_and_aged, sa.not_(has_remaining_logs))
                .order_by(AnalysisShareLink.expires_at.asc(), AnalysisShareLink.id.asc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    purged_links = 0
    if deletable_link_ids:
        await db.execute(sa.delete(AnalysisShareLink).where(AnalysisShareLink.id.in_(deletable_link_ids)))
        await db.flush()
        purged_links = len(deletable_link_ids)

    return purged_logs, purged_links


def build_public_share_security_headers(
    *,
    allow_embed: bool = False,
    frame_ancestors: Sequence[str] = (),
) -> dict[str, str]:
    """构造公开外链响应安全头：默认禁缓存、禁 Referrer、禁嗅探并彻底禁止 iframe 嵌入。

    仅当外链有效、外链开启 `allow_embed` 且租户开启 `embed` 模式并校验通过非空 HTTPS 白名单时，
    返回精确 `Content-Security-Policy: default-src 'none'; frame-ancestors ...`（不下发 `X-Frame-Options`）。
    """
    headers: dict[str, str] = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
    if allow_embed and frame_ancestors:
        try:
            validated = dto.normalize_frame_ancestors(allow_embed=True, origins=frame_ancestors)
        except ValueError:
            validated = []
        if validated:
            headers["Content-Security-Policy"] = f"default-src 'none'; frame-ancestors {' '.join(validated)}"
            return headers

    headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
    headers["X-Frame-Options"] = "DENY"
    return headers


def _derive_client_ip_hmac_key(*, settings: Settings, box: SecretBox | None = None) -> bytes:
    """从运行时应用签名密钥（并结合配置主密钥指纹做域分离）派生客户端 IP 摘要密钥，绝不硬编码常量密钥。"""
    signing_secret = settings.token_signing_key.get_secret_value().encode("utf-8")
    domain = _CLIENT_IP_HMAC_DOMAIN if box is None else (_CLIENT_IP_HMAC_DOMAIN + b":" + box.fingerprint)
    return hmac.new(signing_secret, domain, hashlib.sha256).digest()


async def _load_public_share_inline_images_in_tx(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    report_id: UUID,
    snapshot: AnalysisReportSnapshot,
    report_blocks: Sequence[dto.PublicShareReportBlock],
    report_brand_style: Mapping[str, JsonValue] | None,
    settings: Settings,
    default_headers: dict[str, str],
) -> dict[str, dto.PublicShareInlineImage]:
    """在单一只读一致性快照内校验并有界内联静态报告已授权受控图片与品牌 Logo。

    安全不变量：
    - 仅收集经脱敏与权限校验后实际展示的公开块及品牌页眉引用的 file_id（denied/suppressed 块图片绝不加载）；
    - 严禁放行缺失合法 64 位 SHA-256 摘要或磁盘字节与摘要不符的快照图片（Fail-Fast 500）；
    - 严格遵守单图与总字节上限（PUBLIC_SHARE_MAX_INLINE_IMAGE_BYTES / PUBLIC_SHARE_MAX_INLINE_TOTAL_BYTES）。
    """
    ordered_ids: list[str] = []
    seen_ids: set[str] = set()

    def _add_id(raw_id: object) -> None:
        if isinstance(raw_id, UUID):
            cleaned = str(raw_id)
        elif isinstance(raw_id, str):
            cleaned = raw_id.strip()
        else:
            return
        if cleaned and cleaned not in seen_ids:
            seen_ids.add(cleaned)
            ordered_ids.append(cleaned)

    for blk in report_blocks:
        if blk.suppressed or blk.status in {"denied", "suppressed", "error"}:
            continue
        if blk.block_type == "image":
            _add_id(blk.image_file_id)
        elif blk.block_type == "text" and blk.content:
            for inline_fid in p2d.extract_text_block_inline_image_ids(blk.content):
                _add_id(str(inline_fid))

    if report_brand_style is not None:
        _add_id(report_brand_style.get("logo_file_id"))

    if not ordered_ids:
        return {}

    ev = snapshot.evidence_json or {}
    raw_images = ev.get("images")
    image_meta_by_id: dict[str, tuple[str, str, str | None]] = {}
    if isinstance(raw_images, list):
        for entry in raw_images:
            if isinstance(entry, Mapping) and entry.get("file_id") is not None:
                fid_key = str(entry["file_id"])
                raw_sha = entry.get("sha256")
                image_meta_by_id[fid_key] = (
                    report_assets.REPORT_IMAGE_OBJECT_TYPE,
                    str(report_id),
                    raw_sha.strip().lower() if isinstance(raw_sha, str) else None,
                )

    raw_brand = ev.get("brand_style")
    if isinstance(raw_brand, Mapping) and raw_brand.get("logo_file_id") is not None:
        logo_fid_key = str(raw_brand["logo_file_id"])
        raw_logo_sha = raw_brand.get("logo_sha256")
        image_meta_by_id.setdefault(
            logo_fid_key,
            (
                report_assets.REPORT_BRAND_OBJECT_TYPE,
                report_assets.REPORT_BRAND_OBJECT_ID,
                raw_logo_sha.strip().lower() if isinstance(raw_logo_sha, str) else None,
            ),
        )

    inline_images: dict[str, dto.PublicShareInlineImage] = {}
    total_bytes = 0

    for fid_str in ordered_ids:
        meta = image_meta_by_id.get(fid_str)
        if meta is None:
            continue
        expected_object_type, expected_object_id, expected_sha256 = meta
        if not expected_sha256 or not _SHA256_HEX_RE.match(expected_sha256):
            raise AppError(
                ErrorCode.INTERNAL_ERROR,
                "静态报告快照图片缺少有效的完整性摘要（sha256），已按安全策略拒绝交付",
                detail={"reason": "snapshot_image_sha256_missing"},
                headers=default_headers,
            )
        try:
            fid_uuid = UUID(fid_str)
        except ValueError:
            continue

        sf = await files_service.get_stored_file_by_id(db, fid_uuid)
        if (
            sf is None
            or sf.status != FileStatus.BOUND.value
            or sf.bound_object_type != expected_object_type
            or sf.bound_object_id != expected_object_id
        ):
            raise AppError(
                ErrorCode.INTERNAL_ERROR,
                "静态报告快照受控图片归属校验失败，已拒绝交付",
                detail={"reason": "snapshot_image_binding_invalid"},
                headers=default_headers,
            )
        ext = sf.extension.lower()
        mime_type = _IMAGE_EXT_TO_MIME.get(ext)
        if mime_type is None or ext not in files_service.INLINE_IMAGE_EXTENSIONS:
            raise AppError(
                ErrorCode.INTERNAL_ERROR,
                "静态报告快照受控图片类型不受允许",
                detail={"reason": "snapshot_image_type_invalid"},
                headers=default_headers,
            )
        if not hmac.compare_digest((sf.sha256 or "").lower(), expected_sha256):
            raise AppError(
                ErrorCode.INTERNAL_ERROR,
                "静态报告快照图片完整性校验失败",
                detail={"reason": "snapshot_image_sha256_mismatch"},
                headers=default_headers,
            )
        if sf.size_bytes <= 0 or sf.size_bytes > PUBLIC_SHARE_MAX_INLINE_IMAGE_BYTES:
            continue
        if total_bytes + sf.size_bytes > PUBLIC_SHARE_MAX_INLINE_TOTAL_BYTES:
            continue

        bound_file = await files_service.verify_and_resolve_bound_file_path(
            db,
            tenant_id=tenant_id,
            file_id=sf.id,
            object_type=expected_object_type,
            object_id=expected_object_id,
            storage_root=settings.file_storage_root,
        )
        raw_bytes = await asyncio.to_thread(bound_file.path.read_bytes)
        if len(raw_bytes) <= 0 or len(raw_bytes) > PUBLIC_SHARE_MAX_INLINE_IMAGE_BYTES:
            continue
        if total_bytes + len(raw_bytes) > PUBLIC_SHARE_MAX_INLINE_TOTAL_BYTES:
            continue
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if not hmac.compare_digest(actual_sha, expected_sha256):
            raise AppError(
                ErrorCode.INTERNAL_ERROR,
                "静态报告快照图片磁盘字节完整性校验失败",
                detail={"reason": "snapshot_image_disk_sha256_mismatch"},
                headers=default_headers,
            )

        total_bytes += len(raw_bytes)
        inline_images[fid_str] = dto.PublicShareInlineImage(
            content_type=mime_type,
            data_base64=base64.b64encode(raw_bytes).decode("ascii"),
            sha256=expected_sha256,
            size_bytes=len(raw_bytes),
        )

    return inline_images


def compute_client_ip_hash(
    client_ip: str | None,
    *,
    settings: Settings,
    box: SecretBox | None = None,
) -> str | None:
    """使用域分离派生密钥计算客户端 IP 的 HMAC-SHA256 摘要（无 IP 时返回 None，绝不落明文 IP）。"""
    if client_ip is None:
        return None
    clean_ip = client_ip.strip()
    if not clean_ip:
        return None
    try:
        normalized_ip = ipaddress.ip_address(clean_ip).compressed
    except ValueError:
        normalized_ip = clean_ip
    derived_key = _derive_client_ip_hmac_key(settings=settings, box=box)
    return hmac.new(derived_key, normalized_ip.encode("utf-8"), hashlib.sha256).hexdigest()


def _hash_share_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _generate_share_token() -> tuple[str, str, str]:
    """生成 >=256-bit 熵的分享令牌，返回 (raw_token, token_hash_sha256, token_prefix)。"""
    raw_token = f"{_SHARE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    return raw_token, _hash_share_token(raw_token), raw_token[:_SHARE_TOKEN_DISPLAY_PREFIX_LEN]


def _require_share_employee(ctx: TenantContext) -> tuple[UUID, UUID]:
    """确保外部分享链接管理仅由本租户人类员工操作，阻断排障会话与服务账号。"""
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "外部只读分享链接仅供本租户员工管理")
    account_id = ctx.require_human_account_id("外部只读分享链接仅供员工管理")
    return account_id, ctx.employee_id


def _compute_share_link_status(link: AnalysisShareLink, *, now: datetime) -> tuple[dto.ShareLinkStatus, bool]:
    if link.revoked_at is not None:
        return "revoked", False
    if link.expires_at <= now:
        return "expired", False
    if link.max_views is not None and link.view_count >= link.max_views:
        return "exhausted", False
    return "active", True


def _to_share_link_item(link: AnalysisShareLink, *, now: datetime) -> dto.ShareLinkItem:
    status, is_active = _compute_share_link_status(link, now=now)
    return dto.ShareLinkItem(
        id=link.id,
        project_id=link.project_id,
        target_kind=AnalysisShareTargetKind(link.target_kind),
        target_id=link.target_id,
        target_version=link.target_version,
        title=link.title,
        token_prefix=link.token_prefix,
        allow_embed=link.allow_embed,
        frame_ancestors=list(link.frame_ancestors or []),
        max_views=link.max_views,
        view_count=link.view_count,
        expires_at=link.expires_at,
        revoked_at=link.revoked_at,
        revoke_reason=link.revoke_reason,
        is_active=is_active,
        status=status,
        creator_employee_id=link.creator_employee_id,
        last_accessed_at=link.last_accessed_at,
        created_at=link.created_at,
        updated_at=link.updated_at,
    )


def _to_access_log_item(row: AnalysisShareLinkAccessLog) -> dto.ShareLinkAccessLogItem:
    return dto.ShareLinkAccessLogItem(
        id=row.id,
        share_link_id=row.share_link_id,
        outcome=AnalysisShareAccessOutcome(row.outcome),
        denied_reason=row.denied_reason,
        is_embed=row.is_embed,
        client_ip_hash=row.client_ip_hash,
        referer_origin=row.referer_origin,
        accessed_at=row.accessed_at,
    )


async def read_tenant_external_sharing_policy(
    tenant_id: UUID,
    *,
    platform_session: AsyncSession | None = None,
    tenant_session: AsyncSession | None = None,
) -> tuple[frozenset[str], int]:
    """读取租户外部分享生效能力集合（link / embed）与最长有效天数上限（默认关闭、fail-closed）。

    - 租户未显式覆盖 `analysis.external_sharing_modes` 时强制返回空集（默认关闭）；
    - 平台或租户调严为 `none` 时立即向关闭方向截断；
    - 配置仓库未就绪时一律 fail-closed 抛 `AppError(ErrorCode.AI_UNAVAILABLE, ...)`，绝不 fail-open。
    """
    try:
        store = get_active_config_store()
        if platform_session is not None:
            if not store.is_platform_loaded:
                await store.load_platform_snapshot(session=platform_session)
            else:
                db_plat_ver = (
                    await platform_session.execute(
                        sa.select(PlatformConfigState.version).where(PlatformConfigState.id == 1)
                    )
                ).scalar_one_or_none()
                if db_plat_ver is not None and int(db_plat_ver) != store.platform_version:
                    await store.load_platform_snapshot(session=platform_session)

        cached_tenant_ver = store.tenant_version(tenant_id)
        if tenant_session is not None:
            if cached_tenant_ver is None:
                await store.load_tenant_snapshot(tenant_id, tenant_session=tenant_session)
            else:
                db_tenant_ver = (
                    await tenant_session.execute(sa.select(TenantConfigState.version).where(TenantConfigState.id == 1))
                ).scalar_one_or_none()
                if db_tenant_ver is not None and int(db_tenant_ver) != cached_tenant_ver:
                    await store.load_tenant_snapshot(tenant_id, tenant_session=tenant_session)
        elif cached_tenant_ver is None and platform_session is not None:
            await ensure_tenant_config_loaded(
                tenant_id,
                tenant_session=None,
                platform_session=platform_session,
            )

        override = store.get_tenant_override_value(ANALYSIS_EXTERNAL_SHARING_MODES_KEY, tenant_id)
        effective = store.get_tenant_value(ANALYSIS_EXTERNAL_SHARING_MODES_KEY, tenant_id)
        raw_max_ttl = store.get_tenant_value(ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS_KEY, tenant_id)
    except ConfigStoreNotReady:
        raise AppError(
            ErrorCode.SYSTEM_MAINTENANCE,
            "系统参数仓库尚未就绪，外部只读分享已按默认关闭策略阻断",
        ) from None

    modes = frozenset() if override is None else parse_analysis_external_sharing_modes(effective)
    if type(raw_max_ttl) is not int or raw_max_ttl < 1:
        raise AppError(
            ErrorCode.SYSTEM_MAINTENANCE,
            "外链最长有效天数配置异常，外部只读分享已按安全策略阻断",
        )
    return modes, raw_max_ttl


# ---------------------------------------------------------------------------
# 一、来源 read ∩ run ∩ export 复核与目标成果校验（复用 scope_verify 与 export_service）
# ---------------------------------------------------------------------------


async def _evaluate_source_for_share(
    ctx: TenantContext,
    db: AsyncSession,
    dataset: AnalysisDataset,
    *,
    project_id: UUID | None,
    derived_snapshot_version: int | None = None,
    require_pinned_derived_snapshot: bool = False,
) -> tuple[scope_verify.EvaluatedSource | None, str | None]:
    """评估单个依赖来源是否同时满足 read ∩ run ∩ export 授权与派生血缘复核（拒绝旧对象授权与缺权）。"""
    evaluated, denied_reason = await scope_verify.evaluate_source_for_export(
        ctx,
        db,
        dataset,
        project_id=project_id,
        require_export_operation=True,
        derived_snapshot_version=derived_snapshot_version,
        require_pinned_derived_snapshot=require_pinned_derived_snapshot,
    )
    if evaluated is None:
        return None, denied_reason or "source_export_denied"

    all_cols = sorted(evaluated.field_levels.keys())
    read_access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=dataset,
        target_project_id=project_id,
        required_operation="read",
        all_columns=all_cols,
    )
    if not read_access.allowed:
        return None, read_access.denied_reason or "source_read_denied"

    combined_access = intersect_dataset_access(
        evaluated.policy_access,
        read_access,
        satisfied_operations=frozenset({"read", "run", "export"}),
    )
    if not combined_access.allowed:
        return None, combined_access.denied_reason or "source_read_export_scope_disjoint"

    if not readable(ctx, evaluated.definition, policy_access=combined_access):
        return None, "source_not_readable"
    if not visible_fields_for_definition(evaluated.definition, policy_access=combined_access):
        return None, "no_visible_fields"

    eff_depts = await scope_verify._effective_department_ids_for_dataset(
        ctx,
        db,
        evaluated.definition,
        combined_access,
    )
    scope_detail = scope_verify._serialize_row_scope_detail(combined_access, eff_depts)
    scope_sig = scope_verify._row_scope_signature(scope_detail)
    field_levels = {col: combined_access.field_levels.get(col, FieldPolicyLevel.PLAIN) for col in all_cols}

    return (
        scope_verify.EvaluatedSource(
            dataset_id=evaluated.dataset_id,
            dataset_name=evaluated.dataset_name,
            dataset_version=evaluated.dataset_version,
            definition=evaluated.definition,
            policy_access=combined_access,
            row_scope_detail=scope_detail,
            row_scope_signature=scope_sig,
            field_levels=field_levels,
            active_batch_sha256s=evaluated.active_batch_sha256s,
        ),
        None,
    )


async def _verify_report_snapshot_live_access_in_tx(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    report_id: UUID,
    publish_version: int | None,
    for_create: bool,
) -> tuple[AnalysisReport, AnalysisReportSnapshot]:
    """在当前事务内复核静态报告快照的实时 read ∩ run ∩ export、字段/行范围、派生血缘、组织匹配与临时表格红线。"""
    if not has_permission(ctx, ANALYSIS_CANVAS_READ):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前账号缺少分析查看权限，禁止分享或访问静态报告快照",
            detail={"reason": "canvas_read_revoked"},
        )

    report = await db.get(AnalysisReport, report_id)
    if report is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在", detail={"reason": "report_not_found"})

    rep_caps = await reports_service.evaluate_report_capabilities(ctx, db, report)
    if not rep_caps.can_view:
        if for_create:
            raise AppError(ErrorCode.NOT_FOUND, "分析报告不存在")
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "创建者已失去该分析报告的访问权限",
            detail={"reason": "project_access_revoked" if report.project_id is not None else "report_access_revoked"},
        )
    if not rep_caps.can_reshare or not rep_caps.can_export:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限未开放对外再次分享或导出该静态报告快照",
            detail={"reason": "share_reshare_denied"},
        )

    resolved_version = publish_version if publish_version is not None else report.latest_published_version
    if resolved_version < 1:
        raise AppError(
            ErrorCode.VALIDATION_FAILED if for_create else ErrorCode.PERMISSION_DENIED,
            "该分析报告尚未发布静态快照，请先发布静态报告后再创建外链",
            detail={"reason": "snapshot_not_published"},
        )

    snapshot = await db.scalar(
        sa.select(AnalysisReportSnapshot).where(
            AnalysisReportSnapshot.report_id == report_id,
            AnalysisReportSnapshot.publish_version == resolved_version,
        )
    )
    if snapshot is None:
        raise AppError(
            ErrorCode.NOT_FOUND if for_create else ErrorCode.PERMISSION_DENIED,
            "指定版本的静态报告快照不存在",
            detail={"reason": "snapshot_not_found"},
        )

    # 校验冻结块无 denied / error 且受小样本抑制块不包含明文行，并收集全部关联画布编号
    raw_blocks = snapshot.frozen_blocks_json or []
    has_canvas_blocks = False
    block_canvas_ids: set[UUID] = set()
    for raw_blk in raw_blocks:
        if not isinstance(raw_blk, Mapping):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态报告快照内容格式异常，禁止对外分享",
                detail={"reason": "invalid_snapshot_block"},
            )
        if raw_blk.get("canvas_id") is not None:
            has_canvas_blocks = True
            try:
                block_canvas_ids.add(UUID(str(raw_blk["canvas_id"])))
            except ValueError:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "静态报告快照块关联画布标识无效，禁止对外分享",
                    detail={"reason": "invalid_snapshot_block"},
                ) from None
        blk_status = str(raw_blk.get("status", ""))
        if blk_status not in {"ok", "suppressed", "unverified"}:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态报告快照包含未授权或计算失败的内容块，禁止对外分享",
                detail={"reason": "snapshot_contains_denied_block"},
            )
        if (blk_status == "suppressed" or bool(raw_blk.get("suppressed"))) and raw_blk.get("rows"):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态报告快照包含未完成小样本隐藏的异常数据块，禁止对外分享",
                detail={"reason": "unsuppressed_snapshot_block"},
            )

    ev = snapshot.evidence_json or {}
    snap_sources = ev.get("sources")
    if not isinstance(snap_sources, list):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "静态报告快照缺少完整来源权限依据，禁止对外分享",
            detail={"reason": "missing_source_evidence"},
        )
    if has_canvas_blocks and not snap_sources:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "静态报告快照包含画布数据块但缺少来源证据，禁止对外分享",
            detail={"reason": "missing_source_evidence"},
        )

    checked_canvas_ids: set[UUID] = set()
    checked_project_ids: set[UUID] = set()
    if report.project_id is not None:
        checked_project_ids.add(report.project_id)

    async def _require_referenced_canvas_shareable(cid: UUID) -> None:
        if cid in checked_canvas_ids:
            return
        cv = await db.get(AnalysisCanvas, cid)
        if cv is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态快照关联画布已删除，无法完成对外分享权限复核",
                detail={"reason": "canvas_missing"},
            )
        c_caps = await canvas_access(ctx, db, cv)
        if not c_caps.can_view:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "创建者已失去静态快照关联画布的访问权限",
                detail={"reason": "canvas_access_revoked"},
            )
        if not c_caps.can_export or not c_caps.can_reshare:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "创建者缺少静态快照关联画布的导出或再次分享权限，禁止借报告对外分享未授权画布结果",
                detail={"reason": "canvas_reshare_denied"},
            )
        checked_canvas_ids.add(cid)

    for blk_cid in sorted(block_canvas_ids):
        await _require_referenced_canvas_shareable(blk_cid)

    for snap_src in snap_sources:
        if not isinstance(snap_src, Mapping) or not snap_src.get("dataset_id"):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态报告快照来源依据损坏，禁止对外分享",
                detail={"reason": "invalid_source_evidence"},
            )
        if str(snap_src.get("kind", "")).lower() == "excel":
            raise AppError(
                ErrorCode.VALIDATION_FAILED if for_create else ErrorCode.PERMISSION_DENIED,
                "静态报告快照引用了未持久化临时表格，禁止创建或访问外部只读分享链接",
                detail={"reason": "temp_excel_not_shareable"},
            )

        try:
            ds_id = UUID(str(snap_src["dataset_id"]))
            src_canvas_id = UUID(str(snap_src["canvas_id"])) if snap_src.get("canvas_id") else None
            src_project_id = UUID(str(snap_src["canvas_project_id"])) if snap_src.get("canvas_project_id") else None
        except ValueError:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态报告快照来源标识无效，禁止对外分享",
                detail={"reason": "invalid_source_evidence"},
            ) from None

        if src_project_id is not None and src_project_id not in checked_project_ids:
            src_proj = await evaluate_project_access(db, ctx=ctx, project_id=src_project_id)
            if not src_proj.can_read:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "创建者已失去静态快照引用来源所属项目的访问权限",
                    detail={"reason": "source_project_access_revoked"},
                )
            checked_project_ids.add(src_project_id)

        if src_canvas_id is not None:
            await _require_referenced_canvas_shareable(src_canvas_id)

        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态快照依赖的来源数据集已失效，无法完成权限复核",
                detail={"reason": "source_unavailable"},
            )

        pinned_derived_ver = scope_verify.parse_positive_int(snap_src.get("input_version"))
        if snap_src.get("kind") == "derived" and pinned_derived_ver is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态报告快照缺少派生数据集历史快照版本依据，禁止访问",
                detail={"reason": "missing_derived_snapshot_version"},
            )

        evaluated, denied_reason = await _evaluate_source_for_share(
            ctx,
            db,
            ds,
            project_id=src_project_id,
            derived_snapshot_version=pinned_derived_ver,
            require_pinned_derived_snapshot=True,
        )
        if evaluated is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "缺少静态快照依赖来源数据集的读取或导出权限，禁止对外分享",
                detail={"reason": denied_reason or "source_permission_revoked"},
            )

        snap_field_levels = snap_src.get("field_levels") or {}
        if isinstance(snap_field_levels, Mapping):
            for col, raw_snap_lvl in snap_field_levels.items():
                snap_lvl = FieldPolicyLevel(str(raw_snap_lvl))
                if snap_lvl is FieldPolicyLevel.HIDE:
                    continue
                cur_lvl = evaluated.field_levels.get(str(col), FieldPolicyLevel.HIDE)
                if not is_field_level_at_least(cur_lvl, snap_lvl):
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "静态快照包含的字段权限已降级或隐藏，禁止继续对外分享",
                        detail={"reason": "field_policy_degraded"},
                    )

        snap_scope_detail = snap_src.get("row_scope_detail")
        if not isinstance(snap_scope_detail, Mapping) or not scope_verify.is_row_scope_at_least(
            evaluated.row_scope_detail, snap_scope_detail
        ):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "来源数据集行级访问范围已收窄，禁止继续对外分享该静态快照",
                detail={"reason": "row_scope_narrowed"},
            )

        raw_req_ops = snap_src.get("required_operations") or []
        extra_ops = tuple(sorted(str(op) for op in raw_req_ops if str(op) in {"code", "combine"}))
        if extra_ops:
            op_ok, op_reason = await scope_verify.verify_extra_operations_cover_scope(
                ctx,
                db,
                ds,
                definition=evaluated.definition,
                project_id=src_project_id,
                extra_operations=extra_ops,
                baseline_scope_detail=snap_scope_detail,
                uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
            )
            if not op_ok:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "来源数据集所需的代码或组合授权已撤销或收窄，禁止继续对外分享",
                    detail={"reason": op_reason or "operation_revoked"},
                )

    org_scopes = ev.get("org_match_scopes") or []
    if isinstance(org_scopes, list):
        for org_scope in org_scopes:
            if isinstance(org_scope, Mapping) and org_scope.get("has_org_match"):
                covers_org, _ = await scope_verify.org_match_scope_status(ctx, db, {"org_match_scope": org_scope})
                if not covers_org:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "组织匹配可见范围已收窄，禁止继续对外分享该静态快照",
                        detail={"reason": "org_match_scope_narrowed"},
                    )

    return report, snapshot


@dataclass(frozen=True, slots=True)
class _PreparedShareWidgetTask:
    """只读预检通过并完成 read ∩ run ∩ export 授权校验的仪表盘组件执行计划。"""

    widget: p2d.DashboardWidget
    canvas_id: UUID
    canvas_version: int
    canvas_project_id: UUID | None
    canvas_is_recipe: bool
    sub_plan: Plan
    parameters_declared: list[Parameter]
    parameter_values: dict[str, Scalar]
    policy_overrides: dict[UUID, EffectiveDatasetAccess]


@dataclass(frozen=True, slots=True)
class _PreparedDashboardCheck:
    dashboard_id: UUID
    dashboard_name: str
    dashboard_version: int
    dashboard_project_id: UUID | None
    layout: p2d.DashboardLayout
    immediate_widgets: dict[str, dto.PublicShareDashboardWidget]
    tasks: dict[str, _PreparedShareWidgetTask]
    canvas_versions: dict[UUID, int]
    baseline_sources: dict[tuple[UUID, UUID], tuple[UUID | None, scope_verify.EvaluatedSource, tuple[str, ...]]]


def _sanitize_json_scalar(value: object) -> JsonValue:
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, Mapping):
        return {str(k): _sanitize_json_scalar(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_sanitize_json_scalar(item) for item in value]
    return str(value)


def _sanitize_report_snapshot_for_public(
    snapshot: AnalysisReportSnapshot,
) -> tuple[dict[str, Any], list[dto.PublicShareReportBlock], dict[str, JsonValue], dict[str, JsonValue] | None]:
    """构造剥离全部内部账号/画布/数据集编号、SQL、代码与连接信息的公开只读报告载荷。"""
    sanitized_blocks: list[dto.PublicShareReportBlock] = []
    for raw_blk in snapshot.frozen_blocks_json or []:
        blk = p2d.normalize_rendered_ai_conclusion_for_view(p2d.RenderedReportBlock.model_validate(raw_blk))
        if blk.status not in {"ok", "suppressed", "unverified"}:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "静态报告快照包含未授权或失败内容块",
                detail={"reason": "snapshot_contains_denied_block"},
            )
        is_suppressed = blk.suppressed or blk.status == "suppressed"
        is_unverified = blk.status == "unverified"
        raw_metric_def = blk.metric_definition or {}
        safe_metric_def: dict[str, JsonValue] = {
            "columns": _sanitize_json_scalar(raw_metric_def.get("columns") or blk.columns),
            "dimensions": _sanitize_json_scalar(raw_metric_def.get("dimensions") or []),
            "measures": _sanitize_json_scalar(raw_metric_def.get("measures") or []),
            "suppressed": is_suppressed,
            "metric_column": _sanitize_json_scalar(raw_metric_def.get("metric_column")),
            "metric_summary": (
                {} if is_suppressed else _sanitize_json_scalar(raw_metric_def.get("metric_summary") or {})
            ),
        }
        raw_conclusion_ev = raw_metric_def.get("conclusion_evidence")
        if isinstance(raw_conclusion_ev, Mapping):
            # 对外公开只读快照剥离内部 canvas_id / run_id，但保留人工手填标注与隔离声明
            safe_metric_def["conclusion_evidence"] = {
                "authoring_mode": _sanitize_json_scalar(raw_conclusion_ev.get("authoring_mode")),
                "verified_by_engine": False,
                "notice": _sanitize_json_scalar(raw_conclusion_ev.get("notice")),
                "suppressed": is_suppressed,
            }
        safe_rows: list[dict[str, JsonValue]] = (
            [] if is_suppressed else [{str(k): _sanitize_json_scalar(v) for k, v in row.items()} for row in blk.rows]
        )
        public_status: dto.PublicDeliverableBlockStatus = (
            "suppressed" if is_suppressed else ("unverified" if is_unverified else "ok")
        )
        sanitized_blocks.append(
            dto.PublicShareReportBlock(
                block_id=blk.block_id,
                block_type=blk.block_type,
                title=blk.title,
                status=public_status,
                content=blk.content,
                image_file_id=blk.image_file_id,
                image_alt=blk.image_alt,
                image_caption=blk.image_caption,
                conclusion_category=blk.conclusion_category,
                evidence_note=blk.evidence_note,
                columns=dict(blk.columns),
                rows=safe_rows,
                row_count=0 if is_suppressed else blk.row_count,
                suppressed=is_suppressed,
                metric_definition=safe_metric_def,
                chart_config={str(k): _sanitize_json_scalar(v) for k, v in (blk.chart_config or {}).items()},
                message=blk.message,
            )
        )

    ev = snapshot.evidence_json or {}
    raw_sources = ev.get("sources")
    sources = raw_sources if isinstance(raw_sources, list) else []
    suppressed_count = sum(1 for item in sanitized_blocks if item.suppressed)
    raw_brand = ev.get("brand_style")
    sanitized_brand: dict[str, JsonValue] | None = None
    if isinstance(raw_brand, Mapping):
        sanitized_brand = {
            k: _sanitize_json_scalar(raw_brand.get(k))
            for k in (
                "header_title",
                "header_subtitle",
                "footer_text",
                "accent_color",
                "header_bg_color",
                "theme_preset",
                "logo_file_id",
            )
            if raw_brand.get(k) is not None
        } or None

    report_content_json: dict[str, Any] = {
        "title": snapshot.title,
        "publish_version": snapshot.publish_version,
        "publish_note": snapshot.publish_note,
        "published_at": snapshot.published_at.isoformat(),
        "snapshot_sha256": snapshot.snapshot_sha256,
        "block_count": len(sanitized_blocks),
    }
    provenance_summary: dict[str, JsonValue] = {
        "target_kind": AnalysisShareTargetKind.REPORT_SNAPSHOT.value,
        "publish_version": snapshot.publish_version,
        "published_at": snapshot.published_at.isoformat(),
        "snapshot_sha256": snapshot.snapshot_sha256,
        "source_count": len(sources),
        "block_count": len(sanitized_blocks),
        "suppressed_block_count": suppressed_count,
    }
    return report_content_json, sanitized_blocks, provenance_summary, sanitized_brand


async def _prepare_shareable_dashboard_in_tx(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    dashboard_id: UUID,
    expected_version: int | None,
    for_create: bool,
) -> _PreparedDashboardCheck:
    """在当前只读事务内校验仪表盘读权、禁临时 ExcelNode 及逐画布 read ∩ run ∩ export + code/combine 授权。"""
    if not has_permission(ctx, ANALYSIS_CANVAS_READ):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前账号缺少分析查看权限，禁止分享或访问仪表盘",
            detail={"reason": "canvas_read_revoked"},
        )

    dashboard = await db.get(AnalysisDashboard, dashboard_id)
    if dashboard is None:
        raise AppError(
            ErrorCode.NOT_FOUND if for_create else ErrorCode.PERMISSION_DENIED,
            "分析仪表盘不存在",
            detail={"reason": "dashboard_not_found"},
        )

    dash_caps = await dashboards_service.evaluate_dashboard_capabilities(ctx, db, dashboard)
    if not dash_caps.can_view:
        if for_create:
            raise AppError(ErrorCode.NOT_FOUND, "分析仪表盘不存在")
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "创建者已失去该分析仪表盘的访问权限",
            detail={"reason": "dashboard_access_revoked"},
        )
    if not dash_caps.can_reshare or not dash_caps.can_run or not dash_caps.can_export:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前分享权限未开放对外再次分享、运行或导出该分析仪表盘",
            detail={"reason": "share_reshare_denied"},
        )

    if expected_version is not None and dashboard.version != expected_version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "分析仪表盘版本已变更，请刷新后重试",
        )

    layout = p2d.DashboardLayout.model_validate(dashboard.layout_json or {})
    global_filters = [p2d.DashboardGlobalFilter.model_validate(item) for item in (dashboard.global_filters_json or [])]
    applied_filters: dict[str, Scalar] = {}
    for flt in global_filters:
        if flt.default_value is not None:
            applied_filters[flt.filter_id] = flt.default_value

    # 校验仪表盘记录的全部关联画布均不含未持久化临时 ExcelNode（覆盖未绑定组件的残留画布引用）
    canvas_cache: dict[UUID, tuple[AnalysisCanvas, Plan]] = {}
    referenced_canvas_ids: set[UUID] = set()
    for raw_cid in dashboard.canvas_ids or []:
        try:
            referenced_canvas_ids.add(UUID(str(raw_cid)))
        except ValueError:
            continue
    for widget in layout.widgets:
        if widget.canvas_id is not None:
            referenced_canvas_ids.add(widget.canvas_id)

    for cid in sorted(referenced_canvas_ids):
        canvas = await db.get(AnalysisCanvas, cid)
        if canvas is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "仪表盘引用的关联画布不存在或已删除，禁止对外分享",
                detail={"reason": "canvas_missing"},
            )
        c_caps = await canvas_access(ctx, db, canvas)
        if not c_caps.can_view or not c_caps.can_run or not c_caps.can_export or not c_caps.can_reshare:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "当前账号缺少仪表盘关联画布的运行、导出或再次分享权限，禁止对外分享",
                detail={"reason": "canvas_reshare_denied" if c_caps.can_view else "canvas_access_revoked"},
            )
        plan = stored_plan(canvas)
        if any(isinstance(node, ExcelNode) for node in plan.nodes):
            raise AppError(
                ErrorCode.VALIDATION_FAILED if for_create else ErrorCode.PERMISSION_DENIED,
                "仪表盘关联画布包含未持久化临时表格，禁止创建或访问外部只读分享链接，请先保存为持久文件数据集",
                detail={"reason": "temp_excel_not_shareable"},
            )
        canvas_cache[cid] = (canvas, plan)

    immediate_widgets: dict[str, dto.PublicShareDashboardWidget] = {}
    tasks: dict[str, _PreparedShareWidgetTask] = {}
    canvas_versions: dict[UUID, int] = {}
    baseline_sources: dict[tuple[UUID, UUID], tuple[UUID | None, scope_verify.EvaluatedSource, tuple[str, ...]]] = {}

    has_data_widget = any(not (w.widget_type == "text" and w.canvas_id is None) for w in layout.widgets)
    if has_data_widget and not (
        has_permission(ctx, ANALYSIS_CANVAS_EXECUTE) and has_permission(ctx, ANALYSIS_DATASET_READ)
    ):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "创建者缺少画布执行或数据集读取权限，禁止对外分享该仪表盘",
            detail={"reason": "execute_or_dataset_read_revoked"},
        )

    for widget in layout.widgets:
        if widget.widget_type == "text" and widget.canvas_id is None:
            immediate_widgets[widget.widget_id] = dto.PublicShareDashboardWidget(
                widget_id=widget.widget_id,
                title=widget.title,
                widget_type=widget.widget_type,
                status="ok",
                text_content=widget.text_content,
                chart_config={str(k): _sanitize_json_scalar(v) for k, v in (widget.chart_config or {}).items()},
                position=widget.position.model_dump(mode="json"),
            )
            continue

        if widget.canvas_id is None or widget.node_id is None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED if for_create else ErrorCode.PERMISSION_DENIED,
                "仪表盘数据组件缺少画布或目标节点绑定，禁止对外分享",
                detail={"reason": "invalid_widget_binding"},
            )

        canvas, plan = canvas_cache[widget.canvas_id]
        if canvas.project_id is not None:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=canvas.project_id)
            if not proj.can_read or not proj.can_run:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "创建者缺少仪表盘关联画布所属项目的执行权限，禁止对外分享",
                    detail={"reason": "project_access_revoked"},
                )

        sub_plan, graph = export_service._extract_target_subplan(plan, widget.node_id)
        target_node = next((n for n in graph.order if n.id == widget.node_id), None)
        if target_node is None or widget.port not in {p.name for p in target_node.info.outputs}:
            raise AppError(
                ErrorCode.VALIDATION_FAILED if for_create else ErrorCode.PERMISSION_DENIED,
                "仪表盘组件引用的节点或输出端口无效，禁止对外分享",
                detail={"reason": "invalid_widget_target"},
            )
        export_service._check_python_confirmed(canvas, sub_plan)

        if any(isinstance(node, ExcelNode) for node in graph.order):
            raise AppError(
                ErrorCode.VALIDATION_FAILED if for_create else ErrorCode.PERMISSION_DENIED,
                "仪表盘组件依赖未持久化临时表格，禁止对外分享",
                detail={"reason": "temp_excel_not_shareable"},
            )

        dep_ids = sorted({node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)})
        extra_ops_by_source = export_service._required_extra_operations_by_source(graph)
        policy_overrides: dict[UUID, EffectiveDatasetAccess] = {}

        for ds_id in dep_ids:
            ds = await db.get(AnalysisDataset, ds_id)
            if ds is None:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "仪表盘组件依赖的来源数据集不存在或已删除，禁止对外分享",
                    detail={"reason": "source_unavailable"},
                )
            evaluated, denied_reason = await _evaluate_source_for_share(
                ctx,
                db,
                ds,
                project_id=canvas.project_id,
            )
            if evaluated is None:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "仪表盘组件依赖来源数据集缺少读取或导出授权，禁止对外分享",
                    detail={"reason": denied_reason or "source_export_revoked"},
                )
            extra_ops = extra_ops_by_source.get(ds_id, ())
            op_ok, op_reason = await scope_verify.verify_extra_operations_cover_scope(
                ctx,
                db,
                ds,
                definition=evaluated.definition,
                project_id=canvas.project_id,
                extra_operations=extra_ops,
                baseline_scope_detail=evaluated.row_scope_detail,
                uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
            )
            if not op_ok:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "仪表盘组件依赖来源数据集缺少所需的组合或代码授权，禁止对外分享",
                    detail={"reason": op_reason or "operation_revoked"},
                )
            policy_overrides[ds_id] = evaluated.policy_access
            source_key = (canvas.id, ds_id)
            if source_key not in baseline_sources:
                baseline_sources[source_key] = (canvas.project_id, evaluated, extra_ops)
            else:
                prev_proj, prev_eval, prev_ops = baseline_sources[source_key]
                baseline_sources[source_key] = (prev_proj, prev_eval, tuple(sorted(set(prev_ops) | set(extra_ops))))

        parameters_declared = [Parameter.model_validate(p) for p in (canvas.parameters or [])]
        widget_params = dashboards_service._resolve_widget_parameters(
            widget,
            sub_plan=sub_plan,
            parameters_declared=parameters_declared,
            global_filters=global_filters,
            applied_filters=applied_filters,
            raw_filter_values={},
        )
        canvas_versions[canvas.id] = canvas.version
        tasks[widget.widget_id] = _PreparedShareWidgetTask(
            widget=widget,
            canvas_id=canvas.id,
            canvas_version=canvas.version,
            canvas_project_id=canvas.project_id,
            canvas_is_recipe=canvas.is_recipe,
            sub_plan=sub_plan,
            parameters_declared=parameters_declared,
            parameter_values=widget_params,
            policy_overrides=policy_overrides,
        )

    return _PreparedDashboardCheck(
        dashboard_id=dashboard.id,
        dashboard_name=dashboard.name,
        dashboard_version=dashboard.version,
        dashboard_project_id=dashboard.project_id,
        layout=layout,
        immediate_widgets=immediate_widgets,
        tasks=tasks,
        canvas_versions=canvas_versions,
        baseline_sources=baseline_sources,
    )


async def _execute_prepared_share_dashboard(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    prepared: _PreparedDashboardCheck,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> list[dto.PublicShareDashboardWidget]:
    """在隔离进程按 read ∩ run ∩ export 交集执行仪表盘全部组件；任一组件无权或含未保护涉人明细即 fail-closed。"""
    executed_widgets: dict[str, dto.PublicShareDashboardWidget] = {}
    for widget_id, task in prepared.tasks.items():
        widget = task.widget
        assert widget.node_id is not None
        target_state, visible_frame = await export_service._execute_target_node_full(
            ctx,
            db,
            platform,
            plan=task.sub_plan,
            parameters=task.parameters_declared,
            parameter_values=task.parameter_values,
            node_id=widget.node_id,
            port=widget.port,
            run_id=uuid4(),
            canvas_id=task.canvas_id,
            canvas_version=task.canvas_version,
            project_id=task.canvas_project_id,
            recipe=task.canvas_is_recipe,
            box=box,
            settings=settings,
            clock=clock,
            policy_overrides=task.policy_overrides,
        )

        suppressed = target_state.hidden
        columns_map = {col: str(dtype) for col, dtype in visible_frame.schema.items()}
        chart_config = {str(k): _sanitize_json_scalar(v) for k, v in (widget.chart_config or {}).items()}
        position = widget.position.model_dump(mode="json")
        if suppressed:
            executed_widgets[widget_id] = dto.PublicShareDashboardWidget(
                widget_id=widget.widget_id,
                title=widget.title,
                widget_type=widget.widget_type,
                status="suppressed",
                columns=columns_map,
                rows=[],
                row_count=0,
                truncated=False,
                suppressed=True,
                metric_summary={},
                text_content=widget.text_content,
                chart_config=chart_config,
                position=position,
                message="触发小样本保护，结果已按规范隐藏",
            )
            continue

        _, metric_summary = export_service.compute_canonical_result_digest(
            visible_frame,
            suppressed=False,
            order_sensitive=False,
        )
        rows, truncated = dashboards_service._frame_to_widget_rows(
            visible_frame,
            max_rows=_PUBLIC_DASHBOARD_MAX_ROWS_PER_WIDGET,
        )
        safe_rows: list[dict[str, JsonValue]] = [
            {str(k): _sanitize_json_scalar(v) for k, v in row.items()} for row in rows
        ]
        executed_widgets[widget_id] = dto.PublicShareDashboardWidget(
            widget_id=widget.widget_id,
            title=widget.title,
            widget_type=widget.widget_type,
            status="ok",
            columns=columns_map,
            rows=safe_rows,
            row_count=visible_frame.height,
            truncated=truncated,
            suppressed=False,
            metric_summary=metric_summary,
            text_content=widget.text_content,
            chart_config=chart_config,
            position=position,
        )

    if db.in_transaction():
        await db.rollback()

    return [
        prepared.immediate_widgets[w.widget_id]
        if w.widget_id in prepared.immediate_widgets
        else executed_widgets[w.widget_id]
        for w in prepared.layout.widgets
    ]


# ---------------------------------------------------------------------------
# 二、租户侧外链创建、列表、即时撤销与访问台账查询
# ---------------------------------------------------------------------------


def _validate_expires_at(*, expires_at: datetime, now: datetime, max_ttl_days: int) -> datetime:
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "外链过期时间必须携带时区信息")
    expires_utc = expires_at.astimezone(UTC)
    if expires_utc <= now:
        raise AppError(ErrorCode.VALIDATION_FAILED, "外链过期时间必须晚于当前时间")
    if expires_utc > now + timedelta(days=max_ttl_days):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"外链有效期不能超过租户配置上限（最长 {max_ttl_days} 天）",
            detail={"max_ttl_days": max_ttl_days},
        )
    return expires_utc


async def _evaluate_share_link_management_access(
    ctx: TenantContext,
    db: AsyncSession,
    link: AnalysisShareLink,
    *,
    project_cache: dict[UUID, tuple[bool, bool]] | None = None,
    is_admin_manager: bool | None = None,
) -> tuple[bool, bool]:
    """返回当前员工对指定外链的 (can_view, can_revoke)。

    BL-056：仅真实有效内置 tenant_admin + ANALYSIS_CANVAS_MANAGE 拥有租户级外链治理/撤销权；
    普通创作者持有全局管理码不得查看或撤销他人私有独立资产外链。
    """
    if is_admin_manager is None:
        can_manage_all = has_permission(ctx, ANALYSIS_CANVAS_MANAGE) and await is_active_tenant_admin(ctx, db)
    else:
        can_manage_all = is_admin_manager
    is_creator = link.creator_employee_id == ctx.employee_id

    if link.project_id is not None:
        cached = project_cache.get(link.project_id) if project_cache is not None else None
        if cached is None:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=link.project_id)
            cached = (proj.can_read, proj.role is AnalysisProjectRole.OWNER)
            if project_cache is not None:
                project_cache[link.project_id] = cached
        proj_can_read, is_project_owner = cached
        can_view = can_manage_all or is_creator or proj_can_read
        can_revoke = can_manage_all or is_creator or is_project_owner
        return can_view, can_revoke

    if can_manage_all or is_creator:
        return True, True

    # 独立私有资产若已通过受控治理移交所有权，当前资产所有者同样拥有查看与撤销既有外链的权限
    is_target_owner = False
    if link.target_kind == AnalysisShareTargetKind.REPORT_SNAPSHOT.value:
        report = await db.get(AnalysisReport, link.target_id)
        if report is not None:
            rep_caps = await reports_service.evaluate_report_capabilities(ctx, db, report)
            is_target_owner = rep_caps.is_owner
    elif link.target_kind == AnalysisShareTargetKind.DASHBOARD.value:
        dashboard = await db.get(AnalysisDashboard, link.target_id)
        if dashboard is not None:
            dash_caps = await dashboards_service.evaluate_dashboard_capabilities(ctx, db, dashboard)
            is_target_owner = dash_caps.is_owner
    return is_target_owner, is_target_owner


async def create_share_link(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: dto.CreateShareLinkRequest,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock = utc_now,
) -> dto.CreateShareLinkResponse:
    """创建外部只读分享链接：默认关闭拦截、HTTPS 白名单校验、套餐配额互斥与深度授权/涉人复核。"""
    actor_account_id, actor_employee_id = _require_share_employee(ctx)
    try:
        normalized_ancestors = dto.normalize_frame_ancestors(
            allow_embed=payload.allow_embed,
            origins=payload.frame_ancestors,
        )
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, str(exc)) from None

    # 1. 一致性只读预检：校验开关、有效期、目标授权（read ∩ run ∩ export）与仪表盘无临时表/无未保护涉人明细
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    allowed_modes, max_ttl_days = await read_tenant_external_sharing_policy(
        ctx.tenant_id,
        platform_session=platform,
        tenant_session=db,
    )
    if "link" not in allowed_modes:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前租户未开启外部只读分享功能，请管理员在系统设置中开启后再试",
        )
    if payload.allow_embed and "embed" not in allowed_modes:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前租户未开启受控 iframe 嵌入功能，请管理员在系统设置中开启后再试",
        )

    pre_now = read_clock(clock)
    _validate_expires_at(expires_at=payload.expires_at, now=pre_now, max_ttl_days=max_ttl_days)

    resolved_project_id: UUID | None = None
    resolved_target_version: int
    default_title: str
    prepared_dashboard: _PreparedDashboardCheck | None = None

    if payload.target_kind is AnalysisShareTargetKind.REPORT_SNAPSHOT:
        report, snapshot = await _verify_report_snapshot_live_access_in_tx(
            ctx,
            db,
            report_id=payload.target_id,
            publish_version=payload.target_version,
            for_create=True,
        )
        resolved_project_id = report.project_id
        resolved_target_version = snapshot.publish_version
        default_title = snapshot.title
    else:
        prepared_dashboard = await _prepare_shareable_dashboard_in_tx(
            ctx,
            db,
            dashboard_id=payload.target_id,
            expected_version=payload.target_version,
            for_create=True,
        )
        resolved_project_id = prepared_dashboard.dashboard_project_id
        resolved_target_version = prepared_dashboard.dashboard_version
        default_title = prepared_dashboard.dashboard_name

        # 实算校验仪表盘每个组件：任一无权、失败或输出未保护涉人明细直接阻断创建
        await _execute_prepared_share_dashboard(
            ctx,
            db,
            platform,
            prepared=prepared_dashboard,
            box=box,
            settings=settings,
            clock=clock,
        )

    # 2. 结束只读快照残余，进入 P->T 写守卫（含 Plan FOR SHARE）、租户咨询锁配额校验与防 TOCTOU 二次复核
    if db.in_transaction():
        await db.rollback()
    if platform.in_transaction():
        await platform.rollback()

    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=ANALYSIS_CANVAS_MANAGE,
            clock=clock,
            lock_plan_for_quota=True,
        )
    ).ctx
    live_account_id, live_employee_id = _require_share_employee(ctx)
    if live_account_id != actor_account_id or live_employee_id != actor_employee_id:
        raise AppError(ErrorCode.PERMISSION_DENIED, "创建账号与当前员工身份不一致")
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    # 写守卫内再次复核外链开关、有效期上限与商业套餐配额（防并发/TOCTOU 越界）
    live_modes, live_max_ttl_days = await read_tenant_external_sharing_policy(
        ctx.tenant_id,
        platform_session=platform,
        tenant_session=db,
    )
    if "link" not in live_modes:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前租户未开启外部只读分享功能，请管理员在系统设置中开启后再试",
        )
    if payload.allow_embed and "embed" not in live_modes:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前租户未开启受控 iframe 嵌入功能，请管理员在系统设置中开启后再试",
        )

    now = read_clock(clock)
    expires_utc = _validate_expires_at(expires_at=payload.expires_at, now=now, max_ttl_days=live_max_ttl_days)

    await quotas_service.enforce_analysis_share_link_quota(
        db,
        platform,
        ctx.tenant_id,
        now=now,
    )

    # 防 TOCTOU 二次复核目标对象与上游授权仍完好
    if payload.target_kind is AnalysisShareTargetKind.REPORT_SNAPSHOT:
        live_report, live_snapshot = await _verify_report_snapshot_live_access_in_tx(
            ctx,
            db,
            report_id=payload.target_id,
            publish_version=resolved_target_version,
            for_create=True,
        )
        resolved_project_id = live_report.project_id
        resolved_target_version = live_snapshot.publish_version
        default_title = live_snapshot.title
    else:
        assert prepared_dashboard is not None
        live_dash = await _prepare_shareable_dashboard_in_tx(
            ctx,
            db,
            dashboard_id=payload.target_id,
            expected_version=prepared_dashboard.dashboard_version,
            for_create=True,
        )
        if live_dash.canvas_versions != prepared_dashboard.canvas_versions:
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "仪表盘关联画布已更新，请重新创建外链")
        for (_cid, ds_id), (src_project_id, orig_eval, extra_ops) in prepared_dashboard.baseline_sources.items():
            ds = await db.get(AnalysisDataset, ds_id)
            if ds is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "仪表盘依赖的来源数据集已失效，请重试")
            await scope_verify.reverify_consumed_source_before_commit(
                ctx,
                db,
                dataset=ds,
                orig_eval=orig_eval,
                project_id=src_project_id,
                require_export_operation=True,
                extra_operations=extra_ops,
            )
        resolved_project_id = live_dash.dashboard_project_id
        resolved_target_version = live_dash.dashboard_version
        default_title = live_dash.dashboard_name

    resolved_title = (payload.title.strip() if payload.title else default_title.strip())[:120]
    if not resolved_title:
        resolved_title = "分析成果外部分享"

    raw_token, token_hash, token_prefix = _generate_share_token()
    link = AnalysisShareLink(
        id=uuid4(),
        project_id=resolved_project_id,
        target_kind=payload.target_kind.value,
        target_id=payload.target_id,
        target_version=resolved_target_version,
        title=resolved_title,
        token_hash=token_hash,
        token_prefix=token_prefix,
        allow_embed=payload.allow_embed,
        frame_ancestors=normalized_ancestors,
        max_views=payload.max_views,
        view_count=0,
        expires_at=expires_utc,
        revoked_at=None,
        revoked_by_employee_id=None,
        revoke_reason=None,
        creator_account_id=live_account_id,
        creator_employee_id=live_employee_id,
        last_accessed_at=None,
        created_at=now,
        updated_at=now,
    )
    db.add(link)
    await db.flush()
    await db.refresh(link)
    created_item = _to_share_link_item(link, now=now)

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SHARE_LINK_CREATE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=live_account_id,
        actor_employee_id=live_employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_share_link",
        target_id=link.id,
        detail={
            "share_link_id": str(link.id),
            "target_kind": link.target_kind,
            "target_id": str(link.target_id),
            "target_version": link.target_version,
            "allow_embed": link.allow_embed,
            "expires_at": link.expires_at.isoformat(),
            "max_views": link.max_views,
        },
    )
    await db.commit()
    if platform.in_transaction():
        await platform.rollback()

    return dto.CreateShareLinkResponse(
        item=created_item,
        share_token=raw_token,
        public_path=f"/share/{ctx.tenant_code}/{raw_token}",
        api_path=f"/api/v1/public/analysis-shares/{ctx.tenant_code}/{raw_token}",
    )


async def list_share_links(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    target_kind: AnalysisShareTargetKind | None = None,
    target_id: UUID | None = None,
    include_revoked: bool = True,
    clock: UtcClock = utc_now,
) -> dto.ShareLinkListResponse:
    """列出当前用户有权查看或管理的外部分享链接（严禁返回 token_hash 或明文令牌）。"""
    _require_share_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    allowed_modes, max_ttl_days = await read_tenant_external_sharing_policy(
        ctx.tenant_id,
        platform_session=platform,
        tenant_session=db,
    )

    stmt = sa.select(AnalysisShareLink).order_by(AnalysisShareLink.created_at.desc(), AnalysisShareLink.id.asc())
    if target_kind is not None:
        stmt = stmt.where(AnalysisShareLink.target_kind == target_kind.value)
    if target_id is not None:
        stmt = stmt.where(AnalysisShareLink.target_id == target_id)
    if not include_revoked:
        stmt = stmt.where(AnalysisShareLink.revoked_at.is_(None))

    rows = (await db.scalars(stmt)).all()
    now = read_clock(clock)
    project_cache: dict[UUID, tuple[bool, bool]] = {}
    is_admin_manager = has_permission(ctx, ANALYSIS_CANVAS_MANAGE) and await is_active_tenant_admin(ctx, db, now=now)
    items: list[dto.ShareLinkItem] = []
    for row in rows:
        can_view, _can_revoke = await _evaluate_share_link_management_access(
            ctx,
            db,
            row,
            project_cache=project_cache,
            is_admin_manager=is_admin_manager,
        )
        if not can_view:
            continue
        items.append(_to_share_link_item(row, now=now))

    return dto.ShareLinkListResponse(
        items=items,
        sharing_enabled="link" in allowed_modes,
        embed_enabled="embed" in allowed_modes,
        max_ttl_days=max_ttl_days,
    )


async def revoke_share_link(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    share_link_id: UUID,
    payload: dto.RevokeShareLinkRequest | None = None,
    clock: UtcClock = utc_now,
) -> dto.ShareLinkItem:
    """即时幂等撤销外部分享链接（仅创建者、项目负责人或 ANALYSIS_CANVAS_MANAGE 可操作；只撤销不物理删除）。"""
    ctx = (
        await enter_tenant_write_guard(
            ctx,
            platform,
            db,
            required_permission=None,
            clock=clock,
        )
    ).ctx
    account_id, employee_id = _require_share_employee(ctx)

    row = await db.get(AnalysisShareLink, share_link_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "外部分享链接不存在")

    can_view, can_revoke = await _evaluate_share_link_management_access(ctx, db, row)
    if not can_view:
        raise AppError(ErrorCode.NOT_FOUND, "外部分享链接不存在")
    if not can_revoke:
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅外链创建者、项目负责人或分析管理员可撤销该外链")

    now = read_clock(clock)
    if row.revoked_at is not None:
        item = _to_share_link_item(row, now=now)
        await db.rollback()
        if platform.in_transaction():
            await platform.rollback()
        return item

    clean_reason = payload.reason.strip() if (payload is not None and payload.reason) else None
    row.revoked_at = now
    row.revoked_by_employee_id = employee_id
    row.revoke_reason = clean_reason or None
    row.updated_at = now
    await db.flush()
    await db.refresh(row)
    revoked_item = _to_share_link_item(row, now=now)

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SHARE_LINK_REVOKE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_share_link",
        target_id=row.id,
        detail={
            "share_link_id": str(row.id),
            "target_kind": row.target_kind,
            "target_id": str(row.target_id),
            "reason": row.revoke_reason,
        },
    )
    await db.commit()
    if platform.in_transaction():
        await platform.rollback()
    return revoked_item


async def list_share_link_access_logs(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    share_link_id: UUID,
) -> dto.ShareLinkAccessLogListResponse:
    """查看指定外链最近 200 条公开访问与拒绝台账（按时间倒序，零明文令牌/IP/业务行）。"""
    _require_share_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    link = await db.get(AnalysisShareLink, share_link_id)
    if link is None:
        raise AppError(ErrorCode.NOT_FOUND, "外部分享链接不存在")
    can_view, _can_revoke = await _evaluate_share_link_management_access(ctx, db, link)
    if not can_view:
        raise AppError(ErrorCode.NOT_FOUND, "外部分享链接不存在")

    rows = (
        await db.scalars(
            sa.select(AnalysisShareLinkAccessLog)
            .where(AnalysisShareLinkAccessLog.share_link_id == share_link_id)
            .order_by(AnalysisShareLinkAccessLog.accessed_at.desc(), AnalysisShareLinkAccessLog.id.desc())
            .limit(_ACCESS_LOG_PAGE_LIMIT)
        )
    ).all()
    return dto.ShareLinkAccessLogListResponse(items=[_to_access_log_item(r) for r in rows])


# ---------------------------------------------------------------------------
# 三、公开只读访问（匿名路由：安全响应头、限流、熔断、创建者实时复核、原子计数与台账）
# ---------------------------------------------------------------------------


async def _build_live_creator_context(
    db: AsyncSession,
    platform: AsyncSession,
    *,
    tenant_id: UUID,
    tenant_code: str,
    tenant_name: str,
    plan_permissions: frozenset[str],
    creator_account_id: UUID,
    creator_employee_id: UUID,
    now: datetime,
) -> tuple[TenantContext | None, str | None]:
    """实时重建外链创建者 TenantContext（核验平台账号、租户成员、员工档案与鲜活权限快照）。"""
    acc_row = (
        await platform.execute(
            sa.select(PlatformAccount, TenantMembership)
            .outerjoin(
                TenantMembership,
                (TenantMembership.tenant_id == tenant_id) & (TenantMembership.account_id == PlatformAccount.id),
            )
            .where(PlatformAccount.id == creator_account_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if acc_row is None:
        return None, "creator_account_inactive"

    account, membership = acc_row
    if account.status is not PlatformAccountStatus.ACTIVE:
        return None, "creator_account_inactive"
    if membership is None or membership.status is not TenantMembershipStatus.ACTIVE:
        return None, "creator_membership_revoked"

    emp_exists = await db.scalar(
        sa.select(Employee.id).where(
            Employee.id == creator_employee_id,
            Employee.account_id == creator_account_id,
            Employee.employee_type == EmployeeType.MEMBER.value,
        )
    )
    if emp_exists is None:
        return None, "creator_employee_missing"

    grants = await load_tenant_grants(
        db,
        tenant_id=tenant_id,
        employee_id=creator_employee_id,
        plan_permissions=plan_permissions,
        cache=None,
        fresh=True,
        now=now,
        platform_session=platform,
    )
    creator_ctx = TenantContext(
        tenant_id=tenant_id,
        tenant_code=tenant_code,
        tenant_name=tenant_name,
        account_id=creator_account_id,
        employee_id=creator_employee_id,
        session_id=None,
        session_version=0,
        plan_permissions=plan_permissions,
        request_id=None,
        grants=grants,
    )
    return creator_ctx, None


async def _commit_public_access_denial(
    db: AsyncSession,
    *,
    share_link_id: UUID | None,
    target_kind: str | None,
    target_id: UUID | None,
    target_version: int | None,
    view_count: int | None,
    denied_reason: str,
    is_embed: bool,
    client_ip_hash: str | None,
    referer_origin: str | None,
    now: datetime,
) -> None:
    """在独立读写事务中落库外链拒绝访问台账与 SYSTEM 级 DENIED 审计（绝不依赖上游事务）。"""
    clean_reason = (denied_reason.strip() or "access_denied")[:128]
    if db.in_transaction():
        await db.rollback()
    if share_link_id is not None:
        db.add(
            AnalysisShareLinkAccessLog(
                id=uuid4(),
                share_link_id=share_link_id,
                outcome=AnalysisShareAccessOutcome.DENIED.value,
                denied_reason=clean_reason,
                is_embed=is_embed,
                client_ip_hash=client_ip_hash,
                referer_origin=referer_origin,
                accessed_at=now,
            )
        )
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SHARE_LINK_ACCESS,
        actor_type=TenantAuditActorType.SYSTEM,
        outcome=TenantAuditOutcome.DENIED,
        denied_reason=clean_reason,
        target_type="analysis_share_link",
        target_id=share_link_id,
        detail={
            "share_link_id": str(share_link_id) if share_link_id is not None else None,
            "target_kind": target_kind,
            "target_id": str(target_id) if target_id is not None else None,
            "target_version": target_version,
            "is_embed": is_embed,
            "client_ip_hash": client_ip_hash,
            "view_count": view_count,
        },
    )
    await db.commit()


async def access_public_share_link(
    platform_session: AsyncSession,
    tenant_code: str,
    raw_token: str,
    *,
    is_embed: bool = False,
    client_ip: str | None = None,
    referer_origin: str | None = None,
    request_origin: str | None = None,
    request_self_origin: str | None = None,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock = utc_now,
    engine_pool: TenantEnginePool | None = None,
) -> tuple[dto.PublicAnalysisShareResponse, dict[str, str]]:
    """公开只读访问分析外链或受控 iframe 嵌入端点。

    返回 `(PublicAnalysisShareResponse, security_headers)`；所有错误均通过带安全响应头的 `AppError` 抛出。
    """
    default_headers = build_public_share_security_headers(allow_embed=False)
    now = read_clock(clock)
    clean_tenant_code = tenant_code.strip().lower() if isinstance(tenant_code, str) else ""
    client_ip_hash = compute_client_ip_hash(client_ip, settings=settings, box=box)
    normalized_request_origin = dto.normalize_request_origin(request_origin)
    normalized_referer = dto.normalize_request_origin(referer_origin)
    normalized_self_origin = dto.normalize_request_origin(request_self_origin)
    # 严禁将查看器自身的同源 Referer 误判为外部父站来源
    normalized_origin = (
        normalized_request_origin
        if (normalized_request_origin is not None and normalized_request_origin != normalized_self_origin)
        else (
            normalized_referer
            if (normalized_referer is not None and normalized_referer != normalized_self_origin)
            else None
        )
    )

    await _check_public_share_rate_limit(
        platform_session,
        tenant_code=clean_tenant_code or "_",
        client_ip_hash=client_ip_hash,
        now=now,
        headers=default_headers,
    )

    if (
        not clean_tenant_code
        or len(clean_tenant_code) > 32
        or not isinstance(raw_token, str)
        or not raw_token
        or len(raw_token) > 256
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_token)
    ):
        raise AppError(ErrorCode.NOT_FOUND, "分享链接不存在或已失效", headers=default_headers)

    token_hash = _hash_share_token(raw_token)

    # 1. 按 tenant_code 查平台库并核验租户可用（不泄露租户存在性或维护状态，统一 404）
    tenant_row = (
        await platform_session.execute(
            sa.select(Tenant, PlatformPlan)
            .outerjoin(PlatformPlan, PlatformPlan.id == Tenant.plan_id)
            .where(Tenant.code == clean_tenant_code)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if tenant_row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分享链接不存在或已失效", headers=default_headers)
    tenant, plan = tenant_row

    decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=tenant.lifecycle_status,
        schema_revision=tenant.schema_revision,
        expected_schema_head=get_tenant_schema_head(),
        expires_at=tenant.expires_at,
        now=now,
    )
    if not decision.allowed or plan is None:
        raise AppError(ErrorCode.NOT_FOUND, "分享链接不存在或已失效", headers=default_headers)

    tenant_id = tenant.id
    tenant_code_val = tenant.code
    tenant_name_val = tenant.name
    plan_permissions = frozenset(plan.permission_codes or ())

    # 2. 打开目标租户库会话并按 SHA-256(raw_token) 精确匹配外链
    try:
        async with open_tenant_session(
            tenant_id,
            platform_session=platform_session,
            engine_pool=engine_pool,
            now=now,
        ) as db:
            share_link = await db.scalar(sa.select(AnalysisShareLink).where(AnalysisShareLink.token_hash == token_hash))
            if share_link is None:
                await _commit_public_access_denial(
                    db,
                    share_link_id=None,
                    target_kind=None,
                    target_id=None,
                    target_version=None,
                    view_count=None,
                    denied_reason="invalid_token",
                    is_embed=is_embed,
                    client_ip_hash=client_ip_hash,
                    referer_origin=normalized_origin,
                    now=now,
                )
                raise AppError(ErrorCode.NOT_FOUND, "分享链接不存在或已失效", headers=default_headers)

            # 提取外链不可变元数据，避免跨 rollback 访问 ORM 属性
            link_id = share_link.id
            link_target_kind = AnalysisShareTargetKind(share_link.target_kind)
            link_target_id = share_link.target_id
            link_target_version = share_link.target_version
            link_title = share_link.title
            link_allow_embed = share_link.allow_embed
            link_frame_ancestors = list(share_link.frame_ancestors or [])
            link_max_views = share_link.max_views
            link_view_count = share_link.view_count
            link_expires_at = share_link.expires_at
            link_revoked_at = share_link.revoked_at
            link_creator_account_id = share_link.creator_account_id
            link_creator_employee_id = share_link.creator_employee_id

            async def _deny_and_raise(
                *,
                reason: str,
                code: ErrorCode,
                message: str,
                recorded_views: int | None = link_view_count,
            ) -> NoReturn:
                await _commit_public_access_denial(
                    db,
                    share_link_id=link_id,
                    target_kind=link_target_kind.value,
                    target_id=link_target_id,
                    target_version=link_target_version,
                    view_count=recorded_views,
                    denied_reason=reason,
                    is_embed=is_embed,
                    client_ip_hash=client_ip_hash,
                    referer_origin=normalized_origin,
                    now=now,
                )
                raise AppError(code, message, headers=default_headers)

            # 3.1 租户/平台外链与嵌入开关即时熔断核查
            try:
                allowed_modes, _max_ttl_days = await read_tenant_external_sharing_policy(
                    tenant_id,
                    platform_session=platform_session,
                    tenant_session=db,
                )
            except AppError:
                await _deny_and_raise(
                    reason="sharing_config_unavailable",
                    code=ErrorCode.PERMISSION_DENIED,
                    message="当前租户未开启外部只读分享功能",
                )

            if "link" not in allowed_modes:
                await _deny_and_raise(
                    reason="sharing_disabled",
                    code=ErrorCode.PERMISSION_DENIED,
                    message="当前租户未开启外部只读分享功能",
                )

            if is_embed:
                if "embed" not in allowed_modes:
                    await _deny_and_raise(
                        reason="embed_disabled",
                        code=ErrorCode.PERMISSION_DENIED,
                        message="当前租户未开启受控嵌入功能",
                    )
                if not link_allow_embed:
                    await _deny_and_raise(
                        reason="link_embed_not_allowed",
                        code=ErrorCode.PERMISSION_DENIED,
                        message="该分享链接未开启受控嵌入",
                    )

            # 3.2 撤销、过期与访问次数预检
            if link_revoked_at is not None:
                await _deny_and_raise(
                    reason="link_revoked",
                    code=ErrorCode.NOT_FOUND,
                    message="分享链接已撤销或已失效",
                )
            if link_expires_at <= now:
                await _deny_and_raise(
                    reason="link_expired",
                    code=ErrorCode.NOT_FOUND,
                    message="分享链接已过期",
                )
            if link_max_views is not None and link_view_count >= link_max_views:
                await _deny_and_raise(
                    reason="max_views_exhausted",
                    code=ErrorCode.NOT_FOUND,
                    message="分享链接访问次数已达上限",
                )

            # 3.3 受控嵌入来源白名单二次核查与响应头构造
            validated_ancestors: list[str] = []
            if link_allow_embed and "embed" in allowed_modes:
                try:
                    validated_ancestors = dto.normalize_frame_ancestors(
                        allow_embed=True,
                        origins=link_frame_ancestors,
                    )
                except ValueError:
                    await _deny_and_raise(
                        reason="invalid_frame_ancestors",
                        code=ErrorCode.PERMISSION_DENIED,
                        message="分享链接嵌入白名单配置无效",
                    )
            # 仅对显式跨站 Origin 请求头执行嵌入白名单核查；严禁用查看器自身的同源 Referer 推断父站
            # 真实浏览器父站 iframe 嵌入授权由 /share/{tenant}/{token} HTML 导航响应的动态 CSP frame-ancestors 执行
            if (
                is_embed
                and normalized_request_origin is not None
                and normalized_request_origin != normalized_self_origin
                and normalized_request_origin not in validated_ancestors
            ):
                await _deny_and_raise(
                    reason="embed_origin_not_allowed",
                    code=ErrorCode.PERMISSION_DENIED,
                    message="当前嵌入来源不在允许的 HTTPS 白名单内",
                )

            # 3.4 实时重建创建者 TenantContext（账号、成员、员工、鲜活权限）
            creator_ctx, creator_denied_reason = await _build_live_creator_context(
                db,
                platform_session,
                tenant_id=tenant_id,
                tenant_code=tenant_code_val,
                tenant_name=tenant_name_val,
                plan_permissions=plan_permissions,
                creator_account_id=link_creator_account_id,
                creator_employee_id=link_creator_employee_id,
                now=now,
            )
            if creator_ctx is None:
                await _deny_and_raise(
                    reason=creator_denied_reason or "creator_inactive",
                    code=ErrorCode.PERMISSION_DENIED,
                    message="分享链接对应的内容授权已失效，无法继续访问",
                )

            # 3.5 在只读一致性快照中复核创建者分享管理/查看权与目标/上游 read ∩ run ∩ export 授权，并构造只读成果
            if db.in_transaction():
                await db.rollback()
            await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            creator_ctx = await align_read_grants_to_snapshot(creator_ctx, db, platform_session=platform_session)
            if not has_permission(creator_ctx, ANALYSIS_CANVAS_MANAGE):
                await _deny_and_raise(
                    reason="canvas_manage_revoked",
                    code=ErrorCode.PERMISSION_DENIED,
                    message="分享链接对应的创建者分享管理权限已失效，无法继续访问",
                )
            if not has_permission(creator_ctx, ANALYSIS_CANVAS_READ):
                await _deny_and_raise(
                    reason="canvas_read_revoked",
                    code=ErrorCode.PERMISSION_DENIED,
                    message="分享链接对应的创建者查看权限已失效，无法继续访问",
                )

            report_content_json: dict[str, Any] | None = None
            report_blocks: list[dto.PublicShareReportBlock] = []
            report_brand_style: dict[str, JsonValue] | None = None
            report_inline_images: dict[str, dto.PublicShareInlineImage] = {}
            dashboard_widgets: list[dto.PublicShareDashboardWidget] = []
            provenance_summary: dict[str, JsonValue] = {}
            resolved_version = link_target_version

            try:
                if link_target_kind is AnalysisShareTargetKind.REPORT_SNAPSHOT:
                    report_row, snapshot = await _verify_report_snapshot_live_access_in_tx(
                        creator_ctx,
                        db,
                        report_id=link_target_id,
                        publish_version=link_target_version,
                        for_create=False,
                    )
                    report_content_json, report_blocks, provenance_summary, report_brand_style = (
                        _sanitize_report_snapshot_for_public(snapshot)
                    )
                    report_inline_images = await _load_public_share_inline_images_in_tx(
                        db,
                        tenant_id=tenant_id,
                        report_id=report_row.id,
                        snapshot=snapshot,
                        report_blocks=report_blocks,
                        report_brand_style=report_brand_style,
                        settings=settings,
                        default_headers=default_headers,
                    )
                    resolved_version = snapshot.publish_version
                else:
                    prepared_dash = await _prepare_shareable_dashboard_in_tx(
                        creator_ctx,
                        db,
                        dashboard_id=link_target_id,
                        expected_version=None,
                        for_create=False,
                    )
                    dashboard_widgets = await _execute_prepared_share_dashboard(
                        creator_ctx,
                        db,
                        platform_session,
                        prepared=prepared_dash,
                        box=box,
                        settings=settings,
                        clock=clock,
                    )
                    resolved_version = prepared_dash.dashboard_version
                    provenance_summary = {
                        "target_kind": AnalysisShareTargetKind.DASHBOARD.value,
                        "dashboard_version": prepared_dash.dashboard_version,
                        "executed_at": now.isoformat(),
                        "layout_columns": prepared_dash.layout.columns,
                        "widget_count": len(dashboard_widgets),
                        "suppressed_widget_count": sum(1 for w in dashboard_widgets if w.suppressed),
                    }
            except AppError as exc:
                if exc.code is ErrorCode.INTERNAL_ERROR:
                    raise
                deny_reason = str((exc.detail or {}).get("reason") or "creator_access_revoked")
                await _deny_and_raise(
                    reason=deny_reason,
                    code=ErrorCode.PERMISSION_DENIED,
                    message="分享链接对应的内容授权已失效或数据保护未通过，无法继续访问",
                )

            # 3.6 结束只读快照，二次确认开关未熔断后原子递增 view_count 并落库放行台账与审计
            if db.in_transaction():
                await db.rollback()
            if platform_session.in_transaction():
                await platform_session.rollback()

            try:
                post_modes, _ = await read_tenant_external_sharing_policy(
                    tenant_id,
                    platform_session=platform_session,
                    tenant_session=db,
                )
            except AppError:
                await _deny_and_raise(
                    reason="sharing_config_unavailable",
                    code=ErrorCode.PERMISSION_DENIED,
                    message="当前租户未开启外部只读分享功能",
                )

            if "link" not in post_modes or (is_embed and "embed" not in post_modes):
                await _deny_and_raise(
                    reason="embed_disabled" if is_embed else "sharing_disabled",
                    code=ErrorCode.PERMISSION_DENIED,
                    message="当前租户已关闭外部只读分享或受控嵌入功能",
                )

            new_view_count = await db.scalar(
                sa.update(AnalysisShareLink)
                .where(
                    AnalysisShareLink.id == link_id,
                    AnalysisShareLink.revoked_at.is_(None),
                    AnalysisShareLink.expires_at > now,
                    sa.or_(
                        AnalysisShareLink.max_views.is_(None),
                        AnalysisShareLink.view_count < AnalysisShareLink.max_views,
                    ),
                )
                .values(
                    view_count=AnalysisShareLink.view_count + 1,
                    last_accessed_at=now,
                    updated_at=now,
                )
                .returning(AnalysisShareLink.view_count)
            )
            if new_view_count is None:
                refreshed = await db.get(AnalysisShareLink, link_id)
                if refreshed is None or refreshed.revoked_at is not None:
                    concurrent_reason = "link_revoked"
                elif refreshed.expires_at <= now:
                    concurrent_reason = "link_expired"
                else:
                    concurrent_reason = "max_views_exhausted"
                await _deny_and_raise(
                    reason=concurrent_reason,
                    code=ErrorCode.NOT_FOUND,
                    message="分享链接已失效或访问次数已达上限",
                    recorded_views=refreshed.view_count if refreshed is not None else link_view_count,
                )

            final_view_count = int(new_view_count)
            db.add(
                AnalysisShareLinkAccessLog(
                    id=uuid4(),
                    share_link_id=link_id,
                    outcome=AnalysisShareAccessOutcome.ALLOWED.value,
                    denied_reason=None,
                    is_embed=is_embed,
                    client_ip_hash=client_ip_hash,
                    referer_origin=normalized_origin,
                    accessed_at=now,
                )
            )
            await write_tenant_audit(
                db,
                action=TenantAuditAction.ANALYSIS_SHARE_LINK_ACCESS,
                actor_type=TenantAuditActorType.SYSTEM,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="analysis_share_link",
                target_id=link_id,
                detail={
                    "share_link_id": str(link_id),
                    "target_kind": link_target_kind.value,
                    "target_id": str(link_target_id),
                    "target_version": resolved_version,
                    "is_embed": is_embed,
                    "client_ip_hash": client_ip_hash,
                    "view_count": final_view_count,
                },
            )
            await db.commit()
            if platform_session.in_transaction():
                await platform_session.rollback()

            final_allow_embed = link_allow_embed and ("embed" in post_modes) and bool(validated_ancestors)
            final_headers = build_public_share_security_headers(
                allow_embed=final_allow_embed,
                frame_ancestors=validated_ancestors if final_allow_embed else (),
            )
            response = dto.PublicAnalysisShareResponse(
                share_link_id=link_id,
                tenant_code=tenant_code_val,
                target_kind=link_target_kind,
                title=link_title,
                target_version=resolved_version,
                allow_embed=final_allow_embed,
                expires_at=link_expires_at,
                view_count=final_view_count,
                max_views=link_max_views,
                generated_at=now,
                provenance_summary=provenance_summary,
                brand_style=report_brand_style,
                inline_images=report_inline_images,
                report_content_json=report_content_json,
                report_blocks=report_blocks,
                dashboard_widgets=dashboard_widgets,
            )
            return response, final_headers
    except AppError as exc:
        if exc.code in {ErrorCode.TENANT_UNAVAILABLE, ErrorCode.TENANT_MAINTENANCE}:
            raise AppError(ErrorCode.NOT_FOUND, "分享链接不存在或已失效", headers=default_headers) from None
        raise


async def evaluate_public_share_embed_policy(
    platform_session: AsyncSession,
    tenant_code: str | None,
    raw_token: str | None,
    *,
    is_embed: bool,
    client_ip: str | None,
    parent_referer: str | None = None,
    request_self_origin: str | None = None,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock = utc_now,
    engine_pool: TenantEnginePool | None = None,
) -> dict[str, str]:
    """供 Nginx auth_request 实时评估公开分享页 HTML 导航响应的受控 iframe 嵌入策略（严格 fail-closed）。

    - 绝不递增 view_count，绝不执行仪表盘查询，绝不返回业务数据；
    - 任意异常、非嵌入模式、开关关闭、链接失效、创建者失权或非法父站 Referer 一律返回 `'none'` + `DENY`；
    - 仅全部条件满足时返回经归一化校验的 HTTPS `X-Share-Frame-Ancestors` 与 `X-Share-Frame-Options: ALLOW_CSP_ONLY`。
    """
    deny_headers: dict[str, str] = {
        "X-Share-Frame-Ancestors": "'none'",
        "X-Share-Frame-Options": "DENY",
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
    if not is_embed:
        return deny_headers

    clean_tenant_code = tenant_code.strip().lower() if isinstance(tenant_code, str) else ""
    if (
        not clean_tenant_code
        or len(clean_tenant_code) > 32
        or not isinstance(raw_token, str)
        or not raw_token
        or len(raw_token) > 256
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_token)
    ):
        return deny_headers

    now = read_clock(clock)
    client_ip_hash = compute_client_ip_hash(client_ip, settings=settings, box=box)
    try:
        await _check_public_share_rate_limit(
            platform_session,
            tenant_code=f"embed-policy:{clean_tenant_code}",
            client_ip_hash=client_ip_hash,
            now=now,
            headers=deny_headers,
        )
    except AppError:
        return deny_headers

    token_hash = _hash_share_token(raw_token)
    try:
        tenant_row = (
            await platform_session.execute(
                sa.select(Tenant, PlatformPlan)
                .outerjoin(PlatformPlan, PlatformPlan.id == Tenant.plan_id)
                .where(Tenant.code == clean_tenant_code)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if tenant_row is None:
            return deny_headers
        tenant, plan = tenant_row

        decision = evaluate_tenant_access(
            exists=True,
            lifecycle_status=tenant.lifecycle_status,
            schema_revision=tenant.schema_revision,
            expected_schema_head=get_tenant_schema_head(),
            expires_at=tenant.expires_at,
            now=now,
        )
        if not decision.allowed or plan is None:
            return deny_headers

        tenant_id = tenant.id
        tenant_code_val = tenant.code
        tenant_name_val = tenant.name
        plan_permissions = frozenset(plan.permission_codes or ())

        async with open_tenant_session(
            tenant_id,
            platform_session=platform_session,
            engine_pool=engine_pool,
            now=now,
        ) as db:
            allowed_modes, _max_ttl_days = await read_tenant_external_sharing_policy(
                tenant_id,
                platform_session=platform_session,
                tenant_session=db,
            )
            if "link" not in allowed_modes or "embed" not in allowed_modes:
                return deny_headers

            share_link = await db.scalar(sa.select(AnalysisShareLink).where(AnalysisShareLink.token_hash == token_hash))
            if (
                share_link is None
                or not share_link.allow_embed
                or share_link.revoked_at is not None
                or share_link.expires_at <= now
                or (share_link.max_views is not None and share_link.view_count >= share_link.max_views)
            ):
                return deny_headers

            try:
                validated_ancestors = dto.normalize_frame_ancestors(
                    allow_embed=True,
                    origins=list(share_link.frame_ancestors or []),
                )
            except ValueError:
                return deny_headers
            if not validated_ancestors:
                return deny_headers

            normalized_parent = dto.normalize_request_origin(parent_referer)
            normalized_self = dto.normalize_request_origin(request_self_origin)
            if (
                normalized_parent is not None
                and normalized_parent != normalized_self
                and normalized_parent not in validated_ancestors
            ):
                return deny_headers

            creator_ctx, _denied_reason = await _build_live_creator_context(
                db,
                platform_session,
                tenant_id=tenant_id,
                tenant_code=tenant_code_val,
                tenant_name=tenant_name_val,
                plan_permissions=plan_permissions,
                creator_account_id=share_link.creator_account_id,
                creator_employee_id=share_link.creator_employee_id,
                now=now,
            )
            if creator_ctx is None:
                return deny_headers

            link_target_kind = AnalysisShareTargetKind(share_link.target_kind)
            link_target_id = share_link.target_id
            link_target_version = share_link.target_version

            if db.in_transaction():
                await db.rollback()
            await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            creator_ctx = await align_read_grants_to_snapshot(creator_ctx, db, platform_session=platform_session)
            if not has_permission(creator_ctx, ANALYSIS_CANVAS_MANAGE) or not has_permission(
                creator_ctx, ANALYSIS_CANVAS_READ
            ):
                return deny_headers

            # 校验目标对象及所有引用画布仍具备对外分享所需权限（零视图计数、零执行）
            if link_target_kind is AnalysisShareTargetKind.REPORT_SNAPSHOT:
                report = await db.get(AnalysisReport, link_target_id)
                if report is None:
                    return deny_headers
                rep_caps = await reports_service.evaluate_report_capabilities(creator_ctx, db, report)
                if not rep_caps.can_view or not rep_caps.can_reshare or not rep_caps.can_export:
                    return deny_headers
                snap_row = await db.scalar(
                    sa.select(AnalysisReportSnapshot).where(
                        AnalysisReportSnapshot.report_id == link_target_id,
                        AnalysisReportSnapshot.publish_version == link_target_version,
                    )
                )
                if snap_row is None:
                    return deny_headers
                ref_cids: set[UUID] = set()
                for raw_blk in snap_row.frozen_blocks_json or []:
                    if isinstance(raw_blk, Mapping) and raw_blk.get("canvas_id") is not None:
                        try:
                            ref_cids.add(UUID(str(raw_blk["canvas_id"])))
                        except ValueError:
                            return deny_headers
                ev_sources = (snap_row.evidence_json or {}).get("sources")
                if isinstance(ev_sources, list):
                    for snap_src in ev_sources:
                        if isinstance(snap_src, Mapping) and snap_src.get("canvas_id") is not None:
                            try:
                                ref_cids.add(UUID(str(snap_src["canvas_id"])))
                            except ValueError:
                                return deny_headers
                for cid in sorted(ref_cids):
                    cv = await db.get(AnalysisCanvas, cid)
                    if cv is None:
                        return deny_headers
                    cv_caps = await canvas_access(creator_ctx, db, cv)
                    if not cv_caps.can_view or not cv_caps.can_export or not cv_caps.can_reshare:
                        return deny_headers
            else:
                dashboard = await db.get(AnalysisDashboard, link_target_id)
                if dashboard is None:
                    return deny_headers
                dash_caps = await dashboards_service.evaluate_dashboard_capabilities(creator_ctx, db, dashboard)
                if (
                    not dash_caps.can_view
                    or not dash_caps.can_reshare
                    or not dash_caps.can_run
                    or not dash_caps.can_export
                ):
                    return deny_headers
                dash_ref_cids: set[UUID] = set()
                for raw_cid in dashboard.canvas_ids or []:
                    try:
                        dash_ref_cids.add(UUID(str(raw_cid)))
                    except ValueError:
                        return deny_headers
                dash_layout = p2d.DashboardLayout.model_validate(dashboard.layout_json or {})
                for w in dash_layout.widgets:
                    if w.canvas_id is not None:
                        dash_ref_cids.add(w.canvas_id)
                for cid in sorted(dash_ref_cids):
                    cv = await db.get(AnalysisCanvas, cid)
                    if cv is None:
                        return deny_headers
                    cv_caps = await canvas_access(creator_ctx, db, cv)
                    if not cv_caps.can_view or not cv_caps.can_run or not cv_caps.can_export or not cv_caps.can_reshare:
                        return deny_headers

            return {
                "X-Share-Frame-Ancestors": " ".join(validated_ancestors),
                "X-Share-Frame-Options": "ALLOW_CSP_ONLY",
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            }
    except Exception as exc:
        logger.warning(
            "公开外链嵌入策略评估异常，已按 fail-closed 降级拒嵌",
            extra={"error_type": type(exc).__name__},
        )
        return deny_headers


__all__ = [
    "PUBLIC_SHARE_MAX_INLINE_IMAGE_BYTES",
    "PUBLIC_SHARE_MAX_INLINE_TOTAL_BYTES",
    "access_public_share_link",
    "build_public_share_security_headers",
    "cleanup_expired_share_links_and_logs",
    "cleanup_stale_public_share_rate_limit_hits",
    "compute_client_ip_hash",
    "create_share_link",
    "evaluate_public_share_embed_policy",
    "list_share_link_access_logs",
    "list_share_links",
    "read_tenant_external_sharing_policy",
    "revoke_share_link",
]
