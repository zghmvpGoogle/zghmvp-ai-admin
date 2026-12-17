"""真实租户事务覆盖准入、运行归属、取消与完成竞争和只追加审计。"""

import asyncio
import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import polars as pl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth import TenantContext
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import OnPort, Progress, run
from app.engine.analytics.isolation import IsolationError, Job, Pipe, WorkerCrashed
from app.engine.analytics.sandbox import Limits, View
from app.main import create_app
from app.modules.analysis.quotas_service import PlanAnalysisLimits
from app.modules.analysis.runs import RunTracker
from app.modules.analysis.runs import status as run_status
from tests.api.test_data_sources import _auth, _login_tenant, _make_settings
from tests.conftest import temporary_platform_database, temporary_tenant_database
from tests.fixtures.permission_matrix_sample import build_golden_sample, cleanup_golden_sample
from tests.unit.test_analysis_combine import TABLE, A, B, filtered_lookup, person
from tests.unit.test_analysis_formula import _formula
from tests.unit.test_analysis_graph import link
from tests.unit.test_analysis_plan import LIMITS

API = "/api/v1/tenant/analysis"


def test_run_control_and_audit(platform_admin_url: str) -> None:
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
        try:
            with local.begin() as c:
                for permission in ("analysis:canvas:execute", "analysis:canvas:read"):
                    c.execute(
                        text("INSERT INTO role_permissions(role_id,permission_code) VALUES (:role,:perm)"),
                        {"role": tenant.roles["dept_manager"], "perm": permission},
                    )
            app = create_app(settings=_make_settings(url, secrets.token_hex(32), generate_encryption_key()))
            with TestClient(app, base_url="https://testserver") as client, ThreadPoolExecutor(1) as pool:

                def login(name: str) -> dict[str, str]:
                    return _auth(_login_tenant(client, username=name, tenant_id=tenant.tenant_id))

                owner = login(tenant.initial_admin_username)
                other = login(sample.accounts["王芳"].username)
                settings = client.put(
                    "/api/v1/tenant/settings",
                    headers=owner,
                    json={
                        "expected_version": 1,
                        "changes": [
                            {"key": "analysis.concurrent_per_user", "action": "set", "value": 1},
                            {"key": "analysis.concurrent_per_tenant", "action": "set", "value": 1},
                            {"key": "analysis.memory_mb", "action": "set", "value": 64},
                        ],
                    },
                )
                assert settings.status_code == 200, settings.text
                dataset = client.post(
                    API + "/datasets",
                    headers=owner,
                    json={"name": "内部部门", "definition": {"kind": "departments"}, "grants": []},
                ).json()["id"]
                definition = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset}},
                        {"id": "report", "type": "output", "config_version": 1, "config": {}},
                    ],
                    "edges": [
                        {
                            "id": "edge",
                            "source": "root",
                            "source_port": "output",
                            "target": "report",
                            "target_port": "main",
                            "ordinal": 0,
                        }
                    ],
                }
                created = client.post(
                    API + "/canvases", headers=owner, json={"name": "内部测试", "definition": definition}
                )
                assert created.status_code == 200, created.text
                execute = API + "/canvases/" + created.json()["id"] + "/execute"
                identifier = str(uuid4())
                status = API + "/runs/" + identifier
                request = {"run_id": identifier, "version": 1}
                ready, release = Event(), Event()

                def wait_for_cancel(
                    job: Job,
                    graph: PlanGraph,
                    views: dict[UUID, View],
                    scope: str,
                    port: str | None,
                    progress: Progress,
                    *,
                    on_port: OnPort,
                ) -> object:
                    result = run(job, graph, views, scope, port, progress, on_port=on_port)
                    ready.set()
                    assert release.wait(15)
                    return result

                with patch("app.modules.analysis.validation.run", side_effect=wait_for_cancel):
                    work = pool.submit(client.post, execute, headers=owner, json=request)
                    try:
                        assert ready.wait(15)
                        current = client.get(status, headers=owner).json()
                        assert current["state"] == "running"
                        assert {n["node_id"] for n in current["nodes"]} == {"root", "report"}
                        assert client.get(status, headers=other).status_code == 404
                        assert client.post(status + "/cancel", headers=other).status_code == 404
                        assert (
                            client.post(execute, headers=owner, json={"version": 1}).json()["code"]
                            == "ANALYSIS_USER_BUSY"
                        )
                        assert (
                            client.post(execute, headers=other, json={"version": 1}).json()["code"]
                            == "ANALYSIS_TENANT_BUSY"
                        )
                        assert client.post(status + "/cancel", headers=owner).status_code == 200
                    finally:
                        release.set()
                    response = work.result(timeout=10)
                assert response.json()["code"] == "ANALYSIS_CANCELLED", response.text
                final = client.get(status, headers=owner).json()
                assert final["state"] == "cancelled"
                assert client.post(status + "/cancel", headers=owner).json() == final
                assert client.post(execute, headers=owner, json=request).status_code == 409
                with local.begin() as c:
                    records = (
                        c.execute(
                            text("SELECT detail FROM tenant_audit_events WHERE detail->>'run_id'=:id"),
                            {"id": identifier},
                        )
                        .scalars()
                        .all()
                    )
                    assert sorted(r["node_id"] for r in records) == ["", "report", "root"]
                    assert next(r for r in records if not r["node_id"])["status"] == "cancelled"
                    for record in records:
                        assert set(record) == {
                            "node_id",
                            "node_type",
                            "run_id",
                            "dataset_ids",
                            "status",
                            "duration_ms",
                            "error_code",
                            "row_count",
                            "suppressed",
                            "sha256",
                        }
                        assert record["dataset_ids"] == dataset
                        assert record["row_count"] == 0
                        assert not record["sha256"]
                stream_headers = {**owner, "Accept": "application/x-ndjson"}
                duplicate = client.post(execute, headers=stream_headers, json=request)
                assert duplicate.status_code == 409
                assert duplicate.json()["code"] == "OBJECT_VERSION_CONFLICT"
                # 阻塞下游 IPC 读取，真实 POST 在此期间必须已能读到上游端口，且取消后没有迟到结果。
                read = Pipe.read_frame
                for cancel in (False, True):
                    gate = Event()
                    blocked = Event()
                    run_id = str(uuid4())
                    stream_status = API + "/runs/" + run_id
                    received = 0

                    def slow_report(
                        pipe: Pipe, rows: int, gate: Event = gate, blocked: Event = blocked
                    ) -> pl.DataFrame:
                        nonlocal received
                        received += 1
                        if received == 2:
                            blocked.set()
                            assert gate.wait(8), "下游未放行时浏览器未收到上游端口"
                        return read(pipe, rows)

                    with (
                        patch.object(Pipe, "read_frame", slow_report),
                        client.stream(
                            "POST",
                            execute,
                            headers=stream_headers,
                            json={"version": 1, "run_id": run_id, "node_id": "report", "port": "output"},
                        ) as response,
                    ):
                        try:
                            assert response.status_code == 200
                            assert response.headers["content-type"] == "application/x-ndjson"
                            lines = response.iter_lines()
                            first = json.loads(next(lines))
                            assert blocked.wait(2)
                            assert first["type"] == "port"
                            assert first["run_id"] == run_id
                            assert first["node"]["node_id"] == "root"
                            assert first["node"]["rows"]
                            assert "evidence" not in first["node"]
                            current = client.get(stream_status, headers=owner).json()
                            assert current["state"] == "running"
                            assert "row_count" not in str(current)
                            if cancel:
                                assert client.post(stream_status + "/cancel", headers=owner).status_code == 200
                        finally:
                            gate.set()
                        remaining = [json.loads(line) for line in lines]
                    assert all(frame["run_id"] == run_id for frame in remaining)
                    if cancel:
                        (error_frame,) = remaining
                        assert error_frame["type"] == "error"
                        assert error_frame["error"]["code"] == "ANALYSIS_CANCELLED"
                        assert "evidence" not in str(remaining)
                    else:
                        report, done = remaining
                        assert report["node"]["node_id"] == "report"
                        assert done["type"] == "done"
                        assert not done["candidate"]
                        assert [p["node_id"] for p in done["ports"]] == ["root", "report"]
                        assert done["status"] == client.get(stream_status, headers=owner).json()
                        assert "rows" not in str(done)
                success = client.post(execute, headers=owner, json={"version": 1}).json()["status"]
                assert success["state"] == "succeeded"
                assert client.post(API + "/runs/" + success["run_id"] + "/cancel", headers=owner).json() == success
                for state in (current, final, success):
                    assert all(set(n) == {"node_id", "state", "duration_ms", "error_code"} for n in state["nodes"])
                    assert "内部" not in str(state)
                worker = Path(__file__).resolve().parents[1] / "fixtures/analysis_memory/worker.py"
                with patch("app.engine.analytics.isolation.__file__", str(worker)):
                    exceeded = client.post(execute, headers=owner, json={"version": 1})
                assert exceeded.json()["code"] == "ANALYSIS_LIMIT", exceeded.text
                assert exceeded.json()["detail"]["status"]["nodes"][0]["error_code"] == "ANALYSIS_LIMIT"
                for error, code in (
                    (IsolationError, "ANALYSIS_ISOLATION"),
                    (TimeoutError, "ANALYSIS_TIMEOUT"),
                    (WorkerCrashed, "INTERNAL_ERROR"),
                ):
                    with patch("app.modules.analysis.validation.run", side_effect=error("绝不回传异常内容")):
                        failed = client.post(execute, headers=owner, json={"version": 1})
                    assert failed.json()["code"] == code
                    assert "绝不回传" not in failed.text
                    first, downstream = failed.json()["detail"]["status"]["nodes"]
                    assert first["state"] == "failed"
                    assert first["error_code"] == code
                    assert downstream["state"] == "skipped"
        finally:
            local.dispose()
            asyncio.run(cleanup_golden_sample(sample))


