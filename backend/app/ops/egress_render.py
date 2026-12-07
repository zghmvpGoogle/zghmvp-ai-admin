"""出网白名单同源渲染器与漂移校验（ADR 0010 / ADR 0014 §7.1 / #129 / #130）。

唯一真源为 app.ai.providers.approved_egress_hosts()（生产不含 dev_local）。
产出：
1. deploy/egress/allowlist.conf（Nginx stream ssl_preread SNI 白名单映射，非白名单走本地拒绝端口断开）；
2. deploy/compose.yaml 中带起止标记的 x-egress-extra-hosts 片段（web / worker / ops 共享）。
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.ai.providers import approved_egress_hosts

EGRESS_STATIC_IP: Final[str] = "172.30.0.10"
ALLOWLIST_RELATIVE_PATH: Final[Path] = Path("deploy/egress/allowlist.conf")
COMPOSE_RELATIVE_PATH: Final[Path] = Path("deploy/compose.yaml")

_EXTRA_HOSTS_BEGIN_MARKER: Final[str] = "# BEGIN GENERATED EGRESS EXTRA_HOSTS (ops render-egress)"
_EXTRA_HOSTS_END_MARKER: Final[str] = "# END GENERATED EGRESS EXTRA_HOSTS"
_EXTRA_HOSTS_BLOCK_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?P<indent>[ \t]*){re.escape(_EXTRA_HOSTS_BEGIN_MARKER)}\n"
    rf".*?"
    rf"(?P=indent){re.escape(_EXTRA_HOSTS_END_MARKER)}",
    re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class EgressRenderResult:
    """出网白名单生成与漂移校验结果。"""

    hosts: tuple[str, ...]
    allowlist_path: Path
    compose_path: Path
    allowlist_in_sync: bool
    compose_in_sync: bool
    updated_paths: tuple[Path, ...]

    @property
    def in_sync(self) -> bool:
        return self.allowlist_in_sync and self.compose_in_sync


def resolve_production_egress_hosts(hosts: Sequence[str] | None = None) -> tuple[str, ...]:
    """获取生产核准出网主机清单（始终不传 app_env=development，确保 dev_local 永不进入白名单）。"""
    raw_hosts = approved_egress_hosts() if hosts is None else hosts
    normalized = sorted({item.strip().lower() for item in raw_hosts if item.strip()})
    if not normalized:
        raise ValueError("核准出网主机白名单不能为空")
    for host in normalized:
        if any(ch.isspace() or ch in ";{}#/'\"" for ch in host):
            raise ValueError(f"核准出网主机包含非法字符：{host!r}")
    return tuple(normalized)


def render_egress_allowlist(hosts: Sequence[str] | None = None) -> str:
    """生成 deploy/egress/allowlist.conf 文本（Nginx stream SNI 白名单映射）。"""
    resolved = resolve_production_egress_hosts(hosts)
    lines = [
        "# 本文件由 `uv run python -m app.cli ops render-egress` 从 approved_egress_hosts() 自动生成。",
        "# 严禁手工编辑；任何变更须先修订核准供应商目录并重新渲染，CI 将执行 --check 漂移校验。",
        "map $ssl_preread_server_name $egress_upstream {",
        "    default egress_deny;",
        *(f"    {host} {host}:443;" for host in resolved),
        "}",
        "",
    ]
    return "\n".join(lines)


def render_compose_extra_hosts(
    hosts: Sequence[str] | None = None,
    *,
    egress_ip: str = EGRESS_STATIC_IP,
) -> tuple[str, ...]:
    """生成 Compose web / worker / ops 共享的 extra_hosts 条目。"""
    resolved = resolve_production_egress_hosts(hosts)
    return tuple(f"{host}:{egress_ip}" for host in resolved)


def _render_compose_extra_hosts_block(
    hosts: Sequence[str],
    *,
    indent: str,
    egress_ip: str = EGRESS_STATIC_IP,
) -> str:
    entries = render_compose_extra_hosts(hosts, egress_ip=egress_ip)
    lines = [
        f"{indent}{_EXTRA_HOSTS_BEGIN_MARKER}",
        *(f'{indent}- "{entry}"' for entry in entries),
        f"{indent}{_EXTRA_HOSTS_END_MARKER}",
    ]
    return "\n".join(lines)


def _sync_compose_extra_hosts(
    compose_content: str,
    hosts: Sequence[str],
    *,
    egress_ip: str = EGRESS_STATIC_IP,
) -> tuple[str, bool]:
    match = _EXTRA_HOSTS_BLOCK_RE.search(compose_content)
    if match is None:
        raise ValueError(
            "deploy/compose.yaml 缺少出网 extra_hosts 生成标记："
            f"{_EXTRA_HOSTS_BEGIN_MARKER} / {_EXTRA_HOSTS_END_MARKER}"
        )
    indent = match.group("indent")
    expected_block = _render_compose_extra_hosts_block(hosts, indent=indent, egress_ip=egress_ip)
    new_content = compose_content[: match.start()] + expected_block + compose_content[match.end() :]
    return new_content, (new_content == compose_content)


def sync_egress_artifacts(
    repo_root: Path,
    *,
    check_only: bool = False,
    hosts: Sequence[str] | None = None,
    egress_ip: str = EGRESS_STATIC_IP,
) -> EgressRenderResult:
    """渲染或校验 deploy/egress/allowlist.conf 与 deploy/compose.yaml 中的出网白名单片段。"""
    resolved = resolve_production_egress_hosts(hosts)
    allowlist_path = repo_root / ALLOWLIST_RELATIVE_PATH
    compose_path = repo_root / COMPOSE_RELATIVE_PATH

    expected_allowlist = render_egress_allowlist(resolved)
    current_allowlist = allowlist_path.read_text(encoding="utf-8") if allowlist_path.is_file() else None
    allowlist_in_sync = current_allowlist == expected_allowlist

    compose_in_sync = True
    updated_compose_content: str | None = None
    if compose_path.is_file():
        current_compose = compose_path.read_text(encoding="utf-8")
        updated_compose_content, compose_in_sync = _sync_compose_extra_hosts(
            current_compose,
            resolved,
            egress_ip=egress_ip,
        )
    else:
        compose_in_sync = False

    updated: list[Path] = []
    if not check_only:
        if not allowlist_in_sync:
            allowlist_path.parent.mkdir(parents=True, exist_ok=True)
            allowlist_path.write_text(expected_allowlist, encoding="utf-8")
            updated.append(allowlist_path)
            allowlist_in_sync = True
        if not compose_in_sync and updated_compose_content is not None and compose_path.is_file():
            compose_path.write_text(updated_compose_content, encoding="utf-8")
            updated.append(compose_path)
            compose_in_sync = True

    return EgressRenderResult(
        hosts=resolved,
        allowlist_path=allowlist_path,
        compose_path=compose_path,
        allowlist_in_sync=allowlist_in_sync,
        compose_in_sync=compose_in_sync,
        updated_paths=tuple(updated),
    )


__all__ = [
    "ALLOWLIST_RELATIVE_PATH",
    "COMPOSE_RELATIVE_PATH",
    "EGRESS_STATIC_IP",
    "EgressRenderResult",
    "render_compose_extra_hosts",
    "render_egress_allowlist",
    "resolve_production_egress_hosts",
    "sync_egress_artifacts",
]
