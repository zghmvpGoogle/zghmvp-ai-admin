"""第四阶段默认关闭的外部只读分享链接与受控 iframe 嵌入数据契约（Q47 / P4-03 / #363）。

不注册为 AI 工具：本模块仅为外部只读分享链接、受控嵌入白名单与访问台账的数据结构与入参校验契约，
严禁向 AI 智能体开放外部凭证签发或管理能力；列表与台账模型严禁包含明文令牌或哈希值。
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, JsonValue, field_validator, model_validator

from app.db.tenant.analysis import (
    AnalysisShareAccessOutcome,
    AnalysisShareAssetType,
    AnalysisShareGranteeType,
    AnalysisShareTargetKind,
)
from app.engine.analytics.registry import Strict

ShareLinkStatus = Literal["active", "expired", "revoked", "exhausted"]
PublicDeliverableBlockStatus = Literal["ok", "suppressed", "unverified"]

_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_DNS_TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59}[a-z0-9])$")
_PORT_RE = re.compile(r"^[1-9][0-9]{0,4}$")
_FORBIDDEN_ORIGIN_CHARS = frozenset({"/", "?", "#", "@", "*", ";", ",", "'", '"', "\\", "[", "]"})
_MAX_FRAME_ANCESTORS = 10
_MAX_REFERER_ORIGIN_LEN = 255


def _has_control_or_whitespace(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _is_valid_https_hostname(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    if host.startswith(".") or host.endswith(".") or ".." in host:
        return False
    # 拒绝 IPv4 / IPv6 字面量，仅允许合法域名
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False

    labels = host.split(".")
    if len(labels) < 2:
        return False
    if any(not _DNS_LABEL_RE.fullmatch(label) for label in labels):
        return False
    return _DNS_TLD_RE.fullmatch(labels[-1]) is not None


def normalize_frame_ancestor_origin(raw: str) -> str:
    """严格校验单个受控嵌入 HTTPS 来源并规范化为 `https://<host>[:<port>]`。

    安全红线：
    - 仅允许 `https://` 协议，拒绝 `http://`、`data:`、`javascript:`、`'self'`、`'none'` 等；
    - 拒绝通配符 `*`、路径/查询/片段/userinfo、空白字符、控制字符、分号/逗号（防 CSP 注入）；
    - 拒绝双点、单段主机名与 IP 地址字面量，仅允许规范域名与合法端口 `1..65535`（443 归一化省略）。
    """
    if not isinstance(raw, str) or not raw:
        raise ValueError("frame_ancestors 来源不能为空")
    if _has_control_or_whitespace(raw):
        raise ValueError("frame_ancestors 来源不能包含空白或控制字符")

    lowered = raw.lower()
    if not lowered.startswith("https://"):
        raise ValueError(f"frame_ancestors 仅允许严格的 https:// 来源域名：{raw}")

    authority = lowered.removeprefix("https://")
    if not authority:
        raise ValueError(f"frame_ancestors 缺少主机名：{raw}")
    if any(ch in _FORBIDDEN_ORIGIN_CHARS for ch in authority):
        raise ValueError(f"frame_ancestors 不得包含路径、通配符、参数或特殊分隔符：{raw}")

    if ":" in authority:
        parts = authority.split(":")
        if len(parts) != 2:
            raise ValueError(f"frame_ancestors 主机或端口格式非法：{raw}")
        host, port_str = parts
        if not _PORT_RE.fullmatch(port_str):
            raise ValueError(f"frame_ancestors 端口必须为 1–65535 整数：{raw}")
        port = int(port_str)
        if not 1 <= port <= 65535:
            raise ValueError(f"frame_ancestors 端口超出范围（1–65535）：{raw}")
    else:
        host = authority
        port = None

    if not _is_valid_https_hostname(host):
        raise ValueError(f"frame_ancestors 主机名必须为合法域名（禁止 IP、通配符或非法域名）：{raw}")

    if port is None or port == 443:
        return f"https://{host}"
    return f"https://{host}:{port}"


def normalize_frame_ancestors(*, allow_embed: bool, origins: Sequence[str]) -> list[str]:
    """按 allow_embed 开关校验并去重保序返回规范化 frame_ancestors 列表。"""
    if not allow_embed:
        if len(origins) > 0:
            raise ValueError("未启用受控嵌入（allow_embed=false）时 frame_ancestors 必须为空")
        return []
    if len(origins) == 0:
        raise ValueError("启用受控嵌入（allow_embed=true）时必须至少配置 1 个合法 HTTPS 来源")
    if len(origins) > _MAX_FRAME_ANCESTORS:
        raise ValueError(f"frame_ancestors 最多允许配置 {_MAX_FRAME_ANCESTORS} 个来源")

    normalized: list[str] = []
    seen: set[str] = set()
    for item in origins:
        origin = normalize_frame_ancestor_origin(item)
        if origin not in seen:
            seen.add(origin)
            normalized.append(origin)
    if not normalized:
        raise ValueError("启用受控嵌入（allow_embed=true）时必须至少配置 1 个合法 HTTPS 来源")
    return normalized


def normalize_request_origin(raw: str | None) -> str | None:
    """将请求头中的 Origin 或 Referer 归一化为 `scheme://host[:port]`（用于白名单比对与台账留存）。

    - 缺失或纯空白返回 None；
    - 沙箱不透明来源 `null` 保留为 `"null"`，便于嵌入白名单显式拦截；
    - 合法 http/https URL 剥离路径、查询与片段后规范化（默认端口省略），截断至 255 字符内。
    """
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    if stripped.lower() == "null":
        return "null"
    if _has_control_or_whitespace(stripped):
        return "invalid-origin"
    try:
        parsed = urlsplit(stripped)
        scheme = (parsed.scheme or "").lower()
        hostname = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return "invalid-origin"

    if scheme not in {"http", "https"} or not hostname:
        return "invalid-origin"
    if (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        origin = f"{scheme}://{hostname}"
    elif port is not None:
        origin = f"{scheme}://{hostname}:{port}"
    else:
        origin = f"{scheme}://{hostname}"
    return origin[:_MAX_REFERER_ORIGIN_LEN]


class CreateShareLinkRequest(Strict):
    """创建外部只读分享链接或受控 iframe 嵌入凭证请求。"""

    target_kind: AnalysisShareTargetKind = Field(
        description="分享目标类型：仅允许 report_snapshot（静态报告快照）或 dashboard（仪表盘）"
    )
    target_id: UUID = Field(description="目标分析报告编号或仪表盘编号")
    target_version: int | None = Field(
        default=None,
        ge=1,
        strict=True,
        description="目标版本号：静态报告快照可选指定发布版本（留空默认最新已发布版本）；仪表盘自动绑定当前版本",
    )
    title: Annotated[str, Field(max_length=120)] | None = Field(
        default=None,
        description="可选外链展示标题（留空默认采用目标报告快照或仪表盘标题）",
    )
    expires_at: datetime = Field(
        description="外链强制过期时间（必须带时区且晚于当前时间，不得超过租户最长有效天数上限）"
    )
    max_views: int | None = Field(
        default=None,
        ge=1,
        le=1_000_000,
        strict=True,
        description="可选最大访问次数上限（留空表示不限次数，仅受有效期与撤销控制）",
    )
    allow_embed: bool = Field(
        default=False,
        description="是否允许受控 iframe 嵌入（须租户显式开启 embed 且配置 HTTPS frame_ancestors 白名单）",
    )
    frame_ancestors: list[str] = Field(
        default_factory=list,
        max_length=_MAX_FRAME_ANCESTORS,
        description="受控 iframe 嵌入允许的 HTTPS 来源域名白名单（allow_embed=true 时必填 1–10 条）",
    )

    @field_validator("title", mode="before")
    @classmethod
    def _clean_title(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @field_validator("expires_at")
    @classmethod
    def _require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("外链过期时间 expires_at 必须携带时区信息")
        return value

    @model_validator(mode="after")
    def _validate_embed_policy(self) -> Self:
        self.frame_ancestors = normalize_frame_ancestors(
            allow_embed=self.allow_embed,
            origins=self.frame_ancestors,
        )
        return self


class RevokeShareLinkRequest(Strict):
    """即时撤销外部只读分享链接请求（只撤销不物理删除，保留访问日志）。"""

    reason: Annotated[str, Field(max_length=200)] | None = Field(
        default=None,
        description="可选撤销原因说明（写入审计与外链状态）",
    )

    @field_validator("reason", mode="before")
    @classmethod
    def _clean_reason(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class ShareLinkItem(Strict):
    """外部分享链接管理条目（严禁包含明文令牌或 token_hash）。"""

    id: UUID
    project_id: UUID | None = None
    target_kind: AnalysisShareTargetKind
    target_id: UUID
    target_version: int = Field(ge=1)
    title: str
    token_prefix: str
    allow_embed: bool
    frame_ancestors: list[str] = Field(default_factory=list)
    max_views: int | None = None
    view_count: int = Field(ge=0)
    expires_at: datetime
    revoked_at: datetime | None = None
    revoke_reason: str | None = None
    is_active: bool
    status: ShareLinkStatus
    creator_employee_id: UUID
    last_accessed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class CreateShareLinkResponse(Strict):
    """创建外部分享链接响应：明文 share_token 仅在创建当下返回一次，后续列表永不回显。"""

    item: ShareLinkItem
    share_token: str
    public_path: str
    api_path: str


class ShareLinkListResponse(Strict):
    """外部分享链接管理列表与当前租户分享策略生效状态。"""

    items: list[ShareLinkItem]
    sharing_enabled: bool
    embed_enabled: bool
    max_ttl_days: int = Field(ge=1)


class ShareLinkAccessLogItem(Strict):
    """单条外链公开访问或拒绝台账（零明文令牌、零明文 IP、零业务行）。"""

    id: UUID
    share_link_id: UUID
    outcome: AnalysisShareAccessOutcome
    denied_reason: str | None = None
    is_embed: bool
    client_ip_hash: str | None = None
    referer_origin: str | None = None
    accessed_at: datetime


class ShareLinkAccessLogListResponse(Strict):
    """指定外链最近访问台账响应（按时间倒序最多 200 条）。"""

    items: list[ShareLinkAccessLogItem]


class PublicShareReportBlock(Strict):
    """公开只读静态报告块（剥离全部内部账号/画布/数据集编号、SQL、代码与连接信息）。"""

    block_id: str
    block_type: str
    title: str | None = None
    status: PublicDeliverableBlockStatus
    content: str | None = None
    image_file_id: UUID | None = None
    image_alt: str | None = None
    image_caption: str | None = None
    conclusion_category: str | None = None
    evidence_note: str | None = None
    columns: dict[str, str] = Field(default_factory=dict)
    rows: list[dict[str, JsonValue]] = Field(default_factory=list)
    row_count: int = Field(default=0, ge=0)
    suppressed: bool = False
    metric_definition: dict[str, JsonValue] = Field(default_factory=dict)
    chart_config: dict[str, JsonValue] = Field(default_factory=dict)
    message: str | None = None


class PublicShareDashboardWidget(Strict):
    """公开只读仪表盘组件（剥离全部内部账号/画布/数据集编号、SQL、代码与连接信息）。"""

    widget_id: str
    title: str
    widget_type: str
    status: PublicDeliverableBlockStatus
    columns: dict[str, str] = Field(default_factory=dict)
    rows: list[dict[str, JsonValue]] = Field(default_factory=list)
    row_count: int = Field(default=0, ge=0)
    truncated: bool = False
    suppressed: bool = False
    metric_summary: dict[str, dict[str, str | int]] = Field(default_factory=dict)
    text_content: str | None = None
    chart_config: dict[str, JsonValue] = Field(default_factory=dict)
    position: dict[str, int] = Field(default_factory=dict)
    message: str | None = None


class PublicShareInlineImage(Strict):
    """公开静态报告快照经权限、计次与 SHA-256 核验后的有界内联图片负载（绝不新增未签定公开图片端点）。"""

    content_type: Literal["image/png", "image/jpeg", "image/webp", "image/gif"]
    data_base64: str = Field(min_length=4)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=1)


class PublicAnalysisShareResponse(Strict):
    """公开只读分析成果响应：仅返回已授权脱敏/保护后的静态报告快照或仪表盘只读视图。"""

    share_link_id: UUID
    tenant_code: str
    target_kind: AnalysisShareTargetKind
    title: str
    target_version: int = Field(ge=1)
    allow_embed: bool
    expires_at: datetime
    view_count: int = Field(ge=1)
    max_views: int | None = None
    generated_at: datetime
    provenance_summary: dict[str, JsonValue] = Field(default_factory=dict)
    report_content_json: dict[str, Any] | None = None
    brand_style: dict[str, JsonValue] | None = None
    inline_images: dict[str, PublicShareInlineImage] = Field(default_factory=dict)
    report_blocks: list[PublicShareReportBlock] = Field(default_factory=list)
    dashboard_widgets: list[PublicShareDashboardWidget] = Field(default_factory=list)


class InternalShareEntryInput(Strict):
    """单条分析资产内部分享配置入参（仅控制资产本身能力，绝不转授底层数据访问权）。"""

    grantee_type: AnalysisShareGranteeType
    grantee_id: UUID
    include_descendants: bool = False
    can_view: bool = True
    can_interact: bool = False
    can_run: bool = False
    can_edit: bool = False
    can_export: bool = False
    can_reshare: bool = False

    @model_validator(mode="after")
    def _validate_entry(self) -> Self:
        if not self.can_view:
            raise ValueError("内部分享条目必须开启查看（can_view）权限")
        if self.grantee_type is not AnalysisShareGranteeType.DEPARTMENT:
            self.include_descendants = False
        return self


class InternalShareEntryItem(Strict):
    """单条已生效分析资产内部分享记录展示。"""

    id: UUID
    grantee_type: AnalysisShareGranteeType
    grantee_id: UUID
    display_name: str
    include_descendants: bool = False
    can_view: bool = True
    can_interact: bool = False
    can_run: bool = False
    can_edit: bool = False
    can_export: bool = False
    can_reshare: bool = False
    granted_by_employee_id: UUID
    granted_by_display_name: str
    granted_at: datetime
    updated_at: datetime
    can_modify: bool = True


class InternalShareCapabilitiesView(Strict):
    """当前操作者对该分析资产的有效能力上限（用于前端禁用超出自身上限的再分享开关）。"""

    can_view: bool
    can_interact: bool
    can_run: bool
    can_edit: bool
    can_export: bool
    can_reshare: bool
    is_owner: bool
    via_manage_permission: bool
    can_manage_all_entries: bool


class InternalShareListResponse(Strict):
    """分析资产内部分享清单响应。"""

    asset_type: AnalysisShareAssetType
    asset_id: UUID
    asset_name: str
    asset_version: int = Field(ge=1)
    my_capabilities: InternalShareCapabilitiesView
    items: list[InternalShareEntryItem] = Field(default_factory=list)


class ReplaceInternalSharesRequest(Strict):
    """整体替换分析资产内部分享集合请求（带乐观锁版本号；非所有者再分享者受严格反提权约束）。"""

    expected_version: int = Field(ge=1, strict=True)
    items: list[InternalShareEntryInput] = Field(default_factory=list, max_length=200)


__all__ = [
    "AnalysisShareAccessOutcome",
    "AnalysisShareAssetType",
    "AnalysisShareGranteeType",
    "AnalysisShareTargetKind",
    "CreateShareLinkRequest",
    "CreateShareLinkResponse",
    "InternalShareCapabilitiesView",
    "InternalShareEntryInput",
    "InternalShareEntryItem",
    "InternalShareListResponse",
    "PublicAnalysisShareResponse",
    "PublicDeliverableBlockStatus",
    "PublicShareDashboardWidget",
    "PublicShareReportBlock",
    "ReplaceInternalSharesRequest",
    "RevokeShareLinkRequest",
    "ShareLinkAccessLogItem",
    "ShareLinkAccessLogListResponse",
    "ShareLinkItem",
    "ShareLinkListResponse",
    "ShareLinkStatus",
    "normalize_frame_ancestor_origin",
    "normalize_frame_ancestors",
    "normalize_request_origin",
]
