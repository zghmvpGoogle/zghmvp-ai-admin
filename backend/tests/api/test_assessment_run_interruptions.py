"""月度考核计算批次中断回收集成测试（真实 PG 18 + 租户发件箱 + Procrastinate Worker，终审 B1）。

计算批次在任何中断之后都必须进入失败终态并释放“同方案同月份仅一个进行中批次”占位，保证随时可重算：
1. 租户维护：任务按声明重试（仍在重试时再次发起返回 409）；重试用尽后作业终态失败，恢复后再次发起时
   原批次被回收为失败（中文原因 + 通知发起人与方案负责人 + 失败审计），新批次正常计算成功；
2. 初始化阶段失败（批次取数配置快照损坏）：任务直接把批次落为失败并通知，随后可再次发起；
3. worker 崩溃：作业停在 doing 且领取它的 worker 心跳仍新鲜时视为仍在执行（409）；
   心跳超时后再次发起即回收原批次，同步把任务中心记录标记失败。
"""

from __future__ import annotations

import asyncio
import json
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.auth.guard import get_clock
from app.auth.permissions import ASSESSMENT_RUN_EXECUTE
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.assessments import (
    AssessmentFormulaVersion,
    AssessmentFormulaVersionStatus,
    AssessmentRunBatch,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee
from app.db.tenant.notifications import Notification
from app.engine.formulas import FormulaDefinition
from app.main import create_app
from app.notifications.templates import TemplateCode
from app.tasks.app import import_task_modules
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.api.test_assessment_runs import (
    GOLDEN_OCT_DIR,
    _auth,
    _create_role_and_assign,
    _exec_biz_sql,
    _get_active_member_employee_nos,
    _login_tenant,
    _make_settings,
    _relay_and_drain,
    _seed_published_formula_version,
    _temporary_readonly_biz_pg,
)
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample

_RUNS_PATH = "/api/v1/tenant/assessments/runs"


async def _relay_only(platform_url: str, *, tenant_id: UUID) -> None:
    import_task_modules()
    p_eng = create_platform_engine(platform_url)
    p_fac = create_platform_session_factory(p_eng)
    pool = TenantEnginePool()
    try:
        relay_res = await relay_tenant_outbox(tenant_id, p_fac, engine_pool=pool)
        assert relay_res.relayed_count >= 1
    finally:
        await pool.dispose_all()
        await p_eng.dispose()


async def _drain_only(platform_url: str, *, storage_root: Path, enc_key: str) -> None:
    await drain_queued_tasks_once(
        platform_url,
        file_storage_root=storage_root,
        secret_box=SecretBox(enc_key),
        app_env=AppEnv.TEST,
    )


async def _platform_exec(platform_url: str, statement: str, params: dict[str, object]) -> None:
    p_eng = create_platform_engine(platform_url)
    p_fac = create_platform_session_factory(p_eng)
    try:
        async with p_fac() as p_sess:
            await p_sess.execute(text(statement), params)
            await p_sess.commit()
    finally:
        await p_eng.dispose()


async def _set_tenant_lifecycle(platform_url: str, *, tenant_id: UUID, status: TenantLifecycleStatus) -> None:
    p_eng = create_platform_engine(platform_url)
    p_fac = create_platform_session_factory(p_eng)
    try:
        async with p_fac() as p_sess:
            tenant = await p_sess.get(Tenant, tenant_id)
            assert tenant is not None
            tenant.lifecycle_status = status
            await p_sess.commit()
    finally:
        await p_eng.dispose()


async def _job_row(platform_url: str, *, business_op_id: UUID) -> tuple[int, str, int]:
    """返回 (作业编号, 作业状态, 已尝试次数)。"""
    p_eng = create_platform_engine(platform_url)
    p_fac = create_platform_session_factory(p_eng)
    try:
        async with p_fac() as p_sess:
            job_id = (
                await p_sess.execute(
                    select(TaskDispatch.procrastinate_job_id).where(TaskDispatch.business_op_id == business_op_id)
                )
            ).scalar_one()
            assert job_id is not None
            row = (
                await p_sess.execute(
                    text("SELECT status::text AS status, attempts FROM procrastinate_jobs WHERE id = :jid"),
                    {"jid": job_id},
                )
            ).one()
            return int(job_id), str(row.status), int(row.attempts)
    finally:
        await p_eng.dispose()


async def _set_batch_columns(platform_url: str, *, tenant_id: UUID, batch_id: UUID, values: dict[str, object]) -> None:
    p_eng = create_platform_engine(platform_url)
    p_fac = create_platform_session_factory(p_eng)
    pool = TenantEnginePool()
    try:
        async with (
            p_fac() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
        ):
            batch = (
                await t_sess.execute(select(AssessmentRunBatch).where(AssessmentRunBatch.id == batch_id))
            ).scalar_one()
            for key, value in values.items():
                setattr(batch, key, value)
            await t_sess.commit()
    finally:
        await pool.dispose_all()
        await p_eng.dispose()


async def _insert_draft_formula_version(
    platform_url: str, *, tenant_id: UUID, scheme_id: UUID, creator_account_id: UUID, now: datetime
) -> UUID:
    """写入一个尚无公式定义的草稿版本，供模拟批次关联公式版本失效（初始化阶段失败）。"""
    p_eng = create_platform_engine(platform_url)
    p_fac = create_platform_session_factory(p_eng)
    pool = TenantEnginePool()
    try:
        async with (
            p_fac() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool, now=now) as t_sess,
        ):
            creator_emp_id = (
                await t_sess.execute(select(Employee.id).where(Employee.account_id == creator_account_id))
            ).scalar_one()
            draft = AssessmentFormulaVersion(
                id=uuid4(),
                scheme_id=scheme_id,
                effective_month="2026-11",
                version_no=1,
                status=AssessmentFormulaVersionStatus.DRAFT.value,
                formula_definition=None,
                confirmed_metric_codes=[],
                trial_passed=False,
                row_version=1,
                created_by_employee_id=creator_emp_id,
                created_at=now,
                updated_at=now,
            )
            t_sess.add(draft)
            await t_sess.commit()
            return draft.id
    finally:
        await pool.dispose_all()
        await p_eng.dispose()


