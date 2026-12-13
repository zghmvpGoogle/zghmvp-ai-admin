import asyncio
import io
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from types import TracebackType
from unittest.mock import Mock, patch

import httpx2 as httpx
import pytest
import uvicorn
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import NullPool

import tests.conftest as conftest_mod
from app.auth.policy_runtime import PolicyRuntime
from app.core.deps import PlatformSessionDep
from app.core.errors import ERROR_CODE_STATUS, AppError, ErrorCode, ErrorResponse, register_error_handlers
from app.core.logging import JsonLogFormatter, RequestIdLogFilter
from app.core.request_id import REQUEST_ID_HEADER, RequestIdMiddleware
from app.core.settings import Settings
from app.db.platform.session import create_platform_engine
from app.main import create_app
from app.notifications.sse import SseHub
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines
from tests.conftest import ALEMBIC_INI, BACKEND_DIR, require_test_pg_admin_url, temporary_platform_database


class _Utf8ProbePayload(BaseModel):
    name: str


def test_request_id_generated_and_propagated(client: TestClient) -> None:
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    generated_id = resp.headers.get(REQUEST_ID_HEADER)
    assert generated_id is not None
    assert len(generated_id) >= 16

    upstream_id = "req-upstream-2026-001"
    resp_propagated = client.get("/api/v1/health", headers={REQUEST_ID_HEADER: upstream_id})
    assert resp_propagated.status_code == 200
    assert resp_propagated.headers.get(REQUEST_ID_HEADER) == upstream_id

    # 非法上游请求编号（含空格/控制字符）必须被替换为新生成编号
    resp_sanitized = client.get("/api/v1/health", headers={REQUEST_ID_HEADER: "bad id with spaces"})
    sanitized_id = resp_sanitized.headers.get(REQUEST_ID_HEADER)
    assert sanitized_id is not None
    assert sanitized_id != "bad id with spaces"


def test_unknown_route_returns_unified_404_with_request_id(client: TestClient) -> None:
    resp = client.get("/api/v1/does-not-exist", headers={REQUEST_ID_HEADER: "req-404-check"})
    assert resp.status_code == 404
    assert resp.headers.get(REQUEST_ID_HEADER) == "req-404-check"
    parsed = ErrorResponse.model_validate(resp.json())
    assert parsed.code is ErrorCode.NOT_FOUND
    assert parsed.message
    assert parsed.detail is None


def test_method_not_allowed_returns_unified_405_with_allow_and_request_id(client: TestClient) -> None:
    resp = client.post("/api/v1/health", headers={REQUEST_ID_HEADER: "req-405-check"})
    assert resp.status_code == 405
    assert resp.headers.get(REQUEST_ID_HEADER) == "req-405-check"
    assert "GET" in resp.headers.get("allow", "")
    parsed = ErrorResponse.model_validate(resp.json())
    assert parsed.code is ErrorCode.METHOD_NOT_ALLOWED
    assert parsed.message
    assert parsed.detail is None


@pytest.mark.parametrize("code", list(ErrorCode))
def test_every_error_code_derives_unique_status_from_single_source_table(code: ErrorCode) -> None:
    assert set(ERROR_CODE_STATUS) == set(ErrorCode)
    detail = {"retry_after_seconds": 15} if code is ErrorCode.RATE_LIMITED else None
    err = AppError(code, "测试中文提示", detail=detail)
    assert err.status_code == ERROR_CODE_STATUS[code]


def test_rate_limited_requires_valid_retry_after_and_app_error_returns_429() -> None:
    with pytest.raises(ValueError, match="retry_after_seconds"):
        AppError(ErrorCode.RATE_LIMITED, "过于频繁")
    with pytest.raises(ValueError, match="retry_after_seconds"):
        AppError(ErrorCode.RATE_LIMITED, "过于频繁", detail={"retry_after_seconds": True})

    probe = FastAPI()
    register_error_handlers(probe)
    probe.add_middleware(RequestIdMiddleware)

    @probe.post("/rate-limited")
    async def rate_limited() -> dict[str, str]:
        raise AppError(
            ErrorCode.RATE_LIMITED,
            "登录尝试次数过多，请稍后重试",
            detail={"retry_after_seconds": 15},
        )

    with TestClient(probe) as probe_client:
        resp = probe_client.post("/rate-limited")

    assert resp.status_code == 429
    assert resp.headers.get(REQUEST_ID_HEADER)
    parsed = ErrorResponse.model_validate(resp.json())
    assert parsed.code is ErrorCode.RATE_LIMITED
    assert parsed.detail == {"retry_after_seconds": 15}


