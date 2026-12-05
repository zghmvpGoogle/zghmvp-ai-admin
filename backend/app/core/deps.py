"""路由层共用依赖注入入口（遵守导入守卫 R3d：业务 router 只导入 app.core/app.auth）。"""

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import Settings
from app.db.platform.session import get_platform_session
from app.tenancy.routing import (
    TenantReadSession,
    TenantWriteSession,
    get_current_tenant_id,
    get_tenant_read_session,
    get_tenant_session,
    get_tenant_write_session,
)


def get_settings(request: Request) -> Settings:
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:
        raise RuntimeError("应用启动配置未初始化，请先启动应用生命周期")
    return settings


PlatformSessionDep = Annotated[AsyncSession, Depends(get_platform_session)]
TenantSessionDep = Annotated[AsyncSession, Depends(get_tenant_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]

__all__ = [
    "PlatformSessionDep",
    "SettingsDep",
    "TenantReadSession",
    "TenantSessionDep",
    "TenantWriteSession",
    "get_current_tenant_id",
    "get_platform_session",
    "get_settings",
    "get_tenant_read_session",
    "get_tenant_session",
    "get_tenant_write_session",
]
