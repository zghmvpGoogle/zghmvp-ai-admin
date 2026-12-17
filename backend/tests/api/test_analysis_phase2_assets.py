"""第二阶段专业资产服务真实 PostgreSQL 18 行为与安全边界测试（P2-03 / #338）。

覆盖四大专业资产域：
1. Q24 画布历史版本快照、结构化差异对比、安全回滚（递增新版本 + 清空旧 Python 签章 + 撤权拦截 + 项目边界）；
2. Q28 版本化业务标准化规则库（v1 -> v2 不可变发布、乐观锁、精确差异与口径解释、跨资产影响面不泄露私有项目）；
3. Q23 可复用参数化子流程（禁临时 Excel、防内部成环与跨子流程自引用/嵌套成环、端口校验、项目角色与归档控制）；
4. Q14/Q15 显式派生数据集快照（创建、配额与默认最小五级策略、禁临时 Excel 422、禁涉人明细 403、刷新快照 v2、
   读取前强制重验上游撤权/行范围收窄/字段降权 403、血缘影响面严格过滤私有项目资产）。
"""

from __future__ import annotations

import asyncio
import base64
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.auth import TenantContext
from app.auth.guard import build_cli_tenant_context, utc_now
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisCanvasVersion,
    AnalysisDashboard,
    AnalysisDataset,
    AnalysisDatasetPolicy,
    AnalysisDerivedSnapshot,
    AnalysisProjectStatus,
    AnalysisReport,
    AnalysisReportMode,
    AnalysisRuleKind,
    AnalysisRuleVersion,
    AnalysisSubflow,
    CanvasDataset,
    DatasetModelAccessLevel,
    DatasetPolicyEffect,
    DatasetRowScopeMode,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.files import FileCategory, FileStatus, StoredFile, TenantStorageUsage
from app.db.tenant.object_grants import ObjectGrantGranteeType
from app.engine.analytics.plan import Edge, Parameter
from app.main import create_app
from app.modules.analysis import derived_service, rules_service, subflows_service, versions_service
from app.modules.analysis import phase2_assets_schemas as p2
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


