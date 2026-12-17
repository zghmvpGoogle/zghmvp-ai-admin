"""P1-06 (#313) 授权跨来源组合与 Q56 按需经办员工/部门匹配真实 PostgreSQL API 全链路回归测试。"""

from __future__ import annotations

import asyncio
import base64
import secrets
from collections.abc import Mapping, Sequence
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.core.secret_box import generate_encryption_key
from app.db.tenant.rbac import EmployeeRoleAssignment, Role, RolePermission, TenantDataScopeType
from app.main import create_app
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings, _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(content: str) -> str:
    return base64.b64encode(content.encode("utf-8")).decode("ascii")


def _edge(
    source: str,
    target: str,
    *,
    source_port: str = "output",
    target_port: str = "main",
    ordinal: int = 0,
) -> dict[str, object]:
    return {
        "id": f"e_{source}_{source_port}_{target}_{target_port}_{ordinal}",
        "source": source,
        "source_port": source_port,
        "target": target,
        "target_port": target_port,
        "ordinal": ordinal,
    }


def _grant_role_returning_id(
    tenant_db_url: str,
    *,
    employee_id: UUID,
    department_id: UUID,
    permission_codes: list[str],
    data_scope_type: TenantDataScopeType = TenantDataScopeType.DEPARTMENT,
) -> UUID:
    engine = create_engine(tenant_db_url, poolclass=NullPool)
    role_id = uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.insert(Role).values(
                    id=role_id,
                    code=f"p1_06_{role_id.hex[:8]}",
                    name=f"P106角色_{role_id.hex[:6]}",
                    is_builtin=False,
                    data_scope_type=data_scope_type.value,
                    version=1,
                )
            )
            for perm in permission_codes:
                conn.execute(sa.insert(RolePermission).values(role_id=role_id, permission_code=perm))
            conn.execute(
                sa.insert(EmployeeRoleAssignment).values(
                    id=uuid4(),
                    employee_id=employee_id,
                    role_id=role_id,
                    department_id=department_id,
                )
            )
            conn.execute(text("UPDATE policy_version SET version = version + 1"))
    finally:
        engine.dispose()
    return role_id


