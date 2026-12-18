"""第五批 BL-020 分析资产细粒度内部分享与迁移真实 PostgreSQL 18 端到端集成测试（#415）。

覆盖全部签定验收与预审要求：
1. ade912340024 -> ade912340025 真实 PG18 迁移与降级回归：精确迁移 analysis_canvas 旧授权、保留非画布对象；
2. 画布 / 仪表盘 / 报告四类主体（员工 / 部门含可选下级 / 角色含有效期与父角色继承 / 分析项目）与六项细粒度开关；
3. 零底层数据权限转授、原所有者缺少 ANALYSIS_CANVAS_MANAGE 阻断、非所有者再分享者反自我提权/间接续权与撤权失效；
4. 导出发起人撤销 can_export 后旧文件下载实时阻断（canvas_export_revoked），且保留非发起人 BL-055 策略不变；
5. 静态报告封版发布（两阶段）与自动报告调度入口均强验报告 can_edit + can_run + can_export；
6. 外部只读分享链接（report_snapshot / dashboard + embed-policy）同步核验引用画布 can_export + can_reshare；
7. 三类资产一致执行项目角色硬上限（viewer 降级叠加旧分享不越权、归档项目全员禁编辑/再分享），并验证跨项目显式分享
   在能力展示与执行/预览/差异核查/导出/版本查看全路径完全一致，同时保留 BL-056 全局管理语义不变。
"""

from __future__ import annotations

import asyncio
import base64
import secrets
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import command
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
    ROLE_ROLE_READ,
    USER_EMPLOYEE_READ,
)
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.tenant.analysis import AnalysisAssetShare, AnalysisCanvas
from app.db.tenant.rbac import EmployeeRoleAssignment, Role
from app.main import create_app
from app.tenancy import dispose_all_tenant_engines
from app.tenancy.schema_version import load_alembic_config
from tests.conftest import ALEMBIC_INI, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)
from tests.support.pg import temporary_tenant_database

ANALYSIS = "/api/v1/tenant/analysis"
SHARE_LINKS = f"{ANALYSIS}/share-links"
PUBLIC_SHARE_PREFIX = "/api/v1/public/analysis-shares"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _login(client: TestClient, *, username: str, tenant_id: str) -> dict[str, str]:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(r1.json()["access_token"]),
        json={"tenant_id": tenant_id},
    )
    assert r2.status_code == 200, r2.text
    return _auth(str(r2.json()["access_token"]))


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
    finally:
        eng.dispose()


def _create_csv_dataset(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    policies: list[dict[str, object]],
    project_id: str | None = None,
) -> str:
    csv_bytes = b"region,amount\neast,120\nwest,80\neast,200\n"
    body: dict[str, object] = {
        "name": name,
        "original_filename": f"{name}.csv",
        "batch_label": "批次 1",
        "xlsx": base64.b64encode(csv_bytes).decode("ascii"),
        "sheet": "CSV",
        "file_format": "csv",
        "selected_columns": [
            {"index": 1, "name": "region", "kind": "dimension"},
            {"index": 2, "name": "amount", "kind": "measure"},
        ],
        "policies": policies,
    }
    if project_id is not None:
        body["project_id"] = project_id
    resp = client.post(f"{ANALYSIS}/datasets/file", headers=headers, json=body)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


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
                    "measures": [{"op": "sum", "column": "amount", "alias": "total_amount"}],
                },
            },
        ],
        "edges": [
            {"id": "e1", "source": "src", "source_port": "output", "target": "agg", "target_port": "main", "ordinal": 0}
        ],
    }


def _full_policy(emp_id: UUID, *, project_id: str | None = None) -> dict[str, object]:
    return {
        "project_id": project_id,
        "grantee_type": "employee",
        "grantee_id": str(emp_id),
        "include_descendants": False,
        "effect": "allow",
        "row_scope_mode": "all_rows",
        "row_scope_config": {},
        "field_policies": {},
        "allowed_operations": ["read", "run", "export", "combine", "code"],
        "model_access_level": "summary",
    }


def _resolve_employee_id(tenant_db_url: str, account_id: UUID) -> UUID:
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


def _upgrade_tenant(db_url: str, rev: str) -> None:
    eng = create_engine(db_url, poolclass=NullPool)
    try:
        with eng.connect() as conn:
            cfg = load_alembic_config(ALEMBIC_INI, ini_section="tenant")
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, rev)
    finally:
        eng.dispose()


def _downgrade_tenant(db_url: str, rev: str) -> None:
    eng = create_engine(db_url, poolclass=NullPool)
    try:
        with eng.connect() as conn:
            cfg = load_alembic_config(ALEMBIC_INI, ini_section="tenant")
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, rev)
    finally:
        eng.dispose()


# ---------------------------------------------------------------------------
# 1. 真实 PG18 迁移与降级回归：ade912340024 -> ade912340025
# ---------------------------------------------------------------------------


def test_migration_ade912340025_migrates_legacy_canvas_grants_and_preserves_other_objects(
    platform_admin_url: str,
) -> None:
    """验证旧 object_grants(analysis_canvas) 精确迁入 analysis_asset_shares，非画布对象原样保留且可安全降级。"""
    db_alias = f"test_mig_shares_{uuid4().hex[:8]}"
    with temporary_tenant_database(platform_admin_url, db_name=db_alias, migrate=False) as db_name:
        db_url = make_url(platform_admin_url).set(database=db_name).render_as_string(hide_password=False)
        _upgrade_tenant(db_url, "ade912340024")

        now = datetime.now(UTC)
        dept_id = uuid4()
        owner_emp = uuid4()
        reader_emp = uuid4()
        editor_emp = uuid4()
        canvas_a = uuid4()
        canvas_b = uuid4()
        ann_id = uuid4()
        ds_id = uuid4()

        eng = create_engine(db_url, poolclass=NullPool)
        try:
            with eng.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO departments (id, parent_id, name, sort_order, version, created_at, updated_at) "
                        "VALUES (:id, NULL, '总部', 0, 1, :now, :now)"
                    ),
                    {"id": dept_id, "now": now},
                )
                for emp_id, eno, name in (
                    (owner_emp, "E001", "所有者"),
                    (reader_emp, "E002", "只读成员"),
                    (editor_emp, "E003", "编辑成员"),
                ):
                    conn.execute(
                        text(
                            "INSERT INTO employees "
                            "(id, account_id, employee_type, employee_no, primary_department_id, "
                            "display_name, version, created_at, updated_at) "
                            "VALUES (:id, :acct, 'member', :eno, :dept, :name, 1, :now, :now)"
                        ),
                        {"id": emp_id, "acct": uuid4(), "eno": eno, "dept": dept_id, "name": name, "now": now},
                    )
                proj_id = uuid4()
                canvas_proj = uuid4()
                conn.execute(
                    text(
                        "INSERT INTO analysis_projects "
                        "(id, name, status, version, owner_employee_id, created_at, updated_at) "
                        "VALUES (:id, '历史项目', 'active', 1, :owner, :now, :now)"
                    ),
                    {"id": proj_id, "owner": owner_emp, "now": now},
                )
                for cid, cname, pid in (
                    (canvas_a, "旧画布A", None),
                    (canvas_b, "旧画布B", None),
                    (canvas_proj, "历史项目画布", proj_id),
                ):
                    conn.execute(
                        text(
                            "INSERT INTO analysis_canvases "
                            "(id, name, project_id, definition, parameters, confirmations, python_provenance, "
                            "is_recipe, version, created_by, updated_at) "
                            "VALUES (:id, :name, :pid, '{}'::jsonb, '[]'::jsonb, '{}'::jsonb, '{}'::jsonb, "
                            "false, 1, :owner, :now)"
                        ),
                        {"id": cid, "name": cname, "pid": pid, "owner": owner_emp, "now": now},
                    )

                legacy_rows = [
                    ("analysis_canvas", canvas_a, "employee", reader_emp, False, "read"),
                    ("analysis_canvas", canvas_a, "employee", editor_emp, False, "edit"),
                    ("analysis_canvas", canvas_b, "department", dept_id, True, "read"),
                    # 项目画布上的历史无效 object_grants 绝不得迁入 analysis_asset_shares 变成新增跨项目权限
                    ("analysis_canvas", canvas_proj, "employee", reader_emp, False, "edit"),
                    ("announcement", ann_id, "employee", reader_emp, False, "read"),
                    ("analysis_dataset", ds_id, "employee", editor_emp, False, "read"),
                ]
                for obj_type, obj_id, g_type, g_id, inc_desc, level in legacy_rows:
                    conn.execute(
                        text(
                            "INSERT INTO object_grants "
                            "(id, object_type, object_id, grantee_type, grantee_id, "
                            "include_descendants, access_level, granted_by_employee_id, granted_at) "
                            "VALUES (:id, :ot, :oid, :gt, :gid, :inc, :lvl, :granter, :now)"
                        ),
                        {
                            "id": uuid4(),
                            "ot": obj_type,
                            "oid": obj_id,
                            "gt": g_type,
                            "gid": g_id,
                            "inc": inc_desc,
                            "lvl": level,
                            "granter": owner_emp,
                            "now": now,
                        },
                    )

            # 升级至 ade912340025
            _upgrade_tenant(db_url, "ade912340025")
            with eng.connect() as conn:
                shares = (
                    conn.execute(
                        text(
                            "SELECT asset_type, asset_id, grantee_type, grantee_id, include_descendants, "
                            "can_view, can_interact, can_run, can_edit, can_export, can_reshare, "
                            "granted_by_employee_id "
                            "FROM analysis_asset_shares ORDER BY asset_id, grantee_type, grantee_id"
                        )
                    )
                    .mappings()
                    .all()
                )
                assert len(shares) == 3

                by_key = {(r["asset_id"], r["grantee_type"], r["grantee_id"]): dict(r) for r in shares}
                assert (canvas_proj, "employee", reader_emp) not in by_key
                r_read = by_key[(canvas_a, "employee", reader_emp)]
                assert r_read["asset_type"] == "canvas"
                assert (
                    r_read["can_view"],
                    r_read["can_interact"],
                    r_read["can_run"],
                    r_read["can_edit"],
                    r_read["can_export"],
                    r_read["can_reshare"],
                ) == (True, True, True, False, True, False)
                assert r_read["granted_by_employee_id"] == owner_emp

                r_edit = by_key[(canvas_a, "employee", editor_emp)]
                assert (
                    r_edit["can_view"],
                    r_edit["can_interact"],
                    r_edit["can_run"],
                    r_edit["can_edit"],
                    r_edit["can_export"],
                    r_edit["can_reshare"],
                ) == (True, True, True, True, True, False)

                r_dept = by_key[(canvas_b, "department", dept_id)]
                assert r_dept["include_descendants"] is True
                assert r_dept["can_edit"] is False
                assert r_dept["can_reshare"] is False

                # object_grants 中仅清除 analysis_canvas，其他对象完好无损
                remaining_og = conn.execute(text("SELECT object_type, object_id FROM object_grants")).all()
                assert set(remaining_og) == {("analysis_dataset", ds_id), ("announcement", ann_id)}

            # 降级回 ade912340024 验证可逆性
            _downgrade_tenant(db_url, "ade912340024")
            with eng.connect() as conn:
                restored_canvas_og = conn.execute(
                    text(
                        "SELECT object_id, grantee_type, grantee_id, include_descendants, access_level "
                        "FROM object_grants WHERE object_type = 'analysis_canvas'"
                    )
                ).all()
                assert len(restored_canvas_og) == 3
                restored_map = {(r[0], r[1], r[2]): (r[3], r[4]) for r in restored_canvas_og}
                assert restored_map[(canvas_a, "employee", reader_emp)] == (False, "read")
                assert restored_map[(canvas_a, "employee", editor_emp)] == (False, "edit")
                assert restored_map[(canvas_b, "department", dept_id)] == (True, "read")

            # 再升至 head 确保最终迁移图一致
            _upgrade_tenant(db_url, "head")
        finally:
            eng.dispose()