async def _failure_side_effects(
    platform_url: str, *, tenant_id: UUID, batch_id: UUID
) -> tuple[set[UUID], list[dict[str, object]], str]:
    """返回 (失败通知收件账号集合, 失败审计明细列表, 任务中心记录状态)。"""
    p_eng = create_platform_engine(platform_url)
    p_fac = create_platform_session_factory(p_eng)
    pool = TenantEnginePool()
    try:
        async with (
            p_fac() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
        ):
            notified = set(
                (
                    await t_sess.execute(
                        select(Notification.recipient_account_id).where(
                            Notification.template_code == TemplateCode.ASSESSMENT_RUN_FAILED.value,
                            Notification.dedupe_key == f"assessment_run_failed:{batch_id}",
                        )
                    )
                )
                .scalars()
                .all()
            )
            audits = [
                dict(detail)
                for detail in (
                    await t_sess.execute(
                        select(TenantAuditEvent.detail).where(
                            TenantAuditEvent.target_id == str(batch_id),
                            TenantAuditEvent.action == TenantAuditAction.ASSESSMENT_RUN_BATCH_FAILED.value,
                        )
                    )
                )
                .scalars()
                .all()
            ]
            batch = (
                await t_sess.execute(select(AssessmentRunBatch).where(AssessmentRunBatch.id == batch_id))
            ).scalar_one()
            dispatch_status = (
                await p_sess.execute(
                    select(TaskDispatch.status).where(TaskDispatch.business_op_id == batch.task_business_op_id)
                )
            ).scalar_one()
            return {acc for acc in notified if acc is not None}, audits, str(dispatch_status)
    finally:
        await pool.dispose_all()
        await p_eng.dispose()