def test_unmapped_http_exceptions_and_non_utf8_body_return_500_with_error_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    probe = FastAPI()
    register_error_handlers(probe)
    probe.add_middleware(RequestIdMiddleware)

    @probe.post("/utf8-probe")
    async def utf8_probe(payload: _Utf8ProbePayload) -> _Utf8ProbePayload:
        return payload

    @probe.get("/teapot")
    async def teapot() -> dict[str, str]:
        raise HTTPException(status_code=418, detail="SECRET_TEAPOT_DETAIL")

    @probe.get("/raw-429")
    async def raw_429() -> dict[str, str]:
        raise HTTPException(status_code=429, detail="raw rate limit without retry_after")

    with caplog.at_level(logging.ERROR), TestClient(probe) as probe_client:
        r_utf8 = probe_client.post(
            "/utf8-probe",
            content=b'{"name": "\xff"}',
            headers={"content-type": "application/json", REQUEST_ID_HEADER: "req-non-utf8"},
        )
        r_418 = probe_client.get("/teapot", headers={REQUEST_ID_HEADER: "req-http-418"})
        r_429 = probe_client.get("/raw-429", headers={REQUEST_ID_HEADER: "req-http-429"})

    for resp, expected_req_id in (
        (r_utf8, "req-non-utf8"),
        (r_418, "req-http-418"),
        (r_429, "req-http-429"),
    ):
        assert resp.status_code == 500
        assert resp.headers.get(REQUEST_ID_HEADER) == expected_req_id
        parsed = ErrorResponse.model_validate(resp.json())
        assert parsed.code is ErrorCode.INTERNAL_ERROR
        assert parsed.detail is None
        assert "SECRET_TEAPOT_DETAIL" not in resp.text
        assert any(
            rec.levelno >= logging.ERROR and getattr(rec, "request_id", None) == expected_req_id
            for rec in caplog.records
        )


def test_platform_engine_hides_sql_parameters(test_settings: Settings) -> None:
    engine = create_platform_engine(test_settings.platform_database_url.get_secret_value())
    try:
        assert engine.sync_engine.hide_parameters is True
    finally:
        engine.sync_engine.dispose()


def test_real_uvicorn_structured_logs_and_no_sentinel_leak_across_app_and_asgi(
    test_settings: Settings,
) -> None:
    sentinel = "SENSITIVE_DB_PARAM_SENTINEL_99421"
    probe = create_app(settings=test_settings)

    @probe.get("/_probe/integrity-boom")
    async def integrity_boom() -> dict[str, str]:
        raise IntegrityError(
            "INSERT INTO accounts (email, secret) VALUES (%(email)s, %(secret)s)",
            {"email": "a@example.invalid", "secret": sentinel},
            Exception(f"duplicate key value violates unique constraint: ({sentinel})"),
        )

    app_buf = io.StringIO()
    app_handler = logging.StreamHandler(app_buf)
    app_handler.setFormatter(JsonLogFormatter())
    app_handler.addFilter(RequestIdLogFilter())

    asgi_buf = io.StringIO()
    asgi_handler = logging.StreamHandler(asgi_buf)
    asgi_handler.setFormatter(JsonLogFormatter())
    asgi_handler.addFilter(RequestIdLogFilter())

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]

    config = uvicorn.Config(probe, host="127.0.0.1", port=port)
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started, "Uvicorn 测试服务未在预期时间内启动"

        # 在 lifespan 的 configure_logging() 接管 Uvicorn logger 后挂接采集器，同时采集应用与 ASGI 日志出口
        root_logger = logging.getLogger()
        uv_error_logger = logging.getLogger("uvicorn.error")
        root_logger.addHandler(app_handler)
        uv_error_logger.addHandler(asgi_handler)
        try:
            base_url = f"http://127.0.0.1:{port}"
            r_client_id = httpx.get(f"{base_url}/api/v1/health", headers={REQUEST_ID_HEADER: "uvicorn-req-custom"})
            r_auto_id = httpx.get(f"{base_url}/api/v1/health")
            r_boom = httpx.get(f"{base_url}/_probe/integrity-boom", headers={REQUEST_ID_HEADER: "uvicorn-req-boom"})
        finally:
            root_logger.removeHandler(app_handler)
            uv_error_logger.removeHandler(asgi_handler)
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)
        sock.close()

    assert r_client_id.status_code == 200
    assert r_client_id.headers.get(REQUEST_ID_HEADER) == "uvicorn-req-custom"

    assert r_auto_id.status_code == 200
    auto_req_id = r_auto_id.headers.get(REQUEST_ID_HEADER)
    assert auto_req_id is not None
    assert len(auto_req_id) >= 16

    assert r_boom.status_code == 500
    assert r_boom.headers.get(REQUEST_ID_HEADER) == "uvicorn-req-boom"
    assert sentinel not in r_boom.text
    assert "Traceback" not in r_boom.text
    parsed_boom = ErrorResponse.model_validate(r_boom.json())
    assert parsed_boom.code is ErrorCode.INTERNAL_ERROR

    app_log_text = app_buf.getvalue()
    asgi_log_text = asgi_buf.getvalue()
    assert sentinel not in app_log_text
    assert sentinel not in asgi_log_text

    records = [json.loads(line) for line in app_log_text.splitlines() if line.strip()]
    assert any(rec.get("request_id") == "uvicorn-req-custom" and rec.get("path") == "/api/v1/health" for rec in records)
    assert any(rec.get("request_id") == auto_req_id and rec.get("path") == "/api/v1/health" for rec in records)
    assert any(
        rec.get("request_id") == "uvicorn-req-boom"
        and rec.get("level") == "ERROR"
        and rec.get("exception_type") == "IntegrityError"
        for rec in records
    )


