"""文件与审计双库迁移、审计按月分区、最小权限运行角色防篡改与存量数据迁移验证（真实 PostgreSQL 18）。"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.pool import NullPool

from app.db.audit_partitioning import (
    APP_RUNTIME_ROLE,
    AUDIT_OWNER_ROLE,
    PLATFORM_AUDIT_PARENT,
    TENANT_AUDIT_ACCESS_PARENT,
    TENANT_AUDIT_OPS_PARENT,
)
from tests.conftest import (
    ALEMBIC_INI,
    TEST_STORAGE_ROOT,
    temporary_platform_database,
    temporary_tenant_database,
)


def _create_temp_runtime_role(admin_url: str, db_url: str) -> tuple[str, str]:
    """创建仅属于 zghmvp_app_runtime 的非超级用户 LOGIN 角色，验证 D1 真实运行权限边界。"""
    role_name = f"zghmvp_test_rt_{uuid4().hex[:10]}"
    password = f"Pw_{uuid4().hex}"
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    db_engine = create_engine(db_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with admin_engine.connect() as conn:
            conn.execute(
                text(f"CREATE ROLE {role_name} LOGIN PASSWORD '{password}' NOSUPERUSER NOCREATEDB NOCREATEROLE")
            )
            conn.execute(text(f"GRANT {APP_RUNTIME_ROLE} TO {role_name}"))
        with db_engine.connect() as conn:
            conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role_name}"))
        parsed = make_url(db_url).set(username=role_name, password=password)
        return role_name, parsed.render_as_string(hide_password=False)
    finally:
        admin_engine.dispose()
        db_engine.dispose()


def _drop_temp_role(admin_url: str, db_url: str, role_name: str) -> None:
    db_engine = create_engine(db_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with db_engine.connect() as conn:
            conn.execute(text(f"REVOKE ALL ON SCHEMA public FROM {role_name}"))
        with admin_engine.connect() as conn:
            conn.execute(text(f"DROP ROLE IF EXISTS {role_name}"))
    finally:
        db_engine.dispose()
        admin_engine.dispose()


def test_d1_platform_and_tenant_audit_append_only_with_minimal_runtime_role(platform_admin_url: str) -> None:
    """D1：真实最小权限运行角色可 INSERT/SELECT 审计表，但禁止 UPDATE/DELETE/TRUNCATE/DROP/DISABLE TRIGGER。"""
    with temporary_platform_database(platform_admin_url, use_template=False) as (_db_name, db_url):
        role_name, runtime_url = _create_temp_runtime_role(platform_admin_url, db_url)
        rt_engine = create_engine(runtime_url, poolclass=NullPool)
        admin_engine = create_engine(db_url, poolclass=NullPool)
        try:
            row_id = uuid4()
            now_utc = datetime.now(UTC)
            with rt_engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO platform_audit_logs "
                        "(id, actor_type, action, target_type, target_id, outcome, detail, occurred_at) "
                        "VALUES (:id, 'system', 'tenant.created', 'tenant', 't1', 'allowed', '{}'::jsonb, :ts)"
                    ),
                    {"id": row_id, "ts": now_utc},
                )
                count = conn.execute(
                    text("SELECT count(*) FROM platform_audit_logs WHERE id = :id"),
                    {"id": row_id},
                ).scalar_one()
                assert count == 1

            # 查出当月真实子分区表名
            with admin_engine.connect() as conn:
                leaf_name = conn.execute(
                    text(
                        "SELECT c.relname FROM pg_inherits i "
                        "JOIN pg_class c ON c.oid = i.inhrelid "
                        "JOIN pg_class p ON p.oid = i.inhparent "
                        "WHERE p.relname = 'platform_audit_logs' ORDER BY c.relname DESC LIMIT 1"
                    )
                ).scalar_one()

            # 运行角色：父表与子分区的 UPDATE / DELETE / TRUNCATE / DROP / DISABLE TRIGGER 全部拒绝
            for target_table in ("platform_audit_logs", leaf_name):
                for sql in (
                    f"UPDATE {target_table} SET target_type = 'hacked'",
                    f"DELETE FROM {target_table}",
                    f"TRUNCATE TABLE {target_table}",
                    f"DROP TABLE {target_table}",
                    f"ALTER TABLE {target_table} DISABLE TRIGGER ALL",
                ):
                    with pytest.raises(ProgrammingError), rt_engine.begin() as conn:
                        conn.execute(text(sql))

            # 审计表属主 zghmvp_audit_owner 自身也被 append-only 触发器阻止 UPDATE/DELETE/TRUNCATE
            with admin_engine.begin() as conn:
                conn.execute(text(f"GRANT {AUDIT_OWNER_ROLE} TO CURRENT_USER WITH SET TRUE"))
                conn.execute(text(f"SET LOCAL ROLE {AUDIT_OWNER_ROLE}"))
                for sql in (
                    "UPDATE platform_audit_logs SET target_type = 'hacked'",
                    "DELETE FROM platform_audit_logs",
                    "TRUNCATE TABLE platform_audit_logs",
                ):
                    with pytest.raises((ProgrammingError, IntegrityError)), conn.begin_nested():
                        conn.execute(text(sql))
        finally:
            rt_engine.dispose()
            admin_engine.dispose()
            _drop_temp_role(platform_admin_url, db_url, role_name)

    with temporary_tenant_database(platform_admin_url, use_template=False) as (_db_name, db_url):
        role_name, runtime_url = _create_temp_runtime_role(platform_admin_url, db_url)
        rt_engine = create_engine(runtime_url, poolclass=NullPool)
        admin_engine = create_engine(db_url, poolclass=NullPool)
        try:
            row_id = uuid4()
            access_row_id = uuid4()
            now_utc = datetime.now(UTC)
            with rt_engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO tenant_audit_events "
                        "(id, category, action, actor_type, target_type, outcome, detail, occurred_at) "
                        "VALUES (:id, 'operation', 'employee.created', 'system', 'employee', 'allowed', "
                        "'{}'::jsonb, :ts)"
                    ),
                    {"id": row_id, "ts": now_utc},
                )
                assert (
                    conn.execute(
                        text("SELECT count(*) FROM tenant_audit_events WHERE id = :id"),
                        {"id": row_id},
                    ).scalar_one()
                    == 1
                )
                conn.execute(
                    text(
                        "INSERT INTO tenant_audit_events "
                        "(id, category, action, actor_type, target_type, outcome, detail, occurred_at) "
                        "VALUES (:id, 'data_access', 'audit.exported', 'system', 'audit_log', 'allowed', "
                        "'{}'::jsonb, :ts)"
                    ),
                    {"id": access_row_id, "ts": now_utc},
                )
                assert (
                    conn.execute(
                        text("SELECT count(*) FROM tenant_audit_events WHERE id = :id"),
                        {"id": access_row_id},
                    ).scalar_one()
                    == 1
                )

            with admin_engine.connect() as conn:
                ops_leaf = conn.execute(
                    text(
                        "SELECT c.relname FROM pg_inherits i "
                        "JOIN pg_class c ON c.oid = i.inhrelid "
                        "JOIN pg_class p ON p.oid = i.inhparent "
                        "WHERE p.relname = :parent ORDER BY c.relname DESC LIMIT 1"
                    ),
                    {"parent": TENANT_AUDIT_OPS_PARENT},
                ).scalar_one()
                access_leaf = conn.execute(
                    text(
                        "SELECT c.relname FROM pg_inherits i "
                        "JOIN pg_class c ON c.oid = i.inhrelid "
                        "JOIN pg_class p ON p.oid = i.inhparent "
                        "WHERE p.relname = :parent ORDER BY c.relname DESC LIMIT 1"
                    ),
                    {"parent": TENANT_AUDIT_ACCESS_PARENT},
                ).scalar_one()

            for target_table in (
                "tenant_audit_events",
                TENANT_AUDIT_OPS_PARENT,
                ops_leaf,
                TENANT_AUDIT_ACCESS_PARENT,
                access_leaf,
            ):
                for sql in (
                    f"UPDATE {target_table} SET outcome = 'denied'",
                    f"DELETE FROM {target_table}",
                    f"TRUNCATE TABLE {target_table}",
                    f"DROP TABLE {target_table}",
                    f"ALTER TABLE {target_table} DISABLE TRIGGER ALL",
                ):
                    with pytest.raises(ProgrammingError), rt_engine.begin() as conn:
                        conn.execute(text(sql))
        finally:
            rt_engine.dispose()
            admin_engine.dispose()
            _drop_temp_role(platform_admin_url, db_url, role_name)


def test_d2_shanghai_month_partition_routing_and_drop_guard(platform_admin_url: str) -> None:
    """D2：Asia/Shanghai 月界分区路由、audit_ensure_partitions 幂等、缺失分区拒绝、180 天与 6 个月下限保护。"""
    with temporary_platform_database(platform_admin_url, use_template=False) as (_db_name, db_url):
        engine = create_engine(db_url, poolclass=NullPool)
        try:
            # 1) 幂等预创建与非白名单表拒绝
            with engine.begin() as conn:
                first_call = conn.execute(
                    text("SELECT partition_name, created FROM public.audit_ensure_partitions(:p, 3)"),
                    {"p": PLATFORM_AUDIT_PARENT},
                ).all()
                second_call = conn.execute(
                    text("SELECT partition_name, created FROM public.audit_ensure_partitions(:p, 3)"),
                    {"p": PLATFORM_AUDIT_PARENT},
                ).all()
                assert len(first_call) == 4
                assert all(not row.created for row in first_call)
                assert all(not row.created for row in second_call)

            with pytest.raises(ProgrammingError), engine.begin() as conn:
                conn.execute(text("SELECT public.audit_ensure_partitions('tenants', 3)"))

            with pytest.raises(ProgrammingError), engine.begin() as conn:
                conn.execute(text("SELECT public.audit_drop_partitions_before('tenants', now())"))

            # 2) Asia/Shanghai 月界：当月最后 1 秒 vs 下月第 1 秒落入不同分区
            with engine.begin() as conn:
                now_sh = conn.execute(text("SELECT now() AT TIME ZONE 'Asia/Shanghai'")).scalar_one()
                next_month_start_sh = (
                    now_sh.replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=32)
                ).replace(day=1)
                prev_second_sql = next_month_start_sh - timedelta(seconds=1)
                id_end = uuid4()
                id_next = uuid4()
                conn.execute(
                    text(
                        "INSERT INTO platform_audit_logs "
                        "(id, actor_type, action, target_type, target_id, outcome, detail, occurred_at) VALUES "
                        "(:id1, 'system', 'tenant.created', 'tenant', 't1', 'allowed', '{}'::jsonb, "
                        "(:t1)::timestamp AT TIME ZONE 'Asia/Shanghai'), "
                        "(:id2, 'system', 'tenant.created', 'tenant', 't2', 'allowed', '{}'::jsonb, "
                        "(:t2)::timestamp AT TIME ZONE 'Asia/Shanghai')"
                    ),
                    {"id1": id_end, "t1": prev_second_sql, "id2": id_next, "t2": next_month_start_sh},
                )
                part1 = conn.execute(
                    text("SELECT tableoid::regclass::text FROM platform_audit_logs WHERE id = :id"),
                    {"id": id_end},
                ).scalar_one()
                part2 = conn.execute(
                    text("SELECT tableoid::regclass::text FROM platform_audit_logs WHERE id = :id"),
                    {"id": id_next},
                ).scalar_one()
                assert part1 != part2

            # 3) 写入无分区的极远未来日期必须显式失败（没有 DEFAULT 分区）
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO platform_audit_logs "
                        "(id, actor_type, action, target_type, target_id, outcome, detail, occurred_at) "
                        "VALUES (:id, 'system', 'tenant.created', 'tenant', 't3', 'allowed', '{}'::jsonb, "
                        "'2099-01-15T00:00:00Z'::timestamptz)"
                    ),
                    {"id": uuid4()},
                )

            # 4) 即使传入 now()，180 天 / 6 个月下限也会保护近半年内分区不被删除
            with engine.begin() as conn:
                dropped = (
                    conn.execute(
                        text("SELECT public.audit_drop_partitions_before(:p, now())"),
                        {"p": PLATFORM_AUDIT_PARENT},
                    )
                    .scalars()
                    .all()
                )
                assert dropped == []
        finally:
            engine.dispose()

    # 租户双链路（ops / access）独立分区路由与下限验证
    with temporary_tenant_database(platform_admin_url, use_template=False) as (_db_name, db_url):
        engine = create_engine(db_url, poolclass=NullPool)
        try:
            with engine.begin() as conn:
                id_op = uuid4()
                id_acc = uuid4()
                now_utc = datetime.now(UTC)
                conn.execute(
                    text(
                        "INSERT INTO tenant_audit_events "
                        "(id, category, action, actor_type, target_type, outcome, detail, occurred_at) VALUES "
                        "(:id1, 'operation', 'employee.created', 'system', 'employee', 'allowed', '{}'::jsonb, :ts), "
                        "(:id2, 'data_access', 'employee.exported', 'system', 'export', 'allowed', '{}'::jsonb, :ts)"
                    ),
                    {"id1": id_op, "id2": id_acc, "ts": now_utc},
                )
                p_op = conn.execute(
                    text("SELECT tableoid::regclass::text FROM tenant_audit_events WHERE id = :id"),
                    {"id": id_op},
                ).scalar_one()
                p_acc = conn.execute(
                    text("SELECT tableoid::regclass::text FROM tenant_audit_events WHERE id = :id"),
                    {"id": id_acc},
                ).scalar_one()
                assert p_op.startswith(f"{TENANT_AUDIT_OPS_PARENT}_p")
                assert p_acc.startswith(f"{TENANT_AUDIT_ACCESS_PARENT}_p")
                assert (
                    conn.execute(
                        text("SELECT public.audit_drop_partitions_before(:p, now())"),
                        {"p": TENANT_AUDIT_OPS_PARENT},
                    )
                    .scalars()
                    .all()
                    == []
                )
                assert (
                    conn.execute(
                        text("SELECT public.audit_drop_partitions_before(:p, now())"),
                        {"p": TENANT_AUDIT_ACCESS_PARENT},
                    )
                    .scalars()
                    .all()
                    == []
                )
        finally:
            engine.dispose()


def test_files_audit_upgrade_preserves_existing_audit_and_migrates_ready_exports(platform_admin_url: str) -> None:
    """升级至文件与审计迁移 head：存量审计行完整迁入分区表，存量 ready 导出任务迁入 stored_files 并重算用量。"""
    temp_db = f"test_tenant_upg_{uuid4().hex[:10]}"
    admin_url = make_url(platform_admin_url)
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    target_url = admin_url.set(database=temp_db).render_as_string(hide_password=False)
    tenant_id = uuid4()
    dept_id = uuid4()
    emp_id = uuid4()
    acc_id = uuid4()
    export_id = uuid4()
    audit_id = uuid4()
    rel_path = f"exports/legacy/{export_id}.xlsx"
    disk_path = Path(TEST_STORAGE_ROOT) / rel_path
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    disk_path.write_bytes(b"legacy-xlsx-content")

    created = False
    engine = None
    try:
        with admin_engine.connect() as admin_conn:
            admin_conn.execute(text(f'CREATE DATABASE "{temp_db}"'))
            created = True

        engine = create_engine(target_url, poolclass=NullPool)
        with engine.connect() as conn:
            cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "b2c3d4e5f6a7")

        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO tenant_meta (id, tenant_id, tenant_code) VALUES (1, :tid, 'acme_upg')"),
                {"tid": tenant_id},
            )
            conn.execute(
                text("INSERT INTO departments (id, name, sort_order) VALUES (:id, '总部', 0)"),
                {"id": dept_id},
            )
            conn.execute(
                text(
                    "INSERT INTO employees (id, account_id, employee_type, employee_no, display_name, "
                    "primary_department_id) VALUES (:id, :aid, 'member', 'E001', '张三', :did)"
                ),
                {"id": emp_id, "aid": acc_id, "did": dept_id},
            )
            conn.execute(
                text(
                    "INSERT INTO tenant_audit_events "
                    "(id, category, action, actor_type, target_type, outcome, detail, occurred_at) "
                    "VALUES (:id, 'operation', 'employee.created', 'system', 'employee', 'allowed', "
                    "'{\"k\": 1}'::jsonb, now())"
                ),
                {"id": audit_id},
            )
            conn.execute(
                text(
                    "INSERT INTO export_jobs "
                    "(id, source_key, scope, normalized_query, initiator_account_id, initiator_employee_id, "
                    "status, row_count, file_rel_path, file_name, file_size, file_sha256, watermark_text, "
                    "expires_at) "
                    "VALUES (:id, 'users.employees', 'all_filtered', '{}'::jsonb, :aid, :eid, "
                    "'ready', 10, :path, 'legacy.xlsx', 19, "
                    "'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'wm', "
                    "now() + interval '7 days')"
                ),
                {"id": export_id, "aid": acc_id, "eid": emp_id, "path": rel_path},
            )

        # 升级到文件与审计迁移 head
        with engine.connect() as conn:
            cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")

        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT count(*) FROM tenant_audit_events WHERE id = :id"),
                    {"id": audit_id},
                ).scalar_one()
                == 1
            )
            file_id = conn.execute(
                text("SELECT file_id FROM export_jobs WHERE id = :id"),
                {"id": export_id},
            ).scalar_one()
            assert file_id is not None
            sf_row = conn.execute(
                text("SELECT category, size_bytes, status, storage_key FROM stored_files WHERE id = :fid"),
                {"fid": file_id},
            ).one()
            assert sf_row[:3] == ("export", 19, "bound")
            assert sf_row[3].startswith(f"tenants/{tenant_id}/export/")
            assert sf_row[3].endswith(f"/{file_id}")
            usage_row = conn.execute(text("SELECT used_bytes, file_count FROM tenant_storage_usage WHERE id = 1")).one()
            assert usage_row == (19, 1)
    finally:
        if engine is not None:
            engine.dispose()
        if created:
            with admin_engine.connect() as admin_conn:
                admin_conn.execute(text(f'DROP DATABASE IF EXISTS "{temp_db}" WITH (FORCE)'))
        admin_engine.dispose()
        disk_path.unlink(missing_ok=True)