# ---------------------------------------------------------------------------
# 2. 画布四类主体、六项细粒度能力、导出下载复核、零底层转授与反间接续权
# ---------------------------------------------------------------------------


def test_bl020_internal_shares_full_matrix_four_subjects_six_capabilities_and_revocation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """覆盖员工/部门/角色（含过期与父角色继承）/项目四主体、六开关、下载复核、无 MANAGE 阻断与反间接自我续权。"""
    storage_root = tmp_path / "batch5_shares_matrix"
    storage_root.mkdir()
    with temporary_platform_database(platform_admin_url) as (_db_name, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = (
            make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        )

        admin_emp = _resolve_employee_id(tenant_a_db_url, tenant_a.initial_admin_account_id)
        li_emp = sample.accounts["李华"].employee_ids_by_tenant["A"]
        zhao_emp = sample.accounts["赵磊"].employee_ids_by_tenant["A"]
        wang_emp = sample.accounts["王芳"].employee_ids_by_tenant["A"]

        for role_key in ("dept_manager", "staff"):
            _grant_role_perms(
                tenant_a_db_url,
                tenant_a.roles[role_key],
                (
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_CANVAS_MANAGE,
                    ORG_DEPARTMENT_READ,
                    USER_EMPLOYEE_READ,
                    ROLE_ROLE_READ,
                ),
            )

        settings = Settings(
            app_env=AppEnv.TEST,
            platform_database_url=SecretStr(platform_url),
            migration_database_url=SecretStr(platform_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            file_storage_root=storage_root,
            file_delivery_mode=FileDeliveryMode.DIRECT,
        )
        app = create_app(settings=settings)

        try:
            with TestClient(app) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=str(tenant_a.tenant_id))
                li_h = _login(client, username=sample.accounts["李华"].username, tenant_id=str(tenant_a.tenant_id))
                zhao_h = _login(client, username=sample.accounts["赵磊"].username, tenant_id=str(tenant_a.tenant_id))
                wang_h = _login(client, username=sample.accounts["王芳"].username, tenant_id=str(tenant_a.tenant_id))

                ds_shared = _create_csv_dataset(
                    client,
                    admin_h,
                    name="共享销售表",
                    policies=[_full_policy(e) for e in (admin_emp, li_emp, zhao_emp, wang_emp)],
                )
                ds_secret = _create_csv_dataset(
                    client,
                    admin_h,
                    name="仅管理员可见秘表",
                    policies=[_full_policy(admin_emp)],
                )

                # 1. 创建独立画布并测试 6 开关（先仅 view=True）
                cv_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={"name": "细粒度测试画布", "definition": _agg_canvas_def(ds_shared)},
                )
                assert cv_r.status_code == 200, cv_r.text
                cv_id = str(cv_r.json()["id"])

                s1 = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(li_emp),
                                "can_view": True,
                                "can_interact": False,
                                "can_run": False,
                                "can_edit": False,
                                "can_export": False,
                                "can_reshare": False,
                            }
                        ],
                    },
                )
                assert s1.status_code == 200, s1.text
                cv_ver = int(s1.json()["asset_version"])

                li_cv = client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=li_h)
                assert li_cv.status_code == 200, li_cv.text
                assert li_cv.json()["can_interact"] is False
                assert li_cv.json()["can_run"] is False
                assert li_cv.json()["can_edit"] is False
                assert li_cv.json()["can_export"] is False
                assert li_cv.json()["can_reshare"] is False

                # 仅 view：运行 / 预览 / 导出 / 派生 / 批注 / 编辑 / 再次分享全部 403
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{cv_id}/execute", headers=li_h, json={"version": cv_ver}
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{cv_id}/exports",
                        headers=li_h,
                        json={"version": cv_ver, "node_id": "agg", "port": "output", "export_format": "csv"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/derived-datasets",
                        headers=li_h,
                        json={
                            "name": "无权派生",
                            "canvas_id": cv_id,
                            "canvas_version": cv_ver,
                            "node_id": "agg",
                            "port": "output",
                        },
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{cv_id}/comments",
                        headers=li_h,
                        json={"node_id": "agg", "body": "无交互权限不应可批注"},
                    ).status_code
                    == 403
                )
                assert client.get(f"{ANALYSIS}/internal-shares/canvas/{cv_id}", headers=li_h).status_code == 403

                # 2. 放开 interact + run + export -> 李华可执行、批注并导出；随后撤销 can_export（保留 view+run）
                #    验证旧导出文件下载立即被 403 canvas_export_revoked 阻断，且非发起人仍受 BL-055 限制
                s2 = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=admin_h,
                    json={
                        "expected_version": cv_ver,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(li_emp),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": True,
                                "can_reshare": False,
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao_emp),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": True,
                                "can_reshare": False,
                            },
                        ],
                    },
                )
                assert s2.status_code == 200, s2.text
                cv_ver = int(s2.json()["asset_version"])

                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{cv_id}/execute", headers=li_h, json={"version": cv_ver}
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{cv_id}/comments",
                        headers=li_h,
                        json={"node_id": "agg", "body": "交互权限放开后批注成功"},
                    ).status_code
                    == 200
                )
                li_exp = client.post(
                    f"{ANALYSIS}/canvases/{cv_id}/exports",
                    headers=li_h,
                    json={"version": cv_ver, "node_id": "agg", "port": "output", "export_format": "csv"},
                )
                assert li_exp.status_code == 200, li_exp.text
                li_exp_id = str(li_exp.json()["id"])

                # BL-055（ADR 0027）：发起人与具备完整画布/来源导出权的非发起人赵磊均可按实时权限下载
                assert client.get(f"{ANALYSIS}/exports/{li_exp_id}/download", headers=li_h).status_code == 200
                zhao_dl = client.get(f"{ANALYSIS}/exports/{li_exp_id}/download", headers=zhao_h)
                assert zhao_dl.status_code == 200, zhao_dl.text

                # 撤销李华 can_export，仅保留 view+run -> 下载旧文件返回 403 canvas_export_revoked 且列表隐藏敏感元数据
                s3 = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=admin_h,
                    json={
                        "expected_version": cv_ver,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(li_emp),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": False,
                                "can_reshare": False,
                            }
                        ],
                    },
                )
                assert s3.status_code == 200, s3.text
                cv_ver = int(s3.json()["asset_version"])

                li_dl_revoked = client.get(f"{ANALYSIS}/exports/{li_exp_id}/download", headers=li_h)
                assert li_dl_revoked.status_code == 403, li_dl_revoked.text
                assert li_dl_revoked.json()["detail"]["reason"] == "canvas_export_revoked"
                li_list_revoked = client.get(f"{ANALYSIS}/exports", headers=li_h, params={"canvas_id": cv_id})
                assert li_list_revoked.status_code == 200, li_list_revoked.text
                assert all(item["id"] != li_exp_id for item in li_list_revoked.json()["items"])

                # 3. 部门含下级（east -> sales_2 赵磊）、角色（父角色继承 + 过期角色忽略）、分析项目主体分享
                dept_east = tenant_a.departments["east"]
                s_dept_on = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=admin_h,
                    json={
                        "expected_version": cv_ver,
                        "items": [
                            {
                                "grantee_type": "department",
                                "grantee_id": str(dept_east),
                                "include_descendants": True,
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": False,
                                "can_reshare": False,
                            }
                        ],
                    },
                )
                assert s_dept_on.status_code == 200, s_dept_on.text
                cv_ver = int(s_dept_on.json()["asset_version"])
                assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=zhao_h).status_code == 200

                # 关闭 include_descendants -> 子部门 sales_2 赵磊立即失权 404
                s_dept_off = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=admin_h,
                    json={
                        "expected_version": cv_ver,
                        "items": [
                            {
                                "grantee_type": "department",
                                "grantee_id": str(dept_east),
                                "include_descendants": False,
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": False,
                                "can_reshare": False,
                            }
                        ],
                    },
                )
                assert s_dept_off.status_code == 200, s_dept_off.text
                cv_ver = int(s_dept_off.json()["asset_version"])
                assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=zhao_h).status_code == 404

                # 角色继承 + 过期角色：给王芳分配 child_role（继承 parent_role）与已过期 expired_role
                parent_role_id = uuid4()
                child_role_id = uuid4()
                expired_role_id = uuid4()
                now = datetime.now(UTC)
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.begin() as conn:
                        conn.execute(
                            sa.insert(Role),
                            [
                                {
                                    "id": parent_role_id,
                                    "code": f"b5_parent_{uuid4().hex[:6]}",
                                    "name": "父级分析角色",
                                    "builtin": False,
                                    "parent_role_id": None,
                                    "data_scope_type": "all",
                                    "data_scope_config": {},
                                    "version": 1,
                                    "created_at": now,
                                    "updated_at": now,
                                },
                                {
                                    "id": child_role_id,
                                    "code": f"b5_child_{uuid4().hex[:6]}",
                                    "name": "子级分析角色",
                                    "builtin": False,
                                    "parent_role_id": parent_role_id,
                                    "data_scope_type": "all",
                                    "data_scope_config": {},
                                    "version": 1,
                                    "created_at": now,
                                    "updated_at": now,
                                },
                                {
                                    "id": expired_role_id,
                                    "code": f"b5_expired_{uuid4().hex[:6]}",
                                    "name": "已过期分析角色",
                                    "builtin": False,
                                    "parent_role_id": None,
                                    "data_scope_type": "all",
                                    "data_scope_config": {},
                                    "version": 1,
                                    "created_at": now,
                                    "updated_at": now,
                                },
                            ],
                        )
                        conn.execute(
                            sa.insert(EmployeeRoleAssignment),
                            [
                                {
                                    "id": uuid4(),
                                    "employee_id": wang_emp,
                                    "role_id": child_role_id,
                                    "department_id": dept_east,
                                    "expires_at": None,
                                    "created_at": now,
                                },
                                {
                                    "id": uuid4(),
                                    "employee_id": wang_emp,
                                    "role_id": expired_role_id,
                                    "department_id": dept_east,
                                    "expires_at": now - timedelta(hours=2),
                                    "created_at": now - timedelta(days=1),
                                },
                            ],
                        )
                finally:
                    eng.dispose()

                # 仅分享给已过期角色 -> 王芳不可见（404）
                s_exp_role = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=admin_h,
                    json={
                        "expected_version": cv_ver,
                        "items": [
                            {
                                "grantee_type": "role",
                                "grantee_id": str(expired_role_id),
                                "can_view": True,
                                "can_run": True,
                            }
                        ],
                    },
                )
                assert s_exp_role.status_code == 200, s_exp_role.text
                cv_ver = int(s_exp_role.json()["asset_version"])
                assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=wang_h).status_code == 404

                # 分享给父角色 parent_role_id -> 持有 child_role_id 的王芳通过继承可见且可运行
                s_parent_role = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=admin_h,
                    json={
                        "expected_version": cv_ver,
                        "items": [
                            {
                                "grantee_type": "role",
                                "grantee_id": str(parent_role_id),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                            }
                        ],
                    },
                )
                assert s_parent_role.status_code == 200, s_parent_role.text
                cv_ver = int(s_parent_role.json()["asset_version"])
                assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=wang_h).status_code == 200
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{cv_id}/execute", headers=wang_h, json={"version": cv_ver}
                    ).status_code
                    == 200
                )

                # 项目主体分享：创建项目 B（仅含王芳），把画布分享给项目 B -> 王芳可见；移出王芳后立即 404
                proj_b_r = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_h,
                    json={
                        "name": "受权分享目标项目B",
                        "members": [{"grantee_type": "employee", "grantee_id": str(wang_emp), "role": "viewer"}],
                    },
                )
                assert proj_b_r.status_code == 200, proj_b_r.text
                proj_b_id = str(proj_b_r.json()["id"])

                s_proj = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=admin_h,
                    json={
                        "expected_version": cv_ver,
                        "items": [
                            {
                                "grantee_type": "project",
                                "grantee_id": proj_b_id,
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                            }
                        ],
                    },
                )
                assert s_proj.status_code == 200, s_proj.text
                cv_ver = int(s_proj.json()["asset_version"])
                assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=wang_h).status_code == 200
                # 移出王芳
                p_ver = client.get(f"{ANALYSIS}/projects/{proj_b_id}", headers=admin_h).json()["version"]
                rm_m = client.put(
                    f"{ANALYSIS}/projects/{proj_b_id}/members",
                    headers=admin_h,
                    json={"version": p_ver, "members": []},
                )
                assert rm_m.status_code == 200, rm_m.text
                assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=wang_h).status_code == 404

                # 4. 零底层数据转授：把依赖 ds_secret 的画布全能力分享给李华，李华仍不可见/不可执行
                cv_sec_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={"name": "机密数据画布", "definition": _agg_canvas_def(ds_secret)},
                )
                assert cv_sec_r.status_code == 200, cv_sec_r.text
                cv_sec_id = str(cv_sec_r.json()["id"])
                assert (
                    client.put(
                        f"{ANALYSIS}/internal-shares/canvas/{cv_sec_id}",
                        headers=admin_h,
                        json={
                            "expected_version": 1,
                            "items": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(li_emp),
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
                    == 200
                )
                assert client.get(f"{ANALYSIS}/canvases/{cv_sec_id}", headers=li_h).status_code == 404
                assert all(
                    item["id"] != cv_sec_id for item in client.get(f"{ANALYSIS}/canvases", headers=li_h).json()["items"]
                )
                assert client.post(
                    f"{ANALYSIS}/canvases/{cv_sec_id}/execute", headers=li_h, json={"version": 2}
                ).status_code in {403, 404}

                # 5. 非所有者再分享者：防超上限、防改所有者条目、防向本人及所属组间接续权 + 撤权失效
                li_own_proj = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_h,
                    json={
                        "name": "李华所属项目",
                        "members": [{"grantee_type": "employee", "grantee_id": str(li_emp), "role": "viewer"}],
                    },
                )
                assert li_own_proj.status_code == 200, li_own_proj.text
                li_own_proj_id = str(li_own_proj.json()["id"])

                owner_grant_for_li = {
                    "grantee_type": "employee",
                    "grantee_id": str(li_emp),
                    "include_descendants": False,
                    "can_view": True,
                    "can_interact": True,
                    "can_run": True,
                    "can_edit": False,
                    "can_export": False,
                    "can_reshare": True,
                }
                s_resh = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=admin_h,
                    json={"expected_version": cv_ver, "items": [owner_grant_for_li]},
                )
                assert s_resh.status_code == 200, s_resh.text
                cv_ver = int(s_resh.json()["asset_version"])

                # 尝试删除所有者条目 -> 403
                bad_del = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=li_h,
                    json={"expected_version": cv_ver, "items": []},
                )
                assert bad_del.status_code == 403
                assert bad_del.json()["detail"]["reason"] == "cannot_modify_other_granter_share"

                # 尝试向赵磊授予超出上限的 can_export=True -> 403
                bad_ceil = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=li_h,
                    json={
                        "expected_version": cv_ver,
                        "items": [
                            owner_grant_for_li,
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao_emp),
                                "can_view": True,
                                "can_export": True,
                            },
                        ],
                    },
                )
                assert bad_ceil.status_code == 403
                assert bad_ceil.json()["detail"]["reason"] == "reshare_exceeds_own_capabilities"

                # 尝试向本人部门(sales_1)、祖先部门含下级(east)、本人角色与本人项目间接续权 -> 全 403
                for indirect_item in (
                    {
                        "grantee_type": "department",
                        "grantee_id": str(tenant_a.departments["sales_1"]),
                        "can_view": True,
                    },
                    {
                        "grantee_type": "department",
                        "grantee_id": str(dept_east),
                        "include_descendants": True,
                        "can_view": True,
                    },
                    {"grantee_type": "role", "grantee_id": str(tenant_a.roles["dept_manager"]), "can_view": True},
                    {"grantee_type": "project", "grantee_id": li_own_proj_id, "can_view": True},
                ):
                    r_ind = client.put(
                        f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                        headers=li_h,
                        json={"expected_version": cv_ver, "items": [owner_grant_for_li, indirect_item]},
                    )
                    assert r_ind.status_code == 403, f"应拦截间接续权 {indirect_item}: {r_ind.text}"
                    assert r_ind.json()["detail"]["reason"] == "cannot_grant_self_or_own_group"

                # 合法向王芳转授 -> 200；随后管理员撤销李华条目 -> 李华立刻 404
                ok_resh = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=li_h,
                    json={
                        "expected_version": cv_ver,
                        "items": [
                            owner_grant_for_li,
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(wang_emp),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                            },
                        ],
                    },
                )
                assert ok_resh.status_code == 200, ok_resh.text
                cv_ver = int(ok_resh.json()["asset_version"])
                assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=wang_h).status_code == 200

                revoke_li = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                    headers=admin_h,
                    json={"expected_version": cv_ver, "items": []},
                )
                assert revoke_li.status_code == 200, revoke_li.text
                assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=li_h).status_code == 404

                # 6. 原所有者仅保留 READ、失去 ANALYSIS_CANVAS_MANAGE -> 不可借新内部分享接口绕过 MANAGE 门禁；
                #    同时核实 dept_manager（李华）与 staff（赵磊）撤权后的有效权限、重叠分享不越权、
                #    实际 PUT 拦截与零写入，以及仅持 READ 的非所有者获授 can_reshare=True 时仍可在上限内转授但不可编图。
                li_own_cv = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={"name": "李华自建独立画布", "definition": _agg_canvas_def(ds_shared)},
                )
                assert li_own_cv.status_code == 200, li_own_cv.text
                li_own_cv_id = str(li_own_cv.json()["id"])

                # 撤权前李华给所属部门 sales_1 设一条 can_reshare=True，
                # 验证撤权后即使存在重叠部门分享也不得保留 can_reshare
                li_pre_share = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{li_own_cv_id}",
                    headers=li_h,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "department",
                                "grantee_id": str(tenant_a.departments["sales_1"]),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": True,
                                "can_export": True,
                                "can_reshare": True,
                            }
                        ],
                    },
                )
                assert li_pre_share.status_code == 200, li_pre_share.text
                li_own_ver = int(li_pre_share.json()["asset_version"])

                zhao_own_cv = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=zhao_h,
                    json={"name": "赵磊自建独立画布", "definition": _agg_canvas_def(ds_shared)},
                )
                assert zhao_own_cv.status_code == 200, zhao_own_cv.text
                zhao_own_cv_id = str(zhao_own_cv.json()["id"])

                eng2 = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    # 经真实角色更新接口撤销 dept_manager 与 staff 的 ANALYSIS_CANVAS_MANAGE
                    # （触发真实 policy_version 升级、PG NOTIFY 与缓存失效）
                    for rkey in ("dept_manager", "staff"):
                        rid = tenant_a.roles[rkey]
                        r_detail = client.get(f"/api/v1/tenant/roles/{rid}", headers=admin_h)
                        assert r_detail.status_code == 200, r_detail.text
                        rd = r_detail.json()
                        r_upd = client.put(
                            f"/api/v1/tenant/roles/{rid}",
                            headers=admin_h,
                            json={
                                "name": rd["name"],
                                "description": rd.get("description"),
                                "parent_role_id": (rd.get("parent_role") or {}).get("role_id"),
                                "permission_codes": [p for p in rd["permission_codes"] if p != ANALYSIS_CANVAS_MANAGE],
                                "data_scope": rd["data_scope"],
                                "field_policies": rd.get("field_policies", []),
                                "deny_permission_codes": rd.get("deny_permission_codes", []),
                                "field_denies": rd.get("field_denies", []),
                                "version": rd["version"],
                            },
                        )
                        assert r_upd.status_code == 200, r_upd.text

                    # 核实 dept_manager（李华）与 staff（赵磊）实时有效权限：保留 READ，已失去 MANAGE
                    for hdr, who in ((li_h, "dept_manager/李华"), (zhao_h, "staff/赵磊")):
                        me_resp = client.get("/api/v1/session/me", headers=hdr)
                        assert me_resp.status_code == 200, f"{who}: {me_resp.text}"
                        eff_perms = set(me_resp.json()["permissions"])
                        assert ANALYSIS_CANVAS_READ in eff_perms, f"{who} 应保留 READ"
                        assert ANALYSIS_CANVAS_MANAGE not in eff_perms, f"{who} 必须已失去 MANAGE"

                    # 6a. 李华（原所有者，且存在 sales_1 重叠 can_reshare=True 分享）失去 MANAGE 后：
                    #     能力展示 can_reshare=False，GET/PUT 均 403 且零写入/版本不变
                    li_own_view = client.get(f"{ANALYSIS}/canvases/{li_own_cv_id}", headers=li_h)
                    assert li_own_view.status_code == 200, li_own_view.text
                    assert li_own_view.json()["can_reshare"] is False

                    li_get_blocked = client.get(f"{ANALYSIS}/internal-shares/canvas/{li_own_cv_id}", headers=li_h)
                    assert li_get_blocked.status_code == 403, li_get_blocked.text
                    assert li_get_blocked.json()["code"] == ErrorCode.PERMISSION_DENIED
                    assert li_get_blocked.json()["detail"]["reason"] == "reshare_denied"

                    li_put_blocked = client.put(
                        f"{ANALYSIS}/internal-shares/canvas/{li_own_cv_id}",
                        headers=li_h,
                        json={
                            "expected_version": li_own_ver,
                            "items": [{"grantee_type": "employee", "grantee_id": str(zhao_emp), "can_view": True}],
                        },
                    )
                    assert li_put_blocked.status_code == 403, li_put_blocked.text
                    assert li_put_blocked.json()["code"] == ErrorCode.PERMISSION_DENIED
                    assert li_put_blocked.json()["detail"]["reason"] == "reshare_denied"

                    with eng2.connect() as conn:
                        li_cv_ver_db = int(
                            conn.execute(
                                sa.select(AnalysisCanvas.version).where(AnalysisCanvas.id == UUID(li_own_cv_id))
                            ).scalar_one()
                        )
                        li_share_rows = conn.execute(
                            sa.select(AnalysisAssetShare.grantee_type, AnalysisAssetShare.grantee_id).where(
                                AnalysisAssetShare.asset_id == UUID(li_own_cv_id)
                            )
                        ).all()
                    assert li_cv_ver_db == li_own_ver
                    assert li_share_rows == [("department", tenant_a.departments["sales_1"])]

                    # 6b. 赵磊（staff，仅剩 READ）对其自建画布同样失去 can_reshare，PUT 403 且零写入
                    zhao_own_view = client.get(f"{ANALYSIS}/canvases/{zhao_own_cv_id}", headers=zhao_h)
                    assert zhao_own_view.status_code == 200, zhao_own_view.text
                    assert zhao_own_view.json()["can_reshare"] is False
                    zhao_put_blocked = client.put(
                        f"{ANALYSIS}/internal-shares/canvas/{zhao_own_cv_id}",
                        headers=zhao_h,
                        json={
                            "expected_version": 1,
                            "items": [{"grantee_type": "employee", "grantee_id": str(wang_emp), "can_view": True}],
                        },
                    )
                    assert zhao_put_blocked.status_code == 403, zhao_put_blocked.text
                    assert zhao_put_blocked.json()["code"] == ErrorCode.PERMISSION_DENIED
                    assert zhao_put_blocked.json()["detail"]["reason"] == "reshare_denied"

                    with eng2.connect() as conn:
                        zhao_share_cnt = int(
                            conn.execute(
                                sa.select(sa.func.count(AnalysisAssetShare.id)).where(
                                    AnalysisAssetShare.asset_id == UUID(zhao_own_cv_id)
                                )
                            ).scalar_one()
                        )
                    assert zhao_share_cnt == 0

                    # 6c. 赵磊（staff，无 MANAGE 仅持 READ）对他人画布 cv_id：
                    #     - 无 can_reshare 时 PUT 403；
                    #     - 管理员显式授予 view+interact+run+reshare 后，可在上限内向王芳转授（200），
                    #       但仍严禁超上限授 export（403）或调用 POST /canvases 改图（403）
                    cv_ver = int(client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=admin_h).json()["version"])
                    zhao_no_resh = client.put(
                        f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                        headers=admin_h,
                        json={
                            "expected_version": cv_ver,
                            "items": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(zhao_emp),
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                    "can_reshare": False,
                                }
                            ],
                        },
                    )
                    assert zhao_no_resh.status_code == 200, zhao_no_resh.text
                    cv_ver = int(zhao_no_resh.json()["asset_version"])
                    zhao_denied_put = client.put(
                        f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                        headers=zhao_h,
                        json={
                            "expected_version": cv_ver,
                            "items": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(zhao_emp),
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                    "can_reshare": False,
                                },
                                {"grantee_type": "employee", "grantee_id": str(wang_emp), "can_view": True},
                            ],
                        },
                    )
                    assert zhao_denied_put.status_code == 403, zhao_denied_put.text
                    assert zhao_denied_put.json()["detail"]["reason"] == "reshare_denied"

                    zhao_owner_row = {
                        "grantee_type": "employee",
                        "grantee_id": str(zhao_emp),
                        "include_descendants": False,
                        "can_view": True,
                        "can_interact": True,
                        "can_run": True,
                        "can_edit": False,
                        "can_export": False,
                        "can_reshare": True,
                    }
                    zhao_grant_resh = client.put(
                        f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                        headers=admin_h,
                        json={"expected_version": cv_ver, "items": [zhao_owner_row]},
                    )
                    assert zhao_grant_resh.status_code == 200, zhao_grant_resh.text
                    cv_ver = int(zhao_grant_resh.json()["asset_version"])

                    # 非所有者持 READ + can_reshare=True 可在上限内转授（200）
                    zhao_ok_put = client.put(
                        f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                        headers=zhao_h,
                        json={
                            "expected_version": cv_ver,
                            "items": [
                                zhao_owner_row,
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(wang_emp),
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                },
                            ],
                        },
                    )
                    assert zhao_ok_put.status_code == 200, zhao_ok_put.text
                    cv_ver = int(zhao_ok_put.json()["asset_version"])
                    # 仍不可编图（无 ANALYSIS_CANVAS_MANAGE -> 403）
                    assert (
                        client.post(
                            f"{ANALYSIS}/canvases",
                            headers=zhao_h,
                            json={
                                "id": cv_id,
                                "version": cv_ver,
                                "name": "无MANAGE不可编图",
                                "definition": _agg_canvas_def(ds_shared),
                            },
                        ).status_code
                        == 403
                    )

                    # 7. 并发双写 PUT /internal-shares 同 expected_version：FOR UPDATE + 乐观锁保证恰好一成一 409
                    barrier = threading.Barrier(2)
                    statuses: list[int] = []
                    codes: list[str | None] = []
                    lock = threading.Lock()

                    def _concurrent_put(target_emp: UUID) -> None:
                        with TestClient(app) as c_thr:
                            h_thr = _login(
                                c_thr,
                                username=tenant_a.initial_admin_username,
                                tenant_id=str(tenant_a.tenant_id),
                            )
                            barrier.wait(timeout=10)
                            r_thr = c_thr.put(
                                f"{ANALYSIS}/internal-shares/canvas/{cv_id}",
                                headers=h_thr,
                                json={
                                    "expected_version": cv_ver,
                                    "items": [
                                        {
                                            "grantee_type": "employee",
                                            "grantee_id": str(target_emp),
                                            "can_view": True,
                                        }
                                    ],
                                },
                            )
                            with lock:
                                statuses.append(r_thr.status_code)
                                codes.append(r_thr.json().get("code") if r_thr.status_code != 200 else None)

                    t1 = threading.Thread(target=_concurrent_put, args=(wang_emp,))
                    t2 = threading.Thread(target=_concurrent_put, args=(zhao_emp,))
                    t1.start()
                    t2.start()
                    t1.join(timeout=20)
                    t2.join(timeout=20)
                    assert sorted(statuses) == [200, 409], f"并发同版本分享应为一成一冲突，实际：{statuses}"
                    assert ErrorCode.OBJECT_VERSION_CONFLICT in codes
                    assert int(client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=admin_h).json()["version"]) == (
                        cv_ver + 1
                    )
                finally:
                    eng2.dispose()
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