def test_per_request_async_platform_session_di_uses_real_postgres(test_settings: Settings) -> None:
    probe = create_app(settings=test_settings)
    seen_sessions: list[AsyncSession] = []

    @probe.get("/_probe/db")
    async def probe_db(session: PlatformSessionDep) -> dict[str, str]:
        assert "req_tag" not in session.info
        session.info["req_tag"] = len(seen_sessions)
        seen_sessions.append(session)
        db_name = (await session.execute(text("SELECT current_database()"))).scalar_one()
        return {"database": str(db_name)}

    expected_db = make_url(test_settings.platform_database_url.get_secret_value()).database
    with TestClient(probe) as probe_client:
        r1 = probe_client.get("/_probe/db")
        r2 = probe_client.get("/_probe/db")

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json() == {"database": expected_db}
    assert r2.json() == {"database": expected_db}
    assert len(seen_sessions) == 2
    assert seen_sessions[0] is not seen_sessions[1]
    assert seen_sessions[0].info["req_tag"] == 0
    assert seen_sessions[1].info["req_tag"] == 1


def test_temporary_platform_database_creates_migrates_and_drops_cleanly(platform_admin_url: str) -> None:
    admin_engine = create_engine(platform_admin_url, poolclass=NullPool)
    created_name = ""
    try:
        with temporary_platform_database(platform_admin_url) as (db_name, db_url):
            created_name = db_name
            with admin_engine.connect() as conn:
                exists_during = conn.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": db_name},
                ).scalar_one_or_none()
            assert exists_during == 1

            temp_engine = create_engine(db_url, poolclass=NullPool)
            try:
                expected_heads = ScriptDirectory.from_config(
                    Config(str(ALEMBIC_INI), ini_section="platform")
                ).get_heads()
                assert len(expected_heads) == 1
                with temp_engine.connect() as temp_conn:
                    assert temp_conn.execute(text("SELECT current_database()")).scalar_one() == db_name
                    migrated_version = temp_conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                    assert migrated_version == expected_heads[0]
            finally:
                temp_engine.dispose()

        with admin_engine.connect() as conn:
            exists_after = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": created_name},
            ).scalar_one_or_none()
        assert exists_after is None
    finally:
        admin_engine.dispose()


def test_temporary_platform_database_rejects_non_pg18_before_create_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed_sql: list[str] = []

    class _FakeScalar:
        def scalar_one(self) -> str:
            return "170004"

    class _FakeConn:
        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(
            self,
            _exc_type: type[BaseException] | None,
            _exc: BaseException | None,
            _tb: TracebackType | None,
        ) -> None:
            return None

        def execute(self, statement: object) -> _FakeScalar:
            executed_sql.append(str(statement))
            return _FakeScalar()

    class _FakeEngine:
        def connect(self) -> _FakeConn:
            return _FakeConn()

        def dispose(self) -> None:
            return None

    def _fake_create_engine(_url: URL, **_kwargs: object) -> _FakeEngine:
        return _FakeEngine()

    monkeypatch.setattr(conftest_mod, "create_engine", _fake_create_engine)

    with (
        pytest.raises(RuntimeError, match="PostgreSQL 18"),
        temporary_platform_database("postgresql+psycopg://postgres:postgres@localhost:5432/postgres"),
    ):
        pass

    assert executed_sql == ["SHOW server_version_num"]


def test_missing_test_pg_admin_url_fails_fast_even_for_unit_subset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_POSTGRES_ADMIN_URL", raising=False)
    with pytest.raises(RuntimeError, match="TEST_POSTGRES_ADMIN_URL"):
        require_test_pg_admin_url()

    env = {k: v for k, v in os.environ.items() if k != "TEST_POSTGRES_ADMIN_URL"}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/unit/test_config_registry.py"],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    combined = f"{result.stdout}\n{result.stderr}"
    assert "TEST_POSTGRES_ADMIN_URL" in combined
    assert "skipped" not in combined.lower()