def test_pending_nodes_keep_their_own_start_times() -> None:
    tracker = RunTracker(
        Mock(spec=TenantContext),
        Mock(spec=AsyncSession),
        uuid4(),
        LIMITS,
        None,
        candidate=True,
        platform=Mock(spec=AsyncSession),
    )
    with patch("app.modules.analysis.runs.monotonic", side_effect=[0, 0, 1, 2, 3, 4, 5, 6]):
        tracker.prepare(PlanGraph(filtered_lookup()), recipe=False)
        first, second, branch = tracker.status.nodes[:3]
        for node in (first, second, branch):
            tracker._progress(node.node_id, False, 0, False)
        tracker._progress(branch.node_id, True, 0, False)
        tracker._drain()
        assert tracker.current is second
        assert [n.duration_ms for n in (first, second, branch)] == [4000, 3000, 1000]
        tracker._progress(first.node_id, True, 2, False)
        tracker._progress(second.node_id, True, 2, False)
        tracker._drain()
        assert first.duration_ms == second.duration_ms == 5000


def test_lookup_progress_and_audit_wait_for_label_verification(platform_admin_url: str) -> None:
    plan = filtered_lookup()
    plan.nodes.append(_formula("total / people"))
    plan.edges.append(link("agg", "calc"))
    graph = PlanGraph(plan)
    views = {A: person(), B: TABLE}
    graph.validate(views, [], None, LIMITS)
    assert not graph.issues
    read = Pipe.read_frame

    def duplicate_group(pipe: Pipe, rows: int) -> pl.DataFrame:
        frame = read(pipe, rows)
        return frame.vstack(frame.head(1)) if "extra" in frame.columns else frame

    async def execute(tracker: RunTracker) -> None:
        async with tracker:
            tracker.prepare(graph, recipe=False)
            job = Job(LIMITS)
            await tracker.supervise(
                job,
                lambda progress: run(
                    job, graph, views, "0" * 64, None, progress, on_port=lambda n, _p, _s: published.append(n.id)
                ),
            )

    published: list[str] = []

    async def exercise(url: str) -> None:
        sample = await build_golden_sample(url)
        account = sample.accounts["王芳"]
        ctx = Mock(
            spec=TenantContext,
            tenant_id=sample.tenants["A"].tenant_id,
            employee_id=account.employee_ids_by_tenant["A"],
        )
        ctx.require_human_account_id.return_value = account.account_id
        platform_engine = create_async_engine(url, poolclass=NullPool)
        engine = create_async_engine(make_url(url).set(database=sample.tenants["A"].database_name), poolclass=NullPool)
        try:
            async with AsyncSession(platform_engine) as platform, AsyncSession(engine) as db:
                for tampered in (True, False):
                    identifier = uuid4()
                    tracker = RunTracker(ctx, db, identifier, LIMITS, None, candidate=True, platform=platform)
                    if tampered:
                        with (
                            patch.object(Pipe, "read_frame", duplicate_group),
                            pytest.raises(ValueError, match="授权部门分区"),
                        ):
                            await execute(tracker)
                        assert tracker.counts.keys().isdisjoint({"agg", "calc"})
                        assert set(published).isdisjoint({"agg", "calc"})
                    else:
                        await execute(tracker)
                        assert published[-2:] == ["agg", "calc"]
                    status = await run_status(ctx, db, identifier, cancel=False)
                    expected = "failed" if tampered else "succeeded"
                    assert status.state == expected
                    assert [n.state for n in status.nodes if n.node_id in ("agg", "calc")] == [expected, expected]
                    records = await db.scalars(
                        text("SELECT detail FROM tenant_audit_events WHERE detail->>'run_id'=:id"),
                        {"id": str(identifier)},
                    )
                    audited = {r["node_id"]: (r["status"], r["row_count"]) for r in records}
                    for node in ("agg", "calc", ""):
                        assert audited[node] == (expected, 0 if tampered else 2 if node else 4)
        finally:
            await engine.dispose()
            await platform_engine.dispose()
            await cleanup_golden_sample(sample)

    with temporary_platform_database(platform_admin_url) as (_, url):
        asyncio.run(exercise(url))


