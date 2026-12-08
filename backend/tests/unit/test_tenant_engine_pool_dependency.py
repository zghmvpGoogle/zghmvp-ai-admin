"""请求依赖 get_tenant_engine_pool：应用未初始化共享租户库引擎池时直接报错，不临时新建。"""

from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.requests import Request

from app.core.deps import get_tenant_engine_pool
from app.tenancy.routing import TenantEnginePool


def _request_for(app: FastAPI) -> Request:
    return cast(Request, SimpleNamespace(app=app))


def test_uninitialized_tenant_engine_pool_fails_fast() -> None:
    with pytest.raises(RuntimeError, match="租户库引擎池未初始化"):
        get_tenant_engine_pool(_request_for(FastAPI()))


def test_initialized_tenant_engine_pool_is_returned_as_is() -> None:
    app = FastAPI()
    pool = TenantEnginePool()
    app.state.tenant_engine_pool = pool
    assert get_tenant_engine_pool(_request_for(app)) is pool