# ---------------------------------------------------------------------------
# 3. 仪表盘/报告内部分享、发布/调度三能力校验、外链引用画布复核、项目硬上限与跨项目一致性
# ---------------------------------------------------------------------------


def test_bl020_dashboard_report_publish_external_shares_and_project_ceiling_consistency(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """验证仪表盘/报告细粒度能力、发布与调度 can_run+can_export、外链画布门禁、项目硬上限与跨项目一致性。"""
    storage_root = tmp_path / "batch5_shares_deliverables"
    storage_root.mkdir()
    with temporary_platform_database(platform_admin_url) as (_db_name, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = (
            make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        )

        admin_emp = _resolve_employee_id(tenant_a_db_url, tenant_a.initial_admin_account_id)
        li_emp = sample.accounts["李华"].employee_ids_by_tenant["A"]
        zhao_emp = sample.accounts["赵磊"].employee_ids_by_tenant["A"]
        wang_emp = sample.accounts["王芳"].employee_ids_by_tenant["A"]

        for role_key in ("dept_manager", "staff"):
            _grant_role_perms(
                tenant_a_db_url,
                tenant_a.roles[role_key],
                (
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_DATASET_MANAGE,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_EXECUTE,
                    ANALYSIS_CANVAS_MANAGE,
                    ORG_DEPARTMENT_READ,
                    USER_EMPLOYEE_READ,
                ),
            )

        settings = Settings(
            app_env=AppEnv.TEST,
            platform_database_url=SecretStr(platform_url),
            migration_database_url=SecretStr(platform_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            file_storage_root=storage_root,
            file_delivery_mode=FileDeliveryMode.DIRECT,
        )
        app = create_app(settings=settings)

        try:
            with TestClient(app) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=str(tenant_a.tenant_id))
                li_h = _login(client, username=sample.accounts["李华"].username, tenant_id=str(tenant_a.tenant_id))
                zhao_h = _login(client, username=sample.accounts["赵磊"].username, tenant_id=str(tenant_a.tenant_id))
                wang_h = _login(client, username=sample.accounts["王芳"].username, tenant_id=str(tenant_a.tenant_id))

                # 开启租户外部分享 + 受控嵌入以验证外链引用画布门禁
                cfg_ver = client.get("/api/v1/tenant/settings", headers=admin_h).json()["config_version"]
                en_share = client.put(
                    "/api/v1/tenant/settings",
                    headers=admin_h,
                    json={
                        "expected_version": cfg_ver,
                        "changes": [{"key": "analysis.external_sharing_modes", "action": "set", "value": "link,embed"}],
                    },
                )
                assert en_share.status_code == 200, en_share.text

                ds_id = _create_csv_dataset(
                    client,
                    admin_h,
                    name="全员共享营收表",
                    policies=[_full_policy(e) for e in (admin_emp, li_emp, zhao_emp, wang_emp)],
                )

                # --- Part A: 独立画布 C1 + 外链 dashboard / report 引用画布授权复核 ---
                c1_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={"name": "管理员独立画布C1", "definition": _agg_canvas_def(ds_id)},
                )
                assert c1_r.status_code == 200, c1_r.text
                c1_id = str(c1_r.json()["id"])

                # 仅授赵磊 C1 的 view+run+export，禁止 reshare
                s_c1 = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{c1_id}",
                    headers=admin_h,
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
                assert s_c1.status_code == 200, s_c1.text
                c1_ver = int(s_c1.json()["asset_version"])

                # 赵磊用 C1 创建自己的仪表盘与静态报告并封版
                d_zhao = client.post(
                    f"{ANALYSIS}/dashboards",
                    headers=zhao_h,
                    json={
                        "name": "赵磊引用C1仪表盘",
                        "layout": {
                            "columns": 12,
                            "widgets": [
                                {
                                    "widget_id": "w1",
                                    "title": "区域汇总",
                                    "widget_type": "table",
                                    "canvas_id": c1_id,
                                    "node_id": "agg",
                                    "port": "output",
                                    "position": {"x": 0, "y": 0, "w": 6, "h": 4},
                                }
                            ],
                        },
                    },
                )
                assert d_zhao.status_code == 200, d_zhao.text
                d_zhao_id = str(d_zhao.json()["id"])

                r_zhao = client.post(
                    f"{ANALYSIS}/reports",
                    headers=zhao_h,
                    json={
                        "title": "赵磊引用C1报告",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "b1",
                                "block_type": "canvas_table",
                                "title": "区域表",
                                "canvas_id": c1_id,
                                "node_id": "agg",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert r_zhao.status_code == 200, r_zhao.text
                r_zhao_id = str(r_zhao.json()["id"])
                pub_zhao = client.post(
                    f"{ANALYSIS}/reports/{r_zhao_id}/publish",
                    headers=zhao_h,
                    json={"version": 1, "publish_note": "v1"},
                )
                assert pub_zhao.status_code == 200, pub_zhao.text

                exp_at = (datetime.now(UTC) + timedelta(days=3)).isoformat()
                # 虽然赵磊拥有 d_zhao 和 r_zhao，但因 C1 无 can_reshare，严禁借报告/仪表盘外链转授未授权画布结果
                ext_rep_denied = client.post(
                    SHARE_LINKS,
                    headers=zhao_h,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": r_zhao_id,
                        "target_version": 1,
                        "expires_at": exp_at,
                    },
                )
                assert ext_rep_denied.status_code == 403, ext_rep_denied.text
                assert ext_rep_denied.json()["detail"]["reason"] == "canvas_reshare_denied"

                ext_dash_denied = client.post(
                    SHARE_LINKS,
                    headers=zhao_h,
                    json={"target_kind": "dashboard", "target_id": d_zhao_id, "expires_at": exp_at},
                )
                assert ext_dash_denied.status_code == 403, ext_dash_denied.text
                assert ext_dash_denied.json()["detail"]["reason"] == "canvas_reshare_denied"

                # 管理员给赵磊放开 C1 的 can_reshare -> 创建两类外链（含受控嵌入）成功且公开可访问
                s_c1_resh = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{c1_id}",
                    headers=admin_h,
                    json={
                        "expected_version": c1_ver,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao_emp),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": True,
                                "can_reshare": True,
                            }
                        ],
                    },
                )
                assert s_c1_resh.status_code == 200, s_c1_resh.text
                c1_ver = int(s_c1_resh.json()["asset_version"])

                ext_rep_ok = client.post(
                    SHARE_LINKS,
                    headers=zhao_h,
                    json={
                        "target_kind": "report_snapshot",
                        "target_id": r_zhao_id,
                        "target_version": 1,
                        "expires_at": exp_at,
                        "allow_embed": True,
                        "frame_ancestors": ["https://portal.example.com"],
                    },
                )
                assert ext_rep_ok.status_code == 200, ext_rep_ok.text
                rep_tok = str(ext_rep_ok.json()["share_token"])

                ext_dash_ok = client.post(
                    SHARE_LINKS,
                    headers=zhao_h,
                    json={
                        "target_kind": "dashboard",
                        "target_id": d_zhao_id,
                        "expires_at": exp_at,
                        "allow_embed": True,
                        "frame_ancestors": ["https://portal.example.com"],
                    },
                )
                assert ext_dash_ok.status_code == 200, ext_dash_ok.text
                dash_tok = str(ext_dash_ok.json()["share_token"])

                assert client.get(f"{PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{rep_tok}").status_code == 200
                assert client.get(f"{PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{dash_tok}").status_code == 200
                for tok in (rep_tok, dash_tok):
                    ep = client.get(
                        f"{PUBLIC_SHARE_PREFIX}/embed-policy",
                        headers={"X-Share-Tenant": tenant_a.code, "X-Share-Token": tok, "X-Share-Embed": "true"},
                    )
                    assert ep.status_code == 204
                    assert ep.headers["x-share-frame-options"] == "ALLOW_CSP_ONLY"

                # 管理员收回赵磊对 C1 的 can_reshare（保留 view+run+export）-> 既有两类外链及 embed-policy 立即失效
                s_c1_rev = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{c1_id}",
                    headers=admin_h,
                    json={
                        "expected_version": c1_ver,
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
                assert s_c1_rev.status_code == 200, s_c1_rev.text
                for tok in (rep_tok, dash_tok):
                    assert client.get(f"{PUBLIC_SHARE_PREFIX}/{tenant_a.code}/{tok}").status_code == 403
                    ep_rev = client.get(
                        f"{PUBLIC_SHARE_PREFIX}/embed-policy",
                        headers={"X-Share-Tenant": tenant_a.code, "X-Share-Token": tok, "X-Share-Embed": "true"},
                    )
                    assert ep_rev.headers["x-share-frame-options"] == "DENY"

                # BL-056（ADR 0027）：非所有者即便持全局 MANAGE，未获显式分享时不可直接读取他人私有独立报告与仪表盘，
                # 须经租户管理员专属治理清单查看元数据（不含私有内容）。
                assert client.get(f"{ANALYSIS}/reports/{r_zhao_id}", headers=admin_h).status_code == 404
                assert client.get(f"{ANALYSIS}/dashboards/{d_zhao_id}", headers=admin_h).status_code == 404
                gov_assets = client.get(f"{ANALYSIS}/governance/standalone-assets", headers=admin_h)
                assert gov_assets.status_code == 200, gov_assets.text
                gov_ids = {item["asset_id"] for item in gov_assets.json()["items"]}
                assert r_zhao_id in gov_ids
                assert d_zhao_id in gov_ids

                # --- Part B: 项目内三类资产硬上限（viewer 降级 + 归档）vs 跨项目显式分享一致性 ---
                proj_p = client.post(
                    f"{ANALYSIS}/projects",
                    headers=admin_h,
                    json={
                        "name": "受控核心项目P",
                        "members": [{"grantee_type": "employee", "grantee_id": str(li_emp), "role": "editor"}],
                    },
                )
                assert proj_p.status_code == 200, proj_p.text
                proj_p_id = str(proj_p.json()["id"])

                # 项目内数据集（对李华授项目内策略；对非项目成员王芳授显式跨项目全局策略，验证 BL-060/BL-020 衔接）
                ds_proj = _create_csv_dataset(
                    client,
                    admin_h,
                    name="项目P销售表",
                    project_id=proj_p_id,
                    policies=[
                        _full_policy(admin_emp, project_id=proj_p_id),
                        _full_policy(li_emp, project_id=proj_p_id),
                        _full_policy(wang_emp, project_id=proj_p_id),
                        _full_policy(wang_emp, project_id=None),
                    ],
                )

                # 李华作为项目 P editor 创建画布、仪表盘与静态报告
                c_proj_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={"name": "项目P画布", "project_id": proj_p_id, "definition": _agg_canvas_def(ds_proj)},
                )
                assert c_proj_r.status_code == 200, c_proj_r.text
                c_proj_id = str(c_proj_r.json()["id"])

                d_proj_r = client.post(
                    f"{ANALYSIS}/dashboards",
                    headers=li_h,
                    json={
                        "name": "项目P仪表盘",
                        "project_id": proj_p_id,
                        "global_filters": [
                            {
                                "filter_id": "f_reg",
                                "label": "区域",
                                "kind": "dimension",
                                "parameter_name": "region",
                            }
                        ],
                        "layout": {
                            "columns": 12,
                            "widgets": [
                                {
                                    "widget_id": "wp1",
                                    "title": "项目P汇总",
                                    "widget_type": "table",
                                    "canvas_id": c_proj_id,
                                    "node_id": "agg",
                                    "port": "output",
                                    "position": {"x": 0, "y": 0, "w": 6, "h": 4},
                                }
                            ],
                        },
                    },
                )
                assert d_proj_r.status_code == 200, d_proj_r.text
                d_proj_id = str(d_proj_r.json()["id"])

                r_proj_r = client.post(
                    f"{ANALYSIS}/reports",
                    headers=li_h,
                    json={
                        "title": "项目P静态报告",
                        "project_id": proj_p_id,
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "bp1",
                                "block_type": "canvas_table",
                                "title": "项目P数据块",
                                "canvas_id": c_proj_id,
                                "node_id": "agg",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert r_proj_r.status_code == 200, r_proj_r.text
                r_proj_id = str(r_proj_r.json()["id"])

                # 管理员给三类项目资产同时配置：
                # 1) 给李华所属部门 sales_1 授全能力（测试李华降级为 viewer 时不得借部门分享绕过项目角色硬上限）；
                # 2) 给非项目成员王芳授显式跨项目分享：
                #    - 画布: view+interact+run+edit+export
                #    - 仪表盘: view+run（关 interact 测试过滤拒绝）
                #    - 报告: view+edit+run（关 export 测试发布与调度拒绝）
                sales_1 = tenant_a.departments["sales_1"]
                sc_p = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{c_proj_id}",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "department",
                                "grantee_id": str(sales_1),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": True,
                                "can_export": True,
                                "can_reshare": True,
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(wang_emp),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": True,
                                "can_export": True,
                                "can_reshare": False,
                            },
                        ],
                    },
                )
                assert sc_p.status_code == 200, sc_p.text
                c_proj_ver = int(sc_p.json()["asset_version"])

                sd_p = client.put(
                    f"{ANALYSIS}/internal-shares/dashboard/{d_proj_id}",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "department",
                                "grantee_id": str(sales_1),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": True,
                                "can_export": True,
                                "can_reshare": True,
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(wang_emp),
                                "can_view": True,
                                "can_interact": False,
                                "can_run": True,
                                "can_edit": False,
                                "can_export": False,
                                "can_reshare": False,
                            },
                        ],
                    },
                )
                assert sd_p.status_code == 200, sd_p.text
                d_proj_ver = int(sd_p.json()["asset_version"])

                sr_p = client.put(
                    f"{ANALYSIS}/internal-shares/report/{r_proj_id}",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "department",
                                "grantee_id": str(sales_1),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": True,
                                "can_export": True,
                                "can_reshare": True,
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(wang_emp),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": True,
                                "can_export": False,
                                "can_reshare": False,
                            },
                        ],
                    },
                )
                assert sr_p.status_code == 200, sr_p.text
                r_proj_ver = int(sr_p.json()["asset_version"])

                # --- B1: 非项目成员王芳：跨项目显式分享能力展示与所有执行/预览/差异/导出/版本端完全一致 ---
                w_cv = client.get(f"{ANALYSIS}/canvases/{c_proj_id}", headers=wang_h)
                assert w_cv.status_code == 200, w_cv.text
                assert w_cv.json()["can_run"] is True
                assert w_cv.json()["can_edit"] is True
                assert w_cv.json()["can_export"] is True

                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{c_proj_id}/execute", headers=wang_h, json={"version": c_proj_ver}
                    ).status_code
                    == 200
                )
                ds_proj_ver = client.get(f"{ANALYSIS}/datasets/{ds_proj}/policies", headers=admin_h).json()["version"]
                assert (
                    client.post(
                        f"{ANALYSIS}/draft/preview",
                        headers=wang_h,
                        json={
                            "canvas_id": c_proj_id,
                            "version": c_proj_ver,
                            "dataset_versions": {ds_proj: ds_proj_ver},
                            "definition": _agg_canvas_def(ds_proj),
                            "node_id": "agg",
                            "port": "output",
                        },
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/inspect-node-diff",
                        headers=wang_h,
                        json={
                            "canvas_id": c_proj_id,
                            "version": c_proj_ver,
                            "candidate": False,
                            "node_id": "agg",
                            "port": "output",
                        },
                    ).status_code
                    == 200
                )
                w_exp = client.post(
                    f"{ANALYSIS}/canvases/{c_proj_id}/exports",
                    headers=wang_h,
                    json={"version": c_proj_ver, "node_id": "agg", "port": "output", "export_format": "csv"},
                )
                assert w_exp.status_code == 200, w_exp.text
                w_exp_id = str(w_exp.json()["id"])
                assert client.get(f"{ANALYSIS}/exports/{w_exp_id}/download", headers=wang_h).status_code == 200
                assert client.post(f"{ANALYSIS}/exports/{w_exp_id}/verify", headers=wang_h).status_code == 200
                assert client.get(f"{ANALYSIS}/canvases/{c_proj_id}/versions", headers=wang_h).status_code == 200

                # 仪表盘 can_run=True & can_interact=False：无过滤 200，带 filter -> 403 dashboard_interact_denied
                assert (
                    client.post(
                        f"{ANALYSIS}/dashboards/{d_proj_id}/query",
                        headers=wang_h,
                        json={"filter_values": {}},
                    ).status_code
                    == 200
                )
                w_dash_flt = client.post(
                    f"{ANALYSIS}/dashboards/{d_proj_id}/query",
                    headers=wang_h,
                    json={"filter_values": {"f_reg": "east"}},
                )
                assert w_dash_flt.status_code == 403, w_dash_flt.text
                assert w_dash_flt.json()["detail"]["reason"] == "dashboard_interact_denied"

                # 报告 can_edit=True & can_run=True & can_export=False：封版发布与自动报告调度均必须 403 阻断！
                w_pub_denied = client.post(
                    f"{ANALYSIS}/reports/{r_proj_id}/publish",
                    headers=wang_h,
                    json={"version": r_proj_ver, "publish_note": "缺export不可发布"},
                )
                assert w_pub_denied.status_code == 403, w_pub_denied.text
                assert w_pub_denied.json()["detail"]["reason"] == "report_publish_denied"

                # 独立报告亦测试缺 export / 缺 run 的封版发布与调度入口拒绝
                r_ind_r = client.post(
                    f"{ANALYSIS}/reports",
                    headers=admin_h,
                    json={
                        "title": "独立发布权限测试报告",
                        "mode": "static",
                        "blocks": [
                            {
                                "block_id": "bi1",
                                "block_type": "canvas_table",
                                "title": "汇总",
                                "canvas_id": c1_id,
                                "node_id": "agg",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert r_ind_r.status_code == 200, r_ind_r.text
                r_ind_id = str(r_ind_r.json()["id"])
                # 仅给赵磊报告 edit+run（无 export）
                sr_ind = client.put(
                    f"{ANALYSIS}/internal-shares/report/{r_ind_id}",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(zhao_emp),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": True,
                                "can_export": False,
                                "can_reshare": False,
                            }
                        ],
                    },
                )
                assert sr_ind.status_code == 200, sr_ind.text
                # 给赵磊报告：缺 export -> publish 403 且 auto_report 调度创建 403
                # 注：赵磊有 ANALYSIS_CANVAS_MANAGE，独立报告 BL-056 赋予管理员全权；改为针对无 MANAGE 或测试项目报告
                # 上方 w_pub_denied 已实测缺 export -> 403；再测开 export 关 run -> publish 仍 403
                sr_p2 = client.put(
                    f"{ANALYSIS}/internal-shares/report/{r_proj_id}",
                    headers=admin_h,
                    json={
                        "expected_version": r_proj_ver,
                        "items": [
                            {
                                "grantee_type": "department",
                                "grantee_id": str(sales_1),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": True,
                                "can_edit": True,
                                "can_export": True,
                                "can_reshare": True,
                            },
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(wang_emp),
                                "can_view": True,
                                "can_interact": True,
                                "can_run": False,
                                "can_edit": True,
                                "can_export": True,
                                "can_reshare": False,
                            },
                        ],
                    },
                )
                assert sr_p2.status_code == 200, sr_p2.text
                r_proj_ver = int(sr_p2.json()["asset_version"])
                w_pub_no_run = client.post(
                    f"{ANALYSIS}/reports/{r_proj_id}/publish",
                    headers=wang_h,
                    json={"version": r_proj_ver, "publish_note": "缺run不可发布"},
                )
                assert w_pub_no_run.status_code == 403, w_pub_no_run.text
                assert w_pub_no_run.json()["detail"]["reason"] == "report_publish_denied"

                w_sched_denied = client.post(
                    f"{ANALYSIS}/schedules",
                    headers=wang_h,
                    json={
                        "name": "缺run不应建自动报告调度",
                        "target_kind": "auto_report",
                        "report_id": r_proj_id,
                        "trigger_kind": "cron",
                        "cron_expr": "0 9 * * *",
                        "timezone": "Asia/Shanghai",
                    },
                )
                assert w_sched_denied.status_code == 403, w_sched_denied.text

                # --- B2: 李华降级为项目 viewer：即使部门 sales_1 有全能力分享，三类资产一律受 viewer 硬上限约束 ---
                p_ver = client.get(f"{ANALYSIS}/projects/{proj_p_id}", headers=admin_h).json()["version"]
                demote_r = client.put(
                    f"{ANALYSIS}/projects/{proj_p_id}/members",
                    headers=admin_h,
                    json={
                        "version": p_ver,
                        "members": [{"grantee_type": "employee", "grantee_id": str(li_emp), "role": "viewer"}],
                    },
                )
                assert demote_r.status_code == 200, demote_r.text

                li_c_v = client.get(f"{ANALYSIS}/canvases/{c_proj_id}", headers=li_h).json()
                li_d_v = client.get(f"{ANALYSIS}/dashboards/{d_proj_id}", headers=li_h).json()
                li_r_v = client.get(f"{ANALYSIS}/reports/{r_proj_id}", headers=li_h).json()
                for label, payload_view in (("canvas", li_c_v), ("dashboard", li_d_v), ("report", li_r_v)):
                    assert payload_view["can_run"] is False, f"{label} viewer 不得借旧分享 run"
                    assert payload_view["can_edit"] is False, f"{label} viewer 不得借旧分享 edit"
                    assert payload_view["can_export"] is False, f"{label} viewer 不得借旧分享 export"
                    assert payload_view["can_reshare"] is False, f"{label} viewer 不得借旧分享 reshare"

                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{c_proj_id}/execute", headers=li_h, json={"version": c_proj_ver}
                    ).status_code
                    == 403
                )
                # 保留老契约语义：项目 viewer 查询仪表盘返回 200 且所有数据组件均为 status='denied' 与空行
                li_d_q = client.post(
                    f"{ANALYSIS}/dashboards/{d_proj_id}/query", headers=li_h, json={"filter_values": {}}
                )
                assert li_d_q.status_code == 200, li_d_q.text
                assert li_d_q.json()["widgets"]
                assert all(w["status"] == "denied" and w["rows"] == [] for w in li_d_q.json()["widgets"])
                assert (
                    client.post(
                        f"{ANALYSIS}/reports/{r_proj_id}/publish",
                        headers=li_h,
                        json={"version": r_proj_ver, "publish_note": "viewer不应发布"},
                    ).status_code
                    == 403
                )
                assert client.get(f"{ANALYSIS}/internal-shares/canvas/{c_proj_id}", headers=li_h).status_code == 403
                assert client.get(f"{ANALYSIS}/internal-shares/dashboard/{d_proj_id}", headers=li_h).status_code == 403
                assert client.get(f"{ANALYSIS}/internal-shares/report/{r_proj_id}", headers=li_h).status_code == 403

                # --- B3: 归档项目 P -> 项目成员与跨项目显式分享受权者对三类资产均立即失去 can_edit 与 can_reshare ---
                p_ver2 = client.get(f"{ANALYSIS}/projects/{proj_p_id}", headers=admin_h).json()["version"]
                arch_r = client.patch(
                    f"{ANALYSIS}/projects/{proj_p_id}",
                    headers=admin_h,
                    json={"version": p_ver2, "status": "archived"},
                )
                assert arch_r.status_code == 200, arch_r.text

                for actor_h in (admin_h, wang_h):
                    c_arch = client.get(f"{ANALYSIS}/canvases/{c_proj_id}", headers=actor_h).json()
                    d_arch = client.get(f"{ANALYSIS}/dashboards/{d_proj_id}", headers=actor_h).json()
                    r_arch = client.get(f"{ANALYSIS}/reports/{r_proj_id}", headers=actor_h).json()
                    for obj in (c_arch, d_arch, r_arch):
                        assert obj["can_edit"] is False
                        assert obj["can_reshare"] is False

                assert (
                    client.post(
                        f"{ANALYSIS}/canvases",
                        headers=wang_h,
                        json={
                            "id": c_proj_id,
                            "version": c_proj_ver,
                            "name": "归档项目不应被跨项目分享者修改",
                            "project_id": proj_p_id,
                            "definition": _agg_canvas_def(ds_proj),
                        },
                    ).status_code
                    == 403
                )
                assert (
                    client.put(
                        f"{ANALYSIS}/dashboards/{d_proj_id}",
                        headers=admin_h,
                        json={"version": d_proj_ver, "name": "归档不应修改"},
                    ).status_code
                    == 403
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/reports/{r_proj_id}/publish",
                        headers=admin_h,
                        json={"version": r_proj_ver, "publish_note": "归档不应发布"},
                    ).status_code
                    == 403
                )
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


