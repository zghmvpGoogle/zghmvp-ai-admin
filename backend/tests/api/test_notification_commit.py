"""同一租户会话重复提交、回滚和保存点的实际广播边界。"""

import asyncio
import json
from uuid import UUID

import psycopg
from sqlalchemy.engine import make_url

from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.notifications.notify import EmployeeRecipient, notify
from app.notifications.templates import TemplateCode
from app.tenancy import TenantEnginePool, open_tenant_session
from scripts._pg_admin import to_psycopg_dsn
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def test_notification_commit_boundaries(platform_admin_url: str) -> None:
    async def exercise(url: str) -> None:
        sample = await build_golden_sample(url)
        tenant = sample.tenants["A"]
        employee = sample.accounts["陈静"]
        engine = create_platform_engine(url)
        pool = TenantEnginePool()
        try:
            async with (
                await psycopg.AsyncConnection.connect(to_psycopg_dsn(make_url(url)), autocommit=True) as db,
                create_platform_session_factory(engine)() as platform,
                open_tenant_session(tenant.tenant_id, platform_session=platform, engine_pool=pool) as session,
            ):
                await db.execute("LISTEN sse_event")

                async def send(key: str, *, via_engine: bool = False) -> tuple[UUID, ...]:
                    result = await notify(
                        session,
                        recipients=(
                            EmployeeRecipient(
                                employee_id=employee.employee_ids_by_tenant["A"], account_id=employee.account_id
                            ),
                        ),
                        template=TemplateCode.TASK_SUCCEEDED,
                        variables={"task_title": "提交边界"},
                        dedupe_key=key,
                        tenant_id=tenant.tenant_id,
                        platform_engine=engine if via_engine else None,
                        platform_session=None if via_engine else platform,
                    )
                    return result.created_ids

                async def receive(*expected: UUID) -> None:
                    # 用同一频道上的屏障确认之前的消息已全部取到，避免以 sleep 猜测投递时机。
                    if not expected:
                        await db.execute("NOTIFY sse_event, 'barrier'")
                    seen = []
                    async for incoming in db.notifies(timeout=3, stop_after=max(1, len(expected))):
                        if not expected:
                            assert incoming.payload == "barrier"
                            return
                        envelope = json.loads(incoming.payload)
                        assert envelope["event_type"] == "notification.changed"
                        assert envelope["account_ids"] == [str(employee.account_id)]
                        seen.append(UUID(envelope["data"]["notification_id"]))
                    assert expected
                    assert sorted(seen) == sorted(expected)

                async with session.begin():
                    (first,) = await send("session-first")
                    assert not await send("session-first")
                await receive()
                await platform.commit()
                await receive(first)
                async with session.begin():
                    await send("platform-rollback")
                await platform.rollback()
                await receive()

                async with session.begin_nested():
                    await send("engine-rollback", via_engine=True)
                await session.rollback()
                async with session.begin():
                    (second,) = await send("engine-root", via_engine=True)
                    async with session.begin_nested():
                        (third,) = await send("engine-nested", via_engine=True)
                    savepoint = await session.begin_nested()
                    await send("engine-discard", via_engine=True)
                    await savepoint.rollback()
                    await receive()
                await receive(second, third)
                async with session.begin():
                    assert not await send("engine-nested", via_engine=True)
                await receive()
        finally:
            await pool.dispose_all()
            await engine.dispose()
            await cleanup_golden_sample(sample)

    with temporary_platform_database(platform_admin_url) as (_, url):
        asyncio.run(exercise(url))
