"""第四阶段实时协同在线状态、节点软锁、三方冲突合并、评论提及通知与成果审核 PG18 测试（P4-02 / #362，Q52）。"""

from __future__ import annotations

import asyncio
import base64
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.authorization import SupportGrantSpec, TenantContext, load_tenant_grants
from app.auth.field_policy import FieldPolicyLevel
from app.auth.guard import get_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.db.platform.plans import Plan as PlatformPlan
from app.db.platform.tenants import Tenant
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisCanvasVersion,
    AnalysisDeliverableKind,
    AnalysisDeliverableReviewStatus,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.notifications import Notification
from app.engine.analytics.plan import digest
from app.main import create_app
from app.modules.analysis import collab_service
from app.modules.analysis import phase4_collab_schemas as dto
from app.notifications.templates import TemplateCode
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _file_columns() -> list[dict[str, object]]:
    return [
        {"index": 1, "name": "city", "kind": "dimension", "label": "城市", "field_id": "city"},
        {"index": 2, "name": "store", "kind": "dimension", "label": "门店", "field_id": "store"},
        {"index": 3, "name": "price", "kind": "measure", "label": "价格", "field_id": "price"},
    ]


def _base_canvas_definition(dataset_id: str) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "nodes": [
            {
                "id": "root",
                "type": "dataset",
                "config_version": 1,
                "config": {"dataset_id": dataset_id},
            },
            {
                "id": "flt_price",
                "type": "filter",
                "label": "价格过滤",
                "config_version": 1,
                "config": {"column": "price", "op": "gt", "value": 100},
            },
            {
                "id": "agg_price",
                "type": "aggregate",
                "label": "均价汇总",
                "config_version": 1,
                "config": {
                    "groups": ["city"],
                    "measures": [{"op": "sum", "column": "price", "alias": "price_sum"}],
                },
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "root",
                "source_port": "output",
                "target": "flt_price",
                "target_port": "main",
                "ordinal": 0,
            },
            {
                "id": "e2",
                "source": "flt_price",
                "source_port": "output",
                "target": "agg_price",
                "target_port": "main",
                "ordinal": 0,
            },
        ],
    }


async def _run_service_as[T](
    platform_url: str,
    tenant_db_url: str,
    *,
    tenant_id: UUID,
    tenant_code: str,
    tenant_name: str,
    account_id: UUID,
    employee_id: UUID,
    fn: Callable[[TenantContext, AsyncSession, AsyncSession], Awaitable[T]],
    support_session: bool = False,
) -> T:
    """打开独立平台与租户异步会话并构造实时 TenantContext 调用服务函数。"""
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
                platform_session=p_sess,
            )
            await p_sess.rollback()
            await t_sess.rollback()
            store = ConfigStore(
                platform_engine=p_engine,
                secret_box=SecretBox(generate_encryption_key()),
            )
            await store.load_platform_snapshot(session=p_sess)
            await store.load_tenant_snapshot(tenant_id, tenant_session=t_sess)
            await p_sess.rollback()
            await t_sess.rollback()

            support_spec: SupportGrantSpec | None = None
            if support_session:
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
                account_id=account_id,
                employee_id=employee_id,
                session_id=None,
                session_version=1,
                plan_permissions=plan_perms,
                request_id=f"req-{uuid4().hex[:8]}",
                grants=grants,
                support_grant_id=support_spec.grant_id if support_spec else None,
                support_spec=support_spec,
            )
            with bind_config_store(store):
                return await fn(ctx, t_sess, p_sess)
    finally:
        await t_engine.dispose()
        await p_engine.dispose()


def _seed_project_canvas_report_dashboard(
    client: TestClient,
    *,
    owner_h: dict[str, str],
    owner_emp: UUID,
    editor_emp: UUID,
    viewer_emp: UUID,
    include_python: bool = False,
) -> tuple[str, str, str, str, str]:
    """创建项目、文件数据集、画布（v1）、报告与仪表盘，返回五元组编号。"""
    proj_resp = client.post(
        f"{ANALYSIS}/projects",
        headers=owner_h,
        json={
            "name": "四期实时协同项目",
            "description": "在线软锁与成果审核验证",
            "members": [
                {"grantee_type": "employee", "grantee_id": str(editor_emp), "role": "editor"},
                {"grantee_type": "employee", "grantee_id": str(viewer_emp), "role": "viewer"},
            ],
        },
    )
    assert proj_resp.status_code == 200, proj_resp.text
    project_id = str(proj_resp.json()["id"])

    csv_text = "city,store,price\n上海,甲店,120\n杭州,乙店,180\n"
    ds_resp = client.post(
        f"{ANALYSIS}/datasets/file",
        headers=owner_h,
        json={
            "name": "协同采集表",
            "project_id": project_id,
            "original_filename": "collab_quotes.csv",
            "batch_label": "首批次",
            "xlsx": _b64(csv_text),
            "sheet": "CSV",
            "file_format": "csv",
            "selected_columns": _file_columns(),
        },
    )
    assert ds_resp.status_code == 200, ds_resp.text
    ds_id = str(ds_resp.json()["id"])

    allowed_ops = ["read", "run", "edit", "code"] if include_python else ["read", "run", "edit"]
    pol_resp = client.put(
        f"{ANALYSIS}/datasets/{ds_id}/policies",
        headers=owner_h,
        json={
            "version": 1,
            "policies": [
                {
                    "project_id": project_id,
                    "grantee_type": "employee",
                    "grantee_id": str(emp),
                    "effect": "allow",
                    "row_scope_mode": "all_rows",
                    "allowed_operations": allowed_ops,
                    "model_access_level": "summary",
                }
                for emp in (owner_emp, editor_emp, viewer_emp)
            ],
        },
    )
    assert pol_resp.status_code == 200, pol_resp.text

    canvas_def = _base_canvas_definition(ds_id)
    if include_python:
        canvas_def["nodes"].append(
            {
                "id": "py_double",
                "type": "python",
                "label": "翻倍计算",
                "config_version": 1,
                "config": {
                    "code": 'def compute(df):\n    return df.with_columns((pl.col("price") * 2).alias("price2"))',
                    "code_source": "user",
                },
            }
        )
        canvas_def["edges"].append(
            {
                "id": "e_py",
                "source": "flt_price",
                "source_port": "output",
                "target": "py_double",
                "target_port": "main",
                "ordinal": 0,
            }
        )

    canvas_resp = client.post(
        f"{ANALYSIS}/canvases",
        headers=owner_h,
        json={
            "name": "华东报价协同画布",
            "project_id": project_id,
            "is_recipe": False,
            "definition": canvas_def,
        },
    )
    assert canvas_resp.status_code == 200, canvas_resp.text
    canvas_id = str(canvas_resp.json()["id"])

    report_resp = client.post(
        f"{ANALYSIS}/reports",
        headers=owner_h,
        json={
            "title": "华东报价周报",
            "project_id": project_id,
            "mode": "dynamic",
            "blocks": [
                {
                    "block_id": "blk_intro",
                    "block_type": "text",
                    "title": "摘要",
                    "content": "本期报价整体平稳。",
                },
                {
                    "block_id": "blk_tbl",
                    "block_type": "canvas_table",
                    "title": "均价表",
                    "canvas_id": canvas_id,
                    "node_id": "agg_price",
                    "port": "output",
                },
            ],
        },
    )
    assert report_resp.status_code == 200, report_resp.text
    report_id = str(report_resp.json()["id"])

    dashboard_resp = client.post(
        f"{ANALYSIS}/dashboards",
        headers=owner_h,
        json={
            "name": "华东报价监控大盘",
            "project_id": project_id,
            "layout": {
                "columns": 12,
                "widgets": [
                    {
                        "widget_id": "w_price",
                        "title": "城市均价",
                        "widget_type": "table",
                        "canvas_id": canvas_id,
                        "node_id": "agg_price",
                        "port": "output",
                    }
                ],
            },
            "global_filters": [],
        },
    )
    assert dashboard_resp.status_code == 200, dashboard_resp.text
    dashboard_id = str(dashboard_resp.json()["id"])

    return project_id, ds_id, canvas_id, report_id, dashboard_id


