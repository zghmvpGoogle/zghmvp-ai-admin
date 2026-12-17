"""第四阶段 P4-04（#364）多租户公平并发调度、商业套餐分析配额与私有化冷备恢复测试（Q8 / Q54–Q55）。"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.authorization import TenantContext, load_tenant_grants
from app.auth.permissions import PermissionScope, list_permission_codes
from app.core.config_registry import ANALYSIS_PER_TENANT_KEY
from app.core.errors import AppError, ErrorCode
from app.core.request_id import REQUEST_ID_HEADER
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, PlatformAuditLog
from app.db.platform.plans import (
    DEFAULT_AI_MONTHLY_TOKEN_QUOTA,
    DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE,
    DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS,
    DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS,
    DEFAULT_MAX_ANALYSIS_PROJECTS,
    DEFAULT_MAX_ANALYSIS_SCHEDULES,
    DEFAULT_MAX_ANALYSIS_SHARE_LINKS,
    DEFAULT_MAX_CONCURRENT_TASKS,
    DEFAULT_MAX_USERS,
    DEFAULT_STORAGE_QUOTA_GB,
    Plan,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisProject,
    AnalysisProjectStatus,
    AnalysisRun,
    AnalysisSchedule,
    AnalysisScheduleStatus,
    AnalysisScheduleTargetKind,
    AnalysisScheduleTriggerKind,
    AnalysisShareLink,
    AnalysisShareTargetKind,
)
from app.db.tenant.employees import Employee
from app.main import create_app
from app.modules.analysis.phase4_quotas_schemas import (
    QUOTA_KEY_CONCURRENT_RUNS,
    QUOTA_KEY_PROJECTS,
    QUOTA_KEY_SCHEDULES,
    QUOTA_KEY_SHARE_LINKS,
)
from app.modules.analysis.quotas_service import (
    TenantFairnessScheduler,
    compute_effective_tenant_concurrency,
    enforce_analysis_project_quota,
    enforce_analysis_schedule_quota,
    enforce_analysis_share_link_quota,
    get_analysis_quotas_summary,
    get_fairness_scheduler,
    load_tenant_plan_analysis_limits,
)
from app.modules.platform.schemas import CreatedPlatformAdmin
from app.modules.platform.service import create_platform_admin
from app.tenancy import dispose_all_tenant_engines
from app.tenancy.naming import build_tenant_database_url
from scripts.p4_private_deploy_recovery_drill import run_private_deploy_recovery_drill
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _headers(token: str, request_id: str | None = None) -> dict[str, str]:
    result = {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}
    if request_id is not None:
        result[REQUEST_ID_HEADER] = request_id
    return result


def _run_platform_db[T](db_url: str, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async def _runner() -> T:
        engine = create_platform_engine(db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                return await fn(session)
        finally:
            await engine.dispose()

    return asyncio.run(_runner())


def _create_platform_admin_and_enter(
    client: TestClient,
    platform_db_url: str,
    prefix: str,
) -> tuple[CreatedPlatformAdmin, str]:
    suffix = uuid4().hex[:8]
    created = _run_platform_db(
        platform_db_url,
        lambda session: create_platform_admin(
            session,
            username=f"{prefix}_{suffix}",
            display_name="套餐配额测试管理员",
            email=f"{prefix}_{suffix}@example.com",
            os_user="test_ops",
        ),
    )
    init_pw = created.initial_password.get_secret_value()
    new_pw = f"PlanQ55#{uuid4().hex[:6]}!"

    r1 = client.post("/api/v1/session/login", json={"login": created.username, "password": init_pw})
    assert r1.status_code == 200, r1.text
    t1 = str(r1.json()["access_token"])

    r2 = client.post(
        "/api/v1/session/password",
        json={"current_password": init_pw, "new_password": new_pw, "new_password_confirm": new_pw},
        headers=_headers(t1),
    )
    assert r2.status_code == 200, r2.text
    t2 = str(r2.json()["access_token"])

    r3 = client.post("/api/v1/session/platform", headers=_headers(t2))
    assert r3.status_code == 200, r3.text
    return created, str(r3.json()["access_token"])


def _login_tenant(client: TestClient, *, username: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_headers(str(r1.json()["access_token"])),
        json={"tenant_id": str(tenant_id)},
    )
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


# ---------------------------------------------------------------------------
# 一、Q54 多租户公平并发调度器（TenantFairnessScheduler）单元测试
# ---------------------------------------------------------------------------


def test_fairness_scheduler_prevents_tenant_starvation_under_global_saturation(platform_admin_url: str) -> None:
    """高负载租户 A 占满全局并发且更早排队时，低负载租户 B 仍优先获得下一释放槽位（真实 PG18 共享状态）。"""

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):

        async def _scenario() -> None:
            p_engine = create_platform_engine(p_url)
            p_factory = create_platform_session_factory(p_engine)
            scheduler = TenantFairnessScheduler(global_max_concurrent=2)
            tenant_a = uuid4()
            tenant_b = uuid4()

            a1_entered = asyncio.Event()
            a2_entered = asyncio.Event()
            release_a1 = asyncio.Event()
            release_a2 = asyncio.Event()
            release_waiters = asyncio.Event()
            acquired_order: list[str] = []

            async def _hold_slot(
                tag: str,
                tenant_id: UUID,
                entered: asyncio.Event | None,
                release_evt: asyncio.Event,
            ) -> None:
                async with scheduler.slot(
                    tenant_id=tenant_id,
                    tenant_limit=2,
                    timeout_seconds=5.0,
                    platform_engine=p_engine,
                ):
                    acquired_order.append(tag)
                    if entered is not None:
                        entered.set()
                    await release_evt.wait()

            try:
                t_a1 = asyncio.create_task(_hold_slot("A1", tenant_a, a1_entered, release_a1))
                await a1_entered.wait()
                t_a2 = asyncio.create_task(_hold_slot("A2", tenant_a, a2_entered, release_a2))
                await a2_entered.wait()

                # 租户 A 占满 2/2 后先排队 A3，随后租户 B 排队 B1，最后租户 A 再排队 A4
                b1_entered = asyncio.Event()
                t_a3 = asyncio.create_task(_hold_slot("A3", tenant_a, None, release_waiters))
                await asyncio.sleep(0.05)
                t_b1 = asyncio.create_task(_hold_slot("B1", tenant_b, b1_entered, release_waiters))
                await asyncio.sleep(0.05)
                t_a4 = asyncio.create_task(_hold_slot("A4", tenant_a, None, release_waiters))
                await asyncio.sleep(0.05)

                async with p_factory() as p_sess:
                    snap_a = await scheduler.snapshot(p_sess, tenant_id=tenant_a, effective_tenant_limit=2)
                    snap_b = await scheduler.snapshot(p_sess, tenant_id=tenant_b, effective_tenant_limit=2)
                assert snap_a.global_max_concurrent == 2
                assert snap_a.active_total == 2
                assert snap_a.queued_total == 3
                assert snap_a.tenant_active == 2
                assert snap_a.tenant_queued == 2
                assert snap_b.tenant_active == 0
                assert snap_b.tenant_queued == 1

                # 释放 A1：A 仍活跃 1 个，B 活跃 0 个 -> B1 必须先于更早排队的 A3 拿到槽位！
                release_a1.set()
                await asyncio.wait_for(b1_entered.wait(), timeout=2.0)
                assert acquired_order[:3] == ["A1", "A2", "B1"]

                async with p_factory() as p_sess:
                    snap_after = await scheduler.snapshot(p_sess, tenant_id=tenant_b, effective_tenant_limit=2)
                assert snap_after.active_total == 2
                assert snap_after.tenant_active == 1
                assert snap_after.tenant_queued == 0

                release_a2.set()
                release_waiters.set()
                await asyncio.gather(t_a1, t_a2, t_a3, t_b1, t_a4)

                async with p_factory() as p_sess:
                    final_snap = await scheduler.snapshot(p_sess, tenant_id=tenant_a, effective_tenant_limit=2)
                assert final_snap.active_total == 0
                assert final_snap.queued_total == 0
                assert final_snap.tenant_active == 0
            finally:
                await p_engine.dispose()

        asyncio.run(_scenario())


def test_fairness_scheduler_enforces_per_tenant_and_global_limits_and_timeout(platform_admin_url: str) -> None:
    """单租户上限、全局并发上限、排队超时（429 ANALYSIS_TENANT_BUSY）与取消零泄漏严格生效（真实 PG18）。"""

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):

        async def _scenario() -> None:
            p_engine = create_platform_engine(p_url)
            p_factory = create_platform_session_factory(p_engine)
            scheduler = TenantFairnessScheduler(global_max_concurrent=3)
            tenant_a = uuid4()
            tenant_b = uuid4()
            tenant_c = uuid4()

            a1_entered = asyncio.Event()
            b1_entered = asyncio.Event()
            b2_entered = asyncio.Event()
            release_all = asyncio.Event()

            async def _holder(tenant_id: UUID, limit: int, entered: asyncio.Event) -> None:
                async with scheduler.slot(
                    tenant_id=tenant_id,
                    tenant_limit=limit,
                    timeout_seconds=5.0,
                    platform_engine=p_engine,
                ):
                    entered.set()
                    await release_all.wait()

            try:
                # 1) 租户 A 单租户上限 = 1：即使全局还有空位，A 的第 2 个并发请求也必须受限超时报 429
                t_a1 = asyncio.create_task(_holder(tenant_a, 1, a1_entered))
                await a1_entered.wait()

                with pytest.raises(AppError) as exc_a2:
                    async with scheduler.slot(
                        tenant_id=tenant_a,
                        tenant_limit=1,
                        timeout_seconds=0.1,
                        platform_engine=p_engine,
                    ):
                        pass
                assert exc_a2.value.code is ErrorCode.ANALYSIS_TENANT_BUSY
                assert exc_a2.value.status_code == 429

                # timeout_seconds=0 快速失败
                with pytest.raises(AppError) as exc_zero:
                    async with scheduler.slot(
                        tenant_id=tenant_a,
                        tenant_limit=1,
                        timeout_seconds=0.0,
                        platform_engine=p_engine,
                    ):
                        pass
                assert exc_zero.value.code is ErrorCode.ANALYSIS_TENANT_BUSY

                # 2) 租户 B 上限 = 2：立即拿到剩余 2 个全局槽位（全局达到 3/3）
                t_b1 = asyncio.create_task(_holder(tenant_b, 2, b1_entered))
                t_b2 = asyncio.create_task(_holder(tenant_b, 2, b2_entered))
                await asyncio.gather(b1_entered.wait(), b2_entered.wait())

                async with p_factory() as p_sess:
                    snap = await scheduler.snapshot(p_sess, tenant_id=tenant_b, effective_tenant_limit=2)
                assert snap.active_total == 3
                assert snap.tenant_active == 2

                # 3) 租户 C 在全局满载时排队超时报 429，且另起一个排队任务中途取消不泄漏槽位
                with pytest.raises(AppError) as exc_c:
                    async with scheduler.slot(
                        tenant_id=tenant_c,
                        tenant_limit=2,
                        timeout_seconds=0.1,
                        platform_engine=p_engine,
                    ):
                        pass
                assert exc_c.value.code is ErrorCode.ANALYSIS_TENANT_BUSY
                assert exc_c.value.status_code == 429

                async def _cancellable_waiter() -> None:
                    async with scheduler.slot(
                        tenant_id=tenant_c,
                        tenant_limit=2,
                        timeout_seconds=5.0,
                        platform_engine=p_engine,
                    ):
                        await asyncio.sleep(1.0)

                t_cancel = asyncio.create_task(_cancellable_waiter())
                await asyncio.sleep(0.08)
                async with p_factory() as p_sess:
                    q_snap = await scheduler.snapshot(p_sess, tenant_id=tenant_c, effective_tenant_limit=2)
                    assert q_snap.tenant_queued == 1
                t_cancel.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await t_cancel

                release_all.set()
                await asyncio.gather(t_a1, t_b1, t_b2)

                async with p_factory() as p_sess:
                    end_snap = await scheduler.snapshot(p_sess, tenant_id=tenant_c, effective_tenant_limit=2)
                assert end_snap.active_total == 0
                assert end_snap.queued_total == 0
            finally:
                await p_engine.dispose()

        asyncio.run(_scenario())


def test_fairness_scheduler_round_robin_deficit_when_active_counts_equal(platform_admin_url: str) -> None:
    """当多个排队租户当前活跃数相同时，按最久未获调度序号（last_dispatched_seq）公平轮转（真实 PG18）。"""

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):

        async def _scenario() -> None:
            p_engine = create_platform_engine(p_url)
            p_factory = create_platform_session_factory(p_engine)
            scheduler = TenantFairnessScheduler(global_max_concurrent=3)
            tenant_b = uuid4()
            tenant_a = uuid4()
            tenant_c = uuid4()

            b1_ready = asyncio.Event()
            a1_ready = asyncio.Event()
            c1_ready = asyncio.Event()
            release_c1 = asyncio.Event()
            release_rest = asyncio.Event()
            winners: list[str] = []

            async def _run(
                name: str,
                tenant_id: UUID,
                ready: asyncio.Event | None,
                rel: asyncio.Event,
            ) -> None:
                async with scheduler.slot(
                    tenant_id=tenant_id,
                    tenant_limit=2,
                    timeout_seconds=5.0,
                    platform_engine=p_engine,
                ):
                    winners.append(name)
                    if ready is not None:
                        ready.set()
                    await rel.wait()

            try:
                # B 先调度（seq=1），再 A（seq=2），再 C（seq=3）；此时 A/B 活跃数均为 1，但 B 的 dispatched_seq < A
                t_b1 = asyncio.create_task(_run("B1", tenant_b, b1_ready, release_rest))
                await b1_ready.wait()
                t_a1 = asyncio.create_task(_run("A1", tenant_a, a1_ready, release_rest))
                await a1_ready.wait()
                t_c1 = asyncio.create_task(_run("C1", tenant_c, c1_ready, release_c1))
                await c1_ready.wait()

                # A2 比 B2 更早入队，但 B 的 dispatched_seq 更小，释放 C1 时 B2 应优先出队
                b2_ready = asyncio.Event()
                t_a2 = asyncio.create_task(_run("A2", tenant_a, None, release_rest))
                await asyncio.sleep(0.05)
                t_b2 = asyncio.create_task(_run("B2", tenant_b, b2_ready, release_rest))
                await asyncio.sleep(0.05)

                release_c1.set()
                await asyncio.wait_for(b2_ready.wait(), timeout=2.0)
                assert winners[:4] == ["B1", "A1", "C1", "B2"]

                release_rest.set()
                await asyncio.gather(t_b1, t_a1, t_c1, t_a2, t_b2)
                async with p_factory() as p_sess:
                    a_snap = await scheduler.snapshot(p_sess, tenant_id=tenant_a, effective_tenant_limit=2)
                    assert a_snap.active_total == 0
            finally:
                await p_engine.dispose()

        asyncio.run(_scenario())


# ---------------------------------------------------------------------------
# 二、quotas_service.py 直连真实 PG18 强一致配额守卫与汇总验证
# ---------------------------------------------------------------------------


def test_quotas_service_guards_and_fairness_summary_real_pg(platform_admin_url: str) -> None:
    """在真实 PG18 上直测套餐分析配额读取、并发取较小值、三项事务咨询锁配额守卫与概览汇总。"""
    assert compute_effective_tenant_concurrency(plan_limit=2, config_limit=6) == 2
    assert compute_effective_tenant_concurrency(plan_limit=10, config_limit=3) == 3
    assert compute_effective_tenant_concurrency(plan_limit=0, config_limit=6) == 1

    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        tenant_a = sample.tenants["A"]
        tenant_a_url = build_tenant_database_url(p_url, tenant_a.database_name).render_as_string(hide_password=False)

        async def _verify() -> None:
            p_engine = create_platform_engine(p_url)
            t_engine = create_async_engine(tenant_a_url, poolclass=NullPool)
            p_factory = create_platform_session_factory(p_engine)
            t_factory = async_sessionmaker(t_engine, expire_on_commit=False)
            now = datetime.now(UTC)
            scheduler = get_fairness_scheduler()
            scheduler.reset(global_max_concurrent=16)

            try:
                # 1) 不存在的租户 Fail-Fast 抛 TENANT_UNAVAILABLE
                async with p_factory() as p_sess:
                    with pytest.raises(AppError) as missing_exc:
                        await load_tenant_plan_analysis_limits(p_sess, uuid4())
                    assert missing_exc.value.code is ErrorCode.TENANT_UNAVAILABLE

                    # 调整黄金样表套餐的 Q55 配额用于边界验证
                    plan = await p_sess.get(Plan, sample.plan_id)
                    assert plan is not None
                    plan.max_analysis_projects = 1
                    plan.max_analysis_concurrent_runs = 2
                    plan.max_analysis_schedules = 1
                    plan.max_analysis_share_links = 1
                    plan.analysis_history_retention_days = 120
                    await p_sess.commit()

                    limits = await load_tenant_plan_analysis_limits(p_sess, tenant_a.tenant_id)
                    assert limits.max_analysis_projects == 1
                    assert limits.max_analysis_concurrent_runs == 2
                    assert limits.max_analysis_schedules == 1
                    assert limits.max_analysis_share_links == 1
                    assert limits.analysis_history_retention_days == 120

                # 2) 项目配额：活跃计数、超限拦、归档释放名额
                async with p_factory() as p_sess, t_factory() as t_sess:
                    admin_emp = (
                        await t_sess.execute(
                            select(Employee).where(Employee.account_id == tenant_a.initial_admin_account_id)
                        )
                    ).scalar_one()

                    await enforce_analysis_project_quota(t_sess, p_sess, tenant_a.tenant_id)
                    proj1 = AnalysisProject(
                        id=uuid4(),
                        name="活跃项目1",
                        owner_employee_id=admin_emp.id,
                        status=AnalysisProjectStatus.ACTIVE.value,
                    )
                    t_sess.add(proj1)
                    await t_sess.flush()

                    with pytest.raises(AppError) as proj_exc:
                        await enforce_analysis_project_quota(t_sess, p_sess, tenant_a.tenant_id)
                    assert proj_exc.value.code is ErrorCode.PLAN_LIMIT_EXCEEDED
                    assert proj_exc.value.status_code == 403
                    assert proj_exc.value.detail == {
                        "quota_key": QUOTA_KEY_PROJECTS,
                        "used": 1,
                        "limit": 1,
                    }

                    # 归档项目释放配额
                    proj1.status = AnalysisProjectStatus.ARCHIVED.value
                    await t_sess.flush()
                    await enforce_analysis_project_quota(t_sess, p_sess, tenant_a.tenant_id)

                    # 重新建一个活跃项目用于后续 summary 核验
                    proj2 = AnalysisProject(
                        id=uuid4(),
                        name="活跃项目2",
                        owner_employee_id=admin_emp.id,
                        status=AnalysisProjectStatus.ACTIVE.value,
                    )
                    t_sess.add(proj2)
                    await t_sess.flush()

                    # 3) 调度配额：活跃计数、超限拦、暂停释放名额
                    ds = AnalysisDataset(
                        id=uuid4(),
                        name="配额测部门集",
                        owner_employee_id=admin_emp.id,
                        project_id=proj2.id,
                        definition={"kind": "departments"},
                        version=1,
                    )
                    t_sess.add(ds)
                    await t_sess.flush()
                    cv = AnalysisCanvas(
                        id=uuid4(),
                        name="配额测画布",
                        created_by=admin_emp.id,
                        project_id=proj2.id,
                        definition={"schema_version": 2, "nodes": [], "edges": []},
                        is_recipe=False,
                        parameters=[],
                        confirmations={},
                        python_provenance={},
                        version=1,
                    )
                    t_sess.add(cv)
                    await t_sess.flush()

                    await enforce_analysis_schedule_quota(t_sess, p_sess, tenant_a.tenant_id)
                    sched1 = AnalysisSchedule(
                        id=uuid4(),
                        project_id=proj2.id,
                        name="配额调度1",
                        target_kind=AnalysisScheduleTargetKind.CANVAS_RUN.value,
                        canvas_id=cv.id,
                        trigger_kind=AnalysisScheduleTriggerKind.CRON.value,
                        cron_expr="0 8 * * *",
                        timezone="Asia/Shanghai",
                        status=AnalysisScheduleStatus.ACTIVE.value,
                        owner_account_id=tenant_a.initial_admin_account_id,
                        owner_employee_id=admin_emp.id,
                    )
                    t_sess.add(sched1)
                    await t_sess.flush()

                    with pytest.raises(AppError) as sched_exc:
                        await enforce_analysis_schedule_quota(t_sess, p_sess, tenant_a.tenant_id)
                    assert sched_exc.value.code is ErrorCode.PLAN_LIMIT_EXCEEDED
                    assert sched_exc.value.detail == {
                        "quota_key": QUOTA_KEY_SCHEDULES,
                        "used": 1,
                        "limit": 1,
                    }

                    sched1.status = AnalysisScheduleStatus.PAUSED.value
                    await t_sess.flush()
                    await enforce_analysis_schedule_quota(t_sess, p_sess, tenant_a.tenant_id)
                    sched1.status = AnalysisScheduleStatus.ACTIVE.value
                    await t_sess.flush()

                    # 4) 外链配额：仅统计未撤销且未过期，撤销或过期均释放名额
                    await enforce_analysis_share_link_quota(t_sess, p_sess, tenant_a.tenant_id, now=now)
                    active_link = AnalysisShareLink(
                        id=uuid4(),
                        project_id=proj2.id,
                        target_kind=AnalysisShareTargetKind.REPORT_SNAPSHOT.value,
                        target_id=uuid4(),
                        target_version=1,
                        title="有效外链",
                        token_hash=hashlib.sha256(b"active-link-token").hexdigest(),
                        token_prefix="shr_act_01",
                        allow_embed=False,
                        frame_ancestors=[],
                        expires_at=now + timedelta(days=3),
                        creator_account_id=tenant_a.initial_admin_account_id,
                        creator_employee_id=admin_emp.id,
                    )
                    expired_link = AnalysisShareLink(
                        id=uuid4(),
                        project_id=proj2.id,
                        target_kind=AnalysisShareTargetKind.REPORT_SNAPSHOT.value,
                        target_id=uuid4(),
                        target_version=1,
                        title="已过期外链",
                        token_hash=hashlib.sha256(b"expired-link-token").hexdigest(),
                        token_prefix="shr_exp_01",
                        allow_embed=False,
                        frame_ancestors=[],
                        expires_at=now - timedelta(minutes=5),
                        creator_account_id=tenant_a.initial_admin_account_id,
                        creator_employee_id=admin_emp.id,
                    )
                    revoked_link = AnalysisShareLink(
                        id=uuid4(),
                        project_id=proj2.id,
                        target_kind=AnalysisShareTargetKind.REPORT_SNAPSHOT.value,
                        target_id=uuid4(),
                        target_version=1,
                        title="已撤销外链",
                        token_hash=hashlib.sha256(b"revoked-link-token").hexdigest(),
                        token_prefix="shr_rev_01",
                        allow_embed=False,
                        frame_ancestors=[],
                        expires_at=now + timedelta(days=3),
                        revoked_at=now - timedelta(minutes=1),
                        revoked_by_employee_id=admin_emp.id,
                        creator_account_id=tenant_a.initial_admin_account_id,
                        creator_employee_id=admin_emp.id,
                    )
                    t_sess.add_all([active_link, expired_link, revoked_link])
                    await t_sess.flush()

                    with pytest.raises(AppError) as link_exc:
                        await enforce_analysis_share_link_quota(t_sess, p_sess, tenant_a.tenant_id, now=now)
                    assert link_exc.value.code is ErrorCode.PLAN_LIMIT_EXCEEDED
                    assert link_exc.value.detail == {
                        "quota_key": QUOTA_KEY_SHARE_LINKS,
                        "used": 1,
                        "limit": 1,
                    }
                    await t_sess.commit()

                # 5) 套餐 max_analysis_schedules = 0 时任何调度都被拦截
                async with p_factory() as p_sess:
                    plan = await p_sess.get(Plan, sample.plan_id)
                    assert plan is not None
                    plan.max_analysis_schedules = 0
                    await p_sess.commit()

                async with p_factory() as p_sess, t_factory() as t_sess:
                    with pytest.raises(AppError) as zero_sched_exc:
                        await enforce_analysis_schedule_quota(t_sess, p_sess, tenant_a.tenant_id)
                    assert zero_sched_exc.value.code is ErrorCode.PLAN_LIMIT_EXCEEDED
                    assert zero_sched_exc.value.detail == {
                        "quota_key": QUOTA_KEY_SCHEDULES,
                        "used": 1,
                        "limit": 0,
                    }

                # 恢复 max_analysis_schedules = 2 后测试 get_analysis_quotas_summary
                async with p_factory() as p_sess:
                    plan = await p_sess.get(Plan, sample.plan_id)
                    assert plan is not None
                    plan.max_analysis_schedules = 2
                    await p_sess.commit()

                async with p_factory() as p_sess, t_factory() as t_sess:
                    admin_emp_id = (
                        await t_sess.execute(
                            select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                        )
                    ).scalar_one()
                    all_tenant_perms = frozenset(list_permission_codes(scope=PermissionScope.TENANT))
                    grants = await load_tenant_grants(
                        t_sess,
                        tenant_id=tenant_a.tenant_id,
                        employee_id=admin_emp_id,
                        plan_permissions=all_tenant_perms,
                        now=now,
                    )
                    await t_sess.rollback()

                    support_ctx = TenantContext(
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=tenant_a.initial_admin_account_id,
                        employee_id=admin_emp_id,
                        session_id=uuid4(),
                        session_version=1,
                        plan_permissions=all_tenant_perms,
                        request_id="req-support-blocked",
                        grants=grants,
                        support_grant_id=uuid4(),
                    )
                    with pytest.raises(AppError) as support_exc:
                        await get_analysis_quotas_summary(support_ctx, t_sess, p_sess, now=now)
                    assert support_exc.value.code is ErrorCode.PERMISSION_DENIED

                    member_ctx = TenantContext(
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=tenant_a.initial_admin_account_id,
                        employee_id=admin_emp_id,
                        session_id=uuid4(),
                        session_version=1,
                        plan_permissions=all_tenant_perms,
                        request_id="req-member-summary",
                        grants=grants,
                    )
                    summary = await get_analysis_quotas_summary(member_ctx, t_sess, p_sess, now=now)
                    assert summary.max_analysis_projects == 1
                    assert summary.max_analysis_concurrent_runs == 2
                    assert summary.effective_concurrent_runs_limit == 2
                    assert summary.max_analysis_schedules == 2
                    assert summary.max_analysis_share_links == 1
                    assert summary.analysis_history_retention_days == 120
                    assert summary.external_sharing_enabled is False
                    assert summary.external_embed_enabled is False
                    by_key = {item.key: item for item in summary.items}
                    assert set(by_key) == {
                        QUOTA_KEY_PROJECTS,
                        QUOTA_KEY_CONCURRENT_RUNS,
                        QUOTA_KEY_SCHEDULES,
                        QUOTA_KEY_SHARE_LINKS,
                    }
                    assert by_key[QUOTA_KEY_PROJECTS].used == 1
                    assert by_key[QUOTA_KEY_PROJECTS].remaining == 0
                    assert by_key[QUOTA_KEY_PROJECTS].exceeded is True
                    assert by_key[QUOTA_KEY_SCHEDULES].used == 1
                    assert by_key[QUOTA_KEY_SCHEDULES].remaining == 1
                    assert by_key[QUOTA_KEY_SCHEDULES].exceeded is False
                    assert by_key[QUOTA_KEY_SHARE_LINKS].used == 1
                    assert by_key[QUOTA_KEY_SHARE_LINKS].remaining == 0
                    assert by_key[QUOTA_KEY_SHARE_LINKS].exceeded is True
                    assert summary.fairness.effective_tenant_limit == 2
                    assert summary.fairness.global_max_concurrent == 16
            finally:
                scheduler.reset()
                await t_engine.dispose()
                await p_engine.dispose()

        try:
            asyncio.run(_verify())
        finally:
            asyncio.run(cleanup_golden_sample(sample))
            asyncio.run(dispose_all_tenant_engines())


# ---------------------------------------------------------------------------
# 三、Q8 真实 PG18 私有化部署多租户隔离与冷备恢复端到端演练测试
# ---------------------------------------------------------------------------


def test_private_deploy_recovery_drill_end_to_end(platform_admin_url: str) -> None:
    """真实 PG18 私有化部署冷备导出、SHA-256 清单核验、全新恢复、alembic check、零串扰隔离与探针验证。"""
    report = run_private_deploy_recovery_drill(platform_admin_url)

    assert report.all_checks_passed is True
    assert report.pg_server_major == 18
    assert report.cleanup_verified is True
    assert len(report.artifacts) == 3

    roles = {item.role for item in report.artifacts}
    assert roles == {"platform", "tenant_alpha", "tenant_beta"}
    for artifact in report.artifacts:
        assert artifact.size_bytes > 0
        assert len(artifact.sha256) == 64
        assert artifact.checksum_verified is True
        assert artifact.source_alembic_check_passed is True
        assert artifact.restored_alembic_check_passed is True

    assert len(report.table_integrity) > 0
    for tbl in report.table_integrity:
        assert tbl.matched is True, f"表 {tbl.database_role}.{tbl.table_name} 恢复比对不一致"
        assert tbl.source_rows == tbl.restored_rows
        assert tbl.source_rows > 0
        assert tbl.source_digest_sha256 == tbl.restored_digest_sha256

    assert report.isolation.tenant_meta_alpha_matched is True
    assert report.isolation.tenant_meta_beta_matched is True
    assert report.isolation.alpha_sentinel_in_alpha_count > 0
    assert report.isolation.alpha_sentinel_in_beta_count == 0
    assert report.isolation.beta_sentinel_in_beta_count > 0
    assert report.isolation.beta_sentinel_in_alpha_count == 0
    assert report.isolation.cross_tenant_zero_leakage is True

    assert report.health_probe.health_status_code == 200
    assert report.health_probe.health_body == {"status": "ok"}
    assert report.health_probe.ready_status_code == 200
    assert report.health_probe.ready_body == {"status": "ok"}
    assert report.health_probe.passed is True


# ---------------------------------------------------------------------------
# 四、API 集成测试（协调方挂载 /tenant/analysis/quotas、扩展 plans 与接线守卫后执行）
# ---------------------------------------------------------------------------


def test_platform_plans_api_q55_analysis_quotas_validation_and_audit(
    platform_admin_url: str,
) -> None:
    """POST/PUT /api/v1/platform/plans 配置与校验 Q55 5 项分析配额，并核验平台审计明细。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            migration_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            admin, token = _create_platform_admin_and_enter(client, p_url, "q55_plan")

            # 1) 不传分析配额 -> 命中 Q55 默认值并写 plan.created 审计
            default_code = f"q55_def_{uuid4().hex[:8]}"
            req_id_1 = f"req-q55-def-{uuid4().hex[:6]}"
            r_def = client.post(
                "/api/v1/platform/plans",
                json={"code": default_code, "name": "Q55 默认套餐"},
                headers=_headers(token, request_id=req_id_1),
            )
            assert r_def.status_code == 201, r_def.text
            def_quotas = r_def.json()["quotas"]
            assert def_quotas == {
                "max_users": DEFAULT_MAX_USERS,
                "storage_quota_gb": DEFAULT_STORAGE_QUOTA_GB,
                "max_concurrent_tasks": DEFAULT_MAX_CONCURRENT_TASKS,
                "ai_monthly_token_quota": DEFAULT_AI_MONTHLY_TOKEN_QUOTA,
                "ai_requests_per_user_per_minute": DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE,
                "max_analysis_projects": DEFAULT_MAX_ANALYSIS_PROJECTS,
                "max_analysis_concurrent_runs": DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS,
                "max_analysis_schedules": DEFAULT_MAX_ANALYSIS_SCHEDULES,
                "max_analysis_share_links": DEFAULT_MAX_ANALYSIS_SHARE_LINKS,
                "analysis_history_retention_days": DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS,
            }

            # 2) 自定义 5 项 Q55 分析配额创建成功并核验审计
            custom_code = f"q55_cus_{uuid4().hex[:8]}"
            r_create = client.post(
                "/api/v1/platform/plans",
                json={
                    "code": custom_code,
                    "name": "Q55 专业套餐",
                    "quotas": {
                        "max_analysis_projects": 15,
                        "max_analysis_concurrent_runs": 3,
                        "max_analysis_schedules": 5,
                        "max_analysis_share_links": 4,
                        "analysis_history_retention_days": 180,
                    },
                },
                headers=_headers(token),
            )
            assert r_create.status_code == 201, r_create.text
            created_plan = r_create.json()
            plan_id = UUID(created_plan["plan_id"])
            assert created_plan["quotas"]["max_analysis_projects"] == 15
            assert created_plan["quotas"]["max_analysis_concurrent_runs"] == 3
            assert created_plan["quotas"]["max_analysis_schedules"] == 5
            assert created_plan["quotas"]["max_analysis_share_links"] == 4
            assert created_plan["quotas"]["analysis_history_retention_days"] == 180

            async def _fetch_audits(sess: AsyncSession) -> list[PlatformAuditLog]:
                return list(
                    (
                        await sess.scalars(
                            select(PlatformAuditLog)
                            .where(PlatformAuditLog.target_id == str(plan_id))
                            .order_by(PlatformAuditLog.occurred_at.asc())
                        )
                    ).all()
                )

            created_audits = _run_platform_db(p_url, _fetch_audits)
            assert len(created_audits) == 1
            assert created_audits[0].action == AuditAction.PLAN_CREATED.value
            assert created_audits[0].actor_type is AuditActorType.ACCOUNT
            assert created_audits[0].actor_account_id == admin.account_id
            assert created_audits[0].outcome is AuditOutcome.ALLOWED
            assert created_audits[0].detail["max_analysis_projects"] == 15
            assert created_audits[0].detail["max_analysis_concurrent_runs"] == 3
            assert created_audits[0].detail["max_analysis_schedules"] == 5
            assert created_audits[0].detail["max_analysis_share_links"] == 4
            assert created_audits[0].detail["analysis_history_retention_days"] == 180

            # 3) 非法范围被 422 VALIDATION_FAILED 拦截
            for invalid_quotas in (
                {"max_analysis_projects": 0},
                {"max_analysis_concurrent_runs": 101},
                {"max_analysis_schedules": -1},
                {"max_analysis_share_links": 1001},
                {"analysis_history_retention_days": 6},
            ):
                r_bad = client.post(
                    "/api/v1/platform/plans",
                    json={"code": f"q55_bad_{uuid4().hex[:6]}", "name": "越界套餐", "quotas": invalid_quotas},
                    headers=_headers(token),
                )
                assert r_bad.status_code == 422, r_bad.text
                assert r_bad.json()["code"] == ErrorCode.VALIDATION_FAILED.value

            # 4) PUT 更新 Q55 5 项分析配额并校验 plan.updated 审计
            r_upd = client.put(
                f"/api/v1/platform/plans/{plan_id}",
                json={
                    "name": "Q55 旗舰套餐",
                    "permission_codes": [],
                    "version": created_plan["version"],
                    "quotas": {
                        "max_users": 300,
                        "storage_quota_gb": 50,
                        "max_concurrent_tasks": 10,
                        "ai_monthly_token_quota": 10_000_000,
                        "ai_requests_per_user_per_minute": 20,
                        "max_analysis_projects": 80,
                        "max_analysis_concurrent_runs": 8,
                        "max_analysis_schedules": 30,
                        "max_analysis_share_links": 25,
                        "analysis_history_retention_days": 365,
                    },
                },
                headers=_headers(token),
            )
            assert r_upd.status_code == 200, r_upd.text
            updated = r_upd.json()
            assert updated["version"] == 2
            assert updated["quotas"]["max_analysis_projects"] == 80
            assert updated["quotas"]["max_analysis_concurrent_runs"] == 8
            assert updated["quotas"]["max_analysis_schedules"] == 30
            assert updated["quotas"]["max_analysis_share_links"] == 25
            assert updated["quotas"]["analysis_history_retention_days"] == 365

            all_audits = _run_platform_db(p_url, _fetch_audits)
            assert len(all_audits) == 2
            assert all_audits[1].action == AuditAction.PLAN_UPDATED.value
            assert all_audits[1].detail["max_analysis_projects"] == 80
            assert all_audits[1].detail["max_analysis_concurrent_runs"] == 8
            assert all_audits[1].detail["max_analysis_schedules"] == 30
            assert all_audits[1].detail["max_analysis_share_links"] == 25
            assert all_audits[1].detail["analysis_history_retention_days"] == 365