def test_run_lease_and_task_cancellation(platform_admin_url: str) -> None:
    ctx = Mock(spec=TenantContext, tenant_id=uuid4(), employee_id=uuid4())
    ctx.require_human_account_id.return_value = uuid4()
    identifier = uuid4()
    limits = Limits(5, 64, 1, 5, 100, per_user=1)
    plan_limits_stub = PlanAnalysisLimits(
        plan_id=uuid4(),
        plan_code="lease_test",
        plan_name="租期测试套餐",
        max_analysis_projects=10,
        max_analysis_concurrent_runs=limits.per_tenant,
        max_analysis_schedules=10,
        max_analysis_share_links=10,
        analysis_history_retention_days=30,
    )

    async def _load_stub_plan_limits(*_args: object, **_kwargs: object) -> PlanAnalysisLimits:
        return plan_limits_stub

    async def exercise(platform_url: str, url: str) -> None:
        platform_engine = create_async_engine(platform_url, poolclass=NullPool)
        engine = create_async_engine(url, poolclass=NullPool)
        with patch("app.modules.analysis.runs.quotas_service.load_tenant_plan_analysis_limits", _load_stub_plan_limits):
            async with (
                AsyncSession(platform_engine) as platform_db,
                AsyncSession(engine) as db,
                AsyncSession(engine) as other,
            ):
                tracker = RunTracker(ctx, db, identifier, limits, None, candidate=True, platform=platform_db)
                cancellation = asyncio.CancelledError("取消请求")

                async def run_and_disconnect() -> None:
                    async with tracker:
                        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                        await tracker.protect_snapshot()
                        await other.execute(text("UPDATE analysis_runs SET expires_at=now()-interval '4 minutes'"))
                        await other.commit()
                        with pytest.raises(AppError) as busy:
                            await RunTracker(
                                ctx, other, uuid4(), limits, None, candidate=True, platform=platform_db
                            ).__aenter__()
                        assert busy.value.code == ErrorCode.ANALYSIS_USER_BUSY
                        await other.rollback()
                        assert (await run_status(ctx, other, identifier, cancel=False)).state == "queued"
                        await db.rollback()
                        with patch("app.modules.analysis.runs.monotonic", return_value=10):
                            await tracker.checkpoint()
                            renewed = await other.scalar(text("SELECT expires_at FROM analysis_runs"))
                            assert await other.scalar(text("SELECT expires_at > now() FROM analysis_runs"))
                            await tracker.checkpoint()
                            assert await other.scalar(text("SELECT expires_at FROM analysis_runs")) == renewed
                        with patch("app.modules.analysis.runs.monotonic", return_value=11):
                            await tracker.checkpoint()
                            assert await other.scalar(text("SELECT expires_at FROM analysis_runs")) > renewed
                        raise cancellation

                with pytest.raises(asyncio.CancelledError) as cancelled:
                    await run_and_disconnect()
                assert cancelled.value is cancellation
                result = await run_status(ctx, other, identifier, cancel=False)
                assert result.state == "cancelled"
                assert result.error_code == ErrorCode.ANALYSIS_CANCELLED
                assert not await other.scalar(text("SELECT active FROM analysis_runs"))

                # 模拟进程崩溃。宽限期内不回收，也不取得运行编号锁。
                await other.execute(text("UPDATE analysis_runs SET active=true, expires_at=now()-interval '2 minutes'"))
                await other.commit()
                with pytest.raises(AppError) as busy:
                    await RunTracker(ctx, db, uuid4(), limits, None, candidate=True, platform=platform_db).__aenter__()
                assert busy.value.code == ErrorCode.ANALYSIS_USER_BUSY
                assert await other.scalar(
                    text("SELECT pg_try_advisory_xact_lock(hashtextextended(id::text, 1)) FROM analysis_runs")
                )
                await db.rollback()
                await other.execute(text("UPDATE analysis_runs SET expires_at=now()-interval '4 minutes'"))
                await other.commit()
                async with RunTracker(ctx, db, uuid4(), limits, None, candidate=True, platform=platform_db):
                    assert not await other.scalar(
                        text("SELECT count(*) FROM analysis_runs WHERE id=:id"), {"id": identifier}
                    )
        await engine.dispose()
        await platform_engine.dispose()

    with (
        temporary_platform_database(platform_admin_url) as (_, platform_url),
        temporary_tenant_database(platform_admin_url) as (_, url),
    ):
        asyncio.run(exercise(platform_url, url))