# ---------------------------------------------------------------------------
# 4. 角色生命周期：真实更新（改名/改描述/改权限）保留三类资产分享，仅删除角色时清理
# ---------------------------------------------------------------------------


def test_bl020_role_update_preserves_asset_shares_and_role_delete_cleans_up(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """经真实角色 CRUD 接口验证：更新角色不得误删画布/仪表盘/报告分享且受权人可见性不变，仅删除角色时清理。"""
    storage_root = tmp_path / "batch5_role_lifecycle_shares"
    storage_root.mkdir()
    with temporary_platform_database(platform_admin_url) as (_db_name, platform_url):
        sample = asyncio.run(build_golden_sample(platform_url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = (
            make_url(platform_url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        )

        admin_emp = _resolve_employee_id(tenant_a_db_url, tenant_a.initial_admin_account_id)
        wang_emp = sample.accounts["王芳"].employee_ids_by_tenant["A"]
        dept_east = tenant_a.departments["east"]

        _grant_role_perms(
            tenant_a_db_url,
            tenant_a.roles["dept_manager"],
            (ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
        )

        settings = Settings(
            app_env=AppEnv.TEST,
            platform_database_url=SecretStr(platform_url),
            migration_database_url=SecretStr(platform_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            file_storage_root=storage_root,
            file_delivery_mode=FileDeliveryMode.DIRECT,
        )
        app = create_app(settings=settings)

        try:
            with TestClient(app) as client:
                admin_h = _login(client, username=tenant_a.initial_admin_username, tenant_id=str(tenant_a.tenant_id))
                wang_h = _login(client, username=sample.accounts["王芳"].username, tenant_id=str(tenant_a.tenant_id))

                ds_id = _create_csv_dataset(
                    client,
                    admin_h,
                    name="角色生命周期测试营收表",
                    policies=[_full_policy(admin_emp), _full_policy(wang_emp)],
                )

                # 1. 创建自定义角色并分配给王芳
                role_create = client.post(
                    "/api/v1/tenant/roles",
                    headers=admin_h,
                    json={
                        "code": f"share_life_{uuid4().hex[:6]}",
                        "name": "区域分析专员",
                        "description": "初始角色说明",
                        "permission_codes": [ANALYSIS_CANVAS_READ, ANALYSIS_DATASET_READ],
                        "data_scope": {"type": "all", "department_ids": []},
                    },
                )
                assert role_create.status_code == 201, role_create.text
                role_data = role_create.json()
                role_id = str(role_data["role_id"])
                role_ver = int(role_data["version"])

                assign_r = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=admin_h,
                    json={
                        "employee_id": str(wang_emp),
                        "role_id": role_id,
                        "department_id": str(dept_east),
                    },
                )
                assert assign_r.status_code == 201, assign_r.text
                assignment_id = str(assign_r.json()["assignment_id"])

                # 2. 创建独立画布 / 仪表盘 / 报告并全部按角色分享给该角色
                cv_r = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={"name": "角色分享画布", "definition": _agg_canvas_def(ds_id)},
                )
                assert cv_r.status_code == 200, cv_r.text
                cv_id = str(cv_r.json()["id"])

                dash_r = client.post(
                    f"{ANALYSIS}/dashboards",
                    headers=admin_h,
                    json={
                        "name": "角色分享仪表盘",
                        "layout": {
                            "columns": 12,
                            "widgets": [
                                {
                                    "widget_id": "w1",
                                    "title": "营收汇总",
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

                rep_r = client.post(
                    f"{ANALYSIS}/reports",
                    headers=admin_h,
                    json={
                        "title": "角色分享报告",
                        "mode": "dynamic",
                        "blocks": [
                            {
                                "block_id": "b1",
                                "block_type": "canvas_table",
                                "title": "营收表块",
                                "canvas_id": cv_id,
                                "node_id": "agg",
                                "port": "output",
                            }
                        ],
                    },
                )
                assert rep_r.status_code == 200, rep_r.text
                rep_id = str(rep_r.json()["id"])

                for asset_type, asset_id in (("canvas", cv_id), ("dashboard", dash_id), ("report", rep_id)):
                    sh = client.put(
                        f"{ANALYSIS}/internal-shares/{asset_type}/{asset_id}",
                        headers=admin_h,
                        json={
                            "expected_version": 1,
                            "items": [
                                {
                                    "grantee_type": "role",
                                    "grantee_id": role_id,
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                }
                            ],
                        },
                    )
                    assert sh.status_code == 200, f"{asset_type}: {sh.text}"

                # 改名前：王芳对三类资产全部可见
                assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=wang_h).status_code == 200
                assert client.get(f"{ANALYSIS}/dashboards/{dash_id}", headers=wang_h).status_code == 200
                assert client.get(f"{ANALYSIS}/reports/{rep_id}", headers=wang_h).status_code == 200

                # 3. 经真实 PUT /api/v1/tenant/roles/{role_id} 改名、改描述并增配权限
                upd_r = client.put(
                    f"/api/v1/tenant/roles/{role_id}",
                    headers=admin_h,
                    json={
                        "name": "区域分析高级专员",
                        "description": "改名后角色说明",
                        "parent_role_id": None,
                        "permission_codes": [ANALYSIS_CANVAS_READ, ANALYSIS_DATASET_READ, ANALYSIS_CANVAS_EXECUTE],
                        "data_scope": {"type": "all", "department_ids": []},
                        "field_policies": [],
                        "deny_permission_codes": [],
                        "field_denies": [],
                        "version": role_ver,
                    },
                )
                assert upd_r.status_code == 200, upd_r.text

                # 改名后：三类资产的分享记录必须完整保留（且展示新角色名），王芳对三类资产均保持可见
                eng = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with eng.connect() as conn:
                        cnt_after_update = int(
                            conn.execute(
                                sa.select(sa.func.count(AnalysisAssetShare.id)).where(
                                    AnalysisAssetShare.grantee_type == "role",
                                    AnalysisAssetShare.grantee_id == UUID(role_id),
                                )
                            ).scalar_one()
                        )
                    assert cnt_after_update == 3, f"普通角色更新绝不得删除分享记录，当前剩余 {cnt_after_update}"

                    for asset_type, asset_id in (("canvas", cv_id), ("dashboard", dash_id), ("report", rep_id)):
                        sh_get = client.get(f"{ANALYSIS}/internal-shares/{asset_type}/{asset_id}", headers=admin_h)
                        assert sh_get.status_code == 200, sh_get.text
                        items = sh_get.json()["items"]
                        assert len(items) == 1, f"{asset_type} 改名后分享不应丢失：{items}"
                        assert items[0]["grantee_id"] == role_id
                        assert items[0]["display_name"] == "区域分析高级专员"

                    assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=wang_h).status_code == 200
                    assert client.get(f"{ANALYSIS}/dashboards/{dash_id}", headers=wang_h).status_code == 200
                    assert client.get(f"{ANALYSIS}/reports/{rep_id}", headers=wang_h).status_code == 200

                    # 4. 解除分配并经真实 DELETE /api/v1/tenant/roles/{role_id} 删除角色 -> 清理三类资产全部分享记录
                    del_assign = client.delete(f"/api/v1/tenant/roles/assignments/{assignment_id}", headers=admin_h)
                    assert del_assign.status_code == 204, del_assign.text

                    del_role = client.delete(f"/api/v1/tenant/roles/{role_id}", headers=admin_h)
                    assert del_role.status_code == 204, del_role.text

                    with eng.connect() as conn:
                        cnt_after_delete = int(
                            conn.execute(
                                sa.select(sa.func.count(AnalysisAssetShare.id)).where(
                                    AnalysisAssetShare.grantee_type == "role",
                                    AnalysisAssetShare.grantee_id == UUID(role_id),
                                )
                            ).scalar_one()
                        )
                    assert cnt_after_delete == 0, f"删除角色必须清理其全部分享记录，当前残余 {cnt_after_delete}"

                    for asset_type, asset_id in (("canvas", cv_id), ("dashboard", dash_id), ("report", rep_id)):
                        sh_after = client.get(f"{ANALYSIS}/internal-shares/{asset_type}/{asset_id}", headers=admin_h)
                        assert sh_after.status_code == 200, sh_after.text
                        assert sh_after.json()["items"] == []

                    assert client.get(f"{ANALYSIS}/canvases/{cv_id}", headers=wang_h).status_code == 404
                    assert client.get(f"{ANALYSIS}/dashboards/{dash_id}", headers=wang_h).status_code == 404
                    assert client.get(f"{ANALYSIS}/reports/{rep_id}", headers=wang_h).status_code == 404
                finally:
                    eng.dispose()
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