def test_tenant_analysis_quotas_summary_and_enforcement_api(platform_admin_url: str) -> None:
    """GET /tenant/analysis/quotas、项目与调度超限 403 PLAN_LIMIT_EXCEEDED 及并发取较小值端到端验证。"""
    enc_key = generate_encryption_key()
    with temporary_platform_database(platform_admin_url) as (_db_name, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        tenant_a = sample.tenants["A"]
        tenant_a_url = build_tenant_database_url(p_url, tenant_a.database_name).render_as_string(hide_password=False)

        async def _set_plan_quotas(
            *,
            projects: int,
            concurrent: int,
            schedules: int,
            share_links: int,
            retention_days: int = 90,
        ) -> None:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as sess, sess.begin():
                    plan = await sess.get(Plan, sample.plan_id)
                    assert plan is not None
                    plan.max_analysis_projects = projects
                    plan.max_analysis_concurrent_runs = concurrent
                    plan.max_analysis_schedules = schedules
                    plan.max_analysis_share_links = share_links
                    plan.analysis_history_retention_days = retention_days
            finally:
                await engine.dispose()

        asyncio.run(_set_plan_quotas(projects=1, concurrent=2, schedules=1, share_links=2, retention_days=60))

        settings = Settings(
            platform_database_url=SecretStr(p_url),
            migration_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        get_fairness_scheduler().reset()
        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=tenant_a.tenant_id,
                )
                hdr = _headers(tok)

                # 1) GET /api/v1/tenant/analysis/quotas 返回真实套餐限额、计数与公平调度快照
                q_resp = client.get("/api/v1/tenant/analysis/quotas", headers=hdr)
                assert q_resp.status_code == 200, q_resp.text
                q_body = q_resp.json()
                assert q_body["max_analysis_projects"] == 1
                assert q_body["max_analysis_concurrent_runs"] == 2
                assert q_body["effective_concurrent_runs_limit"] == 2
                assert q_body["max_analysis_schedules"] == 1
                assert q_body["max_analysis_share_links"] == 2
                assert q_body["analysis_history_retention_days"] == 60
                assert q_body["external_sharing_enabled"] is False
                assert q_body["external_embed_enabled"] is False
                assert q_body["fairness"]["effective_tenant_limit"] == 2
                items_by_key = {item["key"]: item for item in q_body["items"]}
                assert items_by_key[QUOTA_KEY_PROJECTS]["used"] == 0
                assert items_by_key[QUOTA_KEY_PROJECTS]["limit"] == 1
                assert items_by_key[QUOTA_KEY_SCHEDULES]["used"] == 0
                assert items_by_key[QUOTA_KEY_SCHEDULES]["limit"] == 1

                # 2) 创建分析项目超限返回 403 PLAN_LIMIT_EXCEEDED，归档后释放名额
                p1 = client.post(
                    "/api/v1/tenant/analysis/projects",
                    headers=hdr,
                    json={"name": "套餐配额验证项目1"},
                )
                assert p1.status_code == 200, p1.text
                project1_id = p1.json()["id"]

                p2 = client.post(
                    "/api/v1/tenant/analysis/projects",
                    headers=hdr,
                    json={"name": "套餐配额验证项目2"},
                )
                assert p2.status_code == 403, p2.text
                assert p2.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED.value
                assert p2.json()["detail"]["quota_key"] == QUOTA_KEY_PROJECTS
                assert p2.json()["detail"]["used"] == 1
                assert p2.json()["detail"]["limit"] == 1

                # 归档项目1后重新创建成功
                p1_arch = client.patch(
                    f"/api/v1/tenant/analysis/projects/{project1_id}",
                    headers=hdr,
                    json={"status": "archived", "version": 1},
                )
                assert p1_arch.status_code == 200, p1_arch.text

                p3 = client.post(
                    "/api/v1/tenant/analysis/projects",
                    headers=hdr,
                    json={"name": "归档释放后新项目"},
                )
                assert p3.status_code == 200, p3.text

                # 3) 创建后台调度超限返回 403 PLAN_LIMIT_EXCEEDED，暂停后释放名额
                ds_resp = client.post(
                    "/api/v1/tenant/analysis/datasets",
                    headers=hdr,
                    json={"name": "调度配额测部门集", "definition": {"kind": "departments"}},
                )
                assert ds_resp.status_code == 200, ds_resp.text
                dataset_id = ds_resp.json()["id"]

                cv_resp = client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=hdr,
                    json={
                        "name": "调度配额测画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": dataset_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert cv_resp.status_code == 200, cv_resp.text
                canvas_id = cv_resp.json()["id"]

                s1 = client.post(
                    "/api/v1/tenant/analysis/schedules",
                    headers=hdr,
                    json={
                        "name": "定时刷新1",
                        "target_kind": "canvas_run",
                        "canvas_id": canvas_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 8 * * *",
                        "timezone": "Asia/Shanghai",
                    },
                )
                assert s1.status_code == 200, s1.text
                sched1_id = s1.json()["id"]

                s2 = client.post(
                    "/api/v1/tenant/analysis/schedules",
                    headers=hdr,
                    json={
                        "name": "定时刷新2",
                        "target_kind": "canvas_run",
                        "canvas_id": canvas_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 9 * * *",
                        "timezone": "Asia/Shanghai",
                    },
                )
                assert s2.status_code == 403, s2.text
                assert s2.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED.value
                assert s2.json()["detail"]["quota_key"] == QUOTA_KEY_SCHEDULES
                assert s2.json()["detail"]["used"] == 1
                assert s2.json()["detail"]["limit"] == 1

                # 暂停调度1后释放配额，调度2可创建
                assert (
                    client.post(f"/api/v1/tenant/analysis/schedules/{sched1_id}/pause", headers=hdr).status_code == 200
                )
                s2_retry = client.post(
                    "/api/v1/tenant/analysis/schedules",
                    headers=hdr,
                    json={
                        "name": "定时刷新2-重试",
                        "target_kind": "canvas_run",
                        "canvas_id": canvas_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 9 * * *",
                        "timezone": "Asia/Shanghai",
                    },
                )
                assert s2_retry.status_code == 200, s2_retry.text

                # 4) 套餐 max_analysis_concurrent_runs 与配置 analysis.concurrent_per_tenant 取较小值生效
                # 先提高套餐并发到 5、再由租户配置收紧到 3 -> 生效值应为 3
                asyncio.run(_set_plan_quotas(projects=5, concurrent=5, schedules=5, share_links=5, retention_days=90))
                ts_get = client.get("/api/v1/tenant/settings", headers=hdr)
                assert ts_get.status_code == 200, ts_get.text
                ts_put = client.put(
                    "/api/v1/tenant/settings",
                    headers=hdr,
                    json={
                        "expected_version": ts_get.json()["config_version"],
                        "changes": [{"key": ANALYSIS_PER_TENANT_KEY, "action": "set", "value": 3}],
                    },
                )
                assert ts_put.status_code == 200, ts_put.text

                q_cfg_smaller = client.get("/api/v1/tenant/analysis/quotas", headers=hdr)
                assert q_cfg_smaller.status_code == 200, q_cfg_smaller.text
                assert q_cfg_smaller.json()["max_analysis_concurrent_runs"] == 5
                assert q_cfg_smaller.json()["effective_concurrent_runs_limit"] == 3
                assert q_cfg_smaller.json()["fairness"]["effective_tenant_limit"] == 3

                # 再将套餐并发降到 1（小于配置 3）并登记 1 条其他账号活跃运行 -> 执行画布须报 429 ANALYSIS_TENANT_BUSY
                asyncio.run(_set_plan_quotas(projects=5, concurrent=1, schedules=5, share_links=5, retention_days=90))
                q_plan_smaller = client.get("/api/v1/tenant/analysis/quotas", headers=hdr)
                assert q_plan_smaller.status_code == 200, q_plan_smaller.text
                assert q_plan_smaller.json()["max_analysis_concurrent_runs"] == 1
                assert q_plan_smaller.json()["effective_concurrent_runs_limit"] == 1

                other_run_id = uuid4()

                async def _insert_active_run() -> None:
                    t_eng = create_async_engine(tenant_a_url, poolclass=NullPool)
                    try:
                        t_fac = async_sessionmaker(t_eng, expire_on_commit=False)
                        async with t_fac() as sess, sess.begin():
                            sess.add(
                                AnalysisRun(
                                    id=other_run_id,
                                    account_id=uuid4(),
                                    employee_id=uuid4(),
                                    active=True,
                                    cancel_requested=False,
                                    progress={"run_id": str(other_run_id), "state": "running", "nodes": []},
                                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                                )
                            )
                    finally:
                        await t_eng.dispose()

                async def _delete_active_run() -> None:
                    t_eng = create_async_engine(tenant_a_url, poolclass=NullPool)
                    try:
                        t_fac = async_sessionmaker(t_eng, expire_on_commit=False)
                        async with t_fac() as sess, sess.begin():
                            await sess.execute(sa.delete(AnalysisRun).where(AnalysisRun.id == other_run_id))
                    finally:
                        await t_eng.dispose()

                # 为数据集授予当前管理员 read/run/export 策略，确保导出与大盘路径到达 RunTracker 并发门禁
                p1_detail = client.get(f"/api/v1/tenant/analysis/projects/{project1_id}", headers=hdr)
                assert p1_detail.status_code == 200, p1_detail.text
                admin_emp_id = str(p1_detail.json()["members"][0]["grantee_id"])
                pol_resp = client.put(
                    f"/api/v1/tenant/analysis/datasets/{dataset_id}/policies",
                    headers=hdr,
                    json={
                        "version": 1,
                        "policies": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": admin_emp_id,
                                "effect": "allow",
                                "row_scope_mode": "department_domain",
                                "allowed_operations": ["read", "run", "export"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert pol_resp.status_code == 200, pol_resp.text

                # 准备仪表盘用于验证导出与仪表盘取数路径同样受套餐并发上限约束（不得绕过 RunTracker.platform）
                dash_resp = client.post(
                    "/api/v1/tenant/analysis/dashboards",
                    headers=hdr,
                    json={
                        "name": "并发限流验证大盘",
                        "layout": {
                            "columns": 12,
                            "widgets": [
                                {
                                    "widget_id": "w_dept",
                                    "title": "部门数",
                                    "widget_type": "table",
                                    "canvas_id": canvas_id,
                                    "node_id": "src",
                                    "port": "output",
                                }
                            ],
                        },
                        "global_filters": [],
                    },
                )
                assert dash_resp.status_code == 200, dash_resp.text
                dash_id = dash_resp.json()["id"]

                asyncio.run(_insert_active_run())
                try:
                    busy_resp = client.post(
                        f"/api/v1/tenant/analysis/canvases/{canvas_id}/execute",
                        headers=hdr,
                        json={"version": 1, "use_cache": False},
                    )
                    assert busy_resp.status_code == 429, busy_resp.text
                    assert busy_resp.json()["code"] == ErrorCode.ANALYSIS_TENANT_BUSY.value

                    # 导出路径（export_service._execute_target_node_full）同样受套餐并发上限 1 约束
                    export_busy = client.post(
                        f"/api/v1/tenant/analysis/canvases/{canvas_id}/exports",
                        headers=hdr,
                        json={
                            "version": 1,
                            "node_id": "src",
                            "port": "output",
                            "export_format": "csv",
                        },
                    )
                    assert export_busy.status_code == 429, export_busy.text
                    assert export_busy.json()["code"] == ErrorCode.ANALYSIS_TENANT_BUSY.value

                    # 仪表盘取数路径同样受套餐并发上限 1 约束
                    dash_busy = client.post(
                        f"/api/v1/tenant/analysis/dashboards/{dash_id}/query",
                        headers=hdr,
                        json={},
                    )
                    assert dash_busy.status_code == 429, dash_busy.text
                    assert dash_busy.json()["code"] == ErrorCode.ANALYSIS_TENANT_BUSY.value
                finally:
                    asyncio.run(_delete_active_run())
        finally:
            get_fairness_scheduler().reset()
            asyncio.run(cleanup_golden_sample(sample))
            asyncio.run(dispose_all_tenant_engines())
