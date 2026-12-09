"""测试模板库（platform / tenant）等价性、生命周期与崩溃残留安全清理测试（真实 PostgreSQL 18）。"""

from __future__ import annotations

import json
import os
import socket
from typing import Literal
from uuid import uuid4

import psycopg
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from scripts._pg_admin import to_psycopg_dsn
from tests.conftest import temporary_platform_database, temporary_tenant_database
from tests.support.pg import (
    drop_database_force,
    lookup_database_and_comment,
    lookup_database_comment,
    set_database_comment,
)
from tests.support.pg import (
    temporary_tenant_database as support_temporary_tenant_database,
)
from tests.support.pg_templates import (
    TEMPLATE_COMMENT_SCHEMA,
    cleanup_stale_template_databases,
    drop_session_templates,
    ensure_session_template,
    template_database_name,
)


def _snapshot_database_catalog(db_url: str, *, section: Literal["platform", "tenant"]) -> dict[str, object]:
    """采集目标库的完整结构、注释、属主、授权、默认权限与初始种子快照，用于证明模板克隆与全新迁移等价。"""
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            alembic_versions = list(
                conn.execute(text("SELECT version_num FROM alembic_version ORDER BY version_num")).scalars()
            )

            relations = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT
                            c.relname,
                            c.relkind::text,
                            pg_get_userbyid(c.relowner) AS owner,
                            COALESCE(array_to_string(c.relacl, ','), '') AS acl,
                            c.relrowsecurity,
                            c.relforcerowsecurity,
                            COALESCE(obj_description(c.oid, 'pg_class'), '') AS comment
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
                        ORDER BY c.relname
                        """
                    )
                ).all()
            ]

            columns = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT
                            c.relname,
                            a.attname,
                            format_type(a.atttypid, a.atttypmod) AS data_type,
                            a.attnotnull,
                            COALESCE(pg_get_expr(ad.adbin, ad.adrelid), '') AS default_expr,
                            COALESCE(col_description(c.oid, a.attnum), '') AS comment
                        FROM pg_attribute a
                        JOIN pg_class c ON c.oid = a.attrelid
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
                        WHERE n.nspname = 'public'
                          AND c.relkind IN ('r', 'p', 'v', 'm')
                          AND a.attnum > 0
                          AND NOT a.attisdropped
                        ORDER BY c.relname, a.attnum
                        """
                    )
                ).all()
            ]

            constraints = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT
                            c.relname,
                            con.conname,
                            con.contype::text,
                            pg_get_constraintdef(con.oid) AS condef
                        FROM pg_constraint con
                        JOIN pg_class c ON c.oid = con.conrelid
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                        ORDER BY c.relname, con.conname
                        """
                    )
                ).all()
            ]

            indexes = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT tablename, indexname, indexdef
                        FROM pg_indexes
                        WHERE schemaname = 'public'
                        ORDER BY tablename, indexname
                        """
                    )
                ).all()
            ]

            triggers = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT
                            c.relname,
                            t.tgname,
                            t.tgenabled::text,
                            pg_get_triggerdef(t.oid) AS tgdef
                        FROM pg_trigger t
                        JOIN pg_class c ON c.oid = t.tgrelid
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND NOT t.tgisinternal
                        ORDER BY c.relname, t.tgname
                        """
                    )
                ).all()
            ]

            functions = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT
                            p.proname,
                            pg_get_function_identity_arguments(p.oid) AS args,
                            pg_get_userbyid(p.proowner) AS owner,
                            p.prosecdef,
                            COALESCE(array_to_string(p.proacl, ','), '') AS acl,
                            p.prosrc,
                            COALESCE(obj_description(p.oid, 'pg_proc'), '') AS comment
                        FROM pg_proc p
                        JOIN pg_namespace n ON n.oid = p.pronamespace
                        WHERE n.nspname = 'public'
                        ORDER BY p.proname, args
                        """
                    )
                ).all()
            ]

            enums = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT t.typname, e.enumsortorder, e.enumlabel
                        FROM pg_type t
                        JOIN pg_namespace n ON n.oid = t.typnamespace
                        JOIN pg_enum e ON e.enumtypid = t.oid
                        WHERE n.nspname = 'public'
                        ORDER BY t.typname, e.enumsortorder
                        """
                    )
                ).all()
            ]

            schema_acl = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT
                            n.nspname,
                            pg_get_userbyid(n.nspowner) AS owner,
                            COALESCE(array_to_string(n.nspacl, ','), '') AS acl,
                            COALESCE(obj_description(n.oid, 'pg_namespace'), '') AS comment
                        FROM pg_namespace n
                        WHERE n.nspname = 'public'
                        """
                    )
                ).all()
            ]

            default_acls = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT
                            pg_get_userbyid(d.defaclrole) AS def_role,
                            COALESCE(n.nspname, '') AS schema_name,
                            d.defaclobjtype::text,
                            COALESCE(array_to_string(d.defaclacl, ','), '') AS acl
                        FROM pg_default_acl d
                        LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace
                        ORDER BY 1, 2, 3, 4
                        """
                    )
                ).all()
            ]

            if section == "platform":
                seed_rows: dict[str, object] = {
                    "platform_config_state": [
                        tuple(row)
                        for row in conn.execute(text("SELECT id, version FROM platform_config_state ORDER BY id")).all()
                    ],
                }
            else:
                seed_rows = {
                    "tenant_config_state": [
                        tuple(row)
                        for row in conn.execute(text("SELECT id, version FROM tenant_config_state ORDER BY id")).all()
                    ],
                    "tenant_storage_usage": [
                        tuple(row)
                        for row in conn.execute(
                            text("SELECT id, used_bytes, file_count FROM tenant_storage_usage ORDER BY id")
                        ).all()
                    ],
                    "policy_version": [
                        tuple(row)
                        for row in conn.execute(text("SELECT id, version FROM policy_version ORDER BY id")).all()
                    ],
                }

            return {
                "alembic_versions": alembic_versions,
                "relations": relations,
                "columns": columns,
                "constraints": constraints,
                "indexes": indexes,
                "triggers": triggers,
                "functions": functions,
                "enums": enums,
                "schema_acl": schema_acl,
                "default_acls": default_acls,
                "seed_rows": seed_rows,
            }
    finally:
        engine.dispose()


def test_template_cloned_platform_db_matches_freshly_migrated_db(platform_admin_url: str) -> None:
    """平台库模板克隆结果与全新 Alembic 迁移结果在表结构、注释、属主、授权与初始行上完全一致。"""
    with (
        temporary_platform_database(platform_admin_url, use_template=True) as (cloned_db, cloned_url),
        temporary_platform_database(platform_admin_url, use_template=False) as (fresh_db, fresh_url),
    ):
        assert lookup_database_comment(platform_admin_url, cloned_db) is None
        assert lookup_database_comment(platform_admin_url, fresh_db) is None
        cloned_snap = _snapshot_database_catalog(cloned_url, section="platform")
        fresh_snap = _snapshot_database_catalog(fresh_url, section="platform")
        assert cloned_snap == fresh_snap


def test_template_cloned_tenant_db_matches_freshly_migrated_db(platform_admin_url: str) -> None:
    """租户库模板克隆结果（含 conftest 与 support.pg 两条入口）与全新 Alembic 迁移结果完全一致。"""
    with (
        temporary_tenant_database(platform_admin_url, use_template=True) as (cloned_db, cloned_url),
        temporary_tenant_database(platform_admin_url, use_template=False) as (fresh_db, fresh_url),
    ):
        assert lookup_database_comment(platform_admin_url, cloned_db) is None
        assert lookup_database_comment(platform_admin_url, fresh_db) is None
        cloned_snap = _snapshot_database_catalog(cloned_url, section="tenant")
        fresh_snap = _snapshot_database_catalog(fresh_url, section="tenant")
        assert cloned_snap == fresh_snap

    support_cloned_name = f"test_sup_clone_{uuid4().hex[:8]}"
    support_fresh_name = f"test_sup_fresh_{uuid4().hex[:8]}"
    with (
        support_temporary_tenant_database(
            platform_admin_url,
            db_name=support_cloned_name,
            comment="zghmvp-tenant:probe-clone",
            migrate=True,
            use_template=True,
        ),
        support_temporary_tenant_database(
            platform_admin_url,
            db_name=support_fresh_name,
            comment="zghmvp-tenant:probe-fresh",
            migrate=True,
            use_template=False,
        ),
    ):
        assert lookup_database_comment(platform_admin_url, support_cloned_name) == "zghmvp-tenant:probe-clone"
        from sqlalchemy.engine import make_url

        parsed = make_url(platform_admin_url)
        cloned_url = parsed.set(database=support_cloned_name).render_as_string(hide_password=False)
        fresh_url = parsed.set(database=support_fresh_name).render_as_string(hide_password=False)
        assert _snapshot_database_catalog(cloned_url, section="tenant") == _snapshot_database_catalog(
            fresh_url, section="tenant"
        )


def test_session_template_lifecycle_forbids_connections_and_drops_cleanly(platform_admin_url: str) -> None:
    """独立会话 run_id 的模板库创建后关闭连接许可，同会话复用，结束时彻底删除。"""
    run_id = f"p{os.getpid()}_{uuid4().hex[:8]}"
    expected_name = template_database_name("platform", run_id=run_id)
    try:
        first_name = ensure_session_template(platform_admin_url, section="platform", run_id=run_id)
        assert first_name == expected_name

        # 第二次同 run_id 直接复用同一模板库
        second_name = ensure_session_template(platform_admin_url, section="platform", run_id=run_id)
        assert second_name == expected_name

        # 模板库必须存在、datallowconn = false 且带有结构化归属注释
        with psycopg.connect(to_psycopg_dsn(platform_admin_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT datallowconn, pg_catalog.shobj_description(oid, 'pg_database') "
                "FROM pg_catalog.pg_database WHERE datname = %s",
                (expected_name,),
            )
            row = cur.fetchone()
            assert row is not None
            allow_conn, raw_comment = row
            assert allow_conn is False
            assert isinstance(raw_comment, str)
            meta = json.loads(raw_comment)
            assert meta["schema"] == TEMPLATE_COMMENT_SCHEMA
            assert meta["ready"] is True
            assert meta["section"] == "platform"
            assert meta["owner_pid"] == os.getpid()
    finally:
        drop_session_templates(platform_admin_url, run_id=run_id)

    assert lookup_database_and_comment(platform_admin_url, expected_name) == (False, None)


def test_cleanup_stale_templates_only_drops_dead_owned_prefix_databases(platform_admin_url: str) -> None:
    """崩溃残留清理仅删除匹配前缀且属主进程已退出的本机模板库，绝不误删存活模板、异机模板或外部库。"""
    dead_pid = 999_999_01
    live_pid = os.getpid()
    dead_run_id = f"p{dead_pid}_{uuid4().hex[:8]}"
    dead_unmarked_run_id = f"p{dead_pid}_{uuid4().hex[:8]}"
    live_run_id = f"p{live_pid}_{uuid4().hex[:8]}"
    other_host_run_id = f"p{dead_pid}_{uuid4().hex[:8]}"

    dead_tmpl = template_database_name("platform", run_id=dead_run_id)
    dead_unmarked_tmpl = template_database_name("tenant", run_id=dead_unmarked_run_id)
    live_tmpl = template_database_name("platform", run_id=live_run_id)
    other_host_tmpl = template_database_name("tenant", run_id=other_host_run_id)
    foreign_similar_db = f"test_tmpl_custom_{uuid4().hex[:8]}"

    all_probe_dbs = [dead_tmpl, dead_unmarked_tmpl, live_tmpl, other_host_tmpl, foreign_similar_db]
    this_host = socket.gethostname()

    try:
        with psycopg.connect(to_psycopg_dsn(platform_admin_url), autocommit=True) as conn:
            with conn.cursor() as cur:
                for db in all_probe_dbs:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
            set_database_comment(
                conn,
                dead_tmpl,
                json.dumps(
                    {
                        "schema": TEMPLATE_COMMENT_SCHEMA,
                        "ready": True,
                        "section": "platform",
                        "owner_pid": dead_pid,
                        "hostname": this_host,
                    }
                ),
            )
            set_database_comment(
                conn,
                live_tmpl,
                json.dumps(
                    {
                        "schema": TEMPLATE_COMMENT_SCHEMA,
                        "ready": True,
                        "section": "platform",
                        "owner_pid": live_pid,
                        "hostname": this_host,
                    }
                ),
            )
            set_database_comment(
                conn,
                other_host_tmpl,
                json.dumps(
                    {
                        "schema": TEMPLATE_COMMENT_SCHEMA,
                        "ready": True,
                        "section": "tenant",
                        "owner_pid": dead_pid,
                        "hostname": "other-host.invalid",
                    }
                ),
            )

        dropped = cleanup_stale_template_databases(
            platform_admin_url,
            is_pid_alive=lambda pid: pid != dead_pid,
        )
        assert dead_tmpl in dropped
        assert dead_unmarked_tmpl in dropped
        assert live_tmpl not in dropped
        assert other_host_tmpl not in dropped
        assert foreign_similar_db not in dropped

        assert lookup_database_and_comment(platform_admin_url, dead_tmpl)[0] is False
        assert lookup_database_and_comment(platform_admin_url, dead_unmarked_tmpl)[0] is False
        assert lookup_database_and_comment(platform_admin_url, live_tmpl)[0] is True
        assert lookup_database_and_comment(platform_admin_url, other_host_tmpl)[0] is True
        assert lookup_database_and_comment(platform_admin_url, foreign_similar_db)[0] is True
    finally:
        for db in all_probe_dbs:
            drop_database_force(platform_admin_url, db)


def test_support_temporary_tenant_database_migrate_false_skips_template(platform_admin_url: str) -> None:
    """migrate=False 必须创建空裸库而不从模板库克隆（不含 alembic_version 与业务表）。"""
    raw_db = f"test_sup_raw_notmpl_{uuid4().hex[:8]}"
    with support_temporary_tenant_database(
        platform_admin_url,
        db_name=raw_db,
        comment=None,
        migrate=False,
    ):
        from sqlalchemy.engine import make_url

        raw_url = make_url(platform_admin_url).set(database=raw_db).render_as_string(hide_password=False)
        engine = create_engine(raw_url, poolclass=NullPool)
        try:
            with engine.connect() as conn:
                tables = list(
                    conn.execute(
                        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
                    ).scalars()
                )
            assert tables == []
        finally:
            engine.dispose()


def test_grouped_load_scheduling_isolates_cluster_shared_files_and_balances_others() -> None:
    """xdist 自定义调度器仅将共用集群级固定资源的 4 个文件归入串行分组，其余用例逐条独立均衡。"""
    from tests.conftest import _GroupedLoadScheduling

    sched = _GroupedLoadScheduling.__new__(_GroupedLoadScheduling)
    assert sched._split_scope("tests/db/test_dev_env.py::test_a") == "pg_dev_env_seed_tenants"
    assert sched._split_scope("tests/db/test_dev_env.py::test_b") == "pg_dev_env_seed_tenants"
    assert sched._split_scope("tests/db/test_s7a_maintenance_backup_restore_drills.py::test_b1") == "pg_ops_lock"
    assert sched._split_scope("tests/db/test_v1_audit_m3_ops_regressions.py::test_m22") == "pg_ops_lock"
    assert sched._split_scope("tests/test_e2e_db_script.py::test_b2") == "pg_e2e_db_prefix"
    assert (
        sched._split_scope("tests/api/test_users_read.py::test_list_employees")
        == "tests/api/test_users_read.py::test_list_employees"
    )
