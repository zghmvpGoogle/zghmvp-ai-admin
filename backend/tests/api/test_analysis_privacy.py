"""真实租户库和外部 PostgreSQL 上的固定分区与空授权回归。"""

import asyncio
import json
import secrets
from hashlib import sha256
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.secret_box import generate_encryption_key
from app.main import create_app
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings, _temporary_external_pg_db
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample

API = "/api/v1/tenant/analysis"


@pytest.mark.parametrize("source", ["employees", "employee_no", "both"])
def test_same_name_departments(platform_admin_url: str, source: str) -> None:
    with (
        temporary_platform_database(platform_admin_url) as (_, url),
        _temporary_external_pg_db(
            platform_admin_url,
            db_name=f"biz_privacy_{uuid4().hex[:8]}",
            init_sql=["CREATE TABLE amounts (eno text, dept text, score float8, department_key text)"],
        ) as (host, port, db, user, password),
    ):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
        biz = create_engine(make_url(url).set(database=db), poolclass=NullPool)
        try:
            # 王芳覆盖华东大区，李华仅覆盖销售一部。两个同名部门分别挂在销售一部、二部下。
            with local.begin() as c:
                for perm in (
                    "analysis:dataset:read",
                    "analysis:canvas:read",
                    "analysis:canvas:execute",
                    "analysis:canvas:manage",
                    "org:department:read",
                ):
                    c.execute(
                        text("INSERT INTO role_permissions(role_id,permission_code) VALUES (:role,:perm)"),
                        {"role": tenant.roles["dept_manager"], "perm": perm},
                    )
                c.execute(
                    text("UPDATE employees SET primary_department_id=:dept WHERE employee_type='member'"),
                    {"dept": tenant.departments["finance"]},
                )

            def populate(left: int, right: int) -> None:
                with local.begin() as c, biz.begin() as ext:
                    for i, (part, n) in enumerate(((a, left), (b, right))):
                        for j in range(n):
                            args = {"id": uuid4(), "account": uuid4(), "no": f"P{i}_{j}", "dept": part}
                            c.execute(
                                text(
                                    "INSERT INTO employees(id,account_id,employee_type,employee_no,"
                                    "primary_department_id,display_name) "
                                    "VALUES (:id,:account,'member',:no,:dept,'样本') "
                                    "ON CONFLICT(employee_no) DO NOTHING"
                                ),
                                args,
                            )
                            if source != "employees":
                                ext.execute(
                                    text("INSERT INTO amounts VALUES (:no,:dept,0.5),(:no,:dept,0.5)"),
                                    {"no": args["no"], "dept": str(part)},
                                )

            app = create_app(settings=_make_settings(url, secrets.token_hex(32), generate_encryption_key()))
            with TestClient(app, base_url="https://testserver") as client:

                def login(username: str) -> dict[str, str]:
                    return _auth(_login_tenant(client, username=username, tenant_id=tenant.tenant_id))

                owner = login(tenant.initial_admin_username)

                def department(parent: str, name: str) -> str:
                    response = client.post(
                        "/api/v1/tenant/org/departments",
                        headers=owner,
                        json={"parent_id": str(tenant.departments[parent]), "name": name},
                    )
                    assert response.status_code == 201, response.text
                    return response.json()["department_id"]

                a, b = department("sales_1", "销售部"), department("sales_2", "销售部")
                viewers = ["王芳", "李华"]
                viewer, limited = [login(sample.accounts[name].username) for name in viewers]
                grants = [
                    {
                        "grantee_type": "employee",
                        "grantee_id": str(sample.accounts[name].employee_ids_by_tenant["A"]),
                        "access_level": "read",
                    }
                    for name in viewers
                ]
                definition: dict[str, object] = {"kind": "employees"}
                if source != "employees":
                    saved = client.post(
                        "/api/v1/tenant/data-sources",
                        headers=owner,
                        json={
                            "code": "privacy",
                            "name": "分区样本",
                            "db_kind": "postgresql",
                            "host": host,
                            "port": port,
                            "database_name": db,
                            "schema_name": "public",
                            "username": user,
                            "password": password,
                            "ssl_mode": "disable",
                            "allowed_tables": ["amounts"],
                        },
                    )
                    assert saved.status_code == 201
                    definition = {
                        "kind": "external",
                        "external": {
                            "table": "amounts",
                            "source_id": saved.json()["id"],
                            "employee_no_column": "eno",
                            "department_id_column": "dept" if source == "both" else None,
                            "columns": {"score": "measure", "department_key": "dimension"},
                        },
                    }
                dataset = client.post(
                    API + "/datasets", headers=owner, json={"name": "样本", "definition": definition, "grants": grants}
                )
                assert dataset.status_code == 200, dataset.text
                groups = ["department_name"]
                branches = [
                    {
                        "type": "aggregate",
                        "id": "agg",
                        "groups": groups,
                        "measures": [{"op": "distinct_person", "alias": "people"}],
                    },
                    {
                        "type": "sql",
                        "id": "sql",
                        "sql": "select department_name,count(*) from dataset group by department_name",
                    },
                    {
                        "type": "python",
                        "id": "py",
                        "groups": groups,
                        "code_source": "user",
                        "code": 'def compute(df): return df["score"].sum()'
                        if source != "employees"
                        else "def compute(df): return 1",
                    },
                ]
                root = {
                    "type": "dataset",
                    "id": "root",
                    "config_version": 1,
                    "config": {"dataset_id": dataset.json()["id"]},
                }
                sample_request = {
                    "dataset_versions": {dataset.json()["id"]: 1},
                    "definition": {"schema_version": 2, "nodes": [root], "edges": []},
                    "node_id": "root",
                    "port": "output",
                    "sample_size": 1,
                }
                denied = client.post(API + "/draft/preview", headers=owner, json=sample_request)
                assert denied.status_code == 403, denied.text
                link = {"id": "edge", "source": "root", "source_port": "output", "target_port": "main", "ordinal": 0}
                unsafe = {
                    "id": "split",
                    "type": "split",
                    "config_version": 1,
                    "config": {"column": "department_name", "value": 1},
                }
                rejected = client.post(
                    API + "/canvases",
                    headers=owner,
                    json={
                        "name": "禁止分流",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [root, unsafe],
                            "edges": [{**link, "target": "split"}],
                        },
                    },
                )
                assert rejected.json()["detail"]["issues"] == [
                    {
                        "code": "person_filter_forbidden",
                        "node_id": "split",
                        "port": "main",
                        "field": "column",
                        "edge_id": "edge",
                        "source_node_id": "root",
                    }
                ]
                invalid = {"id": "sort", "type": "sort", "config_version": 1, "config": {"column": "原始字段;秘密"}}
                malformed = client.post(
                    API + "/canvases",
                    headers=owner,
                    json={
                        "name": "无效配置",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [root, invalid],
                            "edges": [{**link, "target": "sort"}],
                        },
                    },
                )
                assert malformed.status_code == 422
                assert "原始字段;秘密" not in malformed.text
                assert malformed.json()["detail"]["issues"][0]["field"] == "column"
                created = client.post(
                    API + "/canvases",
                    headers=owner,
                    json={
                        "name": "同名分区",
                        "definition": {
                            "schema_version": 2,
                            "nodes": [
                                root,
                                *[
                                    {
                                        "id": n["id"],
                                        "type": n["type"],
                                        "config_version": 1,
                                        "config": {k: v for k, v in n.items() if k not in ("id", "type")},
                                    }
                                    for n in branches
                                ],
                            ],
                            "edges": [{**link, "id": "edge_" + str(n["id"]), "target": n["id"]} for n in branches],
                        },
                    },
                )
                assert created.status_code == 200, created.text
                canvas_id = created.json()["id"]
                path = API + "/canvases/" + canvas_id
                share_items = [
                    {
                        "grantee_type": g["grantee_type"],
                        "grantee_id": g["grantee_id"],
                        "include_descendants": bool(g.get("include_descendants", False)),
                        "can_view": True,
                        "can_interact": True,
                        "can_run": True,
                        "can_edit": g.get("access_level") == "edit",
                        "can_export": True,
                        "can_reshare": False,
                    }
                    for g in grants
                ]
                shared = client.put(
                    f"{API}/internal-shares/canvas/{canvas_id}",
                    headers=owner,
                    json={"expected_version": 1, "items": share_items},
                )
                assert shared.status_code == 200, shared.text

                formal = client.get(path, headers=owner).json()["definition"]
                draft = {
                    "canvas_id": created.json()["id"],
                    "version": 2,
                    "dataset_versions": {dataset.json()["id"]: 1},
                    "definition": formal,
                }
                preview = {**draft, "node_id": "agg", "port": "output"}
                with (
                    patch("app.engine.analytics.plan.compute", side_effect=AssertionError("结构阶段执行了 Python")),
                    patch(
                        "app.modules.analysis.validation._with_department_labels",
                        side_effect=AssertionError("结构阶段读取了部门"),
                    ),
                    patch(
                        "app.engine.analytics.sandbox._partition_counts",
                        side_effect=AssertionError("结构阶段计算了分区"),
                    ),
                    patch(
                        "app.modules.analysis.validation._validate_keys",
                        side_effect=AssertionError("结构阶段读取了外表行"),
                    ),
                ):
                    validation = client.post(API + "/draft/validate", headers=owner, json=draft)
                    assert validation.status_code == 200, validation.text
                    assert validation.json()["issues"] == []
                    assert all(n["schema_only"] and not n["rows"] for n in validation.json()["nodes"])
                    assert client.post(path + "/schema", headers=viewer, json={"version": 2}).status_code == 200
                if source == "employees":
                    unfinished = {**draft, "definition": {**formal, "edges": [], "nodes": [root, invalid]}}
                    saved_draft = client.put(API + "/draft", headers=owner, json=unfinished)
                    assert saved_draft.status_code == 200, saved_draft.text
                    params = {"canvas_id": draft["canvas_id"]}
                    assert client.get(API + "/draft", headers=owner, params=params).json()["draft"]["definition"][
                        "nodes"
                    ] == [root, invalid]
                    assert client.get(API + "/draft", headers=viewer, params=params).json()["draft"] is None
                    assert client.put(API + "/draft", headers=viewer, json=unfinished).status_code == 403
                    assert client.post(API + "/draft/preview", headers=viewer, json=preview).status_code == 403
                    assert (
                        client.put(API + "/draft", headers=owner, json=unfinished).json()["code"]
                        == "OBJECT_VERSION_CONFLICT"
                    )
                    checked = client.post(API + "/draft/validate", headers=owner, json=unfinished).json()
                    assert checked["issues"][0]["field"] == "column"
                    assert len(checked["nodes"]) == 1
                    assert (
                        client.post(
                            API + "/draft/preview", headers=owner, json={**preview, **unfinished, "node_id": "root"}
                        ).status_code
                        == 422
                    )
                    assert (
                        client.post(API + "/draft/preview", headers=owner, json={**preview, "version": 1}).json()[
                            "code"
                        ]
                        == "OBJECT_VERSION_CONFLICT"
                    )
                    assert (
                        client.post(
                            API + "/draft/preview",
                            headers=owner,
                            json={**preview, "dataset_versions": {dataset.json()["id"]: 2}},
                        ).json()["code"]
                        == "OBJECT_VERSION_CONFLICT"
                    )
                    assert (
                        client.post(
                            API + "/draft/preview", headers=owner, json={**preview, "port": "other"}
                        ).status_code
                        == 422
                    )
                    for branch, field in (("sql", "sql"), ("py", "code")):
                        modified = [
                            dict(n, config={**n["config"], field: n["config"][field] + " "}) if n["id"] == branch else n
                            for n in formal["nodes"]
                        ]
                        bad = {**preview, "definition": {**formal, "nodes": modified}}
                        assert client.post(API + "/draft/preview", headers=owner, json=bad).status_code == 403

                def verify(
                    headers: dict[str, str], *, small: int = 0, labels: tuple[str, ...] = (), schema: bool = False
                ) -> None:
                    response = client.post(
                        path + ("/schema" if schema else "/execute"), headers=headers, json={"version": 2}
                    )
                    assert response.status_code == 200, response.text
                    for secret in ("department_key", "person_key", str(a), str(b)):
                        assert secret not in response.text
                    root_result, *results = response.json()["nodes"]
                    if not schema:
                        status = response.json()["status"]
                        polled = client.get(API + "/runs/" + status["run_id"], headers=headers)
                        assert polled.json() == status
                        assert status["state"] == "succeeded"
                        assert len(status["nodes"]) == 4
                        assert all(set(n) == {"node_id", "state", "duration_ms", "error_code"} for n in status["nodes"])
                        assert "department" not in polled.text
                    assert root_result["schema_only"]
                    assert root_result["insight"] is None
                    assert root_result["rows"] == []
                    assert set(root_result["columns"]) == (
                        {"department_name"} if source == "employees" else {"department_name", "score"}
                    )
                    assert len(results) == 3
                    for node, metric in zip(results, ("people", "metric_0", "value"), strict=True):
                        assert node["suppressed"] == bool(small), node
                        assert node["small_groups"] == small, node
                        assert node["schema_only"] == schema
                        assert node["columns"]["department_name"] == "String"
                        if schema:
                            assert node["insight"] is None
                        else:
                            assert node["insight"]["node_ids"] == [node["node_id"]]
                        if small:
                            assert node["insight"]["text"] == f"{small} 个分组人数不足 {node['min_group_size']}，已隐藏"
                            assert node["rows"] == [{"department_name": None, metric: None}]
                        else:
                            value = 1 if metric == "value" and source == "employees" else 5
                            assert sorted((r["department_name"], r[metric]) for r in node["rows"]) == [
                                (n, value) for n in labels
                            ]

                populate(3, 2)
                verify(viewer, small=2)
                verify(viewer, schema=True)
                with biz.begin() as ext:
                    ext.execute(text("DELETE FROM amounts"))
                populate(5, 5)
                labels = ("销售部（销售一部）", "销售部（销售二部）")
                verify(viewer, labels=tuple(sorted(labels)))
                # 范围外的重名不能改变唯一可见的名称。人工名称碰撞也只在授权范围内处理。
                verify(limited, labels=("销售部",))
                for name in (labels[0], labels[0] + " · 1", labels[0] + " · 2"):
                    department("sales_1", name)
                collisions = client.post(path + "/execute", headers=viewer, json={"version": 2, "node_id": "agg"})
                assert collisions.status_code == 200, collisions.text
                names = [r["department_name"] for r in collisions.json()["nodes"][-1]["rows"]]
                assert labels[1] in names
                suffixed = next(n for n in names if n != labels[1])
                assert suffixed == labels[0] + " · " + sha256(a.encode()).hexdigest()[:6]
                assert str(a) not in suffixed
                verify(limited, labels=("销售部",))
                for key, parent in ((a, "sales_1"), (b, "sales_2")):
                    branch = department(parent, "办事处")
                    moved = client.post(
                        f"/api/v1/tenant/org/departments/{key}/move",
                        headers=owner,
                        json={"new_parent_id": branch, "version": 1},
                    )
                    assert moved.status_code == 200, moved.text
                labels = tuple("销售部（办事处） · " + sha256(key.encode()).hexdigest()[:6] for key in (a, b))
                verify(viewer, labels=tuple(sorted(labels)))
                verify(limited, labels=("销售部",))
                # 只增加对 b 自身的授权。李华能看到 a 的上级，不能看到 b 的上级。
                with local.begin() as c:
                    c.execute(
                        text(
                            "INSERT INTO employee_role_assignments(id,employee_id,role_id,department_id) "
                            "VALUES (gen_random_uuid(),:employee,:role,:dept)"
                        ),
                        {
                            "employee": sample.accounts["李华"].employee_ids_by_tenant["A"],
                            "role": tenant.roles["dept_manager"],
                            "dept": b,
                        },
                    )
                    c.execute(text("UPDATE policy_version SET version=version+1"))
                hidden_parent = "销售部 · " + sha256(b.encode()).hexdigest()[:6]
                verify(limited, labels=tuple(sorted(("销售部（办事处）", hidden_parent))))
                # 两人可见的重名数量不同，但需要短码时同一部门的短码完全相同。
                department("sales_1", "销售部")
                department("sales_1", "销售部（办事处）")
                verify(limited, labels=tuple(sorted((labels[0], hidden_parent))))
                verify(viewer, labels=tuple(sorted(labels)))
                update = client.put(
                    "/api/v1/tenant/settings",
                    headers=owner,
                    json={
                        "expected_version": 1,
                        "changes": [{"key": "analysis.min_group_size", "action": "set", "value": 6}],
                    },
                )
                assert update.status_code == 200, update.text
                verify(viewer, small=2)
                if source == "employees":
                    headers = {**owner, "Accept": "application/x-ndjson"}
                    for endpoint, payload in (
                        (API + "/draft/preview", preview),
                        (path + "/execute", {"version": 2, "node_id": "agg"}),
                    ):
                        response = client.post(endpoint, headers=headers, json=payload)
                        assert response.status_code == 200, response.text
                        root_frame, agg_frame, done = [json.loads(line) for line in response.iter_lines()]
                        assert done["type"] == "done"
                        assert done["status"]["state"] == "succeeded"
                        assert done["candidate"] == (payload is preview)
                        assert bool(done["ports"][-1]["evidence"]) == (payload is not preview)
                        assert root_frame["node"]["rows"] == []
                        assert agg_frame["node"]["suppressed"]
                        assert all(value is None for value in agg_frame["node"]["rows"][0].values())
                        for frame in (root_frame, agg_frame):
                            assert frame["type"] == "port"
                            assert "evidence" not in frame["node"]
                            assert "row_count" not in frame["node"]
                            assert "truncated" not in frame["node"]
                            assert "销售部" not in str(frame)
                    for target in ("agg", "sql", "py"):
                        candidate = client.post(
                            API + "/draft/preview", headers=owner, json={**preview, "node_id": target}
                        )
                        assert candidate.status_code == 200, candidate.text
                        fixed = client.post(path + "/execute", headers=owner, json={"version": 2, "node_id": target})
                        assert fixed.status_code == 200, fixed.text
                        assert candidate.json()["candidate"]
                        draft_root, draft_node = candidate.json()["nodes"]
                        saved_root, saved_node = fixed.json()["nodes"]
                        # 涉人明细与隐藏结果的 node_evidence 绝不泄露真实行数，且明确区分候选预览与正式运行。
                        draft_root_ev = draft_root.pop("node_evidence")
                        saved_root_ev = saved_root.pop("node_evidence")
                        assert draft_root_ev["execution_mode"] == "sample_preview"
                        assert draft_root_ev["is_sample"] is True
                        assert draft_root_ev["output_row_count"] == 0
                        assert saved_root_ev["execution_mode"] == "schema_only"
                        assert saved_root_ev["output_row_count"] == 0
                        assert saved_root == draft_root
                        assert saved_root["schema_only"]
                        assert not saved_root["rows"]
                        for node in (saved_root, saved_node, draft_node):
                            assert "row_count" not in node
                            assert "truncated" not in node
                        # 仅正式分组汇总签发凭据。所有可见字段、洞察和保护信息仍须完全一致。
                        draft_node_ev = draft_node.pop("node_evidence")
                        saved_node_ev = saved_node.pop("node_evidence")
                        assert draft_node_ev["execution_mode"] == "sample_preview"
                        assert draft_node_ev["is_sample"] is True
                        assert saved_node_ev["execution_mode"] == "full"
                        assert draft_node.pop("evidence") is None
                        token = saved_node.pop("evidence")
                        if target == "agg":
                            assert isinstance(token, str)
                            assert token
                        else:
                            assert token is None
                        assert draft_node == saved_node
                        assert draft_node["min_group_size"] == 6
                    agg = formal["nodes"][1]
                    unsaved = {
                        "dataset_versions": {dataset.json()["id"]: 1},
                        "node_id": "agg",
                        "port": "output",
                        "definition": {**formal, "nodes": [root, agg], "edges": formal["edges"][:1]},
                    }
                    counts = []
                    for alias in ("people", "total"):
                        agg["config"]["measures"][0]["alias"] = alias
                        result = client.post(API + "/draft/preview", headers=viewer, json=unsaved)
                        assert result.status_code == 200, result.text
                        node = result.json()["nodes"][-1]
                        assert node["suppressed"]
                        assert node["rows"] == [{alias: None, "department_name": None}]
                        counts.append(node["small_groups"])
                    assert counts == [2, 2]
                    assert (
                        client.put(
                            f"{API}/internal-shares/canvas/{canvas_id}",
                            headers=owner,
                            json={"expected_version": 2, "items": share_items},
                        ).status_code
                        == 200
                    )
                    assert client.get(API + "/draft", headers=owner, params=params).json()["conflict"]
                    assert (
                        client.put(
                            API + "/draft", headers=owner, json={**draft, "revision": saved_draft.json()["revision"]}
                        ).json()["code"]
                        == "OBJECT_VERSION_CONFLICT"
                    )
                    revoked = client.post(
                        API + "/datasets",
                        headers=owner,
                        json={
                            "id": dataset.json()["id"],
                            "version": 1,
                            "name": "样本",
                            "definition": definition,
                            "grants": grants[1:],
                        },
                    )
                    assert revoked.status_code == 200, revoked.text
                    assert client.post(API + "/draft/preview", headers=viewer, json=unsaved).status_code == 403
                    assert client.post(path + "/execute", headers=limited, json={"version": 3}).status_code == 200
                with local.begin() as c, biz.begin() as ext:
                    dept = tenant.departments["finance"]
                    c.execute(
                        text("UPDATE employees SET primary_department_id=:dept WHERE employee_type='member'"),
                        {"dept": dept},
                    )
                    ext.execute(text("UPDATE amounts SET dept=:dept"), {"dept": str(dept)})
                if source != "employees":
                    verify(viewer)
                else:
                    empty = client.post(path + "/execute", headers=limited, json={"version": 3})
                    assert all(not n["rows"] and not n["small_groups"] for n in empty.json()["nodes"])
                    with local.begin() as c:
                        c.execute(
                            text(
                                "DELETE FROM role_permissions WHERE role_id=:role "
                                "AND permission_code='analysis:canvas:execute'"
                            ),
                            {"role": tenant.roles["dept_manager"]},
                        )
                        c.execute(text("UPDATE policy_version SET version=version+1"))
                    assert client.post(path + "/schema", headers=limited, json={"version": 3}).status_code == 200
                    assert client.post(path + "/execute", headers=limited, json={"version": 3}).status_code == 403
                    assert (
                        client.post(
                            API + "/draft/preview",
                            headers=limited,
                            json={**unsaved, "dataset_versions": {dataset.json()["id"]: 2}},
                        ).status_code
                        == 403
                    )
                with local.begin() as c:
                    logs = (
                        c.execute(text("SELECT detail FROM tenant_audit_events WHERE action LIKE 'analysis%.execute'"))
                        .scalars()
                        .all()
                    )
                    assert logs
                    assert {log["suppressed"] for log in logs} == {True, False}
                    for log in logs:
                        if log["node_type"] == "schema":
                            continue
                        assert log["run_id"]
                        assert log["status"] in {"succeeded", "failed", "cancelled"}
                        if log["node_id"] == "root" or log["suppressed"]:
                            assert log["row_count"] == 0
                        assert all(secret not in str(log) for secret in ("销售部", "办事处", "score", "compute("))
                    assert all(secret not in str(logs) for secret in ("department_key", str(a), str(b)))
                if source == "employee_no":
                    # 模拟收紧前已保存、已确认的涉人代码。空表也必须在校验时拒绝，不能改写原定义。
                    for fn in ("median", "std", "var"):
                        code = f'def compute(df): return df["score"].{fn}()'
                        with local.begin() as c:
                            c.execute(
                                text("""
                                    UPDATE analysis_canvases SET
                                        definition = jsonb_set(definition, '{nodes,3,config,code}',
                                            to_jsonb(CAST(:code AS text))),
                                        python_provenance = jsonb_set(python_provenance, '{py,code_sha256}',
                                            to_jsonb(CAST(:hash AS text))),
                                        confirmations = jsonb_set(confirmations, '{py,confirmed_code_sha256}',
                                            to_jsonb(CAST(:hash AS text)))
                                    WHERE id = :id
                                """),
                                {"id": created.json()["id"], "code": code, "hash": sha256(code.encode()).hexdigest()},
                            )
                        for action in ("schema", "execute"):
                            rejected = client.post(f"{path}/{action}", headers=viewer, json={"version": 2})
                            assert rejected.status_code == 422, rejected.text
                            assert "涉人 Python 汇总仅支持 mean 和 sum" in rejected.json()["message"]
                            (issue,) = rejected.json()["detail"]["issues"]
                            assert (issue["code"], issue["node_id"], issue["field"]) == (
                                "person_reduction_forbidden",
                                "py",
                                "code",
                            )
                        stored = client.get(path, headers=owner).json()["definition"]
                        assert stored["nodes"][3]["config"]["code"] == code
        finally:
            local.dispose()
            biz.dispose()
            asyncio.run(cleanup_golden_sample(sample))
