"""#265 回归验收：画布列表 O(1) 批量授权、权限等价性、跨租户隔离、dataset_id 索引与资源错误分类零泄漏。"""

import asyncio
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import polars as pl
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.pool import NullPool

from app.core.secret_box import generate_encryption_key
from app.engine.analytics.isolation import IsolationError, LimitExceeded, WorkerCrashed
from app.main import create_app
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample

API = "/api/v1/tenant/analysis"


@contextmanager
def _count_tenant_queries(tenant_db_name: str) -> Generator[list[str]]:
    """统计落到目标租户库的实际 SQL 执行条数，用于验证画布列表 O(1) 常量查询。"""
    queries: list[str] = []

    def _before_cursor_execute(conn: Connection, _cursor: object, statement: str, *_args: object) -> None:
        if getattr(conn.engine.url, "database", None) == tenant_db_name:
            queries.append(statement)

    event.listen(Engine, "before_cursor_execute", _before_cursor_execute)
    try:
        yield queries
    finally:
        event.remove(Engine, "before_cursor_execute", _before_cursor_execute)


def _canvas_def(dataset_id: str) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "nodes": [
            {"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset_id}},
            {"id": "out", "type": "output", "config_version": 1, "config": {}},
        ],
        "edges": [
            {
                "id": "e1",
                "source": "root",
                "source_port": "output",
                "target": "out",
                "target_port": "main",
                "ordinal": 0,
            }
        ],
    }


def _grant_analysis_perms(local_engine: Engine, role_ids: list[UUID]) -> None:
    perms = (
        "analysis:dataset:read",
        "analysis:canvas:read",
        "analysis:canvas:manage",
        "analysis:canvas:execute",
        "org:department:read",
        "user:employee:read",
    )
    with local_engine.begin() as conn:
        for role_id in role_ids:
            for perm in perms:
                conn.execute(
                    text(
                        "INSERT INTO role_permissions(role_id, permission_code) "
                        "VALUES (:role, :perm) ON CONFLICT DO NOTHING"
                    ),
                    {"role": role_id, "perm": perm},
                )


