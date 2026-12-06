"""核准 AI 供应商目录、出网同源白名单与 httpx2 出网防 SSRF 传输层（ADR 0010 / #121 / #122）。

不注册为 AI 工具：核准供应商与出网守卫属于安全基础设施原语，严禁开放给 AI 智能体调用。
"""

import ipaddress
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final
from urllib.parse import urlsplit
from uuid import UUID

import httpx2 as httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.core.settings import AppEnv
from app.db.ai_enums import AiProviderCode
from app.db.platform.ai import AiProvider

_WHITESPACE_OR_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\s\x00-\x1f\x7f]")
_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_DEV_BASE_URL_LEN: Final[int] = 255


@dataclass(frozen=True, slots=True)
class ApprovedProviderSpec:
    """核准供应商静态元数据（正式地址唯一来源，禁止入库修改）。"""

    code: AiProviderCode
    name: str
    fixed_base_url: str | None
    dev_only: bool = False


# 核准供应商清单唯一来源（ADR 0010 / ADR 0014 §7.1）
APPROVED_PROVIDERS: Final[Mapping[AiProviderCode, ApprovedProviderSpec]] = MappingProxyType(
    {
        AiProviderCode.DEEPSEEK: ApprovedProviderSpec(
            code=AiProviderCode.DEEPSEEK,
            name="DeepSeek（官方）",
            fixed_base_url="https://api.deepseek.com",
            dev_only=False,
        ),
        AiProviderCode.DASHSCOPE_CN: ApprovedProviderSpec(
            code=AiProviderCode.DASHSCOPE_CN,
            name="阿里云百炼 DashScope（中国内地站）",
            fixed_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            dev_only=False,
        ),
        AiProviderCode.DEV_LOCAL: ApprovedProviderSpec(
            code=AiProviderCode.DEV_LOCAL,
            name="开发测试用模型",
            fixed_base_url=None,
            dev_only=True,
        ),
    }
)


class EgressGuardBlockedError(httpx.ConnectError):
    """请求目标主机不在核准出网白名单内时抛出的防 SSRF 拦截异常。"""


def build_provider_key_aad(provider_code: AiProviderCode, *, tenant_id: UUID | None = None) -> bytes:
    """构造 AI 供应商密钥的 AES-GCM 附加认证数据（AAD），防止平台与租户密文跨位置挪用。"""
    if tenant_id is None:
        return f"ai_platform_key/{provider_code.value}".encode()
    return f"ai_tenant_key/{tenant_id}/{provider_code.value}".encode()


def _is_loopback_host(hostname: str) -> bool:
    host_lower = hostname.lower().rstrip(".")
    if host_lower in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host_lower).is_loopback
    except ValueError:
        return False


def _normalize_origin(raw_url: str) -> tuple[str, str, int]:
    """解析规范 URL 为 (scheme, host_lower, port) 三元组。"""
    parsed = urlsplit(raw_url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        raise ValueError("URL 缺少有效协议或主机名")
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host, port)


def validate_dev_base_url(raw_url: str, *, field_loc: tuple[str, ...] = ("body", "dev_base_url")) -> str:
    """校验 dev_local 接口地址：仅允许 https:// 任意有效主机，或 http:// 回环主机（127.0.0.1/localhost/::1）。"""

    def _reject(msg: str) -> AppError:
        return AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail={"fields": [{"loc": list(field_loc), "code": "ai_dev_base_url_invalid", "message": msg}]},
        )

    if not isinstance(raw_url, str):
        raise _reject("开发测试模型接口地址必须为字符串")
    cleaned = raw_url.strip()
    if not cleaned or len(cleaned) > _MAX_DEV_BASE_URL_LEN:
        raise _reject(f"开发测试模型接口地址不能为空且长度不能超过 {_MAX_DEV_BASE_URL_LEN} 个字符")
    if _WHITESPACE_OR_CTRL_RE.search(cleaned):
        raise _reject("开发测试模型接口地址不能包含空白或控制字符")

    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        raise _reject("开发测试模型接口地址格式无效") from None

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"https", "http"}:
        raise _reject("开发测试模型接口地址仅支持 https:// 或回环 http:// 协议")
    if parsed.username is not None or parsed.password is not None:
        raise _reject("开发测试模型接口地址不得包含认证用户信息")
    if parsed.query or parsed.fragment:
        raise _reject("开发测试模型接口地址不得包含查询参数或锚点")

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise _reject("开发测试模型接口地址缺少有效主机名")
    try:
        port = parsed.port
    except ValueError:
        raise _reject("开发测试模型接口地址端口无效") from None
    if port is not None and not (1 <= port <= 65535):
        raise _reject("开发测试模型接口地址端口超出有效范围")

    if scheme == "http" and not _is_loopback_host(hostname):
        raise _reject("开发测试模型接口地址使用 http:// 时仅允许回环主机（127.0.0.1 / localhost / ::1）")

    return cleaned.rstrip("/")