@asynccontextmanager
async def _open_sessions(
    platform_url: str,
    tenant_id: UUID,
    config_store: ConfigStore,
) -> AsyncGenerator[tuple[AsyncSession, AsyncSession]]:
    engine = create_platform_engine(platform_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    try:
        with bind_config_store(config_store):
            async with (
                factory() as ps,
                open_tenant_session(tenant_id, platform_session=ps, engine_pool=pool) as ts,
            ):
                await ts.rollback()
                await ps.rollback()
                yield ps, ts
    finally:
        await pool.dispose_all()
        await engine.dispose()


async def _ctx_for(
    ps: AsyncSession,
    ts: AsyncSession,
    *,
    tenant_id: UUID,
    account_id: UUID,
) -> TenantContext:
    ctx = await build_cli_tenant_context(
        ps,
        ts,
        tenant_id=tenant_id,
        actor_account_id=account_id,
        clock=utc_now,
    )
    await ts.rollback()
    await ps.rollback()
    return ctx


def _as_support_ctx(ctx: TenantContext) -> TenantContext:
    return replace(ctx, support_grant_id=uuid4())


def _create_file_dataset_http(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    csv_text: str,
    project_id: str | None = None,
    policies: list[dict[str, object]] | None = None,
) -> tuple[UUID, int]:
    body: dict[str, object] = {
        "name": name,
        "original_filename": "market.csv",
        "batch_label": "第一批",
        "xlsx": _b64(csv_text),
        "sheet": "CSV",
        "file_format": "csv",
        "selected_columns": [
            {"index": 1, "name": "collect_id", "kind": "dimension"},
            {"index": 2, "name": "city", "kind": "dimension"},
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
    return UUID(data["id"]), int(data["version"])


def test_canvas_versions_snapshot_diff_rollback_and_python_confirmation_reset(
    platform_admin_url: str,
) -> None:
    """Q24：画布历史版本快照（含老画布首版回退兼容）、结构化差异、递增新版本回滚、清空旧 Python 签章与撤权/项目拦截。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        alice = sample.accounts["赵磊"]
        alice_emp = alice.employee_ids_by_tenant["A"]
        bob = sample.accounts["李华"]
        bob_emp = bob.employee_ids_by_tenant["A"]
        outsider = sample.accounts["陈静"]
        outsider_emp = outsider.employee_ids_by_tenant["A"]

        for emp_id in (alice_emp, bob_emp, outsider_emp):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_PYTHON_AUTHOR,
                ],
            )

        csv_text = "collect_id,city,price\nR1,华东,10\nR2,华东,20\nR3,华南,30\n"
        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                alice_headers = _auth(_login_tenant(client, username=alice.username, tenant_id=tenant_a.tenant_id))

                # 在项目中创建画布（Alice 为 owner，Bob 为 viewer，Outsider 非成员）
                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=alice_headers,
                    json={
                        "name": "版本回滚项目",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(bob_emp), "role": "viewer"},
                        ],
                    },
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = UUID(proj_resp.json()["id"])

                ds_id, ds_ver = _create_file_dataset_http(
                    client,
                    alice_headers,
                    name="版本测试市场表",
                    csv_text=csv_text,
                    project_id=str(project_id),
                    policies=[
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(alice_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit", "code", "export"],
                            "model_access_level": "none",
                        },
                        {
                            "project_id": str(project_id),
                            "grantee_type": "employee",
                            "grantee_id": str(bob_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "code"],
                            "model_access_level": "none",
                        },
                    ],
                )

                # 创建含 Python 节点的画布（用户自写 Python 节点在首次保存时自动签章确认）
                canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=alice_headers,
                    json={
                        "name": "含Python代码版本画布",
                        "project_id": str(project_id),
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(ds_id)},
                                },
                                {
                                    "id": "py1",
                                    "type": "python",
                                    "config_version": 1,
                                    "config": {
                                        "code": (
                                            "def compute(df):\n"
                                            '    return df.with_columns((pl.col("price") * 2).alias("double_price"))'
                                        ),
                                        "code_source": "user",
                                        "groups": [],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "py1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert canvas_resp.status_code == 200, canvas_resp.text
                canvas_id = UUID(canvas_resp.json()["id"])

                # v1 可直接运行（因为创建时已签章确认）
                run_v1 = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=alice_headers,
                    json={"version": 1},
                )
                assert run_v1.status_code == 200, run_v1.text

                fake_rule_id = str(uuid4())

                async def _exercise_versions() -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        bob_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=bob.account_id)
                        outsider_ctx = await _ctx_for(
                            ps, ts, tenant_id=tenant_a.tenant_id, account_id=outsider.account_id
                        )

                        # 1. 新保存画布已自动写入不可变 v1 快照
                        auto_list = await versions_service.list_canvas_versions(alice_ctx, ts, ps, canvas_id=canvas_id)
                        assert auto_list.current_version == 1
                        assert len(auto_list.items) == 1
                        assert auto_list.items[0].id is not None
                        assert auto_list.items[0].version == 1
                        assert auto_list.items[0].is_current is True
                        await ts.rollback()
                        await ps.rollback()

                        # 1b. 删除快照模拟老画布尚无历史快照行 -> 首版回退兼容返回当前 v1 摘要
                        await ts.execute(
                            sa.delete(AnalysisCanvasVersion).where(AnalysisCanvasVersion.canvas_id == canvas_id)
                        )
                        await ts.commit()
                        fallback_list = await versions_service.list_canvas_versions(
                            alice_ctx, ts, ps, canvas_id=canvas_id
                        )
                        assert fallback_list.current_version == 1
                        assert len(fallback_list.items) == 1
                        assert fallback_list.items[0].id is None
                        assert fallback_list.items[0].version == 1
                        assert fallback_list.items[0].is_current is True
                        await ts.rollback()
                        await ps.rollback()

                        # 2. 写入 v1 快照并推进至 v2（含新增节点、修改配置、新增参数与 standardize 规则版本）
                        cv = await ts.get(AnalysisCanvas, canvas_id)
                        assert cv is not None
                        assert "py1" in cv.confirmations
                        await versions_service.record_canvas_version_snapshot(
                            ts, canvas=cv, actor_employee_id=alice_emp, note="初始正式版"
                        )
                        v2_def = {
                            "schema_version": 2,
                            "nodes": [
                                *cv.definition["nodes"],
                                {
                                    "id": "std1",
                                    "type": "standardize",
                                    "config_version": 1,
                                    "config": {"rule_set_id": fake_rule_id, "rule_version": 2, "column": "city"},
                                },
                            ],
                            "edges": [
                                *cv.definition["edges"],
                                {
                                    "id": "e2",
                                    "source": "py1",
                                    "source_port": "output",
                                    "target": "std1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                            "positions": {},
                        }
                        cv.definition = v2_def
                        cv.is_recipe = True
                        cv.parameters = [{"name": "target_city", "kind": "dimension"}]
                        cv.version = 2
                        await ts.flush()
                        snap_v2 = await versions_service.record_canvas_version_snapshot(
                            ts, canvas=cv, actor_employee_id=alice_emp, note="新增区域标准化步骤"
                        )
                        assert snap_v2.rule_versions == {fake_rule_id: [2]}
                        await ts.commit()

                        # 3. 列表降序 + 差异对比 v1 -> v2
                        ver_list = await versions_service.list_canvas_versions(alice_ctx, ts, ps, canvas_id=canvas_id)
                        assert [v.version for v in ver_list.items] == [2, 1]
                        assert ver_list.items[0].rule_versions == {fake_rule_id: [2]}
                        await ts.rollback()
                        await ps.rollback()

                        diff_1_2 = await versions_service.diff_canvas_versions(
                            alice_ctx, ts, ps, canvas_id=canvas_id, from_version=1, to_version=2
                        )
                        assert diff_1_2.plan_sha256_equal is False
                        assert [n.node_id for n in diff_1_2.added_nodes] == ["std1"]
                        assert [e.edge_id for e in diff_1_2.added_edges] == ["e2"]
                        assert [p.name for p in diff_1_2.parameter_changes] == ["target_city"]
                        assert len(diff_1_2.rule_version_changes) == 1
                        assert diff_1_2.rule_version_changes[0].rule_set_id == fake_rule_id
                        assert diff_1_2.rule_version_changes[0].to_versions == [2]
                        await ts.rollback()
                        await ps.rollback()

                        # 4. 权限边界：非成员 404，viewer 403，排障会话 403，乐观锁冲突 409
                        with pytest.raises(AppError) as err_outsider:
                            await versions_service.list_canvas_versions(outsider_ctx, ts, ps, canvas_id=canvas_id)
                        assert err_outsider.value.code is ErrorCode.NOT_FOUND
                        await ts.rollback()
                        await ps.rollback()

                        with pytest.raises(AppError) as err_viewer:
                            await versions_service.rollback_canvas_version(
                                bob_ctx,
                                ts,
                                ps,
                                canvas_id=canvas_id,
                                payload=p2.CanvasRollbackRequest(expected_version=2, target_version=1),
                                clock=utc_now,
                            )
                        assert err_viewer.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()
                        await ps.rollback()

                        with pytest.raises(AppError) as err_support:
                            await versions_service.rollback_canvas_version(
                                _as_support_ctx(alice_ctx),
                                ts,
                                ps,
                                canvas_id=canvas_id,
                                payload=p2.CanvasRollbackRequest(expected_version=2, target_version=1),
                                clock=utc_now,
                            )
                        assert err_support.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()
                        await ps.rollback()

                        with pytest.raises(AppError) as err_conflict:
                            await versions_service.rollback_canvas_version(
                                alice_ctx,
                                ts,
                                ps,
                                canvas_id=canvas_id,
                                payload=p2.CanvasRollbackRequest(expected_version=1, target_version=1),
                                clock=utc_now,
                            )
                        assert err_conflict.value.code is ErrorCode.OBJECT_VERSION_CONFLICT
                        await ts.rollback()
                        await ps.rollback()

                        # 5. 执行回滚 v2 -> 恢复 v1，生成新递增版本 v3，不抹除历史，强制清空 Python 签章
                        rb = await versions_service.rollback_canvas_version(
                            alice_ctx,
                            ts,
                            ps,
                            canvas_id=canvas_id,
                            payload=p2.CanvasRollbackRequest(expected_version=2, target_version=1, note="回退口径试验"),
                            clock=utc_now,
                        )
                        assert rb.from_version == 2
                        assert rb.new_version == 3
                        assert rb.restored_from_version == 1
                        assert rb.cleared_python_confirmations is True

                        # 历史版本 [3, 2, 1] 全部保留，v3 与 v1 的 plan_sha256 一致
                        after_list = await versions_service.list_canvas_versions(alice_ctx, ts, ps, canvas_id=canvas_id)
                        assert [v.version for v in after_list.items] == [3, 2, 1]
                        assert after_list.items[0].restored_from_version == 1
                        await ts.rollback()
                        await ps.rollback()

                        diff_1_3 = await versions_service.diff_canvas_versions(
                            alice_ctx, ts, ps, canvas_id=canvas_id, from_version=1, to_version=3
                        )
                        assert diff_1_3.plan_sha256_equal is True
                        await ts.rollback()
                        await ps.rollback()

                asyncio.run(_exercise_versions())

                # 6. 验证回滚后旧 Python 签章已被彻底清空：直接运行 v3 必须返回 403 拒绝（防止绕过签章）
                run_v3 = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=alice_headers,
                    json={"version": 3},
                )
                assert run_v3.status_code == 403, run_v3.text
                assert run_v3.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # 7. 验证审计记录与 CanvasDataset 同步
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        cv_row = conn.execute(
                            sa.select(AnalysisCanvas.version, AnalysisCanvas.confirmations).where(
                                AnalysisCanvas.id == canvas_id
                            )
                        ).one()
                        assert cv_row[0] == 3
                        assert cv_row[1] == {}

                        dep_ids = set(
                            conn.execute(
                                sa.select(CanvasDataset.dataset_id).where(CanvasDataset.canvas_id == canvas_id)
                            ).scalars()
                        )
                        assert dep_ids == {ds_id}

                        rb_audit = conn.execute(
                            sa.select(TenantAuditEvent.detail).where(
                                TenantAuditEvent.action == TenantAuditAction.ANALYSIS_CANVAS_ROLLBACK.value,
                                TenantAuditEvent.target_id == str(canvas_id),
                            )
                        ).scalar_one()
                        assert rb_audit["from_version"] == 2
                        assert rb_audit["to_version"] == 3
                        assert rb_audit["restored_from_version"] == 1
                finally:
                    eng.dispose()

                # 8. 撤销 Alice 对目标数据集的策略后，再次尝试回滚必须被 403 阻断
                revoke_resp = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=alice_headers,
                    json={"version": ds_ver, "policies": []},
                )
                assert revoke_resp.status_code == 200, revoke_resp.text

                async def _verify_revoked_and_archived_rollback() -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        with pytest.raises(AppError) as err_revoked:
                            await versions_service.rollback_canvas_version(
                                alice_ctx,
                                ts,
                                ps,
                                canvas_id=canvas_id,
                                payload=p2.CanvasRollbackRequest(expected_version=3, target_version=1),
                                clock=utc_now,
                            )
                        assert err_revoked.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()
                        await ps.rollback()

                asyncio.run(_verify_revoked_and_archived_rollback())

                # 9. 归档项目后回滚被 403 阻断
                arch_resp = client.patch(
                    f"{ANALYSIS}/projects/{project_id}",
                    headers=alice_headers,
                    json={"version": 1, "status": AnalysisProjectStatus.ARCHIVED.value},
                )
                assert arch_resp.status_code == 200, arch_resp.text

                async def _verify_archived_rollback() -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        with pytest.raises(AppError) as err_arch:
                            await versions_service.rollback_canvas_version(
                                alice_ctx,
                                ts,
                                ps,
                                canvas_id=canvas_id,
                                payload=p2.CanvasRollbackRequest(expected_version=3, target_version=1),
                                clock=utc_now,
                            )
                        assert err_arch.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()
                        await ps.rollback()

                asyncio.run(_verify_archived_rollback())
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_rule_sets_v1_to_v2_diff_permissions_and_private_project_impact_isolation(
    platform_admin_url: str,
) -> None:
    """Q28：规则集 v1->v2 不可变发布、乐观锁、精确差异与口径解释、项目与全局权限边界及影响面不泄露私有项目资产。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        alice = sample.accounts["赵磊"]
        alice_emp = alice.employee_ids_by_tenant["A"]
        bob = sample.accounts["李华"]
        bob_emp = bob.employee_ids_by_tenant["A"]
        ds_only = sample.accounts["陈静"]
        ds_only_emp = ds_only.employee_ids_by_tenant["A"]

        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=alice_emp,
            department_id=tenant_a.departments["sales_1"],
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
            employee_id=bob_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
            ],
        )
        # 仅具备 DATASET_MANAGE、不具备 CANVAS_MANAGE：可改自己建的全局规则集，但不可改他人全局规则集
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=ds_only_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
            ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                alice_headers = _auth(_login_tenant(client, username=alice.username, tenant_id=tenant_a.tenant_id))

                # 共享项目 P1（Alice owner + Bob viewer）与私有项目 P2（仅 Alice）
                p1_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=alice_headers,
                    json={
                        "name": "共享规则项目P1",
                        "members": [{"grantee_type": "employee", "grantee_id": str(bob_emp), "role": "viewer"}],
                    },
                )
                assert p1_resp.status_code == 200, p1_resp.text
                p1_id = UUID(p1_resp.json()["id"])

                p2_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=alice_headers,
                    json={"name": "机密规则项目P2", "members": []},
                )
                assert p2_resp.status_code == 200, p2_resp.text
                p2_id = UUID(p2_resp.json()["id"])

                # 为 P1 与 P2 分别建一个持久文件集用于挂画布
                csv_text = "collect_id,city,price\nR1,华东一区,10\n"
                ds_p1_id, _ = _create_file_dataset_http(
                    client,
                    alice_headers,
                    name="P1源表",
                    csv_text=csv_text,
                    project_id=str(p1_id),
                    policies=[
                        {
                            "project_id": str(p1_id),
                            "grantee_type": "employee",
                            "grantee_id": str(alice_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit"],
                        },
                        {
                            "project_id": str(p1_id),
                            "grantee_type": "employee",
                            "grantee_id": str(bob_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run"],
                        },
                    ],
                )
                ds_p2_id, _ = _create_file_dataset_http(
                    client,
                    alice_headers,
                    name="P2机密源表",
                    csv_text=csv_text,
                    project_id=str(p2_id),
                )

                async def _exercise_rules() -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        bob_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=bob.account_id)
                        ds_only_ctx = await _ctx_for(
                            ps, ts, tenant_id=tenant_a.tenant_id, account_id=ds_only.account_id
                        )

                        # 1. 创建全局规则集 v1
                        created = await rules_service.create_rule_set(
                            alice_ctx,
                            ts,
                            ps,
                            payload=p2.RuleSetCreate(
                                name="区域标准口径字典",
                                description="统一华东/华南/华北区域口径",
                                rule_kind=AnalysisRuleKind.VALUE_MAPPING,
                                rules=[
                                    p2.StandardizationRuleEntry(
                                        rule_id="r_east", source="华东一区", target="华东", note="初版归入华东"
                                    ),
                                    p2.StandardizationRuleEntry(rule_id="r_south", source="华南旧区", target="华南"),
                                ],
                                change_note="初始区域标准 v1",
                            ),
                            clock=utc_now,
                        )
                        assert created.version == 1
                        assert created.latest_version == 1
                        rule_set_id = created.id

                        # 2. 权限边界：非所有者且无 CANVAS_MANAGE 禁止修改全局规则集；乐观锁冲突返 409
                        with pytest.raises(AppError) as err_non_owner:
                            await rules_service.publish_rule_version(
                                ds_only_ctx,
                                ts,
                                ps,
                                rule_set_id=rule_set_id,
                                payload=p2.RuleVersionPublish(
                                    expected_version=1,
                                    rules=[p2.StandardizationRuleEntry(source="A", target="B")],
                                ),
                                clock=utc_now,
                            )
                        assert err_non_owner.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()
                        await ps.rollback()

                        with pytest.raises(AppError) as err_ver_conflict:
                            await rules_service.publish_rule_version(
                                alice_ctx,
                                ts,
                                ps,
                                rule_set_id=rule_set_id,
                                payload=p2.RuleVersionPublish(
                                    expected_version=99,
                                    rules=[p2.StandardizationRuleEntry(source="A", target="B")],
                                ),
                                clock=utc_now,
                            )
                        assert err_ver_conflict.value.code is ErrorCode.OBJECT_VERSION_CONFLICT
                        await ts.rollback()
                        await ps.rollback()

                        # 3. 发布 v2（修改华东一区 -> 华东核心区，删除华南旧区，新增华北新区 -> 华北）
                        v2 = await rules_service.publish_rule_version(
                            alice_ctx,
                            ts,
                            ps,
                            rule_set_id=rule_set_id,
                            payload=p2.RuleVersionPublish(
                                expected_version=1,
                                rules=[
                                    p2.StandardizationRuleEntry(
                                        rule_id="r_east",
                                        source="华东一区",
                                        target="华东核心区",
                                        note="拆出核心区单列",
                                    ),
                                    p2.StandardizationRuleEntry(rule_id="r_north", source="华北新区", target="华北"),
                                ],
                                change_note="2026Q4 区域口径拆分",
                            ),
                            clock=utc_now,
                        )
                        assert v2.version == 2
                        assert v2.latest_version == 2
                        assert v2.rules_sha256 != created.rules_sha256

                        # 4. 精确 diff v1 -> v2 与业务口径解释
                        diff = await rules_service.diff_rule_versions(
                            alice_ctx, ts, ps, rule_set_id=rule_set_id, from_version=1, to_version=2
                        )
                        assert diff.rules_sha256_equal is False
                        assert len(diff.added) == 1
                        assert len(diff.removed) == 1
                        assert len(diff.modified) == 1
                        assert "华东核心区" in diff.modified[0].explanation
                        assert "华东" in diff.modified[0].explanation
                        assert "新增 1、修改 1、删除 1" in diff.impact_summary
                        await ts.rollback()
                        await ps.rollback()

                        # 5. 项目规则集边界：Bob 在 P1 是 viewer -> 创建/发布 403；在 P2 非成员 -> 404
                        with pytest.raises(AppError) as err_viewer_create:
                            await rules_service.create_rule_set(
                                bob_ctx,
                                ts,
                                ps,
                                payload=p2.RuleSetCreate(
                                    name="viewer试图新建",
                                    project_id=p1_id,
                                    rule_kind=AnalysisRuleKind.NORMALIZE,
                                    rules=[p2.StandardizationRuleEntry(operation="trim")],
                                ),
                                clock=utc_now,
                            )
                        assert err_viewer_create.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()
                        await ps.rollback()

                        priv_rs = await rules_service.create_rule_set(
                            alice_ctx,
                            ts,
                            ps,
                            payload=p2.RuleSetCreate(
                                name="P2私有规则",
                                project_id=p2_id,
                                rule_kind=AnalysisRuleKind.REGEX_REPLACE,
                                rules=[p2.StandardizationRuleEntry(pattern=r"^OLD_", replacement="NEW_")],
                            ),
                            clock=utc_now,
                        )
                        with pytest.raises(AppError) as err_priv_404:
                            await rules_service.get_rule_set(bob_ctx, ts, ps, rule_set_id=priv_rs.id)
                        assert err_priv_404.value.code is ErrorCode.NOT_FOUND
                        await ts.rollback()
                        await ps.rollback()

                        # 6. 在 P1 与 P2 中分别构造引用该全局规则集 v1 的四类资产（子流程/画布/派生/报告）
                        now = utc_now()
                        p1_sf_id, p2_sf_id = uuid4(), uuid4()
                        p1_cv_id, p2_cv_id = uuid4(), uuid4()
                        p1_der_id, p2_der_id = uuid4(), uuid4()
                        p1_rpt_id, p2_rpt_id = uuid4(), uuid4()

                        for sf_id, pid, nm in ((p1_sf_id, p1_id, "P1清洗子流程"), (p2_sf_id, p2_id, "P2机密子流程")):
                            ts.add(
                                AnalysisSubflow(
                                    id=sf_id,
                                    project_id=pid,
                                    name=nm,
                                    version=1,
                                    input_ports=[
                                        {
                                            "name": "in",
                                            "label": "输入",
                                            "node_id": "std1",
                                            "port": "main",
                                            "required": True,
                                        }
                                    ],
                                    output_ports=[
                                        {
                                            "name": "out",
                                            "label": "输出",
                                            "node_id": "std1",
                                            "port": "output",
                                            "required": True,
                                        }
                                    ],
                                    parameters=[],
                                    definition={
                                        "schema_version": 2,
                                        "nodes": [
                                            {
                                                "id": "std1",
                                                "type": "standardize",
                                                "config_version": 1,
                                                "config": {"rule_set_id": str(rule_set_id), "rule_version": 1},
                                            }
                                        ],
                                        "edges": [],
                                        "positions": {},
                                    },
                                    rule_versions={str(rule_set_id): [1]},
                                    owner_employee_id=alice_emp,
                                    created_at=now,
                                    updated_at=now,
                                )
                            )

                        for cv_id, pid, src_id, nm in (
                            (p1_cv_id, p1_id, ds_p1_id, "P1规则画布"),
                            (p2_cv_id, p2_id, ds_p2_id, "P2机密画布"),
                        ):
                            ts.add(
                                AnalysisCanvas(
                                    id=cv_id,
                                    name=nm,
                                    created_by=alice_emp,
                                    project_id=pid,
                                    definition={
                                        "schema_version": 2,
                                        "nodes": [
                                            {
                                                "id": "s",
                                                "type": "dataset",
                                                "config_version": 1,
                                                "config": {"dataset_id": str(src_id)},
                                            },
                                            {
                                                "id": "std",
                                                "type": "standardize",
                                                "config_version": 1,
                                                "config": {"rule_set_id": str(rule_set_id), "rule_version": 1},
                                            },
                                        ],
                                        "edges": [],
                                        "positions": {},
                                    },
                                    is_recipe=False,
                                    parameters=[],
                                    confirmations={},
                                    python_provenance={},
                                    version=1,
                                )
                            )
                            await ts.flush()
                            ts.add(CanvasDataset(canvas_id=cv_id, dataset_id=src_id))

                        # 为两个派生快照挂载已绑定的占位 StoredFile（满足外键约束）
                        sf_file = StoredFile(
                            id=uuid4(),
                            category=FileCategory.BUSINESS_ATTACHMENT.value,
                            status=FileStatus.BOUND.value,
                            owner_account_id=alice.account_id,
                            owner_employee_id=alice_emp,
                            bound_object_type="analysis_derived_dataset",
                            bound_object_id=str(p1_der_id),
                            original_name="dummy.parquet",
                            extension="parquet",
                            mime_type="application/vnd.apache.parquet",
                            size_bytes=16,
                            sha256="a" * 64,
                            storage_key=f"tenants/{tenant_a.tenant_id}/business_attachment/2026/12/{uuid4()}",
                            created_at=now,
                            bound_at=now,
                        )
                        ts.add(sf_file)
                        await ts.flush()

                        for der_id, pid, cv_id, nm, grant_bob in (
                            (p1_der_id, p1_id, p1_cv_id, "P1派生结果", True),
                            (p2_der_id, p2_id, p2_cv_id, "P2机密派生", False),
                        ):
                            ts.add(
                                AnalysisDataset(
                                    id=der_id,
                                    name=nm,
                                    owner_employee_id=alice_emp,
                                    source_id=None,
                                    project_id=pid,
                                    scope_migration_status="migrated_equivalent",
                                    definition={
                                        "schema_version": 1,
                                        "kind": "derived",
                                        "derived": {
                                            "columns": {"city": "dimension"},
                                            "field_metadata": {},
                                            "snapshot_version": 1,
                                            "source_canvas_id": str(cv_id),
                                            "source_canvas_version": 1,
                                            "source_node_id": "std",
                                            "source_port": "output",
                                            "total_rows": 1,
                                            "refresh_mode": "manual",
                                            "upstream_dataset_ids": [],
                                            "rule_versions": {str(rule_set_id): [1]},
                                            "plan_sha256": "b" * 64,
                                        },
                                    },
                                    version=1,
                                )
                            )
                            await ts.flush()
                            ts.add(
                                AnalysisDerivedSnapshot(
                                    id=uuid4(),
                                    dataset_id=der_id,
                                    snapshot_version=1,
                                    source_canvas_id=cv_id,
                                    source_canvas_version=1,
                                    source_node_id="std",
                                    source_port="output",
                                    stored_file_id=sf_file.id,
                                    source_sha256="a" * 64,
                                    row_count=1,
                                    column_schema={"city": "dimension"},
                                    lineage_json={"rule_versions": {str(rule_set_id): [1]}, "dataset_ids": []},
                                    refresh_mode="manual",
                                    created_by_employee_id=alice_emp,
                                    created_at=now,
                                )
                            )
                            for emp_id in [alice_emp, bob_emp] if grant_bob else [alice_emp]:
                                ts.add(
                                    AnalysisDatasetPolicy(
                                        id=uuid4(),
                                        dataset_id=der_id,
                                        project_id=pid,
                                        grantee_type=ObjectGrantGranteeType.EMPLOYEE.value,
                                        grantee_id=emp_id,
                                        include_descendants=False,
                                        effect=DatasetPolicyEffect.ALLOW.value,
                                        row_scope_mode=DatasetRowScopeMode.ALL_ROWS.value,
                                        row_scope_config={},
                                        field_policies={},
                                        allowed_operations=["read", "run"],
                                        model_access_level=DatasetModelAccessLevel.NONE.value,
                                        granted_by_employee_id=alice_emp,
                                        granted_at=now,
                                    )
                                )

                        for rpt_id, pid, cv_id, title in (
                            (p1_rpt_id, p1_id, p1_cv_id, "P1月度报告"),
                            (p2_rpt_id, p2_id, p2_cv_id, "P2机密报告"),
                        ):
                            ts.add(
                                AnalysisReport(
                                    id=rpt_id,
                                    project_id=pid,
                                    title=title,
                                    mode=AnalysisReportMode.DYNAMIC.value,
                                    blocks_json=[],
                                    canvas_ids=[str(cv_id)],
                                    latest_published_version=0,
                                    version=1,
                                    owner_employee_id=alice_emp,
                                    created_at=now,
                                    updated_at=now,
                                )
                            )
                        await ts.commit()

                        # 7. Alice 查看影响面 -> 看到 P1 与 P2 全部 8 个资产且均标记 outdated=True
                        alice_impact = await rules_service.explain_rule_impact(
                            alice_ctx, ts, ps, rule_set_id=rule_set_id
                        )
                        assert alice_impact.latest_version == 2
                        assert alice_impact.total_visible_affected == 8
                        assert {c.asset_id for c in alice_impact.canvases} == {p1_cv_id, p2_cv_id}
                        assert all(c.outdated for c in alice_impact.canvases)
                        assert {s.asset_id for s in alice_impact.subflows} == {p1_sf_id, p2_sf_id}
                        assert {d.asset_id for d in alice_impact.derived_datasets} == {p1_der_id, p2_der_id}
                        assert {r.asset_id for r in alice_impact.reports} == {p1_rpt_id, p2_rpt_id}
                        await ts.rollback()
                        await ps.rollback()

                        # 8. Bob 查看影响面 -> 仅见 P1 4 个资产，绝不泄露 P2 任何私有资产！
                        bob_impact = await rules_service.explain_rule_impact(bob_ctx, ts, ps, rule_set_id=rule_set_id)
                        assert bob_impact.total_visible_affected == 4
                        assert [c.asset_id for c in bob_impact.canvases] == [p1_cv_id]
                        assert [s.asset_id for s in bob_impact.subflows] == [p1_sf_id]
                        assert [d.asset_id for d in bob_impact.derived_datasets] == [p1_der_id]
                        assert [r.asset_id for r in bob_impact.reports] == [p1_rpt_id]
                        await ts.rollback()
                        await ps.rollback()

                        # 9. 删除规则集并校验审计与级联清理
                        deleted = await rules_service.delete_rule_set(
                            alice_ctx, ts, ps, rule_set_id=rule_set_id, expected_version=2, clock=utc_now
                        )
                        assert deleted.id == rule_set_id
                        remaining_vers = (
                            await ts.scalars(
                                sa.select(AnalysisRuleVersion).where(AnalysisRuleVersion.rule_set_id == rule_set_id)
                            )
                        ).all()
                        assert remaining_vers == []
                        await ts.rollback()
                        await ps.rollback()

                asyncio.run(_exercise_rules())

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        ops = [
                            row[0]["operation"]
                            for row in conn.execute(
                                sa.select(TenantAuditEvent.detail).where(
                                    TenantAuditEvent.action == TenantAuditAction.ANALYSIS_RULE_SET_WRITE.value
                                )
                            ).all()
                        ]
                        assert "create" in ops
                        assert "publish" in ops
                        assert "delete" in ops
                finally:
                    eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_subflows_forbid_temp_excel_cycles_bad_ports_and_enforce_project_roles(
    platform_admin_url: str,
) -> None:
    """Q23：子流程严禁临时 Excel、禁止自引用与嵌套成环、端口校验、乐观锁更新与项目角色/归档边界。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        alice = sample.accounts["赵磊"]
        alice_emp = alice.employee_ids_by_tenant["A"]
        bob = sample.accounts["李华"]
        bob_emp = bob.employee_ids_by_tenant["A"]
        outsider = sample.accounts["陈静"]
        outsider_emp = outsider.employee_ids_by_tenant["A"]

        for emp_id in (alice_emp, bob_emp, outsider_emp):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
                department_id=tenant_a.departments["sales_1"],
                permission_codes=[ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_MANAGE],
            )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                alice_headers = _auth(_login_tenant(client, username=alice.username, tenant_id=tenant_a.tenant_id))
                p1_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=alice_headers,
                    json={
                        "name": "子流程协作项目",
                        "members": [{"grantee_type": "employee", "grantee_id": str(bob_emp), "role": "viewer"}],
                    },
                )
                assert p1_resp.status_code == 200, p1_resp.text
                project_id = UUID(p1_resp.json()["id"])

                rule_id = str(uuid4())

                async def _exercise_subflows() -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        bob_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=bob.account_id)
                        outsider_ctx = await _ctx_for(
                            ps, ts, tenant_id=tenant_a.tenant_id, account_id=outsider.account_id
                        )

                        # 1. 禁止临时 ExcelNode 进入子流程
                        with pytest.raises(AppError) as err_excel:
                            await subflows_service.create_subflow(
                                alice_ctx,
                                ts,
                                ps,
                                payload=p2.SubflowCreate(
                                    name="非法临时表子流程",
                                    project_id=project_id,
                                    input_ports=[p2.SubflowPortSpec(name="in_main", label="输入", node_id="ex1")],
                                    output_ports=[
                                        p2.SubflowPortSpec(name="out_main", label="输出", node_id="ex1", port="output")
                                    ],
                                    definition=p2.SubflowDefinition(
                                        nodes=[
                                            p2.SubflowNodeDef(
                                                id="ex1",
                                                type="excel",
                                                config_version=1,
                                                config={"columns": {"city": "dimension"}},
                                            )
                                        ],
                                    ),
                                ),
                                clock=utc_now,
                            )
                        assert err_excel.value.code is ErrorCode.VALIDATION_FAILED
                        assert err_excel.value.detail is not None
                        assert err_excel.value.detail["reason"] == "temp_excel_not_allowed_in_subflow"
                        await ts.rollback()
                        await ps.rollback()

                        # 2. 禁止内部连线成环
                        with pytest.raises(AppError) as err_internal_cycle:
                            await subflows_service.create_subflow(
                                alice_ctx,
                                ts,
                                ps,
                                payload=p2.SubflowCreate(
                                    name="内部成环子流程",
                                    input_ports=[p2.SubflowPortSpec(name="in_main", label="输入", node_id="n1")],
                                    output_ports=[
                                        p2.SubflowPortSpec(name="out_main", label="输出", node_id="n2", port="output")
                                    ],
                                    definition=p2.SubflowDefinition(
                                        nodes=[
                                            p2.SubflowNodeDef(id="n1", type="filter", config={"column": "city"}),
                                            p2.SubflowNodeDef(id="n2", type="sort", config={"column": "city"}),
                                        ],
                                        edges=[
                                            Edge(
                                                id="e1",
                                                source="n1",
                                                source_port="output",
                                                target="n2",
                                                target_port="main",
                                                ordinal=0,
                                            ),
                                            Edge(
                                                id="e2",
                                                source="n2",
                                                source_port="output",
                                                target="n1",
                                                target_port="main",
                                                ordinal=0,
                                            ),
                                        ],
                                    ),
                                ),
                                clock=utc_now,
                            )
                        assert err_internal_cycle.value.code is ErrorCode.VALIDATION_FAILED
                        assert err_internal_cycle.value.detail is not None
                        assert err_internal_cycle.value.detail["reason"] == "subflow_internal_cycle"
                        await ts.rollback()
                        await ps.rollback()

                        # 3. 禁止端口指向不存在的内部节点
                        with pytest.raises(AppError) as err_bad_port:
                            await subflows_service.create_subflow(
                                alice_ctx,
                                ts,
                                ps,
                                payload=p2.SubflowCreate(
                                    name="非法端口子流程",
                                    input_ports=[p2.SubflowPortSpec(name="in_main", label="输入", node_id="missing")],
                                    output_ports=[
                                        p2.SubflowPortSpec(name="out_main", label="输出", node_id="n1", port="output")
                                    ],
                                    definition=p2.SubflowDefinition(
                                        nodes=[p2.SubflowNodeDef(id="n1", type="sort", config={"column": "city"})],
                                    ),
                                ),
                                clock=utc_now,
                            )
                        assert err_bad_port.value.code is ErrorCode.VALIDATION_FAILED
                        await ts.rollback()
                        await ps.rollback()

                        # 4. 创建合法子流程 A（含标准化规则与参数）和嵌入 A 的子流程 B
                        sf_a = await subflows_service.create_subflow(
                            alice_ctx,
                            ts,
                            ps,
                            payload=p2.SubflowCreate(
                                name="价格去重标准化子流程A",
                                project_id=project_id,
                                input_ports=[p2.SubflowPortSpec(name="raw_in", label="原始表", node_id="std1")],
                                output_ports=[
                                    p2.SubflowPortSpec(name="clean_out", label="标准表", node_id="flt1", port="output")
                                ],
                                parameters=[Parameter(name="min_price", kind="number")],
                                definition=p2.SubflowDefinition(
                                    nodes=[
                                        p2.SubflowNodeDef(
                                            id="std1",
                                            type="standardize",
                                            config={"rule_set_id": rule_id, "rule_version": 1},
                                        ),
                                        p2.SubflowNodeDef(
                                            id="flt1",
                                            type="filter",
                                            config={"column": "price", "op": "ge", "parameter": "min_price"},
                                        ),
                                    ],
                                    edges=[
                                        Edge(
                                            id="e1",
                                            source="std1",
                                            source_port="output",
                                            target="flt1",
                                            target_port="main",
                                            ordinal=0,
                                        )
                                    ],
                                ),
                            ),
                            clock=utc_now,
                        )
                        assert sf_a.version == 1

                        sf_b = await subflows_service.create_subflow(
                            alice_ctx,
                            ts,
                            ps,
                            payload=p2.SubflowCreate(
                                name="组合包装子流程B",
                                project_id=project_id,
                                input_ports=[p2.SubflowPortSpec(name="in_b", label="输入", node_id="call_a")],
                                output_ports=[
                                    p2.SubflowPortSpec(name="out_b", label="输出", node_id="call_a", port="clean_out")
                                ],
                                definition=p2.SubflowDefinition(
                                    nodes=[
                                        p2.SubflowNodeDef(
                                            id="call_a",
                                            type="subflow",
                                            config={"subflow_id": str(sf_a.id)},
                                        )
                                    ]
                                ),
                            ),
                            clock=utc_now,
                        )
                        # 验证嵌套子流程自动继承上游规则版本依赖
                        item_b = await subflows_service.get_subflow(alice_ctx, ts, ps, subflow_id=sf_b.id)
                        assert item_b.rule_versions == {rule_id: [1]}
                        await ts.rollback()
                        await ps.rollback()

                        # 5. 防自引用（A -> A）与防嵌套成环（A -> B -> A）
                        with pytest.raises(AppError) as err_self_ref:
                            await subflows_service.update_subflow(
                                alice_ctx,
                                ts,
                                ps,
                                subflow_id=sf_a.id,
                                payload=p2.SubflowUpdate(
                                    expected_version=1,
                                    input_ports=[p2.SubflowPortSpec(name="raw_in", label="输入", node_id="self_call")],
                                    output_ports=[
                                        p2.SubflowPortSpec(
                                            name="clean_out", label="输出", node_id="self_call", port="output"
                                        )
                                    ],
                                    definition=p2.SubflowDefinition(
                                        nodes=[
                                            p2.SubflowNodeDef(
                                                id="self_call",
                                                type="subflow",
                                                config={"subflow_id": str(sf_a.id)},
                                            )
                                        ]
                                    ),
                                ),
                                clock=utc_now,
                            )
                        assert err_self_ref.value.code is ErrorCode.VALIDATION_FAILED
                        assert err_self_ref.value.detail is not None
                        assert err_self_ref.value.detail["reason"] == "subflow_cycle_detected"
                        await ts.rollback()
                        await ps.rollback()

                        with pytest.raises(AppError) as err_nested_cycle:
                            await subflows_service.update_subflow(
                                alice_ctx,
                                ts,
                                ps,
                                subflow_id=sf_a.id,
                                payload=p2.SubflowUpdate(
                                    expected_version=1,
                                    input_ports=[p2.SubflowPortSpec(name="raw_in", label="输入", node_id="call_b")],
                                    output_ports=[
                                        p2.SubflowPortSpec(
                                            name="clean_out", label="输出", node_id="call_b", port="out_b"
                                        )
                                    ],
                                    definition=p2.SubflowDefinition(
                                        nodes=[
                                            p2.SubflowNodeDef(
                                                id="call_b",
                                                type="subflow",
                                                config={"subflow_id": str(sf_b.id)},
                                            )
                                        ]
                                    ),
                                ),
                                clock=utc_now,
                            )
                        assert err_nested_cycle.value.code is ErrorCode.VALIDATION_FAILED
                        assert err_nested_cycle.value.detail is not None
                        assert err_nested_cycle.value.detail["reason"] == "subflow_cycle_detected"
                        await ts.rollback()
                        await ps.rollback()

                        # 6. 项目角色权限：非成员 404，viewer 403，乐观锁冲突 409，正常更新递增版本
                        with pytest.raises(AppError) as err_out_404:
                            await subflows_service.get_subflow(outsider_ctx, ts, ps, subflow_id=sf_a.id)
                        assert err_out_404.value.code is ErrorCode.NOT_FOUND
                        await ts.rollback()
                        await ps.rollback()

                        with pytest.raises(AppError) as err_viewer_403:
                            await subflows_service.update_subflow(
                                bob_ctx,
                                ts,
                                ps,
                                subflow_id=sf_a.id,
                                payload=p2.SubflowUpdate(expected_version=1, name="无权改名"),
                                clock=utc_now,
                            )
                        assert err_viewer_403.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()
                        await ps.rollback()

                        with pytest.raises(AppError) as err_lock:
                            await subflows_service.update_subflow(
                                alice_ctx,
                                ts,
                                ps,
                                subflow_id=sf_a.id,
                                payload=p2.SubflowUpdate(expected_version=99, name="版本过期"),
                                clock=utc_now,
                            )
                        assert err_lock.value.code is ErrorCode.OBJECT_VERSION_CONFLICT
                        await ts.rollback()
                        await ps.rollback()

                        updated = await subflows_service.update_subflow(
                            alice_ctx,
                            ts,
                            ps,
                            subflow_id=sf_a.id,
                            payload=p2.SubflowUpdate(expected_version=1, name="价格去重标准化子流程A-v2"),
                            clock=utc_now,
                        )
                        assert updated.version == 2

                        # 删除子流程并写审计
                        await subflows_service.delete_subflow(
                            alice_ctx, ts, ps, subflow_id=sf_b.id, expected_version=1, clock=utc_now
                        )

                asyncio.run(_exercise_subflows())

                # 7. 项目归档后更新子流程返回 403
                arch_resp = client.patch(
                    f"{ANALYSIS}/projects/{project_id}",
                    headers=alice_headers,
                    json={"version": 1, "status": AnalysisProjectStatus.ARCHIVED.value},
                )
                assert arch_resp.status_code == 200, arch_resp.text

                async def _verify_archived_subflow() -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        sf_row = await ts.scalar(sa.select(AnalysisSubflow).limit(1))
                        assert sf_row is not None
                        sf_id = sf_row.id
                        sf_ver = sf_row.version
                        await ts.rollback()
                        with pytest.raises(AppError) as err_arch:
                            await subflows_service.update_subflow(
                                alice_ctx,
                                ts,
                                ps,
                                subflow_id=sf_id,
                                payload=p2.SubflowUpdate(expected_version=sf_ver, name="归档后尝试修改"),
                                clock=utc_now,
                            )
                        assert err_arch.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()
                        await ps.rollback()

                asyncio.run(_verify_archived_subflow())

                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        ops = [
                            row[0]["operation"]
                            for row in conn.execute(
                                sa.select(TenantAuditEvent.detail).where(
                                    TenantAuditEvent.action == TenantAuditAction.ANALYSIS_SUBFLOW_WRITE.value
                                )
                            ).all()
                        ]
                        assert {"create", "update", "delete"} <= set(ops)
                finally:
                    eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_derived_dataset_materialization_excel_and_person_guards_revocation_and_lineage_privacy(
    platform_admin_url: str,
) -> None:
    """Q14/Q15：派生数据集物化、禁临时 Excel (422)、禁涉人明细 (403)、快照刷新与血缘影响面隔离。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        alice = sample.accounts["赵磊"]
        alice_emp = alice.employee_ids_by_tenant["A"]
        bob = sample.accounts["李华"]
        bob_emp = bob.employee_ids_by_tenant["A"]

        for emp_id in (alice_emp, bob_emp):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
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

        csv_batch1 = "collect_id,city,price\nR1,华东,10\nR2,华东,20\nR3,华南,30\n"
        csv_batch2 = "collect_id,city,price\nR4,华北,40\nR5,华北,60\n"

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                alice_headers = _auth(_login_tenant(client, username=alice.username, tenant_id=tenant_a.tenant_id))

                # 1. 建共享项目 P1（Alice + Bob）与私有项目 P2（仅 Alice）
                p1_id = UUID(
                    client.post(
                        f"{ANALYSIS}/projects",
                        headers=alice_headers,
                        json={
                            "name": "血缘共享项目P1",
                            "members": [{"grantee_type": "employee", "grantee_id": str(bob_emp), "role": "editor"}],
                        },
                    ).json()["id"]
                )
                p2_id = UUID(
                    client.post(
                        f"{ANALYSIS}/projects",
                        headers=alice_headers,
                        json={"name": "血缘私有项目P2", "members": []},
                    ).json()["id"]
                )

                # 2. 创建持久化文件源数据集（显式授 Alice 整表运行权限，先不授 Bob）
                src_ds_id, src_ds_ver = _create_file_dataset_http(
                    client,
                    alice_headers,
                    name="市场采集底表",
                    csv_text=csv_batch1,
                    policies=[
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(alice_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit", "combine", "code", "export"],
                            "model_access_level": "none",
                        }
                    ],
                )

                # 3. 创建按城市聚合的画布（用于派生数据集物化）
                agg_canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=alice_headers,
                    json={
                        "name": "按城市汇总价格画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(src_ds_id)},
                                },
                                {
                                    "id": "agg1",
                                    "type": "aggregate",
                                    "config_version": 1,
                                    "config": {
                                        "groups": ["city"],
                                        "measures": [
                                            {"op": "sum", "column": "price", "alias": "total_price"},
                                            {"op": "count", "column": None, "alias": "row_cnt"},
                                        ],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "src",
                                    "source_port": "output",
                                    "target": "agg1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                }
                            ],
                        },
                    },
                )
                assert agg_canvas_resp.status_code == 200, agg_canvas_resp.text
                agg_canvas_id = UUID(agg_canvas_resp.json()["id"])

                # 4. 创建含临时 ExcelNode 的画布（验证 422 temp_excel_not_derivable）
                excel_canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=alice_headers,
                    json={
                        "name": "临时表格画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "ex1",
                                    "type": "excel",
                                    "config_version": 1,
                                    "config": {"columns": {"city": "dimension", "price": "measure"}},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert excel_canvas_resp.status_code == 200, excel_canvas_resp.text
                excel_canvas_id = UUID(excel_canvas_resp.json()["id"])

                # 5. 创建内置涉人 employees 数据集与未汇总画布（验证 403 禁止涉人明细物化）
                emp_ds_resp = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=alice_headers,
                    json={"name": "涉人员工视图", "definition": {"schema_version": 1, "kind": "employees"}},
                )
                assert emp_ds_resp.status_code == 200, emp_ds_resp.text
                emp_ds_id = UUID(emp_ds_resp.json()["id"])

                emp_canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=alice_headers,
                    json={
                        "name": "涉人未汇总明细画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "emp_src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(emp_ds_id)},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert emp_canvas_resp.status_code == 200, emp_canvas_resp.text
                emp_canvas_id = UUID(emp_canvas_resp.json()["id"])

                derived_holder: dict[str, UUID] = {}

                async def _step1_create_and_guards() -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        bob_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=bob.account_id)

                        # A. 严禁含临时 ExcelNode 的子图保存为派生数据集（422 temp_excel_not_derivable）
                        with pytest.raises(AppError) as err_excel:
                            await derived_service.create_derived_dataset(
                                alice_ctx,
                                ts,
                                ps,
                                payload=p2.DerivedDatasetCreate(
                                    name="非法临时Excel派生",
                                    canvas_id=excel_canvas_id,
                                    canvas_version=1,
                                    node_id="ex1",
                                    port="output",
                                ),
                                box=app.state.secret_box,
                                settings=settings,
                                clock=utc_now,
                            )
                        assert err_excel.value.code is ErrorCode.VALIDATION_FAILED
                        assert err_excel.value.status_code == 422
                        assert err_excel.value.detail is not None
                        assert err_excel.value.detail["reason"] == "temp_excel_not_derivable"
                        await ts.rollback()
                        await ps.rollback()

                        # B. 严禁未保护汇总的涉人明细保存为派生数据集（403）
                        with pytest.raises(AppError) as err_person:
                            await derived_service.create_derived_dataset(
                                alice_ctx,
                                ts,
                                ps,
                                payload=p2.DerivedDatasetCreate(
                                    name="非法涉人明细派生",
                                    canvas_id=emp_canvas_id,
                                    canvas_version=1,
                                    node_id="emp_src",
                                    port="output",
                                ),
                                box=app.state.secret_box,
                                settings=settings,
                                clock=utc_now,
                            )
                        assert err_person.value.code is ErrorCode.PERMISSION_DENIED
                        assert err_person.value.status_code == 403
                        await ts.rollback()
                        await ps.rollback()

                        # C. 正常显式创建派生数据集快照 v1
                        created = await derived_service.create_derived_dataset(
                            alice_ctx,
                            ts,
                            ps,
                            payload=p2.DerivedDatasetCreate(
                                name="城市价格汇总派生集",
                                canvas_id=agg_canvas_id,
                                canvas_version=1,
                                node_id="agg1",
                                port="output",
                            ),
                            box=app.state.secret_box,
                            settings=settings,
                            clock=utc_now,
                        )
                        assert created.version == 1
                        assert created.snapshot_version == 1
                        assert created.row_count == 2
                        assert created.columns == {"city": "dimension", "total_price": "measure", "row_cnt": "measure"}
                        derived_holder["id"] = created.id

                        # D. 创建者可读回 Parquet 快照并验证数值与血缘准确
                        ds_row = await ts.get(AnalysisDataset, created.id)
                        assert ds_row is not None
                        frame = await derived_service.load_derived_dataset_frame(
                            alice_ctx, ts, dataset=ds_row, settings=settings, max_rows=1000
                        )
                        by_city = {row["city"]: row["total_price"] for row in frame.to_dicts()}
                        assert by_city == {"华东": pytest.approx(30.0), "华南": pytest.approx(30.0)}

                        # E. 未授策略的其他用户（Bob）及排障会话均无法读取（默认绝不全租户可读）
                        with pytest.raises(AppError) as err_bob_default:
                            await derived_service.load_derived_dataset_frame(
                                bob_ctx, ts, dataset=ds_row, settings=settings, max_rows=1000
                            )
                        assert err_bob_default.value.code is ErrorCode.PERMISSION_DENIED

                        with pytest.raises(AppError) as err_sup:
                            await derived_service.load_derived_dataset_frame(
                                _as_support_ctx(alice_ctx), ts, dataset=ds_row, settings=settings, max_rows=1000
                            )
                        assert err_sup.value.code is ErrorCode.PERMISSION_DENIED
                        await ts.rollback()
                        await ps.rollback()

                asyncio.run(_step1_create_and_guards())
                derived_ds_id = derived_holder["id"]

                # 校验落盘 StoredFile、默认五级策略（模型 none）、lineage_json 完整性与审计记录
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        sf = conn.execute(
                            sa.select(StoredFile.category, StoredFile.status, StoredFile.bound_object_type).where(
                                StoredFile.bound_object_id == str(derived_ds_id)
                            )
                        ).one()
                        assert sf == (
                            FileCategory.BUSINESS_ATTACHMENT.value,
                            FileStatus.BOUND.value,
                            "analysis_derived_dataset",
                        )

                        pols = conn.execute(
                            sa.select(
                                AnalysisDatasetPolicy.grantee_id,
                                AnalysisDatasetPolicy.allowed_operations,
                                AnalysisDatasetPolicy.model_access_level,
                            ).where(AnalysisDatasetPolicy.dataset_id == derived_ds_id)
                        ).all()
                        assert len(pols) == 1
                        assert pols[0][0] == alice_emp
                        assert set(pols[0][1]) == {"read", "run", "edit", "export"}
                        assert pols[0][2] == DatasetModelAccessLevel.NONE.value

                        snap_lineage = conn.execute(
                            sa.select(AnalysisDerivedSnapshot.lineage_json).where(
                                AnalysisDerivedSnapshot.dataset_id == derived_ds_id,
                                AnalysisDerivedSnapshot.snapshot_version == 1,
                            )
                        ).scalar_one()
                        assert snap_lineage["dataset_ids"] == [str(src_ds_id)]
                        assert snap_lineage["sources"][0]["input_version"] == 1
                        assert snap_lineage["sources"][0]["row_scope_detail"]["row_scope_mode"] == "all_rows"
                        assert "price" in snap_lineage["sources"][0]["field_levels"]
                        assert len(snap_lineage["plan_sha256"]) == 64

                        usage = conn.execute(
                            sa.select(TenantStorageUsage.used_bytes, TenantStorageUsage.file_count)
                        ).one()
                        assert usage[0] > 0
                        assert usage[1] >= 2

                        audit_cnt = conn.execute(
                            sa.select(sa.func.count())
                            .select_from(TenantAuditEvent)
                            .where(
                                TenantAuditEvent.action == TenantAuditAction.ANALYSIS_DERIVED_DATASET_CREATE.value,
                                TenantAuditEvent.target_id == str(derived_ds_id),
                            )
                        ).scalar_one()
                        assert audit_cnt == 1
                finally:
                    eng.dispose()

                # 6. 上游追加第 2 批数据（新增华北 100），刷新派生数据集生成 snapshot_version=2
                append_resp = client.post(
                    f"{ANALYSIS}/datasets/{src_ds_id}/batches",
                    headers=alice_headers,
                    json={
                        "expected_version": src_ds_ver,
                        "original_filename": "market_b2.csv",
                        "batch_label": "第二批",
                        "xlsx": _b64(csv_batch2),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "city", "kind": "dimension"},
                            {"index": 3, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert append_resp.status_code == 200, append_resp.text
                src_ds_ver = int(append_resp.json()["version"])

                async def _step2_refresh_and_upstream_revocation() -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        bob_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=bob.account_id)

                        # 乐观锁冲突返 409
                        with pytest.raises(AppError) as err_stale:
                            await derived_service.refresh_derived_dataset(
                                alice_ctx,
                                ts,
                                ps,
                                dataset_id=derived_ds_id,
                                payload=p2.DerivedDatasetRefresh(expected_version=99),
                                box=app.state.secret_box,
                                settings=settings,
                                clock=utc_now,
                            )
                        assert err_stale.value.code is ErrorCode.OBJECT_VERSION_CONFLICT
                        await ts.rollback()
                        await ps.rollback()

                        refreshed = await derived_service.refresh_derived_dataset(
                            alice_ctx,
                            ts,
                            ps,
                            dataset_id=derived_ds_id,
                            payload=p2.DerivedDatasetRefresh(expected_version=1),
                            box=app.state.secret_box,
                            settings=settings,
                            clock=utc_now,
                        )
                        assert refreshed.version == 2
                        assert refreshed.snapshot_version == 2
                        assert refreshed.row_count == 3

                        ds_row = await ts.get(AnalysisDataset, derived_ds_id)
                        assert ds_row is not None
                        frame_v2 = await derived_service.load_derived_dataset_frame(
                            alice_ctx, ts, dataset=ds_row, settings=settings, max_rows=1000
                        )
                        by_city_v2 = {row["city"]: row["total_price"] for row in frame_v2.to_dicts()}
                        assert by_city_v2 == {
                            "华东": pytest.approx(30.0),
                            "华南": pytest.approx(30.0),
                            "华北": pytest.approx(100.0),
                        }

                        # 显式授 Bob 访问派生数据集本身（但 Bob 对上游 src_ds 无权）-> 读取必须被上游血缘重验 403 拒绝！
                        ts.add(
                            AnalysisDatasetPolicy(
                                id=uuid4(),
                                dataset_id=derived_ds_id,
                                project_id=None,
                                grantee_type=ObjectGrantGranteeType.EMPLOYEE.value,
                                grantee_id=bob_emp,
                                include_descendants=False,
                                effect=DatasetPolicyEffect.ALLOW.value,
                                row_scope_mode=DatasetRowScopeMode.ALL_ROWS.value,
                                row_scope_config={},
                                field_policies={},
                                allowed_operations=["read", "run"],
                                model_access_level=DatasetModelAccessLevel.NONE.value,
                                granted_by_employee_id=alice_emp,
                                granted_at=utc_now(),
                            )
                        )
                        await ts.commit()

                        ds_row = await ts.get(AnalysisDataset, derived_ds_id)
                        assert ds_row is not None
                        with pytest.raises(AppError) as err_up_denied:
                            await derived_service.load_derived_dataset_frame(
                                bob_ctx, ts, dataset=ds_row, settings=settings, max_rows=1000
                            )
                        assert err_up_denied.value.code is ErrorCode.PERMISSION_DENIED

                        # 授 Bob 上游 src_ds 仅华东区域（比派生快照 all_rows 更窄）-> 仍必须 403 拒绝！
                        bob_up_pol = AnalysisDatasetPolicy(
                            id=uuid4(),
                            dataset_id=src_ds_id,
                            project_id=None,
                            grantee_type=ObjectGrantGranteeType.EMPLOYEE.value,
                            grantee_id=bob_emp,
                            include_descendants=False,
                            effect=DatasetPolicyEffect.ALLOW.value,
                            row_scope_mode=DatasetRowScopeMode.BUSINESS_KEY.value,
                            row_scope_config={"column": "city", "values": ["华东"]},
                            field_policies={},
                            allowed_operations=["read", "run"],
                            model_access_level=DatasetModelAccessLevel.NONE.value,
                            granted_by_employee_id=alice_emp,
                            granted_at=utc_now(),
                        )
                        ts.add(bob_up_pol)
                        await ts.commit()

                        ds_row = await ts.get(AnalysisDataset, derived_ds_id)
                        assert ds_row is not None
                        with pytest.raises(AppError) as err_up_narrow:
                            await derived_service.load_derived_dataset_frame(
                                bob_ctx, ts, dataset=ds_row, settings=settings, max_rows=1000
                            )
                        assert err_up_narrow.value.code is ErrorCode.PERMISSION_DENIED
                        assert err_up_narrow.value.detail is not None
                        assert err_up_narrow.value.detail["reason"] == "upstream_row_scope_narrowed"

                        # 放宽行范围为 all_rows 但隐藏上游 price 字段 -> 仍必须 403 拒绝！
                        live_pol = await ts.get(AnalysisDatasetPolicy, bob_up_pol.id)
                        assert live_pol is not None
                        live_pol.row_scope_mode = DatasetRowScopeMode.ALL_ROWS.value
                        live_pol.row_scope_config = {}
                        live_pol.field_policies = {"price": "hide"}
                        await ts.commit()

                        ds_row = await ts.get(AnalysisDataset, derived_ds_id)
                        assert ds_row is not None
                        with pytest.raises(AppError) as err_up_field:
                            await derived_service.load_derived_dataset_frame(
                                bob_ctx, ts, dataset=ds_row, settings=settings, max_rows=1000
                            )
                        assert err_up_field.value.code is ErrorCode.PERMISSION_DENIED
                        assert err_up_field.value.detail is not None
                        assert err_up_field.value.detail["reason"] == "upstream_field_policy_narrowed"

                        # 授予 Bob 覆盖原快照的上游完整权限 -> 读取成功！
                        live_pol = await ts.get(AnalysisDatasetPolicy, bob_up_pol.id)
                        assert live_pol is not None
                        live_pol.field_policies = {}
                        await ts.commit()

                        ds_row = await ts.get(AnalysisDataset, derived_ds_id)
                        assert ds_row is not None
                        bob_frame = await derived_service.load_derived_dataset_frame(
                            bob_ctx, ts, dataset=ds_row, settings=settings, max_rows=1000
                        )
                        assert bob_frame.height == 3
                        await ts.rollback()
                        await ps.rollback()

                asyncio.run(_step2_refresh_and_upstream_revocation())

                # 7. 验证血缘与下游影响面严格不泄露私有项目 P2 资产
                p1_cv_id = UUID(
                    client.post(
                        f"{ANALYSIS}/canvases",
                        headers=alice_headers,
                        json={
                            "name": "P1共享下游画布",
                            "project_id": str(p1_id),
                            "definition": {
                                "schema_version": 2,
                                "nodes": [
                                    {
                                        "id": "s1",
                                        "type": "dataset",
                                        "config_version": 1,
                                        "config": {"dataset_id": str(src_ds_id)},
                                    }
                                ],
                                "edges": [],
                            },
                        },
                    ).json()["id"]
                )
                p2_cv_id = UUID(
                    client.post(
                        f"{ANALYSIS}/canvases",
                        headers=alice_headers,
                        json={
                            "name": "P2机密下游画布",
                            "project_id": str(p2_id),
                            "definition": {
                                "schema_version": 2,
                                "nodes": [
                                    {
                                        "id": "s2",
                                        "type": "dataset",
                                        "config_version": 1,
                                        "config": {"dataset_id": str(src_ds_id)},
                                    }
                                ],
                                "edges": [],
                            },
                        },
                    ).json()["id"]
                )

                async def _step3_lineage_and_impact_privacy() -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        bob_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=bob.account_id)

                        # 从私有项目 P2 画布创建私有派生数据集
                        p2_derived = await derived_service.create_derived_dataset(
                            alice_ctx,
                            ts,
                            ps,
                            payload=p2.DerivedDatasetCreate(
                                name="P2机密派生集",
                                canvas_id=p2_cv_id,
                                canvas_version=1,
                                node_id="s2",
                                port="output",
                            ),
                            box=app.state.secret_box,
                            settings=settings,
                            clock=utc_now,
                        )
                        p2_derived_id = p2_derived.id

                        # 为 P1 与 P2 分别写入仪表盘与分析报告
                        now = utc_now()
                        p1_dash_id, p2_dash_id = uuid4(), uuid4()
                        p1_rpt_id, p2_rpt_id = uuid4(), uuid4()
                        ts.add_all(
                            [
                                AnalysisDashboard(
                                    id=p1_dash_id,
                                    project_id=p1_id,
                                    name="P1共享仪表盘",
                                    canvas_ids=[str(p1_cv_id)],
                                    owner_employee_id=alice_emp,
                                    created_at=now,
                                    updated_at=now,
                                ),
                                AnalysisDashboard(
                                    id=p2_dash_id,
                                    project_id=p2_id,
                                    name="P2机密仪表盘",
                                    canvas_ids=[str(p2_cv_id)],
                                    owner_employee_id=alice_emp,
                                    created_at=now,
                                    updated_at=now,
                                ),
                                AnalysisReport(
                                    id=p1_rpt_id,
                                    project_id=p1_id,
                                    title="P1共享报告",
                                    mode=AnalysisReportMode.DYNAMIC.value,
                                    canvas_ids=[str(p1_cv_id)],
                                    owner_employee_id=alice_emp,
                                    created_at=now,
                                    updated_at=now,
                                ),
                                AnalysisReport(
                                    id=p2_rpt_id,
                                    project_id=p2_id,
                                    title="P2机密报告",
                                    mode=AnalysisReportMode.DYNAMIC.value,
                                    canvas_ids=[str(p2_cv_id)],
                                    owner_employee_id=alice_emp,
                                    created_at=now,
                                    updated_at=now,
                                ),
                            ]
                        )
                        await ts.commit()

                        # Alice 查询 src_ds 血缘与影响面 -> 可见 P1、P2 与独立画布/派生
                        alice_impact = await derived_service.get_lineage_and_impact(
                            alice_ctx, ts, ps, dataset_id=src_ds_id
                        )
                        assert alice_impact.is_derived is False
                        assert alice_impact.input_version == 2
                        assert {c.asset_id for c in alice_impact.downstream_canvases} == {
                            agg_canvas_id,
                            p1_cv_id,
                            p2_cv_id,
                        }
                        assert {d.asset_id for d in alice_impact.downstream_derived_datasets} == {
                            derived_ds_id,
                            p2_derived_id,
                        }
                        assert {d.asset_id for d in alice_impact.downstream_dashboards} == {p1_dash_id, p2_dash_id}
                        assert {r.asset_id for r in alice_impact.downstream_reports} == {p1_rpt_id, p2_rpt_id}
                        await ts.rollback()
                        await ps.rollback()

                        # Bob 查询 src_ds 血缘与影响面 -> 严禁出现任何 P2 机密资产或 Alice 私有独立画布！
                        bob_impact = await derived_service.get_lineage_and_impact(bob_ctx, ts, ps, dataset_id=src_ds_id)
                        assert [c.asset_id for c in bob_impact.downstream_canvases] == [p1_cv_id]
                        assert [d.asset_id for d in bob_impact.downstream_derived_datasets] == [derived_ds_id]
                        assert [d.asset_id for d in bob_impact.downstream_dashboards] == [p1_dash_id]
                        assert [r.asset_id for r in bob_impact.downstream_reports] == [p1_rpt_id]
                        assert bob_impact.total_downstream_affected == 4
                        await ts.rollback()
                        await ps.rollback()

                        # 查询派生数据集自身的上游血缘（来源画布、输入版本 v2、快照版本 v2）
                        der_lineage = await derived_service.get_lineage_and_impact(
                            alice_ctx, ts, ps, dataset_id=derived_ds_id
                        )
                        assert der_lineage.is_derived is True
                        assert der_lineage.snapshot_version == 2
                        assert der_lineage.source_canvas_id == agg_canvas_id
                        assert der_lineage.source_canvas_name == "按城市汇总价格画布"
                        assert len(der_lineage.upstream_sources) == 1
                        assert der_lineage.upstream_sources[0].dataset_id == src_ds_id
                        assert der_lineage.upstream_sources[0].input_version == 2
                        await ts.rollback()
                        await ps.rollback()

                asyncio.run(_step3_lineage_and_impact_privacy())
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_derived_dataset_revokes_on_upstream_code_combine_loss_and_deletion(
    platform_admin_url: str,
) -> None:
    """派生数据集安全深检：上游 combine/code 操作撤权、结构预览与上游删除后均须立即 403 拒绝读取。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        alice = sample.accounts["赵磊"]
        alice_emp = alice.employee_ids_by_tenant["A"]
        _grant_tenant_role(
            tenant_a_db_url,
            employee_id=alice_emp,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_PYTHON_AUTHOR,
            ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                headers = _auth(_login_tenant(client, username=alice.username, tenant_id=tenant_a.tenant_id))

                ds_left_id, ds_left_ver = _create_file_dataset_http(
                    client,
                    headers,
                    name="左表销售",
                    csv_text="collect_id,city,price\nR1,华东,10\nR2,华南,20\n",
                    policies=[
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(alice_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit", "combine", "code"],
                            "model_access_level": "none",
                        }
                    ],
                )
                ds_right_id, _ = _create_file_dataset_http(
                    client,
                    headers,
                    name="右表权重",
                    csv_text="collect_id,city,price\nR1,华东,100\nR2,华南,200\n",
                    policies=[
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(alice_emp),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "allowed_operations": ["read", "run", "edit", "combine", "code"],
                            "model_access_level": "none",
                        }
                    ],
                )

                # 含跨来源 union + python 代码节点的画布（需上游同时具备 combine 与 code）
                cv_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=headers,
                    json={
                        "name": "跨源组合与代码派生画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "left_src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(ds_left_id)},
                                },
                                {
                                    "id": "right_src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": str(ds_right_id)},
                                },
                                {"id": "u1", "type": "union", "config_version": 1, "config": {}},
                                {
                                    "id": "py1",
                                    "type": "python",
                                    "config_version": 1,
                                    "config": {
                                        "code": (
                                            "def compute(df):\n"
                                            '    return df.with_columns((pl.col("price") + 1).alias("price_adj"))'
                                        ),
                                        "code_source": "user",
                                        "groups": [],
                                    },
                                },
                            ],
                            "edges": [
                                {
                                    "id": "e1",
                                    "source": "left_src",
                                    "source_port": "output",
                                    "target": "u1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                                {
                                    "id": "e2",
                                    "source": "right_src",
                                    "source_port": "output",
                                    "target": "u1",
                                    "target_port": "main",
                                    "ordinal": 1,
                                },
                                {
                                    "id": "e3",
                                    "source": "u1",
                                    "source_port": "output",
                                    "target": "py1",
                                    "target_port": "main",
                                    "ordinal": 0,
                                },
                            ],
                        },
                    },
                )
                assert cv_resp.status_code == 200, cv_resp.text
                cv_id = UUID(cv_resp.json()["id"])

                derived_holder: dict[str, UUID] = {}

                async def _create_and_verify() -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        created = await derived_service.create_derived_dataset(
                            alice_ctx,
                            ts,
                            ps,
                            payload=p2.DerivedDatasetCreate(
                                name="跨源代码派生集",
                                canvas_id=cv_id,
                                canvas_version=1,
                                node_id="py1",
                                port="output",
                            ),
                            box=app.state.secret_box,
                            settings=settings,
                            clock=utc_now,
                        )
                        derived_holder["id"] = created.id
                        assert created.row_count == 4

                        snap = await ts.scalar(
                            sa.select(AnalysisDerivedSnapshot).where(
                                AnalysisDerivedSnapshot.dataset_id == created.id,
                                AnalysisDerivedSnapshot.snapshot_version == 1,
                            )
                        )
                        assert snap is not None
                        req_ops = snap.lineage_json["upstream_required_operations"]
                        assert set(req_ops[str(ds_left_id)]) == {"run", "combine", "code"}
                        assert set(req_ops[str(ds_right_id)]) == {"run", "combine", "code"}
                        await ts.rollback()
                        await ps.rollback()

                asyncio.run(_create_and_verify())
                derived_id = derived_holder["id"]

                # 1. 仅撤销左表的 code 权限（保留 read/run/combine）-> 读取与结构读取均须 403 拒绝！
                p_no_code = client.put(
                    f"{ANALYSIS}/datasets/{ds_left_id}/policies",
                    headers=headers,
                    json={
                        "version": ds_left_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(alice_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "combine"],
                                "model_access_level": "none",
                            }
                        ],
                    },
                )
                assert p_no_code.status_code == 200, p_no_code.text
                ds_left_ver += 1

                async def _expect_denied(expected_reason: str, *, structure_only: bool = False) -> None:
                    async with _open_sessions(url, tenant_a.tenant_id, app.state.config_store) as (ps, ts):
                        alice_ctx = await _ctx_for(ps, ts, tenant_id=tenant_a.tenant_id, account_id=alice.account_id)
                        ds_row = await ts.get(AnalysisDataset, derived_id)
                        assert ds_row is not None
                        with pytest.raises(AppError) as err:
                            await derived_service.load_derived_dataset_frame(
                                alice_ctx,
                                ts,
                                dataset=ds_row,
                                settings=settings,
                                max_rows=1000,
                                structure_only=structure_only,
                            )
                        assert err.value.code is ErrorCode.PERMISSION_DENIED
                        assert err.value.detail is not None
                        assert err.value.detail["reason"] == expected_reason
                        await ts.rollback()
                        await ps.rollback()

                asyncio.run(_expect_denied("code_operation_revoked"))
                asyncio.run(_expect_denied("code_operation_revoked", structure_only=True))

                # 2. 恢复 code 但撤销 combine -> 读取须 403 拒绝（combine_operation_revoked）！
                p_no_combine = client.put(
                    f"{ANALYSIS}/datasets/{ds_left_id}/policies",
                    headers=headers,
                    json={
                        "version": ds_left_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(alice_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit", "code"],
                                "model_access_level": "none",
                            }
                        ],
                    },
                )
                assert p_no_combine.status_code == 200, p_no_combine.text
                ds_left_ver += 1
                asyncio.run(_expect_denied("combine_operation_revoked"))

                # 3. 删除上游数据集（先解除画布后删除左表）-> 读取派生数据集须立即 403（upstream_deleted）！
                del_cv = client.delete(f"{ANALYSIS}/canvases/{cv_id}", headers=headers, params={"version": 1})
                assert del_cv.status_code == 200, del_cv.text
                del_ds = client.delete(
                    f"{ANALYSIS}/datasets/{ds_left_id}", headers=headers, params={"version": ds_left_ver}
                )
                assert del_ds.status_code == 200, del_ds.text
                asyncio.run(_expect_denied("upstream_deleted"))
        finally:
            asyncio.run(cleanup_golden_sample(sample))
