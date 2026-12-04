"""开发环境一键初始化与重置命令（scripts.dev_env）的真实 PostgreSQL 18 集成与回归测试。"""

import ast
import asyncio
import io
import json
import logging
import os
import re
import secrets
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

import scripts.dev_env as dev_env
from app.core.security import hash_password, validate_password_policy, verify_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, PlatformAuditLog
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import create_app

_INITIAL_PWD_RE = re.compile(r"初始密码（仅显示一次，首次登录必须修改）：(\S+)")
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent


def _to_psycopg_dsn(raw_sa_url: str) -> str:
    return make_url(raw_sa_url).set(drivername="postgresql").render_as_string(hide_password=False)


def _db_url_for(raw_admin_url: str, db_name: str) -> str:
    return make_url(raw_admin_url).set(database=db_name).render_as_string(hide_password=False)


@contextmanager
def _managed_temp_db_name(raw_admin_url: str) -> Generator[tuple[str, str]]:
    """分配唯一测试临时库名（不预先建库），退出时彻底清理并断言在 pg_database 中残留为 0。"""
    db_name = f"test_dev_env_{uuid4().hex[:12]}"
    db_url = _db_url_for(raw_admin_url, db_name)
    admin_dsn = _to_psycopg_dsn(raw_admin_url)
    try:
        yield db_name, db_url
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name)))
                cur.execute("SELECT datname FROM pg_catalog.pg_database WHERE datname = %s", (db_name,))
                remaining = cur.fetchall()
            assert remaining == [], f"测试临时库 {db_name} 清理后仍有残留"


