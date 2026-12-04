import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.core.deps import PlatformSessionDep
from app.core.errors import AppError, ErrorCode, ErrorResponse, register_error_handlers
from app.core.request_id import REQUEST_ID_HEADER, RequestIdMiddleware
from app.core.settings import Settings
from app.main import create_app
from tests.conftest import require_test_pg_admin_url, temporary_platform_database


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


def test_unhandled_exception_returns_500_without_traceback_and_logs_request_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    probe = FastAPI()
    probe.add_middleware(RequestIdMiddleware)
    register_error_handlers(probe)

    @probe.get("/boom")
    async def boom() -> dict[str, str]:
        raise RuntimeError("INTERNAL_SECRET_DIAGNOSTIC_DO_NOT_LEAK")

    with (
        caplog.at_level(logging.ERROR),
        TestClient(probe, raise_server_exceptions=False) as probe_client,
    ):
        resp = probe_client.get("/boom", headers={REQUEST_ID_HEADER: "req-500-trace"})

    assert resp.status_code == 500
    assert resp.headers.get(REQUEST_ID_HEADER) == "req-500-trace"
    assert "INTERNAL_SECRET_DIAGNOSTIC_DO_NOT_LEAK" not in resp.text
    assert "Traceback" not in resp.text
    parsed = ErrorResponse.model_validate(resp.json())
    assert parsed.code is ErrorCode.INTERNAL_ERROR
    assert parsed.message
    assert parsed.detail is None

    matching_logs = [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR and getattr(record, "request_id", None) == "req-500-trace"
    ]
    assert matching_logs, "未处理异常的错误日志必须携带请求编号"


def test_app_error_returns_unified_error_response() -> None:
    probe = FastAPI()
    probe.add_middleware(RequestIdMiddleware)
    register_error_handlers(probe)

    @probe.post("/rate-limited")
    async def rate_limited() -> dict[str, str]:
        raise AppError(
            status_code=429,
            code=ErrorCode.RATE_LIMITED,
            message="登录尝试次数过多，请稍后重试",
            detail={"retry_after_seconds": 900},
        )

    with TestClient(probe) as probe_client:
        resp = probe_client.post("/rate-limited")

    assert resp.status_code == 429
    assert resp.headers.get(REQUEST_ID_HEADER)
    parsed = ErrorResponse.model_validate(resp.json())
    assert parsed.code is ErrorCode.RATE_LIMITED
    assert parsed.detail == {"retry_after_seconds": 900}


def test_per_request_async_platform_session_di_uses_real_postgres(test_settings: Settings) -> None:
    probe = create_app(settings=test_settings)
    seen_session_ids: list[int] = []

    @probe.get("/_probe/db")
    async def probe_db(session: PlatformSessionDep) -> dict[str, str]:
        seen_session_ids.append(id(session))
        db_name = (await session.execute(text("SELECT current_database()"))).scalar_one()
        return {"database": str(db_name)}

    expected_db = make_url(test_settings.platform_database_url).database
    with TestClient(probe) as probe_client:
        r1 = probe_client.get("/_probe/db")
        r2 = probe_client.get("/_probe/db")

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json() == {"database": expected_db}
    assert r2.json() == {"database": expected_db}
    assert len(seen_session_ids) == 2
    assert seen_session_ids[0] != seen_session_ids[1]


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
                with temp_engine.connect() as temp_conn:
                    assert temp_conn.execute(text("SELECT current_database()")).scalar_one() == db_name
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


def test_require_test_pg_admin_url_fails_fast_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_POSTGRES_ADMIN_URL", raising=False)
    with pytest.raises(RuntimeError, match="TEST_POSTGRES_ADMIN_URL"):
        require_test_pg_admin_url()