def approved_egress_hosts(
    *,
    dev_base_url: str | None = None,
    app_env: AppEnv | None = None,
) -> tuple[str, ...]:
    """返回核准供应商出网主机白名单（与部署出网配置同源，供 S7A Nginx 模板消费）。"""
    hosts: set[str] = set()
    for spec in APPROVED_PROVIDERS.values():
        if spec.fixed_base_url is not None:
            _, host, _ = _normalize_origin(spec.fixed_base_url)
            hosts.add(host)
    if app_env is AppEnv.DEVELOPMENT and dev_base_url:
        normalized = validate_dev_base_url(dev_base_url)
        _, dev_host, _ = _normalize_origin(normalized)
        hosts.add(dev_host)
    return tuple(sorted(hosts))


def resolve_provider_base_url(
    provider_code: AiProviderCode,
    *,
    dev_base_url: str | None = None,
    app_env: AppEnv,
) -> str:
    """解析供应商实际请求地址；正式供应商只读代码常量，dev_local 仅限开发环境。"""
    spec = APPROVED_PROVIDERS.get(provider_code)
    if spec is None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "不支持的 AI 供应商代码",
            detail={
                "fields": [
                    {
                        "loc": ["path", "provider_code"],
                        "code": "ai_provider_not_approved",
                        "message": "不支持的 AI 供应商代码",
                    }
                ]
            },
        )
    if spec.dev_only:
        if app_env is not AppEnv.DEVELOPMENT:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "非开发环境禁止使用开发测试用模型（dev_local）",
                detail={
                    "fields": [
                        {
                            "loc": ["path", "provider_code"],
                            "code": "ai_dev_provider_forbidden",
                            "message": "非开发环境禁止使用开发测试用模型（dev_local）",
                        }
                    ]
                },
            )
        if not dev_base_url:
            raise AppError(
                ErrorCode.AI_UNAVAILABLE,
                "开发测试用模型未配置接口地址",
                detail={"reason": "provider_disabled"},
            )
        return validate_dev_base_url(dev_base_url)
    assert spec.fixed_base_url is not None
    return spec.fixed_base_url


class EgressGuardTransport(httpx.AsyncBaseTransport):
    """httpx2 异步传输层出网守卫：拒绝任何不在核准源集合内的主机/协议/端口请求（防 SSRF）。"""

    def __init__(
        self,
        *,
        allowed_urls: Iterable[str],
        inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        origins: set[tuple[str, str, int]] = set()
        for url in allowed_urls:
            origins.add(_normalize_origin(url))
        if not origins:
            raise ValueError("EgressGuardTransport 至少需要一个允许的出网地址")
        self._allowed_origins: frozenset[tuple[str, str, int]] = frozenset(origins)
        self._inner: httpx.AsyncBaseTransport = inner if inner is not None else httpx.AsyncHTTPTransport()

    @property
    def allowed_origins(self) -> frozenset[tuple[str, str, int]]:
        return self._allowed_origins

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        scheme = request.url.scheme.lower()
        host = (request.url.host or "").lower()
        port = request.url.port
        if port is None:
            port = 443 if scheme == "https" else 80
        if (scheme, host, port) not in self._allowed_origins:
            raise EgressGuardBlockedError(
                f"出网守卫已拦截未核准的外部目标：{scheme}://{host}:{port}",
                request=request,
            )
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def create_guarded_httpx_client(
    *,
    allowed_urls: Iterable[str],
    read_timeout_seconds: float,
    connect_timeout_seconds: float = 5.0,
    inner_transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """构造带出网守卫且禁止跟随重定向的 httpx2.AsyncClient。"""
    transport = EgressGuardTransport(allowed_urls=allowed_urls, inner=inner_transport)
    timeout = httpx.Timeout(
        connect=connect_timeout_seconds,
        read=read_timeout_seconds,
        write=30.0,
        pool=10.0,
    )
    return httpx.AsyncClient(
        transport=transport,
        timeout=timeout,
        follow_redirects=False,
    )


async def verify_ai_startup_safety(
    platform_session: AsyncSession,
    *,
    app_env: AppEnv,
) -> None:
    """应用启动安全检查：非开发环境若发现平台库启用了 dev_local 供应商，立即中文报错退出（Fail-Fast）。"""
    if app_env is AppEnv.DEVELOPMENT:
        return
    dev_enabled = await platform_session.scalar(
        select(AiProvider.provider_code).where(
            AiProvider.provider_code == AiProviderCode.DEV_LOCAL,
            AiProvider.enabled.is_(True),
        )
    )
    if dev_enabled is not None:
        raise RuntimeError(
            f"当前运行环境为 {app_env.value}，检测到平台库启用了开发测试用模型（dev_local），"
            "非开发环境严禁启用 dev_local，请停用后再启动应用"
        )


__all__ = [
    "APPROVED_PROVIDERS",
    "ApprovedProviderSpec",
    "EgressGuardBlockedError",
    "EgressGuardTransport",
    "approved_egress_hosts",
    "build_provider_key_aad",
    "create_guarded_httpx_client",
    "resolve_provider_base_url",
    "validate_dev_base_url",
    "verify_ai_startup_safety",
]