def test_list_canvas_runs_metadata_and_isolation(platform_admin_url: str) -> None:
    """运行历史元数据接口仅返回本人元数据，且严格不泄露行数、业务数据或他人记录。"""
    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        local = create_engine(make_url(url).set(database=tenant.database_name), poolclass=NullPool)
        try:
            with local.begin() as c:
                for permission in (
                    "analysis:canvas:execute",
                    "analysis:canvas:read",
                    "analysis:dataset:read",
                    "org:department:read",
                ):
                    c.execute(
                        text("INSERT INTO role_permissions(role_id,permission_code) VALUES (:role,:perm)"),
                        {"role": tenant.roles["dept_manager"], "perm": permission},
                    )
            app = create_app(settings=_make_settings(url, secrets.token_hex(32), generate_encryption_key()))
            with TestClient(app, base_url="https://testserver") as client:

                def login(name: str) -> dict[str, str]:
                    return _auth(_login_tenant(client, username=name, tenant_id=tenant.tenant_id))

                owner = login(tenant.initial_admin_username)
                collaborator_emp_id = str(sample.accounts["王芳"].employee_ids_by_tenant["A"])
                collaborator = login(sample.accounts["王芳"].username)

                dataset_res = client.post(
                    API + "/datasets",
                    headers=owner,
                    json={
                        "name": "内部部门",
                        "definition": {"kind": "departments"},
                        "grants": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": collaborator_emp_id,
                                "access_level": "read",
                            }
                        ],
                    },
                )
                assert dataset_res.status_code == 200, dataset_res.text
                dataset_id = dataset_res.json()["id"]
                definition = {
                    "schema_version": 2,
                    "nodes": [
                        {"id": "root", "type": "dataset", "config_version": 1, "config": {"dataset_id": dataset_id}},
                        {"id": "report", "type": "output", "config_version": 1, "config": {}},
                    ],
                    "edges": [
                        {
                            "id": "edge",
                            "source": "root",
                            "source_port": "output",
                            "target": "report",
                            "target_port": "main",
                            "ordinal": 0,
                        }
                    ],
                }
                created = client.post(
                    API + "/canvases", headers=owner, json={"name": "历史记录测试", "definition": definition}
                )
                assert created.status_code == 200, created.text
                canvas_id = created.json()["id"]

                # 未授权用户访问返回 404
                denied = client.get(f"{API}/canvases/{canvas_id}/runs", headers=collaborator)
                assert denied.status_code == 404, denied.text

                # 不存在的画布返回 404
                missing = client.get(f"{API}/canvases/{uuid4()}/runs", headers=owner)
                assert missing.status_code == 404, missing.text

                # 本人执行正式画布一次
                run_id = str(uuid4())
                exec_res = client.post(
                    f"{API}/canvases/{canvas_id}/execute",
                    headers=owner,
                    json={"run_id": run_id, "version": 1},
                )
                assert exec_res.status_code == 200, exec_res.text

                # 本人读取运行历史，返回严格元数据
                history_res = client.get(f"{API}/canvases/{canvas_id}/runs?limit=10", headers=owner)
                assert history_res.status_code == 200, history_res.text
                items = history_res.json()["items"]
                assert len(items) == 1
                record = items[0]
                assert set(record.keys()) == {
                    "run_id",
                    "state",
                    "error_code",
                    "duration_ms",
                    "occurred_at",
                    "is_recipe",
                }
                assert record["run_id"] == run_id
                assert record["state"] == "succeeded"
                assert record["error_code"] is None
                assert isinstance(record["duration_ms"], int)
                assert record["duration_ms"] >= 0
                assert record["is_recipe"] is False

                # 授权协作者只读画布后，协作者仅看到本人的运行记录（看不到创建者的运行记录）
                grant_res = client.put(
                    f"{API}/internal-shares/canvas/{canvas_id}",
                    headers=owner,
                    json={
                        "expected_version": 1,
                        "items": [
                            {
                                "grantee_type": "employee",
                                "grantee_id": collaborator_emp_id,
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
                collab_history = client.get(f"{API}/canvases/{canvas_id}/runs", headers=collaborator)
                assert collab_history.status_code == 200, collab_history.text
                assert collab_history.json()["items"] == []
        finally:
            local.dispose()
            asyncio.run(cleanup_golden_sample(sample))
