"""第三阶段定时与数据更新触发调度、幂等交付台账与自动定期报告人工复核门禁端到端测试（P3-03 / #350）。"""

from __future__ import annotations

import asyncio
import base64
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import polars as pl
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.authorization import SupportGrantSpec, TenantContext, load_tenant_grants
from app.auth.field_policy import FieldPolicyLevel
from app.auth.guard import UtcClock
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.plans import Plan as PlatformPlan
from app.db.platform.tenants import Tenant
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDerivedSnapshot,
    AnalysisReport,
    AnalysisReportMode,
    AnalysisReportSnapshot,
    AnalysisSchedule,
    AnalysisScheduleRun,
    AnalysisScheduleRunStatus,
    AnalysisScheduleStatus,
    AnalysisScheduleTargetKind,
    AnalysisScheduleTriggerKind,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.files import StoredFile
from app.db.tenant.outbox import TenantOutbox
from app.main import create_app
from app.modules.analysis import (
    derived_service,
    reports_service,
    schedules_service,
)
from app.modules.analysis import phase2_assets_schemas as p2a
from app.modules.analysis import phase2_deliverables_schemas as p2d
from app.modules.analysis import phase3_schedules_schemas as dto
from app.modules.analysis import service as analysis_service
from app.tasks import analysis_schedules as schedule_task_mod
from app.tasks.tenant_context import TaskRuntimeContext, bind_task_runtime
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _make_arming_refresh(
    orig_refresh: Callable[..., Awaitable[p2a.DerivedDatasetChange]],
    on_armed: Callable[[], None],
) -> Callable[..., Awaitable[p2a.DerivedDatasetChange]]:
    """包装 refresh_derived_dataset，在 before_commit_in_tx 完成后触发装弹，精准拦截派生落账 commit。"""

    async def _refresh_arming(
        ctx: TenantContext,
        db: AsyncSession,
        platform: AsyncSession,
        *,
        dataset_id: UUID,
        payload: p2a.DerivedDatasetRefresh,
        box: SecretBox,
        settings: Settings,
        clock: UtcClock,
        before_commit_in_tx: Callable[[AsyncSession, p2a.DerivedDatasetChange], Awaitable[None]] | None = None,
    ) -> p2a.DerivedDatasetChange:
        async def _wrapped_cb(tx_db: AsyncSession, refreshed: p2a.DerivedDatasetChange) -> None:
            if before_commit_in_tx is not None:
                await before_commit_in_tx(tx_db, refreshed)
            on_armed()

        return await orig_refresh(
            ctx,
            db,
            platform,
            dataset_id=dataset_id,
            payload=payload,
            box=box,
            settings=settings,
            clock=clock,
            before_commit_in_tx=_wrapped_cb,
        )

    return _refresh_arming


def _fixed_clock(moment: datetime) -> Callable[[], datetime]:
    return lambda: moment


async def _run_service_as[T](
    platform_url: str,
    tenant_db_url: str,
    *,
    tenant_id: UUID,
    tenant_code: str,
    tenant_name: str,
    account_id: UUID | None,
    employee_id: UUID,
    fn: Callable[[TenantContext, AsyncSession, AsyncSession], Awaitable[T]],
    support_session: bool = False,
    service_account_id: UUID | None = None,
) -> T:
    """打开独立的平台与租户异步会话并构造实时 TenantContext 执行服务函数。"""
    p_engine = create_async_engine(platform_url, poolclass=NullPool)
    t_engine = create_async_engine(tenant_db_url, poolclass=NullPool)
    try:
        p_sf = async_sessionmaker(p_engine, expire_on_commit=False)
        t_sf = async_sessionmaker(t_engine, expire_on_commit=False)
        async with p_sf() as p_sess, t_sf() as t_sess:
            plan_perms_raw = await p_sess.scalar(
                sa.select(PlatformPlan.permission_codes)
                .join(Tenant, Tenant.plan_id == PlatformPlan.id)
                .where(Tenant.id == tenant_id)
            )
            plan_perms = frozenset(plan_perms_raw or ())
            grants = await load_tenant_grants(
                t_sess,
                tenant_id=tenant_id,
                employee_id=employee_id,
                plan_permissions=plan_perms,
                platform_session=None if service_account_id is not None else p_sess,
            )
            await p_sess.rollback()
            await t_sess.rollback()

            support_spec: SupportGrantSpec | None = None
            if support_session and account_id is not None:
                support_spec = SupportGrantSpec(
                    grant_id=uuid4(),
                    grantor_employee_id=employee_id,
                    platform_admin_account_id=account_id,
                    permission_codes=frozenset({ANALYSIS_CANVAS_READ, ANALYSIS_DATASET_READ}),
                    department_ids=frozenset(),
                    max_field_level=FieldPolicyLevel.MASK,
                    expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                )

            ctx = TenantContext(
                tenant_id=tenant_id,
                tenant_code=tenant_code,
                tenant_name=tenant_name,
                account_id=None if service_account_id is not None else account_id,
                employee_id=employee_id,
                session_id=None,
                session_version=1,
                plan_permissions=plan_perms,
                request_id=f"req-{uuid4().hex[:8]}",
                grants=grants,
                support_grant_id=support_spec.grant_id if support_spec else None,
                support_spec=support_spec,
                service_account_id=service_account_id,
                service_account_code="svc_sched" if service_account_id else None,
                service_account_key_id=uuid4() if service_account_id else None,
                service_account_key_prefix="zghk_test" if service_account_id else None,
            )
            return await fn(ctx, t_sess, p_sess)
    finally:
        await t_engine.dispose()
        await p_engine.dispose()


