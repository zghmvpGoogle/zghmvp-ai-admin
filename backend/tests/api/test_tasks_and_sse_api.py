"""任务中心与 SSE 实时通道集成测试（真实 PostgreSQL 18 + Procrastinate worker + 双实例，C1–C3 / B1–B5）。"""

import asyncio
import contextlib
import json
import secrets
import socket
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2 as httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text, update

import app.modules.exports.service as exports_service
from app.auth import TenantAuditAction
from app.core.config_registry import SSE_MAX_CONNECTIONS_PER_ACCOUNT_KEY
from app.core.errors import ErrorCode
from app.core.platform_listener import ListenerState
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password_async
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.core.task_types import TaskStatus, TaskVisibility
from app.core.tokens import create_access_token
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.auth_sessions import ServerSession, SessionStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.exports import ExportJob
from app.db.tenant.rbac import EmployeeRoleAssignment
from app.main import create_app
from app.tasks.app import import_task_modules
from app.tasks.dispatch import TaskCenterMeta, defer_platform_task
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tasks.task_center import SAFE_TECHNICAL_FAILURE_MESSAGE, report_progress
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _build_settings(db_url: str, storage_root: Path) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        file_storage_root=storage_root,
        file_delivery_mode=FileDeliveryMode.DIRECT,
        config_encryption_key=SecretStr(generate_encryption_key()),
    )


def _login_pending(client: TestClient, *, username: str, password: str) -> str:
    client.cookies.clear()
    r = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r.status_code == 200, r.text
    return str(r.json()["access_token"])


def _enter_tenant(client: TestClient, pending_token: str, tenant_id: UUID) -> str:
    r = client.post("/api/v1/session/tenant", headers=_auth(pending_token), json={"tenant_id": str(tenant_id)})
    assert r.status_code == 200, r.text
    return str(r.json()["access_token"])


def _enter_platform(client: TestClient, pending_token: str) -> str:
    r = client.post("/api/v1/session/platform", headers=_auth(pending_token))
    assert r.status_code == 200, r.text
    return str(r.json()["access_token"])


async def _create_platform_admin(db_url: str, *, username: str, password: str) -> UUID:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    account_id = uuid4()
    pw_hash = await hash_password_async(password)
    try:
        async with factory() as session, session.begin():
            session.add(
                PlatformAccount(
                    id=account_id,
                    username=username,
                    display_name="测试平台管理员",
                    email=f"{username}@example.com",
                    password_hash=pw_hash,
                    status=PlatformAccountStatus.ACTIVE,
                    password_change_required=False,
                )
            )
            session.add(
                PlatformAdmin(
                    account_id=account_id,
                    status=PlatformAdminStatus.ENABLED,
                )
            )
        return account_id
    finally:
        await engine.dispose()


async def _parse_sse_events(
    lines_iter: AsyncIterator[str],
    *,
    stop_after_types: set[str] | None = None,
    max_events: int = 10,
    timeout: float = 8.0,
    on_ready: asyncio.Event | None = None,
) -> tuple[list[tuple[str, dict[str, Any]]], int]:
    """从流式 HTTP 响应逐行解析 SSE 事件帧与 `: ping` 心跳计数。"""
    events: list[tuple[str, dict[str, Any]]] = []
    heartbeats = 0
    current_event: str | None = None
    data_lines: list[str] = []

    async def _collect() -> None:
        nonlocal heartbeats, current_event, data_lines
        async for line in lines_iter:
            if line == ": ping":
                heartbeats += 1
                if stop_after_types and "__ping__" in stop_after_types:
                    return
                continue
            if line.startswith("event:"):
                current_event = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                data_lines.append(line.removeprefix("data:").strip())
            elif line == "":
                if current_event is not None and data_lines:
                    parsed = json.loads("\n".join(data_lines))
                    events.append((current_event, parsed))
                    if current_event == "ready" and on_ready is not None:
                        on_ready.set()
                    if stop_after_types and current_event in stop_after_types:
                        return
                    if len(events) >= max_events:
                        return
                current_event = None
                data_lines = []

    await asyncio.wait_for(_collect(), timeout=timeout)
    return events, heartbeats