def test_interrupted_assessment_runs_are_reclaimed_and_can_be_relaunched(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
    enc_key = generate_encryption_key()
    storage_root = tmp_path / "files"
    storage_root.mkdir()
    biz_db_name = f"biz_runint_{uuid4().hex[:8]}"
    biz_init_sql = [
        """
        CREATE TABLE monthly_sales (
            effective_month VARCHAR(7) NOT NULL,
            employee_no VARCHAR(32) NOT NULL,
            department_code VARCHAR(32) NOT NULL,
            sales_actual DOUBLE PRECISION NOT NULL,
            sales_target DOUBLE PRECISION NOT NULL,
            collected_amount DOUBLE PRECISION NOT NULL,
            billed_amount DOUBLE PRECISION NOT NULL,
            bonus_points DOUBLE PRECISION NOT NULL
        )
        """,
    ]

    with (
        _temporary_readonly_biz_pg(platform_admin_url, db_name=biz_db_name, init_sql=biz_init_sql) as (
            pg_host,
            pg_port,
            pg_db,
            pg_user,
            pg_pass,
        ),
        temporary_platform_database(platform_admin_url) as (_p_db, p_url),
    ):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            ta = sample.tenants["A"]
            members = asyncio.run(_get_active_member_employee_nos(p_url, tenant_id=ta.tenant_id))
            emp_nos = [m[2] for m in members[:4]]
            _exec_biz_sql(
                platform_admin_url,
                db_name=biz_db_name,
                statements=[
                    "INSERT INTO monthly_sales VALUES "
                    + ", ".join(
                        f"('2026-10', '{no}', 'SALES_EAST', 100000, 100000, 95000, 100000, 0.0)" for no in emp_nos
                    )
                ],
            )

            settings = _make_settings(p_url, secrets.token_hex(32), enc_key, storage_root)
            app_inst = create_app(settings=settings)
            app_inst.dependency_overrides[get_clock] = lambda: lambda: now

            with TestClient(app_inst) as client:
                admin_tok = _login_tenant(client, username=ta.initial_admin_username, tenant_id=ta.tenant_id)
                hq_dept_id = str(ta.departments["east"])
                r_ds = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=_auth(admin_tok),
                    json={
                        "code": "sales_runint_dw",
                        "name": "中断回收业务只读库",
                        "db_kind": "postgresql",
                        "host": pg_host,
                        "port": pg_port,
                        "database_name": pg_db,
                        "schema_name": "public",
                        "username": pg_user,
                        "password": pg_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["monthly_sales"],
                    },
                )
                assert r_ds.status_code == 201, r_ds.text
                ds_id = r_ds.json()["id"]
                r_scheme = client.post(
                    "/api/v1/tenant/assessments/schemes",
                    headers=_auth(admin_tok),
                    json={
                        "code": "sales_runint",
                        "name": "中断回收考核方案",
                        "department_id": hq_dept_id,
                        "default_data_source_id": ds_id,
                    },
                )
                assert r_scheme.status_code == 201, r_scheme.text
                scheme_id = r_scheme.json()["id"]
                r_cfg = client.put(
                    f"/api/v1/tenant/assessments/schemes/{scheme_id}/fetch-config",
                    headers=_auth(admin_tok),
                    json={
                        "expected_version": r_scheme.json()["version"],
                        "data_source_id": ds_id,
                        "fetch_sql": (
                            "SELECT employee_no, department_code, sales_actual, sales_target, "
                            "collected_amount, billed_amount, bonus_points "
                            "FROM monthly_sales WHERE effective_month = $effective_month ORDER BY employee_no ASC"
                        ),
                    },
                )
                assert r_cfg.status_code == 200, r_cfg.text
                formula = FormulaDefinition.model_validate(
                    json.loads((GOLDEN_OCT_DIR / "formula.json").read_text(encoding="utf-8"))
                )
                asyncio.run(
                    _seed_published_formula_version(
                        p_url,
                        tenant_id=ta.tenant_id,
                        scheme_id=UUID(scheme_id),
                        creator_account_id=ta.initial_admin_account_id,
                        formula=formula,
                        now=now,
                    )
                )

                # 计算发起人（李华）与方案负责人（初始管理员）不同，验证中断回收通知两人
                op_user = sample.accounts["李华"]
                _create_role_and_assign(
                    client,
                    admin_token=admin_tok,
                    role_code="assessment_runner_runint",
                    role_name="考核计算专员",
                    permission_codes=[ASSESSMENT_RUN_EXECUTE],
                    data_scope={"type": "all"},
                    employee_id=str(op_user.employee_ids_by_tenant["A"]),
                    assign_department_id=hq_dept_id,
                )
                op_tok = _login_tenant(client, username=op_user.username, tenant_id=ta.tenant_id)

                def _launch(month: str) -> dict[str, Any]:
                    r = client.post(
                        _RUNS_PATH, headers=_auth(op_tok), json={"scheme_id": scheme_id, "assessment_month": month}
                    )
                    assert r.status_code == 202, r.text
                    return r.json()

                def _assert_conflict(month: str, existing_batch_id: object) -> None:
                    r = client.post(
                        _RUNS_PATH, headers=_auth(op_tok), json={"scheme_id": scheme_id, "assessment_month": month}
                    )
                    assert r.status_code == 409, r.text
                    assert r.json()["code"] == ErrorCode.ASSESSMENT_STATE_CONFLICT.value
                    assert r.json()["detail"]["reason"] == "run_already_in_progress"
                    assert r.json()["detail"]["existing_batch_id"] == existing_batch_id

                def _batch(batch_id: object) -> dict[str, Any]:
                    r = client.get(f"{_RUNS_PATH}/{batch_id}", headers=_auth(op_tok))
                    assert r.status_code == 200, r.text
                    return r.json()

                # === 1) 租户维护：按声明重试，重试用尽后回收 ===
                maint = _launch("2026-10")
                maint_op = UUID(str(maint["task_business_op_id"]))
                asyncio.run(_relay_only(p_url, tenant_id=ta.tenant_id))
                asyncio.run(
                    _set_tenant_lifecycle(p_url, tenant_id=ta.tenant_id, status=TenantLifecycleStatus.MAINTENANCE)
                )
                asyncio.run(_drain_only(p_url, storage_root=storage_root, enc_key=enc_key))
                job_id, job_status, attempts = asyncio.run(_job_row(p_url, business_op_id=maint_op))
                assert (job_status, attempts) == ("todo", 1)

                # 维护结束前仍在等待重试：再次发起仍被拒绝，批次保持排队
                asyncio.run(_set_tenant_lifecycle(p_url, tenant_id=ta.tenant_id, status=TenantLifecycleStatus.READY))
                _assert_conflict("2026-10", maint["id"])
                asyncio.run(
                    _set_tenant_lifecycle(p_url, tenant_id=ta.tenant_id, status=TenantLifecycleStatus.MAINTENANCE)
                )
                for _ in range(3):
                    asyncio.run(
                        _platform_exec(
                            p_url,
                            "UPDATE procrastinate_jobs SET scheduled_at = NOW() - INTERVAL '1 second' WHERE id = :jid",
                            {"jid": job_id},
                        )
                    )
                    asyncio.run(_drain_only(p_url, storage_root=storage_root, enc_key=enc_key))
                _, job_status, attempts = asyncio.run(_job_row(p_url, business_op_id=maint_op))
                assert (job_status, attempts) == ("failed", 4)
                asyncio.run(_set_tenant_lifecycle(p_url, tenant_id=ta.tenant_id, status=TenantLifecycleStatus.READY))
                assert _batch(maint["id"])["status"] == "queued"

                relaunched = _launch("2026-10")
                reclaimed = _batch(maint["id"])
                assert reclaimed["status"] == "failed"
                assert reclaimed["is_current"] is False
                assert "已中断" in str(reclaimed["error_message"])
                assert [i["code"] for i in reclaimed["validation_issues"]] == ["run_interrupted"]
                notified, audits, dispatch_status = asyncio.run(
                    _failure_side_effects(p_url, tenant_id=ta.tenant_id, batch_id=UUID(str(maint["id"])))
                )
                assert notified == {op_user.account_id, ta.initial_admin_account_id}
                assert [a["failed_stage"] for a in audits] == ["queued"]
                assert dispatch_status == "failed"

                asyncio.run(_relay_and_drain(p_url, tenant_id=ta.tenant_id, storage_root=storage_root, enc_key=enc_key))
                done = _batch(relaunched["id"])
                assert done["status"] == "succeeded", done["error_message"]
                assert done["is_current"] is True

                # === 2) 初始化阶段失败（批次关联的公式版本已无公式定义）：批次直接落为失败并通知，可再次发起 ===
                broken = _launch("2026-11")
                draft_id = asyncio.run(
                    _insert_draft_formula_version(
                        p_url,
                        tenant_id=ta.tenant_id,
                        scheme_id=UUID(scheme_id),
                        creator_account_id=ta.initial_admin_account_id,
                        now=now,
                    )
                )
                asyncio.run(
                    _set_batch_columns(
                        p_url,
                        tenant_id=ta.tenant_id,
                        batch_id=UUID(str(broken["id"])),
                        values={"formula_version_id": draft_id},
                    )
                )
                asyncio.run(_relay_and_drain(p_url, tenant_id=ta.tenant_id, storage_root=storage_root, enc_key=enc_key))
                broken_done = _batch(broken["id"])
                assert broken_done["status"] == "failed"
                assert broken_done["error_message"] == "计算批次关联的考核方案或已发布公式版本不存在，任务中止"
                assert [i["code"] for i in broken_done["validation_issues"]] == ["init_failed"]
                notified, audits, dispatch_status = asyncio.run(
                    _failure_side_effects(p_url, tenant_id=ta.tenant_id, batch_id=UUID(str(broken["id"])))
                )
                assert notified == {op_user.account_id, ta.initial_admin_account_id}
                assert [a["failed_stage"] for a in audits] == ["initializing"]
                assert dispatch_status == "failed"
                _launch("2026-11")

                # === 3) worker 崩溃：心跳新鲜视为仍在执行，心跳超时后回收 ===
                crashed = _launch("2026-12")
                crashed_op = UUID(str(crashed["task_business_op_id"]))
                asyncio.run(_relay_only(p_url, tenant_id=ta.tenant_id))
                crash_job_id, _, _ = asyncio.run(_job_row(p_url, business_op_id=crashed_op))
                asyncio.run(
                    _set_batch_columns(
                        p_url,
                        tenant_id=ta.tenant_id,
                        batch_id=UUID(str(crashed["id"])),
                        values={"status": "fetching", "started_at": now},
                    )
                )
                asyncio.run(
                    _platform_exec(
                        p_url,
                        """
                        WITH w AS (INSERT INTO procrastinate_workers DEFAULT VALUES RETURNING id)
                        UPDATE procrastinate_jobs SET status = 'doing', worker_id = (SELECT id FROM w)
                        WHERE id = :jid
                        """,
                        {"jid": crash_job_id},
                    )
                )
                _assert_conflict("2026-12", crashed["id"])
                asyncio.run(
                    _platform_exec(
                        p_url,
                        """
                        UPDATE procrastinate_workers SET last_heartbeat = NOW() - INTERVAL '10 minutes'
                        WHERE id = (SELECT worker_id FROM procrastinate_jobs WHERE id = :jid)
                        """,
                        {"jid": crash_job_id},
                    )
                )
                _launch("2026-12")
                crash_reclaimed = _batch(crashed["id"])
                assert crash_reclaimed["status"] == "failed"
                assert [i["code"] for i in crash_reclaimed["validation_issues"]] == ["run_interrupted"]
                notified, audits, dispatch_status = asyncio.run(
                    _failure_side_effects(p_url, tenant_id=ta.tenant_id, batch_id=UUID(str(crashed["id"])))
                )
                assert notified == {op_user.account_id, ta.initial_admin_account_id}
                assert [a["failed_stage"] for a in audits] == ["fetching"]
                assert dispatch_status == "failed"
        finally:
            asyncio.run(cleanup_golden_sample(sample))