def _create_file_dataset_via_api(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    csv_text: str,
    project_id: str | None = None,
    policies: list[dict[str, object]] | None = None,
) -> tuple[str, int]:
    body: dict[str, object] = {
        "name": name,
        "original_filename": f"{name}.csv",
        "batch_label": "批次 1",
        "xlsx": _b64(csv_text),
        "sheet": "CSV",
        "file_format": "csv",
        "selected_columns": [
            {"index": 1, "name": "city", "kind": "dimension"},
            {"index": 2, "name": "store", "kind": "dimension"},
            {"index": 3, "name": "price", "kind": "measure"},
        ],
    }
    if project_id is not None:
        body["project_id"] = project_id
    if policies is not None:
        body["policies"] = policies
    resp = client.post(f"{ANALYSIS}/datasets/file", headers=headers, json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return str(data["id"]), int(data["version"])


def _save_agg_canvas_via_api(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    dataset_id: str,
    project_id: str | None = None,
) -> tuple[UUID, int]:
    body: dict[str, object] = {
        "name": name,
        "definition": {
            "schema_version": 2,
            "nodes": [
                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset_id}},
                {
                    "id": "agg",
                    "type": "aggregate",
                    "config_version": 1,
                    "config": {
                        "groups": ["city"],
                        "measures": [{"op": "sum", "column": "price", "alias": "sum_price"}],
                    },
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src",
                    "source_port": "output",
                    "target": "agg",
                    "target_port": "main",
                    "ordinal": 0,
                }
            ],
        },
    }
    if project_id is not None:
        body["project_id"] = project_id
    resp = client.post(f"{ANALYSIS}/canvases", headers=headers, json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return UUID(str(data["id"])), int(data["version"])


def _save_temp_excel_canvas_via_api(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    project_id: str | None = None,
) -> tuple[UUID, int]:
    body: dict[str, object] = {
        "name": name,
        "definition": {
            "schema_version": 2,
            "nodes": [
                {
                    "id": "tmp_xl",
                    "type": "excel",
                    "config_version": 1,
                    "config": {"columns": {"city": "dimension", "price": "measure"}},
                }
            ],
            "edges": [],
        },
    }
    if project_id is not None:
        body["project_id"] = project_id
    resp = client.post(f"{ANALYSIS}/canvases", headers=headers, json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return UUID(str(data["id"])), int(data["version"])


# ---------------------------------------------------------------------------
# 1. 纯 Python 5 段标准 Cron 校验、下一次触发计算与严格 Pydantic DTO 校验
# ---------------------------------------------------------------------------


def test_cron_validation_and_next_run_computation() -> None:
    """验证纯 Python Cron 解析器（*、*/n、a-b、a,b、周日=0/7、时区与夏令时）及严格 DTO 校验。"""
    assert dto.validate_cron_expr("  0   9 * * 1-5 ") == "0 9 * * 1-5"
    assert dto.validate_cron_expr("*/15 * * * *") == "*/15 * * * *"
    assert dto.validate_cron_expr("10,25,40 8-18/2 1,15 * *") == "10,25,40 8-18/2 1,15 * *"
    assert dto.validate_cron_expr("0 0 * * 7") == "0 0 * * 7"
    assert dto.validate_cron_expr("30 2 29 2 *") == "30 2 29 2 *"

    # Asia/Shanghai 工作日早 9 点：2026-12-15 00:30Z (= 上海 08:30 周二) -> 2026-12-15 01:00Z (= 上海 09:00)
    next_sh = dto.compute_next_cron_run(
        "0 9 * * 1-5",
        timezone="Asia/Shanghai",
        after=datetime(2026, 12, 15, 0, 30, 0, tzinfo=UTC),
    )
    assert next_sh == datetime(2026, 12, 15, 1, 0, 0, tzinfo=UTC)

    # 每 15 分钟在整点基准后必须严格推进到下一档
    next_15 = dto.compute_next_cron_run(
        "*/15 * * * *",
        timezone="UTC",
        after=datetime(2026, 12, 15, 1, 0, 0, tzinfo=UTC),
    )
    assert next_15 == datetime(2026, 12, 15, 1, 15, 0, tzinfo=UTC)

    # 闰年 2 月 29 日跨年跳转
    next_leap = dto.compute_next_cron_run(
        "30 2 29 2 *",
        timezone="UTC",
        after=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
    )
    assert next_leap == datetime(2028, 2, 29, 2, 30, 0, tzinfo=UTC)

    # 美国东部夏令时春跳空洞（2026-03-08 02:30 不存在）应自动跳过到次日 02:30 EDT (= 06:30Z)
    next_dst = dto.compute_next_cron_run(
        "30 2 * * *",
        timezone="America/New_York",
        after=datetime(2026, 3, 8, 6, 0, 0, tzinfo=UTC),
    )
    assert next_dst == datetime(2026, 3, 9, 6, 30, 0, tzinfo=UTC)

    # 非法 Cron 与非法时区一律 Fail-Fast 报错
    for bad_cron in (
        "",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 32 * *",
        "* * * 13 *",
        "* * * * 8",
        "10-5 * * * *",
        "*/0 * * * *",
        "0 0 31 2 *",
        "0 0 31 4 *",
    ):
        with pytest.raises(ValueError, match="Cron"):
            dto.validate_cron_expr(bad_cron)

    with pytest.raises(ValueError, match="时区"):
        dto.validate_timezone("Mars/Olympus_Mons")

    # 严格 Pydantic 契约：extra="forbid"、target_kind 唯一引用、cron_expr 必填
    cid = uuid4()
    rid = uuid4()
    with pytest.raises(ValidationError):
        dto.CreateScheduleRequest.model_validate(
            {
                "name": "非法额外字段",
                "target_kind": "canvas_run",
                "canvas_id": cid,
                "trigger_kind": "cron",
                "cron_expr": "0 9 * * *",
                "unknown_extra": 1,
            }
        )
    with pytest.raises(ValidationError):
        dto.CreateScheduleRequest(
            name="双目标冲突",
            target_kind=AnalysisScheduleTargetKind.CANVAS_RUN,
            canvas_id=cid,
            report_id=rid,
            trigger_kind=AnalysisScheduleTriggerKind.CRON,
            cron_expr="0 9 * * *",
        )
    with pytest.raises(ValidationError):
        dto.CreateScheduleRequest(
            name="缺少 Cron 表达式",
            target_kind=AnalysisScheduleTargetKind.CANVAS_RUN,
            canvas_id=cid,
            trigger_kind=AnalysisScheduleTriggerKind.CRON,
            cron_expr=None,
        )
    with pytest.raises(ValidationError):
        dto.CreateScheduleRequest(
            name="数据更新模式不应带 Cron",
            target_kind=AnalysisScheduleTargetKind.CANVAS_RUN,
            canvas_id=cid,
            trigger_kind=AnalysisScheduleTriggerKind.ON_SOURCE_UPDATE,
            cron_expr="0 9 * * *",
        )


# ---------------------------------------------------------------------------
# 2–5. 真实 PG18 全链路：CRUD/隔离/临时 Excel 禁止/撤权阻断/幂等重试/自动报告人工复核门禁
# ---------------------------------------------------------------------------


def test_phase3_schedules_end_to_end_lifecycle_security_idempotency_and_review_gate(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """在真实 PG18 环境下完整验证 P3-03 五大核心契约与安全红线。"""
    base_now = datetime(2026, 12, 15, 0, 30, 0, tzinfo=UTC)
    clock = _fixed_clock(base_now)

    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        try:
            tenant_a = sample.tenants["A"]
            tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
            settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())
            box = SecretBox(settings.config_encryption_key.get_secret_value())
            storage_root = settings.file_storage_root

            owner_acc = sample.accounts["赵磊"]  # 租户 A 项目 Owner
            editor_acc = sample.accounts["李华"]  # 租户 A 项目 Editor
            outsider_acc = sample.accounts["王芳"]  # 租户 A 非项目成员

            owner_emp = owner_acc.employee_ids_by_tenant["A"]
            editor_emp = editor_acc.employee_ids_by_tenant["A"]
            outsider_emp = outsider_acc.employee_ids_by_tenant["A"]

            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=owner_emp,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ORG_DEPARTMENT_READ,
                    USER_EMPLOYEE_READ,
                ],
            )
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=editor_emp,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ORG_DEPARTMENT_READ,
                    USER_EMPLOYEE_READ,
                ],
            )
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=outsider_emp,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_DATASET_READ,
                ],
            )

            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                owner_headers = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))
                editor_headers = _auth(
                    _login_tenant(client, username=editor_acc.username, tenant_id=tenant_a.tenant_id)
                )

                # 准备分析项目（Owner=赵磊，Editor=李华；王芳非成员）
                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=owner_headers,
                    json={
                        "name": "三期自动化调度项目",
                        "description": "验证定时调度、撤权阻断、幂等交付与自动报告复核门禁",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(editor_emp), "role": "editor"},
                        ],
                    },
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = UUID(proj_resp.json()["id"])
                project_ver = int(proj_resp.json()["version"])

                # 创建持久化文件数据集（赵磊与李华均有 read/run/edit/code/combine/export 完整权限）
                full_ops = ["read", "run", "edit", "code", "combine", "export"]
                ds_id, ds_ver = _create_file_dataset_via_api(
                    client,
                    owner_headers,
                    name="华东门店报价集",
                    csv_text="city,store,price\n华东一城,门店A,40\n华东一城,门店B,60\n",
                    project_id=str(project_id),
                    policies=[
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(owner_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": full_ops,
                        },
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(editor_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": full_ops,
                        },
                    ],
                )
                # 同步读取最新数据集版本
                pol_list = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=owner_headers)
                assert pol_list.status_code == 200, pol_list.text
                ds_ver = int(pol_list.json()["version"])
                ds_uuid = UUID(ds_id)

                # 创建正式汇总画布（由李华保存，归属项目）与临时 Excel 画布
                canvas_id, canvas_ver = _save_agg_canvas_via_api(
                    client,
                    editor_headers,
                    name="华东门店日度汇总画布",
                    dataset_id=ds_id,
                    project_id=str(project_id),
                )
                temp_excel_canvas_id, _ = _save_temp_excel_canvas_via_api(
                    client,
                    owner_headers,
                    name="含临时表格画布",
                    project_id=str(project_id),
                )

                # =====================================================================
                # 验收 1：调度 CRUD、Cron 下一次触发计算、暂停/恢复、乐观锁与非项目成员 404 隔离
                # =====================================================================
                created = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="工作日早九点汇总调度",
                                description="每日 09:00 自动刷新门店均价汇总",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.CANVAS_RUN,
                                canvas_id=canvas_id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 9 * * 1-5",
                                timezone="Asia/Shanghai",
                            ),
                            clock=clock,
                        ),
                    )
                )
                assert created.status is AnalysisScheduleStatus.ACTIVE
                assert created.version == 1
                assert created.next_run_at == datetime(2026, 12, 15, 1, 0, 0, tzinfo=UTC)

                # 成员可见，非项目成员王芳返回空列表与 404
                listed_owner = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.list_schedules(ctx, db, p, project_id=project_id),
                    )
                )
                assert [item.id for item in listed_owner.items] == [created.id]

                listed_outsider = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=outsider_acc.account_id,
                        employee_id=outsider_emp,
                        fn=lambda ctx, db, p: schedules_service.list_schedules(ctx, db, p),
                    )
                )
                assert listed_outsider.items == []

                with pytest.raises(AppError) as outsider_get_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=outsider_acc.account_id,
                            employee_id=outsider_emp,
                            fn=lambda ctx, db, p: schedules_service.get_schedule(ctx, db, p, schedule_id=created.id),
                        )
                    )
                assert outsider_get_exc.value.code is ErrorCode.NOT_FOUND

                with pytest.raises(AppError) as outsider_trigger_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=outsider_acc.account_id,
                            employee_id=outsider_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=created.id,
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert outsider_trigger_exc.value.code is ErrorCode.NOT_FOUND

                # 乐观锁冲突检测与成功更新
                with pytest.raises(AppError) as ver_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.update_schedule(
                                ctx,
                                db,
                                p,
                                schedule_id=created.id,
                                payload=dto.UpdateScheduleRequest(expected_version=99, name="过期版本更新"),
                                clock=clock,
                            ),
                        )
                    )
                assert ver_exc.value.code is ErrorCode.OBJECT_VERSION_CONFLICT

                updated = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.update_schedule(
                            ctx,
                            db,
                            p,
                            schedule_id=created.id,
                            payload=dto.UpdateScheduleRequest(
                                expected_version=1,
                                name="工作日十点汇总调度",
                                cron_expr="0 10 * * 1-5",
                            ),
                            clock=clock,
                        ),
                    )
                )
                assert updated.version == 2
                assert updated.name == "工作日十点汇总调度"
                assert updated.next_run_at == datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC)

                # 暂停与恢复（暂停后触发应 Fail-Fast 拒绝）
                paused = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.pause_schedule(
                            ctx, db, p, schedule_id=created.id, expected_version=2, clock=clock
                        ),
                    )
                )
                assert paused.status is AnalysisScheduleStatus.PAUSED
                assert paused.next_run_at is None

                with pytest.raises(AppError) as paused_run_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=created.id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="paused-reject"),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert paused_run_exc.value.code is ErrorCode.VALIDATION_FAILED

                resumed = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.resume_schedule(
                            ctx, db, p, schedule_id=created.id, expected_version=3, clock=clock
                        ),
                    )
                )
                assert resumed.status is AnalysisScheduleStatus.ACTIVE
                assert resumed.next_run_at == datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC)

                # =====================================================================
                # 验收 2：临时 Excel 红线（创建时拒绝 + 建完调度后改画布加临时 Excel 执行时拒绝）
                # =====================================================================
                with pytest.raises(AppError) as create_xl_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.create_schedule(
                                ctx,
                                db,
                                p,
                                payload=dto.CreateScheduleRequest(
                                    name="非法临时表格调度",
                                    project_id=project_id,
                                    target_kind=AnalysisScheduleTargetKind.CANVAS_RUN,
                                    canvas_id=temp_excel_canvas_id,
                                    trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                    cron_expr="0 9 * * *",
                                ),
                                clock=clock,
                            ),
                        )
                    )
                assert create_xl_exc.value.code is ErrorCode.VALIDATION_FAILED
                assert (create_xl_exc.value.detail or {}).get("reason") == "schedule_temp_excel_forbidden"

                # 建完调度后再往目标画布注入临时 Excel 节点，触发执行必须 Fail-Fast 拒绝
                mutable_canvas_id, _ = _save_agg_canvas_via_api(
                    client,
                    owner_headers,
                    name="后续被加临时表格的画布",
                    dataset_id=ds_id,
                    project_id=str(project_id),
                )
                mutable_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="待防篡改画布调度",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.CANVAS_RUN,
                                canvas_id=mutable_canvas_id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 9 * * *",
                            ),
                            clock=clock,
                        ),
                    )
                )
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        conn.execute(
                            sa.update(AnalysisCanvas)
                            .where(AnalysisCanvas.id == mutable_canvas_id)
                            .values(
                                definition={
                                    "schema_version": 2,
                                    "nodes": [
                                        {
                                            "id": "src",
                                            "type": "dataset",
                                            "config_version": 1,
                                            "config": {"dataset_id": ds_id},
                                        },
                                        {
                                            "id": "sneaky_xl",
                                            "type": "excel",
                                            "config_version": 1,
                                            "config": {"columns": {"city": "dimension", "price": "measure"}},
                                        },
                                    ],
                                    "edges": [],
                                }
                            )
                        )
                finally:
                    eng.dispose()

                with pytest.raises(AppError) as exec_xl_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=mutable_sched.id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="tampered-xl-run"),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert exec_xl_exc.value.code is ErrorCode.VALIDATION_FAILED
                assert (exec_xl_exc.value.detail or {}).get("reason") == "schedule_temp_excel_forbidden"

                # =====================================================================
                # 验收 4（先于撤权修改策略执行）：幂等交付证明 + 故障重试 + 发件箱入队 + 派生刷新 + 数据更新触发
                # =====================================================================
                delivery_calls = 0

                async def _deliver_once(_sched: AnalysisSchedule, _run: AnalysisScheduleRun) -> None:
                    nonlocal delivery_calls
                    delivery_calls += 1

                # 第 1 次尝试：计算阶段瞬时故障 -> failed, attempt_count=1, delivered_at=None, delivery_calls=0
                # 且对外 error_message 不得拼接原始异常明文，提交前失败绝不触发提交后 on_deliver
                with patch.object(
                    schedules_service,
                    "_run_canvas_target",
                    side_effect=RuntimeError("INTERNAL_SQL_SECRET_TIMEOUT_9981"),
                ):
                    first_fail = asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=created.id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="idem-proof-001"),
                                box=box,
                                settings=settings,
                                clock=clock,
                                on_deliver=_deliver_once,
                            ),
                        )
                    )
                assert first_fail.status is AnalysisScheduleRunStatus.FAILED
                assert first_fail.attempt_count == 1
                assert first_fail.delivered_at is None
                assert first_fail.error_message is not None
                assert "INTERNAL_SQL_SECRET_TIMEOUT_9981" not in first_fail.error_message
                assert "RuntimeError" in first_fail.error_message
                assert first_fail.result_summary.get("delivery_count") == 0
                assert delivery_calls == 0

                # 第 2 次尝试（同一 idempotency_key）：复用原记录，attempt_count=2，成功并写入一次 delivered_at
                retry_clock = _fixed_clock(datetime(2026, 12, 15, 0, 35, 0, tzinfo=UTC))
                second_ok = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=created.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="idem-proof-001"),
                            box=box,
                            settings=settings,
                            clock=retry_clock,
                            on_deliver=_deliver_once,
                        ),
                    )
                )
                assert second_ok.id == first_fail.id
                assert second_ok.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert second_ok.attempt_count == 2
                assert second_ok.delivered_at == datetime(2026, 12, 15, 0, 35, 0, tzinfo=UTC)
                assert second_ok.deduplicated is False
                assert second_ok.result_summary["delivery_count"] == 1
                assert second_ok.result_summary["row_count"] == 1
                assert delivery_calls == 1

                # 第 3 次重放（同一 idempotency_key）：绝不二次执行、绝不二次交付！
                replay_clock = _fixed_clock(datetime(2026, 12, 15, 0, 40, 0, tzinfo=UTC))
                third_replay = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=created.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="idem-proof-001"),
                            box=box,
                            settings=settings,
                            clock=replay_clock,
                            on_deliver=_deliver_once,
                        ),
                    )
                )
                assert third_replay.id == second_ok.id
                assert third_replay.deduplicated is True
                assert third_replay.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert third_replay.attempt_count == 2
                assert third_replay.delivered_at == second_ok.delivered_at
                assert third_replay.result_summary["delivery_count"] == 1
                assert delivery_calls == 1

                # 测试 enqueue_only=True 写入租户发件箱 + 薄任务封装 run_analysis_schedule_task 异步消费
                queued_run = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=created.id,
                            payload=dto.TriggerScheduleRequest(
                                idempotency_key="idem-outbox-001",
                                enqueue_only=True,
                            ),
                            clock=clock,
                        ),
                    )
                )
                assert queued_run.status is AnalysisScheduleRunStatus.QUEUED
                assert queued_run.outbox_id == queued_run.id
                assert queued_run.delivered_at is None

                # 重复入队同一 idempotency_key 不重复写租户发件箱
                queued_dup = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=created.id,
                            payload=dto.TriggerScheduleRequest(
                                idempotency_key="idem-outbox-001",
                                enqueue_only=True,
                            ),
                            clock=clock,
                        ),
                    )
                )
                assert queued_dup.deduplicated is True
                assert queued_dup.id == queued_run.id

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        outbox_count = int(
                            conn.execute(
                                sa.select(sa.func.count())
                                .select_from(TenantOutbox)
                                .where(TenantOutbox.business_op_id == queued_run.id)
                            ).scalar_one()
                        )
                        assert outbox_count == 1
                finally:
                    eng.dispose()

                # 经 app.tasks.analysis_schedules.run_analysis_schedule_task 薄封装执行该入队任务
                monkeypatch.setattr(
                    analysis_service,
                    "execute_queued_schedule_run",
                    schedules_service.execute_queued_schedule_run,
                    raising=False,
                )

                async def _exec_task_worker() -> str:
                    p_eng = create_async_engine(url, poolclass=NullPool)
                    try:
                        p_sf = async_sessionmaker(p_eng, expire_on_commit=False)
                        rt = TaskRuntimeContext(
                            platform_session_factory=p_sf,
                            file_storage_root=storage_root,
                            platform_database_url=url,
                            secret_box=box,
                            app_env=AppEnv.TEST,
                        )
                        with bind_task_runtime(rt):
                            task_payload = schedule_task_mod.AnalysisScheduleTaskPayload(
                                payload_version=1,
                                tenant_id=tenant_a.tenant_id,
                                schedule_id=created.id,
                                run_id=queued_run.id,
                            )
                            return await schedule_task_mod.run_analysis_schedule_task.handler(task_payload)
                    finally:
                        await p_eng.dispose()

                task_status_str = asyncio.run(_exec_task_worker())
                assert task_status_str == AnalysisScheduleRunStatus.SUCCEEDED.value

                # 测试 derived_refresh 调度 + on_source_update 自动触发与幂等去重
                derived_ds = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: derived_service.create_derived_dataset(
                            ctx,
                            db,
                            p,
                            payload=p2a.DerivedDatasetCreate(
                                name="华东汇总派生集",
                                project_id=project_id,
                                canvas_id=canvas_id,
                                canvas_version=canvas_ver,
                                node_id="agg",
                                port="output",
                                run_id=uuid4(),
                            ),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                derived_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="数据更新自动刷新派生集",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.DERIVED_REFRESH,
                                derived_dataset_id=derived_ds.id,
                                trigger_kind=AnalysisScheduleTriggerKind.ON_SOURCE_UPDATE,
                            ),
                            clock=clock,
                        ),
                    )
                )
                assert derived_sched.next_run_at is None

                src_upd_runs_1 = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda _ctx, db, p: schedules_service.trigger_on_source_update_schedules(
                            db,
                            p,
                            tenant_id=tenant_a.tenant_id,
                            dataset_id=ds_uuid,
                            source_version=2,
                            enqueue_only=False,
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert len(src_upd_runs_1) == 1
                assert src_upd_runs_1[0].status is AnalysisScheduleRunStatus.SUCCEEDED
                assert src_upd_runs_1[0].result_summary["snapshot_version"] == 2
                assert src_upd_runs_1[0].delivered_at is not None

                src_upd_runs_2 = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda _ctx, db, p: schedules_service.trigger_on_source_update_schedules(
                            db,
                            p,
                            tenant_id=tenant_a.tenant_id,
                            dataset_id=ds_uuid,
                            source_version=2,
                            enqueue_only=False,
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert len(src_upd_runs_2) == 1
                assert src_upd_runs_2[0].deduplicated is True
                assert src_upd_runs_2[0].id == src_upd_runs_1[0].id
                assert src_upd_runs_2[0].result_summary["snapshot_version"] == 2

                # =====================================================================
                # 验收 5：自动定期报告人工复核门禁（pending_review -> approve 发布不可变快照 / reject 驳回不发布）
                # =====================================================================
                report_created = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.create_report(
                            ctx,
                            db,
                            p,
                            payload=p2d.ReportCreate(
                                title="华东门店定期经营报告",
                                project_id=project_id,
                                mode=AnalysisReportMode.STATIC,
                                blocks=[
                                    p2d.ReportBlock(
                                        block_id="blk_intro",
                                        block_type="text",
                                        title="本期说明",
                                        content="自动化定期报告待人工复核后正式对外发布。",
                                    ),
                                    p2d.ReportBlock(
                                        block_id="blk_table",
                                        block_type="canvas_table",
                                        title="城市汇总表",
                                        canvas_id=canvas_id,
                                        node_id="agg",
                                        port="output",
                                    ),
                                ],
                            ),
                            clock=clock,
                        ),
                    )
                )
                report_id = report_created.id

                auto_rpt_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="每周一自动生成经营报告",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.AUTO_REPORT,
                                report_id=report_id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 8 * * 1",
                                timezone="Asia/Shanghai",
                            ),
                            clock=clock,
                        ),
                    )
                )

                # 触发自动报告调度：必须停留在 pending_review、delivered_at 为空、latest_published_version 保持 0
                pending_run = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=auto_rpt_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="auto-rpt-approve-1"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert pending_run.status is AnalysisScheduleRunStatus.PENDING_REVIEW
                assert pending_run.delivered_at is None
                assert pending_run.published_snapshot_version is None
                assert pending_run.draft_report_snapshot is not None
                assert pending_run.draft_report_snapshot["report_id"] == str(report_id)
                assert len(pending_run.draft_report_snapshot["block_summaries"]) == 2
                assert len(pending_run.draft_report_snapshot["source_versions"]) == 1

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        rep_ver = int(
                            conn.execute(
                                sa.select(AnalysisReport.latest_published_version).where(AnalysisReport.id == report_id)
                            ).scalar_one()
                        )
                        snap_cnt = int(
                            conn.execute(
                                sa.select(sa.func.count())
                                .select_from(AnalysisReportSnapshot)
                                .where(AnalysisReportSnapshot.report_id == report_id)
                            ).scalar_one()
                        )
                        assert rep_ver == 0
                        assert snap_cnt == 0
                finally:
                    eng.dispose()

                # 服务账号与排障会话禁止执行人工复核审批
                with pytest.raises(AppError) as sa_rev_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=None,
                            employee_id=owner_emp,
                            service_account_id=uuid4(),
                            fn=lambda ctx, db, p: schedules_service.review_auto_report_run(
                                ctx,
                                db,
                                p,
                                schedule_id=auto_rpt_sched.id,
                                run_id=pending_run.id,
                                payload=dto.ReviewScheduleRunRequest(action="approve"),
                                clock=clock,
                            ),
                        )
                    )
                assert sa_rev_exc.value.code is ErrorCode.PERMISSION_DENIED

                with pytest.raises(AppError) as sup_rev_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            support_session=True,
                            fn=lambda ctx, db, p: schedules_service.review_auto_report_run(
                                ctx,
                                db,
                                p,
                                schedule_id=auto_rpt_sched.id,
                                run_id=pending_run.id,
                                payload=dto.ReviewScheduleRunRequest(action="approve"),
                                clock=clock,
                            ),
                        )
                    )
                assert sup_rev_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 人类管理员赵磊批准复核 -> 发布不可变 AnalysisReportSnapshot v1、status="published"、delivered_at 落账
                approve_clock = _fixed_clock(datetime(2026, 12, 15, 1, 15, 0, tzinfo=UTC))
                approved_run = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.review_auto_report_run(
                            ctx,
                            db,
                            p,
                            schedule_id=auto_rpt_sched.id,
                            run_id=pending_run.id,
                            payload=dto.ReviewScheduleRunRequest(
                                action="approve",
                                review_note="核对汇总口径一致，批准正式发布",
                            ),
                            clock=approve_clock,
                        ),
                    )
                )
                assert approved_run.status is AnalysisScheduleRunStatus.PUBLISHED
                assert approved_run.published_snapshot_version == 1
                assert approved_run.reviewed_by_employee_id == owner_emp
                assert approved_run.reviewed_at == datetime(2026, 12, 15, 1, 15, 0, tzinfo=UTC)
                assert approved_run.delivered_at == datetime(2026, 12, 15, 1, 15, 0, tzinfo=UTC)

                # 发布的不可变快照可被 reports_service 正常复核读取
                pub_snap = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.get_report_snapshot(
                            ctx, db, p, report_id=report_id, publish_version=1
                        ),
                    )
                )
                assert pub_snap.publish_version == 1
                tbl_blk = next(b for b in pub_snap.frozen_blocks if b.block_id == "blk_table")
                assert tbl_blk.rows[0]["sum_price"] == pytest.approx(100.0)

                # 已发布运行记录禁止再次复核（422 Fail-Fast）
                with pytest.raises(AppError) as re_review_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.review_auto_report_run(
                                ctx,
                                db,
                                p,
                                schedule_id=auto_rpt_sched.id,
                                run_id=pending_run.id,
                                payload=dto.ReviewScheduleRunRequest(action="approve"),
                                clock=approve_clock,
                            ),
                        )
                    )
                assert re_review_exc.value.code is ErrorCode.VALIDATION_FAILED

                # reject 分支：触发第 2 轮草稿并由人类驳回 -> failed + review_rejected + 不发布快照 + 手机号脱敏
                pending_run_2 = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=auto_rpt_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="auto-rpt-reject-2"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert pending_run_2.status is AnalysisScheduleRunStatus.PENDING_REVIEW

                rejected_run = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.review_auto_report_run(
                            ctx,
                            db,
                            p,
                            schedule_id=auto_rpt_sched.id,
                            run_id=pending_run_2.id,
                            payload=dto.ReviewScheduleRunRequest(
                                action="reject",
                                review_note="口径需核实，请联系13812345678复核",
                            ),
                            clock=approve_clock,
                        ),
                    )
                )
                assert rejected_run.status is AnalysisScheduleRunStatus.FAILED
                assert rejected_run.error_code == "review_rejected"
                assert rejected_run.delivered_at is None
                assert rejected_run.published_snapshot_version is None
                assert rejected_run.reviewed_by_employee_id == owner_emp
                assert rejected_run.error_message is not None
                assert "13812345678" not in rejected_run.error_message
                assert "138****5678" in rejected_run.error_message

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        rep_ver_after_reject = int(
                            conn.execute(
                                sa.select(AnalysisReport.latest_published_version).where(AnalysisReport.id == report_id)
                            ).scalar_one()
                        )
                        assert rep_ver_after_reject == 1
                        review_audits = conn.execute(
                            sa.select(TenantAuditEvent.outcome, TenantAuditEvent.detail)
                            .where(TenantAuditEvent.action == TenantAuditAction.ANALYSIS_SCHEDULE_REVIEW.value)
                            .order_by(TenantAuditEvent.occurred_at.asc())
                        ).all()
                        decisions = [(row[0], row[1]["decision"], row[1]["publish_version"]) for row in review_audits]
                        assert ("allowed", "approve", 1) in decisions
                        assert ("allowed", "reject", None) in decisions
                finally:
                    eng.dispose()

                # =====================================================================
                # 验收 3：撤权阻断（撤销数据集 / 撤销报告 export / 移出项目 -> blocked_revoked + revoked + DENIED）
                # =====================================================================
                # 李华创建两条调度（画布调度 S_ds、自动报告调度 S_rpt）与一条用于移出项目测试的调度 S_proj
                editor_ds_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=editor_acc.account_id,
                        employee_id=editor_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="李华的画布调度",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.CANVAS_RUN,
                                canvas_id=canvas_id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 11 * * *",
                            ),
                            clock=clock,
                        ),
                    )
                )
                editor_rpt_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=editor_acc.account_id,
                        employee_id=editor_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="李华的自动报告调度",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.AUTO_REPORT,
                                report_id=report_id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 12 * * *",
                            ),
                            clock=clock,
                        ),
                    )
                )
                editor_proj_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=editor_acc.account_id,
                        employee_id=editor_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="李华的项目隔离调度",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.CANVAS_RUN,
                                canvas_id=canvas_id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 13 * * *",
                            ),
                            clock=clock,
                        ),
                    )
                )

                # 3a. 撤销李华的 export 权限（保留 read/run）：自动报告调度（需 run ∩ export）立即被阻断！
                resp_no_exp = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=owner_headers,
                    json={
                        "version": ds_ver,
                        "policies": [
                            {
                                "project_id": str(project_id),
                                "grantee_type": "employee",
                                "grantee_id": str(owner_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": full_ops,
                            },
                            {
                                "project_id": str(project_id),
                                "grantee_type": "employee",
                                "grantee_id": str(editor_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run"],
                            },
                        ],
                    },
                )
                assert resp_no_exp.status_code == 200, resp_no_exp.text
                ds_ver += 1

                blocked_rpt = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=editor_acc.account_id,
                        employee_id=editor_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=editor_rpt_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="revoked-export-rpt"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert blocked_rpt.status is AnalysisScheduleRunStatus.BLOCKED_REVOKED
                assert blocked_rpt.delivered_at is None
                assert blocked_rpt.draft_report_snapshot is None

                # 同时验证：缺少 export 权限的李华尝试批准赵磊刚生成的待复核自动报告草稿时，必被 run ∩ export 门禁拒绝！
                pending_for_rev_check = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=auto_rpt_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="auto-rpt-reviewer-no-export"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert pending_for_rev_check.status is AnalysisScheduleRunStatus.PENDING_REVIEW
                with pytest.raises(AppError) as reviewer_no_exp_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=editor_acc.account_id,
                            employee_id=editor_emp,
                            fn=lambda ctx, db, p: schedules_service.review_auto_report_run(
                                ctx,
                                db,
                                p,
                                schedule_id=auto_rpt_sched.id,
                                run_id=pending_for_rev_check.id,
                                payload=dto.ReviewScheduleRunRequest(action="approve"),
                                clock=clock,
                            ),
                        )
                    )
                assert reviewer_no_exp_exc.value.code is ErrorCode.PERMISSION_DENIED

                # 3b. 完全撤销李华对数据集 ds_id 的授权：画布调度立即阻断并置调度为 revoked
                resp_no_ds = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=owner_headers,
                    json={
                        "version": ds_ver,
                        "policies": [
                            {
                                "project_id": str(project_id),
                                "grantee_type": "employee",
                                "grantee_id": str(owner_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": full_ops,
                            }
                        ],
                    },
                )
                assert resp_no_ds.status_code == 200, resp_no_ds.text
                ds_ver += 1

                blocked_ds = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=editor_acc.account_id,
                        employee_id=editor_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=editor_ds_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="revoked-ds-run"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert blocked_ds.status is AnalysisScheduleRunStatus.BLOCKED_REVOKED
                assert blocked_ds.delivered_at is None
                assert blocked_ds.error_code == "permission_revoked"

                # 3c. 将李华移出项目（即使先恢复其数据集权限，移出项目后仍必被阻断！）
                resp_restore_ds = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=owner_headers,
                    json={
                        "version": ds_ver,
                        "policies": [
                            {
                                "project_id": str(project_id),
                                "grantee_type": "employee",
                                "grantee_id": str(owner_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": full_ops,
                            },
                            {
                                "project_id": str(project_id),
                                "grantee_type": "employee",
                                "grantee_id": str(editor_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": full_ops,
                            },
                        ],
                    },
                )
                assert resp_restore_ds.status_code == 200, resp_restore_ds.text
                ds_ver += 1

                rm_member_resp = client.put(
                    f"{ANALYSIS}/projects/{project_id}/members",
                    headers=owner_headers,
                    json={"version": project_ver, "members": []},
                )
                assert rm_member_resp.status_code == 200, rm_member_resp.text
                project_ver = int(rm_member_resp.json()["version"])

                blocked_proj = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=editor_proj_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="revoked-proj-run"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert blocked_proj.status is AnalysisScheduleRunStatus.BLOCKED_REVOKED
                assert blocked_proj.delivered_at is None
                assert blocked_proj.error_code == "permission_revoked"

                # 核对数据库中三条被撤权调度均已标为 revoked，且均写入了 DENIED 审计
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        statuses = dict(
                            conn.execute(
                                sa.select(AnalysisSchedule.id, AnalysisSchedule.status).where(
                                    AnalysisSchedule.id.in_(
                                        [editor_rpt_sched.id, editor_ds_sched.id, editor_proj_sched.id]
                                    )
                                )
                            ).all()
                        )
                        assert statuses[editor_rpt_sched.id] == AnalysisScheduleStatus.REVOKED.value
                        assert statuses[editor_ds_sched.id] == AnalysisScheduleStatus.REVOKED.value
                        assert statuses[editor_proj_sched.id] == AnalysisScheduleStatus.REVOKED.value

                        denied_keys = {
                            str(row[0]["idempotency_key"])
                            for row in conn.execute(
                                sa.select(TenantAuditEvent.detail).where(
                                    TenantAuditEvent.action == TenantAuditAction.ANALYSIS_SCHEDULE_RUN.value,
                                    TenantAuditEvent.outcome == "denied",
                                )
                            ).all()
                        }
                        assert {"revoked-export-rpt", "revoked-ds-run", "revoked-proj-run"}.issubset(denied_keys)
                finally:
                    eng.dispose()

                # 删除调度校验
                deleted = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.delete_schedule(
                            ctx, db, p, schedule_id=mutable_sched.id, clock=clock
                        ),
                    )
                )
                assert deleted.id == mutable_sched.id

                # 确认运行台账列表查询正常返回
                run_list = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.list_schedule_runs(ctx, db, p, schedule_id=created.id),
                    )
                )
                assert len(run_list.items) >= 2
                assert any(r.idempotency_key == "idem-proof-001" for r in run_list.items)
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_phase3_schedule_security_and_real_triggers_regression(platform_admin_url: str) -> None:
    """回归：台账去行防越权 + 独立草稿实时复核 + 参数覆盖防代理 + Cron 到期分发 + 真实数据源更新自动入队。"""
    base_dt = datetime(2026, 12, 16, 0, 50, 0, tzinfo=UTC)
    clock = _fixed_clock(base_dt)

    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        try:
            tenant_a = sample.tenants["A"]
            tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
            settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())
            box = SecretBox(settings.config_encryption_key.get_secret_value())

            owner_acc = sample.accounts["赵磊"]
            editor_acc = sample.accounts["李华"]
            viewer_acc = sample.accounts["王芳"]

            owner_emp = owner_acc.employee_ids_by_tenant["A"]
            editor_emp = editor_acc.employee_ids_by_tenant["A"]
            viewer_emp = viewer_acc.employee_ids_by_tenant["A"]

            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=owner_emp,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ORG_DEPARTMENT_READ,
                    USER_EMPLOYEE_READ,
                ],
            )
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=editor_emp,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                ],
            )
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=viewer_emp,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_DATASET_READ,
                ],
            )

            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                owner_headers = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))

                # 1. 创建项目：Owner=owner_emp，Editor=editor_emp（全行），Viewer=viewer_emp（无 all_rows）
                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=owner_headers,
                    json={
                        "name": "三期安全与自动触发回归项目",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(editor_emp), "role": "editor"},
                            {"grantee_type": "employee", "grantee_id": str(viewer_emp), "role": "viewer"},
                        ],
                    },
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = UUID(proj_resp.json()["id"])

                full_ops = ["read", "run", "edit", "code", "combine", "export"]
                # 文件数据集：owner 与 editor 拥有 all_rows；viewer 无该数据集策略（权限显著窄于 owner）
                ds_id, ds_ver = _create_file_dataset_via_api(
                    client,
                    owner_headers,
                    name="华东敏感报价表",
                    csv_text="city,store,price\n绝密城市A,门店01,888\n绝密城市A,门店02,112\n",
                    project_id=str(project_id),
                    policies=[
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(owner_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": full_ops,
                        },
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(editor_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": full_ops,
                        },
                    ],
                )
                canvas_id, canvas_ver = _save_agg_canvas_via_api(
                    client,
                    owner_headers,
                    name="报价汇总画布",
                    dataset_id=ds_id,
                    project_id=str(project_id),
                )

                report_created = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.create_report(
                            ctx,
                            db,
                            p,
                            payload=p2d.ReportCreate(
                                title="报价定期报告",
                                project_id=project_id,
                                mode=AnalysisReportMode.STATIC,
                                blocks=[
                                    p2d.ReportBlock(
                                        block_id="blk_tbl",
                                        block_type="canvas_table",
                                        title="报价汇总表",
                                        canvas_id=canvas_id,
                                        node_id="agg",
                                        port="output",
                                    ),
                                ],
                            ),
                            clock=clock,
                        ),
                    )
                )
                report_id = report_created.id

                auto_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="定期报价自动报告",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.AUTO_REPORT,
                                report_id=report_id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 9 * * *",
                                timezone="Asia/Shanghai",
                            ),
                            clock=clock,
                        ),
                    )
                )

                # 2. 阻塞项 1 验证：
                # (a) 保留前缀 sched: 禁止外部手填
                with pytest.raises(ValidationError):
                    dto.TriggerScheduleRequest(idempotency_key="sched:forged:cron:20261216T0100")

                # (b) 项目只读成员禁止触发调度；非负责人协作者禁止携带 parameter_overrides
                with pytest.raises(AppError) as viewer_trig_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=viewer_acc.account_id,
                            employee_id=viewer_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=auto_sched.id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="viewer-try"),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert viewer_trig_exc.value.code is ErrorCode.PERMISSION_DENIED

                with pytest.raises(AppError) as override_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=editor_acc.account_id,
                            employee_id=editor_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=auto_sched.id,
                                payload=dto.TriggerScheduleRequest(
                                    idempotency_key="editor-override-try",
                                    parameter_overrides={"region": "华东"},
                                ),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert override_exc.value.code is ErrorCode.PERMISSION_DENIED
                assert (override_exc.value.detail or {}).get("reason") == "schedule_override_owner_only"

                # (c) 负责人生成草稿：低权限 viewer 读台账无明细、读草稿 403 且写拒绝审计；全权 editor 可读并写放行审计
                pending = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=auto_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="owner-draft-01"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert pending.status is AnalysisScheduleRunStatus.PENDING_REVIEW
                assert pending.draft_report_snapshot is not None
                assert "frozen_blocks" not in pending.draft_report_snapshot
                assert "绝密城市A" not in pending.model_dump_json()

                viewer_runs = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=viewer_acc.account_id,
                        employee_id=viewer_emp,
                        fn=lambda ctx, db, p: schedules_service.list_schedule_runs(
                            ctx, db, p, schedule_id=auto_sched.id
                        ),
                    )
                )
                assert len(viewer_runs.items) == 1
                assert "frozen_blocks" not in (viewer_runs.items[0].draft_report_snapshot or {})
                assert "绝密城市A" not in viewer_runs.model_dump_json()

                with pytest.raises(AppError) as viewer_draft_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=viewer_acc.account_id,
                            employee_id=viewer_emp,
                            fn=lambda ctx, db, p: schedules_service.get_schedule_run_draft(
                                ctx, db, p, schedule_id=auto_sched.id, run_id=pending.id
                            ),
                        )
                    )
                assert viewer_draft_exc.value.code is ErrorCode.PERMISSION_DENIED

                editor_draft = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=editor_acc.account_id,
                        employee_id=editor_emp,
                        fn=lambda ctx, db, p: schedules_service.get_schedule_run_draft(
                            ctx, db, p, schedule_id=auto_sched.id, run_id=pending.id
                        ),
                    )
                )
                assert editor_draft.run_id == pending.id
                frozen_tbl = editor_draft.draft_report_snapshot["frozen_blocks"][0]
                assert frozen_tbl["rows"][0]["city"] == "绝密城市A"
                assert frozen_tbl["rows"][0]["sum_price"] == pytest.approx(1000.0)

                # 核实草稿查看的 DENIED 与 ALLOWED 审计均已独立提交
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        audit_outcomes = {
                            str(row[0])
                            for row in conn.execute(
                                sa.select(TenantAuditEvent.outcome).where(
                                    TenantAuditEvent.action == TenantAuditAction.ANALYSIS_REPORT_SNAPSHOT_READ.value,
                                    TenantAuditEvent.target_id == str(pending.id),
                                )
                            ).all()
                        }
                        assert {"denied", "allowed"}.issubset(audit_outcomes)
                finally:
                    eng.dispose()

                # (d) 报告在草稿生成后发生编辑变更 -> approve 必须返回 409 OBJECT_VERSION_CONFLICT
                asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: reports_service.update_report(
                            ctx,
                            db,
                            p,
                            report_id=report_id,
                            payload=p2d.ReportUpdate(version=1, title="已修改的定期报告标题"),
                            clock=clock,
                        ),
                    )
                )
                with pytest.raises(AppError) as stale_approve_exc:
                    asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.review_auto_report_run(
                                ctx,
                                db,
                                p,
                                schedule_id=auto_sched.id,
                                run_id=pending.id,
                                payload=dto.ReviewScheduleRunRequest(action="approve"),
                                clock=clock,
                            ),
                        )
                    )
                assert stale_approve_exc.value.code is ErrorCode.OBJECT_VERSION_CONFLICT
                assert (stale_approve_exc.value.detail or {}).get("reason") == "report_version_changed"

                # 3. 阻塞项 2 验证 A：Cron 到期分发器 -> 租户发件箱 -> 队列执行 -> 台账幂等
                cron_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="每日九点画布刷新",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.CANVAS_RUN,
                                canvas_id=canvas_id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 9 * * *",
                                timezone="Asia/Shanghai",
                            ),
                            clock=clock,
                        ),
                    )
                )
                # 推进时钟到 09:00 Asia/Shanghai（01:00 UTC）触发到期巡检
                due_dt = datetime(2026, 12, 16, 1, 0, 5, tzinfo=UTC)
                due_clock = _fixed_clock(due_dt)

                async def _dispatch_and_execute() -> tuple[
                    int, int, dto.ScheduleRunItem | None, dto.ScheduleRunItem | None
                ]:
                    p_eng = create_async_engine(url, poolclass=NullPool)
                    try:
                        p_sf = async_sessionmaker(p_eng, expire_on_commit=False)
                        dispatched_1 = await schedules_service.dispatch_due_analysis_schedules(p_sf, clock=due_clock)
                        dispatched_2 = await schedules_service.dispatch_due_analysis_schedules(p_sf, clock=due_clock)
                        eng_sync = create_engine(tenant_a_db_url, poolclass=NullPool)
                        try:
                            with eng_sync.connect() as conn:
                                run_row = conn.execute(
                                    sa.select(
                                        AnalysisScheduleRun.id,
                                        AnalysisScheduleRun.status,
                                        AnalysisScheduleRun.trigger_source,
                                        AnalysisScheduleRun.outbox_id,
                                    ).where(AnalysisScheduleRun.schedule_id == cron_sched.id)
                                ).one()
                                queued_run_id = run_row[0]
                                assert run_row[1] == AnalysisScheduleRunStatus.QUEUED.value
                                assert run_row[2] == "cron"
                                assert run_row[3] is not None
                                outbox_exists = conn.execute(
                                    sa.select(TenantOutbox.id).where(
                                        TenantOutbox.business_op_id == run_row[3],
                                        TenantOutbox.task_name == dto.ANALYSIS_SCHEDULE_TASK_NAME,
                                    )
                                ).scalar_one_or_none()
                                assert outbox_exists is not None
                                new_next_run = conn.execute(
                                    sa.select(AnalysisSchedule.next_run_at).where(AnalysisSchedule.id == cron_sched.id)
                                ).scalar_one()
                                assert new_next_run is not None
                                assert new_next_run > due_dt
                        finally:
                            eng_sync.dispose()
                        exec_1 = await schedules_service.execute_queued_schedule_run(
                            p_sf,
                            tenant_id=tenant_a.tenant_id,
                            schedule_id=cron_sched.id,
                            run_id=queued_run_id,
                            box=box,
                            settings=settings,
                            clock=due_clock,
                        )
                        exec_2 = await schedules_service.execute_queued_schedule_run(
                            p_sf,
                            tenant_id=tenant_a.tenant_id,
                            schedule_id=cron_sched.id,
                            run_id=queued_run_id,
                            box=box,
                            settings=settings,
                            clock=due_clock,
                        )
                        return dispatched_1, dispatched_2, exec_1, exec_2
                    finally:
                        await p_eng.dispose()

                d1, d2, q_exec_1, q_exec_2 = asyncio.run(_dispatch_and_execute())
                assert d1 >= 1
                assert d2 == 0
                assert q_exec_1 is not None
                assert q_exec_1.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert q_exec_1.delivered_at is not None
                assert q_exec_2 is not None
                assert q_exec_2.deduplicated is True
                assert q_exec_2.id == q_exec_1.id

                # 3b. 完整周期调度贯通回归：Procrastinate PeriodicDeferrer 注入 timestamp ->
                #     worker 执行 analysis.dispatch_due_schedules -> 写 tenant_outbox ->
                #     relay_all_ready_tenants_once 转交平台队列 -> worker 消费 analysis.run_schedule 成功交付
                async def _exercise_periodic_worker_e2e() -> tuple[str, int, str, bool]:
                    from procrastinate.periodic import PeriodicDeferrer

                    from app.tasks.app import TASK_MODULE_PATHS, create_procrastinate_app, import_task_modules
                    from app.tasks.outbox_relay import relay_all_ready_tenants_once
                    from app.tasks.worker import drain_queued_tasks_once

                    import_task_modules(TASK_MODULE_PATHS)

                    eng_sync_e2e = create_engine(tenant_a_db_url, poolclass=NullPool)
                    try:
                        with eng_sync_e2e.begin() as conn:
                            conn.execute(
                                sa.update(AnalysisSchedule)
                                .where(AnalysisSchedule.id == cron_sched.id)
                                .values(next_run_at=datetime.now(UTC) - timedelta(minutes=2))
                            )
                    finally:
                        eng_sync_e2e.dispose()

                    proc_app = create_procrastinate_app(url)
                    periodic_task = proc_app.periodic_registry.periodic_tasks[
                        (dto.ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME, "")
                    ]
                    scheduled_ts = int(datetime.now(UTC).timestamp())
                    async with proc_app.open_async():
                        await PeriodicDeferrer(proc_app.periodic_registry).defer_jobs([(periodic_task, scheduled_ts)])

                    await drain_queued_tasks_once(
                        url,
                        concurrency=1,
                        file_storage_root=settings.file_storage_root,
                        secret_box=box,
                        app_env=AppEnv.TEST,
                    )

                    p_eng = create_async_engine(url, poolclass=NullPool)
                    try:
                        p_sf = async_sessionmaker(p_eng, expire_on_commit=False)
                        relay_summary = await relay_all_ready_tenants_once(p_sf)
                    finally:
                        await p_eng.dispose()

                    await drain_queued_tasks_once(
                        url,
                        concurrency=1,
                        file_storage_root=settings.file_storage_root,
                        secret_box=box,
                        app_env=AppEnv.TEST,
                    )

                    p_sync = create_engine(url, poolclass=NullPool)
                    try:
                        with p_sync.connect() as conn:
                            dispatch_job_status = str(
                                conn.execute(
                                    sa.text(
                                        "SELECT status::text FROM procrastinate_jobs "
                                        "WHERE task_name = :task_name ORDER BY id DESC LIMIT 1"
                                    ),
                                    {"task_name": dto.ANALYSIS_SCHEDULE_DISPATCH_TASK_NAME},
                                ).scalar_one()
                            )
                    finally:
                        p_sync.dispose()

                    t_sync = create_engine(tenant_a_db_url, poolclass=NullPool)
                    try:
                        with t_sync.connect() as conn:
                            latest_run = conn.execute(
                                sa.select(
                                    AnalysisScheduleRun.id,
                                    AnalysisScheduleRun.status,
                                    AnalysisScheduleRun.delivered_at,
                                )
                                .where(
                                    AnalysisScheduleRun.schedule_id == cron_sched.id,
                                    AnalysisScheduleRun.id != q_exec_1.id,
                                )
                                .order_by(AnalysisScheduleRun.created_at.desc(), AnalysisScheduleRun.id.desc())
                                .limit(1)
                            ).one()
                    finally:
                        t_sync.dispose()

                    return (
                        dispatch_job_status,
                        relay_summary.relayed_count,
                        str(latest_run[1]),
                        latest_run[2] is not None,
                    )

                e2e_dispatch_status, e2e_relayed, e2e_run_status, e2e_delivered = asyncio.run(
                    _exercise_periodic_worker_e2e()
                )
                assert e2e_dispatch_status == "succeeded"
                assert e2e_relayed >= 1
                assert e2e_run_status == AnalysisScheduleRunStatus.SUCCEEDED.value
                assert e2e_delivered is True

                # 4. 阻塞项 2 验证 B：真实文件集追加批次 & 真实派生集刷新自动将匹配的 on_source_update 调度写入发件箱
                derived_ds = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: derived_service.create_derived_dataset(
                            ctx,
                            db,
                            p,
                            payload=p2a.DerivedDatasetCreate(
                                name="下游派生集",
                                project_id=project_id,
                                canvas_id=canvas_id,
                                canvas_version=canvas_ver,
                                node_id="agg",
                                port="output",
                                run_id=uuid4(),
                            ),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                on_upd_derived_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="文件集追加自动触发派生刷新",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.DERIVED_REFRESH,
                                derived_dataset_id=derived_ds.id,
                                trigger_kind=AnalysisScheduleTriggerKind.ON_SOURCE_UPDATE,
                            ),
                            clock=clock,
                        ),
                    )
                )
                # 通过真实 HTTP 接口向文件数据集追加批次 -> 同一事务自动为 on_upd_derived_sched 写入 queued 台账与发件箱
                batch_resp = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=owner_headers,
                    json={
                        "expected_version": ds_ver,
                        "original_filename": "batch2.csv",
                        "batch_label": "新增批次2",
                        "xlsx": _b64("city,store,price\n绝密城市A,门店03,50\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "store", "kind": "dimension"},
                            {"index": 3, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert batch_resp.status_code == 200, batch_resp.text

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        upd_runs = conn.execute(
                            sa.select(
                                AnalysisScheduleRun.id,
                                AnalysisScheduleRun.status,
                                AnalysisScheduleRun.trigger_source,
                                AnalysisScheduleRun.outbox_id,
                            ).where(AnalysisScheduleRun.schedule_id == on_upd_derived_sched.id)
                        ).all()
                        assert len(upd_runs) == 1
                        assert upd_runs[0][1] == AnalysisScheduleRunStatus.QUEUED.value
                        assert upd_runs[0][2] == "source_update"
                        assert upd_runs[0][3] is not None
                        ob = conn.execute(
                            sa.select(TenantOutbox.id).where(TenantOutbox.business_op_id == upd_runs[0][3])
                        ).scalar_one_or_none()
                        assert ob is not None
                finally:
                    eng.dispose()

                # 刷新派生集本身不得无限自触发其自身的 derived_refresh 调度
                refreshed = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: derived_service.refresh_derived_dataset(
                            ctx,
                            db,
                            p,
                            dataset_id=derived_ds.id,
                            payload=p2a.DerivedDatasetRefresh(expected_version=derived_ds.version, run_id=uuid4()),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert refreshed.snapshot_version == 2
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        after_self_count = int(
                            conn.execute(
                                sa.select(sa.func.count())
                                .select_from(AnalysisScheduleRun)
                                .where(AnalysisScheduleRun.schedule_id == on_upd_derived_sched.id)
                            ).scalar_one()
                        )
                        assert after_self_count == 1
                finally:
                    eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_p3_astra_r1_derived_tx_atomicity_stale_recovery_procrastinate_retry_and_report_version_guard(
    platform_admin_url: str,
) -> None:
    """Astra R1 阻塞项 1 & 5 回归：派生刷新单事务原子提交、提交前撤权回滚、
    僵死 running 恢复、Procrastinate 重试与 report_version 强校验。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        enc_key = generate_encryption_key()
        box = SecretBox(enc_key)
        settings = _make_settings(url, secrets.token_hex(32), enc_key)

        owner_acc = sample.accounts["赵磊"]
        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=owner_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                USER_EMPLOYEE_READ,
                ORG_DEPARTMENT_READ,
            ],
        )

        app = create_app(settings=settings)
        t0 = datetime(2026, 12, 16, 1, 0, 0, tzinfo=UTC)
        clock = _fixed_clock(t0)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_headers = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))

                proj_resp = client.post(f"{ANALYSIS}/projects", headers=owner_headers, json={"name": "R1原子性项目"})
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = UUID(proj_resp.json()["id"])

                ds_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=owner_headers,
                    json={
                        "name": "R1市场底表",
                        "project_id": str(project_id),
                        "original_filename": "r1_base.csv",
                        "batch_label": "首批",
                        "xlsx": _b64("brand,revenue\nBrandA,120\nBrandB,280\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "brand", "kind": "dimension"},
                            {"index": 2, "name": "revenue", "kind": "measure"},
                        ],
                        "policies": [
                            {
                                "project_id": str(project_id),
                                "grantee_type": "employee",
                                "grantee_id": str(owner_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "export"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert ds_resp.status_code == 200, ds_resp.text
                ds_id = ds_resp.json()["id"]

                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "name": "R1汇总画布",
                        "project_id": str(project_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_id},
                                },
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand"],
                                        "measures": [{"op": "sum", "column": "revenue", "alias": "total_rev"}],
                                        "display": "table",
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = UUID(canvas_resp.json()["id"])

                # 创建派生数据集（初始快照 v1）及其 DERIVED_REFRESH 调度
                derived_ds = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: derived_service.create_derived_dataset(
                            ctx,
                            db,
                            p,
                            payload=p2a.DerivedDatasetCreate(
                                name="R1原子派生集",
                                project_id=project_id,
                                canvas_id=canvas_id,
                                canvas_version=1,
                                node_id="agg",
                                port="output",
                                run_id=uuid4(),
                            ),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert derived_ds.snapshot_version == 1

                derived_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="R1派生原子刷新调度",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.DERIVED_REFRESH,
                                derived_dataset_id=derived_ds.id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 8 * * *",
                            ),
                            clock=clock,
                        ),
                    )
                )

                # --- Blocker 1a: 提交边界故障必须回滚派生快照与文件且绝不触发 on_deliver，重试仅产出 v2 ---
                deliver_called_on_rollback = 0

                async def _count_on_deliver(_sched: AnalysisSchedule, _run: AnalysisScheduleRun) -> None:
                    nonlocal deliver_called_on_rollback
                    deliver_called_on_rollback += 1

                async def _run_derived_commit_boundary_failure() -> dto.ScheduleRunItem:
                    async def _wrapped(ctx: TenantContext, db: AsyncSession, p: AsyncSession) -> dto.ScheduleRunItem:
                        orig_commit = db.commit
                        orig_refresh = derived_service.refresh_derived_dataset
                        armed = False
                        fired = False

                        def _arm() -> None:
                            nonlocal armed
                            armed = True

                        _refresh_arming = _make_arming_refresh(orig_refresh, _arm)

                        async def _fail_on_armed_commit() -> None:
                            nonlocal fired
                            if armed and not fired:
                                fired = True
                                raise RuntimeError("模拟提交边界数据库瞬时异常")
                            await orig_commit()

                        with (
                            patch.object(derived_service, "refresh_derived_dataset", side_effect=_refresh_arming),
                            patch.object(db, "commit", side_effect=_fail_on_armed_commit),
                        ):
                            res = await schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=derived_sched.id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="derived-atomic-001"),
                                box=box,
                                settings=settings,
                                clock=clock,
                                on_deliver=_count_on_deliver,
                            )
                        assert fired is True
                        return res

                    return await _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=_wrapped,
                    )

                fail_derived = asyncio.run(_run_derived_commit_boundary_failure())
                assert fail_derived.status is AnalysisScheduleRunStatus.FAILED
                assert fail_derived.delivered_at is None
                assert fail_derived.attempt_count == 1
                assert deliver_called_on_rollback == 0

                # 核验派生快照仍严格停留在 v1（未提交幻影 v2 快照）
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        snaps_after_fail = (
                            conn.execute(
                                sa.select(AnalysisDerivedSnapshot.snapshot_version)
                                .where(AnalysisDerivedSnapshot.dataset_id == derived_ds.id)
                                .order_by(AnalysisDerivedSnapshot.snapshot_version.asc())
                            )
                            .scalars()
                            .all()
                        )
                        assert snaps_after_fail == [1]
                finally:
                    eng.dispose()

                # 用相同 idempotency_key 重试：只产出一次 v2（绝不产生 v3）！
                ok_derived = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=derived_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="derived-atomic-001"),
                            box=box,
                            settings=settings,
                            clock=_fixed_clock(t0 + timedelta(minutes=2)),
                        ),
                    )
                )
                assert ok_derived.id == fail_derived.id
                assert ok_derived.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert ok_derived.attempt_count == 2
                assert ok_derived.delivered_at is not None
                assert ok_derived.result_summary["snapshot_version"] == 2

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        snaps_after_retry = (
                            conn.execute(
                                sa.select(AnalysisDerivedSnapshot.snapshot_version)
                                .where(AnalysisDerivedSnapshot.dataset_id == derived_ds.id)
                                .order_by(AnalysisDerivedSnapshot.snapshot_version.asc())
                            )
                            .scalars()
                            .all()
                        )
                        assert snaps_after_retry == [1, 2]
                finally:
                    eng.dispose()

                # --- Blocker 1b: 派生刷新提交前发生撤权必须回滚 v3 快照并落盘 blocked_revoked ---
                orig_verify = schedules_service._verify_schedule_owner_live_access
                verify_calls = 0

                async def _revoke_on_second_check(
                    db_arg: AsyncSession,
                    platform_arg: AsyncSession,
                    *,
                    tenant_id: UUID,
                    schedule: AnalysisSchedule,
                    now: datetime,
                ) -> tuple[TenantContext | None, str | None, str | None]:
                    nonlocal verify_calls
                    verify_calls += 1
                    if verify_calls == 2:
                        return None, "owner_revoked_in_tx", "提交前复核检测到负责人授权已撤销"
                    return await orig_verify(
                        db_arg,
                        platform_arg,
                        tenant_id=tenant_id,
                        schedule=schedule,
                        now=now,
                    )

                with patch.object(
                    schedules_service,
                    "_verify_schedule_owner_live_access",
                    side_effect=_revoke_on_second_check,
                ):
                    revoked_run = asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=derived_sched.id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="derived-revoke-in-tx"),
                                box=box,
                                settings=settings,
                                clock=_fixed_clock(t0 + timedelta(minutes=5)),
                            ),
                        )
                    )
                assert revoked_run.status is AnalysisScheduleRunStatus.BLOCKED_REVOKED
                assert revoked_run.delivered_at is None

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        snaps_after_rev = (
                            conn.execute(
                                sa.select(AnalysisDerivedSnapshot.snapshot_version)
                                .where(AnalysisDerivedSnapshot.dataset_id == derived_ds.id)
                                .order_by(AnalysisDerivedSnapshot.snapshot_version.asc())
                            )
                            .scalars()
                            .all()
                        )
                        assert snaps_after_rev == [1, 2]
                        # 恢复调度状态以便后续测试
                        conn.execute(
                            sa.update(AnalysisSchedule)
                            .where(AnalysisSchedule.id == derived_sched.id)
                            .values(status=AnalysisScheduleStatus.ACTIVE.value)
                        )
                        conn.commit()
                finally:
                    eng.dispose()

                # --- Blocker 1c: 僵死 running 行超时后可被同 idempotency_key 安全回收并完成交付 ---
                stale_run_id = uuid4()
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        conn.execute(
                            sa.insert(AnalysisScheduleRun).values(
                                id=stale_run_id,
                                schedule_id=derived_sched.id,
                                idempotency_key="stale-running-key",
                                trigger_source="manual",
                                status=AnalysisScheduleRunStatus.RUNNING.value,
                                attempt_count=1,
                                started_at=t0,
                                created_at=t0,
                            )
                        )
                finally:
                    eng.dispose()

                # 超时前仍按 running 幂等去重；超时（+10 分钟 > 300 秒）后安全回收并执行交付！
                still_running = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=derived_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="stale-running-key"),
                            box=box,
                            settings=settings,
                            clock=_fixed_clock(t0 + timedelta(seconds=60)),
                        ),
                    )
                )
                assert still_running.id == stale_run_id
                assert still_running.deduplicated is True
                assert still_running.status is AnalysisScheduleRunStatus.RUNNING

                recovered = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=derived_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="stale-running-key"),
                            box=box,
                            settings=settings,
                            clock=_fixed_clock(t0 + timedelta(minutes=10)),
                        ),
                    )
                )
                assert recovered.id == stale_run_id
                assert recovered.deduplicated is False
                assert recovered.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert recovered.attempt_count == 2
                assert recovered.delivered_at is not None

                # --- Blocker 1d: Procrastinate worker 任务遇瞬时失败必须抛出可重试异常，终态/阻断/复核正常返回 ---
                fake_failed_item = dto.ScheduleRunItem(
                    id=uuid4(),
                    schedule_id=derived_sched.id,
                    idempotency_key="retryable-task",
                    trigger_source="cron",
                    status=AnalysisScheduleRunStatus.FAILED,
                    attempt_count=1,
                    error_code="INTERNAL_ERROR",
                    error_message="瞬时连接超时",
                    result_summary={"delivery_count": 0},
                    delivered_at=None,
                    created_at=t0,
                )
                fake_blocked_item = fake_failed_item.model_copy(
                    update={"status": AnalysisScheduleRunStatus.BLOCKED_REVOKED}
                )
                with (
                    patch.object(
                        analysis_service,
                        "execute_queued_schedule_run",
                        new=AsyncMock(return_value=fake_failed_item),
                    ),
                    bind_task_runtime(
                        TaskRuntimeContext(
                            platform_session_factory=app.state.platform_session_factory,
                            engine_pool=app.state.tenant_engine_pool,
                            file_storage_root=settings.file_storage_root,
                            secret_box=box,
                            app_env=AppEnv.TEST,
                        )
                    ),
                    pytest.raises(RuntimeError, match="analysis_schedule_transient_failure"),
                ):
                    asyncio.run(
                        schedule_task_mod.run_analysis_schedule_task.handler(
                            dto.AnalysisScheduleTaskPayload(
                                payload_version=1,
                                tenant_id=tenant_a.tenant_id,
                                schedule_id=derived_sched.id,
                                run_id=fake_failed_item.id,
                            )
                        )
                    )

                with (
                    patch.object(
                        analysis_service,
                        "execute_queued_schedule_run",
                        new=AsyncMock(return_value=fake_blocked_item),
                    ),
                    bind_task_runtime(
                        TaskRuntimeContext(
                            platform_session_factory=app.state.platform_session_factory,
                            engine_pool=app.state.tenant_engine_pool,
                            file_storage_root=settings.file_storage_root,
                            secret_box=box,
                            app_env=AppEnv.TEST,
                        )
                    ),
                ):
                    # blocked_revoked 不得抛异常触发无意义重试
                    asyncio.run(
                        schedule_task_mod.run_analysis_schedule_task.handler(
                            dto.AnalysisScheduleTaskPayload(
                                payload_version=1,
                                tenant_id=tenant_a.tenant_id,
                                schedule_id=derived_sched.id,
                                run_id=fake_blocked_item.id,
                            )
                        )
                    )

                # --- Blocker 5: 篡改草稿 report_version 为缺失/None/bool/str，批准发布一律 422 Fail-Closed ---
                rep_resp = client.post(
                    f"{ANALYSIS}/reports",
                    headers=owner_headers,
                    json={
                        "title": "R1版本守卫报告",
                        "project_id": str(project_id),
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "b1",
                                "block_type": "canvas_table",
                                "title": "汇总表",
                                "canvas_id": str(canvas_id),
                                "node_id": "agg",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert rep_resp.status_code == 200, rep_resp.text
                rep_id = UUID(rep_resp.json()["id"])

                rep_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="R1自动报告版本校验调度",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.AUTO_REPORT,
                                report_id=rep_id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 9 * * *",
                            ),
                            clock=clock,
                        ),
                    )
                )
                pending_rep = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=rep_sched.id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="rep-ver-guard"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert pending_rep.status is AnalysisScheduleRunStatus.PENDING_REVIEW

                for bad_ver_case in ("__missing__", None, True, "1", 0):
                    eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                    try:
                        with eng.begin() as conn:
                            raw_draft_val = conn.execute(
                                sa.select(AnalysisScheduleRun.draft_report_snapshot_json).where(
                                    AnalysisScheduleRun.id == pending_rep.id
                                )
                            ).scalar_one()
                            assert isinstance(raw_draft_val, dict)
                            raw_draft: dict[str, object] = dict(raw_draft_val)
                            if bad_ver_case == "__missing__":
                                raw_draft.pop("report_version", None)
                            else:
                                raw_draft["report_version"] = bad_ver_case
                            conn.execute(
                                sa.update(AnalysisScheduleRun)
                                .where(AnalysisScheduleRun.id == pending_rep.id)
                                .values(draft_report_snapshot_json=raw_draft)
                            )
                    finally:
                        eng.dispose()

                    with pytest.raises(AppError) as bad_ver_exc:
                        asyncio.run(
                            _run_service_as(
                                url,
                                tenant_a_db_url,
                                tenant_id=tenant_a.tenant_id,
                                tenant_code=tenant_a.code,
                                tenant_name=tenant_a.name,
                                account_id=owner_acc.account_id,
                                employee_id=owner_emp,
                                fn=lambda ctx, db, p: schedules_service.review_auto_report_run(
                                    ctx,
                                    db,
                                    p,
                                    schedule_id=rep_sched.id,
                                    run_id=pending_rep.id,
                                    payload=dto.ReviewScheduleRunRequest(action="approve"),
                                    clock=clock,
                                ),
                            )
                        )
                    assert bad_ver_exc.value.code is ErrorCode.VALIDATION_FAILED
                    assert (bad_ver_exc.value.detail or {}).get("reason") == "draft_report_version_invalid"

                # 确认全程零错误发布的快照
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        pub_cnt = int(
                            conn.execute(
                                sa.select(sa.func.count())
                                .select_from(AnalysisReportSnapshot)
                                .where(AnalysisReportSnapshot.report_id == rep_id)
                            ).scalar_one()
                        )
                        assert pub_cnt == 0
                finally:
                    eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_p3_astra_r2_post_commit_error_stale_attempt_fencing_and_uncertain_commit_file_safety(
    platform_admin_url: str,
) -> None:
    """Astra R2 阻塞 1 回归：提交后异常绝不撤销成功台账或重放产出 v3、超时接管后旧尝试迟到被防重入令牌阻断
    （含派生刷新与自动报告草稿），以及提交结果不确定时先核实持久状态绝不误删已落库 Parquet 文件。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        enc_key = generate_encryption_key()
        box = SecretBox(enc_key)
        settings = _make_settings(url, secrets.token_hex(32), enc_key)

        owner_acc = sample.accounts["赵磊"]
        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=owner_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                USER_EMPLOYEE_READ,
                ORG_DEPARTMENT_READ,
            ],
        )

        app = create_app(settings=settings)
        t0 = datetime(2026, 12, 16, 2, 0, 0, tzinfo=UTC)
        clock = _fixed_clock(t0)

        def _query_db_state(
            derived_ds_id: UUID,
            run_id: UUID,
            downstream_sched_id: UUID | None = None,
        ) -> dict[str, object]:
            eng = create_engine(tenant_a_db_url, poolclass=NullPool)
            try:
                with eng.connect() as conn:
                    snap_rows = conn.execute(
                        sa.select(AnalysisDerivedSnapshot.snapshot_version, StoredFile.storage_key)
                        .join(StoredFile, StoredFile.id == AnalysisDerivedSnapshot.stored_file_id)
                        .where(AnalysisDerivedSnapshot.dataset_id == derived_ds_id)
                        .order_by(AnalysisDerivedSnapshot.snapshot_version.asc())
                    ).all()
                    run_row = conn.execute(
                        sa.select(
                            AnalysisScheduleRun.status,
                            AnalysisScheduleRun.delivered_at,
                            AnalysisScheduleRun.attempt_count,
                        ).where(AnalysisScheduleRun.id == run_id)
                    ).one()
                    audits = conn.execute(
                        sa.select(TenantAuditEvent.outcome, TenantAuditEvent.detail).where(
                            TenantAuditEvent.action == TenantAuditAction.ANALYSIS_SCHEDULE_RUN.value,
                            TenantAuditEvent.target_id == str(run_id),
                        )
                    ).all()
                    outbox_cnt = 0
                    if downstream_sched_id is not None:
                        outbox_rows = (
                            conn.execute(
                                sa.select(TenantOutbox.payload).where(
                                    TenantOutbox.task_name == dto.ANALYSIS_SCHEDULE_TASK_NAME
                                )
                            )
                            .scalars()
                            .all()
                        )
                        outbox_cnt = sum(
                            1
                            for p in outbox_rows
                            if isinstance(p, dict) and p.get("schedule_id") == str(downstream_sched_id)
                        )
                    return {
                        "versions": [int(r[0]) for r in snap_rows],
                        "storage_keys": [str(r[1]) for r in snap_rows],
                        "status": str(run_row[0]),
                        "delivered_at": run_row[1],
                        "attempt_count": int(run_row[2]),
                        "succeeded_audits": sum(
                            1
                            for out, det in audits
                            if out == "allowed" and isinstance(det, dict) and det.get("status") == "succeeded"
                        ),
                        "failed_audits": sum(
                            1
                            for out, det in audits
                            if out == "denied" and isinstance(det, dict) and det.get("status") == "failed"
                        ),
                        "outbox_count": outbox_cnt,
                    }
            finally:
                eng.dispose()

        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_headers = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))

                proj_resp = client.post(f"{ANALYSIS}/projects", headers=owner_headers, json={"name": "R2防重入项目"})
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = UUID(proj_resp.json()["id"])

                ds_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=owner_headers,
                    json={
                        "name": "R2市场底表",
                        "project_id": str(project_id),
                        "original_filename": "r2_base.csv",
                        "batch_label": "首批",
                        "xlsx": _b64("brand,revenue\nBrandA,150\nBrandB,350\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "brand", "kind": "dimension"},
                            {"index": 2, "name": "revenue", "kind": "measure"},
                        ],
                        "policies": [
                            {
                                "project_id": str(project_id),
                                "grantee_type": "employee",
                                "grantee_id": str(owner_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "export"],
                                "model_access_level": "summary",
                            }
                        ],
                    },
                )
                assert ds_resp.status_code == 200, ds_resp.text
                ds_id = ds_resp.json()["id"]

                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_headers,
                    json={
                        "name": "R2汇总画布",
                        "project_id": str(project_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_id},
                                },
                                {
                                    "id": "agg",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["brand"],
                                        "measures": [{"op": "sum", "column": "revenue", "alias": "total_rev"}],
                                        "display": "table",
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = UUID(canvas_resp.json()["id"])

                def _create_derived_and_schedules(tag: str) -> tuple[UUID, UUID, UUID]:
                    derived_ds = asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: derived_service.create_derived_dataset(
                                ctx,
                                db,
                                p,
                                payload=p2a.DerivedDatasetCreate(
                                    name=f"R2派生集_{tag}",
                                    project_id=project_id,
                                    canvas_id=canvas_id,
                                    canvas_version=1,
                                    node_id="agg",
                                    port="output",
                                    run_id=uuid4(),
                                ),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                    # 下游画布依赖该派生集，并挂载 on_source_update 调度，用于断言下游发件箱精确只投递 1 次
                    dn_canvas_resp = client.post(
                        f"{ANALYSIS}/canvases",
                        headers=owner_headers,
                        json={
                            "name": f"R2下游画布_{tag}",
                            "project_id": str(project_id),
                            "definition": {
                                "schema_version": 2,
                                "nodes": [
                                    {
                                        "id": "dn_src",
                                        "type": "dataset",
                                        "config_version": 1,
                                        "config": {"dataset_id": str(derived_ds.id)},
                                    }
                                ],
                                "edges": [],
                            },
                        },
                    )
                    assert dn_canvas_resp.status_code == 200, dn_canvas_resp.text
                    dn_canvas_id = UUID(dn_canvas_resp.json()["id"])

                    refresh_sched = asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.create_schedule(
                                ctx,
                                db,
                                p,
                                payload=dto.CreateScheduleRequest(
                                    name=f"R2刷新调度_{tag}",
                                    project_id=project_id,
                                    target_kind=AnalysisScheduleTargetKind.DERIVED_REFRESH,
                                    derived_dataset_id=derived_ds.id,
                                    trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                    cron_expr="0 8 * * *",
                                ),
                                clock=clock,
                            ),
                        )
                    )
                    dn_sched = asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.create_schedule(
                                ctx,
                                db,
                                p,
                                payload=dto.CreateScheduleRequest(
                                    name=f"R2下游触发_{tag}",
                                    project_id=project_id,
                                    target_kind=AnalysisScheduleTargetKind.CANVAS_RUN,
                                    canvas_id=dn_canvas_id,
                                    trigger_kind=AnalysisScheduleTriggerKind.ON_SOURCE_UPDATE,
                                ),
                                clock=clock,
                            ),
                        )
                    )
                    return derived_ds.id, refresh_sched.id, dn_sched.id

                # === 边界 1（Astra R2 精确复现）：真实刷新提交后抛出 RuntimeError，台账保持 succeeded/delivered_at ===
                # 同幂等键重放后快照仍仅 [1, 2]，下游发件箱与成功交付审计各仅 1 次。
                ds1_id, sched1_id, dn1_sched_id = _create_derived_and_schedules("post_commit")
                orig_refresh = derived_service.refresh_derived_dataset
                injected_once = False

                def _wrap_post_commit_boom[**P, R](
                    fn: Callable[P, Awaitable[R]],
                ) -> Callable[P, Awaitable[R]]:
                    async def _inner(*args: P.args, **kwargs: P.kwargs) -> R:
                        nonlocal injected_once
                        res = await fn(*args, **kwargs)
                        if not injected_once:
                            injected_once = True
                            raise RuntimeError("模拟真实提交后连接闪断异常")
                        return res

                    return _inner

                _post_commit_boom = _wrap_post_commit_boom(orig_refresh)

                with patch.object(derived_service, "refresh_derived_dataset", side_effect=_post_commit_boom):
                    first_run = asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=sched1_id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="r2-post-commit-001"),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                assert injected_once is True
                assert first_run.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert first_run.delivered_at is not None
                assert first_run.attempt_count == 1
                assert first_run.result_summary["snapshot_version"] == 2
                first_delivered_at = first_run.delivered_at

                state_after_boom = _query_db_state(ds1_id, first_run.id, dn1_sched_id)
                assert state_after_boom["versions"] == [1, 2]
                assert state_after_boom["status"] == "succeeded"
                assert state_after_boom["delivered_at"] == first_delivered_at
                assert state_after_boom["attempt_count"] == 1
                assert state_after_boom["outbox_count"] == 1
                assert state_after_boom["succeeded_audits"] == 1
                assert state_after_boom["failed_audits"] == 0
                keys_after_boom = state_after_boom["storage_keys"]
                assert isinstance(keys_after_boom, list)
                assert (settings.file_storage_root / str(keys_after_boom[-1])).is_file()

                # 同幂等键重放：严格去重返回 v2，不新建 v3，保留首次 delivered_at，下游发件箱与成功审计各仅 1 次
                replay_run = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=sched1_id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="r2-post-commit-001"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert replay_run.deduplicated is True
                assert replay_run.id == first_run.id
                assert replay_run.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert replay_run.attempt_count == 1
                assert replay_run.delivered_at == first_delivered_at
                assert replay_run.result_summary["snapshot_version"] == 2

                state_after_replay = _query_db_state(ds1_id, first_run.id, dn1_sched_id)
                assert state_after_replay["versions"] == [1, 2]
                assert state_after_replay["outbox_count"] == 1
                assert state_after_replay["succeeded_audits"] == 1
                assert state_after_replay["failed_audits"] == 0

                # === 边界 2：超时接管后旧尝试迟到（正常完成迟到 + 异常失败迟到）均被防重入令牌阻断 ===
                ds2_id, sched2_id, dn2_sched_id = _create_derived_and_schedules("stale_fencing")
                t_takeover = t0 + timedelta(minutes=10)

                async def _run_stale_fencing_race() -> tuple[dto.ScheduleRunItem, dto.ScheduleRunItem]:
                    attempt1_entered = asyncio.Event()
                    release_attempt1 = asyncio.Event()
                    orig_ref = derived_service.refresh_derived_dataset
                    call_idx = 0

                    def _wrap_gated_refresh[**P, R](
                        fn: Callable[P, Awaitable[R]],
                    ) -> Callable[P, Awaitable[R]]:
                        async def _inner(*args: P.args, **kwargs: P.kwargs) -> R:
                            nonlocal call_idx
                            call_idx += 1
                            my_idx = call_idx
                            if my_idx == 1:
                                attempt1_entered.set()
                                await release_attempt1.wait()
                            return await fn(*args, **kwargs)

                        return _inner

                    _gated_refresh = _wrap_gated_refresh(orig_ref)

                    with patch.object(derived_service, "refresh_derived_dataset", side_effect=_gated_refresh):
                        task1 = asyncio.create_task(
                            _run_service_as(
                                url,
                                tenant_a_db_url,
                                tenant_id=tenant_a.tenant_id,
                                tenant_code=tenant_a.code,
                                tenant_name=tenant_a.name,
                                account_id=owner_acc.account_id,
                                employee_id=owner_emp,
                                fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                    ctx,
                                    db,
                                    p,
                                    schedule_id=sched2_id,
                                    payload=dto.TriggerScheduleRequest(idempotency_key="r2-stale-fencing-001"),
                                    box=box,
                                    settings=settings,
                                    clock=_fixed_clock(t0),
                                ),
                            )
                        )
                        await attempt1_entered.wait()
                        # 超时后由尝试 2 以同一幂等键接管执行并成功提交 v2
                        res2 = await _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=sched2_id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="r2-stale-fencing-001"),
                                box=box,
                                settings=settings,
                                clock=_fixed_clock(t_takeover),
                            ),
                        )
                        release_attempt1.set()
                        res1 = await task1
                        return res1, res2

                stale_res1, takeover_res2 = asyncio.run(_run_stale_fencing_race())
                assert takeover_res2.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert takeover_res2.attempt_count == 2
                assert takeover_res2.delivered_at == t_takeover
                assert takeover_res2.result_summary["snapshot_version"] == 2
                # 迟到的尝试 1 被防重入令牌阻断并整体回滚，不得生成 v3 也不得覆写尝试 2 的成功态
                assert stale_res1.id == takeover_res2.id
                assert stale_res1.deduplicated is True
                assert stale_res1.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert stale_res1.attempt_count == 2

                fencing_state = _query_db_state(ds2_id, takeover_res2.id, dn2_sched_id)
                assert fencing_state["versions"] == [1, 2]
                assert fencing_state["status"] == "succeeded"
                assert fencing_state["delivered_at"] == t_takeover
                assert fencing_state["attempt_count"] == 2
                assert fencing_state["outbox_count"] == 1
                assert fencing_state["succeeded_audits"] == 1
                assert fencing_state["failed_audits"] == 0

                # === 边界 3：自动报告超时接管后旧尝试迟到（成功完成或抛错）均绝不覆盖新尝试 pending_review 草稿 ===
                rep_resp = client.post(
                    f"{ANALYSIS}/reports",
                    headers=owner_headers,
                    json={
                        "title": "R2自动报告防重入",
                        "mode": AnalysisReportMode.STATIC.value,
                        "project_id": str(project_id),
                        "blocks": [
                            {
                                "block_id": "b1",
                                "block_type": "canvas_table",
                                "title": "汇总表",
                                "canvas_id": str(canvas_id),
                                "node_id": "agg",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert rep_resp.status_code == 200, rep_resp.text
                rep2_id = UUID(rep_resp.json()["id"])

                rep2_sched = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.create_schedule(
                            ctx,
                            db,
                            p,
                            payload=dto.CreateScheduleRequest(
                                name="R2自动报告防重入调度",
                                project_id=project_id,
                                target_kind=AnalysisScheduleTargetKind.AUTO_REPORT,
                                report_id=rep2_id,
                                trigger_kind=AnalysisScheduleTriggerKind.CRON,
                                cron_expr="0 9 * * *",
                            ),
                            clock=clock,
                        ),
                    )
                )

                async def _run_auto_report_stale_race() -> tuple[dto.ScheduleRunItem, dto.ScheduleRunItem]:
                    entered = asyncio.Event()
                    release = asyncio.Event()
                    orig_draft_fn = schedules_service._run_auto_report_draft_target
                    idx = 0

                    def _wrap_gated_report[**P, R](
                        fn: Callable[P, Awaitable[R]],
                    ) -> Callable[P, Awaitable[R]]:
                        async def _inner(*args: P.args, **kwargs: P.kwargs) -> R:
                            nonlocal idx
                            idx += 1
                            my_idx = idx
                            if my_idx == 1:
                                entered.set()
                                await release.wait()
                                raise RuntimeError("旧尝试超时后迟到失败")
                            return await fn(*args, **kwargs)

                        return _inner

                    _gated_report = _wrap_gated_report(orig_draft_fn)

                    with patch.object(schedules_service, "_run_auto_report_draft_target", side_effect=_gated_report):
                        t1 = asyncio.create_task(
                            _run_service_as(
                                url,
                                tenant_a_db_url,
                                tenant_id=tenant_a.tenant_id,
                                tenant_code=tenant_a.code,
                                tenant_name=tenant_a.name,
                                account_id=owner_acc.account_id,
                                employee_id=owner_emp,
                                fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                    ctx,
                                    db,
                                    p,
                                    schedule_id=rep2_sched.id,
                                    payload=dto.TriggerScheduleRequest(idempotency_key="r2-report-stale-001"),
                                    box=box,
                                    settings=settings,
                                    clock=_fixed_clock(t0),
                                ),
                            )
                        )
                        await entered.wait()
                        r2 = await _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=rep2_sched.id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="r2-report-stale-001"),
                                box=box,
                                settings=settings,
                                clock=_fixed_clock(t_takeover),
                            ),
                        )
                        release.set()
                        r1 = await t1
                        return r1, r2

                rep_stale_r1, rep_takeover_r2 = asyncio.run(_run_auto_report_stale_race())
                assert rep_takeover_r2.status is AnalysisScheduleRunStatus.PENDING_REVIEW
                assert rep_takeover_r2.attempt_count == 2
                assert rep_stale_r1.deduplicated is True
                assert rep_stale_r1.status is AnalysisScheduleRunStatus.PENDING_REVIEW
                assert rep_stale_r1.attempt_count == 2

                # === 边界 4：db.commit() 真实提交后抛出不确定异常，绝不误删已被数据库快照引用的 Parquet 文件 ===
                ds3_id, sched3_id, dn3_sched_id = _create_derived_and_schedules("uncertain_commit")

                async def _run_uncertain_commit() -> dto.ScheduleRunItem:
                    async def _wrapped(ctx: TenantContext, db: AsyncSession, p: AsyncSession) -> dto.ScheduleRunItem:
                        orig_commit = db.commit
                        orig_refresh = derived_service.refresh_derived_dataset
                        armed = False
                        fired = False

                        def _arm() -> None:
                            nonlocal armed
                            armed = True

                        _refresh_arming = _make_arming_refresh(orig_refresh, _arm)

                        async def _commit_then_drop() -> None:
                            nonlocal fired
                            await orig_commit()
                            if armed and not fired:
                                fired = True
                                raise RuntimeError("模拟 db.commit() 已持久化后发生连接中断")

                        with (
                            patch.object(derived_service, "refresh_derived_dataset", side_effect=_refresh_arming),
                            patch.object(db, "commit", side_effect=_commit_then_drop),
                        ):
                            res = await schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=sched3_id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="r2-uncertain-commit-001"),
                                box=box,
                                settings=settings,
                                clock=clock,
                            )
                        assert fired is True
                        return res

                    return await _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=_wrapped,
                    )

                uncertain_res = asyncio.run(_run_uncertain_commit())
                assert uncertain_res.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert uncertain_res.delivered_at is not None
                assert uncertain_res.result_summary["snapshot_version"] == 2
                uncertain_state = _query_db_state(ds3_id, uncertain_res.id, dn3_sched_id)
                assert uncertain_state["versions"] == [1, 2]
                assert uncertain_state["status"] == "succeeded"
                assert uncertain_state["outbox_count"] == 1
                assert uncertain_state["succeeded_audits"] == 1
                assert uncertain_state["failed_audits"] == 0
                uncertain_keys = uncertain_state["storage_keys"]
                assert isinstance(uncertain_keys, list)
                assert len(uncertain_keys) == 2
                # v2 已持久化至数据库，对应 Parquet 文件必须完整保留在磁盘上且可读
                v2_path = settings.file_storage_root / str(uncertain_keys[1])
                assert v2_path.is_file()
                assert pl.read_parquet(v2_path).height == 2

                # === 边界 5（Astra R3 精确复现）：真实 PG18 在途延迟 COMMIT 断线 ===
                # （DEFERRABLE 延迟触发器 + send_query COMMIT + invalidate）
                # 验证在 COMMIT 尚未完成时断线重查必须等待既有 AnalysisDataset 行锁释放，绝不提前误删 v2 文件！
                ds4_id, sched4_id, dn4_sched_id = _create_derived_and_schedules("inflight_commit")
                eng_trig = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng_trig.begin() as conn:
                        conn.execute(
                            sa.text(
                                "CREATE OR REPLACE FUNCTION _test_delay_derived_snapshot_commit() "
                                "RETURNS trigger AS $$ BEGIN PERFORM pg_sleep(1.5); RETURN NEW; END; $$ "
                                "LANGUAGE plpgsql"
                            )
                        )
                        conn.execute(
                            sa.text(
                                "CREATE CONSTRAINT TRIGGER _trg_test_delay_derived_snapshot "
                                "AFTER INSERT ON analysis_derived_snapshots "
                                "DEFERRABLE INITIALLY DEFERRED "
                                "FOR EACH ROW EXECUTE FUNCTION _test_delay_derived_snapshot_commit()"
                            )
                        )
                finally:
                    eng_trig.dispose()

                async def _run_inflight_commit_disconnect() -> dto.ScheduleRunItem:
                    async def _wrapped(ctx: TenantContext, db: AsyncSession, p: AsyncSession) -> dto.ScheduleRunItem:
                        orig_commit = db.commit
                        orig_refresh = derived_service.refresh_derived_dataset
                        armed = False
                        fired = False

                        def _arm() -> None:
                            nonlocal armed
                            armed = True

                        _refresh_arming = _make_arming_refresh(orig_refresh, _arm)

                        async def _send_commit_then_disconnect() -> None:
                            nonlocal fired
                            if armed and not fired:
                                fired = True
                                await db.flush()
                                conn = await db.connection()
                                raw_conn = await conn.get_raw_connection()
                                drv_conn = raw_conn.driver_connection
                                assert drv_conn is not None
                                pgconn = drv_conn.pgconn
                                pgconn.send_query(b"COMMIT")
                                while pgconn.flush() != 0:
                                    await asyncio.sleep(0.01)
                                # 在 PG 仍在执行 1.5s 延迟约束触发器期间主动断线抛错
                                await asyncio.sleep(0.2)
                                await db.invalidate()
                                raise RuntimeError("模拟在途 COMMIT 尚未完成时客户端连接中断")
                            await orig_commit()

                        with (
                            patch.object(derived_service, "refresh_derived_dataset", side_effect=_refresh_arming),
                            patch.object(db, "commit", side_effect=_send_commit_then_disconnect),
                        ):
                            res = await schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=sched4_id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="r3-inflight-commit-001"),
                                box=box,
                                settings=settings,
                                clock=clock,
                            )
                        assert fired is True
                        return res

                    return await _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=_wrapped,
                    )

                try:
                    inflight_res = asyncio.run(_run_inflight_commit_disconnect())
                finally:
                    eng_drop = create_engine(tenant_a_db_url, poolclass=NullPool)
                    try:
                        with eng_drop.begin() as conn:
                            conn.execute(
                                sa.text(
                                    "DROP TRIGGER IF EXISTS _trg_test_delay_derived_snapshot "
                                    "ON analysis_derived_snapshots"
                                )
                            )
                            conn.execute(sa.text("DROP FUNCTION IF EXISTS _test_delay_derived_snapshot_commit()"))
                    finally:
                        eng_drop.dispose()

                assert inflight_res.status is AnalysisScheduleRunStatus.SUCCEEDED
                assert inflight_res.delivered_at is not None
                assert inflight_res.attempt_count == 1
                assert inflight_res.result_summary["snapshot_version"] == 2

                inflight_state = _query_db_state(ds4_id, inflight_res.id, dn4_sched_id)
                assert inflight_state["versions"] == [1, 2]
                assert inflight_state["status"] == "succeeded"
                assert inflight_state["outbox_count"] == 1
                assert inflight_state["succeeded_audits"] == 1
                assert inflight_state["failed_audits"] == 0
                inflight_keys = inflight_state["storage_keys"]
                assert isinstance(inflight_keys, list)
                assert len(inflight_keys) == 2
                # v2 在途提交最终落库后，物理 Parquet 文件必须完好保留在磁盘上且可读、行数与数值精确一致
                inflight_v2_path = settings.file_storage_root / str(inflight_keys[1])
                assert inflight_v2_path.is_file()
                v2_df = pl.read_parquet(inflight_v2_path).sort("brand")
                assert v2_df["brand"].to_list() == ["BrandA", "BrandB"]
                assert v2_df["total_rev"].to_list() == [150, 350]

                # 同键重放：严格去重返回 v2，且物理文件仍完好可读
                inflight_replay = asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=owner_acc.account_id,
                        employee_id=owner_emp,
                        fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                            ctx,
                            db,
                            p,
                            schedule_id=sched4_id,
                            payload=dto.TriggerScheduleRequest(idempotency_key="r3-inflight-commit-001"),
                            box=box,
                            settings=settings,
                            clock=clock,
                        ),
                    )
                )
                assert inflight_replay.deduplicated is True
                assert inflight_replay.result_summary["snapshot_version"] == 2
                assert inflight_v2_path.is_file()

                # === 边界 6：真实 COMMIT 延迟约束抛错回滚时，确认未落库后自动清理孤儿 Parquet 文件 ===
                ds5_id, sched5_id, _ = _create_derived_and_schedules("inflight_rollback")
                eng_fail_trig = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng_fail_trig.begin() as conn:
                        conn.execute(
                            sa.text(
                                "CREATE OR REPLACE FUNCTION _test_abort_derived_snapshot_commit() "
                                "RETURNS trigger AS $$ BEGIN RAISE EXCEPTION 'simulated_deferred_abort'; END; $$ "
                                "LANGUAGE plpgsql"
                            )
                        )
                        conn.execute(
                            sa.text(
                                "CREATE CONSTRAINT TRIGGER _trg_test_abort_derived_snapshot "
                                "AFTER INSERT ON analysis_derived_snapshots "
                                "DEFERRABLE INITIALLY DEFERRED "
                                "FOR EACH ROW EXECUTE FUNCTION _test_abort_derived_snapshot_commit()"
                            )
                        )
                finally:
                    eng_fail_trig.dispose()

                parquet_files_before = set(settings.file_storage_root.rglob(f"*{ds5_id.hex[:8]}*"))
                try:
                    aborted_res = asyncio.run(
                        _run_service_as(
                            url,
                            tenant_a_db_url,
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=owner_acc.account_id,
                            employee_id=owner_emp,
                            fn=lambda ctx, db, p: schedules_service.trigger_schedule_run(
                                ctx,
                                db,
                                p,
                                schedule_id=sched5_id,
                                payload=dto.TriggerScheduleRequest(idempotency_key="r3-deferred-abort-001"),
                                box=box,
                                settings=settings,
                                clock=clock,
                            ),
                        )
                    )
                finally:
                    eng_drop2 = create_engine(tenant_a_db_url, poolclass=NullPool)
                    try:
                        with eng_drop2.begin() as conn:
                            conn.execute(
                                sa.text(
                                    "DROP TRIGGER IF EXISTS _trg_test_abort_derived_snapshot "
                                    "ON analysis_derived_snapshots"
                                )
                            )
                            conn.execute(sa.text("DROP FUNCTION IF EXISTS _test_abort_derived_snapshot_commit()"))
                    finally:
                        eng_drop2.dispose()

                assert aborted_res.status is AnalysisScheduleRunStatus.FAILED
                assert aborted_res.delivered_at is None
                # 确认数据库未新增 v2，且未能提交的孤儿 Parquet 文件已被清理
                aborted_state = _query_db_state(ds5_id, aborted_res.id)
                assert aborted_state["versions"] == [1]
                parquet_files_after = set(settings.file_storage_root.rglob(f"*{ds5_id.hex[:8]}*"))
                assert parquet_files_after == parquet_files_before
        finally:
            asyncio.run(cleanup_golden_sample(sample))