class _TestUvicornServer(uvicorn.Server):
    """测试专用 uvicorn Server：在子任务中运行时不覆盖进程信号处理器。"""

    def install_signal_handlers(self) -> None:
        return None


@asynccontextmanager
async def _serve_uvicorn(app_obj: FastAPI) -> AsyncGenerator[str]:
    """在当前事件循环中启动真实 HTTP/1.1 uvicorn 实例（绑定 127.0.0.1:0）以支持真实增量 SSE 流式读取。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    sock.setblocking(False)
    port = sock.getsockname()[1]

    config = uvicorn.Config(
        app=app_obj,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        timeout_graceful_shutdown=1,
    )
    server = _TestUvicornServer(config)
    serve_task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.02)
        if not server.started:
            raise RuntimeError("uvicorn 测试实例未能在超时内启动")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(serve_task, timeout=3.0)
        if not serve_task.done():
            serve_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await serve_task
        sock.close()


async def _wait_listener_connected(app_obj: FastAPI, *, timeout: float = 8.0) -> None:
    listener = app_obj.state.platform_listener
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if listener.state is ListenerState.CONNECTED:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"平台监听器未能在 {timeout}s 内进入 CONNECTED，当前状态：{listener.state}")


def test_c1_c2_c3_task_visibility_progress_failure_and_manual_retry(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C1–C3：工作区隔离与 system 不可见、异步导出进度与失败分类、手动重试沿用业务操作号与幂等转交。"""
    storage_root = (tmp_path / "storage_c").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        plat_admin_username = f"plat_admin_{uuid4().hex[:6]}"
        plat_admin_id = asyncio.run(
            _create_platform_admin(db_url, username=plat_admin_username, password=GOLDEN_ACCOUNT_PASSWORD)
        )
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        import_task_modules()
        settings = _build_settings(db_url, storage_root)
        app = create_app(settings=settings)
        try:
            with TestClient(app, base_url="https://testserver") as client:
                # 强制导出走异步通道（通过打桩同步阈值=0）
                monkeypatch.setattr(exports_service, "get_export_sync_max_rows", lambda: 0)

                # 登录陈静（同时在租户 A 与租户 B 拥有成员资格，在 A 有导出权，在 B 无导出权）与平台管理员
                chen_pending = _login_pending(
                    client,
                    username=sample.accounts["陈静"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                )
                # 待选租户会话 listMyTasks 返回空列表
                r_pending_tasks = client.get("/api/v1/me/tasks", headers=_auth(chen_pending))
                assert r_pending_tasks.status_code == 200
                assert r_pending_tasks.json()["items"] == []

                chen_a_tok = _enter_tenant(client, chen_pending, tenant_a.tenant_id)
                admin_a_pending = _login_pending(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                )
                admin_a_tok = _enter_tenant(client, admin_a_pending, tenant_a.tenant_id)
                plat_pending = _login_pending(
                    client,
                    username=plat_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                )
                plat_tok = _enter_platform(client, plat_pending)

                # 无 task:item:read 权限的普通成员（陈静）访问 listTenantTasks -> 403
                r_tenant_denied = client.get("/api/v1/tenant/tasks", headers=_auth(chen_a_tok))
                assert r_tenant_denied.status_code == 403
                assert r_tenant_denied.json()["code"] == ErrorCode.PERMISSION_DENIED.value

                # 1) 发起异步导出（202），先注入一次技术故障（模拟磁盘异常）验证 retryable=true 且不泄露异常原文
                r_exp = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(chen_a_tok),
                    json={"scope": "all_filtered", "query": {"page": 1, "page_size": 20}},
                )
                assert r_exp.status_code == 202, r_exp.text
                export_id = UUID(r_exp.json()["export_id"])

                # 同步查出该导出任务的 business_op_id，并插入一条 system 任务验证绝不出现在任何列表
                async def _relay_and_insert_system_task() -> UUID:
                    p_eng = create_platform_engine(db_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            p_fac() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            exp_row = (
                                await ts.execute(select(ExportJob).where(ExportJob.id == export_id))
                            ).scalar_one()
                            assert exp_row.business_op_id is not None
                            bop_id = exp_row.business_op_id

                        relay_res = await relay_tenant_outbox(tenant_a.tenant_id, p_fac, engine_pool=pool)
                        assert relay_res.relayed_count == 1

                        # 写入一条 system 可见性任务
                        async with p_fac() as ps, ps.begin():
                            await defer_platform_task(
                                ps,
                                "audit.platform_retention",
                                {"payload_version": 1},
                                tenant_id=None,
                                business_op_id=uuid4(),
                                meta=TaskCenterMeta(
                                    kind="audit.platform_retention",
                                    title="系统留存清理",
                                    visibility=TaskVisibility.SYSTEM,
                                    initiator_account_id=plat_admin_id,
                                ),
                            )
                        return bop_id
                    finally:
                        await dispose_all_tenant_engines(engine_pool=pool)
                        await p_eng.dispose()

                business_op_id = asyncio.run(_relay_and_insert_system_task())

                # C1：陈静在租户 A 可见自己的导出任务；切到租户 B 后 listMyTasks 不可见、getMyTask -> 404
                r_my_a = client.get("/api/v1/me/tasks", headers=_auth(chen_a_tok))
                assert r_my_a.status_code == 200
                assert any(item["task_id"] == str(business_op_id) for item in r_my_a.json()["items"])

                # 租户管理员 listTenantTasks 可见，平台任务列表绝不含租户导出任务且不含 system 任务
                r_t_all = client.get("/api/v1/tenant/tasks", headers=_auth(admin_a_tok))
                assert r_t_all.status_code == 200
                assert any(item["task_id"] == str(business_op_id) for item in r_t_all.json()["items"])

                r_p_all = client.get("/api/v1/platform/tasks", headers=_auth(plat_tok))
                assert r_p_all.status_code == 200
                plat_items = r_p_all.json()["items"]
                assert all(item["kind"] != "exports.generate" for item in plat_items)
                assert all(item["kind"] != "audit.platform_retention" for item in plat_items)

                # 在未失败（queued）状态下调用 retryEmployeeExport -> 409 TASK_NOT_RETRYABLE(not_failed)
                r_retry_early = client.post(
                    f"/api/v1/tenant/users/exports/{export_id}/retry",
                    headers=_auth(chen_a_tok),
                )
                assert r_retry_early.status_code == 409
                assert r_retry_early.json()["code"] == ErrorCode.TASK_NOT_RETRYABLE.value
                assert r_retry_early.json()["detail"]["reason"] == "not_failed"

                # C2：注入技术异常运行真实 Procrastinate worker -> failed, retryable=True, 安全中文原因不含原始异常文本
                raw_exc_secret = "SECRET_DISK_IO_STACK_9981"
                original_render = exports_service.render_xlsx_bytes

                def _boom_render(**kwargs: object) -> bytes:
                    _ = kwargs
                    raise OSError(raw_exc_secret)

                monkeypatch.setattr(exports_service, "render_xlsx_bytes", _boom_render)
                asyncio.run(drain_queued_tasks_once(db_url, file_storage_root=storage_root))
                monkeypatch.setattr(exports_service, "render_xlsx_bytes", original_render)

                r_failed_task = client.get(f"/api/v1/me/tasks/{business_op_id}", headers=_auth(chen_a_tok))
                assert r_failed_task.status_code == 200
                failed_body = r_failed_task.json()
                assert failed_body["status"] == TaskStatus.FAILED.value
                assert failed_body["retryable"] is True
                assert failed_body["retry_operation"] == "retryEmployeeExport"
                assert failed_body["error_message"] == SAFE_TECHNICAL_FAILURE_MESSAGE
                assert raw_exc_secret not in (failed_body["error_message"] or "")
                assert failed_body["state_version"] >= 2

                # 终态单调不可逆：已失败记录上再上报进度（即便 force）也不回退为执行中
                async def _report_progress_after_failed() -> bool:
                    p_eng = create_platform_engine(db_url)
                    try:
                        async with create_platform_session_factory(p_eng)() as ps, ps.begin():
                            return await report_progress(
                                ps,
                                tenant_id=tenant_a.tenant_id,
                                business_op_id=UUID(str(business_op_id)),
                                done=1,
                                stage_label="迟到的进度",
                                force=True,
                            )
                    finally:
                        await p_eng.dispose()

                assert asyncio.run(_report_progress_after_failed()) is False
                r_still_failed = client.get(f"/api/v1/me/tasks/{business_op_id}", headers=_auth(chen_a_tok))
                assert r_still_failed.json()["status"] == TaskStatus.FAILED.value
                assert r_still_failed.json()["state_version"] == failed_body["state_version"]

                # 他人（admin_a）尝试重试陈静的导出 -> 404 NOT_FOUND
                r_other_retry = client.post(
                    f"/api/v1/tenant/users/exports/{export_id}/retry",
                    headers=_auth(admin_a_tok),
                )
                assert r_other_retry.status_code == 404

                # C3：本人发起手动重试 -> 202 queued，写入 export.retried 审计，沿用同一 business_op_id 且 run_no=2
                r_retry_ok = client.post(
                    f"/api/v1/tenant/users/exports/{export_id}/retry",
                    headers=_auth(chen_a_tok),
                )
                assert r_retry_ok.status_code == 202, r_retry_ok.text
                assert r_retry_ok.json()["status"] == "queued"

                async def _relay_twice_and_drain() -> None:
                    p_eng = create_platform_engine(db_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        # 连续转交两次：第 1 次重新入队，第 2 次幂等无操作
                        r1 = await relay_tenant_outbox(tenant_a.tenant_id, p_fac, engine_pool=pool)
                        r2 = await relay_tenant_outbox(tenant_a.tenant_id, p_fac, engine_pool=pool)
                        assert r1.relayed_count == 1
                        assert r2.relayed_count == 0

                        # 检查 export.retried 审计与 task_dispatches.run_no == 2
                        async with (
                            p_fac() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            disp = (
                                await ps.execute(
                                    select(TaskDispatch).where(
                                        TaskDispatch.tenant_id == tenant_a.tenant_id,
                                        TaskDispatch.business_op_id == business_op_id,
                                    )
                                )
                            ).scalar_one()
                            assert disp.run_no == 2
                            audit_cnt = (
                                (
                                    await ts.execute(
                                        select(TenantAuditEvent).where(
                                            TenantAuditEvent.action == TenantAuditAction.EXPORT_RETRIED.value,
                                            TenantAuditEvent.target_id == str(export_id),
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(audit_cnt) == 1
                    finally:
                        await dispose_all_tenant_engines(engine_pool=pool)
                        await p_eng.dispose()

                asyncio.run(_relay_twice_and_drain())
                asyncio.run(drain_queued_tasks_once(db_url, file_storage_root=storage_root))

                r_done_task = client.get(f"/api/v1/me/tasks/{business_op_id}", headers=_auth(chen_a_tok))
                assert r_done_task.status_code == 200
                done_body = r_done_task.json()
                assert done_body["status"] == TaskStatus.SUCCEEDED.value
                assert done_body["run_no"] == 2
                assert done_body["result_action"] == {"type": "download_export", "subject_id": str(export_id)}
                assert done_body["state_version"] > failed_body["state_version"]

                # C1：陈静切到租户 B 后，租户 A 的任务彻底不可见
                chen_b_tok = _enter_tenant(client, chen_a_tok, tenant_b.tenant_id)
                assert client.get("/api/v1/me/tasks", headers=_auth(chen_b_tok)).json()["items"] == []
                assert client.get(f"/api/v1/me/tasks/{business_op_id}", headers=_auth(chen_b_tok)).status_code == 404

                # C3：权限变化导致失败 -> retryable=False -> 重试报 TASK_NOT_RETRYABLE(non_retryable)
                chen_a_tok2 = _enter_tenant(client, chen_b_tok, tenant_a.tenant_id)
                r_exp2 = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(chen_a_tok2),
                    json={"scope": "all_filtered", "query": {"page": 1, "page_size": 20}},
                )
                assert r_exp2.status_code == 202
                export2_id = UUID(r_exp2.json()["export_id"])

                async def _revoke_chen_roles_and_relay() -> UUID:
                    p_eng = create_platform_engine(db_url)
                    p_fac = create_platform_session_factory(p_eng)
                    pool = TenantEnginePool()
                    try:
                        await relay_tenant_outbox(tenant_a.tenant_id, p_fac, engine_pool=pool)
                        async with (
                            p_fac() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            exp2 = (await ts.execute(select(ExportJob).where(ExportJob.id == export2_id))).scalar_one()
                            assert exp2.business_op_id is not None
                            bop2 = exp2.business_op_id
                            chen_emp_id = sample.accounts["陈静"].employee_ids_by_tenant["A"]
                            rows = (
                                (
                                    await ts.execute(
                                        select(EmployeeRoleAssignment).where(
                                            EmployeeRoleAssignment.employee_id == chen_emp_id
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            for row in rows:
                                await ts.delete(row)
                            await ts.commit()
                        return bop2
                    finally:
                        await dispose_all_tenant_engines(engine_pool=pool)
                        await p_eng.dispose()

                bop2 = asyncio.run(_revoke_chen_roles_and_relay())
                asyncio.run(drain_queued_tasks_once(db_url, file_storage_root=storage_root))

                r_non_retry_task = client.get(f"/api/v1/me/tasks/{bop2}", headers=_auth(chen_a_tok2))
                assert r_non_retry_task.status_code == 200
                nr_body = r_non_retry_task.json()
                assert nr_body["status"] == TaskStatus.FAILED.value
                assert nr_body["retryable"] is False
                assert nr_body["retry_operation"] is None
        finally:
            asyncio.run(cleanup_golden_sample(sample))


def test_b1_b2_b3_b4_b5_sse_auth_expiry_revocation_multi_instance_and_limits(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """B1–B5：SSE 建连鉴权、短令牌到期 reauth_required、撤销与断监听后校准关闭、双实例广播隔离与连接数上限。"""
    storage_root = (tmp_path / "storage_sse").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        plat_admin_username = f"plat_sse_{uuid4().hex[:6]}"
        plat_admin_id = asyncio.run(
            _create_platform_admin(db_url, username=plat_admin_username, password=GOLDEN_ACCOUNT_PASSWORD)
        )
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]

        async def _exercise() -> None:
            # 两个共享同一平台库的独立 FastAPI 实例（模拟多实例部署）
            shared_signing_key = secrets.token_hex(32)
            shared_enc_key = generate_encryption_key()
            settings_a = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(db_url),
                token_signing_key=SecretStr(shared_signing_key),
                file_storage_root=storage_root,
                file_delivery_mode=FileDeliveryMode.DIRECT,
                config_encryption_key=SecretStr(shared_enc_key),
            )
            settings_b = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(db_url),
                token_signing_key=SecretStr(shared_signing_key),
                file_storage_root=storage_root,
                file_delivery_mode=FileDeliveryMode.DIRECT,
                config_encryption_key=SecretStr(shared_enc_key),
            )
            app_a = create_app(settings=settings_a)
            app_b = create_app(settings=settings_b)

            async with (
                _serve_uvicorn(app_a) as url_a,
                _serve_uvicorn(app_b) as url_b,
                httpx.AsyncClient(base_url=url_a, timeout=15.0) as client_a,
                httpx.AsyncClient(base_url=url_b, timeout=15.0) as client_b,
            ):
                await _wait_listener_connected(app_a)
                await _wait_listener_connected(app_b)

                # B1: 未登录 -> 401 AUTH_REQUIRED
                r_unauth = await client_a.get("/api/v1/events/stream")
                assert r_unauth.status_code == 401
                assert r_unauth.json()["code"] == ErrorCode.AUTH_REQUIRED.value

                # B1: 待选租户会话 -> 403 TENANT_SELECTION_REQUIRED
                r_login = await client_a.post(
                    "/api/v1/session/login",
                    json={"login": sample.accounts["陈静"].username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                assert r_login.status_code == 200
                chen_pending = str(r_login.json()["access_token"])
                r_pending_sse = await client_a.get("/api/v1/events/stream", headers=_auth(chen_pending))
                assert r_pending_sse.status_code == 403
                assert r_pending_sse.json()["code"] == ErrorCode.TENANT_SELECTION_REQUIRED.value

                # 进入租户 A
                r_enter_a = await client_a.post(
                    "/api/v1/session/tenant",
                    headers=_auth(chen_pending),
                    json={"tenant_id": str(tenant_a.tenant_id)},
                )
                assert r_enter_a.status_code == 200
                chen_a_tok = str(r_enter_a.json()["access_token"])

                # 另开一个陈静登录会话进入租户 B，再开一个李华会话进入租户 A（无 task:item:read）
                client_b.cookies.clear()
                r_login_b = await client_b.post(
                    "/api/v1/session/login",
                    json={"login": sample.accounts["陈静"].username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                chen_b_tok = str(
                    (
                        await client_b.post(
                            "/api/v1/session/tenant",
                            headers=_auth(str(r_login_b.json()["access_token"])),
                            json={"tenant_id": str(tenant_b.tenant_id)},
                        )
                    ).json()["access_token"]
                )
                client_b.cookies.clear()
                r_login_li = await client_b.post(
                    "/api/v1/session/login",
                    json={"login": sample.accounts["李华"].username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                li_a_tok = str(
                    (
                        await client_b.post(
                            "/api/v1/session/tenant",
                            headers=_auth(str(r_login_li.json()["access_token"])),
                            json={"tenant_id": str(tenant_a.tenant_id)},
                        )
                    ).json()["access_token"]
                )

                # B4: 多实例广播（实例 B 建连，实例 A 推进任务进度 -> 实例 B 收到 task.updated；租户 B 与李华收不到）
                task_op_id = uuid4()
                received_b: list[tuple[str, dict[str, Any]]] = []
                received_other: list[tuple[str, dict[str, Any]]] = []

                ready_main = asyncio.Event()
                ready_iso_b = asyncio.Event()
                ready_iso_li = asyncio.Event()

                async def _stream_chen_a_on_b() -> None:
                    async with client_b.stream("GET", "/api/v1/events/stream", headers=_auth(chen_a_tok)) as resp:
                        assert resp.status_code == 200
                        assert resp.headers["content-type"].startswith("text/event-stream")
                        assert resp.headers["cache-control"] == "no-store"
                        assert resp.headers["x-accel-buffering"] == "no"
                        evts, _ = await _parse_sse_events(
                            resp.aiter_lines(),
                            stop_after_types={"task.updated"},
                            timeout=6.0,
                            on_ready=ready_main,
                        )
                        received_b.extend(evts)

                async def _stream_isolated(tok: str, ready_evt: asyncio.Event) -> None:
                    async with client_b.stream("GET", "/api/v1/events/stream", headers=_auth(tok)) as resp:
                        assert resp.status_code == 200
                        try:
                            evts, _ = await _parse_sse_events(
                                resp.aiter_lines(),
                                stop_after_types={"task.updated"},
                                timeout=1.2,
                                on_ready=ready_evt,
                            )
                            received_other.extend(evts)
                        except TimeoutError:
                            pass

                t_main = asyncio.create_task(_stream_chen_a_on_b())
                t_iso_b = asyncio.create_task(_stream_isolated(chen_b_tok, ready_iso_b))
                t_iso_li = asyncio.create_task(_stream_isolated(li_a_tok, ready_iso_li))
                await asyncio.wait_for(
                    asyncio.gather(ready_main.wait(), ready_iso_b.wait(), ready_iso_li.wait()),
                    timeout=5.0,
                )

                # 在实例 A 的平台库上投递并推进租户 A 属于陈静的任务进度
                async with app_a.state.platform_session_factory() as ps, ps.begin():
                    await defer_platform_task(
                        ps,
                        "exports.generate",
                        {"payload_version": 1, "tenant_id": str(tenant_a.tenant_id), "export_id": str(uuid4())},
                        tenant_id=tenant_a.tenant_id,
                        business_op_id=task_op_id,
                        meta=TaskCenterMeta(
                            kind="exports.generate",
                            title="跨实例 SSE 测试导出",
                            initiator_account_id=sample.accounts["陈静"].account_id,
                            initiator_employee_id=sample.accounts["陈静"].employee_ids_by_tenant["A"],
                            subject_type="export_job",
                            subject_id="exp-sse",
                            progress_total=100,
                        ),
                    )
                    await report_progress(
                        ps,
                        tenant_id=tenant_a.tenant_id,
                        business_op_id=task_op_id,
                        done=50,
                        total=100,
                        stage_label="处理中",
                        force=True,
                    )

                await asyncio.gather(t_main, t_iso_b, t_iso_li)
                assert received_b[0][0] == "ready"
                task_evts = [e for e in received_b if e[0] == "task.updated"]
                assert len(task_evts) >= 1
                assert task_evts[-1][1]["data"]["task_id"] == str(task_op_id)
                # 租户 B 与同租户无权限员工李华绝未收到 task.updated
                assert all(e[0] != "task.updated" for e in received_other)

                # B3: 切换租户（session_version 递增）-> 旧流立刻收到 session_closed(reason="stale") 并关闭
                stale_events: list[tuple[str, dict[str, Any]]] = []
                ready_stale = asyncio.Event()

                async def _stream_until_stale() -> None:
                    async with client_b.stream("GET", "/api/v1/events/stream", headers=_auth(chen_a_tok)) as resp:
                        assert resp.status_code == 200
                        evts, _ = await _parse_sse_events(
                            resp.aiter_lines(),
                            stop_after_types={"session_closed"},
                            timeout=5.0,
                            on_ready=ready_stale,
                        )
                        stale_events.extend(evts)

                t_stale = asyncio.create_task(_stream_until_stale())
                await asyncio.wait_for(ready_stale.wait(), timeout=5.0)
                # 在实例 A 上把陈静切到租户 B（触发 session_changed -> 实例 B 立即断开）
                r_switch = await client_a.post(
                    "/api/v1/session/tenant",
                    headers=_auth(chen_a_tok),
                    json={"tenant_id": str(tenant_b.tenant_id)},
                )
                assert r_switch.status_code == 200
                chen_switched_tok = str(r_switch.json()["access_token"])
                await t_stale
                closed_evt = [e for e in stale_events if e[0] == "session_closed"]
                assert len(closed_evt) == 1
                assert closed_evt[0][1]["data"]["reason"] == "stale"

                # B3 (断监听兜底): 终止实例 B 的 LISTEN 连接，然后实例 A 撤销会话 -> 实例 B 经周期校准仍关闭连接
                revoked_events: list[tuple[str, dict[str, Any]]] = []
                ready_rev = asyncio.Event()

                async def _stream_until_revoked() -> None:
                    async with client_b.stream(
                        "GET", "/api/v1/events/stream", headers=_auth(chen_switched_tok)
                    ) as resp:
                        assert resp.status_code == 200
                        evts, _ = await _parse_sse_events(
                            resp.aiter_lines(),
                            stop_after_types={"session_closed"},
                            timeout=10.0,
                            on_ready=ready_rev,
                        )
                        revoked_events.extend(evts)

                t_rev = asyncio.create_task(_stream_until_revoked())
                await asyncio.wait_for(ready_rev.wait(), timeout=5.0)

                # 杀掉实例 B 的平台监听连接
                app_b_listener_name = app_b.state.platform_listener.application_name
                async with app_a.state.platform_session_factory() as ps, ps.begin():
                    await ps.execute(
                        text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = :name"),
                        {"name": app_b_listener_name},
                    )
                # 撤销会话（登出）并立即触发一次校准（验证断监听后批量校准准确关闭连接）
                async with app_a.state.platform_session_factory() as ps, ps.begin():
                    await ps.execute(
                        update(ServerSession)
                        .where(ServerSession.account_id == sample.accounts["陈静"].account_id)
                        .values(status=SessionStatus.REVOKED, revoked_reason="test_killed_listener")
                    )
                await app_b.state.sse_hub.calibrate_all_connections()
                await t_rev
                rev_closed = [e for e in revoked_events if e[0] == "session_closed"]
                assert len(rev_closed) == 1
                assert rev_closed[0][1]["data"]["reason"] == "revoked"

                # B2: 访问令牌 2 秒到期 -> 推送 reauth_required(reason="token_expired") 并关闭，DB 会话仍 active
                r_plat_login = await client_a.post(
                    "/api/v1/session/login",
                    json={"login": plat_admin_username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                r_plat_enter = await client_a.post(
                    "/api/v1/session/platform",
                    headers=_auth(str(r_plat_login.json()["access_token"])),
                )
                assert r_plat_enter.status_code == 200
                # 查出该平台会话并签发一个 2 秒后过期的真实 JWT 访问令牌
                async with app_a.state.platform_session_factory() as ps:
                    plat_sess = (
                        await ps.execute(
                            select(ServerSession)
                            .where(
                                ServerSession.account_id == plat_admin_id,
                                ServerSession.status == SessionStatus.ACTIVE,
                            )
                            .order_by(ServerSession.created_at.desc())
                            .limit(1)
                        )
                    ).scalar_one()
                    short_jwt = create_access_token(
                        account_id=plat_sess.account_id,
                        session_id=plat_sess.id,
                        session_version=plat_sess.session_version,
                        signing_key=shared_signing_key,
                        ttl_seconds=2,
                        issued_at=datetime.now(UTC),
                    ).token
                    plat_sess_id = plat_sess.id

                async with client_a.stream("GET", "/api/v1/events/stream", headers=_auth(short_jwt)) as resp:
                    assert resp.status_code == 200
                    exp_evts, _ = await _parse_sse_events(
                        resp.aiter_lines(),
                        stop_after_types={"reauth_required"},
                        timeout=6.0,
                    )
                assert exp_evts[0][0] == "ready"
                reauth_evts = [e for e in exp_evts if e[0] == "reauth_required"]
                assert len(reauth_evts) == 1
                assert reauth_evts[0][1]["data"]["reason"] == "token_expired"

                # 会话未被撤销
                async with app_a.state.platform_session_factory() as ps:
                    still_active = await ps.get(ServerSession, plat_sess_id)
                    assert still_active is not None
                    assert still_active.status is SessionStatus.ACTIVE

                # B5: 超出 sse.max_connections_per_account -> 429 RATE_LIMITED
                plat_tok = str(r_plat_enter.json()["access_token"])
                r_plat_cfg = await client_a.get("/api/v1/platform/settings", headers=_auth(plat_tok))
                assert r_plat_cfg.status_code == 200
                p_ver = int(r_plat_cfg.json()["config_version"])
                r_set_max = await client_a.put(
                    "/api/v1/platform/settings",
                    headers=_auth(plat_tok),
                    json={
                        "expected_version": p_ver,
                        "changes": [
                            {"key": SSE_MAX_CONNECTIONS_PER_ACCOUNT_KEY, "action": "set", "value": 2},
                        ],
                    },
                )
                assert r_set_max.status_code == 200
                # 占满 2 条连接，第 3 条返回 429 RATE_LIMITED
                async with (
                    client_a.stream("GET", "/api/v1/events/stream", headers=_auth(plat_tok)) as s1,
                    client_a.stream("GET", "/api/v1/events/stream", headers=_auth(plat_tok)) as s2,
                ):
                    assert s1.status_code == 200
                    assert s2.status_code == 200
                    r_third = await client_a.get("/api/v1/events/stream", headers=_auth(plat_tok))
                    assert r_third.status_code == 429
                    assert r_third.json()["code"] == ErrorCode.RATE_LIMITED.value

        try:
            asyncio.run(_exercise())
        finally:
            asyncio.run(cleanup_golden_sample(sample))
