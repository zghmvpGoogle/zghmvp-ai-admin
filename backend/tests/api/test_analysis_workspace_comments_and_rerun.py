"""工作台、项目共享协作、节点评论、配方重跑、版本冲突与撤权失效全链路 API 测试（P1-09 / #316）。"""

import asyncio
import base64
import secrets
from pathlib import Path

import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
)
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.db.tenant.audit import TenantAuditEvent
from app.main import create_app
from tests.api.test_analysis_chat import ANALYSIS
from tests.api.test_analysis_projects_and_policies_api import _grant_tenant_role
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _file_columns() -> list[dict[str, object]]:
    return [
        {"index": 1, "name": "collect_id", "kind": "dimension", "label": "采集编号", "field_id": "collect_id"},
        {"index": 2, "name": "city", "kind": "dimension", "label": "城市", "field_id": "city"},
        {"index": 3, "name": "store", "kind": "dimension", "label": "门店", "field_id": "store"},
        {"index": 4, "name": "price", "kind": "measure", "label": "价格", "field_id": "price"},
    ]


def _recipe_definition(dataset_id: str) -> dict[str, object]:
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
                "id": "city_filter",
                "type": "filter",
                "config_version": 1,
                "config": {"column": "city", "op": "eq", "parameter": "target_city"},
            },
            {
                "id": "agg_price",
                "type": "aggregate",
                "config_version": 1,
                "config": {
                    "groups": ["city"],
                    "measures": [
                        {"op": "sum", "column": "price", "alias": "price_sum"},
                        {"op": "avg", "column": "price", "alias": "price_avg"},
                        {"op": "count", "alias": "row_cnt"},
                    ],
                },
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "root",
                "source_port": "output",
                "target": "city_filter",
                "target_port": "main",
                "ordinal": 0,
            },
            {
                "id": "e2",
                "source": "city_filter",
                "source_port": "output",
                "target": "agg_price",
                "target_port": "main",
                "ordinal": 0,
            },
        ],
    }


def _find_node(payload: dict[str, object], node_id: str) -> dict[str, object]:
    nodes = payload["nodes"]
    assert isinstance(nodes, list)
    for item in nodes:
        if isinstance(item, dict) and item.get("node_id") == node_id:
            return item
    raise AssertionError(f"未找到节点输出：{node_id}")


