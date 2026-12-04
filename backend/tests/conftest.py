"""后端测试公共夹具：在真实 PostgreSQL 18 上自建临时平台库、迁移到 head、结束时删除。"""

import os
import secrets
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.pool import NullPool

from app.core.settings import AppEnv, Settings
from app.main import create_app

BACKEND_DIR = Path(__file__).resolve().parent.parent
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"
TEST_PG_ADMIN_URL_ENV = "TEST_POSTGRES_ADMIN_URL"
REQUIRED_PG_MAJOR_VERSION = 18
_FORBIDDEN_QUERY_PARAMS = frozenset({"dbname", "database", "service"})


def require_test_pg_admin_url() -> str:
    """读取测试用 PostgreSQL 管理库连接串；缺失或非法时直接报错，绝不静默跳过。"""
    raw = os.environ.get(TEST_PG_ADMIN_URL_ENV, "").strip()
    if not raw:
        raise RuntimeError(
            f"缺少测试用 PostgreSQL 管理库连接地址：请设置环境变量 {TEST_PG_ADMIN_URL_ENV}"
            "（例如 postgresql+psycopg://postgres:postgres@localhost:5432/postgres）"
        )
    _validate_admin_url(raw)
    return raw


def _validate_admin_url(raw_url: str) -> URL:
    try:
        parsed = make_url(raw_url)
    except (ArgumentError, ValueError) as exc:
        raise ValueError(f"{TEST_PG_ADMIN_URL_ENV} 格式无效") from exc
    if parsed.drivername != "postgresql+psycopg":
        raise ValueError(f"{TEST_PG_ADMIN_URL_ENV} 必须使用 postgresql+psycopg 驱动，禁止 SQLite 等替代库")
    bad_keys = sorted(key for key in parsed.query if key.lower() in _FORBIDDEN_QUERY_PARAMS)
    if bad_keys:
        raise ValueError(f"{TEST_PG_ADMIN_URL_ENV} 不得包含可覆盖目标数据库的查询参数：{', '.join(bad_keys)}")
    return parsed


def pytest_sessionstart(session: pytest.Session) -> None:
    """按工单要求在每次测试会话启动时强制校验真实 PostgreSQL 18 管理库连接地址。"""
    _ = session
    require_test_pg_admin_url()


@contextmanager
def _temporary_database(
    raw_admin_url: str,
    *,
    section: Literal["platform", "tenant"],
) -> Generator[tuple[str, str]]:
    """在真实 PostgreSQL 18 上创建临时库、执行指定迁移树到 head，退出时强制删除。"""
    admin_url = _validate_admin_url(raw_admin_url)
    temp_db = f"test_{section}_{uuid4().hex[:12]}"
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    created = False
    try:
        with admin_engine.connect() as admin_conn:
            raw_version = admin_conn.execute(text("SHOW server_version_num")).scalar_one()
            major_version = int(raw_version) // 10000
            if major_version != REQUIRED_PG_MAJOR_VERSION:
                raise RuntimeError(
                    f"测试数据库必须为 PostgreSQL {REQUIRED_PG_MAJOR_VERSION}，"
                    f"当前服务端主版本为 {major_version}（server_version_num={raw_version}），已中止建库"
                )
            admin_conn.execute(text(f'CREATE DATABASE "{temp_db}"'))
            created = True

        target_url = admin_url.set(database=temp_db)
        target_engine = create_engine(target_url, poolclass=NullPool)
        try:
            with target_engine.connect() as target_conn:
                actual_db = target_conn.execute(text("SELECT current_database()")).scalar_one()
                target_conn.commit()
                if actual_db != temp_db:
                    raise RuntimeError(f"当前连接数据库为 {actual_db!r}，与临时库 {temp_db!r} 不一致，已中止")
                cfg = Config(str(ALEMBIC_INI), ini_section=section)
                cfg.attributes["connection"] = target_conn
                command.upgrade(cfg, "head")
        finally:
            target_engine.dispose()

        yield temp_db, target_url.render_as_string(hide_password=False)
    finally:
        if created:
            with admin_engine.connect() as admin_conn:
                admin_conn.execute(text(f'DROP DATABASE IF EXISTS "{temp_db}" WITH (FORCE)'))
        admin_engine.dispose()


@contextmanager
def temporary_platform_database(raw_admin_url: str) -> Generator[tuple[str, str]]:
    """在真实 PostgreSQL 18 上创建临时平台库、执行 platform 迁移到 head，退出时强制删除。"""
    with _temporary_database(raw_admin_url, section="platform") as result:
        yield result


@contextmanager
def temporary_tenant_database(raw_admin_url: str) -> Generator[tuple[str, str]]:
    """在真实 PostgreSQL 18 上创建临时租户库、执行 tenant 迁移到 head，退出时强制删除。"""
    with _temporary_database(raw_admin_url, section="tenant") as result:
        yield result


@pytest.fixture(scope="session")
def platform_admin_url() -> str:
    return require_test_pg_admin_url()


@pytest.fixture(scope="session")
def platform_db_url(platform_admin_url: str) -> Iterator[str]:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        yield db_url


@pytest.fixture(scope="session")
def test_settings(platform_db_url: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        app_env=AppEnv.TEST,
    )


@pytest.fixture
def client(test_settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings=test_settings)) as test_client:
        yield test_client
