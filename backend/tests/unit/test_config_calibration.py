"""周期校准只移除平台登记已删除且未被并发刷新替换的快照。"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config_store import ConfigStore, TenantConfigSnapshot
from app.db.platform.tenants import Tenant, TenantLifecycleStatus


@pytest.mark.parametrize("condition", ["deleted", "maintenance", "disabled", "unreachable", "reloaded"])
def test_calibration_distinguishes_missing_tenant_from_temporary_failure(condition: str) -> None:
    async def check() -> None:
        store = ConfigStore.create_defaults_store()
        tid = uuid4()
        store._tenant_snapshots[tid] = TenantConfigSnapshot(tenant_id=tid, version=4, plain_overrides={})
        session = MagicMock(spec=AsyncSession)
        session.__aenter__.return_value = session

        async def lookup(model: type[Tenant], identifier: object, *, populate_existing: bool) -> Tenant | None:
            if condition == "unreachable":
                raise OSError("模拟平台库暂时断连")
            if condition == "reloaded":
                store._tenant_snapshots[tid] = TenantConfigSnapshot(tenant_id=tid, version=5, plain_overrides={})
                return None
            if condition == "deleted":
                return None
            status = TenantLifecycleStatus.DISABLED if condition == "disabled" else TenantLifecycleStatus.READY
            return Tenant(id=tid, lifecycle_status=status, schema_revision="prior")

        session.get = AsyncMock(side_effect=lookup)
        with (
            patch.object(store, "sync_platform_if_stale", new=AsyncMock()),
            patch.object(store, "_platform_session_factory", return_value=session),
        ):
            await store._calibrate_all_loaded()
            session.get.assert_awaited_once_with(Tenant, tid, populate_existing=True)
            expected = None if condition == "deleted" else 5 if condition == "reloaded" else 4
            assert store.tenant_version(tid) == expected
            await store._calibrate_all_loaded()
            assert session.get.await_count == (1 if condition == "deleted" else 2)
            assert store.tenant_version(tid) == expected

    asyncio.run(check())
