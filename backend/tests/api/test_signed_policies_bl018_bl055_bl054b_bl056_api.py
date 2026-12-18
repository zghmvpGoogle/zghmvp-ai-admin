"""已签定四项分析策略与治理边界（BL-018 / BL-055 / BL-054B / BL-056，#429 / ADR 0027）真实 PG18 API 集成测试。

覆盖清单：
1. BL-018：持久文件批次删除递增 input_version 同事务触发下游 on_source_update 调度、幂等去重与事务失败原子回滚；
2. BL-055：合规导出下载按实际下载者实时权限复核、原发起人离职撤权不连坐合法接任者、撤销 can_export/源 export
   保留 run 时列表彻底隐藏敏感元数据但 verify 仍独立可用、以及残缺/非法枚举证据快照封闭拒绝且绝不 500；
3. BL-054B：org_match 要求左侧全部直接与间接上游外部数据集具备 combine 权限（校验/保存/执行/导出/派生全路径），
   完整保留 Q56 内部组织逐域读权校验与合法经办匹配；
4. BL-056：普通 ANALYSIS_DATASET_MANAGE / ANALYSIS_CANVAS_MANAGE 创作者无法读写/编辑/追加/删批/刷新/删集/
   改策略/改内部分享/另存覆盖他人私有独立资产；仅真实内置 tenant_admin 且具备对应分析管理权限码（不强加
   ROLE_ROLE_UPDATE）可访问零私有内容治理清单与受控移交，独立画布未发布 CRDT 改动阻断移交（409）且干净移交
   原子记录版本快照与推进 CRDT 基线，数据集移交保留既有策略且新所有者获得策略维护权。
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ORG_DEPARTMENT_READ,
    ROLE_ROLE_UPDATE,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.config_registry import ANALYSIS_EXTERNAL_SHARING_MODES_KEY
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.tenant.analysis import (
    AnalysisCanvasCrdtDoc,
    AnalysisCanvasCrdtUpdate,
    AnalysisCanvasVersion,
    AnalysisFileBatch,
    AnalysisScheduleRun,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.rbac import EmployeeDenyRule
from app.main import create_app
from app.modules.analysis.crdt_service import (
    apply_client_update_clean_room,
    build_authoritative_snapshot,
    create_crdt_doc,
)
from app.modules.analysis.schedule_triggers import enqueue_source_update_schedules_in_tx
from app.tenancy import dispose_all_tenant_engines
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

ANALYSIS = "/api/v1/tenant/analysis"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login(client: TestClient, *, username: str, tenant_id: str) -> dict[str, str]:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(str(r1.json()["access_token"])),
        json={"tenant_id": tenant_id},
    )
    assert r2.status_code == 200, r2.text
    return _auth(str(r2.json()["access_token"]))


def _make_settings(platform_db_url: str, tmp_path: Path) -> Settings:
    storage_root = tmp_path / "files"
    storage_root.mkdir(parents=True, exist_ok=True)
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        config_encryption_key=SecretStr(generate_encryption_key()),
        file_storage_root=storage_root,
        file_delivery_mode=FileDeliveryMode.DIRECT,
    )


def _lookup_employee_id(tenant_db_url: str, account_id: UUID) -> UUID:
    eng = create_engine(tenant_db_url, poolclass=NullPool)
    try:
        with eng.connect() as conn:
            emp_id = conn.execute(
                text("SELECT id FROM employees WHERE account_id = :aid"),
                {"aid": account_id},
            ).scalar_one()
            return UUID(str(emp_id))
    finally:
        eng.dispose()


def _grant_role_perms(tenant_db_url: str, role_id: UUID, perms: tuple[str, ...]) -> None:
    eng = create_engine(tenant_db_url, poolclass=NullPool)
    try:
        with eng.begin() as conn:
            for perm in perms:
                conn.execute(
                    text(
                        "INSERT INTO role_permissions (role_id, permission_code) "
                        "VALUES (:rid, :perm) ON CONFLICT DO NOTHING"
                    ),
                    {"rid": role_id, "perm": perm},
                )
            conn.execute(text("UPDATE policy_version SET version = version + 1"))
    finally:
        eng.dispose()


def _create_custom_role_and_assign(
    tenant_db_url: str,
    *,
    code: str,
    name: str,
    employee_id: UUID,
    department_id: UUID,
    perms: tuple[str, ...],
) -> UUID:
    role_id = uuid4()
    eng = create_engine(tenant_db_url, poolclass=NullPool)
    try:
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO roles (id, code, name, is_builtin, data_scope_type, version) "
                    "VALUES (:id, :code, :name, false, 'all', 1)"
                ),
                {"id": role_id, "code": code, "name": name},
            )
            for perm in perms:
                conn.execute(
                    text(
                        "INSERT INTO role_permissions (role_id, permission_code) "
                        "VALUES (:rid, :perm) ON CONFLICT DO NOTHING"
                    ),
                    {"rid": role_id, "perm": perm},
                )
            conn.execute(
                text(
                    "INSERT INTO employee_role_assignments (id, employee_id, role_id, department_id) "
                    "VALUES (:aid, :eid, :rid, :did)"
                ),
                {"aid": uuid4(), "eid": employee_id, "rid": role_id, "did": department_id},
            )
            conn.execute(text("UPDATE policy_version SET version = version + 1"))
    finally:
        eng.dispose()
    return role_id


def _policy(
    emp_id: UUID,
    *,
    ops: list[str],
    row_scope_mode: str = "all_rows",
    row_scope_config: dict[str, object] | None = None,
    field_policies: dict[str, str] | None = None,
    project_id: str | None = None,
) -> dict[str, object]:
    return {
        "project_id": project_id,
        "grantee_type": "employee",
        "grantee_id": str(emp_id),
        "effect": "allow",
        "row_scope_mode": row_scope_mode,
        "row_scope_config": row_scope_config or {},
        "field_policies": field_policies or {},
        "allowed_operations": ops,
        "model_access_level": "summary",
    }


def _create_csv_dataset(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    csv_text: str,
    columns: Sequence[Mapping[str, object]],
    policies: Sequence[Mapping[str, object]],
    project_id: str | None = None,
) -> str:
    body: dict[str, object] = {
        "name": name,
        "original_filename": f"{name}.csv",
        "batch_label": "批次 1",
        "xlsx": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
        "sheet": "CSV",
        "file_format": "csv",
        "selected_columns": columns,
        "policies": policies,
    }
    if project_id is not None:
        body["project_id"] = project_id
    r = client.post(f"{ANALYSIS}/datasets/file", headers=headers, json=body)
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


def _agg_canvas_def(dataset_id: str) -> dict[str, object]:
    return {
        "schema_version": 2,
        "nodes": [
            {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset_id}},
            {
                "id": "agg",
                "type": "aggregate",
                "config_version": 1,
                "config": {
                    "groups": ["region"],
                    "measures": [{"column": "amount", "op": "sum", "alias": "total_amount"}],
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
    }


def test_bl018_file_batch_delete_triggers_source_update_schedules_idempotently_and_rolls_back_atomically(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """BL-018：删除文件批次递增 input_version 同事务触发匹配 on_source_update 调度、幂等去重且失败原子回滚。"""
    with temporary_platform_database(platform_admin_url) as (_, platform_db_url):
        sample = asyncio.run(build_golden_sample(platform_db_url))
        try:
            tenant_a = sample.tenants["A"]
            tenant_db_url = (
                make_url(platform_db_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
            )
            admin_emp = _lookup_employee_id(tenant_db_url, tenant_a.initial_admin_account_id)
            settings = _make_settings(platform_db_url, tmp_path)
            app = create_app(settings=settings)

            with TestClient(app, base_url="https://testserver") as client:
                admin_h = _login(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=str(tenant_a.tenant_id),
                )
                cols = [
                    {"index": 1, "name": "region", "kind": "dimension"},
                    {"index": 2, "name": "amount", "kind": "measure"},
                ]
                ds_id = _create_csv_dataset(
                    client,
                    admin_h,
                    name="BL018主文件集",
                    csv_text="region,amount\neast,100\nwest,50\n",
                    columns=cols,
                    policies=[_policy(admin_emp, ops=["read", "run", "edit", "combine", "export"])],
                )
                other_ds_id = _create_csv_dataset(
                    client,
                    admin_h,
                    name="BL018无关文件集",
                    csv_text="region,amount\nnorth,10\n",
                    columns=cols,
                    policies=[_policy(admin_emp, ops=["read", "run", "edit", "combine", "export"])],
                )

                # 追加第 2、3 批以便测试正常删批与失败回滚删批
                b2_resp = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "original_filename": "b2.csv",
                        "batch_label": "批次 2",
                        "xlsx": base64.b64encode(b"region,amount\neast,200\n").decode("ascii"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": cols,
                    },
                )
                assert b2_resp.status_code == 200, b2_resp.text
                batch2_id = str(b2_resp.json()["batch_id"])

                b3_resp = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=admin_h,
                    json={
                        "expected_version": 2,
                        "original_filename": "b3.csv",
                        "batch_label": "批次 3",
                        "xlsx": base64.b64encode(b"region,amount\nwest,300\n").decode("ascii"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": cols,
                    },
                )
                assert b3_resp.status_code == 200, b3_resp.text
                batch3_id = str(b3_resp.json()["batch_id"])

                # 建画布与三条调度：活跃依赖画布调度、暂停依赖画布调度、无关数据集画布调度
                cv_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={"name": "BL018依赖画布", "definition": _agg_canvas_def(ds_id)},
                )
                assert cv_r.status_code == 200, cv_r.text
                cv_id = str(cv_r.json()["id"])

                other_cv_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={"name": "BL018无关画布", "definition": _agg_canvas_def(other_ds_id)},
                )
                assert other_cv_r.status_code == 200, other_cv_r.text
                other_cv_id = str(other_cv_r.json()["id"])

                s_active = client.post(
                    f"{ANALYSIS}/schedules",
                    headers=admin_h,
                    json={
                        "name": "活跃源更新调度",
                        "target_kind": "canvas_run",
                        "canvas_id": cv_id,
                        "trigger_kind": "on_source_update",
                    },
                )
                assert s_active.status_code == 200, s_active.text
                active_sched_id = UUID(str(s_active.json()["id"]))

                s_paused = client.post(
                    f"{ANALYSIS}/schedules",
                    headers=admin_h,
                    json={
                        "name": "暂停源更新调度",
                        "target_kind": "canvas_run",
                        "canvas_id": cv_id,
                        "trigger_kind": "on_source_update",
                    },
                )
                assert s_paused.status_code == 200, s_paused.text
                paused_sched_id = UUID(str(s_paused.json()["id"]))
                pause_r = client.post(
                    f"{ANALYSIS}/schedules/{paused_sched_id}/pause",
                    headers=admin_h,
                    json={"version": int(s_paused.json()["version"])},
                )
                assert pause_r.status_code == 200, pause_r.text

                s_other = client.post(
                    f"{ANALYSIS}/schedules",
                    headers=admin_h,
                    json={
                        "name": "无关源更新调度",
                        "target_kind": "canvas_run",
                        "canvas_id": other_cv_id,
                        "trigger_kind": "on_source_update",
                    },
                )
                assert s_other.status_code == 200, s_other.text
                other_sched_id = UUID(str(s_other.json()["id"]))

                # 1. 删除批次 2 -> input_version 3 -> 4，仅活跃依赖调度入队 1 条 queued 运行与 outbox 记录
                del2 = client.delete(
                    f"{ANALYSIS}/datasets/{ds_id}/batches/{batch2_id}",
                    headers=admin_h,
                    params={"version": 3},
                )
                assert del2.status_code == 200, del2.text
                assert del2.json()["input_version"] == 4
                assert del2.json()["version"] == 4

                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        runs_active = conn.execute(
                            sa.select(
                                AnalysisScheduleRun.id,
                                AnalysisScheduleRun.trigger_source,
                                AnalysisScheduleRun.status,
                                AnalysisScheduleRun.idempotency_key,
                                AnalysisScheduleRun.outbox_id,
                            ).where(AnalysisScheduleRun.schedule_id == active_sched_id)
                        ).all()
                        assert len(runs_active) == 1
                        assert runs_active[0].trigger_source == "source_update"
                        assert runs_active[0].status == "queued"
                        assert runs_active[0].idempotency_key.endswith(":v4")
                        assert runs_active[0].outbox_id is not None

                        runs_paused = conn.execute(
                            sa.select(AnalysisScheduleRun.id).where(AnalysisScheduleRun.schedule_id == paused_sched_id)
                        ).all()
                        runs_other = conn.execute(
                            sa.select(AnalysisScheduleRun.id).where(AnalysisScheduleRun.schedule_id == other_sched_id)
                        ).all()
                        assert runs_paused == []
                        assert runs_other == []
                finally:
                    eng.dispose()

                # 2. 同 source_version=4 重复触发严格幂等（不产生重复运行记录）
                async def _retrigger_same_version() -> int:
                    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

                    async_url = tenant_db_url.replace("postgresql+psycopg://", "postgresql+psycopg://")
                    aeng = create_async_engine(async_url)
                    try:
                        async with AsyncSession(aeng, expire_on_commit=False) as sess:
                            cnt = await enqueue_source_update_schedules_in_tx(
                                sess,
                                tenant_id=tenant_a.tenant_id,
                                dataset_id=UUID(ds_id),
                                source_version=4,
                            )
                            await sess.commit()
                            return cnt
                    finally:
                        await aeng.dispose()

                assert asyncio.run(_retrigger_same_version()) == 0

                # 3. 事务提交前失败回滚 -> 批次 3 保持 active、input_version 仍为 4、不残留 v5 调度运行记录
                async def _boom_enqueue(*args: object, **kwargs: object) -> int:
                    raise RuntimeError("injected_pre_commit_failure")

                with patch(
                    "app.modules.analysis.file_datasets_service.enqueue_source_update_schedules_in_tx",
                    side_effect=_boom_enqueue,
                ):
                    rb_resp = client.delete(
                        f"{ANALYSIS}/datasets/{ds_id}/batches/{batch3_id}",
                        headers=admin_h,
                        params={"version": 4},
                    )
                    assert rb_resp.status_code == 500, rb_resp.text

                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        b3_status = conn.execute(
                            sa.select(AnalysisFileBatch.status).where(AnalysisFileBatch.id == UUID(batch3_id))
                        ).scalar_one()
                        assert b3_status == "active"
                        runs_after_rb = (
                            conn.execute(
                                sa.select(AnalysisScheduleRun.idempotency_key).where(
                                    AnalysisScheduleRun.schedule_id == active_sched_id
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(runs_after_rb) == 1
                        assert all(not k.endswith(":v5") for k in runs_after_rb)
                finally:
                    eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))
            asyncio.run(dispose_all_tenant_engines())


def test_bl055_export_live_downloader_auth_successor_after_offboard_and_corrupted_evidence(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """BL-055：下载按实际下载者实时权限、发起人离职不连坐接任者、撤 export 列表隐藏但 verify 可用、损坏快照零 500。"""
    with temporary_platform_database(platform_admin_url) as (_, platform_db_url):
        sample = asyncio.run(build_golden_sample(platform_db_url))
        try:
            tenant_a = sample.tenants["A"]
            tenant_db_url = (
                make_url(platform_db_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
            )
            li_emp = sample.accounts["李华"].employee_ids_by_tenant["A"]
            zhao_emp = sample.accounts["赵磊"].employee_ids_by_tenant["A"]
            wang_emp = sample.accounts["王芳"].employee_ids_by_tenant["A"]
            root_dept = tenant_a.departments["root"]

            # 赋予李华（发起人）、赵磊（接任者）、王芳（非授权陌生人）分析基础权限
            analyst_perms = (
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_CANVAS_MANAGE,
            )
            _create_custom_role_and_assign(
                tenant_db_url,
                code="bl055_analyst",
                name="导出测试分析师",
                employee_id=li_emp,
                department_id=root_dept,
                perms=analyst_perms,
            )
            _create_custom_role_and_assign(
                tenant_db_url,
                code="bl055_successor",
                name="导出测试接任者",
                employee_id=zhao_emp,
                department_id=root_dept,
                perms=analyst_perms,
            )
            _create_custom_role_and_assign(
                tenant_db_url,
                code="bl055_stranger",
                name="导出测试旁人",
                employee_id=wang_emp,
                department_id=root_dept,
                perms=analyst_perms,
            )

            settings = _make_settings(platform_db_url, tmp_path)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                li_h = _login(client, username=sample.accounts["李华"].username, tenant_id=str(tenant_a.tenant_id))
                zhao_h = _login(client, username=sample.accounts["赵磊"].username, tenant_id=str(tenant_a.tenant_id))
                wang_h = _login(client, username=sample.accounts["王芳"].username, tenant_id=str(tenant_a.tenant_id))

                cols = [
                    {"index": 1, "name": "region", "kind": "dimension"},
                    {"index": 2, "name": "amount", "kind": "measure"},
                ]
                ds_id = _create_csv_dataset(
                    client,
                    li_h,
                    name="BL055营收台账",
                    csv_text="region,amount\neast,120\nwest,80\n",
                    columns=cols,
                    policies=[
                        _policy(li_emp, ops=["read", "run", "edit", "combine", "export"]),
                        _policy(zhao_emp, ops=["read", "run", "export"]),
                    ],
                )

                cv_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={"name": "BL055营收画布", "definition": _agg_canvas_def(ds_id)},
                )
                assert cv_r.status_code == 200, cv_r.text
                cv_id = str(cv_r.json()["id"])

                # 共享给赵磊（完整 view+run+export）
                share_r = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=li_h,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao_emp),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": True,
                                "can_reshare": False,
                            }
                        ],
                    },
                )
                assert share_r.status_code == 200, share_r.text
                cv_ver = int(share_r.json()["asset_version"])

                # 李华生成合规导出
                exp_r = client.post(
                    f"{ANALYSIS}/canvases/{cv_id}/exports",
                    headers=li_h,
                    json={"version": cv_ver, "node_id": "agg", "port": "output", "export_format": "csv"},
                )
                assert exp_r.status_code == 200, exp_r.text
                exp_id = str(exp_r.json()["id"])
                exp_hash = str(exp_r.json()["result_sha256"])
                exp_filename = str(exp_r.json()["file_name"])

                # 1. 旁人王芳无画布访问权：列表不可见，下载返回 404 防枚举
                w_list = client.get(f"{ANALYSIS}/exports", headers=wang_h, params={"canvas_id": cv_id})
                assert w_list.status_code == 200
                assert w_list.json()["items"] == []
                assert exp_hash not in w_list.text
                assert client.get(f"{ANALYSIS}/exports/{exp_id}/download", headers=wang_h).status_code == 404

                # 2. 合法接任者赵磊可直接查看列表（can_download=True）并下载（200），且审计记录赵磊为下载者
                z_list = client.get(f"{ANALYSIS}/exports", headers=zhao_h, params={"canvas_id": cv_id})
                assert z_list.status_code == 200, z_list.text
                assert len(z_list.json()["items"]) == 1
                assert z_list.json()["items"][0]["can_download"] is True

                z_dl = client.get(f"{ANALYSIS}/exports/{exp_id}/download", headers=zhao_h)
                assert z_dl.status_code == 200, z_dl.text
                assert b"east" in z_dl.content

                # 3. 撤销赵磊数据集 export（仅保留 read+run）-> 列表彻底隐藏敏感元数据，下载 403，verify 仍可用！
                pol_v = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=li_h).json()["version"]
                p_no_exp = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=li_h,
                    json={
                        "version": pol_v,
                        "policies": [
                            _policy(li_emp, ops=["read", "run", "edit", "combine", "export"]),
                            _policy(zhao_emp, ops=["read", "run"]),
                        ],
                    },
                )
                assert p_no_exp.status_code == 200, p_no_exp.text

                z_list_no_exp = client.get(f"{ANALYSIS}/exports", headers=zhao_h, params={"canvas_id": cv_id})
                assert z_list_no_exp.status_code == 200, z_list_no_exp.text
                assert z_list_no_exp.json()["items"] == []
                assert exp_filename not in z_list_no_exp.text
                assert exp_hash not in z_list_no_exp.text

                z_dl_no_exp = client.get(f"{ANALYSIS}/exports/{exp_id}/download", headers=zhao_h)
                assert z_dl_no_exp.status_code == 403, z_dl_no_exp.text

                z_verify_run_only = client.post(f"{ANALYSIS}/exports/{exp_id}/verify", headers=zhao_h)
                assert z_verify_run_only.status_code == 200, z_verify_run_only.text
                assert z_verify_run_only.json()["verified"] is True

                # 4. 恢复赵磊数据集 export，但撤销李华（原发起人）的数据集 export（仅保留 read+run）->
                #    原发起人李华自己调用列表也必须隐藏全部敏感元数据！
                pol_v2 = client.get(f"{ANALYSIS}/datasets/{ds_id}/policies", headers=li_h).json()["version"]
                p_rev_owner = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=li_h,
                    json={
                        "version": pol_v2,
                        "policies": [
                            _policy(li_emp, ops=["read", "run", "edit"]),
                            _policy(zhao_emp, ops=["read", "run", "export"]),
                        ],
                    },
                )
                assert p_rev_owner.status_code == 200, p_rev_owner.text

                li_list_revoked = client.get(f"{ANALYSIS}/exports", headers=li_h, params={"canvas_id": cv_id})
                assert li_list_revoked.status_code == 200, li_list_revoked.text
                assert li_list_revoked.json()["items"] == []
                assert exp_filename not in li_list_revoked.text
                assert exp_hash not in li_list_revoked.text
                assert client.get(f"{ANALYSIS}/exports/{exp_id}/download", headers=li_h).status_code == 403

                # 5. 模拟原发起人李华离职停用（TenantMembership 置 disabled）-> 接任者赵磊不受连坐，仍可列表/复核/下载！
                plat_eng = create_engine(platform_db_url, poolclass=NullPool)
                try:
                    with plat_eng.begin() as conn:
                        conn.execute(
                            text(
                                "UPDATE tenant_memberships SET status = 'disabled' "
                                "WHERE tenant_id = :tid AND account_id = :aid"
                            ),
                            {"tid": tenant_a.tenant_id, "aid": sample.accounts["李华"].account_id},
                        )
                finally:
                    plat_eng.dispose()

                z_list_after_leave = client.get(f"{ANALYSIS}/exports", headers=zhao_h, params={"canvas_id": cv_id})
                assert z_list_after_leave.status_code == 200, z_list_after_leave.text
                assert len(z_list_after_leave.json()["items"]) == 1
                assert z_list_after_leave.json()["items"][0]["can_download"] is True

                z_dl_after_leave = client.get(f"{ANALYSIS}/exports/{exp_id}/download", headers=zhao_h)
                assert z_dl_after_leave.status_code == 200, z_dl_after_leave.text
                assert b"west" in z_dl_after_leave.content

                z_ver_after_leave = client.post(f"{ANALYSIS}/exports/{exp_id}/verify", headers=zhao_h)
                assert z_ver_after_leave.status_code == 200, z_ver_after_leave.text
                assert z_ver_after_leave.json()["verified"] is True

                # 6. 损坏/篡改证据快照（空 field_levels / 缺失文件 active_batch_sha256s / 非法枚举）->
                #    列表封闭隐藏（200 空列表），下载封闭拒绝（409 EXPORT_STALE），绝不抛 500！
                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        raw_ev = conn.execute(
                            text("SELECT evidence_json FROM analysis_exports WHERE id = :eid"),
                            {"eid": UUID(exp_id)},
                        ).scalar_one()
                    assert isinstance(raw_ev, dict)

                    corrupt_variants = [
                        # 空 field_levels
                        {**raw_ev, "sources": [{**raw_ev["sources"][0], "field_levels": {}}]},
                        # 缺失文件 active_batch_sha256s
                        {**raw_ev, "sources": [{**raw_ev["sources"][0], "active_batch_sha256s": []}]},
                        # 非法 FieldPolicyLevel 枚举
                        {**raw_ev, "sources": [{**raw_ev["sources"][0], "field_levels": {"region": "INVALID_ENUM"}}]},
                        # 非法 row_scope_mode 枚举
                        {
                            **raw_ev,
                            "sources": [
                                {**raw_ev["sources"][0], "row_scope_detail": {"row_scope_mode": "BOGUS_SCOPE"}}
                            ],
                        },
                    ]
                    for bad_ev in corrupt_variants:
                        with eng.begin() as conn:
                            conn.execute(
                                text("UPDATE analysis_exports SET evidence_json = CAST(:ev AS jsonb) WHERE id = :eid"),
                                {"ev": json.dumps(bad_ev, ensure_ascii=False), "eid": UUID(exp_id)},
                            )
                        lst_bad = client.get(f"{ANALYSIS}/exports", headers=zhao_h, params={"canvas_id": cv_id})
                        assert lst_bad.status_code == 200, lst_bad.text
                        assert lst_bad.json()["items"] == []

                        dl_bad = client.get(f"{ANALYSIS}/exports/{exp_id}/download", headers=zhao_h)
                        assert dl_bad.status_code == 409, dl_bad.text
                        assert dl_bad.json()["code"] == ErrorCode.EXPORT_STALE.value
                finally:
                    eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))
            asyncio.run(dispose_all_tenant_engines())


def test_bl054b_org_match_requires_combine_on_all_direct_and_indirect_left_sources_across_lifecycle(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """BL-054B：org_match 全路径强验全部直接与间接左表 combine 权限，并保留 Q56 组织读权。"""
    with temporary_platform_database(platform_admin_url) as (_, platform_db_url):
        sample = asyncio.run(build_golden_sample(platform_db_url))
        try:
            tenant_a = sample.tenants["A"]
            tenant_db_url = (
                make_url(platform_db_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
            )
            li_emp = sample.accounts["李华"].employee_ids_by_tenant["A"]
            root_dept = tenant_a.departments["root"]

            # 确认有可匹配工号的员工
            eng = create_engine(tenant_db_url, poolclass=NullPool)
            try:
                with eng.connect() as conn:
                    emp_no = str(
                        conn.execute(
                            text("SELECT employee_no FROM employees WHERE id = :eid"),
                            {"eid": li_emp},
                        ).scalar_one()
                    )
            finally:
                eng.dispose()

            # 李华具备 Q56 员工/部门读权与画布全权
            li_role_id = _create_custom_role_and_assign(
                tenant_db_url,
                code="bl054b_org_analyst",
                name="经办匹配分析师",
                employee_id=li_emp,
                department_id=root_dept,
                perms=(
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_CANVAS_MANAGE,
                    USER_EMPLOYEE_READ,
                    ORG_DEPARTMENT_READ,
                ),
            )

            settings = _make_settings(platform_db_url, tmp_path)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                li_h = _login(client, username=sample.accounts["李华"].username, tenant_id=str(tenant_a.tenant_id))

                cols1 = [
                    {"index": 1, "name": "order_id", "kind": "dimension"},
                    {"index": 2, "name": "staff_no", "kind": "dimension"},
                    {"index": 3, "name": "amount", "kind": "measure"},
                ]
                cols2 = [
                    {"index": 1, "name": "order_id", "kind": "dimension"},
                    {"index": 2, "name": "channel", "kind": "dimension"},
                ]
                # ds1 初始不含 combine，ds2 含 combine
                ds1_id = _create_csv_dataset(
                    client,
                    li_h,
                    name="BL054B订单表",
                    csv_text=f"order_id,staff_no,amount\nO1,{emp_no},120\n",
                    columns=cols1,
                    policies=[_policy(li_emp, ops=["read", "run", "edit", "export"])],
                )
                ds2_id = _create_csv_dataset(
                    client,
                    li_h,
                    name="BL054B渠道表",
                    csv_text="order_id,channel\nO1,直营\n",
                    columns=cols2,
                    policies=[_policy(li_emp, ops=["read", "run", "edit", "combine", "export"])],
                )

                # 1. 多跳间接左表 ds1 -> filter -> formula -> org_match：ds1 缺 combine 应拒 combine_forbidden
                indirect_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "s1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds1_id}},
                        {
                            "id": "flt",
                            "type": "filter",
                            "config_version": 1,
                            "config": {"column": "amount", "op": "gt", "value": 0},
                        },
                        {
                            "id": "frm",
                            "type": "formula",
                            "config_version": 1,
                            "config": {"alias": "double_amt", "expression": "amount * 2"},
                        },
                        {
                            "id": "om",
                            "type": "org_match",
                            "config_version": 1,
                            "config": {
                                "mode": "employee_no",
                                "left_key": "staff_no",
                                "include_primary_department": True,
                                "on_conflict": "reject",
                                "output_prefix": "matched",
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "s1",
                            "source_port": "output",
                            "target": "flt",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "flt",
                            "source_port": "output",
                            "target": "frm",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                        {
                            "id": "e3",
                            "source": "frm",
                            "source_port": "output",
                            "target": "om",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                val_denied = client.post(
                    f"{ANALYSIS}/draft/validate",
                    headers=li_h,
                    json={"definition": indirect_def, "parameters": [], "dataset_versions": {ds1_id: 1}},
                )
                assert val_denied.status_code == 200, val_denied.text
                assert any(
                    i["code"] == "combine_forbidden" and i["node_id"] == "om" for i in val_denied.json()["issues"]
                )

                save_denied = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={"name": "缺combine间接匹配画布", "definition": indirect_def},
                )
                assert save_denied.status_code == 403, save_denied.text
                assert save_denied.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # 2. 多源 join(ds1[缺combine], ds2[有combine]) -> org_match 同样被阻断
                multi_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "s1", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds1_id}},
                        {"id": "s2", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds2_id}},
                        {
                            "id": "jn",
                            "type": "join",
                            "config_version": 1,
                            "config": {"how": "left", "left_key": "order_id", "right_key": "order_id"},
                        },
                        {
                            "id": "om",
                            "type": "org_match",
                            "config_version": 1,
                            "config": {
                                "mode": "employee_no",
                                "left_key": "staff_no",
                                "on_conflict": "reject",
                                "output_prefix": "matched",
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "s1",
                            "source_port": "output",
                            "target": "jn",
                            "target_port": "left",
                            "ordinal": 0,
                        },
                        {
                            "id": "e2",
                            "source": "s2",
                            "source_port": "output",
                            "target": "jn",
                            "target_port": "right",
                            "ordinal": 0,
                        },
                        {
                            "id": "e3",
                            "source": "jn",
                            "source_port": "output",
                            "target": "om",
                            "target_port": "main",
                            "ordinal": 0,
                        },
                    ],
                }
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases",
                        headers=li_h,
                        json={"name": "多源缺combine匹配画布", "definition": multi_def},
                    ).status_code
                    == 403
                )

                # 3. 补齐 ds1 combine 后，间接匹配与多源匹配保存、执行、导出与派生保存全部 200，且正确命中工号
                pol_v = client.get(f"{ANALYSIS}/datasets/{ds1_id}/policies", headers=li_h).json()["version"]
                p_ok = client.put(
                    f"{ANALYSIS}/datasets/{ds1_id}/policies",
                    headers=li_h,
                    json={
                        "version": pol_v,
                        "policies": [_policy(li_emp, ops=["read", "run", "edit", "combine", "export"])],
                    },
                )
                assert p_ok.status_code == 200, p_ok.text

                cv_ok = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={"name": "BL054B合法间接匹配画布", "definition": indirect_def},
                )
                assert cv_ok.status_code == 200, cv_ok.text
                cv_id = str(cv_ok.json()["id"])

                exec_ok = client.post(
                    f"{ANALYSIS}/canvases/{cv_id}/execute",
                    headers=li_h,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert exec_ok.status_code == 200, exec_ok.text
                om_rows = {n["node_id"]: n["rows"] for n in exec_ok.json()["nodes"]}["om"]
                assert len(om_rows) == 1
                assert om_rows[0]["matched_employee_no"] == emp_no
                assert om_rows[0]["double_amt"] == 240

                exp_ok = client.post(
                    f"{ANALYSIS}/canvases/{cv_id}/exports",
                    headers=li_h,
                    json={"version": 1, "node_id": "om", "port": "output", "export_format": "csv"},
                )
                assert exp_ok.status_code == 200, exp_ok.text
                exp_id = str(exp_ok.json()["id"])

                derived_ok = client.post(
                    f"{ANALYSIS}/derived-datasets",
                    headers=li_h,
                    json={
                        "name": "BL054B经办匹配派生集",
                        "canvas_id": cv_id,
                        "canvas_version": 1,
                        "node_id": "om",
                        "port": "output",
                        "run_id": str(uuid4()),
                    },
                )
                assert derived_ok.status_code == 200, derived_ok.text
                derived_id = str(derived_ok.json()["id"])

                # 先在有权时建立消费该派生集的下游画布并确认执行成功
                downstream_def = {
                    "schema_version": 2,
                    "nodes": [
                        {
                            "id": "d",
                            "type": "dataset",
                            "config_version": 1,
                            "config": {"dataset_id": derived_id},
                        }
                    ],
                    "edges": [],
                }
                downstream_cv = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={"name": "消费派生集画布", "definition": downstream_def},
                )
                assert downstream_cv.status_code == 200, downstream_cv.text
                downstream_cv_id = str(downstream_cv.json()["id"])
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{downstream_cv_id}/execute",
                        headers=li_h,
                        json={"version": 1, "run_id": str(uuid4())},
                    ).status_code
                    == 200
                )

                # 4. 事后撤销 ds1 的 combine 权限（保留 read/run/export）->
                #    已有导出列表隐藏 + 下载 403 combine_operation_revoked，派生集保存与执行均被阻断 403！
                pol_v2 = client.get(f"{ANALYSIS}/datasets/{ds1_id}/policies", headers=li_h).json()["version"]
                p_rev = client.put(
                    f"{ANALYSIS}/datasets/{ds1_id}/policies",
                    headers=li_h,
                    json={
                        "version": pol_v2,
                        "policies": [_policy(li_emp, ops=["read", "run", "edit", "export"])],
                    },
                )
                assert p_rev.status_code == 200, p_rev.text

                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{cv_id}/execute",
                        headers=li_h,
                        json={"version": 1, "run_id": str(uuid4())},
                    ).status_code
                    == 403
                )

                lst_rev = client.get(f"{ANALYSIS}/exports", headers=li_h, params={"canvas_id": cv_id})
                assert lst_rev.status_code == 200
                assert lst_rev.json()["items"] == []

                dl_rev = client.get(f"{ANALYSIS}/exports/{exp_id}/download", headers=li_h)
                assert dl_rev.status_code == 403, dl_rev.text
                assert dl_rev.json()["detail"]["reason"] == "combine_operation_revoked"

                # 撤销上游 combine 后：新建或执行消费该派生集的下游画布均因血缘重验缺 combine 返回 403
                new_downstream_denied = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={"name": "撤权后新建派生消费画布", "definition": downstream_def},
                )
                assert new_downstream_denied.status_code == 403, new_downstream_denied.text
                assert new_downstream_denied.json()["detail"]["reason"] == "combine_operation_revoked"

                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{downstream_cv_id}/execute",
                        headers=li_h,
                        json={"version": 1, "run_id": str(uuid4())},
                    ).status_code
                    == 403
                )

                # 5. 恢复 combine 但撤销 Q56 user:employee:read -> 仍 403（Q56 内部组织读权不受削弱）
                pol_v3 = client.get(f"{ANALYSIS}/datasets/{ds1_id}/policies", headers=li_h).json()["version"]
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{ds1_id}/policies",
                        headers=li_h,
                        json={
                            "version": pol_v3,
                            "policies": [_policy(li_emp, ops=["read", "run", "edit", "combine", "export"])],
                        },
                    ).status_code
                    == 200
                )
                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        conn.execute(
                            text("DELETE FROM role_permissions WHERE role_id = :rid AND permission_code = :perm"),
                            {"rid": li_role_id, "perm": USER_EMPLOYEE_READ},
                        )
                        conn.execute(
                            sa.insert(EmployeeDenyRule).values(
                                id=uuid4(),
                                employee_id=li_emp,
                                department_id=None,
                                rule_type="permission",
                                permission_code=USER_EMPLOYEE_READ,
                            )
                        )
                        conn.execute(text("UPDATE policy_version SET version = version + 1"))
                finally:
                    eng.dispose()

                no_q56 = client.post(
                    f"{ANALYSIS}/canvases/{cv_id}/execute",
                    headers=li_h,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert no_q56.status_code == 403, no_q56.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))
            asyncio.run(dispose_all_tenant_engines())


def test_bl056_standalone_private_boundary_anti_bypass_and_tenant_admin_governance_transfer(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """BL-056：私有独立资产防普通管理码绕过 + 真实内置 tenant_admin 治理清单与受控移交（含 CRDT 保护）。"""
    with temporary_platform_database(platform_admin_url) as (_, platform_db_url):
        sample = asyncio.run(build_golden_sample(platform_db_url))
        try:
            tenant_a = sample.tenants["A"]
            tenant_db_url = (
                make_url(platform_db_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
            )
            admin_emp = _lookup_employee_id(tenant_db_url, tenant_a.initial_admin_account_id)
            li_emp = sample.accounts["李华"].employee_ids_by_tenant["A"]
            zhao_emp = sample.accounts["赵磊"].employee_ids_by_tenant["A"]
            wang_emp = sample.accounts["王芳"].employee_ids_by_tenant["A"]
            root_dept = tenant_a.departments["root"]

            creator_perms = (
                ANALYSIS_DATASET_READ,
                ANALYSIS_DATASET_MANAGE,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_EXECUTE,
                ANALYSIS_CANVAS_MANAGE,
            )
            # 李华 = 私有资产创建者（普通创作者）
            _create_custom_role_and_assign(
                tenant_db_url,
                code="bl056_creator_a",
                name="普通创作者甲",
                employee_id=li_emp,
                department_id=root_dept,
                perms=creator_perms,
            )
            # 赵磊 = 同级创作者，甚至额外赋予 ROLE_ROLE_UPDATE，但非内置 tenant_admin
            _create_custom_role_and_assign(
                tenant_db_url,
                code="bl056_creator_b",
                name="非内置高权自定义角色",
                employee_id=zhao_emp,
                department_id=root_dept,
                perms=(*creator_perms, ROLE_ROLE_UPDATE),
            )
            # 王芳 = 第三人协作者（仅用于验证移交后既有分享/策略完整保留）
            _create_custom_role_and_assign(
                tenant_db_url,
                code="bl056_collab_c",
                name="普通协作者丙",
                employee_id=wang_emp,
                department_id=root_dept,
                perms=(ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
            )

            settings = _make_settings(platform_db_url, tmp_path)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                admin_h = _login(
                    client,
                    username=tenant_a.initial_admin_username,
                    tenant_id=str(tenant_a.tenant_id),
                )
                li_h = _login(client, username=sample.accounts["李华"].username, tenant_id=str(tenant_a.tenant_id))
                zhao_h = _login(client, username=sample.accounts["赵磊"].username, tenant_id=str(tenant_a.tenant_id))
                wang_h = _login(client, username=sample.accounts["王芳"].username, tenant_id=str(tenant_a.tenant_id))

                # 校验 /session/me 的 is_tenant_admin 准确区分真实租户管理员与普通高权角色
                assert client.get("/api/v1/session/me", headers=admin_h).json()["is_tenant_admin"] is True
                assert client.get("/api/v1/session/me", headers=li_h).json()["is_tenant_admin"] is False
                assert client.get("/api/v1/session/me", headers=zhao_h).json()["is_tenant_admin"] is False

                # 李华创建 5 类私有独立资产（带私有内容哨兵串，验证治理列表绝不泄露）
                secret_col = "secret_margin_col"
                secret_report_body = "私有报告绝密正文SENTINEL_REPORT_9981"
                secret_widget_title = "私有仪表盘绝密卡片SENTINEL_WIDGET_7742"
                cols = [
                    {"index": 1, "name": "region", "kind": "dimension"},
                    {"index": 2, "name": secret_col, "kind": "measure"},
                ]
                file_ds_id = _create_csv_dataset(
                    client,
                    li_h,
                    name="李华私有独立文件集",
                    csv_text=f"region,{secret_col}\neast,100\n",
                    columns=cols,
                    policies=[
                        _policy(li_emp, ops=["read", "run", "edit", "combine", "export"]),
                        _policy(wang_emp, ops=["read", "run"]),
                    ],
                )
                # 再追加第 2 批用于测删批边界
                b2_r = client.post(
                    f"{ANALYSIS}/datasets/{file_ds_id}/batches",
                    headers=li_h,
                    json={
                        "expected_version": 1,
                        "original_filename": "b2.csv",
                        "batch_label": "批次 2",
                        "xlsx": base64.b64encode(f"region,{secret_col}\nwest,200\n".encode()).decode("ascii"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": cols,
                    },
                )
                assert b2_r.status_code == 200, b2_r.text
                file_b2_id = str(b2_r.json()["batch_id"])

                cv_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": file_ds_id}},
                        {
                            "id": "agg",
                            "type": "aggregate",
                            "config_version": 1,
                            "config": {
                                "groups": ["region"],
                                "measures": [{"column": secret_col, "op": "sum", "alias": "total_margin"}],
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
                }
                cv_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={"name": "李华私有独立画布", "definition": cv_def},
                )
                assert cv_r.status_code == 200, cv_r.text
                cv_id = str(cv_r.json()["id"])
                saved_cv_get = client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=li_h)
                assert saved_cv_get.status_code == 200, saved_cv_get.text
                saved_cv_def = saved_cv_get.json()["definition"]

                derived_r = client.post(
                    f"{ANALYSIS}/derived-datasets",
                    headers=li_h,
                    json={
                        "name": "李华私有独立派生集",
                        "canvas_id": cv_id,
                        "canvas_version": 1,
                        "node_id": "agg",
                        "port": "output",
                        "run_id": str(uuid4()),
                    },
                )
                assert derived_r.status_code == 200, derived_r.text
                derived_ds_id = str(derived_r.json()["id"])

                dash_r = client.post(
                    f"{ANALYSIS}/dashboards",
                    headers=li_h,
                    json={
                        "name": "李华私有独立仪表盘",
                        "layout": {
                            "columns": 12,
                            "widgets": [
                                {
                                    "widget_id": "w1",
                                    "title": secret_widget_title,
                                    "widget_type": "table",
                                    "canvas_id": cv_id,
                                    "node_id": "agg",
                                    "port": "output",
                                    "position": {"x": 0, "y": 0, "w": 6, "h": 4},
                                }
                            ],
                        },
                    },
                )
                assert dash_r.status_code == 200, dash_r.text
                dash_id = str(dash_r.json()["id"])

                # 给王芳显式只读分享仪表盘（验证移交后既有分享完整保留）
                assert (
                    client.put(
                        f"{ANALYSIS}/internal-shares/dashboard/{dash_id}",
                        headers=li_h,
                        json={
                            "expected_version": 1,
                            "items": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(wang_emp),
                                    "can_view": True,
                                    "can_interact": False,
                                    "can_run": False,
                                    "can_edit": False,
                                    "can_export": False,
                                    "can_reshare": False,
                                }
                            ],
                        },
                    ).status_code
                    == 200
                )

                rep_r = client.post(
                    f"{ANALYSIS}/reports",
                    headers=li_h,
                    json={
                        "title": "李华私有独立报告",
                        "mode": "dynamic",
                        "blocks": [
                            {
                                "block_id": "b1",
                                "block_type": "text",
                                "title": "绝密段落",
                                "content": secret_report_body,
                            }
                        ],
                    },
                )
                assert rep_r.status_code == 200, rep_r.text
                rep_id = str(rep_r.json()["id"])

                # === 1. 赵磊（普通 MANAGE + 自定义 ROLE_ROLE_UPDATE，非内置 tenant_admin）全部绕过路径均被阻断 ===
                z_ds_list = client.get(f"{ANALYSIS}/datasets", headers=zhao_h, params={"manage_view": True})
                assert z_ds_list.status_code == 200
                z_ds_ids = {item["id"] for item in z_ds_list.json()["items"]}
                assert file_ds_id not in z_ds_ids
                assert derived_ds_id not in z_ds_ids

                assert client.get(f"{ANALYSIS}/datasets/{file_ds_id}/batches", headers=zhao_h).status_code == 404
                assert (
                    client.post(
                        f"{ANALYSIS}/datasets/{file_ds_id}/batches",
                        headers=zhao_h,
                        json={
                            "expected_version": 2,
                            "original_filename": "evil.csv",
                            "batch_label": "越权批次",
                            "xlsx": base64.b64encode(f"region,{secret_col}\nsouth,999\n".encode()).decode("ascii"),
                            "sheet": "CSV",
                            "file_format": "csv",
                            "selected_columns": cols,
                        },
                    ).status_code
                    == 404
                )
                assert (
                    client.delete(
                        f"{ANALYSIS}/datasets/{file_ds_id}/batches/{file_b2_id}",
                        headers=zhao_h,
                        params={"version": 2},
                    ).status_code
                    == 404
                )
                # 禁止改策略给自己授权绕过
                assert client.get(f"{ANALYSIS}/datasets/{file_ds_id}/policies", headers=zhao_h).status_code == 404
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{file_ds_id}/policies",
                        headers=zhao_h,
                        json={"version": 2, "policies": [_policy(zhao_emp, ops=["read", "run", "edit", "export"])]},
                    ).status_code
                    == 404
                )
                assert (
                    client.put(
                        f"{ANALYSIS}/datasets/{derived_ds_id}/policies",
                        headers=zhao_h,
                        json={"version": 1, "policies": [_policy(zhao_emp, ops=["read", "run", "edit", "export"])]},
                    ).status_code
                    == 404
                )
                # 禁止改名/删除/刷新/看血缘
                assert (
                    client.patch(
                        f"{ANALYSIS}/datasets/{file_ds_id}",
                        headers=zhao_h,
                        json={"name": "篡改名", "version": 2},
                    ).status_code
                    == 404
                )
                assert (
                    client.delete(
                        f"{ANALYSIS}/datasets/{file_ds_id}",
                        headers=zhao_h,
                        params={"version": 2},
                    ).status_code
                    == 404
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/derived-datasets/{derived_ds_id}/refresh",
                        headers=zhao_h,
                        json={"expected_version": 1, "run_id": str(uuid4())},
                    ).status_code
                    == 404
                )
                assert client.get(f"{ANALYSIS}/datasets/{file_ds_id}/lineage", headers=zhao_h).status_code == 404
                # 禁止读取/编辑/删除/自共享/另存覆盖他人独立画布、仪表盘、报告
                assert client.get(f"{ANALYSIS}/dashboards/{dash_id}", headers=zhao_h).status_code == 404
                assert (
                    client.put(
                        f"{ANALYSIS}/dashboards/{dash_id}",
                        headers=zhao_h,
                        json={"name": "越权改仪表盘", "version": 2},
                    ).status_code
                    == 404
                )
                assert client.delete(f"{ANALYSIS}/dashboards/{dash_id}", headers=zhao_h).status_code == 404
                assert client.get(f"{ANALYSIS}/reports/{rep_id}", headers=zhao_h).status_code == 404
                assert (
                    client.put(
                        f"{ANALYSIS}/reports/{rep_id}",
                        headers=zhao_h,
                        json={"title": "越权改报告", "version": 1},
                    ).status_code
                    == 404
                )
                assert client.delete(f"{ANALYSIS}/reports/{rep_id}", headers=zhao_h).status_code == 404
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases",
                        headers=zhao_h,
                        json={"id": cv_id, "version": 1, "name": "另存覆盖画布", "definition": cv_def},
                    ).status_code
                    == 404
                )
                assert (
                    client.put(
                        f"{ANALYSIS}/internal-shares/dashboard/{dash_id}",
                        headers=zhao_h,
                        json={
                            "expected_version": 2,
                            "items": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(zhao_emp),
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                    "can_edit": True,
                                    "can_export": True,
                                    "can_reshare": True,
                                }
                            ],
                        },
                    ).status_code
                    == 404
                )

                # === 1B. 成果审核 / 规则影响 / 独立调度 / 外链管理跨入口旁路回归 ===
                # (a) 成果审核（collab_service）：未共享的普通 ANALYSIS_CANVAS_MANAGE 不可代送审、不可读审核单、不可裁决
                assert (
                    client.post(
                        f"{ANALYSIS}/reviews",
                        headers=zhao_h,
                        json={"target_kind": "report", "target_id": rep_id, "summary": "尝试越权代送审报告"},
                    ).status_code
                    == 404
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/reviews",
                        headers=zhao_h,
                        json={"target_kind": "dashboard", "target_id": dash_id, "summary": "尝试越权代送审看板"},
                    ).status_code
                    == 404
                )
                # 李华将未共享私有报告指定未获分享的赵磊作审核人必须被 422 拒绝
                assert (
                    client.post(
                        f"{ANALYSIS}/reviews",
                        headers=li_h,
                        json={
                            "target_kind": "report",
                            "target_id": rep_id,
                            "reviewer_employee_id": str(zhao_emp),
                            "summary": "尝试指定未共享审稿人",
                        },
                    ).status_code
                    == 422
                )
                li_rev = client.post(
                    f"{ANALYSIS}/reviews",
                    headers=li_h,
                    json={"target_kind": "report", "target_id": rep_id, "summary": "私有报告正式送审"},
                )
                assert li_rev.status_code == 200, li_rev.text
                li_rev_id = str(li_rev.json()["id"])
                zhao_revs = client.get(f"{ANALYSIS}/reviews", headers=zhao_h)
                assert zhao_revs.status_code == 200, zhao_revs.text
                assert all(item["id"] != li_rev_id for item in zhao_revs.json()["items"])
                assert (
                    client.post(
                        f"{ANALYSIS}/reviews/{li_rev_id}/decision",
                        headers=zhao_h,
                        json={"decision": "approved", "expected_version": 1, "decision_note": "尝试越权批准"},
                    ).status_code
                    == 404
                )
                # 取消临时审核单以保持后续洁净状态
                assert (
                    client.post(
                        f"{ANALYSIS}/reviews/{li_rev_id}/decision",
                        headers=li_h,
                        json={"decision": "cancelled", "expected_version": 1},
                    ).status_code
                    == 200
                )

                # (b) 规则影响清单（rules_service）：未共享私有报告不得暴露给普通 ANALYSIS_CANVAS_MANAGE 持有人
                rule_r = client.post(
                    f"{ANALYSIS}/rules",
                    headers=li_h,
                    json={
                        "name": "BL056口径规则",
                        "rule_kind": "value_mapping",
                        "rules": [{"source": "east", "target": "华东"}],
                    },
                )
                assert rule_r.status_code == 200, rule_r.text
                rule_id = str(rule_r.json()["id"])
                rule_cv_def = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": file_ds_id}},
                        {
                            "id": "std",
                            "type": "standardize",
                            "config_version": 1,
                            "config": {
                                "column": "region",
                                "rule_set_id": rule_id,
                                "rule_version": 1,
                                "rule_set_name": "BL056口径规则",
                                "rules": [{"kind": "exact_map", "mapping": {"east": "华东"}}],
                            },
                        },
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "src",
                            "source_port": "output",
                            "target": "std",
                            "target_port": "main",
                            "ordinal": 0,
                        }
                    ],
                }
                rule_cv_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={"name": "BL056规则画布", "definition": rule_cv_def},
                )
                assert rule_cv_r.status_code == 200, rule_cv_r.text
                rule_cv_id = str(rule_cv_r.json()["id"])
                rule_rep_r = client.post(
                    f"{ANALYSIS}/reports",
                    headers=li_h,
                    json={
                        "title": "李华私有规则影响报告SENTINEL_RULE_REP",
                        "mode": "dynamic",
                        "blocks": [
                            {
                                "block_id": "rb1",
                                "block_type": "canvas_table",
                                "title": "口径区块",
                                "canvas_id": rule_cv_id,
                                "node_id": "std",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert rule_rep_r.status_code == 200, rule_rep_r.text
                rule_rep_id = str(rule_rep_r.json()["id"])

                li_impact = client.get(f"{ANALYSIS}/rules/{rule_id}/impact", headers=li_h)
                assert li_impact.status_code == 200, li_impact.text
                assert any(r["asset_id"] == rule_rep_id for r in li_impact.json()["reports"])

                zhao_impact = client.get(f"{ANALYSIS}/rules/{rule_id}/impact", headers=zhao_h)
                assert zhao_impact.status_code == 200, zhao_impact.text
                assert all(r["asset_id"] != rule_rep_id for r in zhao_impact.json()["reports"])
                assert "SENTINEL_RULE_REP" not in zhao_impact.text

                # (c) 独立调度与派生集刷新调度（schedules_service）：不可读/改他人独立调度，亦不可绑他人私有派生集
                li_sched_r = client.post(
                    f"{ANALYSIS}/schedules",
                    headers=li_h,
                    json={
                        "name": "李华私有独立调度SENTINEL_SCHED",
                        "target_kind": "canvas_run",
                        "canvas_id": cv_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 8 * * *",
                        "timezone": "Asia/Shanghai",
                    },
                )
                assert li_sched_r.status_code == 200, li_sched_r.text
                li_sched_id = str(li_sched_r.json()["id"])
                zhao_scheds = client.get(f"{ANALYSIS}/schedules", headers=zhao_h)
                assert zhao_scheds.status_code == 200, zhao_scheds.text
                assert all(item["id"] != li_sched_id for item in zhao_scheds.json()["items"])
                assert "SENTINEL_SCHED" not in zhao_scheds.text
                assert client.get(f"{ANALYSIS}/schedules/{li_sched_id}", headers=zhao_h).status_code == 404
                assert (
                    client.post(f"{ANALYSIS}/schedules/{li_sched_id}/trigger", headers=zhao_h, json={}).status_code
                    == 404
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/schedules",
                        headers=zhao_h,
                        json={
                            "name": "尝试越权绑定他人派生集",
                            "target_kind": "derived_refresh",
                            "derived_dataset_id": derived_ds_id,
                            "trigger_kind": "cron",
                            "cron_expr": "0 9 * * *",
                            "timezone": "Asia/Shanghai",
                        },
                    ).status_code
                    == 404
                )

                # (d) 外链管理（shares_service）：开启外链后，未共享普通管理码不可见/查日志/撤销他人私有外链，
                #     真实 tenant_admin 可治理撤销
                cur_cfg = client.get("/api/v1/tenant/settings", headers=admin_h)
                assert cur_cfg.status_code == 200, cur_cfg.text
                assert (
                    client.put(
                        "/api/v1/tenant/settings",
                        headers=admin_h,
                        json={
                            "expected_version": int(cur_cfg.json()["config_version"]),
                            "changes": [{"key": ANALYSIS_EXTERNAL_SHARING_MODES_KEY, "action": "set", "value": "link"}],
                        },
                    ).status_code
                    == 200
                )
                li_link_r = client.post(
                    f"{ANALYSIS}/share-links",
                    headers=li_h,
                    json={
                        "target_kind": "dashboard",
                        "target_id": dash_id,
                        "title": "李华私有看板外链SENTINEL_LINK",
                        "expires_at": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
                    },
                )
                assert li_link_r.status_code == 200, li_link_r.text
                li_link_id = str(li_link_r.json()["item"]["id"])
                zhao_links = client.get(f"{ANALYSIS}/share-links", headers=zhao_h)
                assert zhao_links.status_code == 200, zhao_links.text
                assert all(item["id"] != li_link_id for item in zhao_links.json()["items"])
                assert "SENTINEL_LINK" not in zhao_links.text
                assert client.get(f"{ANALYSIS}/share-links/{li_link_id}/access-logs", headers=zhao_h).status_code == 404
                assert (
                    client.post(
                        f"{ANALYSIS}/share-links/{li_link_id}/revoke",
                        headers=zhao_h,
                        json={"reason": "尝试越权撤销"},
                    ).status_code
                    == 404
                )
                # 真实 tenant_admin 可查看并撤销治理该外链
                admin_links = client.get(f"{ANALYSIS}/share-links", headers=admin_h)
                assert admin_links.status_code == 200, admin_links.text
                assert any(item["id"] == li_link_id for item in admin_links.json()["items"])
                assert (
                    client.post(
                        f"{ANALYSIS}/share-links/{li_link_id}/revoke",
                        headers=admin_h,
                        json={"reason": "管理员合规撤销"},
                    ).status_code
                    == 200
                )
                # 禁止非内置 tenant_admin 访问治理清单与移交接口（即便拥有 ROLE_ROLE_UPDATE + ANALYSIS_*_MANAGE）
                assert client.get(f"{ANALYSIS}/governance/standalone-datasets", headers=zhao_h).status_code == 403
                assert client.get(f"{ANALYSIS}/governance/standalone-assets", headers=zhao_h).status_code == 403
                assert (
                    client.post(
                        f"{ANALYSIS}/governance/standalone-datasets/{file_ds_id}/transfer-owner",
                        headers=zhao_h,
                        json={
                            "target_owner_employee_id": str(zhao_emp),
                            "expected_version": 2,
                            "reason": "尝试非法接管",
                        },
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/governance/standalone-assets/dashboard/{dash_id}/transfer-owner",
                        headers=zhao_h,
                        json={
                            "target_owner_employee_id": str(zhao_emp),
                            "expected_version": 2,
                            "reason": "尝试非法接管",
                        },
                    ).status_code
                    == 403
                )

                # === 2. 真实内置 tenant_admin 即使显式拒绝 ROLE_ROLE_UPDATE，仍可治理且零私有内容外露 ===
                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        conn.execute(
                            sa.insert(EmployeeDenyRule).values(
                                id=uuid4(),
                                employee_id=admin_emp,
                                department_id=None,
                                rule_type="permission",
                                permission_code=ROLE_ROLE_UPDATE,
                            )
                        )
                        conn.execute(text("UPDATE policy_version SET version = version + 1"))
                finally:
                    eng.dispose()

                # 租户管理员未获分享也不可直接读取/修改他人私有独立资产内容
                assert client.get(f"{ANALYSIS}/reports/{rep_id}", headers=admin_h).status_code == 404
                assert client.get(f"{ANALYSIS}/dashboards/{dash_id}", headers=admin_h).status_code == 404
                assert client.get(f"{ANALYSIS}/datasets/{file_ds_id}/policies", headers=admin_h).status_code == 404

                # 治理清单可见元数据，零私有内容外露
                gov_ds = client.get(f"{ANALYSIS}/governance/standalone-datasets", headers=admin_h)
                assert gov_ds.status_code == 200, gov_ds.text
                assert secret_col not in gov_ds.text
                gov_ds_map = {item["asset_id"]: item for item in gov_ds.json()["items"]}
                assert file_ds_id in gov_ds_map
                assert gov_ds_map[file_ds_id]["asset_type"] == "file_dataset"
                assert derived_ds_id in gov_ds_map
                assert gov_ds_map[derived_ds_id]["asset_type"] == "derived_dataset"
                assert gov_ds_map[file_ds_id]["share_or_policy_count"] == 2

                gov_cv = client.get(f"{ANALYSIS}/governance/standalone-assets", headers=admin_h)
                assert gov_cv.status_code == 200, gov_cv.text
                assert secret_report_body not in gov_cv.text
                assert secret_widget_title not in gov_cv.text
                assert secret_col not in gov_cv.text
                gov_cv_map = {item["asset_id"]: item for item in gov_cv.json()["items"]}
                assert cv_id in gov_cv_map
                assert dash_id in gov_cv_map
                assert rep_id in gov_cv_map

                # === 3. 乐观锁 409、画布未发布 CRDT 改动防丢保护与干净移交原子快照/CRDT 基线 ===
                stale_tr = client.post(
                    f"{ANALYSIS}/governance/standalone-datasets/{file_ds_id}/transfer-owner",
                    headers=admin_h,
                    json={"target_owner_employee_id": str(zhao_emp), "expected_version": 999, "reason": "测试乐观锁"},
                )
                assert stale_tr.status_code == 409, stale_tr.text
                assert stale_tr.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value

                # 在画布写入一条未发布的 CRDT 协同草稿修改 -> 移交必须返回 409 unpublished_crdt_draft 且不丢草稿
                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        init_snap, init_sv, _init_draft = build_authoritative_snapshot(
                            definition=saved_cv_def,
                            parameters=[],
                            name="李华私有独立画布",
                        )
                        # 在客户端副本修改画布草稿名称（形成未发布协同改动）
                        client_doc = create_crdt_doc(client_id=42)
                        client_doc.apply_update(init_snap)
                        client_doc["meta"]["name"] = "未发布协同草稿名称"
                        raw_update = client_doc.get_update(init_sv)
                        applied = apply_client_update_clean_room(
                            current_snapshot=init_snap,
                            raw_client_update=raw_update,
                            can_author_python=False,
                            verified_ref_ids=set(),
                        )
                        assert applied.changed is True
                        conn.execute(
                            sa.insert(AnalysisCanvasCrdtDoc).values(
                                canvas_id=UUID(cv_id),
                                base_version=1,
                                epoch=1,
                                snapshot_bytes=applied.new_snapshot,
                                state_vector=applied.new_state_vector,
                                last_seq=1,
                            )
                        )
                        conn.execute(
                            sa.insert(AnalysisCanvasCrdtUpdate).values(
                                canvas_id=UUID(cv_id),
                                seq=1,
                                epoch=1,
                                author_account_id=sample.accounts["李华"].account_id,
                                author_employee_id=li_emp,
                                update_bytes=applied.clean_update,
                            )
                        )
                finally:
                    eng.dispose()

                blocked_cv_tr = client.post(
                    f"{ANALYSIS}/governance/standalone-assets/canvas/{cv_id}/transfer-owner",
                    headers=admin_h,
                    json={"target_owner_employee_id": str(zhao_emp), "expected_version": 1, "reason": "岗位移交"},
                )
                assert blocked_cv_tr.status_code == 409, blocked_cv_tr.text
                assert blocked_cv_tr.json()["detail"]["reason"] == "unpublished_crdt_draft"

                # 清理未发布协同改动使其与正式版一致 -> 干净移交成功，且原子写入 v2 版本快照并推进 CRDT base_version=2
                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        clean_snap, clean_sv, _ = build_authoritative_snapshot(
                            definition=saved_cv_def,
                            parameters=[],
                            name="李华私有独立画布",
                        )
                        conn.execute(
                            sa.update(AnalysisCanvasCrdtDoc)
                            .where(AnalysisCanvasCrdtDoc.canvas_id == UUID(cv_id))
                            .values(
                                snapshot_bytes=clean_snap,
                                state_vector=clean_sv,
                                base_version=1,
                                epoch=1,
                                last_seq=0,
                            )
                        )
                        conn.execute(
                            sa.delete(AnalysisCanvasCrdtUpdate).where(AnalysisCanvasCrdtUpdate.canvas_id == UUID(cv_id))
                        )
                finally:
                    eng.dispose()

                ok_cv_tr = client.post(
                    f"{ANALYSIS}/governance/standalone-assets/canvas/{cv_id}/transfer-owner",
                    headers=admin_h,
                    json={"target_owner_employee_id": str(zhao_emp), "expected_version": 1, "reason": "负责人转岗交接"},
                )
                assert ok_cv_tr.status_code == 200, ok_cv_tr.text
                assert ok_cv_tr.json()["version"] == 2
                assert ok_cv_tr.json()["new_owner_employee_id"] == str(zhao_emp)

                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        snap_v2 = conn.execute(
                            sa.select(AnalysisCanvasVersion.version, AnalysisCanvasVersion.note).where(
                                AnalysisCanvasVersion.canvas_id == UUID(cv_id),
                                AnalysisCanvasVersion.version == 2,
                            )
                        ).one_or_none()
                        assert snap_v2 is not None
                        assert "负责人转岗交接" in (snap_v2.note or "")

                        crdt_after = conn.execute(
                            sa.select(AnalysisCanvasCrdtDoc.base_version, AnalysisCanvasCrdtDoc.epoch).where(
                                AnalysisCanvasCrdtDoc.canvas_id == UUID(cv_id)
                            )
                        ).one()
                        assert crdt_after.base_version == 2
                        assert crdt_after.epoch == 2
                finally:
                    eng.dispose()

                # 画布移交绝不隐式转授底层未授权数据集：赵磊尚未获授 file_ds_id 策略，读取/运行该画布仍受数据集隔离约束
                assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=zhao_h).status_code == 404

                # === 4. 数据集移交保留既有策略（含原所有者与王芳）且新所有者赵磊立即获得策略维护权 ===
                ok_ds_tr = client.post(
                    f"{ANALYSIS}/governance/standalone-datasets/{file_ds_id}/transfer-owner",
                    headers=admin_h,
                    json={
                        "target_owner_employee_id": str(zhao_emp),
                        "expected_version": 2,
                        "reason": "负责人交接数据集",
                    },
                )
                assert ok_ds_tr.status_code == 200, ok_ds_tr.text
                assert ok_ds_tr.json()["version"] == 3

                # 既有策略完整保留，新所有者赵磊可立即查看并维护策略；原所有者李华失去策略维护权与删除权
                z_pols = client.get(f"{ANALYSIS}/datasets/{file_ds_id}/policies", headers=zhao_h)
                assert z_pols.status_code == 200, z_pols.text
                grantee_ids = {item["grantee_id"] for item in z_pols.json()["items"]}
                assert str(li_emp) in grantee_ids
                assert str(wang_emp) in grantee_ids

                assert client.get(f"{ANALYSIS}/datasets/{file_ds_id}/policies", headers=li_h).status_code == 403
                assert (
                    client.delete(
                        f"{ANALYSIS}/datasets/{file_ds_id}",
                        headers=li_h,
                        params={"version": 3},
                    ).status_code
                    == 403
                )

                # 仪表盘移交后保留王芳既有分享且写入 AUTHORIZATION 审计
                ok_dash_tr = client.post(
                    f"{ANALYSIS}/governance/standalone-assets/dashboard/{dash_id}/transfer-owner",
                    headers=admin_h,
                    json={"target_owner_employee_id": str(zhao_emp), "expected_version": 2, "reason": "仪表盘交接"},
                )
                assert ok_dash_tr.status_code == 200, ok_dash_tr.text
                assert client.get(f"{ANALYSIS}/dashboards/{dash_id}", headers=wang_h).status_code == 200
                assert client.get(f"{ANALYSIS}/dashboards/{dash_id}", headers=zhao_h).status_code == 200
                assert client.get(f"{ANALYSIS}/dashboards/{dash_id}", headers=li_h).status_code == 404

                eng = create_engine(tenant_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        transfer_audits = conn.execute(
                            sa.select(TenantAuditEvent.target_id, TenantAuditEvent.detail).where(
                                TenantAuditEvent.action == TenantAuditAction.ANALYSIS_ASSET_OWNERSHIP_TRANSFER.value,
                                TenantAuditEvent.outcome == "allowed",
                            )
                        ).all()
                        assert len(transfer_audits) == 3
                finally:
                    eng.dispose()
        finally:
            asyncio.run(cleanup_golden_sample(sample))
            asyncio.run(dispose_all_tenant_engines())