def _read_database_comment(raw_admin_url: str, db_name: str) -> tuple[bool, str | None]:
    with psycopg.connect(_to_psycopg_dsn(raw_admin_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d WHERE d.datname = %s",
            (db_name,),
        )
        row = cur.fetchone()
    if row is None:
        return False, None
    return True, row[0] if isinstance(row[0], str) else None


def _base_dev_env(admin_url: str, db_url: str, **extra: str) -> dict[str, str]:
    env = {
        "APP_ENV": "development",
        "DEV_POSTGRES_ADMIN_URL": admin_url,
        "PLATFORM_DATABASE_URL": db_url,
    }
    env.update(extra)
    return env


def test_setup_first_run_creates_owned_db_migrates_seeds_and_allows_real_login(
    platform_admin_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    worktree_dir = tmp_path / "wt-alpha"
    worktree_dir.mkdir()

    with _managed_temp_db_name(platform_admin_url) as (db_name, db_url):
        env = _base_dev_env(platform_admin_url, db_url)
        stdout, stderr = io.StringIO(), io.StringIO()

        with caplog.at_level(logging.DEBUG):
            code = dev_env.main(
                ["setup"],
                env=env,
                env_files=None,
                worktree_path=worktree_dir,
                stdout=stdout,
                stderr=stderr,
            )

        out_text = stdout.getvalue()
        err_text = stderr.getvalue()
        assert code == 0, err_text
        assert err_text == ""

        # 1. 验证数据库已创建且写入当前 worktree 的结构化归属标记
        exists, comment = _read_database_comment(platform_admin_url, db_name)
        assert exists is True
        marker = dev_env.parse_worktree_marker(comment)
        expected_marker = dev_env.build_worktree_marker(worktree_dir)
        assert marker == expected_marker

        # 2. 验证终端打印一次性初始密码且日志/stderr/审计中无明文泄露
        match = _INITIAL_PWD_RE.search(out_text)
        assert match is not None
        initial_pwd = match.group(1)
        assert out_text.count(initial_pwd) == 1
        assert "用户名：admin" in out_text
        assert initial_pwd not in err_text
        assert initial_pwd not in caplog.text
        validate_password_policy(initial_pwd, username="admin")

        # 3. 核验数据库表、平台管理员身份与平台审计
        async def _verify_db() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    account = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    assert account.display_name == dev_env.DEFAULT_SEED_ADMIN_DISPLAY_NAME
                    assert account.email == dev_env.DEFAULT_SEED_ADMIN_EMAIL
                    assert account.password_hash.startswith("$argon2id$")
                    assert verify_password(initial_pwd, account.password_hash) is True
                    assert account.password_change_required is True
                    assert account.status is PlatformAccountStatus.ACTIVE

                    admin = await session.get(PlatformAdmin, account.id)
                    assert admin is not None
                    assert admin.status is PlatformAdminStatus.ENABLED

                    audits = (await session.execute(select(PlatformAuditLog))).scalars().all()
                    assert len(audits) == 1
                    audit = audits[0]
                    assert audit.actor_type is AuditActorType.CLI
                    assert audit.action == AuditAction.PLATFORM_ADMIN_CREATED.value
                    assert audit.outcome is AuditOutcome.ALLOWED
                    serialized = json.dumps(
                        {
                            "actor_description": audit.actor_description,
                            "detail": audit.detail,
                            "reason": audit.reason,
                        },
                        ensure_ascii=False,
                    )
                    assert initial_pwd not in serialized
            finally:
                await engine.dispose()

        asyncio.run(_verify_db())

        # 4. 用打印的一次性密码走真实后端登录接口验证可登录并要求首次改密
        app_settings = Settings(
            platform_database_url=SecretStr(db_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            app_env=AppEnv.DEVELOPMENT,
        )
        with TestClient(create_app(settings=app_settings)) as client:
            resp = client.post(
                "/api/v1/session/login",
                json={"login": "admin", "password": initial_pwd},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["next_step"] == "password_change"
            assert body["access_token"]

            me_resp = client.get(
                "/api/v1/session/me",
                headers={"Authorization": f"Bearer {body['access_token']}"},
            )
            assert me_resp.status_code == 200
            me_body = me_resp.json()
            assert me_body["account"]["username"] == "admin"
            assert me_body["password_change_required"] is True
            assert me_body["can_enter_platform"] is True


def test_setup_repeat_preserves_changed_password_and_is_idempotent(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    worktree_dir = tmp_path / "wt-repeat"
    worktree_dir.mkdir()

    with _managed_temp_db_name(platform_admin_url) as (_db_name, db_url):
        env = _base_dev_env(platform_admin_url, db_url)

        # 首次初始化
        out_1, err_1 = io.StringIO(), io.StringIO()
        code_1 = dev_env.main(
            ["setup"],
            env=env,
            env_files=None,
            worktree_path=worktree_dir,
            stdout=out_1,
            stderr=err_1,
        )
        assert code_1 == 0
        m1 = _INITIAL_PWD_RE.search(out_1.getvalue())
        assert m1 is not None
        initial_pwd = m1.group(1)

        # 模拟开发者已修改密码并清除首次改密标记
        changed_pwd = f"Changed#{secrets.token_urlsafe(12)}9!"
        changed_hash = hash_password(changed_pwd)

        async def _change_password() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    account = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    account.password_hash = changed_hash
                    account.password_change_required = False
                    await session.commit()
            finally:
                await engine.dispose()

        asyncio.run(_change_password())

        # 再次执行 setup（同时测试大小写不同的用户名仍识别为同一账号）
        repeat_env = _base_dev_env(platform_admin_url, db_url, DEV_SEED_ADMIN_USERNAME="ADMIN")
        out_2, err_2 = io.StringIO(), io.StringIO()
        code_2 = dev_env.main(
            ["setup"],
            env=repeat_env,
            env_files=None,
            worktree_path=worktree_dir,
            stdout=out_2,
            stderr=err_2,
        )
        assert code_2 == 0, err_2.getvalue()
        assert err_2.getvalue() == ""
        assert "已存在" in out_2.getvalue()
        assert "保留原账号与当前密码" in out_2.getvalue()
        assert _INITIAL_PWD_RE.search(out_2.getvalue()) is None

        # 验证数据库密码哈希未被覆盖，且仅存在 1 个管理员与 1 条创建审计
        async def _verify_preserved() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    account_count = (await session.execute(select(func.count(PlatformAccount.id)))).scalar_one()
                    assert account_count == 1
                    account = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    assert account.password_hash == changed_hash
                    assert account.password_change_required is False
                    assert verify_password(changed_pwd, account.password_hash) is True
                    assert verify_password(initial_pwd, account.password_hash) is False

                    audit_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                    assert audit_count == 1
            finally:
                await engine.dispose()

        asyncio.run(_verify_preserved())


def test_reset_with_matching_worktree_marker_drops_recreates_and_reseeds(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    worktree_dir = tmp_path / "wt-reset-ok"
    worktree_dir.mkdir()

    with _managed_temp_db_name(platform_admin_url) as (db_name, db_url):
        env = _base_dev_env(platform_admin_url, db_url)

        # 1. 目标库尚不存在时执行 reset 也能正常新建初始化
        out_0, err_0 = io.StringIO(), io.StringIO()
        assert (
            dev_env.main(["reset"], env=env, env_files=None, worktree_path=worktree_dir, stdout=out_0, stderr=err_0)
            == 0
        )
        m0 = _INITIAL_PWD_RE.search(out_0.getvalue())
        assert m0 is not None
        first_pwd = m0.group(1)

        # 2. 在库中写入额外测试表并保持一条活跃连接，验证 reset 强制断开并彻底重建
        lingering_conn = psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True)
        try:
            with lingering_conn.cursor() as cur:
                cur.execute("CREATE TABLE _dev_reset_sentinel (id INT PRIMARY KEY)")
                cur.execute("INSERT INTO _dev_reset_sentinel (id) VALUES (42)")

            out_1, err_1 = io.StringIO(), io.StringIO()
            code_1 = dev_env.main(
                ["reset"],
                env=env,
                env_files=None,
                worktree_path=worktree_dir,
                stdout=out_1,
                stderr=err_1,
            )
            assert code_1 == 0, err_1.getvalue()
            assert err_1.getvalue() == ""
            assert "已核对归属标记并删除旧开发平台库" in out_1.getvalue()

            m1 = _INITIAL_PWD_RE.search(out_1.getvalue())
            assert m1 is not None
            second_pwd = m1.group(1)
            assert second_pwd != first_pwd
            assert out_1.getvalue().count(second_pwd) == 1
        finally:
            lingering_conn.close()

        # 3. 验证重建后归属标记完好、旧 sentinel 表已消失、新初始密码有效
        exists, comment = _read_database_comment(platform_admin_url, db_name)
        assert exists is True
        assert dev_env.parse_worktree_marker(comment) == dev_env.build_worktree_marker(worktree_dir)

        with psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public._dev_reset_sentinel')")
            row = cur.fetchone()
            assert row is not None
            assert row[0] is None

        async def _verify_reseeded() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    account = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    assert verify_password(second_pwd, account.password_hash) is True
                    assert verify_password(first_pwd, account.password_hash) is False
                    assert account.password_change_required is True
            finally:
                await engine.dispose()

        asyncio.run(_verify_reseeded())


def test_reset_and_setup_refuse_foreign_or_unmarked_database_without_data_loss(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    wt_owner = tmp_path / "wt-owner"
    wt_other = tmp_path / "wt-other"
    wt_owner.mkdir()
    wt_other.mkdir()

    # 场景 A：归属标记属于其他 worktree
    with _managed_temp_db_name(platform_admin_url) as (db_name, db_url):
        owner_marker = dev_env.build_worktree_marker(wt_owner)
        with psycopg.connect(_to_psycopg_dsn(platform_admin_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
            cur.execute(
                sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                    sql.Identifier(db_name),
                    sql.Literal(owner_marker.to_comment()),
                )
            )
        with psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE _precious_data (payload TEXT NOT NULL)")
            cur.execute("INSERT INTO _precious_data (payload) VALUES ('must-survive')")

        env = _base_dev_env(platform_admin_url, db_url)
        for subcommand in ("reset", "setup"):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            code = dev_env.main(
                [subcommand],
                env=env,
                env_files=None,
                worktree_path=wt_other,
                stdout=out_buf,
                stderr=err_buf,
            )
            assert code != 0
            assert out_buf.getvalue() == ""
            assert "归属于其他 worktree" in err_buf.getvalue()
            assert str(wt_owner.resolve()) in err_buf.getvalue()

        # 目标库与表内数据必须完好无损
        exists, comment = _read_database_comment(platform_admin_url, db_name)
        assert exists is True
        assert dev_env.parse_worktree_marker(comment) == owner_marker
        with psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT payload FROM _precious_data")
            assert cur.fetchall() == [("must-survive",)]

    # 场景 B：目标库无归属标记（NULL 及非结构化普通注释）
    with _managed_temp_db_name(platform_admin_url) as (db_name, db_url):
        with psycopg.connect(_to_psycopg_dsn(platform_admin_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        with psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE _unmarked_data (payload TEXT NOT NULL)")
            cur.execute("INSERT INTO _unmarked_data (payload) VALUES ('keep-me')")

        env = _base_dev_env(platform_admin_url, db_url)
        for comment_value in (None, "manual database comment", '{"schema":"other.v1"}'):
            if comment_value is not None:
                with (
                    psycopg.connect(_to_psycopg_dsn(platform_admin_url), autocommit=True) as conn,
                    conn.cursor() as cur,
                ):
                    cur.execute(
                        sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                            sql.Identifier(db_name),
                            sql.Literal(comment_value),
                        )
                    )
            for subcommand in ("reset", "setup"):
                out_buf, err_buf = io.StringIO(), io.StringIO()
                code = dev_env.main(
                    [subcommand],
                    env=env,
                    env_files=None,
                    worktree_path=wt_owner,
                    stdout=out_buf,
                    stderr=err_buf,
                )
                assert code != 0
                assert out_buf.getvalue() == ""
                assert "缺少有效的当前 worktree 归属标记" in err_buf.getvalue()

        with psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT payload FROM _unmarked_data")
            assert cur.fetchall() == [("keep-me",)]


@pytest.mark.parametrize("bad_env", ["production", "test", "staging", "", "   "])
@pytest.mark.parametrize("subcommand", ["setup", "reset"])
def test_non_development_env_refuses_immediately_before_touching_database(
    bad_env: str,
    subcommand: str,
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree_dir = tmp_path / "wt-non-dev"
    worktree_dir.mkdir()

    def _forbid_connect(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("非开发环境严禁尝试连接数据库")

    monkeypatch.setattr(dev_env.psycopg, "connect", _forbid_connect)

    env = {
        "APP_ENV": bad_env,
        "DEV_POSTGRES_ADMIN_URL": platform_admin_url,
        "PLATFORM_DATABASE_URL": _db_url_for(platform_admin_url, "dev_platform_should_not_touch"),
    }
    if not bad_env:
        env.pop("APP_ENV")

    out_buf, err_buf = io.StringIO(), io.StringIO()
    code = dev_env.main(
        [subcommand],
        env=env,
        env_files=None,
        worktree_path=worktree_dir,
        stdout=out_buf,
        stderr=err_buf,
    )
    assert code != 0
    assert out_buf.getvalue() == ""
    assert "拒绝执行" in err_buf.getvalue()
    assert "APP_ENV=development" in err_buf.getvalue()


@pytest.mark.parametrize(
    "system_db",
    ["postgres", "POSTGRES", "template0", "template1", "Template1", "pg_internal", "PG_CUSTOM"],
)
@pytest.mark.parametrize("subcommand", ["setup", "reset"])
def test_system_databases_are_strictly_rejected(
    system_db: str,
    subcommand: str,
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_connect(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("系统库保护必须在连接数据库前拦截")

    monkeypatch.setattr(dev_env.psycopg, "connect", _forbid_connect)

    env = _base_dev_env(platform_admin_url, _db_url_for(platform_admin_url, system_db))
    out_buf, err_buf = io.StringIO(), io.StringIO()
    code = dev_env.main(
        [subcommand],
        env=env,
        env_files=None,
        worktree_path=tmp_path,
        stdout=out_buf,
        stderr=err_buf,
    )
    assert code != 0
    assert out_buf.getvalue() == ""
    assert "系统保留库" in err_buf.getvalue()


@pytest.mark.parametrize(
    ("admin_url", "platform_url", "expected_snippet"),
    [
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5433/dev_platform",
            "同一 PostgreSQL 实例",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/dev_platform",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform",
            "不能直接指向目标平台库",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres?dbname=other_db",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform",
            "可覆盖目标数据库的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform?service=prod",
            "可覆盖目标数据库的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:badport/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform",
            "连接地址格式无效",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/bad;drop",
            "格式无效",
        ),
    ],
)
def test_invalid_urls_and_mismatched_instances_fail_without_leaking_credentials(
    admin_url: str,
    platform_url: str,
    expected_snippet: str,
    tmp_path: Path,
) -> None:
    env = _base_dev_env(admin_url, platform_url)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    code = dev_env.main(
        ["setup"],
        env=env,
        env_files=None,
        worktree_path=tmp_path,
        stdout=out_buf,
        stderr=err_buf,
    )
    assert code != 0
    assert out_buf.getvalue() == ""
    assert expected_snippet in err_buf.getvalue()
    assert "CANARY_PWD_1" not in err_buf.getvalue()
    assert "CANARY_PWD_2" not in err_buf.getvalue()


def test_db_connection_failure_and_cli_args_never_leak_secrets(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    canary_pwd = "CANARY_CONN_FAIL_SECRET_8877"
    # 连接到本机不可达端口以触发真实 psycopg.OperationalError
    bad_admin = f"postgresql+psycopg://postgres:{canary_pwd}@127.0.0.1:1/postgres?connect_timeout=1"
    bad_platform = f"postgresql+psycopg://postgres:{canary_pwd}@127.0.0.1:1/dev_unreachable_test"

    out_buf, err_buf = io.StringIO(), io.StringIO()
    with caplog.at_level(logging.DEBUG):
        code = dev_env.main(
            ["setup"],
            env=_base_dev_env(bad_admin, bad_platform),
            env_files=None,
            worktree_path=tmp_path,
            stdout=out_buf,
            stderr=err_buf,
        )
    assert code == 1
    assert "数据库操作失败" in err_buf.getvalue()
    assert canary_pwd not in err_buf.getvalue()
    assert canary_pwd not in out_buf.getvalue()
    assert canary_pwd not in caplog.text

    # 禁止命令行传入密码等未知参数且绝不回显哨兵值
    arg_out, arg_err = io.StringIO(), io.StringIO()
    arg_code = dev_env.main(
        ["setup", "--password", "CANARY_CLI_ARG_9900"],
        env={},
        env_files=None,
        worktree_path=tmp_path,
        stdout=arg_out,
        stderr=arg_err,
    )
    assert arg_code == 2
    assert "CANARY_CLI_ARG_9900" not in arg_err.getvalue()
    assert "CANARY_CLI_ARG_9900" not in arg_out.getvalue()


def test_env_files_whitelist_ignores_unrelated_secrets_and_subprocess_works(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    dotenv_file = tmp_path / ".env"
    dotenv_local_file = tmp_path / ".env.local"
    canary_ai_key = "CANARY_AI_KEY_MUST_NOT_BE_READ"
    canary_tanstack = "CANARY_TANSTACK_MUST_NOT_BE_READ"

    with _managed_temp_db_name(platform_admin_url) as (db_name, db_url):
        dotenv_file.write_text(
            f"APP_ENV=development\nPLATFORM_DATABASE_URL={db_url}\nTOKEN_SIGNING_KEY={'x' * 32}\n",
            encoding="utf-8",
        )
        dotenv_local_file.write_text(
            f"DEV_POSTGRES_ADMIN_URL={platform_admin_url}\n"
            f"DEV_AI_API_KEY={canary_ai_key}\n"
            f"TANSTACK_API_KEY={canary_tanstack}\n",
            encoding="utf-8",
        )

        # 验证 _collect_dev_env 只提取白名单键，不触碰 DEV_AI_API_KEY / TANSTACK_API_KEY
        collected = dev_env._collect_dev_env(env={}, env_files=(dotenv_file, dotenv_local_file))
        assert set(collected.keys()) <= dev_env._ALLOWED_ENV_KEYS
        assert canary_ai_key not in str(collected)
        assert canary_tanstack not in str(collected)

        # 验证真实子进程调用 python -m scripts.dev_env setup
        proc_env = {
            **os.environ,
            "APP_ENV": "development",
            "DEV_POSTGRES_ADMIN_URL": platform_admin_url,
            "PLATFORM_DATABASE_URL": db_url,
            "DEV_SEED_ADMIN_USERNAME": "dev_boss",
            "DEV_SEED_ADMIN_DISPLAY_NAME": "开发首管",
            "DEV_SEED_ADMIN_EMAIL": "dev.boss@example.com",
        }
        proc = subprocess.run(
            [sys.executable, "-m", "scripts.dev_env", "setup"],
            cwd=_BACKEND_DIR,
            env=proc_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        match = _INITIAL_PWD_RE.search(proc.stdout)
        assert match is not None
        pwd_val = match.group(1)
        assert proc.stdout.count(pwd_val) == 1
        assert pwd_val not in proc.stderr

        exists, comment = _read_database_comment(platform_admin_url, db_name)
        assert exists is True
        marker = dev_env.parse_worktree_marker(comment)
        assert marker == dev_env.build_worktree_marker(_REPO_ROOT)


def test_static_guard_no_hardcoded_secrets_or_fstring_ddl_in_dev_env_and_env_example() -> None:
    """静态回归：确认 dev_env.py 无硬编码密码/密钥、无手拼 f-string SQL DDL，且 .env.example 不含任何值。"""
    source_path = _BACKEND_DIR / "scripts" / "dev_env.py"
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))

    # 1. 禁止定义任何密码/密钥硬编码字符串/字节常量
    forbidden_name_tokens = ("PASSWORD", "PASSWD", "SECRET_KEY", "API_KEY", "TOKEN_SIGNING")
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and any(tok in target.id.upper() for tok in forbidden_name_tokens):
                    assert not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str | bytes)), (
                        f"禁止硬编码敏感常量：{target.id}"
                    )
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and any(tok in node.target.id.upper() for tok in forbidden_name_tokens)
        ):
            assert not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str | bytes)), (
                f"禁止硬编码敏感常量：{node.target.id}"
            )

    # 2. 禁止用 f-string 拼接 CREATE/DROP/COMMENT DATABASE SQL
    ddl_keywords = ("CREATE DATABASE", "DROP DATABASE", "COMMENT ON DATABASE")
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            literal_text = "".join(
                part.value for part in node.values if isinstance(part, ast.Constant) and isinstance(part.value, str)
            ).upper()
            for kw in ddl_keywords:
                assert kw not in literal_text, f"禁止使用 f-string 拼接 DDL：{kw}"

    # 3. 种子必须调用 T3 服务层 create_platform_admin，不得直接构造 PlatformAccount/PlatformAdmin 实例写入
    called_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called_names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                called_names.add(node.func.attr)
    assert "create_platform_admin" in called_names
    assert "PlatformAccount" not in called_names
    assert "PlatformAdmin" not in called_names

    # 4. .env.example 所有配置行均不含真实值或密码，且包含新变量名
    env_example = (_REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    keys_found: set[str] = set()
    for raw_line in env_example.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert "=" in line
        key, val = line.split("=", 1)
        keys_found.add(key.strip())
        assert val.strip() == "", f".env.example 不得包含变量值：{key}"

    assert {
        "DEV_POSTGRES_ADMIN_URL",
        "DEV_SEED_ADMIN_USERNAME",
        "DEV_SEED_ADMIN_DISPLAY_NAME",
        "DEV_SEED_ADMIN_EMAIL",
    } <= keys_found