def test_startup_failure_releases_listener_and_engines(test_settings: Settings) -> None:
    """监听已启动、SSE 尚未就绪时的失败也必须退出所有后台资源。"""
    engine = create_platform_engine(test_settings.platform_database_url.get_secret_value())
    unsubscribe = Mock()
    with (
        patch("app.main.create_platform_engine", return_value=engine),
        patch("app.main.bind_error_monitoring_to_config_store", return_value=unsubscribe),
        patch("app.main.SseHub.start", side_effect=RuntimeError("启动被中断")),
        patch("app.main.SseHub.aclose") as close_hub,
        patch("app.main.PolicyRuntime.aclose", autospec=True, side_effect=PolicyRuntime.aclose) as close_runtime,
        patch("app.main.dispose_all_tenant_engines", wraps=dispose_all_tenant_engines) as close_tenants,
        patch.object(type(engine), "dispose", autospec=True, side_effect=type(engine).dispose) as close_engine,
    ):
        with pytest.raises(RuntimeError, match="启动被中断"), TestClient(create_app(settings=test_settings)):
            pytest.fail("启动失败时不得进入服务期")
        close_hub.assert_awaited_once()
        close_runtime.assert_awaited_once()
        unsubscribe.assert_called_once_with()
        close_tenants.assert_awaited_once()
        close_engine.assert_any_await(engine)


@pytest.mark.parametrize("fault", ["policy", "cancel", "close"])
def test_lifespan_unwinds_partial_start_and_shutdown(test_settings: Settings, fault: str) -> None:
    """真实启动监听任务，验证部分初始化、取消、关闭异常三种退出路径。"""

    async def exercise() -> None:
        calls: list[str] = []
        tasks: set[asyncio.Task[object]] = set()
        engine = create_platform_engine(test_settings.platform_database_url.get_secret_value())
        policy_start, policy_close = PolicyRuntime.start, PolicyRuntime.aclose
        hub_start, hub_close = SseHub.start, SseHub.aclose
        engine_close = type(engine).dispose
        started = asyncio.Event()

        async def start_policy(runtime: PolicyRuntime) -> None:
            before = asyncio.all_tasks()
            await policy_start(runtime)
            tasks.update(asyncio.all_tasks() - before)
            if fault == "policy":
                raise RuntimeError("策略启动中断")

        async def start_hub(hub: SseHub) -> None:
            before = asyncio.all_tasks()
            await hub_start(hub)
            tasks.update(asyncio.all_tasks() - before)
            if fault == "cancel":
                started.set()
                await asyncio.Event().wait()

        async def close_hub(hub: SseHub) -> None:
            await hub_close(hub)
            calls.append("sse")
            if fault == "close":
                raise RuntimeError("连接中心关闭异常")

        async def close_policy(runtime: PolicyRuntime) -> None:
            await policy_close(runtime)
            calls.append("policy")

        async def close_tenants(*, engine_pool: TenantEnginePool) -> None:
            await dispose_all_tenant_engines(engine_pool=engine_pool)
            calls.append("tenants")

        async def dispose(current: AsyncEngine) -> None:
            await engine_close(current)
            if current is engine:
                calls.append("platform")

        async def serve() -> None:
            app = create_app(settings=test_settings)
            async with app.router.lifespan_context(app):
                assert fault == "close"

        with (
            patch("app.main.create_platform_engine", return_value=engine),
            patch("app.main.bind_error_monitoring_to_config_store", return_value=lambda: calls.append("unsubscribe")),
            patch.object(PolicyRuntime, "start", start_policy),
            patch.object(PolicyRuntime, "aclose", close_policy),
            patch.object(SseHub, "start", start_hub),
            patch.object(SseHub, "aclose", close_hub),
            patch("app.main.dispose_all_tenant_engines", close_tenants),
            patch.object(type(engine), "dispose", dispose),
        ):
            if fault == "cancel":
                async with asyncio.timeout(5):
                    task = asyncio.create_task(serve())
                    await started.wait()
                    task.cancel("取消启动")
                    with pytest.raises(asyncio.CancelledError, match="取消启动"):
                        await task
            else:
                with pytest.raises(RuntimeError, match="策略启动中断" if fault == "policy" else "连接中心关闭异常"):
                    await serve()
        assert calls == ["sse", "policy", "unsubscribe", "tenants", "platform"]
        assert any(t.get_name().startswith("platform-notify-listener-") for t in tasks)
        if fault != "policy":
            assert any(t.get_name() == "sse-hub-heartbeat-calibration" for t in tasks)
        assert all(t.done() for t in tasks)

    asyncio.run(exercise())