def test_canvas_list_batch_authorization_query_count_equivalence_isolation_and_index(
    platform_admin_url: str,
) -> None:
    """验证 #265 第 7 项：画布列表 O(1) 查询次数、权限等价性、跨租户隔离与 dataset_id 索引删除校验。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        local_a = create_engine(make_url(url).set(database=tenant_a.database_name), poolclass=NullPool)
        try:
            _grant_analysis_perms(local_a, [tenant_a.roles["dept_manager"], tenant_a.roles["staff"]])

            # 1. 核验租户库迁移已为 analysis_canvas_datasets.dataset_id 建好索引
            with local_a.connect() as conn:
                idx_def = conn.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE schemaname = 'public' AND tablename = 'analysis_canvas_datasets' "
                        "AND indexname = 'ix_analysis_canvas_datasets_dataset_id'"
                    )
                ).scalar_one_or_none()
            assert idx_def is not None
            assert "(dataset_id)" in idx_def

            app = create_app(settings=_make_settings(url, secrets.token_hex(32), generate_encryption_key()))
            with TestClient(app, base_url="https://testserver") as client:
                admin_a = _auth(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                admin_b = _auth(
                    _login_tenant(client, username=tenant_b.initial_admin_username, tenant_id=tenant_b.tenant_id)
                )
                li_hua = _auth(
                    _login_tenant(client, username=sample.accounts["李华"].username, tenant_id=tenant_a.tenant_id)
                )
                zhao_lei = _auth(
                    _login_tenant(client, username=sample.accounts["赵磊"].username, tenant_id=tenant_a.tenant_id)
                )
                wang_fang = _auth(
                    _login_tenant(client, username=sample.accounts["王芳"].username, tenant_id=tenant_a.tenant_id)
                )

                emp_li = str(sample.accounts["李华"].employee_ids_by_tenant["A"])
                emp_zhao = str(sample.accounts["赵磊"].employee_ids_by_tenant["A"])
                dept_east = str(tenant_a.departments["east"])
                dept_sales_1 = str(tenant_a.departments["sales_1"])
                dept_sales_2 = str(tenant_a.departments["sales_2"])

                # 准备两个独立旧授权数据集（一个对全员可读，一个仅管理员可读）
                ds_shared = client.post(
                    f"{API}/datasets",
                    headers=admin_a,
                    json={
                        "name": "公共部门数据集",
                        "definition": {"kind": "departments"},
                        "grants": [
                            {
                                "grantee_type": "department",
                                "grantee_id": dept_east,
                                "include_descendants": True,
                                "access_level": "read",
                            }
                        ],
                    },
                )
                assert ds_shared.status_code == 200, ds_shared.text
                ds_shared_id = ds_shared.json()["id"]

                ds_private = client.post(
                    f"{API}/datasets",
                    headers=admin_a,
                    json={"name": "仅管理员数据集", "definition": {"kind": "departments"}, "grants": []},
                )
                assert ds_private.status_code == 200, ds_private.text
                ds_private_id = ds_private.json()["id"]

                # 准备项目 1（活跃：李华 analyst、赵磊 viewer）与项目 2（归档：李华 editor）
                proj1 = client.post(
                    f"{API}/projects",
                    headers=admin_a,
                    json={
                        "name": "活跃分析项目",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": emp_li, "role": "analyst"},
                            {"grantee_type": "employee", "grantee_id": emp_zhao, "role": "viewer"},
                        ],
                    },
                )
                assert proj1.status_code == 200, proj1.text
                proj1_id = proj1.json()["id"]

                proj2 = client.post(
                    f"{API}/projects",
                    headers=admin_a,
                    json={
                        "name": "即将归档项目",
                        "members": [{"grantee_type": "employee", "grantee_id": emp_li, "role": "editor"}],
                    },
                )
                assert proj2.status_code == 200, proj2.text
                proj2_id = proj2.json()["id"]

                # 基线阶段（2 张画布：1 张带协作者的独立画布 + 1 张项目画布）
                c_standalone = client.post(
                    f"{API}/canvases",
                    headers=admin_a,
                    json={"name": "基线独立画布", "definition": _canvas_def(ds_shared_id)},
                )
                assert c_standalone.status_code == 200, c_standalone.text
                c_standalone_id = c_standalone.json()["id"]
                assert (
                    client.put(
                        f"{API}/internal-shares/canvas/{c_standalone_id}",
                        headers=admin_a,
                        json={
                            "expected_version": 1,
                            "items": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": emp_li,
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                    "can_edit": True,
                                    "can_export": True,
                                    "can_reshare": False,
                                },
                                {
                                    "grantee_type": "department",
                                    "grantee_id": dept_sales_2,
                                    "include_descendants": False,
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                    "can_edit": False,
                                    "can_export": True,
                                    "can_reshare": False,
                                },
                            ],
                        },
                    ).status_code
                    == 200
                )

                c_proj1 = client.post(
                    f"{API}/canvases",
                    headers=admin_a,
                    json={"name": "基线项目画布", "project_id": proj1_id, "definition": _canvas_def(ds_shared_id)},
                )
                assert c_proj1.status_code == 200, c_proj1.text
                c_proj1_id = c_proj1.json()["id"]

                # 预热首查（确保连接池/权限缓存稳定），然后测 2 张画布时的查询次数
                assert client.get(f"{API}/canvases", headers=admin_a).status_code == 200
                with _count_tenant_queries(tenant_a.database_name) as q_small_admin:
                    resp_small_admin = client.get(f"{API}/canvases", headers=admin_a)
                assert resp_small_admin.status_code == 200
                assert len(resp_small_admin.json()["items"]) == 2

                with _count_tenant_queries(tenant_a.database_name) as q_small_li:
                    resp_small_li = client.get(f"{API}/canvases", headers=li_hua)
                assert resp_small_li.status_code == 200
                assert len(resp_small_li.json()["items"]) == 2

                # 扩容阶段：新增 10 张多样化画布（独立画布、部门含下级授权、受阻依赖、李华自建、项目与归档画布）
                extra_canvas_ids: list[str] = []
                for idx in range(5):
                    r = client.post(
                        f"{API}/canvases",
                        headers=admin_a,
                        json={"name": f"批量独立画布{idx}", "definition": _canvas_def(ds_shared_id)},
                    )
                    assert r.status_code == 200, r.text
                    cid = r.json()["id"]
                    extra_canvas_ids.append(cid)
                    assert (
                        client.put(
                            f"{API}/internal-shares/canvas/{cid}",
                            headers=admin_a,
                            json={
                                "expected_version": 1,
                                "items": [
                                    {
                                        "grantee_type": "department",
                                        "grantee_id": dept_east,
                                        "include_descendants": True,
                                        "can_view": True,
                                        "can_interact": True,
                                        "can_run": True,
                                        "can_edit": False,
                                        "can_export": True,
                                        "can_reshare": False,
                                    }
                                ],
                            },
                        ).status_code
                        == 200
                    )

                # 依赖仅管理员可读数据集的画布：虽然把画布授权给李华，但李华因依赖数据集无读权必须看不见
                c_dep_blocked = client.post(
                    f"{API}/canvases",
                    headers=admin_a,
                    json={"name": "依赖受阻画布", "definition": _canvas_def(ds_private_id)},
                )
                assert c_dep_blocked.status_code == 200, c_dep_blocked.text
                c_dep_blocked_id = c_dep_blocked.json()["id"]
                assert (
                    client.put(
                        f"{API}/internal-shares/canvas/{c_dep_blocked_id}",
                        headers=admin_a,
                        json={
                            "expected_version": 1,
                            "items": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": emp_li,
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                    "can_edit": True,
                                    "can_export": True,
                                    "can_reshare": False,
                                }
                            ],
                        },
                    ).status_code
                    == 200
                )

                # 李华自建并把赵磊（sales_2，不在李华只读范围）与 sales_1 部门设为协作者，验证 "不可见" 展示名
                c_li_owned = client.post(
                    f"{API}/canvases",
                    headers=li_hua,
                    json={"name": "李华自建独立画布", "definition": _canvas_def(ds_shared_id)},
                )
                assert c_li_owned.status_code == 200, c_li_owned.text
                c_li_owned_id = c_li_owned.json()["id"]
                assert (
                    client.put(
                        f"{API}/internal-shares/canvas/{c_li_owned_id}",
                        headers=li_hua,
                        json={
                            "expected_version": 1,
                            "items": [
                                {
                                    "grantee_type": "employee",
                                    "grantee_id": emp_zhao,
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                    "can_edit": False,
                                    "can_export": True,
                                    "can_reshare": False,
                                },
                                {
                                    "grantee_type": "department",
                                    "grantee_id": dept_sales_1,
                                    "include_descendants": False,
                                    "can_view": True,
                                    "can_interact": True,
                                    "can_run": True,
                                    "can_edit": False,
                                    "can_export": True,
                                    "can_reshare": False,
                                },
                            ],
                        },
                    ).status_code
                    == 200
                )

                # 李华在项目 1 自建画布（analyst 自建可编辑），并在项目 2 建画布后归档项目 2（归档后不可编辑）
                c_proj1_li = client.post(
                    f"{API}/canvases",
                    headers=li_hua,
                    json={"name": "李华项目内自建", "project_id": proj1_id, "definition": _canvas_def(ds_shared_id)},
                )
                assert c_proj1_li.status_code == 200, c_proj1_li.text
                c_proj1_li_id = c_proj1_li.json()["id"]

                c_proj2 = client.post(
                    f"{API}/canvases",
                    headers=li_hua,
                    json={"name": "归档项目画布", "project_id": proj2_id, "definition": _canvas_def(ds_shared_id)},
                )
                assert c_proj2.status_code == 200, c_proj2.text
                c_proj2_id = c_proj2.json()["id"]

                c_proj1_extra = client.post(
                    f"{API}/canvases",
                    headers=admin_a,
                    json={"name": "项目补充画布", "project_id": proj1_id, "definition": _canvas_def(ds_shared_id)},
                )
                assert c_proj1_extra.status_code == 200, c_proj1_extra.text

                assert (
                    client.patch(
                        f"{API}/projects/{proj2_id}",
                        headers=admin_a,
                        json={"version": 1, "status": "archived"},
                    ).status_code
                    == 200
                )

                # 测量 12 张画布下的 SQL 查询次数：相比 2 张画布最多多 1 条（新增他人独立画布触发批量查表）
                with _count_tenant_queries(tenant_a.database_name) as q_large_admin:
                    resp_large_admin = client.get(f"{API}/canvases", headers=admin_a)
                assert resp_large_admin.status_code == 200
                assert len(resp_large_admin.json()["items"]) == 11  # 不含李华未共享给管理员的自建独立画布
                assert len(q_large_admin) <= len(q_small_admin) + 1, (
                    f"画布数增加后 SQL 条数异常增长：{len(q_small_admin)} -> {len(q_large_admin)}"
                )

                with _count_tenant_queries(tenant_a.database_name) as q_large_li:
                    resp_large_li = client.get(f"{API}/canvases", headers=li_hua)
                assert resp_large_li.status_code == 200
                assert len(q_large_li) <= len(q_small_li) + 3  # 新增 owned grants 最多多 3 条批量查询，与画布数 N 无关

                # 再追加 6 张画布（3 张管理员独立画布 + 3 张李华自建画布），断言 SQL 条数严格保持常量相等（零 N+1）
                for idx in range(3):
                    r_a = client.post(
                        f"{API}/canvases",
                        headers=admin_a,
                        json={"name": f"二轮独立画布A{idx}", "definition": _canvas_def(ds_shared_id)},
                    )
                    assert r_a.status_code == 200, r_a.text
                    r_l = client.post(
                        f"{API}/canvases",
                        headers=li_hua,
                        json={"name": f"二轮独立画布L{idx}", "definition": _canvas_def(ds_shared_id)},
                    )
                    assert r_l.status_code == 200, r_l.text
                with _count_tenant_queries(tenant_a.database_name) as q_xlarge_admin:
                    resp_xlarge_admin = client.get(f"{API}/canvases", headers=admin_a)
                assert resp_xlarge_admin.status_code == 200
                assert len(resp_xlarge_admin.json()["items"]) == 14
                assert len(q_xlarge_admin) == len(q_large_admin)

                with _count_tenant_queries(tenant_a.database_name) as q_xlarge_li:
                    resp_xlarge_li = client.get(f"{API}/canvases", headers=li_hua)
                assert resp_xlarge_li.status_code == 200
                assert len(q_xlarge_li) == len(q_large_li)

                # 2. 逐角色权限等价性：GET /canvases 与逐条 GET /canvases/{id} 完全一致
                for headers in (admin_a, li_hua, zhao_lei, wang_fang):
                    listed = client.get(f"{API}/canvases", headers=headers)
                    assert listed.status_code == 200, listed.text
                    list_items = listed.json()["items"]
                    for item in list_items:
                        single = client.get(f"{API}/canvases/{item['id']}", headers=headers)
                        assert single.status_code == 200, single.text
                        assert single.json() == item

                li_by_id = {item["id"]: item for item in resp_large_li.json()["items"]}
                assert c_dep_blocked_id not in li_by_id
                assert li_by_id[c_standalone_id]["can_edit"] is True
                assert li_by_id[c_standalone_id]["is_owner"] is False
                assert li_by_id[c_standalone_id]["can_reshare"] is False
                assert li_by_id[c_standalone_id]["share_count"] == 0
                assert li_by_id[c_proj1_id]["can_edit"] is False
                assert li_by_id[c_proj1_li_id]["can_edit"] is True
                assert li_by_id[c_proj1_li_id]["is_owner"] is True
                assert li_by_id[c_proj2_id]["can_edit"] is False  # 归档项目不可编辑
                assert li_by_id[c_li_owned_id]["is_owner"] is True
                assert li_by_id[c_li_owned_id]["share_count"] == 2
                li_shares_resp = client.get(f"{API}/internal-shares/canvas/{c_li_owned_id}", headers=li_hua)
                assert li_shares_resp.status_code == 200, li_shares_resp.text
                li_grant_names = {g["grantee_id"]: g["display_name"] for g in li_shares_resp.json()["items"]}
                assert li_grant_names[emp_zhao] == "不可见用户"
                assert li_grant_names[dept_sales_1] == "销售一部"

                zhao_items = {
                    item["id"]: item for item in client.get(f"{API}/canvases", headers=zhao_lei).json()["items"]
                }
                assert c_standalone_id in zhao_items
                assert zhao_items[c_standalone_id]["can_edit"] is False
                assert c_proj1_id in zhao_items
                assert zhao_items[c_proj1_id]["can_edit"] is False
                assert c_proj2_id not in zhao_items
                assert c_dep_blocked_id not in zhao_items

                # 3. 跨租户隔离：租户 B 看不到租户 A 的任何画布
                assert client.get(f"{API}/canvases", headers=admin_b).json()["items"] == []
                assert client.get(f"{API}/canvases/{c_standalone_id}", headers=admin_b).status_code == 404

                # 4. 数据集删除前引用检查（命中 ix_analysis_canvas_datasets_dataset_id）
                blocked_del = client.delete(f"{API}/datasets/{ds_private_id}?version=1", headers=admin_a)
                assert blocked_del.status_code == 422
                assert blocked_del.json()["code"] == "VALIDATION_FAILED"
                assert "引用" in blocked_del.json()["message"]

                assert client.delete(f"{API}/canvases/{c_dep_blocked_id}?version=2", headers=admin_a).status_code == 200
                ok_del = client.delete(f"{API}/datasets/{ds_private_id}?version=1", headers=admin_a)
                assert ok_del.status_code == 200, ok_del.text
        finally:
            local_a.dispose()
            asyncio.run(cleanup_golden_sample(sample))


def test_resource_limit_error_classification_and_zero_leakage(platform_admin_url: str) -> None:
    """验证 #265 第 5 项：超时、资源超限、隔离失败、进程崩溃与无效输入准确分码，且绝不泄露代码、明细或内部异常。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        try:
            app = create_app(settings=_make_settings(url, secrets.token_hex(32), generate_encryption_key()))
            with TestClient(app, base_url="https://testserver") as client:
                owner = _auth(
                    _login_tenant(client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                )
                ds = client.post(
                    f"{API}/datasets",
                    headers=owner,
                    json={"name": "部门目录", "definition": {"kind": "departments"}, "grants": []},
                )
                assert ds.status_code == 200, ds.text
                ds_id = ds.json()["id"]

                canvas_body = {
                    "name": "错误分类测试",
                    "definition": {
                        "schema_version": 2,
                        "nodes": [
                            {"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": ds_id}},
                            {
                                "id": "filtered",
                                "type": "filter",
                                "config_version": 1,
                                "config": {"column": "name", "parameter": "dept_kw", "op": "eq"},
                            },
                        ],
                        "edges": [
                            {
                                "id": "e1",
                                "source": "root",
                                "source_port": "output",
                                "target": "filtered",
                                "target_port": "main",
                                "ordinal": 0,
                            }
                        ],
                    },
                    "is_recipe": True,
                    "parameters": [{"name": "dept_kw", "kind": "dimension"}],
                }
                created = client.post(f"{API}/canvases", headers=owner, json=canvas_body)
                assert created.status_code == 200, created.text
                canvas_id = created.json()["id"]
                execute_url = f"{API}/canvases/{canvas_id}/execute"

                secret_code_token = "SECRET_USER_CODE_7741"
                secret_row_token = "SECRET_ROW_VALUE_9981"
                secret_tb_token = "Traceback internal_secret_frame_5512"

                cases: list[tuple[Exception, int, str]] = [
                    (TimeoutError(f"{secret_code_token} {secret_tb_token}"), 422, "ANALYSIS_TIMEOUT"),
                    (LimitExceeded(f"{secret_row_token} {secret_tb_token}"), 422, "ANALYSIS_LIMIT"),
                    (IsolationError(f"{secret_tb_token}"), 503, "ANALYSIS_ISOLATION"),
                    (WorkerCrashed(f"{secret_code_token} {secret_row_token} {secret_tb_token}"), 500, "INTERNAL_ERROR"),
                    (
                        pl.exceptions.ComputeError(f"{secret_code_token} {secret_row_token} {secret_tb_token}"),
                        422,
                        "VALIDATION_FAILED",
                    ),
                ]
                for exc, expected_status, expected_code in cases:
                    with patch("app.modules.analysis.validation.run", side_effect=exc):
                        resp = client.post(
                            execute_url,
                            headers=owner,
                            json={"version": 1, "parameters": {"dept_kw": "销售一部"}},
                        )
                    assert resp.status_code == expected_status, (expected_code, resp.status_code, resp.text)
                    body = resp.json()
                    assert body["code"] == expected_code, body
                    for leaked in (secret_code_token, secret_row_token, secret_tb_token, "Traceback", "销售一部"):
                        assert leaked not in resp.text
                    if expected_code == "VALIDATION_FAILED":
                        assert "资源限制" not in body["message"]

                # 真实参数类型无效输入（不 patch）：返回 VALIDATION_FAILED 且不泄露内部明细
                bad_param = client.post(
                    execute_url,
                    headers=owner,
                    json={"version": 1, "parameters": {"dept_kw": 12345}},
                )
                assert bad_param.status_code == 422
                assert bad_param.json()["code"] == "VALIDATION_FAILED"
                assert "Traceback" not in bad_param.text

                # 真实进程超限探针：在 analysis.memory_mb=64 下触发真实 LimitExceeded -> ANALYSIS_LIMIT
                assert (
                    client.put(
                        "/api/v1/tenant/settings",
                        headers=owner,
                        json={
                            "expected_version": 1,
                            "changes": [{"key": "analysis.memory_mb", "action": "set", "value": 64}],
                        },
                    ).status_code
                    == 200
                )
                worker = Path(__file__).resolve().parents[1] / "fixtures/analysis_memory/worker.py"
                with patch("app.engine.analytics.isolation.__file__", str(worker)):
                    real_limit = client.post(
                        execute_url,
                        headers=owner,
                        json={"version": 1, "parameters": {"dept_kw": "销售一部"}},
                    )
                assert real_limit.status_code == 422, real_limit.text
                assert real_limit.json()["code"] == "ANALYSIS_LIMIT"
                assert "销售一部" not in real_limit.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))
