"""集群级审计/运行角色引导跨库并发安全测试（真实 PostgreSQL 18，#223）。

PostgreSQL 咨询锁按数据库隔离，不同库上并发执行的迁移无法靠库内咨询锁互斥。本测试在每轮使用全新角色名，
让多个线程分别连接各自的全新数据库，于同一时刻执行迁移中的角色引导步骤（`ensure_audit_cluster_roles`
与 `audit_owner_context` 的临时授权/撤销），并在事务内停留片刻再提交，模拟真实迁移事务重叠；多轮重复均须零异常。
"""

import threading
import time
from collections.abc import Iterator
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.db import audit_partitioning
from app.db.audit_partitioning import audit_owner_context, ensure_audit_cluster_roles
from scripts._pg_admin import to_psycopg_dsn
from tests.support.pg import temporary_tenant_database

_DATABASE_COUNT = 4
_ROUNDS = 5
# 每个线程在引导完成后保持事务未提交的时长，确保各库的角色创建与授权事务真实重叠
_HOLD_SECONDS = 0.3


def _member_of(conn: Connection, role: str) -> bool:
    return bool(
        conn.execute(
            text(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM pg_auth_members m
                    JOIN pg_roles r ON r.oid = m.roleid
                    JOIN pg_roles u ON u.oid = m.member
                    WHERE r.rolname = :role AND u.rolname = current_user
                )
                """
            ),
            {"role": role},
        ).scalar_one()
    )


def _drop_roles(admin_url: str, databases: list[str], roles: list[str]) -> None:
    """先在各库撤销角色的库内授权（public 模式 CREATE 等），再删除集群级测试角色。"""
    parsed = make_url(admin_url)
    role_list = sql.SQL(", ").join(sql.Identifier(role) for role in roles)
    with psycopg.connect(to_psycopg_dsn(parsed), autocommit=True) as conn:
        existing = [
            row[0] for row in conn.execute("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (roles,)).fetchall()
        ]
    if not existing:
        return
    existing_list = sql.SQL(", ").join(sql.Identifier(role) for role in existing)
    for db_name in databases:
        with psycopg.connect(to_psycopg_dsn(parsed.set(database=db_name)), autocommit=True) as conn:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(existing_list))
    with psycopg.connect(to_psycopg_dsn(parsed), autocommit=True) as conn:
        conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(role_list))


@pytest.fixture
def fresh_databases(platform_admin_url: str) -> Iterator[list[str]]:
    suffix = uuid4().hex[:8]
    names = [f"test_role_race_{suffix}_{i}" for i in range(_DATABASE_COUNT)]
    managers = [temporary_tenant_database(platform_admin_url, db_name=name, migrate=False) for name in names]
    for manager in managers:
        manager.__enter__()
    try:
        yield names
    finally:
        for manager in reversed(managers):
            manager.__exit__(None, None, None)


def _run_round(admin_url: str, databases: list[str]) -> list[BaseException]:
    barrier = threading.Barrier(len(databases))
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def migrate_like(db_name: str) -> None:
        engine = create_engine(make_url(admin_url).set(database=db_name), poolclass=NullPool)
        try:
            with engine.connect() as conn:
                barrier.wait(timeout=30)
                with conn.begin():
                    ensure_audit_cluster_roles(conn)
                    with audit_owner_context(conn):
                        time.sleep(_HOLD_SECONDS)
        except BaseException as exc:  # 汇总到主线程断言
            with errors_lock:
                errors.append(exc)
        finally:
            engine.dispose()

    threads = [threading.Thread(target=migrate_like, args=(db,)) for db in databases]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not any(thread.is_alive() for thread in threads), "并发迁移线程 120 秒内未结束"
    return errors


def test_concurrent_role_bootstrap_across_databases_is_race_free(
    platform_admin_url: str,
    fresh_databases: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for round_no in range(_ROUNDS):
        suffix = uuid4().hex[:8]
        owner_role = f"test_audit_owner_{suffix}"
        runtime_role = f"test_app_runtime_{suffix}"
        monkeypatch.setattr(audit_partitioning, "AUDIT_OWNER_ROLE", owner_role)
        monkeypatch.setattr(audit_partitioning, "APP_RUNTIME_ROLE", runtime_role)
        try:
            errors = _run_round(platform_admin_url, fresh_databases)
            assert not errors, f"第 {round_no + 1} 轮跨库并发角色引导出现异常：{errors!r}"

            engine = create_engine(platform_admin_url, poolclass=NullPool)
            try:
                with engine.connect() as conn:
                    existing = set(
                        conn.execute(
                            text("SELECT rolname FROM pg_roles WHERE rolname IN (:owner, :runtime)"),
                            {"owner": owner_role, "runtime": runtime_role},
                        ).scalars()
                    )
                    assert existing == {owner_role, runtime_role}
                    # 迁移账号保留运行组成员身份，审计属主授权在每个迁移事务结束前已撤销
                    assert _member_of(conn, runtime_role)
                    assert not _member_of(conn, owner_role)
            finally:
                engine.dispose()
        finally:
            _drop_roles(platform_admin_url, fresh_databases, [owner_role, runtime_role])


def test_audit_owner_context_rejects_role_left_switched_on_exit(
    platform_admin_url: str,
    fresh_databases: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """调用方在上下文内切到审计属主角色后未 RESET ROLE 就退出时，以明确错误中止，而不是撤销失败或撤错对象。"""
    suffix = uuid4().hex[:8]
    owner_role = f"test_audit_owner_{suffix}"
    runtime_role = f"test_app_runtime_{suffix}"
    monkeypatch.setattr(audit_partitioning, "AUDIT_OWNER_ROLE", owner_role)
    monkeypatch.setattr(audit_partitioning, "APP_RUNTIME_ROLE", runtime_role)
    engine = create_engine(make_url(platform_admin_url).set(database=fresh_databases[0]), poolclass=NullPool)
    try:
        with engine.connect() as conn, conn.begin():
            with pytest.raises(RuntimeError, match="RESET ROLE"), audit_owner_context(conn):
                conn.execute(text(f'SET LOCAL ROLE "{owner_role}"'))
            conn.execute(text("RESET ROLE"))
            # 授予未被撤销，由外层事务回滚清理
            assert _member_of(conn, owner_role)
    finally:
        engine.dispose()
        _drop_roles(platform_admin_url, fresh_databases, [owner_role, runtime_role])