def _revoke_role(tenant_db_url: str, *, role_id: UUID) -> None:
    engine = create_engine(tenant_db_url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.execute(sa.delete(EmployeeRoleAssignment).where(EmployeeRoleAssignment.role_id == role_id))
            conn.execute(sa.delete(RolePermission).where(RolePermission.role_id == role_id))
            conn.execute(sa.delete(Role).where(Role.id == role_id))
            conn.execute(text("UPDATE policy_version SET version = version + 1"))
    finally:
        engine.dispose()


def _create_persistent_file_dataset(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    csv_text: str,
    selected_columns: Sequence[Mapping[str, object]],
    policies: Sequence[Mapping[str, object]],
) -> str:
    resp = client.post(
        f"{ANALYSIS}/datasets/file",
        headers=headers,
        json={
            "name": name,
            "original_filename": f"{name}.csv",
            "batch_label": "批次A",
            "xlsx": _b64(csv_text),
            "sheet": "CSV",
            "header": 1,
            "file_format": "csv",
            "selected_columns": selected_columns,
            "policies": policies,
        },
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["id"])


def test_cross_source_combine_golden_no_org_query_and_bypass_defenses(platform_admin_url: str) -> None:
    """跨源组合（持久文件 + 无部门 PG 外表 + 临时 Excel）、#307 无经办分支零组织查询，以及无 combine/隐藏列绕过拦截。"""
    ext_db_name = f"ext_p106_comb_{uuid4().hex[:8]}"
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=ext_db_name,
            init_sql=[
                (
                    "CREATE TABLE market_batch_b ("
                    "price NUMERIC(10, 2) NOT NULL, "
                    "store TEXT NOT NULL, "
                    "collect_id TEXT NOT NULL, "
                    "city TEXT NOT NULL, "
                    "batch TEXT NOT NULL, "
                    "secret_note TEXT NOT NULL, "
                    "vendor_code TEXT NOT NULL)"
                )
            ],
        ) as (biz_host, biz_port, biz_db, biz_user, biz_pass),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        ext_engine = create_engine(make_url(platform_admin_url).set(database=biz_db), poolclass=NullPool)
        try:
            with ext_engine.begin() as conn:
                # 批次 B：含重复 R1(甲,10)、新增 R3(乙,30) 以及异地记录 R9(华南二城,丙,90)
                conn.exec_driver_sql(
                    "INSERT INTO market_batch_b (price, store, collect_id, city, batch, secret_note, vendor_code) "
                    "VALUES "
                    "(10.0, '甲', 'R1', '华东一城', 'B', '内部底价1', 'VEND0001'), "
                    "(30.0, '乙', 'R3', '华东一城', 'B', '内部底价2', 'VEND0002'), "
                    "(90.0, '丙', 'R9', '华南二城', 'B', '异地底价3', 'VEND0009')"
                )
        finally:
            ext_engine.dispose()

        # 赵磊：无 user:employee:read 也无 org:department:read，但获授持久文件 + 无部门外表的 combine 权限
        # 陈静：对 market_batch_b 仅有 read/run（无 combine），且 secret_note=hide、vendor_code=mask
        analyst_ok = sample.accounts["赵磊"]
        analyst_ok_id = analyst_ok.employee_ids_by_tenant["A"]
        analyst_no_combine = sample.accounts["陈静"]
        analyst_no_combine_id = analyst_no_combine.employee_ids_by_tenant["A"]

        for emp_id in (analyst_ok_id, analyst_no_combine_id):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp_id,
                department_id=tenant_a.departments["sales_2"],
                permission_codes=[
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                ],
            )
        # 确保赵磊确实没有任何员工读权或部门读权（清掉样表自带角色对组织库的读取）
        engine_a = create_engine(tenant_a_db_url, poolclass=NullPool)
        try:
            with engine_a.begin() as conn:
                conn.execute(
                    text(
                        "DELETE FROM employee_role_assignments era USING role_permissions rp "
                        "WHERE era.role_id = rp.role_id AND era.employee_id = :emp_id "
                        "AND rp.permission_code IN ('user:employee:read', 'org:department:read')"
                    ),
                    {"emp_id": analyst_ok_id},
                )
                conn.execute(text("UPDATE policy_version SET version = version + 1"))
        finally:
            engine_a.dispose()

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_headers = _auth(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                ok_headers = _auth(_login_tenant(client, username=analyst_ok.username, tenant_id=tenant_a.tenant_id))
                no_comb_headers = _auth(
                    _login_tenant(client, username=analyst_no_combine.username, tenant_id=tenant_a.tenant_id)
                )

                # 1. 创建无部门外部市场表 B 批（列顺序与 A 批颠倒，且附带受控字段 secret_note/vendor_code）
                ds_resp = client.post(
                    "/api/v1/tenant/data-sources",
                    headers=admin_headers,
                    json={
                        "code": "p106_market_pg",
                        "name": "P106市场库",
                        "db_kind": "postgresql",
                        "host": biz_host,
                        "port": biz_port,
                        "database_name": biz_db,
                        "schema_name": "public",
                        "username": biz_user,
                        "password": biz_pass,
                        "ssl_mode": "disable",
                        "allowed_tables": ["market_batch_b"],
                    },
                )
                assert ds_resp.status_code == 201, ds_resp.text
                source_id = ds_resp.json()["id"]

                market_b_resp = client.post(
                    f"{ANALYSIS}/datasets",
                    headers=admin_headers,
                    json={
                        "name": "无部门市场表B批",
                        "definition": {
                            "kind": "external",
                            "external": {
                                "source_id": source_id,
                                "table": "market_batch_b",
                                "person_related": False,
                                "columns": {
                                    "price": "measure",
                                    "store": "dimension",
                                    "collect_id": "dimension",
                                    "city": "dimension",
                                    "batch": "dimension",
                                    "secret_note": "dimension",
                                    "vendor_code": "dimension",
                                },
                            },
                        },
                    },
                )
                assert market_b_resp.status_code == 200, market_b_resp.text
                market_b_id = market_b_resp.json()["id"]

                pol_ver = client.get(f"{ANALYSIS}/datasets/{market_b_id}/policies", headers=admin_headers).json()[
                    "version"
                ]
                pol_resp = client.put(
                    f"{ANALYSIS}/datasets/{market_b_id}/policies",
                    headers=admin_headers,
                    json={
                        "version": pol_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_ok_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "city", "values": ["华东一城"]},
                                "field_policies": {"secret_note": "hide", "vendor_code": "hide"},
                                "allowed_operations": ["read", "run", "combine"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(analyst_no_combine_id),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "city", "values": ["华东一城"]},
                                "field_policies": {"secret_note": "hide", "vendor_code": "mask"},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            },
                        ],
                    },
                )
                assert pol_resp.status_code == 200, pol_resp.text

                # 2. 创建持久文件数据集 A 批（列顺序为 batch, city, collect_id, store, price，与 B 批颠倒）
                file_a_id = _create_persistent_file_dataset(
                    client,
                    admin_headers,
                    name="持久文件采集A批",
                    csv_text="batch,city,collect_id,store,price\nA,华东一城,R1,甲,10\nA,华东一城,R2,甲,20\n",
                    selected_columns=[
                        {"index": 1, "name": "batch", "kind": "dimension"},
                        {"index": 2, "name": "city", "kind": "dimension"},
                        {"index": 3, "name": "collect_id", "kind": "dimension"},
                        {"index": 4, "name": "store", "kind": "dimension"},
                        {"index": 5, "name": "price", "kind": "measure"},
                    ],
                    policies=[
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_ok_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine"],
                            "model_access_level": "summary",
                        },
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(analyst_no_combine_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine"],
                            "model_access_level": "summary",
                        },
                    ],
                )

                # 3. 无经办字段金标准双分支 + 临时 Excel 跨源关联：无组织读权、零组织库查询全部通过
                golden_plan = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "file_a", "type": "dataset", "config_version": 1, "config": {"dataset_id": file_a_id}},
                        {
                            "id": "pg_b",
                            "type": "dataset",
                            "config_version": 1,
                            "config": {"dataset_id": market_b_id},
                        },
                        {
                            "id": "xls_dim",
                            "type": "excel",
                            "config_version": 1,
                            "config": {"columns": {"store": "dimension", "channel": "dimension"}},
                        },
                        {"id": "u", "type": "union", "config_version": 1, "config": {}},
                        {
                            "id": "dedup",
                            "type": "deduplicate",
                            "config_version": 1,
                            "config": {"keys": ["collect_id"], "order_by": "batch", "descending": False},
                        },
                        {
                            "id": "join_dim",
                            "type": "join",
                            "config_version": 1,
                            "config": {"left_key": "store", "right_key": "store", "how": "left"},
                        },
                        {
                            "id": "agg_record",
                            "type": "aggregate",
                            "config_version": 1,
                            "config": {
                                "groups": [],
                                "measures": [
                                    {"op": "count", "column": None, "alias": "row_cnt"},
                                    {"op": "sum", "column": "price", "alias": "total_price"},
                                    {"op": "avg", "column": "price", "alias": "record_avg"},
                                ],
                            },
                        },
                        {
                            "id": "agg_store",
                            "type": "aggregate",
                            "config_version": 1,
                            "config": {
                                "groups": ["store"],
                                "measures": [{"op": "avg", "column": "price", "alias": "store_avg"}],
                            },
                        },
                        {
                            "id": "agg_eq",
                            "type": "aggregate",
                            "config_version": 1,
                            "config": {
                                "groups": [],
                                "measures": [{"op": "avg", "column": "store_avg", "alias": "equal_weight_avg"}],
                            },
                        },
                    ],
                    "edges": [
                        _edge("file_a", "u", target_port="main", ordinal=0),
                        _edge("pg_b", "u", target_port="main", ordinal=1),
                        _edge("u", "dedup"),
                        _edge("dedup", "join_dim", target_port="left"),
                        _edge("xls_dim", "join_dim", target_port="right"),
                        _edge("join_dim", "agg_record"),
                        _edge("join_dim", "agg_store"),
                        _edge("agg_store", "agg_eq"),
                    ],
                }

                with (
                    patch(
                        "app.modules.analysis.org_match_service._load_authorized_employees",
                        side_effect=AssertionError("无 org_match 节点不应查询员工表"),
                    ),
                    patch(
                        "app.modules.analysis.org_match_service._load_authorized_departments",
                        side_effect=AssertionError("无 org_match 节点不应查询部门表"),
                    ),
                ):
                    saved = client.post(
                        f"{ANALYSIS}/canvases",
                        headers=ok_headers,
                        json={"name": "无经办跨源金标准分析", "definition": golden_plan},
                    )
                    assert saved.status_code == 200, saved.text
                    canvas_id = saved.json()["id"]

                    run_id = str(uuid4())
                    ticket_resp = client.post(
                        f"{ANALYSIS}/excel/inspect",
                        headers=ok_headers,
                        json={
                            "run_id": run_id,
                            "node_id": "xls_dim",
                            "xlsx": _b64("store,channel\n甲,商超\n乙,便利店\n"),
                            "sheet": "CSV",
                            "header": 1,
                            "selected_columns": [
                                {"index": 1, "name": "store", "kind": "dimension"},
                                {"index": 2, "name": "channel", "kind": "dimension"},
                            ],
                        },
                    )
                    assert ticket_resp.status_code == 200, ticket_resp.text

                    exec_resp = client.post(
                        f"{ANALYSIS}/canvases/{canvas_id}/execute",
                        headers=ok_headers,
                        json={
                            "version": 1,
                            "run_id": run_id,
                            "excel_inputs": {"xls_dim": ticket_resp.json()["ticket"]},
                        },
                    )
                    assert exec_resp.status_code == 200, exec_resp.text
                    by_node = {n["node_id"]: n["rows"] for n in exec_resp.json()["nodes"]}
                    assert len(by_node["join_dim"]) == 3
                    assert {r["store"]: r["channel"] for r in by_node["join_dim"]} == {"甲": "商超", "乙": "便利店"}
                    assert by_node["agg_record"] == [
                        {"row_cnt": 3, "total_price": pytest.approx(60.0), "record_avg": pytest.approx(20.0)}
                    ]
                    assert {r["store"]: r["store_avg"] for r in by_node["agg_store"]} == {
                        "甲": pytest.approx(15.0),
                        "乙": pytest.approx(30.0),
                    }
                    assert by_node["agg_eq"] == [{"equal_weight_avg": pytest.approx(22.5)}]
                    # 异地记录华南二城和隐藏字段绝不出现
                    assert "华南二城" not in exec_resp.text
                    assert "内部底价" not in exec_resp.text

                # 4. 反例：临时 Excel 右表重复键必须阻断，绝不倍增行数
                dup_run = str(uuid4())
                dup_ticket = client.post(
                    f"{ANALYSIS}/excel/inspect",
                    headers=ok_headers,
                    json={
                        "run_id": dup_run,
                        "node_id": "xls_dim",
                        "xlsx": _b64("store,channel\n甲,商超\n甲,便利店\n乙,商超\n"),
                        "sheet": "CSV",
                        "header": 1,
                        "selected_columns": [
                            {"index": 1, "name": "store", "kind": "dimension"},
                            {"index": 2, "name": "channel", "kind": "dimension"},
                        ],
                    },
                ).json()["ticket"]
                dup_exec = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=ok_headers,
                    json={"version": 1, "run_id": dup_run, "excel_inputs": {"xls_dim": dup_ticket}},
                )
                assert dup_exec.status_code == 422
                assert "duplicate_right_key" in dup_exec.text

                # 5. 反例：陈静对 market_batch_b 缺少 combine 权限，即使经选列隐藏/改名/公式/分流仍被 403 拦截
                bypass_plan = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "file_a", "type": "dataset", "config_version": 1, "config": {"dataset_id": file_a_id}},
                        {"id": "pg_b", "type": "dataset", "config_version": 1, "config": {"dataset_id": market_b_id}},
                        {
                            "id": "sel",
                            "type": "select_rename",
                            "config_version": 1,
                            "config": {"columns": {"store": "s_alias", "price": "p_alias"}},
                        },
                        {
                            "id": "frm",
                            "type": "formula",
                            "config_version": 1,
                            "config": {"alias": "p_adj", "expression": "p_alias + 1"},
                        },
                        {
                            "id": "sp",
                            "type": "split",
                            "config_version": 1,
                            "config": {"column": "p_alias", "op": "gt", "value": 0},
                        },
                        {
                            "id": "j",
                            "type": "join",
                            "config_version": 1,
                            "config": {"left_key": "store", "right_key": "s_alias", "how": "left"},
                        },
                    ],
                    "edges": [
                        _edge("pg_b", "sel"),
                        _edge("sel", "frm"),
                        _edge("frm", "sp"),
                        _edge("file_a", "j", target_port="left"),
                        _edge("sp", "j", source_port="matched", target_port="right"),
                    ],
                }
                denied_bypass = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=no_comb_headers,
                    json={"name": "试图绕过组合限制", "definition": bypass_plan},
                )
                assert denied_bypass.status_code == 403, denied_bypass.text
                assert denied_bypass.json()["code"] == "PERMISSION_DENIED"
                assert "combine_forbidden" in denied_bypass.text

                # 验证隐藏列 secret_note 物理不可见且脱敏列 vendor_code 无法恢复原值
                single_ok = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=no_comb_headers,
                    json={
                        "name": "单源字段策略校验",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "pg_b",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": market_b_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert single_ok.status_code == 200, single_ok.text
                single_run = client.post(
                    f"{ANALYSIS}/canvases/{single_ok.json()['id']}/execute",
                    headers=no_comb_headers,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert single_run.status_code == 200, single_run.text
                rows_single = single_run.json()["nodes"][0]["rows"]
                assert all("secret_note" not in r for r in rows_single)
                assert all(r["vendor_code"] and "****" in str(r["vendor_code"]) for r in rows_single)
                assert "VEND0001" not in single_run.text
                assert "内部底价" not in single_run.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_org_match_q56_permissions_partial_visibility_transfer_conflicts_and_revocation(
    platform_admin_url: str,
) -> None:
    """Q56 全链路行为与反例：工号前导零、权限分级、部分可见不泄露、调岗不覆盖历史、同名部门拦截、撤权重算、不扩权。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        # 在租户 A 构造带前导零的工号 '001'（销售一部）、'002'（销售二部）及同名员工 '009'（张敏）
        emp_001_id = uuid4()
        emp_002_id = uuid4()
        emp_009_id = uuid4()
        acc_001 = sample.accounts["张明"].account_id
        engine_a = create_engine(tenant_a_db_url, poolclass=NullPool)
        try:
            with engine_a.begin() as conn:
                # 更新张明所在员工记录为工号 '001'、姓名 '张敏'、主部门 sales_1，保证有真实平台 membership（active）
                conn.execute(
                    text(
                        "UPDATE employees SET employee_no = '001', display_name = '张敏', "
                        "primary_department_id = :dept WHERE id = :eid"
                    ),
                    {
                        "dept": tenant_a.departments["sales_1"],
                        "eid": sample.accounts["张明"].employee_ids_by_tenant["A"],
                    },
                )
                # 另插销售二部隐藏员工 '002' 与同名员工 '009'
                conn.execute(
                    text(
                        "INSERT INTO employees"
                        "(id, account_id, employee_type, employee_no, primary_department_id, display_name) "
                        "VALUES (:id1, :acc1, 'member', '002', :dept2, '隐藏二部员工'), "
                        "(:id2, :acc2, 'member', '009', :dept2, '张敏')"
                    ),
                    {
                        "id1": emp_002_id,
                        "acc1": uuid4(),
                        "id2": emp_009_id,
                        "acc2": uuid4(),
                        "dept2": tenant_a.departments["sales_2"],
                    },
                )
        finally:
            engine_a.dispose()
        _ = (emp_001_id, acc_001)

        # 构造角色分工：
        # - 赵磊：无组织读权（既无 user:employee:read 也无 org:department:read）
        # - 陈静：仅有 user:employee:read（范围 sales_1），无 org:department:read
        # - 王芳：仅有 org:department:read（范围 sales_1），无 user:employee:read
        # - 李华：有 user:employee:read + org:department:read（仅范围 sales_1，看不到 sales_2！）
        zhao_id = sample.accounts["赵磊"].employee_ids_by_tenant["A"]
        chen_id = sample.accounts["陈静"].employee_ids_by_tenant["A"]
        wang_id = sample.accounts["王芳"].employee_ids_by_tenant["A"]
        li_id = sample.accounts["李华"].employee_ids_by_tenant["A"]

        # 清空这 4 人在样表里的已有角色分配，精准控制权限矩阵
        engine_a = create_engine(tenant_a_db_url, poolclass=NullPool)
        try:
            with engine_a.begin() as conn:
                conn.execute(
                    sa.delete(EmployeeRoleAssignment).where(
                        EmployeeRoleAssignment.employee_id.in_([zhao_id, chen_id, wang_id, li_id])
                    )
                )
                conn.execute(text("UPDATE policy_version SET version = version + 1"))
        finally:
            engine_a.dispose()

        base_canvas_perms = [
            ANALYSIS_DATASET_READ,
            ANALYSIS_CANVAS_READ,
            ANALYSIS_CANVAS_MANAGE,
            ANALYSIS_CANVAS_EXECUTE,
        ]
        _grant_role_returning_id(
            tenant_a_db_url,
            employee_id=zhao_id,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=base_canvas_perms,
        )
        _grant_role_returning_id(
            tenant_a_db_url,
            employee_id=chen_id,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[*base_canvas_perms, USER_EMPLOYEE_READ],
            data_scope_type=TenantDataScopeType.DEPARTMENT,
        )
        _grant_role_returning_id(
            tenant_a_db_url,
            employee_id=wang_id,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[*base_canvas_perms, ORG_DEPARTMENT_READ],
            data_scope_type=TenantDataScopeType.DEPARTMENT,
        )
        li_org_role_id = _grant_role_returning_id(
            tenant_a_db_url,
            employee_id=li_id,
            department_id=tenant_a.departments["sales_1"],
            permission_codes=[*base_canvas_perms, USER_EMPLOYEE_READ, ORG_DEPARTMENT_READ],
            data_scope_type=TenantDataScopeType.DEPARTMENT,
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_h = _auth(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                zhao_h = _auth(
                    _login_tenant(client, username=sample.accounts["赵磊"].username, tenant_id=tenant_a.tenant_id)
                )
                chen_h = _auth(
                    _login_tenant(client, username=sample.accounts["陈静"].username, tenant_id=tenant_a.tenant_id)
                )
                wang_h = _auth(
                    _login_tenant(client, username=sample.accounts["王芳"].username, tenant_id=tenant_a.tenant_id)
                )
                li_h = _auth(
                    _login_tenant(client, username=sample.accounts["李华"].username, tenant_id=tenant_a.tenant_id)
                )

                # 在 sales_1 和 sales_2 下各建一个同名部门 "市场组"，验证不同父部门下同名冲突拦截
                dept_east_ops = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=admin_h,
                    json={"parent_id": str(tenant_a.departments["sales_1"]), "name": "市场组"},
                )
                assert dept_east_ops.status_code == 201, dept_east_ops.text
                dept_south_ops = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=admin_h,
                    json={"parent_id": str(tenant_a.departments["sales_2"]), "name": "市场组"},
                )
                assert dept_south_ops.status_code == 201, dept_south_ops.text

                # 创建持久文件数据集（含 #307 3 条记录 + 隐藏部门员工 002 + 不存在工号 999 + 姓名猜测测试行 + 部门列）
                all_policies = [
                    {
                        "project_id": None,
                        "grantee_type": "employee",
                        "grantee_id": str(eid),
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "row_scope_config": {},
                        "field_policies": {},
                        "allowed_operations": ["read", "run", "combine"],
                        "model_access_level": "summary",
                    }
                    for eid in (
                        zhao_id,
                        chen_id,
                        wang_id,
                        li_id,
                        sample.accounts["张明"].employee_ids_by_tenant["A"],
                    )
                ]
                # 给初始管理员也加策略
                admin_emp_id = None
                engine_a = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with engine_a.begin() as conn:
                        admin_emp_id = conn.execute(
                            text("SELECT id FROM employees WHERE account_id = :aid"),
                            {"aid": tenant_a.initial_admin_account_id},
                        ).scalar_one()
                finally:
                    engine_a.dispose()
                all_policies.append(
                    {
                        "project_id": None,
                        "grantee_type": "employee",
                        "grantee_id": str(admin_emp_id),
                        "effect": "allow",
                        "row_scope_mode": "all_rows",
                        "row_scope_config": {},
                        "field_policies": {},
                        "allowed_operations": ["read", "run", "combine"],
                        "model_access_level": "summary",
                    }
                )

                sales_1_id_str = str(tenant_a.departments["sales_1"])
                csv_golden = (
                    "collect_id,store,price,collector_emp_no,recorded_department,dept_id_col,dept_name_col\n"
                    f"R1,甲,10,001,旧华北大区,{sales_1_id_str},市场组\n"
                    f"R2,甲,20,001,销售一部,{sales_1_id_str},财务部\n"
                    f"R3,乙,30,未匹配,销售一部,{sales_1_id_str},财务部\n"
                )
                golden_ds_id = _create_persistent_file_dataset(
                    client,
                    admin_h,
                    name="金标准经办测试表",
                    csv_text=csv_golden,
                    selected_columns=[
                        {"index": 1, "name": "collect_id", "kind": "dimension"},
                        {"index": 2, "name": "store", "kind": "dimension"},
                        {"index": 3, "name": "price", "kind": "measure"},
                        {"index": 4, "name": "collector_emp_no", "kind": "dimension"},
                        {"index": 5, "name": "recorded_department", "kind": "dimension"},
                        {"index": 6, "name": "dept_id_col", "kind": "dimension"},
                        {"index": 7, "name": "dept_name_col", "kind": "dimension"},
                    ],
                    policies=all_policies,
                )

                csv_partial = (
                    "collect_id,store,price,collector_emp_no\nP1,甲,10,001\nP2,乙,20,002\nP3,丙,30,999\nP4,丁,40,张敏\n"
                )
                partial_ds_id = _create_persistent_file_dataset(
                    client,
                    admin_h,
                    name="部分可见反泄露测试表",
                    csv_text=csv_partial,
                    selected_columns=[
                        {"index": 1, "name": "collect_id", "kind": "dimension"},
                        {"index": 2, "name": "store", "kind": "dimension"},
                        {"index": 3, "name": "price", "kind": "measure"},
                        {"index": 4, "name": "collector_emp_no", "kind": "dimension"},
                    ],
                    policies=all_policies,
                )

                def _match_plan(dataset_id: str, config: Mapping[str, object]) -> dict[str, object]:
                    return {
                        "schema_version": 2,
                        "nodes": [
                            {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset_id}},
                            {"id": "m", "type": "org_match", "config_version": 1, "config": config},
                            {
                                "id": "agg",
                                "type": "aggregate",
                                "config_version": 1,
                                "config": {
                                    "groups": [],
                                    "measures": [
                                        {"op": "count", "column": None, "alias": "cnt"},
                                        {"op": "sum", "column": "price", "alias": "total_price"},
                                    ],
                                },
                            },
                        ],
                        "edges": [_edge("src", "m"), _edge("m", "agg")],
                    }

                # 1. 无组织读权（赵磊）：员工匹配与部门匹配均 403
                for bad_cfg in (
                    {"mode": "employee_no", "left_key": "collector_emp_no"},
                    {"mode": "department", "left_key": "dept_id_col", "department_match_by": "id"},
                ):
                    r = client.post(
                        f"{ANALYSIS}/canvases",
                        headers=zhao_h,
                        json={"name": "无权匹配", "definition": _match_plan(golden_ds_id, bad_cfg)},
                    )
                    assert r.status_code == 403, r.text

                # 2. 陈静仅有 user:employee:read 无 org:department:read：
                #    - 仅匹配员工+在职状态成功；
                #    - 勾选附带当前主部门必须 403；
                #    - 部门模式必须 403
                emp_only_cfg = {
                    "mode": "employee_no",
                    "left_key": "collector_emp_no",
                    "include_primary_department": False,
                    "include_status": True,
                }
                c_chen = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=chen_h,
                    json={"name": "仅员工匹配", "definition": _match_plan(golden_ds_id, emp_only_cfg)},
                )
                assert c_chen.status_code == 200, c_chen.text
                run_chen = client.post(
                    f"{ANALYSIS}/canvases/{c_chen.json()['id']}/execute",
                    headers=chen_h,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert run_chen.status_code == 200, run_chen.text
                nodes_chen = {n["node_id"]: n["rows"] for n in run_chen.json()["nodes"]}
                assert nodes_chen["agg"] == [{"cnt": 3, "total_price": pytest.approx(60.0)}]
                by_cid = {r["collect_id"]: r for r in nodes_chen["m"]}
                assert by_cid["R1"]["matched_employee_no"] == "001"
                assert by_cid["R1"]["matched_employee_name"] == "张敏"
                assert by_cid["R1"]["matched_employee_status"] == "active"
                assert by_cid["R3"]["matched_employee_no"] is None

                chen_need_dept = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=chen_h,
                    json={
                        "name": "缺部门读权附带当前主部门",
                        "definition": _match_plan(
                            golden_ds_id,
                            {"mode": "employee_no", "left_key": "collector_emp_no", "include_primary_department": True},
                        ),
                    },
                )
                assert chen_need_dept.status_code == 403, chen_need_dept.text
                assert "org_match_department_denied" in chen_need_dept.text

                # 3. 王芳仅有 org:department:read 无 user:employee:read：
                #    - 按部门 ID 直接匹配成功（无需员工读权）；
                #    - 员工工号模式 403
                c_wang = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wang_h,
                    json={
                        "name": "仅部门ID匹配",
                        "definition": _match_plan(
                            golden_ds_id,
                            {"mode": "department", "left_key": "dept_id_col", "department_match_by": "id"},
                        ),
                    },
                )
                assert c_wang.status_code == 200, c_wang.text
                run_wang = client.post(
                    f"{ANALYSIS}/canvases/{c_wang.json()['id']}/execute",
                    headers=wang_h,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert run_wang.status_code == 200, run_wang.text
                wang_rows = {n["node_id"]: n["rows"] for n in run_wang.json()["nodes"]}["m"]
                assert len(wang_rows) == 3
                assert all(r["matched_department_id"] == sales_1_id_str for r in wang_rows)
                assert all(r["matched_department_name"] == "销售一部" for r in wang_rows)

                wang_emp_denied = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=wang_h,
                    json={
                        "name": "无员工读权",
                        "definition": _match_plan(
                            golden_ds_id, {"mode": "employee_no", "left_key": "collector_emp_no"}
                        ),
                    },
                )
                assert wang_emp_denied.status_code == 403

                # 4. 反例：禁止按姓名猜测（schema 直接 422）
                guess_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={
                        "name": "姓名猜测",
                        "definition": _match_plan(
                            partial_ds_id, {"mode": "display_name", "left_key": "collector_emp_no"}
                        ),
                    },
                )
                assert guess_resp.status_code == 422

                # 5. 部分可见防泄露（李华仅能看 sales_1，不能看 sales_2 的 002）+ 姓名值 '张敏' 绝不猜测命中
                c_partial = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={
                        "name": "部分可见测试",
                        "definition": _match_plan(
                            partial_ds_id,
                            {
                                "mode": "employee_no",
                                "left_key": "collector_emp_no",
                                "include_primary_department": True,
                                "on_conflict": "mark_pending",
                            },
                        ),
                    },
                )
                assert c_partial.status_code == 200, c_partial.text
                run_partial = client.post(
                    f"{ANALYSIS}/canvases/{c_partial.json()['id']}/execute",
                    headers=li_h,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert run_partial.status_code == 200, run_partial.text
                assert "隐藏二部员工" not in run_partial.text
                p_rows = {
                    r["collect_id"]: r for r in {n["node_id"]: n["rows"] for n in run_partial.json()["nodes"]}["m"]
                }
                assert p_rows["P1"]["matched_employee_no"] == "001"
                assert p_rows["P1"]["matched_current_primary_department"] == "销售一部"
                assert p_rows["P1"]["matched_match_status"] == "matched"
                # P2（未授权工号 002）、P3（不存在工号 999）、P4（姓名 '张敏'）输出必须完全一致
                for cid in ("P2", "P3", "P4"):
                    assert {k: v for k, v in p_rows[cid].items() if k.startswith("matched_")} == {
                        "matched_employee_no": None,
                        "matched_employee_name": None,
                        "matched_current_primary_department": None,
                        "matched_match_status": "unmatched",
                    }

                # 6. 同名不同父部门（两个 "市场组"）：reject 硬阻断，mark_pending 标待核对且不倍增行数
                c_ambig_rej = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={
                        "name": "同名部门拒选",
                        "definition": _match_plan(
                            golden_ds_id,
                            {
                                "mode": "department",
                                "left_key": "dept_name_col",
                                "department_match_by": "name",
                                "on_conflict": "reject",
                            },
                        ),
                    },
                )
                assert c_ambig_rej.status_code == 200, c_ambig_rej.text
                run_ambig_rej = client.post(
                    f"{ANALYSIS}/canvases/{c_ambig_rej.json()['id']}/execute",
                    headers=admin_h,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert run_ambig_rej.status_code == 422, run_ambig_rej.text
                assert "org_match_ambiguous_department" in run_ambig_rej.text

                c_ambig_pend = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={
                        "name": "同名部门待核对",
                        "definition": _match_plan(
                            golden_ds_id,
                            {
                                "mode": "department",
                                "left_key": "dept_name_col",
                                "department_match_by": "name",
                                "on_conflict": "mark_pending",
                            },
                        ),
                    },
                )
                assert c_ambig_pend.status_code == 200, c_ambig_pend.text
                run_ambig_pend = client.post(
                    f"{ANALYSIS}/canvases/{c_ambig_pend.json()['id']}/execute",
                    headers=admin_h,
                    json={"version": 1, "run_id": str(uuid4())},
                )
                assert run_ambig_pend.status_code == 200, run_ambig_pend.text
                pend_nodes = {n["node_id"]: n["rows"] for n in run_ambig_pend.json()["nodes"]}
                assert pend_nodes["agg"] == [{"cnt": 3, "total_price": pytest.approx(60.0)}]
                pend_by_id = {r["collect_id"]: r for r in pend_nodes["m"]}
                assert pend_by_id["R1"]["matched_department_id"] is None
                assert pend_by_id["R1"]["matched_match_status"] == "pending_review"
                assert pend_by_id["R2"]["matched_department_name"] == "财务部"
                assert pend_by_id["R2"]["matched_match_status"] == "matched"

                # 7. 员工调岗 + 共享画布 + 撤权重算 + 匹配部门不扩权
                c_shared = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={
                        "name": "金标准共享经办匹配",
                        "definition": _match_plan(
                            golden_ds_id,
                            {
                                "mode": "employee_no",
                                "left_key": "collector_emp_no",
                                "include_primary_department": True,
                            },
                        ),
                    },
                )
                assert c_shared.status_code == 200, c_shared.text
                shared_id = c_shared.json()["id"]
                grant_res = client.put(
                    f"{ANALYSIS}/internal-shares/canvas/{shared_id}",
                    headers=admin_h,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": str(li_id),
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
                assert grant_res.status_code == 200, grant_res.text

                # 调岗前管理员与李华运行：R1 历史部门保持 '旧华北大区'，当前主部门为 '销售一部'
                before_li = client.post(
                    f"{ANALYSIS}/canvases/{shared_id}/execute",
                    headers=li_h,
                    json={"version": 2, "run_id": str(uuid4())},
                )
                assert before_li.status_code == 200, before_li.text
                before_r1 = next(
                    r
                    for r in {n["node_id"]: n["rows"] for n in before_li.json()["nodes"]}["m"]
                    if r["collect_id"] == "R1"
                )
                assert before_r1["recorded_department"] == "旧华北大区"
                assert before_r1["matched_current_primary_department"] == "销售一部"

                # 匹配到 sales_1 绝不向李华授予任何额外权限：
                # 1) 李华仍无法查看 sales_2 的员工资料；
                # 2) 未对李华授权的 sales_1 专属数据集仍不可见且禁止运行（403）。
                users_li = client.get("/api/v1/tenant/users/employees", headers=li_h)
                assert users_li.status_code == 200, users_li.text
                assert "隐藏二部员工" not in users_li.text

                ungranted_ds_id = _create_persistent_file_dataset(
                    client,
                    admin_h,
                    name="未对李华授权的销售一部机密表",
                    csv_text="store,price\n甲,999\n",
                    selected_columns=[
                        {"index": 1, "name": "store", "kind": "dimension"},
                        {"index": 2, "name": "price", "kind": "measure"},
                    ],
                    policies=[
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(admin_emp_id),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run"],
                            "model_access_level": "summary",
                        }
                    ],
                )
                li_no_escalation = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=li_h,
                    json={
                        "name": "试图借匹配扩权读取机密表",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ungranted_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert li_no_escalation.status_code == 403, li_no_escalation.text

                # 将工号 '001' 调岗到财务部（finance）
                engine_a = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with engine_a.begin() as conn:
                        conn.execute(
                            text("UPDATE employees SET primary_department_id = :dept WHERE employee_no = '001'"),
                            {"dept": tenant_a.departments["finance"]},
                        )
                finally:
                    engine_a.dispose()

                # 调岗后管理员运行：保留历史经办部门 '旧华北大区'，当前主部门更新为 '财务部'，绝不回填历史列
                after_admin = client.post(
                    f"{ANALYSIS}/canvases/{shared_id}/execute",
                    headers=admin_h,
                    json={"version": 2, "run_id": str(uuid4())},
                )
                assert after_admin.status_code == 200, after_admin.text
                after_r1 = next(
                    r
                    for r in {n["node_id"]: n["rows"] for n in after_admin.json()["nodes"]}["m"]
                    if r["collect_id"] == "R1"
                )
                assert after_r1["recorded_department"] == "旧华北大区"
                assert after_r1["matched_current_primary_department"] == "财务部"

                # 调岗后李华仅剩 sales_1 读权，001 调往 finance 后按李华实时权限重算变为未匹配 null
                after_li = client.post(
                    f"{ANALYSIS}/canvases/{shared_id}/execute",
                    headers=li_h,
                    json={"version": 2, "run_id": str(uuid4())},
                )
                assert after_li.status_code == 200, after_li.text
                after_li_r1 = next(
                    r
                    for r in {n["node_id"]: n["rows"] for n in after_li.json()["nodes"]}["m"]
                    if r["collect_id"] == "R1"
                )
                assert after_li_r1["matched_employee_no"] is None
                assert after_li_r1["matched_current_primary_department"] is None

                # 撤销李华的组织读权角色，再次运行同一共享画布必须立即 403
                _revoke_role(tenant_a_db_url, role_id=li_org_role_id)
                _grant_tenant_role(
                    tenant_a_db_url,
                    employee_id=li_id,
                    department_id=tenant_a.departments["sales_1"],
                    permission_codes=base_canvas_perms,
                )
                revoked_run = client.post(
                    f"{ANALYSIS}/canvases/{shared_id}/execute",
                    headers=li_h,
                    json={"version": 2, "run_id": str(uuid4())},
                )
                assert revoked_run.status_code == 403, revoked_run.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_org_match_cross_tenant_same_employee_no_physical_isolation(platform_admin_url: str) -> None:
    """跨租户同工号 '001' 物理隔离：租户 A 与租户 B 各自只命中本租户员工，绝不串租户。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        url_a = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        url_b = make_url(url).set(database=tenant_b.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        for db_url, emp_id, dept_id, display_name in (
            (url_a, sample.accounts["张明"].employee_ids_by_tenant["A"], tenant_a.departments["sales_1"], "租户甲张敏"),
            (url_b, sample.accounts["陈静"].employee_ids_by_tenant["B"], tenant_b.departments["root"], "租户乙王强"),
        ):
            eng = create_engine(db_url, poolclass=NullPool)
            try:
                with eng.begin() as conn:
                    conn.execute(
                        text(
                            "UPDATE employees SET employee_no = '001', display_name = :name, "
                            "primary_department_id = :dept WHERE id = :eid"
                        ),
                        {"name": display_name, "dept": dept_id, "eid": emp_id},
                    )
            finally:
                eng.dispose()

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                results_by_tenant: dict[str, dict[str, object]] = {}
                for label, tenant, db_url in (("A", tenant_a, url_a), ("B", tenant_b, url_b)):
                    headers = _auth(
                        _login_tenant(client, username=tenant.initial_admin_username, tenant_id=tenant.tenant_id)
                    )
                    eng = create_engine(db_url, poolclass=NullPool)
                    try:
                        with eng.begin() as conn:
                            admin_emp_id = conn.execute(
                                text("SELECT id FROM employees WHERE account_id = :aid"),
                                {"aid": tenant.initial_admin_account_id},
                            ).scalar_one()
                    finally:
                        eng.dispose()

                    ds_id = _create_persistent_file_dataset(
                        client,
                        headers,
                        name=f"跨租户表{label}",
                        csv_text="collect_id,collector_emp_no,price\nR1,001,10\n",
                        selected_columns=[
                            {"index": 1, "name": "collect_id", "kind": "dimension"},
                            {"index": 2, "name": "collector_emp_no", "kind": "dimension"},
                            {"index": 3, "name": "price", "kind": "measure"},
                        ],
                        policies=[
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(admin_emp_id),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "row_scope_config": {},
                                "field_policies": {},
                                "allowed_operations": ["read", "run", "combine"],
                                "model_access_level": "summary",
                            }
                        ],
                    )
                    canvas = client.post(
                        f"{ANALYSIS}/canvases",
                        headers=headers,
                        json={
                            "name": f"租户{label}匹配",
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
                                        "id": "m",
                                        "type": "org_match",
                                        "config_version": 1,
                                        "config": {
                                            "mode": "employee_no",
                                            "left_key": "collector_emp_no",
                                            "include_primary_department": True,
                                        },
                                    },
                                ],
                                "edges": [_edge("src", "m")],
                            },
                        },
                    )
                    assert canvas.status_code == 200, canvas.text
                    run_resp = client.post(
                        f"{ANALYSIS}/canvases/{canvas.json()['id']}/execute",
                        headers=headers,
                        json={"version": 1, "run_id": str(uuid4())},
                    )
                    assert run_resp.status_code == 200, run_resp.text
                    results_by_tenant[label] = {n["node_id"]: n["rows"] for n in run_resp.json()["nodes"]}["m"][0]

                assert results_by_tenant["A"]["matched_employee_no"] == "001"
                assert results_by_tenant["A"]["matched_employee_name"] == "租户甲张敏"
                assert results_by_tenant["A"]["matched_current_primary_department"] == "销售一部"
                assert "租户乙王强" not in str(results_by_tenant["A"])

                assert results_by_tenant["B"]["matched_employee_no"] == "001"
                assert results_by_tenant["B"]["matched_employee_name"] == "租户乙王强"
                assert "租户甲张敏" not in str(results_by_tenant["B"])
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_org_match_enforces_per_domain_intersection_with_analysis_permissions(platform_admin_url: str) -> None:
    """PR #324 阻塞回归（ADR 0018）：org_match 按部门域求分析与组织读权交集，交集外 null、交集空 403。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        url_a = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key())

        sales1_id = tenant_a.departments["sales_1"]
        sales2_id = tenant_a.departments["sales_2"]
        # 张明在 sales_1 (001)，赵磊在 sales_2 (002)
        emp_a_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
        emp_b_id = sample.accounts["赵磊"].employee_ids_by_tenant["A"]
        # 运行者 1（王芳）：分析权在 sales_1，组织读权在 sales_1 与 sales_2 -> 交集仅 sales_1
        runner_partial_acc = sample.accounts["王芳"]
        runner_partial_id = runner_partial_acc.employee_ids_by_tenant["A"]
        # 运行者 2（陈静）：分析权在 sales_1，组织读权仅在 sales_2 -> 交集为空 -> 403
        runner_disjoint_acc = sample.accounts["陈静"]
        runner_disjoint_id = runner_disjoint_acc.employee_ids_by_tenant["A"]

        eng = create_engine(url_a, poolclass=NullPool)
        try:
            with eng.begin() as conn:
                admin_emp_id = conn.execute(
                    text("SELECT id FROM employees WHERE account_id = :aid"),
                    {"aid": tenant_a.initial_admin_account_id},
                ).scalar_one()
                conn.execute(
                    text("UPDATE employees SET employee_no = '001', primary_department_id = :d WHERE id = :e"),
                    {"d": sales1_id, "e": emp_a_id},
                )
                conn.execute(
                    text("UPDATE employees SET employee_no = '002', primary_department_id = :d WHERE id = :e"),
                    {"d": sales2_id, "e": emp_b_id},
                )
                # 清除两运行者原有种子角色，精确构造跨域分权矩阵
                for uid in (runner_partial_id, runner_disjoint_id):
                    conn.execute(text("DELETE FROM employee_role_assignments WHERE employee_id = :e"), {"e": uid})
                    conn.execute(text("DELETE FROM employee_direct_grants WHERE employee_id = :e"), {"e": uid})
                    conn.execute(text("DELETE FROM user_group_members WHERE employee_id = :e"), {"e": uid})
                    conn.execute(
                        text("UPDATE employees SET primary_department_id = :d WHERE id = :e"),
                        {"d": tenant_a.departments["finance"], "e": uid},
                    )
        finally:
            eng.dispose()

        analysis_perms = [
            ANALYSIS_DATASET_READ,
            ANALYSIS_CANVAS_READ,
            ANALYSIS_CANVAS_MANAGE,
            ANALYSIS_CANVAS_EXECUTE,
        ]
        # 王芳：sales_1 持有分析权 + 组织读权；sales_2 仅持有组织读权（无分析权）
        _grant_tenant_role(
            url_a, employee_id=runner_partial_id, department_id=sales1_id, permission_codes=analysis_perms
        )
        _grant_tenant_role(
            url_a,
            employee_id=runner_partial_id,
            department_id=sales1_id,
            permission_codes=[USER_EMPLOYEE_READ, ORG_DEPARTMENT_READ],
        )
        _grant_tenant_role(
            url_a,
            employee_id=runner_partial_id,
            department_id=sales2_id,
            permission_codes=[USER_EMPLOYEE_READ, ORG_DEPARTMENT_READ],
        )
        # 陈静：sales_1 持有分析权，sales_2 仅持有组织读权 -> 同域交集为空
        _grant_tenant_role(
            url_a, employee_id=runner_disjoint_id, department_id=sales1_id, permission_codes=analysis_perms
        )
        _grant_tenant_role(
            url_a,
            employee_id=runner_disjoint_id,
            department_id=sales2_id,
            permission_codes=[USER_EMPLOYEE_READ, ORG_DEPARTMENT_READ],
        )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                admin_h = _auth(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                partial_h = _auth(
                    _login_tenant(client, username=runner_partial_acc.username, tenant_id=tenant_a.tenant_id)
                )
                disjoint_h = _auth(
                    _login_tenant(client, username=runner_disjoint_acc.username, tenant_id=tenant_a.tenant_id)
                )

                csv_text = f"collect_id,emp_no,dept_id,price\nR1,001,{sales1_id},10\nR2,002,{sales2_id},20\n"
                ds_id = _create_persistent_file_dataset(
                    client,
                    admin_h,
                    name="逐域交集核验表",
                    csv_text=csv_text,
                    selected_columns=[
                        {"index": 1, "name": "collect_id", "kind": "dimension"},
                        {"index": 2, "name": "emp_no", "kind": "dimension"},
                        {"index": 3, "name": "dept_id", "kind": "dimension"},
                        {"index": 4, "name": "price", "kind": "measure"},
                    ],
                    policies=[
                        {
                            "project_id": None,
                            "grantee_type": "employee",
                            "grantee_id": str(uid),
                            "effect": "allow",
                            "row_scope_mode": "all_rows",
                            "row_scope_config": {},
                            "field_policies": {},
                            "allowed_operations": ["read", "run", "combine"],
                            "model_access_level": "summary",
                        }
                        for uid in (admin_emp_id, runner_partial_id, runner_disjoint_id)
                    ],
                )

                emp_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={
                        "name": "逐域交集员工匹配画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "m",
                                    "type": "org_match",
                                    "config_version": 1,
                                    "config": {
                                        "mode": "employee_no",
                                        "left_key": "emp_no",
                                        "include_primary_department": True,
                                    },
                                },
                            ],
                            "edges": [_edge("src", "m")],
                        },
                    },
                )
                assert emp_canvas.status_code == 200, emp_canvas.text
                emp_canvas_id = emp_canvas.json()["id"]

                dept_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=admin_h,
                    json={
                        "name": "逐域交集部门匹配画布",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {"id": "src", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                                {
                                    "id": "m",
                                    "type": "org_match",
                                    "config_version": 1,
                                    "config": {
                                        "mode": "department",
                                        "left_key": "dept_id",
                                        "department_match_by": "id",
                                    },
                                },
                            ],
                            "edges": [_edge("src", "m")],
                        },
                    },
                )
                assert dept_canvas.status_code == 200, dept_canvas.text
                dept_canvas_id = dept_canvas.json()["id"]

                versions: dict[str, int] = {}
                for cid in (emp_canvas_id, dept_canvas_id):
                    share = client.put(
                        f"{ANALYSIS}/internal-shares/canvas/{cid}",
                        headers=admin_h,
                        json={
                            "expected_version": 1,
                            "items": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(runner_partial_id),
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                    "can_edit": False,
                                    "can_export": True,
                                    "can_reshare": False,
                                },
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": str(runner_disjoint_id),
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
                    assert share.status_code == 200, share.text
                    versions[cid] = share.json()["asset_version"]

                # 1. 王芳（交集仅 sales_1）：sales_1 命中，越域 sales_2 员工/部门均输出 null
                p_emp = client.post(
                    f"{ANALYSIS}/canvases/{emp_canvas_id}/execute",
                    headers=partial_h,
                    json={"version": versions[emp_canvas_id], "run_id": str(uuid4())},
                )
                assert p_emp.status_code == 200, p_emp.text
                rows_by_id = {r["collect_id"]: r for r in {n["node_id"]: n["rows"] for n in p_emp.json()["nodes"]}["m"]}
                assert rows_by_id["R1"]["matched_employee_no"] == "001"
                assert rows_by_id["R1"]["matched_current_primary_department"] == "销售一部"
                assert rows_by_id["R2"]["matched_employee_no"] is None
                assert rows_by_id["R2"]["matched_employee_name"] is None
                assert rows_by_id["R2"]["matched_current_primary_department"] is None

                p_dept = client.post(
                    f"{ANALYSIS}/canvases/{dept_canvas_id}/execute",
                    headers=partial_h,
                    json={"version": versions[dept_canvas_id], "run_id": str(uuid4())},
                )
                assert p_dept.status_code == 200, p_dept.text
                d_rows = {r["collect_id"]: r for r in {n["node_id"]: n["rows"] for n in p_dept.json()["nodes"]}["m"]}
                assert d_rows["R1"]["matched_department_name"] == "销售一部"
                assert d_rows["R2"]["matched_department_id"] is None
                assert d_rows["R2"]["matched_department_name"] is None

                # 2. 陈静（分析权在 sales_1、组织读权仅在 sales_2 -> 同域交集为空）：员工与部门匹配均直接 403
                d_emp = client.post(
                    f"{ANALYSIS}/canvases/{emp_canvas_id}/execute",
                    headers=disjoint_h,
                    json={"version": versions[emp_canvas_id], "run_id": str(uuid4())},
                )
                assert d_emp.status_code == 403, d_emp.text
                assert d_emp.json()["code"] == "PERMISSION_DENIED"

                d_dept = client.post(
                    f"{ANALYSIS}/canvases/{dept_canvas_id}/execute",
                    headers=disjoint_h,
                    json={"version": versions[dept_canvas_id], "run_id": str(uuid4())},
                )
                assert d_dept.status_code == 403, d_dept.text
                assert d_dept.json()["code"] == "PERMISSION_DENIED"
        finally:
            asyncio.run(cleanup_golden_sample(sample))