def test_collab_service_pg18_direct_invariants(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """直连真实 PG18 验证 collab_service 全部不变量：软锁互斥/过期清理、三方合并+Python 签章清理、@提及与成果审核。"""
    storage_root = tmp_path / "files_p4_direct"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key()).model_copy(
            update={"file_storage_root": storage_root}
        )

        owner_acc = sample.accounts["李华"]
        editor_acc = sample.accounts["赵磊"]
        viewer_acc = sample.accounts["王芳"]
        outsider_acc = sample.accounts["张明"]

        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        editor_emp = editor_acc.employee_ids_by_tenant["A"]
        viewer_emp = viewer_acc.employee_ids_by_tenant["A"]
        outsider_emp = outsider_acc.employee_ids_by_tenant["A"]

        dept1 = tenant_a.departments["sales_1"]
        dept2 = tenant_a.departments["sales_2"]

        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=owner_emp,
            department_id=dept1,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_PYTHON_AUTHOR,
            ],
        )
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=editor_emp,
            department_id=dept2,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_PYTHON_AUTHOR,
            ],
        )
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=viewer_emp,
            department_id=dept2,
            permission_codes=[ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ],
        )
        # 非项目成员即便持有全局管理权限，也必须被项目隔离拦为 404 不可枚举
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=outsider_emp,
            department_id=dept2,
            permission_codes=[ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_MANAGE],
        )

        app = create_app(settings=settings)
        box = SecretBox(settings.config_encryption_key.get_secret_value())
        t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
        now_box = [t0]

        def _clock() -> datetime:
            return now_box[0]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_h = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))
                project_id, ds_id, canvas_id_str, report_id_str, dashboard_id_str = (
                    _seed_project_canvas_report_dashboard(
                        client,
                        owner_h=owner_h,
                        owner_emp=owner_emp,
                        editor_emp=editor_emp,
                        viewer_emp=viewer_emp,
                        include_python=True,
                    )
                )

                # 将服务端画布更新至 v2（修改 flt_price 并在服务端新增 sort_srv）
                v2_def = _base_canvas_definition(ds_id)
                v2_def["nodes"][1]["config"]["value"] = 120
                v2_def["nodes"].append(
                    {
                        "id": "py_double",
                        "type": "python",
                        "label": "翻倍计算",
                        "config_version": 1,
                        "config": {
                            "code": (
                                'def compute(df):\n    return df.with_columns((pl.col("price") * 2).alias("price2"))'
                            ),
                            "code_source": "user",
                        },
                    }
                )
                v2_def["edges"].append(
                    {
                        "id": "e_py",
                        "source": "flt_price",
                        "source_port": "output",
                        "target": "py_double",
                        "target_port": "main",
                        "ordinal": 0,
                    }
                )
                save_v2 = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "id": canvas_id_str,
                        "version": 1,
                        "name": "华东报价协同画布",
                        "project_id": project_id,
                        "is_recipe": False,
                        "definition": v2_def,
                    },
                )
                assert save_v2.status_code == 200, save_v2.text
                assert save_v2.json()["version"] == 2

            canvas_uuid = UUID(canvas_id_str)
            report_uuid = UUID(report_id_str)
            dashboard_uuid = UUID(dashboard_id_str)
            project_uuid = UUID(project_id)

            def _as[T](
                acc_label: str,
                fn: Callable[[TenantContext, AsyncSession, AsyncSession], Awaitable[T]],
                *,
                support: bool = False,
            ) -> T:
                acc = sample.accounts[acc_label]
                return asyncio.run(
                    _run_service_as(
                        url,
                        tenant_a_db_url,
                        tenant_id=tenant_a.tenant_id,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=acc.account_id,
                        employee_id=acc.employee_ids_by_tenant["A"],
                        fn=fn,
                        support_session=support,
                    )
                )

            # 1. 在线状态、软锁互斥、过期自动清理、姓名范围裁剪、排障阻断与非成员 404
            with pytest.raises(AppError) as sup_err:
                _as(
                    "李华",
                    lambda c, db, p: collab_service.get_canvas_presence(c, db, p, canvas_uuid, _clock),
                    support=True,
                )
            assert sup_err.value.code is ErrorCode.PERMISSION_DENIED

            with pytest.raises(AppError) as out_err:
                _as("张明", lambda c, db, p: collab_service.get_canvas_presence(c, db, p, canvas_uuid, _clock))
            assert out_err.value.code is ErrorCode.NOT_FOUND

            lock_res = _as(
                "李华",
                lambda c, db, p: collab_service.heartbeat_canvas_presence(
                    c,
                    db,
                    p,
                    canvas_uuid,
                    dto.CanvasPresenceHeartbeatRequest(
                        base_version=2,
                        focused_node_id="agg_price",
                        action="acquire_lock",
                        lock_node_id="agg_price",
                    ),
                    _clock,
                ),
            )
            assert lock_res.ttl_seconds == collab_service.PRESENCE_TTL_SECONDS == 90
            assert len(lock_res.items) == 1
            assert lock_res.items[0].locked_node_id == "agg_price"
            assert lock_res.items[0].is_self is True
            assert lock_res.items[0].display_name == "李华"

            # 无 USER_EMPLOYEE_READ 的 Editor 查看在线列表时，他人姓名严格裁剪为「协作者」
            editor_view = _as(
                "赵磊",
                lambda c, db, p: collab_service.get_canvas_presence(c, db, p, canvas_uuid, _clock),
            )
            assert len(editor_view.items) == 1
            assert editor_view.items[0].is_self is False
            assert editor_view.items[0].display_name == "协作者"

            # Viewer 无法抢软锁（403）
            with pytest.raises(AppError) as viewer_lock_err:
                _as(
                    "王芳",
                    lambda c, db, p: collab_service.heartbeat_canvas_presence(
                        c,
                        db,
                        p,
                        canvas_uuid,
                        dto.CanvasPresenceHeartbeatRequest(
                            base_version=2,
                            action="acquire_lock",
                            lock_node_id="agg_price",
                        ),
                        _clock,
                    ),
                )
            assert viewer_lock_err.value.code is ErrorCode.PERMISSION_DENIED

            # Editor 抢同一节点锁 -> 409 OBJECT_VERSION_CONFLICT
            with pytest.raises(AppError) as lock_conflict:
                _as(
                    "赵磊",
                    lambda c, db, p: collab_service.heartbeat_canvas_presence(
                        c,
                        db,
                        p,
                        canvas_uuid,
                        dto.CanvasPresenceHeartbeatRequest(
                            base_version=2,
                            action="acquire_lock",
                            lock_node_id="agg_price",
                        ),
                        _clock,
                    ),
                )
            assert lock_conflict.value.code is ErrorCode.OBJECT_VERSION_CONFLICT
            assert lock_conflict.value.detail is not None
            assert lock_conflict.value.detail["conflict_kind"] == "node_locked"
            assert lock_conflict.value.detail["locked_by_employee_id"] == str(owner_emp)

            # 时钟推进 95 秒后旧软锁过期，同事务自动清理并允许 Editor 抢锁成功
            now_box[0] = t0 + timedelta(seconds=95)
            editor_lock = _as(
                "赵磊",
                lambda c, db, p: collab_service.heartbeat_canvas_presence(
                    c,
                    db,
                    p,
                    canvas_uuid,
                    dto.CanvasPresenceHeartbeatRequest(
                        base_version=2,
                        action="acquire_lock",
                        lock_node_id="agg_price",
                    ),
                    _clock,
                ),
            )
            assert len(editor_lock.items) == 1
            assert editor_lock.items[0].employee_id == editor_emp
            assert editor_lock.items[0].locked_node_id == "agg_price"

            # 释放与离开
            released = _as(
                "赵磊",
                lambda c, db, p: collab_service.heartbeat_canvas_presence(
                    c,
                    db,
                    p,
                    canvas_uuid,
                    dto.CanvasPresenceHeartbeatRequest(base_version=2, action="release_lock"),
                    _clock,
                ),
            )
            assert released.items[0].locked_node_id is None
            left = _as(
                "赵磊",
                lambda c, db, p: collab_service.heartbeat_canvas_presence(
                    c,
                    db,
                    p,
                    canvas_uuid,
                    dto.CanvasPresenceHeartbeatRequest(base_version=2, action="leave"),
                    _clock,
                ),
            )
            assert left.items == []

            # 2. 三方冲突合并：修改冲突节点 flt_price + 修改 Python 节点代码，验证签章清除与审计
            local_v1_mod = _base_canvas_definition(ds_id)
            local_v1_mod["nodes"][1]["config"]["value"] = 150
            local_v1_mod["nodes"].append(
                {
                    "id": "py_double",
                    "type": "python",
                    "label": "翻倍计算",
                    "config_version": 1,
                    "config": {
                        "code": 'def compute(df):\n    return df.with_columns((pl.col("price") * 3).alias("price3"))',
                        "code_source": "user",
                    },
                }
            )
            local_v1_mod["edges"].append(
                {
                    "id": "e_py",
                    "source": "flt_price",
                    "source_port": "output",
                    "target": "py_double",
                    "target_port": "main",
                    "ordinal": 0,
                }
            )

            # 不存在的基线版本 -> 422 base_version_not_found
            with pytest.raises(AppError) as missing_base:
                _as(
                    "赵磊",
                    lambda c, db, p: collab_service.preview_canvas_three_way_merge(
                        c,
                        db,
                        p,
                        canvas_uuid,
                        dto.CanvasThreeWayMergePreviewRequest(base_version=99, local_definition=local_v1_mod),
                    ),
                )
            assert missing_base.value.code is ErrorCode.VALIDATION_FAILED
            assert missing_base.value.detail == {"reason": "base_version_not_found", "base_version": 99}

            preview = _as(
                "赵磊",
                lambda c, db, p: collab_service.preview_canvas_three_way_merge(
                    c,
                    db,
                    p,
                    canvas_uuid,
                    dto.CanvasThreeWayMergePreviewRequest(base_version=1, local_definition=local_v1_mod),
                ),
            )
            assert preview.can_auto_merge is False
            assert [c.conflict_key for c in preview.conflicts] == ["node:flt_price"]

            # 未传决议直接 apply -> 422
            with pytest.raises(AppError) as unresolved_err:
                _as(
                    "赵磊",
                    lambda c, db, p: collab_service.apply_canvas_three_way_merge(
                        c,
                        db,
                        p,
                        canvas_uuid,
                        dto.CanvasThreeWayMergeApplyRequest(
                            base_version=1,
                            expected_server_version=2,
                            local_definition=local_v1_mod,
                            resolutions={},
                        ),
                        box,
                        settings,
                        _clock,
                    ),
                )
            assert unresolved_err.value.code is ErrorCode.VALIDATION_FAILED

            # 过期 expected_server_version -> 409
            with pytest.raises(AppError) as stale_ver_err:
                _as(
                    "赵磊",
                    lambda c, db, p: collab_service.apply_canvas_three_way_merge(
                        c,
                        db,
                        p,
                        canvas_uuid,
                        dto.CanvasThreeWayMergeApplyRequest(
                            base_version=1,
                            expected_server_version=1,
                            local_definition=local_v1_mod,
                            resolutions={"node:flt_price": "use_local"},
                        ),
                        box,
                        settings,
                        _clock,
                    ),
                )
            assert stale_ver_err.value.code is ErrorCode.OBJECT_VERSION_CONFLICT

            applied = _as(
                "赵磊",
                lambda c, db, p: collab_service.apply_canvas_three_way_merge(
                    c,
                    db,
                    p,
                    canvas_uuid,
                    dto.CanvasThreeWayMergeApplyRequest(
                        base_version=1,
                        expected_server_version=2,
                        local_definition=local_v1_mod,
                        resolutions={"node:flt_price": "use_local"},
                    ),
                    box,
                    settings,
                    _clock,
                ),
            )
            assert applied.merged_version == 3
            assert applied.resolved_conflict_count == 1
            assert applied.python_confirmations_cleared is True

            # 3. 评论 @提及 通知（不越权通知非项目成员，不自发通知）
            comment_id = uuid4()

            async def _run_mentions(c: TenantContext, db: AsyncSession, p: AsyncSession) -> int:
                canvas_row = await db.get(AnalysisCanvas, canvas_uuid)
                assert canvas_row is not None
                count = await collab_service.notify_comment_mentions(
                    c,
                    db,
                    canvas=canvas_row,
                    node_id="agg_price",
                    comment_id=comment_id,
                    body="请 @SUBJ_ZL @赵磊 @SUBJ_ZM 和 @SUBJ_LH 核对聚合口径",
                    platform=p,
                    now=now_box[0],
                )
                await db.commit()
                return count

            notified = _as("李华", _run_mentions)
            assert notified == 1

            # 4. 成果审核流：canvas / report / dashboard
            rev_canvas = _as(
                "李华",
                lambda c, db, p: collab_service.create_deliverable_review(
                    c,
                    db,
                    p,
                    dto.CreateDeliverableReviewRequest(
                        target_kind=AnalysisDeliverableKind.CANVAS,
                        target_id=canvas_uuid,
                        summary="请审核合并后 v3 画布",
                        reviewer_employee_id=editor_emp,
                    ),
                    _clock,
                ),
            )
            assert rev_canvas.status is AnalysisDeliverableReviewStatus.PENDING
            assert rev_canvas.target_version == 3
            assert rev_canvas.can_decide is False
            assert rev_canvas.can_cancel is True

            # 同一目标重复提交 pending -> 409
            with pytest.raises(AppError) as dup_rev:
                _as(
                    "李华",
                    lambda c, db, p: collab_service.create_deliverable_review(
                        c,
                        db,
                        p,
                        dto.CreateDeliverableReviewRequest(
                            target_kind=AnalysisDeliverableKind.CANVAS,
                            target_id=canvas_uuid,
                        ),
                        _clock,
                    ),
                )
            assert dup_rev.value.code is ErrorCode.OBJECT_VERSION_CONFLICT

            # 提交人自审 -> 403 APPROVAL_SELF_REVIEW
            with pytest.raises(AppError) as self_rev:
                _as(
                    "李华",
                    lambda c, db, p: collab_service.decide_deliverable_review(
                        c,
                        db,
                        p,
                        rev_canvas.id,
                        dto.DecideDeliverableReviewRequest(decision="approved", expected_version=1),
                        _clock,
                    ),
                )
            assert self_rev.value.code is ErrorCode.APPROVAL_SELF_REVIEW

            # Editor 退回修改，随后 Owner 重提并由 Editor 批准
            req_changes = _as(
                "赵磊",
                lambda c, db, p: collab_service.decide_deliverable_review(
                    c,
                    db,
                    p,
                    rev_canvas.id,
                    dto.DecideDeliverableReviewRequest(
                        decision="changes_requested",
                        decision_note="请补充 Python 确认签章",
                        expected_version=1,
                    ),
                    _clock,
                ),
            )
            assert req_changes.status is AnalysisDeliverableReviewStatus.CHANGES_REQUESTED
            assert req_changes.version == 2

            # Report 提审并由发起人撤回；Dashboard 提审并由 Editor 批准
            rev_report = _as(
                "李华",
                lambda c, db, p: collab_service.create_deliverable_review(
                    c,
                    db,
                    p,
                    dto.CreateDeliverableReviewRequest(
                        target_kind=AnalysisDeliverableKind.REPORT,
                        target_id=report_uuid,
                        reviewer_employee_id=editor_emp,
                    ),
                    _clock,
                ),
            )
            cancelled = _as(
                "李华",
                lambda c, db, p: collab_service.decide_deliverable_review(
                    c,
                    db,
                    p,
                    rev_report.id,
                    dto.DecideDeliverableReviewRequest(decision="cancelled", expected_version=1),
                    _clock,
                ),
            )
            assert cancelled.status is AnalysisDeliverableReviewStatus.CANCELLED

            rev_dash = _as(
                "李华",
                lambda c, db, p: collab_service.create_deliverable_review(
                    c,
                    db,
                    p,
                    dto.CreateDeliverableReviewRequest(
                        target_kind=AnalysisDeliverableKind.DASHBOARD,
                        target_id=dashboard_uuid,
                    ),
                    _clock,
                ),
            )
            approved_dash = _as(
                "赵磊",
                lambda c, db, p: collab_service.decide_deliverable_review(
                    c,
                    db,
                    p,
                    rev_dash.id,
                    dto.DecideDeliverableReviewRequest(
                        decision="approved",
                        decision_note="大盘口径核对通过",
                        expected_version=1,
                    ),
                    _clock,
                ),
            )
            assert approved_dash.status is AnalysisDeliverableReviewStatus.APPROVED

            # 列表按项目隔离：非项目成员访问返回 404，全局列表不返回项目内审核单
            with pytest.raises(AppError) as out_list_err:
                _as(
                    "张明",
                    lambda c, db, p: collab_service.list_deliverable_reviews(
                        c, db, platform=p, project_id=project_uuid
                    ),
                )
            assert out_list_err.value.code is ErrorCode.NOT_FOUND
            out_global = _as("张明", lambda c, db, p: collab_service.list_deliverable_reviews(c, db, platform=p))
            assert out_global.items == []

            # 验证租户库持久化结果：v3 快照、清空后的 Python 确认签章、通知与审计
            sync_eng = create_engine(tenant_a_db_url, poolclass=NullPool)
            try:
                with sync_eng.connect() as conn:
                    canvas_row = conn.execute(
                        sa.select(AnalysisCanvas.version, AnalysisCanvas.confirmations).where(
                            AnalysisCanvas.id == canvas_uuid
                        )
                    ).one()
                    assert canvas_row[0] == 3
                    assert canvas_row[1] == {}

                    v3_snap = conn.execute(
                        sa.select(AnalysisCanvasVersion.note).where(
                            AnalysisCanvasVersion.canvas_id == canvas_uuid,
                            AnalysisCanvasVersion.version == 3,
                        )
                    ).scalar_one()
                    assert "三方冲突合并（基于 v1 与 v2）" in (v3_snap or "")

                    mention_rows = conn.execute(
                        sa.select(Notification.recipient_employee_id, Notification.dedupe_key).where(
                            Notification.template_code == TemplateCode.ANALYSIS_COMMENT_MENTION.value
                        )
                    ).all()
                    assert mention_rows == [(editor_emp, f"analysis_comment_mention:{comment_id}:{editor_emp}")]

                    review_notifs = (
                        conn.execute(
                            sa.select(Notification.template_code).where(
                                Notification.template_code.in_(
                                    [
                                        TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_PENDING.value,
                                        TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_DECIDED.value,
                                    ]
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_PENDING.value in review_notifs
                    assert TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_DECIDED.value in review_notifs

                    audit_actions = set(
                        conn.execute(
                            sa.select(TenantAuditEvent.action).where(
                                TenantAuditEvent.action.in_(
                                    [
                                        TenantAuditAction.ANALYSIS_CANVAS_MERGE.value,
                                        TenantAuditAction.ANALYSIS_DELIVERABLE_REVIEW.value,
                                    ]
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert audit_actions == {
                        TenantAuditAction.ANALYSIS_CANVAS_MERGE.value,
                        TenantAuditAction.ANALYSIS_DELIVERABLE_REVIEW.value,
                    }
            finally:
                sync_eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_phase4_collab_http_api_end_to_end(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """端到端 HTTP API 测试：在线状态/软锁互斥与过期抢锁、三方合并预览/应用/乐观锁、@提及通知、成果审核与防越权。"""
    storage_root = tmp_path / "files_p4_api"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key()).model_copy(
            update={"file_storage_root": storage_root}
        )

        owner_acc = sample.accounts["李华"]
        editor_acc = sample.accounts["赵磊"]
        viewer_acc = sample.accounts["王芳"]
        outsider_acc = sample.accounts["张明"]

        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        editor_emp = editor_acc.employee_ids_by_tenant["A"]
        viewer_emp = viewer_acc.employee_ids_by_tenant["A"]
        outsider_emp = outsider_acc.employee_ids_by_tenant["A"]

        dept1 = tenant_a.departments["sales_1"]
        dept2 = tenant_a.departments["sales_2"]

        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=owner_emp,
            department_id=dept1,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=editor_emp,
            department_id=dept2,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=viewer_emp,
            department_id=dept2,
            permission_codes=[ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ],
        )
        # 非项目成员即便持有全局管理权限，也必须被项目隔离拦为 404 不可枚举
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=outsider_emp,
            department_id=dept2,
            permission_codes=[ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_MANAGE],
        )

        now_box = [datetime.now(UTC)]
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_h = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))
                editor_h = _auth(_login_tenant(client, username=editor_acc.username, tenant_id=tenant_a.tenant_id))
                viewer_h = _auth(_login_tenant(client, username=viewer_acc.username, tenant_id=tenant_a.tenant_id))
                outsider_h = _auth(_login_tenant(client, username=outsider_acc.username, tenant_id=tenant_a.tenant_id))

                project_id, ds_id, canvas_id, report_id, dashboard_id = _seed_project_canvas_report_dashboard(
                    client,
                    owner_h=owner_h,
                    owner_emp=owner_emp,
                    editor_emp=editor_emp,
                    viewer_emp=viewer_emp,
                    include_python=False,
                )

                # ------------------------------------------------------------------
                # 1. 在线状态与节点软锁互斥 / 过期自动清理后可抢锁 / 非成员 404
                # ------------------------------------------------------------------
                assert client.get(f"{ANALYSIS}/canvases/{canvas_id}/presence", headers=outsider_h).status_code == 404
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/presence",
                        headers=outsider_h,
                        json={"base_version": 1, "action": "heartbeat"},
                    ).status_code
                    == 404
                )

                # Owner 申请软锁
                p_lock = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/presence",
                    headers=owner_h,
                    json={
                        "base_version": 1,
                        "focused_node_id": "flt_price",
                        "action": "acquire_lock",
                        "lock_node_id": "flt_price",
                    },
                )
                assert p_lock.status_code == 200, p_lock.text
                lock_body = p_lock.json()
                assert lock_body["ttl_seconds"] == 90
                assert lock_body["server_version"] == 1
                assert len(lock_body["items"]) == 1
                assert lock_body["items"][0]["locked_node_id"] == "flt_price"

                # Viewer 仅可读心跳，不能抢锁（403）
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/presence",
                        headers=viewer_h,
                        json={"base_version": 1, "action": "heartbeat", "focused_node_id": "root"},
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/presence",
                        headers=viewer_h,
                        json={"base_version": 1, "action": "acquire_lock", "lock_node_id": "flt_price"},
                    ).status_code
                    == 403
                )

                # Editor 抢同一节点软锁 -> 409 OBJECT_VERSION_CONFLICT
                p_conflict = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/presence",
                    headers=editor_h,
                    json={"base_version": 1, "action": "acquire_lock", "lock_node_id": "flt_price"},
                )
                assert p_conflict.status_code == 409, p_conflict.text
                assert p_conflict.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value
                assert p_conflict.json()["detail"]["conflict_kind"] == "node_locked"

                # 推进 95 秒（短于令牌有效期）触发旧软锁过期，Editor 立即抢锁成功
                now_box[0] = now_box[0] + timedelta(seconds=95)
                p_reacquire = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/presence",
                    headers=editor_h,
                    json={"base_version": 1, "action": "acquire_lock", "lock_node_id": "flt_price"},
                )
                assert p_reacquire.status_code == 200, p_reacquire.text
                assert len(p_reacquire.json()["items"]) == 1
                assert p_reacquire.json()["items"][0]["employee_id"] == str(editor_emp)
                assert p_reacquire.json()["items"][0]["locked_node_id"] == "flt_price"

                p_get = client.get(f"{ANALYSIS}/canvases/{canvas_id}/presence", headers=owner_h)
                assert p_get.status_code == 200, p_get.text
                assert len(p_get.json()["items"]) == 1

                # 释放并离开
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/presence",
                        headers=editor_h,
                        json={"base_version": 1, "action": "release_lock", "lock_node_id": "flt_price"},
                    ).status_code
                    == 200
                )
                p_leave = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/presence",
                    headers=editor_h,
                    json={"base_version": 1, "action": "leave"},
                )
                assert p_leave.status_code == 200
                assert p_leave.json()["items"] == []

                # ------------------------------------------------------------------
                # 2. 确定性三方冲突合并预览、应用与乐观锁 409
                # ------------------------------------------------------------------
                v2_def = _base_canvas_definition(ds_id)
                v2_def["nodes"][1]["config"]["value"] = 120
                v2_def["nodes"].append(
                    {
                        "id": "sort_srv",
                        "type": "sort",
                        "config_version": 1,
                        "config": {"column": "price_sum", "descending": True},
                    }
                )
                v2_def["edges"].append(
                    {
                        "id": "e_srv",
                        "source": "agg_price",
                        "source_port": "output",
                        "target": "sort_srv",
                        "target_port": "main",
                        "ordinal": 0,
                    }
                )
                save_v2 = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "id": canvas_id,
                        "version": 1,
                        "name": "华东报价协同画布",
                        "project_id": project_id,
                        "is_recipe": False,
                        "definition": v2_def,
                    },
                )
                assert save_v2.status_code == 200, save_v2.text
                assert save_v2.json()["version"] == 2

                local_conflict_def = _base_canvas_definition(ds_id)
                local_conflict_def["nodes"][1]["config"]["value"] = 150

                # Viewer 不可合并（403），Outsider 不可见（404）
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/merge-preview",
                        headers=viewer_h,
                        json={"base_version": 1, "local_definition": local_conflict_def},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/merge-preview",
                        headers=outsider_h,
                        json={"base_version": 1, "local_definition": local_conflict_def},
                    ).status_code
                    == 404
                )

                m_prev = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/merge-preview",
                    headers=editor_h,
                    json={"base_version": 1, "local_definition": local_conflict_def},
                )
                assert m_prev.status_code == 200, m_prev.text
                prev_body = m_prev.json()
                assert prev_body["can_auto_merge"] is False
                assert prev_body["server_version"] == 2
                assert len(prev_body["conflicts"]) == 1
                assert prev_body["conflicts"][0]["conflict_key"] == "node:flt_price"
                assert prev_body["conflicts"][0]["conflict_kind"] == "node_both_modified"

                # 未带冲突决议 -> 422
                m_unresolved = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/merge-apply",
                    headers=editor_h,
                    json={
                        "base_version": 1,
                        "expected_server_version": 2,
                        "local_definition": local_conflict_def,
                        "resolutions": {},
                    },
                )
                assert m_unresolved.status_code == 422, m_unresolved.text

                # 过期 expected_server_version -> 409
                m_stale = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/merge-apply",
                    headers=editor_h,
                    json={
                        "base_version": 1,
                        "expected_server_version": 1,
                        "local_definition": local_conflict_def,
                        "resolutions": {"node:flt_price": "use_local"},
                    },
                )
                assert m_stale.status_code == 409, m_stale.text
                assert m_stale.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value

                # 正确乐观锁 + 决议 -> 200（保留服务端新增 sort_srv + 本地 flt_price 改为南京）
                m_apply = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/merge-apply",
                    headers=editor_h,
                    json={
                        "base_version": 1,
                        "expected_server_version": 2,
                        "local_definition": local_conflict_def,
                        "resolutions": {"node:flt_price": "use_local"},
                    },
                )
                assert m_apply.status_code == 200, m_apply.text
                apply_body = m_apply.json()
                assert apply_body["previous_server_version"] == 2
                assert apply_body["merged_version"] == 3
                assert apply_body["resolved_conflict_count"] == 1
                merged_nodes = {n["id"]: n for n in apply_body["merged_definition"]["nodes"]}
                assert merged_nodes["flt_price"]["config"]["value"] == 150
                assert "sort_srv" in merged_nodes

                # ------------------------------------------------------------------
                # 3. 节点评论 @工号 触发站内通知（项目成员收到、非成员不越权）
                # ------------------------------------------------------------------
                c_resp = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/comments",
                    headers=owner_h,
                    json={
                        "node_id": "agg_price",
                        "body": "合并完成，请 @SUBJ_ZL 抽检；非成员 @SUBJ_ZM 不应收到通知",
                    },
                )
                assert c_resp.status_code == 200, c_resp.text
                comment_id = str(c_resp.json()["id"])

                # ------------------------------------------------------------------
                # 4. 成果审核流：提审、防自审 403、退回、批准、撤回、列表隔离与通知落盘
                # ------------------------------------------------------------------
                # 非项目成员提交/列表/裁决拦截
                assert (
                    client.post(
                        f"{ANALYSIS}/reviews",
                        headers=outsider_h,
                        json={"target_kind": "canvas", "target_id": canvas_id},
                    ).status_code
                    == 404
                )
                assert (
                    client.get(f"{ANALYSIS}/reviews", headers=outsider_h, params={"project_id": project_id}).status_code
                    == 404
                )

                # 指定非项目成员审核 -> 422
                assert (
                    client.post(
                        f"{ANALYSIS}/reviews",
                        headers=owner_h,
                        json={
                            "target_kind": "canvas",
                            "target_id": canvas_id,
                            "reviewer_employee_id": str(outsider_emp),
                        },
                    ).status_code
                    == 422
                )

                # Owner 提交画布审核并指定 Editor
                r_create = client.post(
                    f"{ANALYSIS}/reviews",
                    headers=owner_h,
                    json={
                        "target_kind": "canvas",
                        "target_id": canvas_id,
                        "summary": "请复核 v3 合并画布",
                        "reviewer_employee_id": str(editor_emp),
                    },
                )
                assert r_create.status_code == 200, r_create.text
                review_id = str(r_create.json()["id"])
                assert r_create.json()["status"] == "pending"
                assert r_create.json()["target_version"] == 3

                # 同一目标重复待审 -> 409
                r_dup = client.post(
                    f"{ANALYSIS}/reviews",
                    headers=owner_h,
                    json={"target_kind": "canvas", "target_id": canvas_id},
                )
                assert r_dup.status_code == 409, r_dup.text
                assert r_dup.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value

                # Owner 自审 -> 403 APPROVAL_SELF_REVIEW
                r_self = client.post(
                    f"{ANALYSIS}/reviews/{review_id}/decision",
                    headers=owner_h,
                    json={"decision": "approved", "expected_version": 1},
                )
                assert r_self.status_code == 403, r_self.text
                assert r_self.json()["code"] == ErrorCode.APPROVAL_SELF_REVIEW.value

                # Viewer 裁决 -> 403；Outsider 裁决 -> 404
                assert (
                    client.post(
                        f"{ANALYSIS}/reviews/{review_id}/decision",
                        headers=viewer_h,
                        json={"decision": "approved", "expected_version": 1},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/reviews/{review_id}/decision",
                        headers=outsider_h,
                        json={"decision": "approved", "expected_version": 1},
                    ).status_code
                    == 404
                )

                # Editor 退回修改
                r_changes = client.post(
                    f"{ANALYSIS}/reviews/{review_id}/decision",
                    headers=editor_h,
                    json={
                        "decision": "changes_requested",
                        "decision_note": "请核对南京门店口径",
                        "expected_version": 1,
                    },
                )
                assert r_changes.status_code == 200, r_changes.text
                assert r_changes.json()["status"] == "changes_requested"
                assert r_changes.json()["version"] == 2

                # 重新提审并由 Editor 批准
                r_create2 = client.post(
                    f"{ANALYSIS}/reviews",
                    headers=owner_h,
                    json={
                        "target_kind": "canvas",
                        "target_id": canvas_id,
                        "reviewer_employee_id": str(editor_emp),
                    },
                )
                assert r_create2.status_code == 200, r_create2.text
                review2_id = str(r_create2.json()["id"])

                r_approve = client.post(
                    f"{ANALYSIS}/reviews/{review2_id}/decision",
                    headers=editor_h,
                    json={"decision": "approved", "decision_note": "复核通过", "expected_version": 1},
                )
                assert r_approve.status_code == 200, r_approve.text
                assert r_approve.json()["status"] == "approved"

                # Report 提审后由发起人撤回；Dashboard 提审并由 Editor 批准
                r_rep = client.post(
                    f"{ANALYSIS}/reviews",
                    headers=owner_h,
                    json={"target_kind": "report", "target_id": report_id, "reviewer_employee_id": str(editor_emp)},
                )
                assert r_rep.status_code == 200, r_rep.text
                rep_review_id = str(r_rep.json()["id"])
                r_cancel = client.post(
                    f"{ANALYSIS}/reviews/{rep_review_id}/decision",
                    headers=owner_h,
                    json={"decision": "cancelled", "decision_note": "先补充章节再提审", "expected_version": 1},
                )
                assert r_cancel.status_code == 200, r_cancel.text
                assert r_cancel.json()["status"] == "cancelled"

                r_dash = client.post(
                    f"{ANALYSIS}/reviews",
                    headers=owner_h,
                    json={"target_kind": "dashboard", "target_id": dashboard_id},
                )
                assert r_dash.status_code == 200, r_dash.text
                assert (
                    client.post(
                        f"{ANALYSIS}/reviews/{r_dash.json()['id']}/decision",
                        headers=editor_h,
                        json={"decision": "approved", "expected_version": 1},
                    ).status_code
                    == 200
                )

                # 列表筛选验证
                list_all = client.get(f"{ANALYSIS}/reviews", headers=owner_h, params={"project_id": project_id})
                assert list_all.status_code == 200, list_all.text
                assert len(list_all.json()["items"]) == 4

                list_out = client.get(f"{ANALYSIS}/reviews", headers=outsider_h)
                assert list_out.status_code == 200
                assert list_out.json()["items"] == []

            # 验证数据库通知落盘与审计完整性
            sync_eng = create_engine(tenant_a_db_url, poolclass=NullPool)
            try:
                with sync_eng.connect() as conn:
                    mention_notifs = conn.execute(
                        sa.select(Notification.recipient_employee_id, Notification.dedupe_key).where(
                            Notification.template_code == TemplateCode.ANALYSIS_COMMENT_MENTION.value
                        )
                    ).all()
                    assert mention_notifs == [(editor_emp, f"analysis_comment_mention:{comment_id}:{editor_emp}")]

                    pending_notifs = (
                        conn.execute(
                            sa.select(Notification.recipient_employee_id).where(
                                Notification.template_code == TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_PENDING.value
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert editor_emp in pending_notifs
                    assert outsider_emp not in pending_notifs

                    decided_notifs = (
                        conn.execute(
                            sa.select(Notification.recipient_employee_id).where(
                                Notification.template_code == TemplateCode.ANALYSIS_DELIVERABLE_REVIEW_DECIDED.value
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert owner_emp in decided_notifs
            finally:
                sync_eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_merge_apply_enforces_save_canvas_governance_and_review_hardening(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归验证：merge-apply 严禁绕过 save_canvas 校验（AI SQL 确认、Python 来源防篡改、组织匹配与语义推演），
    同时验证成果审核版本一致性、独立成果审核人读权及评论 @提及 数据集读权对齐。
    """
    storage_root = tmp_path / "files_p4_merge_guard"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key()).model_copy(
            update={"file_storage_root": storage_root}
        )

        owner_acc = sample.accounts["李华"]
        editor_acc = sample.accounts["赵磊"]
        viewer_acc = sample.accounts["王芳"]
        outsider_acc = sample.accounts["张明"]

        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        editor_emp = editor_acc.employee_ids_by_tenant["A"]
        viewer_emp = viewer_acc.employee_ids_by_tenant["A"]
        outsider_emp = outsider_acc.employee_ids_by_tenant["A"]

        dept1 = tenant_a.departments["sales_1"]
        dept2 = tenant_a.departments["sales_2"]

        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=owner_emp,
            department_id=dept1,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_PYTHON_AUTHOR,
            ],
        )
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=editor_emp,
            department_id=dept2,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_PYTHON_AUTHOR,
            ],
        )
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=viewer_emp,
            department_id=dept2,
            permission_codes=[ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ],
        )
        # 张明仅持有画布读权，无管理权限，也无独立成果读权
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=outsider_emp,
            department_id=dept2,
            permission_codes=[ANALYSIS_CANVAS_READ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_h = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))
                editor_h = _auth(_login_tenant(client, username=editor_acc.username, tenant_id=tenant_a.tenant_id))

                project_id, ds_id, canvas_id, _report_id, _dash_id = _seed_project_canvas_report_dashboard(
                    client,
                    owner_h=owner_h,
                    owner_emp=owner_emp,
                    editor_emp=editor_emp,
                    viewer_emp=viewer_emp,
                    include_python=False,
                )
                # 授予 code 权限以便保存并测试 AI 起草 Python / SQL 节点治理规则
                grant_code_pol = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=owner_h,
                    json={
                        "version": 2,
                        "policies": [
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": str(emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "code"],
                                "model_access_level": "summary",
                            }
                            for emp in (owner_emp, editor_emp, viewer_emp)
                        ],
                    },
                )
                assert grant_code_pol.status_code == 200, grant_code_pol.text

                # 先保存一个带 AI 起草 Python 节点的 v2 画布（模拟 AI 起草后保存）
                v2_ai_py = _base_canvas_definition(ds_id)
                v2_ai_py["nodes"].append(
                    {
                        "id": "py_ai",
                        "type": "python",
                        "label": "AI 派生计算",
                        "config_version": 1,
                        "config": {
                            "code": 'def compute(df):\n    return df.with_columns((pl.col("price") + 1).alias("p1"))',
                            "code_source": "ai_draft",
                        },
                    }
                )
                v2_ai_py["edges"].append(
                    {
                        "id": "e_py_ai",
                        "source": "flt_price",
                        "source_port": "output",
                        "target": "py_ai",
                        "target_port": "main",
                        "ordinal": 0,
                    }
                )
                r_v2 = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "id": canvas_id,
                        "version": 1,
                        "name": "华东报价协同画布",
                        "project_id": project_id,
                        "is_recipe": False,
                        "definition": v2_ai_py,
                    },
                )
                assert r_v2.status_code == 200, r_v2.text
                assert r_v2.json()["version"] == 2

                # 1) 篡改 AI 起草 Python 节点的 code_source 为 user -> merge-apply 必须报 422 "不能更改草稿来源"
                tamper_py_def = _base_canvas_definition(ds_id)
                tamper_py_def["nodes"].append(
                    {
                        "id": "py_ai",
                        "type": "python",
                        "label": "AI 派生计算",
                        "config_version": 1,
                        "config": {
                            "code": 'def compute(df):\n    return df.with_columns((pl.col("price") + 1).alias("p1"))',
                            "code_source": "user",
                        },
                    }
                )
                tamper_py_def["edges"].append(
                    {
                        "id": "e_py_ai",
                        "source": "flt_price",
                        "source_port": "output",
                        "target": "py_ai",
                        "target_port": "main",
                        "ordinal": 0,
                    }
                )
                r_tamper_py = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/merge-apply",
                    headers=editor_h,
                    json={
                        "base_version": 2,
                        "expected_server_version": 2,
                        "local_definition": tamper_py_def,
                        "resolutions": {},
                    },
                )
                assert r_tamper_py.status_code == 422, r_tamper_py.text
                assert "不能更改草稿来源" in r_tamper_py.text

                # 2) 未确认 AI 起草 SQL 节点 -> merge-apply 必须报 422 "请先核对并确认 SQL 草稿"
                ai_sql_text = 'SELECT city, sum("price") FROM dataset GROUP BY city'
                local_ai_sql = _base_canvas_definition(ds_id)
                local_ai_sql["nodes"].append(
                    {
                        "id": "sql_ai",
                        "type": "sql",
                        "label": "AI SQL",
                        "config_version": 1,
                        "config": {"sql": ai_sql_text, "code_source": "ai_draft"},
                    }
                )
                local_ai_sql["edges"].append(
                    {
                        "id": "e_sql_ai",
                        "source": "flt_price",
                        "source_port": "output",
                        "target": "sql_ai",
                        "target_port": "main",
                        "ordinal": 0,
                    }
                )
                r_sql_unconfirmed = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/merge-apply",
                    headers=editor_h,
                    json={
                        "base_version": 1,
                        "expected_server_version": 2,
                        "local_definition": local_ai_sql,
                        "resolutions": {},
                    },
                )
                assert r_sql_unconfirmed.status_code == 422, r_sql_unconfirmed.text
                assert "请先核对并确认 SQL 草稿" in r_sql_unconfirmed.text

                # 3) 语义无效列（过滤不存在的列）-> merge-apply 必须被 evaluate 拦截返回 422
                bad_semantic_def = _base_canvas_definition(ds_id)
                bad_semantic_def["nodes"][1]["config"]["column"] = "non_existent_col"
                r_bad_sem = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/merge-apply",
                    headers=editor_h,
                    json={
                        "base_version": 1,
                        "expected_server_version": 2,
                        "local_definition": bad_semantic_def,
                        "resolutions": {},
                    },
                )
                assert r_bad_sem.status_code == 422, r_bad_sem.text

                # 4) 无组织读权却在 merge-apply 中写入 org_match 节点 -> 必须被 load_org_match_lookups 拒绝 403
                org_match_def = _base_canvas_definition(ds_id)
                org_match_def["nodes"].append(
                    {
                        "id": "om_1",
                        "type": "org_match",
                        "label": "经办人匹配",
                        "config_version": 1,
                        "config": {
                            "mode": "department",
                            "left_key": "store",
                            "department_match_by": "name",
                        },
                    }
                )
                org_match_def["edges"].append(
                    {
                        "id": "e_om",
                        "source": "flt_price",
                        "source_port": "output",
                        "target": "om_1",
                        "target_port": "main",
                        "ordinal": 0,
                    }
                )
                r_org_denied = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/merge-apply",
                    headers=editor_h,
                    json={
                        "base_version": 1,
                        "expected_server_version": 2,
                        "local_definition": org_match_def,
                        "resolutions": {},
                    },
                )
                assert r_org_denied.status_code == 403, r_org_denied.text

                # 5) 携带合法 sql_confirmations 后 merge-apply 通过，且 AI SQL 来源保持 ai_draft（升级至 v3）
                r_sql_ok = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/merge-apply",
                    headers=editor_h,
                    json={
                        "base_version": 1,
                        "expected_server_version": 2,
                        "local_definition": local_ai_sql,
                        "resolutions": {},
                        "sql_confirmations": {"sql_ai": digest(ai_sql_text)},
                    },
                )
                assert r_sql_ok.status_code == 200, r_sql_ok.text
                assert r_sql_ok.json()["merged_version"] == 3
                sql_node_after = next(n for n in r_sql_ok.json()["merged_definition"]["nodes"] if n["id"] == "sql_ai")
                assert sql_node_after["config"]["code_source"] == "ai_draft"

                # 6) 成果审核防“批准旧版本”：提审 v3 后将画布更新为 v4，此时批准必须返回 409 OBJECT_VERSION_CONFLICT
                rev_v3 = client.post(
                    f"{ANALYSIS}/reviews",
                    headers=owner_h,
                    json={
                        "target_kind": "canvas",
                        "target_id": canvas_id,
                        "reviewer_employee_id": str(editor_emp),
                    },
                )
                assert rev_v3.status_code == 200, rev_v3.text
                rev_v3_id = str(rev_v3.json()["id"])

                v4_def = r_sql_ok.json()["merged_definition"]
                v4_def["nodes"][1]["config"]["value"] = 135
                r_v4 = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "id": canvas_id,
                        "version": 3,
                        "name": "华东报价协同画布",
                        "project_id": project_id,
                        "is_recipe": False,
                        "definition": v4_def,
                    },
                )
                assert r_v4.status_code == 200, r_v4.text
                assert r_v4.json()["version"] == 4

                r_stale_approve = client.post(
                    f"{ANALYSIS}/reviews/{rev_v3_id}/decision",
                    headers=editor_h,
                    json={"decision": "approved", "expected_version": 1},
                )
                assert r_stale_approve.status_code == 409, r_stale_approve.text
                assert r_stale_approve.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value

                # 退回修改仍允许处理已过期提审单
                r_stale_reject = client.post(
                    f"{ANALYSIS}/reviews/{rev_v3_id}/decision",
                    headers=editor_h,
                    json={
                        "decision": "changes_requested",
                        "decision_note": "画布已变更为 v4，请重提",
                        "expected_version": 1,
                    },
                )
                assert r_stale_reject.status_code == 200, r_stale_reject.text

                # 7) 独立成果（project_id is None）指定无读权审核人（张明）必须被 422 拦截，不泄露成果标题通知
                standalone_rep = client.post(
                    f"{ANALYSIS}/reports",
                    headers=owner_h,
                    json={
                        "title": "独立机密周报",
                        "mode": "dynamic",
                        "blocks": [{"block_id": "b1", "block_type": "text", "title": "概述", "content": "内容"}],
                    },
                )
                assert standalone_rep.status_code == 200, standalone_rep.text
                standalone_rep_id = str(standalone_rep.json()["id"])

                r_unauth_reviewer = client.post(
                    f"{ANALYSIS}/reviews",
                    headers=owner_h,
                    json={
                        "target_kind": "report",
                        "target_id": standalone_rep_id,
                        "reviewer_employee_id": str(outsider_emp),
                    },
                )
                assert r_unauth_reviewer.status_code == 422, r_unauth_reviewer.text

                # 8) 评论 @提及 对齐 list_node_comments：撤销 viewer 数据集读权后不得向其发提及通知
                revoke_viewer_pol = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=owner_h,
                    json={
                        "version": 3,
                        "policies": [
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": str(emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "code"],
                                "model_access_level": "summary",
                            }
                            for emp in (owner_emp, editor_emp)
                        ],
                    },
                )
                assert revoke_viewer_pol.status_code == 200, revoke_viewer_pol.text

                r_cmt = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/comments",
                    headers=owner_h,
                    json={"node_id": "agg_price", "body": "请 @王芳 和 @赵磊 确认口径"},
                )
                assert r_cmt.status_code == 200, r_cmt.text
                cmt_id = str(r_cmt.json()["id"])

            sync_eng = create_engine(tenant_a_db_url, poolclass=NullPool)
            try:
                with sync_eng.connect() as conn:
                    mention_emp_ids = set(
                        conn.execute(
                            sa.select(Notification.recipient_employee_id).where(
                                Notification.template_code == TemplateCode.ANALYSIS_COMMENT_MENTION.value,
                                Notification.dedupe_key.like(f"analysis_comment_mention:{cmt_id}:%"),
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert editor_emp in mention_emp_ids
                    assert viewer_emp not in mention_emp_ids
            finally:
                sync_eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))