def test_workspace_project_sharing_comments_and_revocation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """覆盖：项目角色（owner/editor/viewer）边界、独立分析隔离、节点评论 CRUD/权限/审计与撤权即刻失效。"""
    storage_root = tmp_path / "files_comments"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key()).model_copy(
            update={"file_storage_root": storage_root}
        )

        # 四个协作角色：
        # - owner_acc（李华）：项目负责人 + 数据集管理
        # - editor_acc（赵磊）：项目编辑者
        # - viewer_a_acc（王芳）：项目查看者 A（仅读权，可评论、仅可处理本人评论，不可改画布或执行）
        # - viewer_b_acc（陈静）：项目查看者 B（不可处理查看者 A 评论）
        # - outsider_acc（张明）：非项目成员（零可见，所有项目画布/评论返回 404）
        owner_acc = sample.accounts["李华"]
        editor_acc = sample.accounts["赵磊"]
        viewer_a_acc = sample.accounts["王芳"]
        viewer_b_acc = sample.accounts["陈静"]
        outsider_acc = sample.accounts["张明"]

        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        editor_emp = editor_acc.employee_ids_by_tenant["A"]
        viewer_a_emp = viewer_a_acc.employee_ids_by_tenant["A"]
        viewer_b_emp = viewer_b_acc.employee_ids_by_tenant["A"]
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
            department_id=dept1,
            permission_codes=[
                ANALYSIS_DATASET_READ,
                ANALYSIS_CANVAS_READ,
                ANALYSIS_CANVAS_MANAGE,
                ANALYSIS_CANVAS_EXECUTE,
            ],
        )
        for emp in (viewer_a_emp, viewer_b_emp, outsider_emp):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp,
                department_id=dept2,
                permission_codes=[
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_EXECUTE,
                ],
            )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_h = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))
                editor_h = _auth(_login_tenant(client, username=editor_acc.username, tenant_id=tenant_a.tenant_id))
                viewer_a_h = _auth(_login_tenant(client, username=viewer_a_acc.username, tenant_id=tenant_a.tenant_id))
                viewer_b_h = _auth(_login_tenant(client, username=viewer_b_acc.username, tenant_id=tenant_a.tenant_id))
                outsider_h = _auth(_login_tenant(client, username=outsider_acc.username, tenant_id=tenant_a.tenant_id))

                # 1. 创建分析项目并配置 editor / viewer A / viewer B
                proj_resp = client.post(
                    f"{ANALYSIS}/projects",
                    headers=owner_h,
                    json={
                        "name": "华东市场协作项目",
                        "description": "多角色共享分析",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(editor_emp), "role": "editor"},
                            {"grantee_type": "employee", "grantee_id": str(viewer_a_emp), "role": "viewer"},
                            {"grantee_type": "employee", "grantee_id": str(viewer_b_emp), "role": "viewer"},
                        ],
                    },
                )
                assert proj_resp.status_code == 200, proj_resp.text
                project_id = proj_resp.json()["id"]
                project_ver = proj_resp.json()["version"]

                # 2. 分别创建项目内文件数据集与独立分析文件数据集
                csv_text = "collect_id,city,store,price\nR1,华东一城,甲店,10\nR2,华东一城,乙店,30\n"
                proj_ds_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=owner_h,
                    json={
                        "name": "项目市场采集表",
                        "project_id": project_id,
                        "original_filename": "proj_quotes.csv",
                        "batch_label": "批次 A",
                        "xlsx": _b64(csv_text),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": _file_columns(),
                    },
                )
                assert proj_ds_resp.status_code == 200, proj_ds_resp.text
                proj_ds_id = proj_ds_resp.json()["id"]

                # 为项目成员授予该项目数据集的读/运行权（不授 outsider）
                policy_resp = client.put(
                    f"{ANALYSIS}/datasets/{proj_ds_id}/policies",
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
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            }
                            for emp in (owner_emp, editor_emp, viewer_a_emp, viewer_b_emp)
                        ],
                    },
                )
                assert policy_resp.status_code == 200, policy_resp.text

                standalone_ds_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=owner_h,
                    json={
                        "name": "独立采集表",
                        "original_filename": "standalone.csv",
                        "batch_label": "独立批",
                        "xlsx": _b64(csv_text),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": _file_columns(),
                    },
                )
                assert standalone_ds_resp.status_code == 200, standalone_ds_resp.text
                standalone_ds_id = standalone_ds_resp.json()["id"]

                # 核对数据集项目/独立筛选与冲突参数校验
                proj_ds_list = client.get(f"{ANALYSIS}/datasets", headers=owner_h, params={"project_id": project_id})
                assert proj_ds_list.status_code == 200
                assert any(d["id"] == proj_ds_id for d in proj_ds_list.json()["items"])
                standalone_ds_list = client.get(
                    f"{ANALYSIS}/datasets", headers=owner_h, params={"standalone_only": "true"}
                )
                assert standalone_ds_list.status_code == 200
                assert {d["id"] for d in standalone_ds_list.json()["items"]} >= {standalone_ds_id}
                assert all(d["id"] != proj_ds_id for d in standalone_ds_list.json()["items"])
                conflict_ds_filter = client.get(
                    f"{ANALYSIS}/datasets",
                    headers=owner_h,
                    params={"project_id": project_id, "standalone_only": "true"},
                )
                assert conflict_ds_filter.status_code == 422

                # 3. 分别创建项目内画布与独立分析画布
                proj_canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "name": "项目协作分析画布",
                        "project_id": project_id,
                        "is_recipe": True,
                        "parameters": [{"name": "target_city", "kind": "dimension"}],
                        "definition": _recipe_definition(proj_ds_id),
                    },
                )
                assert proj_canvas_resp.status_code == 200, proj_canvas_resp.text
                proj_canvas_id = proj_canvas_resp.json()["id"]

                standalone_canvas_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "name": "独立价格探索画布",
                        "is_recipe": False,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "root",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": standalone_ds_id},
                                }
                            ],
                            "edges": [],
                        },
                    },
                )
                assert standalone_canvas_resp.status_code == 200, standalone_canvas_resp.text
                standalone_canvas_id = standalone_canvas_resp.json()["id"]

                # 项目内画布与独立分析严格隔离筛选
                list_proj = client.get(f"{ANALYSIS}/canvases", headers=owner_h, params={"project_id": project_id})
                assert list_proj.status_code == 200
                assert [c["id"] for c in list_proj.json()["items"]] == [proj_canvas_id]

                list_standalone = client.get(
                    f"{ANALYSIS}/canvases", headers=owner_h, params={"standalone_only": "true"}
                )
                assert list_standalone.status_code == 200
                assert [c["id"] for c in list_standalone.json()["items"]] == [standalone_canvas_id]

                assert (
                    client.get(
                        f"{ANALYSIS}/canvases",
                        headers=owner_h,
                        params={"project_id": project_id, "standalone_only": "true"},
                    ).status_code
                    == 422
                )

                # Viewer 可读项目画布但不可运行，Editor 可编辑/运行，Outsider 不可见（404）
                viewer_get = client.get(f"{ANALYSIS}/canvases/{proj_canvas_id}", headers=viewer_a_h)
                assert viewer_get.status_code == 200
                assert viewer_get.json()["can_edit"] is False
                viewer_exec = client.post(
                    f"{ANALYSIS}/canvases/{proj_canvas_id}/execute",
                    headers=viewer_a_h,
                    json={"version": 1, "parameters": {"target_city": "华东一城"}},
                )
                assert viewer_exec.status_code == 403
                assert viewer_exec.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                outsider_get = client.get(f"{ANALYSIS}/canvases/{proj_canvas_id}", headers=outsider_h)
                assert outsider_get.status_code == 404
                assert client.get(f"{ANALYSIS}/projects/{project_id}", headers=outsider_h).status_code == 404

                # 4. 节点评论 CRUD、节点存在性校验、权限边界与非成员隔离
                # 非成员查/建评论一律 404
                assert (
                    client.get(f"{ANALYSIS}/canvases/{proj_canvas_id}/comments", headers=outsider_h).status_code == 404
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{proj_canvas_id}/comments",
                        headers=outsider_h,
                        json={"node_id": "agg_price", "body": "越权评论"},
                    ).status_code
                    == 404
                )

                # 不存在的 node_id 返回 422
                bad_node_resp = client.post(
                    f"{ANALYSIS}/canvases/{proj_canvas_id}/comments",
                    headers=viewer_a_h,
                    json={"node_id": "nonexistent_node", "body": "指向不存在节点"},
                )
                assert bad_node_resp.status_code == 422
                assert bad_node_resp.json()["code"] == ErrorCode.VALIDATION_FAILED.value

                # 空白内容返回 422
                blank_resp = client.post(
                    f"{ANALYSIS}/canvases/{proj_canvas_id}/comments",
                    headers=viewer_a_h,
                    json={"node_id": "agg_price", "body": "   "},
                )
                assert blank_resp.status_code == 422

                # Viewer A 发表节点评论
                secret_comment_body = "核对甲店均价口径_UNIQUE_BODY_TEXT"
                c1_resp = client.post(
                    f"{ANALYSIS}/canvases/{proj_canvas_id}/comments",
                    headers=viewer_a_h,
                    json={"node_id": "agg_price", "body": secret_comment_body},
                )
                assert c1_resp.status_code == 200, c1_resp.text
                c1 = c1_resp.json()
                assert c1["node_id"] == "agg_price"
                assert c1["body"] == secret_comment_body
                assert c1["resolved"] is False
                assert c1["can_resolve"] is True
                assert c1["can_delete"] is True
                c1_id = c1["id"]

                # Viewer B 可读评论但不可解决或删除 Viewer A 的评论（403）
                vb_list = client.get(
                    f"{ANALYSIS}/canvases/{proj_canvas_id}/comments",
                    headers=viewer_b_h,
                    params={"node_id": "agg_price"},
                )
                assert vb_list.status_code == 200
                vb_data = vb_list.json()
                assert len(vb_data["items"]) == 1
                assert vb_data["items"][0]["can_resolve"] is False
                assert vb_data["items"][0]["can_delete"] is False
                assert vb_data["counts_by_node"] == {"agg_price": 1}
                assert vb_data["unresolved_counts_by_node"] == {"agg_price": 1}

                assert (
                    client.patch(
                        f"{ANALYSIS}/canvases/{proj_canvas_id}/comments/{c1_id}",
                        headers=viewer_b_h,
                        json={"resolved": True},
                    ).status_code
                    == 403
                )
                assert (
                    client.delete(
                        f"{ANALYSIS}/canvases/{proj_canvas_id}/comments/{c1_id}",
                        headers=viewer_b_h,
                    ).status_code
                    == 403
                )

                # 作者（Viewer A）可解决并重新打开自己的评论
                resolve_resp = client.patch(
                    f"{ANALYSIS}/canvases/{proj_canvas_id}/comments/{c1_id}",
                    headers=viewer_a_h,
                    json={"resolved": True},
                )
                assert resolve_resp.status_code == 200
                assert resolve_resp.json()["resolved"] is True
                assert resolve_resp.json()["resolved_by_employee_id"] == str(viewer_a_emp)

                reopen_resp = client.patch(
                    f"{ANALYSIS}/canvases/{proj_canvas_id}/comments/{c1_id}",
                    headers=editor_h,
                    json={"resolved": False},
                )
                assert reopen_resp.status_code == 200
                assert reopen_resp.json()["resolved"] is False

                # Editor 可解决并删除 Viewer A 的评论；软删除后列表与计数清零
                c2_resp = client.post(
                    f"{ANALYSIS}/canvases/{proj_canvas_id}/comments",
                    headers=editor_h,
                    json={"node_id": "city_filter", "body": "建议增加华南参数样例"},
                )
                assert c2_resp.status_code == 200
                c2_id = c2_resp.json()["id"]

                del_resp = client.delete(
                    f"{ANALYSIS}/canvases/{proj_canvas_id}/comments/{c1_id}",
                    headers=editor_h,
                )
                assert del_resp.status_code == 200
                assert del_resp.json() == {"id": c1_id, "canvas_id": proj_canvas_id, "node_id": "agg_price"}

                after_del = client.get(f"{ANALYSIS}/canvases/{proj_canvas_id}/comments", headers=owner_h).json()
                assert [item["id"] for item in after_del["items"]] == [c2_id]
                assert after_del["counts_by_node"] == {"city_filter": 1}
                assert after_del["unresolved_counts_by_node"] == {"city_filter": 1}

                # 审计日志已记录评论操作且不含正文明文
                engine = create_engine(tenant_a_db_url, poolclass=NullPool)
                try:
                    with engine.connect() as conn:
                        audit_rows = conn.execute(
                            sa.select(TenantAuditEvent.action, TenantAuditEvent.detail).where(
                                TenantAuditEvent.target_type == "analysis_node_comment"
                            )
                        ).all()
                    actions = {row[0] for row in audit_rows}
                    assert {
                        "analysis_node_comment.create",
                        "analysis_node_comment.resolve",
                        "analysis_node_comment.delete",
                    } <= actions
                    assert all(secret_comment_body not in str(row[1]) for row in audit_rows)
                finally:
                    engine.dispose()

                # 5. 归档项目：成员可读评论（can_comment=False），禁止新建/解决/删除（403）
                arch_resp = client.patch(
                    f"{ANALYSIS}/projects/{project_id}",
                    headers=owner_h,
                    json={"status": "archived", "version": project_ver},
                )
                assert arch_resp.status_code == 200
                project_ver = arch_resp.json()["version"]

                arch_list = client.get(f"{ANALYSIS}/canvases/{proj_canvas_id}/comments", headers=viewer_a_h)
                assert arch_list.status_code == 200
                assert arch_list.json()["can_comment"] is False
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{proj_canvas_id}/comments",
                        headers=owner_h,
                        json={"node_id": "city_filter", "body": "归档后写评论"},
                    ).status_code
                    == 403
                )

                # 恢复活跃，验证旧版本号更新成员触发 409，移除 Viewer A 后即刻无法读写评论（404）
                unarch = client.patch(
                    f"{ANALYSIS}/projects/{project_id}",
                    headers=owner_h,
                    json={"status": "active", "version": project_ver},
                )
                assert unarch.status_code == 200
                project_ver = unarch.json()["version"]

                stale_members = client.put(
                    f"{ANALYSIS}/projects/{project_id}/members",
                    headers=owner_h,
                    json={"version": project_ver - 1, "members": []},
                )
                assert stale_members.status_code == 409
                assert stale_members.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value

                revoke_member = client.put(
                    f"{ANALYSIS}/projects/{project_id}/members",
                    headers=owner_h,
                    json={
                        "version": project_ver,
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(editor_emp), "role": "editor"},
                        ],
                    },
                )
                assert revoke_member.status_code == 200

                # 被移出项目的 Viewer A 立即无法读取、发表、修改或删除评论
                assert (
                    client.get(f"{ANALYSIS}/canvases/{proj_canvas_id}/comments", headers=viewer_a_h).status_code == 404
                )
                assert (
                    client.post(
                        f"{ANALYSIS}/canvases/{proj_canvas_id}/comments",
                        headers=viewer_a_h,
                        json={"node_id": "city_filter", "body": "撤权后发表"},
                    ).status_code
                    == 404
                )
                assert (
                    client.patch(
                        f"{ANALYSIS}/canvases/{proj_canvas_id}/comments/{c2_id}",
                        headers=viewer_a_h,
                        json={"resolved": True},
                    ).status_code
                    == 404
                )
                assert (
                    client.delete(
                        f"{ANALYSIS}/canvases/{proj_canvas_id}/comments/{c2_id}",
                        headers=viewer_a_h,
                    ).status_code
                    == 404
                )
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_recipe_rerun_input_version_conflict_and_revocation_cache_invalidation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """覆盖：文件新批次追加（input_version 递增）重跑得新结果、409 版本冲突提示、多用户实时权限重算与撤权全拒。"""
    storage_root = tmp_path / "files_rerun"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant_a = sample.tenants["A"]
        tenant_a_db_url = make_url(url).set(database=tenant_a.database_name).render_as_string(hide_password=False)
        settings = _make_settings(url, secrets.token_hex(32), generate_encryption_key()).model_copy(
            update={"file_storage_root": storage_root}
        )

        owner_acc = sample.accounts["李华"]
        east_acc = sample.accounts["赵磊"]
        south_acc = sample.accounts["王芳"]
        owner_emp = owner_acc.employee_ids_by_tenant["A"]
        east_emp = east_acc.employee_ids_by_tenant["A"]
        south_emp = south_acc.employee_ids_by_tenant["A"]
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
        for emp in (east_emp, south_emp):
            _grant_tenant_role(
                tenant_a_db_url,
                employee_id=emp,
                department_id=dept2,
                permission_codes=[
                    ANALYSIS_DATASET_READ,
                    ANALYSIS_CANVAS_READ,
                    ANALYSIS_CANVAS_MANAGE,
                    ANALYSIS_CANVAS_EXECUTE,
                ],
            )

        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                owner_h = _auth(_login_tenant(client, username=owner_acc.username, tenant_id=tenant_a.tenant_id))
                east_h = _auth(_login_tenant(client, username=east_acc.username, tenant_id=tenant_a.tenant_id))
                south_h = _auth(_login_tenant(client, username=south_acc.username, tenant_id=tenant_a.tenant_id))

                # 1. 创建项目并授予 east_acc（editor）和 south_acc（analyst）
                proj = client.post(
                    f"{ANALYSIS}/projects",
                    headers=owner_h,
                    json={
                        "name": "配方重跑验证项目",
                        "members": [
                            {"grantee_type": "employee", "grantee_id": str(east_emp), "role": "editor"},
                            {"grantee_type": "employee", "grantee_id": str(south_emp), "role": "analyst"},
                        ],
                    },
                )
                assert proj.status_code == 200, proj.text
                project_id = proj.json()["id"]

                # 2. 创建持久化文件数据集（批次 A：华东 10、华南 90）
                batch_a_csv = "collect_id,city,store,price\nR1,华东一城,甲店,10\nR9,华南二城,丙店,90\n"
                ds_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=owner_h,
                    json={
                        "name": "区域报价分批文件集",
                        "project_id": project_id,
                        "original_filename": "batch_a.csv",
                        "batch_label": "A 批",
                        "xlsx": _b64(batch_a_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": _file_columns(),
                    },
                )
                assert ds_resp.status_code == 200, ds_resp.text
                ds_id = ds_resp.json()["id"]
                assert ds_resp.json()["input_version"] == 1

                # 配置五级策略：owner 整表，east_acc 仅华东一城，south_acc 仅华南二城
                pol = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=owner_h,
                    json={
                        "version": 1,
                        "policies": [
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": str(owner_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": str(east_emp),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "city", "values": ["华东一城"]},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": str(south_emp),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "city", "values": ["华南二城"]},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            },
                        ],
                    },
                )
                assert pol.status_code == 200, pol.text
                ds_ver_after_policy = 2

                # 3. 保存带参数分析配方
                recipe_resp = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "name": "城市均价参数配方",
                        "project_id": project_id,
                        "is_recipe": True,
                        "parameters": [{"name": "target_city", "kind": "dimension"}],
                        "definition": _recipe_definition(ds_id),
                    },
                )
                assert recipe_resp.status_code == 200, recipe_resp.text
                canvas_id = recipe_resp.json()["id"]

                # 4. 首批运行：east_acc 查华东一城得 price_sum=10；south_acc 查华东一城得空、查华南二城得 90
                run1_east = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=east_h,
                    json={
                        "version": 1,
                        "parameters": {"target_city": "华东一城"},
                        "expected_dataset_versions": {ds_id: ds_ver_after_policy},
                        "expected_input_versions": {ds_id: 1},
                    },
                )
                assert run1_east.status_code == 200, run1_east.text
                agg1 = _find_node(run1_east.json(), "agg_price")
                assert agg1["rows"] == [{"city": "华东一城", "price_sum": 10.0, "price_avg": 10.0, "row_cnt": 1}]

                run1_south_east = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=south_h,
                    json={"version": 1, "parameters": {"target_city": "华东一城"}},
                )
                assert run1_south_east.status_code == 200
                assert _find_node(run1_south_east.json(), "agg_price")["rows"] == []

                run1_south_ok = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=south_h,
                    json={"version": 1, "parameters": {"target_city": "华南二城"}},
                )
                assert run1_south_ok.status_code == 200
                assert _find_node(run1_south_ok.json(), "agg_price")["rows"] == [
                    {"city": "华南二城", "price_sum": 90.0, "price_avg": 90.0, "row_cnt": 1}
                ]

                # 5. east_acc 保存个人草稿并发表评论，准备验证后续批次冲突与撤权失效
                draft_save = client.put(
                    f"{ANALYSIS}/draft",
                    headers=east_h,
                    json={
                        "canvas_id": canvas_id,
                        "version": 1,
                        "dataset_versions": {ds_id: ds_ver_after_policy},
                        "definition": _recipe_definition(ds_id),
                        "parameters": [{"name": "target_city", "kind": "dimension"}],
                    },
                )
                assert draft_save.status_code == 200, draft_save.text

                comment_east = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/comments",
                    headers=east_h,
                    json={"node_id": "agg_price", "body": "待 B 批到达后重跑"},
                )
                assert comment_east.status_code == 200

                # 6. 追加文件数据集 B 批（input_version 1 -> 2，dataset.version 2 -> 3）
                batch_b_csv = "collect_id,city,store,price\nR2,华东一城,甲店,20\nR3,华东一城,乙店,30\n"
                append_resp = client.post(
                    f"{ANALYSIS}/datasets/{ds_id}/batches",
                    headers=owner_h,
                    json={
                        "expected_version": ds_ver_after_policy,
                        "original_filename": "batch_b.csv",
                        "batch_label": "B 批",
                        "xlsx": _b64(batch_b_csv),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": _file_columns(),
                    },
                )
                assert append_resp.status_code == 200, append_resp.text
                assert append_resp.json()["input_version"] == 2
                ds_ver_after_batch = append_resp.json()["version"]
                assert ds_ver_after_batch == ds_ver_after_policy + 1

                # 旧 input_version / 旧 dataset_version / 旧画布版本提交均返回 409 OBJECT_VERSION_CONFLICT
                stale_input_run = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=east_h,
                    json={
                        "version": 1,
                        "parameters": {"target_city": "华东一城"},
                        "expected_input_versions": {ds_id: 1},
                    },
                )
                assert stale_input_run.status_code == 409
                assert stale_input_run.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value
                assert stale_input_run.json()["detail"]["conflict_kind"] == "input_version_mismatch"

                stale_ds_run = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=east_h,
                    json={
                        "version": 1,
                        "parameters": {"target_city": "华东一城"},
                        "expected_dataset_versions": {ds_id: ds_ver_after_policy},
                    },
                )
                assert stale_ds_run.status_code == 409
                assert stale_ds_run.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value
                assert stale_ds_run.json()["detail"]["conflict_kind"] == "dataset_version_mismatch"

                # 草稿也感知数据集版本变更并标记 conflict=True
                draft_after_batch = client.get(f"{ANALYSIS}/draft", headers=east_h, params={"canvas_id": canvas_id})
                assert draft_after_batch.status_code == 200
                assert draft_after_batch.json()["conflict"] is True

                # 7. 以最新 input_version=2 重跑配方：严格得到两批合并后的新结果（10+20+30=60，均价 20，3 行）
                run2_east = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=east_h,
                    json={
                        "version": 1,
                        "parameters": {"target_city": "华东一城"},
                        "expected_dataset_versions": {ds_id: ds_ver_after_batch},
                        "expected_input_versions": {ds_id: 2},
                    },
                )
                assert run2_east.status_code == 200, run2_east.text
                agg2 = _find_node(run2_east.json(), "agg_price")
                assert agg2["rows"] == [{"city": "华东一城", "price_sum": 60.0, "price_avg": 20.0, "row_cnt": 3}]

                # 正式画布版本更新后，旧画布版本（version=1）重跑与保存均触发 409
                save_v2 = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "id": canvas_id,
                        "version": 1,
                        "name": "城市均价参数配方 v2",
                        "project_id": project_id,
                        "is_recipe": True,
                        "parameters": [{"name": "target_city", "kind": "dimension"}],
                        "definition": _recipe_definition(ds_id),
                    },
                )
                assert save_v2.status_code == 200
                assert save_v2.json()["version"] == 2

                stale_canvas_run = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=east_h,
                    json={"version": 1, "parameters": {"target_city": "华东一城"}},
                )
                assert stale_canvas_run.status_code == 409
                assert stale_canvas_run.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value

                # 8. 撤销 east_acc 的数据集授权后：查询画布、重跑配方、读取草稿、预览草稿、运行历史与评论全部即刻拒绝
                revoke_pol = client.put(
                    f"{ANALYSIS}/datasets/{ds_id}/policies",
                    headers=owner_h,
                    json={
                        "version": ds_ver_after_batch,
                        "policies": [
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": str(owner_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": project_id,
                                "grantee_type": "employee",
                                "grantee_id": str(south_emp),
                                "effect": "allow",
                                "row_scope_mode": "business_key",
                                "row_scope_config": {"column": "city", "values": ["华南二城"]},
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            },
                        ],
                    },
                )
                assert revoke_pol.status_code == 200, revoke_pol.text
                ds_ver_after_revoke = ds_ver_after_batch + 1

                # (a) 无法获取画布定义
                assert client.get(f"{ANALYSIS}/canvases/{canvas_id}", headers=east_h).status_code == 404
                # (b) 无法重跑配方（403 PERMISSION_DENIED）
                revoked_exec = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=east_h,
                    json={"version": 2, "parameters": {"target_city": "华东一城"}},
                )
                assert revoked_exec.status_code == 403
                assert revoked_exec.json()["code"] == ErrorCode.PERMISSION_DENIED.value
                # (c) 旧草稿不再返回草稿内容，仅返回 unavailable=True
                revoked_draft = client.get(f"{ANALYSIS}/draft", headers=east_h, params={"canvas_id": canvas_id})
                assert revoked_draft.status_code == 200
                assert revoked_draft.json()["draft"] is None
                assert revoked_draft.json()["unavailable"] is True
                # (d) 旧草稿预览被拒
                revoked_preview = client.post(
                    f"{ANALYSIS}/draft/preview",
                    headers=east_h,
                    json={
                        "canvas_id": canvas_id,
                        "version": 2,
                        "dataset_versions": {ds_id: ds_ver_after_revoke},
                        "definition": _recipe_definition(ds_id),
                        "parameters": [{"name": "target_city", "kind": "dimension"}],
                        "node_id": "agg_price",
                        "port": "output",
                        "values": {"target_city": "华东一城"},
                    },
                )
                assert revoked_preview.status_code == 403
                # (e) 运行历史与节点评论全部 404
                assert client.get(f"{ANALYSIS}/canvases/{canvas_id}/runs", headers=east_h).status_code == 404
                assert client.get(f"{ANALYSIS}/canvases/{canvas_id}/comments", headers=east_h).status_code == 404
                # 确认未被撤权的 south_acc 仍可正常重跑其授权区域
                still_ok = client.post(
                    f"{ANALYSIS}/canvases/{canvas_id}/execute",
                    headers=south_h,
                    json={"version": 2, "parameters": {"target_city": "华南二城"}},
                )
                assert still_ok.status_code == 200
                assert _find_node(still_ok.json(), "agg_price")["rows"] == [
                    {"city": "华南二城", "price_sum": 90.0, "price_avg": 90.0, "row_cnt": 1}
                ]

                # 9. 项目画布混合依赖「全局策略数据集 + 仅项目内策略数据集」：
                #    不带 project_id 的目录不包含项目专属数据集，带 project_id 的目录返回完整版本并可正常重跑。
                global_ds_resp = client.post(
                    f"{ANALYSIS}/datasets/file",
                    headers=owner_h,
                    json={
                        "name": "全局竞品参考表",
                        "original_filename": "global_ref.csv",
                        "batch_label": "基准批次",
                        "xlsx": _b64("city,brand,price\n华南二城,品牌乙,90\n"),
                        "sheet": "CSV",
                        "file_format": "csv",
                        "selected_columns": [
                            {"index": 1, "name": "city", "kind": "dimension"},
                            {"index": 2, "name": "brand", "kind": "dimension"},
                            {"index": 3, "name": "price", "kind": "measure"},
                        ],
                    },
                )
                assert global_ds_resp.status_code == 200, global_ds_resp.text
                global_ds_id = str(global_ds_resp.json()["id"])
                g_pol_ver = client.get(f"{ANALYSIS}/datasets/{global_ds_id}/policies", headers=owner_h).json()[
                    "version"
                ]
                g_pol_put = client.put(
                    f"{ANALYSIS}/datasets/{global_ds_id}/policies",
                    headers=owner_h,
                    json={
                        "version": g_pol_ver,
                        "policies": [
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(owner_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run", "edit"],
                                "model_access_level": "summary",
                            },
                            {
                                "project_id": None,
                                "grantee_type": "employee",
                                "grantee_id": str(south_emp),
                                "effect": "allow",
                                "row_scope_mode": "all_rows",
                                "allowed_operations": ["read", "run"],
                                "model_access_level": "summary",
                            },
                        ],
                    },
                )
                assert g_pol_put.status_code == 200, g_pol_put.text

                mixed_canvas = client.post(
                    f"{ANALYSIS}/canvases",
                    headers=owner_h,
                    json={
                        "name": "全局+项目混合依赖画布",
                        "project_id": project_id,
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                {
                                    "id": "src_global",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": global_ds_id},
                                },
                                {
                                    "id": "src_project",
                                    "type": "dataset",
                                    "config_version": 1,
                                    "config": {"dataset_id": ds_id},
                                },
                            ],
                            "edges": [],
                        },
                    },
                )
                assert mixed_canvas.status_code == 200, mixed_canvas.text
                mixed_canvas_id = mixed_canvas.json()["id"]

                unscoped_ids = {i["id"] for i in client.get(f"{ANALYSIS}/datasets", headers=south_h).json()["items"]}
                assert global_ds_id in unscoped_ids
                assert ds_id not in unscoped_ids

                scoped_items = client.get(
                    f"{ANALYSIS}/datasets", headers=south_h, params={"project_id": project_id}
                ).json()["items"]
                scoped_map = {i["id"]: i for i in scoped_items}
                assert global_ds_id in scoped_map
                assert ds_id in scoped_map

                mixed_run = client.post(
                    f"{ANALYSIS}/canvases/{mixed_canvas_id}/execute",
                    headers=south_h,
                    json={
                        "version": 1,
                        "expected_dataset_versions": {
                            global_ds_id: scoped_map[global_ds_id]["version"],
                            ds_id: scoped_map[ds_id]["version"],
                        },
                        "expected_input_versions": {
                            global_ds_id: scoped_map[global_ds_id]["input_version"],
                            ds_id: scoped_map[ds_id]["input_version"],
                        },
                    },
                )
                assert mixed_run.status_code == 200, mixed_run.text
        finally:
            asyncio.run(cleanup_golden_sample(sample))
