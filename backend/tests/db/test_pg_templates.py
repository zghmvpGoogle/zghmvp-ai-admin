"""测试模板库（platform / tenant）等价性、生命周期、崩溃残留安全清理与并发分组守卫（真实 PostgreSQL 18）。"""

from __future__ import annotations

import argparse
import ast
import builtins
import functools
import importlib.util
import inspect
import json
import os
import sys
import textwrap
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, cast
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app import cli as app_cli
from app.db.audit_partitioning import APP_RUNTIME_ROLE, ensure_audit_cluster_roles
from scripts._pg_admin import to_psycopg_dsn
from tests.conftest import (
    _SERIAL_TEST_FILE_GROUPS,
    _GroupedLoadScheduling,
    pytest_xdist_make_scheduler,
    temporary_platform_database,
    temporary_tenant_database,
)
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
    make_session_run_id,
    replay_template_database_attributes,
    template_database_name,
)

if TYPE_CHECKING:
    from xdist.remote import Producer

_NON_SYSTEM_SCHEMA_PREDICATE = (
    "n.nspname NOT IN ('pg_catalog', 'information_schema') "
    "AND n.nspname NOT LIKE 'pg_toast%' "
    "AND n.nspname NOT LIKE 'pg_temp%'"
)


def _snapshot_database_catalog(db_url: str, *, section: Literal["platform", "tenant"]) -> dict[str, object]:
    """采集目标库的完整库级与对象级结构、注释、属主、授权、视图定义、配置与初始种子快照。"""
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            db_meta_row = conn.execute(
                text(
                    """
                    SELECT
                        pg_catalog.pg_get_userbyid(d.datdba) AS owner_name,
                        d.datacl IS NULL AS datacl_is_null
                    FROM pg_catalog.pg_database AS d
                    WHERE d.datname = current_database()
                    """
                )
            ).one()
            database_owner = str(db_meta_row.owner_name)
            database_acl_is_null = bool(db_meta_row.datacl_is_null)

            database_acl = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT
                            pg_catalog.pg_get_userbyid(a.grantor) AS grantor,
                            CASE
                                WHEN a.grantee = 0 THEN 'PUBLIC'
                                ELSE pg_catalog.pg_get_userbyid(a.grantee)
                            END AS grantee,
                            a.privilege_type,
                            a.is_grantable
                        FROM pg_catalog.pg_database AS d,
                             LATERAL pg_catalog.aclexplode(d.datacl) AS a
                        WHERE d.datname = current_database()
                        ORDER BY grantor, grantee, a.privilege_type, a.is_grantable
                        """
                    )
                ).all()
            ]

            database_role_settings = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT
                            CASE
                                WHEN s.setrole = 0 THEN ''
                                ELSE pg_catalog.pg_get_userbyid(s.setrole)
                            END AS role_name,
                            COALESCE(array_to_string(s.setconfig, E'\n'), '') AS config
                        FROM pg_catalog.pg_db_role_setting AS s
                        JOIN pg_catalog.pg_database AS d ON d.oid = s.setdatabase
                        WHERE d.datname = current_database()
                        ORDER BY role_name, config
                        """
                    )
                ).all()
            ]

            alembic_versions = list(
                conn.execute(text("SELECT version_num FROM alembic_version ORDER BY version_num")).scalars()
            )

            schemas = [
                tuple(row)
                for row in conn.execute(
                    text(
                        f"""
                        SELECT
                            n.nspname,
                            pg_get_userbyid(n.nspowner) AS owner,
                            COALESCE(array_to_string(n.nspacl, ','), '') AS acl,
                            COALESCE(obj_description(n.oid, 'pg_namespace'), '') AS comment
                        FROM pg_namespace n
                        WHERE {_NON_SYSTEM_SCHEMA_PREDICATE}
                        ORDER BY n.nspname
                        """
                    )
                ).all()
            ]

            relations = [
                tuple(row)
                for row in conn.execute(
                    text(
                        f"""
                        SELECT
                            n.nspname,
                            c.relname,
                            c.relkind::text,
                            pg_get_userbyid(c.relowner) AS owner,
                            COALESCE(array_to_string(c.relacl, ','), '') AS acl,
                            c.relrowsecurity,
                            c.relforcerowsecurity,
                            COALESCE(obj_description(c.oid, 'pg_class'), '') AS comment
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE {_NON_SYSTEM_SCHEMA_PREDICATE}
                          AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
                        ORDER BY n.nspname, c.relname
                        """
                    )
                ).all()
            ]

            views = [
                tuple(row)
                for row in conn.execute(
                    text(
                        f"""
                        SELECT
                            n.nspname,
                            c.relname,
                            c.relkind::text,
                            pg_catalog.pg_get_viewdef(c.oid, true) AS viewdef
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE {_NON_SYSTEM_SCHEMA_PREDICATE}
                          AND c.relkind IN ('v', 'm')
                        ORDER BY n.nspname, c.relname
                        """
                    )
                ).all()
            ]

            columns = [
                tuple(row)
                for row in conn.execute(
                    text(
                        f"""
                        SELECT
                            n.nspname,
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
                        WHERE {_NON_SYSTEM_SCHEMA_PREDICATE}
                          AND c.relkind IN ('r', 'p', 'v', 'm')
                          AND a.attnum > 0
                          AND NOT a.attisdropped
                        ORDER BY n.nspname, c.relname, a.attnum
                        """
                    )
                ).all()
            ]

            constraints = [
                tuple(row)
                for row in conn.execute(
                    text(
                        f"""
                        SELECT
                            n.nspname,
                            c.relname,
                            con.conname,
                            con.contype::text,
                            pg_get_constraintdef(con.oid) AS condef
                        FROM pg_constraint con
                        JOIN pg_class c ON c.oid = con.conrelid
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE {_NON_SYSTEM_SCHEMA_PREDICATE}
                        ORDER BY n.nspname, c.relname, con.conname
                        """
                    )
                ).all()
            ]

            indexes = [
                tuple(row)
                for row in conn.execute(
                    text(
                        """
                        SELECT schemaname, tablename, indexname, indexdef
                        FROM pg_indexes
                        WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
                          AND schemaname NOT LIKE 'pg_toast%'
                          AND schemaname NOT LIKE 'pg_temp%'
                        ORDER BY schemaname, tablename, indexname
                        """
                    )
                ).all()
            ]

            triggers = [
                tuple(row)
                for row in conn.execute(
                    text(
                        f"""
                        SELECT
                            n.nspname,
                            c.relname,
                            t.tgname,
                            t.tgenabled::text,
                            pg_get_triggerdef(t.oid) AS tgdef
                        FROM pg_trigger t
                        JOIN pg_class c ON c.oid = t.tgrelid
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE {_NON_SYSTEM_SCHEMA_PREDICATE}
                          AND NOT t.tgisinternal
                        ORDER BY n.nspname, c.relname, t.tgname
                        """
                    )
                ).all()
            ]

            functions = [
                tuple(row)
                for row in conn.execute(
                    text(
                        f"""
                        SELECT
                            n.nspname,
                            p.proname,
                            pg_get_function_identity_arguments(p.oid) AS args,
                            pg_get_userbyid(p.proowner) AS owner,
                            p.prosecdef,
                            COALESCE(array_to_string(p.proacl, ','), '') AS acl,
                            p.prosrc,
                            COALESCE(obj_description(p.oid, 'pg_proc'), '') AS comment
                        FROM pg_proc p
                        JOIN pg_namespace n ON n.oid = p.pronamespace
                        WHERE {_NON_SYSTEM_SCHEMA_PREDICATE}
                        ORDER BY n.nspname, p.proname, args
                        """
                    )
                ).all()
            ]

            enums = [
                tuple(row)
                for row in conn.execute(
                    text(
                        f"""
                        SELECT n.nspname, t.typname, e.enumsortorder, e.enumlabel
                        FROM pg_type t
                        JOIN pg_namespace n ON n.oid = t.typnamespace
                        JOIN pg_enum e ON e.enumtypid = t.oid
                        WHERE {_NON_SYSTEM_SCHEMA_PREDICATE}
                        ORDER BY n.nspname, t.typname, e.enumsortorder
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
                "database_owner": database_owner,
                "database_acl_is_null": database_acl_is_null,
                "database_acl": database_acl,
                "database_role_settings": database_role_settings,
                "alembic_versions": alembic_versions,
                "schemas": schemas,
                "relations": relations,
                "views": views,
                "columns": columns,
                "constraints": constraints,
                "indexes": indexes,
                "triggers": triggers,
                "functions": functions,
                "enums": enums,
                "default_acls": default_acls,
                "seed_rows": seed_rows,
            }
    finally:
        engine.dispose()


def _assert_runtime_connect_grant_present(snapshot: dict[str, object]) -> None:
    assert snapshot["database_acl_is_null"] is False
    acl_entries = cast(list[tuple[object, ...]], snapshot["database_acl"])
    assert any(entry[1] == APP_RUNTIME_ROLE and entry[2] == "CONNECT" for entry in acl_entries), (
        f"克隆库缺少 {APP_RUNTIME_ROLE} 的库级 CONNECT 授权：{acl_entries!r}"
    )


def test_template_cloned_platform_db_matches_freshly_migrated_db(platform_admin_url: str) -> None:
    """平台库模板克隆结果与全新 Alembic 迁移结果在库级属性、对象结构、注释、属主、授权与初始行上完全一致。"""
    with (
        temporary_platform_database(platform_admin_url, use_template=True) as (cloned_db, cloned_url),
        temporary_platform_database(platform_admin_url, use_template=False) as (fresh_db, fresh_url),
    ):
        assert lookup_database_comment(platform_admin_url, cloned_db) is None
        assert lookup_database_comment(platform_admin_url, fresh_db) is None
        cloned_snap = _snapshot_database_catalog(cloned_url, section="platform")
        fresh_snap = _snapshot_database_catalog(fresh_url, section="platform")
        assert cloned_snap == fresh_snap
        _assert_runtime_connect_grant_present(cloned_snap)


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
        _assert_runtime_connect_grant_present(cloned_snap)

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
        parsed = make_url(platform_admin_url)
        cloned_url = parsed.set(database=support_cloned_name).render_as_string(hide_password=False)
        fresh_url = parsed.set(database=support_fresh_name).render_as_string(hide_password=False)
        cloned_snap = _snapshot_database_catalog(cloned_url, section="tenant")
        fresh_snap = _snapshot_database_catalog(fresh_url, section="tenant")
        assert cloned_snap == fresh_snap
        _assert_runtime_connect_grant_present(cloned_snap)


@pytest.fixture
def audit_cluster_roles(platform_admin_url: str) -> None:
    """测试直接对集群级运行角色授权：先经迁移同款引导确保角色存在，不依赖其他用例先跑过迁移（全新实例单独运行也成立）。"""
    engine = create_engine(platform_admin_url, poolclass=NullPool)
    try:
        with engine.begin() as conn:
            ensure_audit_cluster_roles(conn)
    finally:
        engine.dispose()


@pytest.mark.usefixtures("audit_cluster_roles")
def test_replay_template_database_attributes_replays_revokes_grants_and_settings(platform_admin_url: str) -> None:
    """库级属性重放能够准确还原模板库上的 REVOKE PUBLIC、显式 GRANT 与 ALTER DATABASE SET 配置。"""
    tmpl_db = f"test_attr_tmpl_{uuid4().hex[:8]}"
    clone_db = f"test_attr_clone_{uuid4().hex[:8]}"
    try:
        with psycopg.connect(to_psycopg_dsn(platform_admin_url), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(tmpl_db)))
                cur.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(sql.Identifier(tmpl_db)))
                cur.execute(
                    sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        sql.Identifier(tmpl_db),
                        sql.Identifier(APP_RUNTIME_ROLE),
                    )
                )
                cur.execute(sql.SQL("ALTER DATABASE {} SET statement_timeout TO '45s'").format(sql.Identifier(tmpl_db)))
                cur.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                        sql.Identifier(clone_db),
                        sql.Identifier(tmpl_db),
                    )
                )

            replay_template_database_attributes(conn, target_db=clone_db, template_db=tmpl_db)

            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        d.datname,
                        ARRAY(
                            SELECT
                                pg_catalog.pg_get_userbyid(a.grantor) || ':' ||
                                CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.pg_get_userbyid(a.grantee) END
                                || ':' || a.privilege_type || ':' || a.is_grantable::text
                            FROM pg_catalog.aclexplode(d.datacl) AS a
                            ORDER BY 1
                        ) AS acl_entries,
                        ARRAY(
                            SELECT
                                CASE WHEN s.setrole = 0 THEN '' ELSE pg_catalog.pg_get_userbyid(s.setrole) END
                                || ':' || array_to_string(s.setconfig, ',')
                            FROM pg_catalog.pg_db_role_setting AS s
                            WHERE s.setdatabase = d.oid
                            ORDER BY 1
                        ) AS role_settings
                    FROM pg_catalog.pg_database AS d
                    WHERE d.datname IN (%s, %s)
                    """,
                    (tmpl_db, clone_db),
                )
                by_name = {str(row[0]): (row[1], row[2]) for row in cur.fetchall()}

            assert by_name[clone_db] == by_name[tmpl_db]
            assert any("statement_timeout=45s" in item for item in by_name[clone_db][1])
            assert not any(":PUBLIC:CONNECT:" in item for item in by_name[clone_db][0])
            assert any(f":{APP_RUNTIME_ROLE}:CONNECT:" in item for item in by_name[clone_db][0])
    finally:
        drop_database_force(platform_admin_url, clone_db)
        drop_database_force(platform_admin_url, tmpl_db)


@pytest.mark.usefixtures("audit_cluster_roles")
def test_replay_template_database_attributes_preserves_list_valued_settings(platform_admin_url: str) -> None:
    """列表型库级参数（search_path 等）按元素原样重放，克隆库与模板库的 setconfig 逐字一致（#224）。"""
    tmpl_db = f"test_attr_list_tmpl_{uuid4().hex[:8]}"
    clone_db = f"test_attr_list_clone_{uuid4().hex[:8]}"
    try:
        with psycopg.connect(to_psycopg_dsn(platform_admin_url), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(tmpl_db)))
                cur.execute(
                    sql.SQL('ALTER DATABASE {} SET search_path TO "$user", public, "Mixed Case, Schema"').format(
                        sql.Identifier(tmpl_db)
                    )
                )
                cur.execute(sql.SQL("ALTER DATABASE {} SET datestyle TO 'ISO, DMY'").format(sql.Identifier(tmpl_db)))
                cur.execute(
                    sql.SQL("ALTER ROLE {} IN DATABASE {} SET search_path TO app, public").format(
                        sql.Identifier(APP_RUNTIME_ROLE),
                        sql.Identifier(tmpl_db),
                    )
                )
                cur.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                        sql.Identifier(clone_db),
                        sql.Identifier(tmpl_db),
                    )
                )

            replay_template_database_attributes(conn, target_db=clone_db, template_db=tmpl_db)

            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        d.datname,
                        CASE WHEN s.setrole = 0 THEN '' ELSE pg_catalog.pg_get_userbyid(s.setrole) END AS role_name,
                        s.setconfig
                    FROM pg_catalog.pg_db_role_setting AS s
                    JOIN pg_catalog.pg_database AS d ON d.oid = s.setdatabase
                    WHERE d.datname IN (%s, %s)
                    """,
                    (tmpl_db, clone_db),
                )
                settings: dict[str, dict[str, list[str]]] = {}
                for datname, role_name, setconfig in cur.fetchall():
                    settings.setdefault(str(datname), {})[str(role_name)] = sorted(setconfig)

            assert settings[clone_db] == settings[tmpl_db]
            assert 'search_path="$user", public, "Mixed Case, Schema"' in settings[clone_db][""]
            assert "search_path=app, public" in settings[clone_db][APP_RUNTIME_ROLE]
    finally:
        drop_database_force(platform_admin_url, clone_db)
        drop_database_force(platform_admin_url, tmpl_db)


def test_session_template_lifecycle_forbids_connections_and_drops_cleanly(platform_admin_url: str) -> None:
    """独立会话 run_id 的模板库创建后关闭连接许可，同会话复用，结束时彻底删除。"""
    run_id = make_session_run_id()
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
    """崩溃残留清理仅删除匹配前缀、匹配本机主机名/哈希且属主进程已退出的模板库，绝不误删存活、异机或外部库。"""
    # 使用每次用例唯一的合成主机名，避免与同实例上并发启动的其他 pytest 会话相互干扰
    probe_host = f"pytest-stale-probe-{uuid4().hex[:8]}.local"
    other_host = f"pytest-stale-other-{uuid4().hex[:8]}.local"

    dead_pid = 999_999_01
    live_pid = os.getpid()
    dead_run_id = make_session_run_id(owner_pid=dead_pid, hostname=probe_host)
    dead_unmarked_run_id = make_session_run_id(owner_pid=dead_pid, hostname=probe_host)
    live_run_id = make_session_run_id(owner_pid=live_pid, hostname=probe_host)
    other_host_run_id = make_session_run_id(owner_pid=dead_pid, hostname=other_host)
    other_host_unmarked_run_id = make_session_run_id(owner_pid=dead_pid, hostname=other_host)

    dead_tmpl = template_database_name("platform", run_id=dead_run_id)
    dead_unmarked_tmpl = template_database_name("tenant", run_id=dead_unmarked_run_id)
    live_tmpl = template_database_name("platform", run_id=live_run_id)
    other_host_tmpl = template_database_name("tenant", run_id=other_host_run_id)
    other_host_unmarked_tmpl = template_database_name("platform", run_id=other_host_unmarked_run_id)
    foreign_similar_db = f"test_tmpl_custom_{uuid4().hex[:8]}"

    all_probe_dbs = [
        dead_tmpl,
        dead_unmarked_tmpl,
        live_tmpl,
        other_host_tmpl,
        other_host_unmarked_tmpl,
        foreign_similar_db,
    ]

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
                        "hostname": probe_host,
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
                        "hostname": probe_host,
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
                        "hostname": other_host,
                    }
                ),
            )

        dropped = cleanup_stale_template_databases(
            platform_admin_url,
            is_pid_alive=lambda pid: pid != dead_pid,
            current_hostname=probe_host,
        )
        assert dead_tmpl in dropped
        assert dead_unmarked_tmpl in dropped
        assert live_tmpl not in dropped
        assert other_host_tmpl not in dropped
        assert other_host_unmarked_tmpl not in dropped
        assert foreign_similar_db not in dropped

        assert lookup_database_and_comment(platform_admin_url, dead_tmpl)[0] is False
        assert lookup_database_and_comment(platform_admin_url, dead_unmarked_tmpl)[0] is False
        assert lookup_database_and_comment(platform_admin_url, live_tmpl)[0] is True
        assert lookup_database_and_comment(platform_admin_url, other_host_tmpl)[0] is True
        assert lookup_database_and_comment(platform_admin_url, other_host_unmarked_tmpl)[0] is True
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
    """xdist 自定义调度器将共用集群级固定资源的 5 个文件归入串行分组，拒绝不支持的 --dist 模式。"""
    sched = _GroupedLoadScheduling.__new__(_GroupedLoadScheduling)
    assert sched._split_scope("tests/db/test_dev_env.py::test_a") == "pg_dev_env_seed_tenants"
    assert sched._split_scope("tests/db/test_dev_env.py::test_b") == "pg_dev_env_seed_tenants"
    assert (
        sched._split_scope(
            "tests/api/test_scope_isolation_and_egress_regressions.py::"
            "test_m03_restore_staging_namespace_isolation_protects_acme_restoring_tenant"
        )
        == "pg_ops_lock"
    )
    assert sched._split_scope("tests/db/test_ops_maintenance_backup_restore_drills.py::test_b1") == "pg_ops_lock"
    assert sched._split_scope("tests/db/test_ops_upgrade_restore_backup_regressions.py::test_m22") == "pg_ops_lock"
    assert sched._split_scope("tests/test_e2e_db_script.py::test_b2") == "pg_e2e_db_prefix"
    assert (
        sched._split_scope("tests/api/test_users_read.py::test_list_employees")
        == "tests/api/test_users_read.py::test_list_employees"
    )

    class _FakeConfig:
        def __init__(self, dist: str) -> None:
            self._values: dict[str, object] = {
                "dist": dist,
                "tx": ["popen"],
                "maxschedchunk": None,
            }

        def getvalue(self, name: str) -> object:
            return self._values[name]

    class _FakeLog:
        def __getattr__(self, _name: str) -> object:
            return lambda *_args, **_kwargs: None

    built = pytest_xdist_make_scheduler(cast(pytest.Config, _FakeConfig("load")), cast("Producer", _FakeLog()))
    assert isinstance(built, _GroupedLoadScheduling)

    for bad_dist in ("loadgroup", "loadfile", "loadscope", "worksteal"):
        with pytest.raises(pytest.UsageError, match=f"--dist={bad_dist}"):
            pytest_xdist_make_scheduler(cast(pytest.Config, _FakeConfig(bad_dist)), cast("Producer", _FakeLog()))


def _is_ops_lock_symbol(name: str) -> bool:
    return (
        name.startswith("run_tenant_restore")
        or name.startswith("run_maintenance_")
        or name
        in {
            "run_daily_backup",
            "run_rollback_platform",
            "acquire_platform_ops_lock",
            "is_platform_ops_lock_free",
            "PG_OPS_LOCK_KEY",
        }
    )


# 间接占用运维锁的入口：每日备份服务与周期任务（内部调用 run_daily_backup）
_OPS_LOCK_INDIRECT_SYMBOLS: Final[frozenset[str]] = frozenset(
    {"run_daily_backup_service", "run_ops_daily_backup_task", "OPS_DAILY_BACKUP_TASK_NAME", "OPS_DAILY_BACKUP_CONTRACT"}
)
_OPS_LOCK_TASK_NAMES: Final[frozenset[str]] = frozenset({"ops.daily_backup"})
# 运维锁原语（app/tenancy/backup.py）：代码路径引用其一即视为进入或探测 PG_OPS_LOCK_KEY
_OPS_LOCK_PRIMITIVES: Final[frozenset[str]] = frozenset(
    {"acquire_platform_ops_lock", "is_platform_ops_lock_free", "PG_OPS_LOCK_KEY"}
)
# 当前 app.cli 中持锁的子命令（签定快照）：推导结果与之不一致时失败，迫使新增或移除持锁子命令时显式复核
_SIGNED_OPS_LOCK_CLI_COMMANDS: Final[frozenset[tuple[str, ...]]] = frozenset(
    {
        ("maintenance", "preflight"),
        ("maintenance", "upgrade"),
        ("maintenance", "rollback-platform"),
        ("ops", "backup", "run"),
        ("tenants", "restore"),
        ("tenants", "restore-cleanup"),
    }
)

# 推导（`_derive_ops_lock_cli_commands`）已覆盖：模块全局与函数内局部 import、以模块/类为根的多级属性链、
# `getattr(模块或类, "字面量")`、`importlib.import_module("字面量")`、partial、容器型处理函数注册表、
# app 内类及其实例（按全部方法展开），以及分支内的普通选项条件（不收窄、归属外层子命令）。
# 对 app 内模块或类的非字面量 getattr / 动态导入、找不到分发分支的子命令、无法读取源码或导入的模块一律直接报错。
# 已知仍无法静态识别的写法：推导不到时推导结果不变，签定快照测试也不会提醒，需要在评审时人工复核：
# - 只经运行期值到达的可调用对象：函数参数、回调、实例属性（如 `self._runner()`），且其所属类从未在调用链上按名称出现；
# - 对无法解析的对象做动态分发（如 `getattr(self, name)`），以及 exec / eval；
# - 嵌套超过两层的容器注册表；
# - 测试文件一侧：运行期拼接的 argv，或把 argv 字面量写在另一个模块的辅助函数里（如 `run_cli("tenants", "restore")`）。
type _CliLeaf = tuple[tuple[str, str], ...]


def _cli_leaves(parser: argparse.ArgumentParser) -> dict[_CliLeaf, int]:
    """枚举 argparse 子命令树的全部叶子：((dest, 子命令名), …) → 判别层下标（最后一个有多个候选的子命令层）。"""
    leaves: dict[_CliLeaf, int] = {}

    def walk(current: argparse.ArgumentParser, prefix: _CliLeaf, discriminator: int) -> None:
        sub_actions = [a for a in current._actions if isinstance(a, argparse._SubParsersAction)]
        if not sub_actions:
            leaves[prefix] = discriminator
            return
        assert len(sub_actions) == 1, f"子命令层只应有一个 subparsers：{prefix!r}"
        action = sub_actions[0]
        choices = cast("dict[str, argparse.ArgumentParser]", action.choices)
        for name, child in choices.items():
            level = len(prefix) if len(choices) > 1 else discriminator
            walk(child, (*prefix, (str(action.dest), name)), level)

    walk(parser, (), -1)
    return leaves


def _args_equalities(test: ast.expr, subcommand_dests: frozenset[str]) -> frozenset[tuple[str, str]]:
    """提取条件中 `args.<子命令层 dest> == "<子命令>"`（含 and 连接）的等值约束。

    只有 argparse 子命令层的 dest 收窄分支；普通选项（如 `args.mode == "full"`）与其他条件不收窄，
    其分支内的引用仍归属外层子命令，宁可多报也不会因约束对不上任何叶子而漏报。
    """
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return frozenset().union(*(_args_equalities(value, subcommand_dests) for value in test.values))
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and isinstance(test.left, ast.Attribute)
        and isinstance(test.left.value, ast.Name)
        and test.left.value.id == "args"
        and test.left.attr in subcommand_dests
        and isinstance(test.comparators[0], ast.Constant)
        and isinstance(test.comparators[0].value, str)
    ):
        return frozenset({(test.left.attr, test.comparators[0].value)})
    return frozenset()


def _function_ast(fn: object) -> ast.AST:
    source = inspect.getsource(cast("Callable[..., object]", fn))
    return ast.parse(textwrap.dedent(source))


def _function_namespace(fn: object, tree: ast.AST) -> dict[str, object]:
    """函数的名称解析表：模块全局名称，叠加函数体内（含嵌套函数）局部 import 绑定的名称。

    局部导入不分作用域地并入（偏向多报）；无法导入或 `import *` 直接报错，不静默跳过。
    """
    namespace = dict(cast("dict[str, object]", getattr(fn, "__globals__", {})))
    module = sys.modules.get(getattr(fn, "__module__", "") or "")
    package = getattr(module, "__package__", None)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported = importlib.import_module(alias.name)
                if alias.asname:
                    namespace[alias.asname] = imported
                else:
                    top = alias.name.partition(".")[0]
                    namespace[top] = importlib.import_module(top)
        elif isinstance(node, ast.ImportFrom):
            base = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
            source_module = importlib.import_module(base)
            for alias in node.names:
                assert alias.name != "*", f"{fn!r} 中的 `from {base} import *` 无法静态解析"
                if hasattr(source_module, alias.name):
                    namespace[alias.asname or alias.name] = getattr(source_module, alias.name)
                else:
                    namespace[alias.asname or alias.name] = importlib.import_module(f"{base}.{alias.name}")
    return namespace


def _is_app_object(obj: object) -> bool:
    name = obj.__name__ if isinstance(obj, types.ModuleType) else getattr(obj, "__module__", None) or ""
    return name == "app" or name.startswith("app.")


def _resolve_expr(node: ast.AST, namespace: dict[str, object]) -> object | None:
    resolved = _resolve_reference(node, namespace)
    return None if resolved is None else resolved[1]


def _resolve_reference(node: ast.AST, namespace: dict[str, object]) -> tuple[str, object] | None:
    """把引用解析为（名称，对象）。

    支持名称、以模块/类为根的多级属性链、`getattr(对象, "常量")` 与 `importlib.import_module("常量")`。

    无法静态解析的普通引用（局部变量、实例属性等）返回 None；但对 app 内模块或类的动态分发
    （`getattr` 的属性名、`import_module` / `__import__` 的模块名不是字面量）直接报错，不静默放过。
    """
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        return node.id, namespace.get(node.id, builtins.__dict__.get(node.id))
    if isinstance(node, ast.Attribute):
        attrs: list[str] = []
        root: ast.AST = node
        while isinstance(root, ast.Attribute):
            attrs.append(root.attr)
            root = root.value
        obj = namespace.get(root.id) if isinstance(root, ast.Name) else _resolve_expr(root, namespace)
        for attr in reversed(attrs):
            if not (isinstance(obj, types.ModuleType) or inspect.isclass(obj)):
                return None
            obj = getattr(obj, attr, None)
        return attrs[0], obj
    if isinstance(node, ast.Call) and node.args:
        func = _resolve_expr(node.func, namespace)
        name_arg = node.args[0]
        if func is getattr and len(node.args) >= 2:
            owner = _resolve_expr(name_arg, namespace)
            if owner is None or not _is_app_object(owner):
                return None
            attr_arg = node.args[1]
            if not (isinstance(attr_arg, ast.Constant) and isinstance(attr_arg.value, str)):
                raise AssertionError(
                    f"对 app 内对象 {owner!r} 的 getattr 属性名不是字面量，无法静态解析：{ast.unparse(node)}"
                )
            return attr_arg.value, getattr(owner, attr_arg.value, None)
        if func is importlib.import_module or func is builtins.__import__:
            if isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str):
                if not (name_arg.value == "app" or name_arg.value.startswith("app.")):
                    return None
                return name_arg.value, importlib.import_module(name_arg.value)
            raise AssertionError(f"动态导入的模块名不是字面量，无法静态解析：{ast.unparse(node)}")
    return None


def _app_callables(obj: object, _depth: int = 0) -> list[object]:
    """返回引用对象背后可继续追踪的 app 内函数。

    类按其全部方法展开，app 内类的实例按其类展开（方法调用经属性访问，静态无法精确到单个方法）；
    `functools.partial` 展开为其目标函数；dict / list / tuple / set 容器（如处理函数注册表）展开为其元素。
    """
    if isinstance(obj, functools.partial):
        return _app_callables(obj.func, _depth)
    if isinstance(obj, dict | list | tuple | set | frozenset) and _depth < 2:
        values = obj.values() if isinstance(obj, dict) else obj
        return [fn for value in list(values) for fn in _app_callables(value, _depth + 1)]
    if isinstance(obj, types.ModuleType):
        return []
    if inspect.isfunction(obj) or inspect.ismethod(obj):
        function = getattr(obj, "__func__", obj)
        if not _is_app_object(function):
            return []
        members: list[object] = [function]
    else:
        cls = obj if inspect.isclass(obj) else type(obj)
        if not _is_app_object(cls):
            return []
        members = [
            member.fget if isinstance(member, property) else getattr(member, "__func__", member)
            for klass in cls.__mro__
            if _is_app_object(klass)
            for member in vars(klass).values()
        ]
    return [
        inspect.unwrap(member)
        for member in members
        if inspect.isfunction(member) and inspect.unwrap(member).__code__.co_filename.endswith(".py")
    ]


@functools.cache
def _direct_references(fn: object) -> tuple[bool, tuple[object, ...]]:
    """函数体是否直接引用运维锁原语，以及它引用的 app 内函数（名称按 `_function_namespace` 解析）。"""
    tree = _function_ast(fn)
    namespace = _function_namespace(fn, tree)
    hits_lock = False
    callees: list[object] = []
    for node in ast.walk(tree):
        resolved = _resolve_reference(node, namespace)
        if resolved is None:
            continue
        name, target = resolved
        hits_lock = hits_lock or name in _OPS_LOCK_PRIMITIVES
        callees.extend(_app_callables(target))
    return hits_lock, tuple(callees)


def _reaches_ops_lock(fn: object) -> bool:
    """沿函数引用图判断 app 内函数是否可达运维锁原语；引用即视为可能调用，偏向多报。

    覆盖范围与已知限制见 `_CliLeaf` 上方注释。
    """
    pending, seen = [fn], set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        hits_lock, callees = _direct_references(current)
        if hits_lock:
            return True
        pending.extend(callees)
    return False


def _derive_ops_lock_cli_commands(
    parser: argparse.ArgumentParser, entry: Callable[..., object]
) -> frozenset[tuple[str, ...]]:
    """从 CLI 自身推导持有平台运维锁的子命令，而不是手抄清单。

    1. 由 argparse 树枚举全部叶子子命令；
    2. 从入口函数起内联分析同模块的分发函数，按 `args.<dest> == "<子命令>"` 条件记录每处引用所处的分支上下文；
    3. 引用到运维锁原语、或引用的 app 内函数沿调用图可达运维锁原语时，该分支上下文覆盖的叶子视为持锁。
    任何叶子找不到自己的分发分支时直接报错（分发写法变化导致推导失效时不允许静默放过）。
    """
    leaves = _cli_leaves(parser)
    subcommand_dests = frozenset(dest for leaf in leaves for dest, _name in leaf)
    entry_module = entry.__module__
    branch_contexts: set[frozenset[tuple[str, str]]] = set()
    lock_contexts: set[frozenset[tuple[str, str]]] = set()
    inlined: set[tuple[object, frozenset[tuple[str, str]]]] = set()

    def visit(node: ast.AST, ctx: frozenset[tuple[str, str]], namespace: dict[str, object]) -> None:
        if isinstance(node, ast.If):
            visit(node.test, ctx, namespace)
            for stmt in node.body:
                visit(stmt, ctx | _args_equalities(node.test, subcommand_dests), namespace)
            for stmt in node.orelse:
                visit(stmt, ctx, namespace)
            return
        resolved = _resolve_reference(node, namespace)
        if resolved is not None:
            branch_contexts.add(ctx)
            name, target = resolved
            if name in _OPS_LOCK_PRIMITIVES:
                lock_contexts.add(ctx)
            if inspect.isfunction(target) and target.__module__ == entry_module:
                inline(inspect.unwrap(target), ctx)
            elif any(_reaches_ops_lock(callee) for callee in _app_callables(target)):
                lock_contexts.add(ctx)
        for child in ast.iter_child_nodes(node):
            visit(child, ctx, namespace)

    def inline(fn: object, ctx: frozenset[tuple[str, str]]) -> None:
        if (fn, ctx) in inlined:
            return
        inlined.add((fn, ctx))
        tree = _function_ast(fn)
        visit(tree, ctx, _function_namespace(fn, tree))

    inline(inspect.unwrap(entry), frozenset())

    undispatched = [
        " ".join(name for _dest, name in leaf)
        for leaf, level in leaves.items()
        if not any(ctx and ctx <= frozenset(leaf) and (level < 0 or leaf[level] in ctx) for ctx in branch_contexts)
    ]
    assert not undispatched, f"未能在 {entry_module} 的分发代码中定位以下子命令的分支：{sorted(undispatched)!r}"
    return frozenset(
        tuple(name for _dest, name in leaf) for leaf in leaves if any(ctx <= frozenset(leaf) for ctx in lock_contexts)
    )


@functools.cache
def _ops_lock_cli_commands() -> frozenset[tuple[str, ...]]:
    return _derive_ops_lock_cli_commands(app_cli.build_parser(), app_cli.main)


def _references_app_cli(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "app.cli":
            return True
        if isinstance(node, ast.ImportFrom) and node.module == "app" and any(a.name == "cli" for a in node.names):
            return True
        if isinstance(node, ast.Import) and any(alias.name == "app.cli" for alias in node.names):
            return True
        if isinstance(node, ast.Constant) and node.value == "app.cli":
            return True
    return False


def _string_sequences(tree: ast.AST) -> Iterator[list[str | None]]:
    """枚举列表/元组字面量与调用位置参数中的元素序列（非字符串常量记为 None），用于匹配 CLI 子命令路径。"""
    for node in ast.walk(tree):
        elements: list[ast.expr] | None = None
        if isinstance(node, ast.List | ast.Tuple):
            elements = list(node.elts)
        elif isinstance(node, ast.Call):
            elements = list(node.args)
        if elements is None:
            continue
        yield [elt.value if isinstance(elt, ast.Constant) and isinstance(elt.value, str) else None for elt in elements]


def _find_ops_lock_symbols_in_file(path: Path) -> set[str]:
    """静态识别测试文件中进入平台运维互斥锁（PG_OPS_LOCK_KEY）的入口。

    覆盖范围：直接调用运维锁函数/常量；每日备份服务入口与 ops.daily_backup 周期任务；
    经 app.cli 的 cli_main(argv) 或 `python -m app.cli` 子进程执行的持锁子命令（由 `_ops_lock_cli_commands`
    从 app.cli 推导，argv 须以字面量写出，运行期拼接的命令无法静态识别）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and (_is_ops_lock_symbol(node.id) or node.id in _OPS_LOCK_INDIRECT_SYMBOLS):
            found.add(node.id)
        elif isinstance(node, ast.Attribute) and (
            _is_ops_lock_symbol(node.attr) or node.attr in _OPS_LOCK_INDIRECT_SYMBOLS
        ):
            found.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if _is_ops_lock_symbol(alias.name) or alias.name in _OPS_LOCK_INDIRECT_SYMBOLS:
                    found.add(alias.name)
        elif isinstance(node, ast.Constant) and node.value in _OPS_LOCK_TASK_NAMES:
            found.add(str(node.value))
    if _references_app_cli(tree):
        commands = _ops_lock_cli_commands()
        for seq in _string_sequences(tree):
            for start in range(len(seq)):
                for command in commands:
                    if tuple(seq[start : start + len(command)]) == command:
                        found.add("app.cli " + " ".join(command))
    return found


def test_all_ops_lock_callers_are_in_pg_ops_lock_group() -> None:
    """守护测试：扫描 tests/ 下所有调用平台运维互斥锁链路的文件，确保全部归入 pg_ops_lock 串行分组。"""
    backend_dir = Path(__file__).resolve().parents[2]
    tests_dir = backend_dir / "tests"

    # 校验分组表中配置的每个文件均真实存在
    for rel_path in _SERIAL_TEST_FILE_GROUPS:
        assert (backend_dir / rel_path).is_file(), f"_SERIAL_TEST_FILE_GROUPS 中的文件不存在：{rel_path}"

    discovered: dict[str, set[str]] = {}
    for py_file in sorted(tests_dir.rglob("*.py")):
        rel = py_file.relative_to(backend_dir).as_posix()
        # 分组表所在的 conftest 与本守护测试自身（扫描器常量与自检样例）不属于运维锁调用方
        if rel in {"tests/conftest.py", "tests/db/test_pg_templates.py"}:
            continue
        symbols = _find_ops_lock_symbols_in_file(py_file)
        if symbols:
            discovered[rel] = symbols

    assert discovered, "未能扫描到任何运维锁调用方，请检查 AST 扫描逻辑"
    missing = {
        rel: sorted(syms) for rel, syms in discovered.items() if _SERIAL_TEST_FILE_GROUPS.get(rel) != "pg_ops_lock"
    }
    assert not missing, f"以下测试文件调用了占用 PG_OPS_LOCK_KEY 的运维入口但未归入 pg_ops_lock 分组：{missing!r}"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from app.modules.ops.service import run_daily_backup_service\n", {"run_daily_backup_service"}),
        ("from app.tasks.ops import run_ops_daily_backup_task\n", {"run_ops_daily_backup_task"}),
        ('app.defer("ops.daily_backup")\n', {"ops.daily_backup"}),
        (
            'from app.cli import main as cli_main\ncli_main(["maintenance", "upgrade", "--run", "r1"])\n',
            {"app.cli maintenance upgrade"},
        ),
        (
            'import sys, subprocess\nsubprocess.run([sys.executable, "-m", "app.cli", "ops", "backup", "run"])\n',
            {"app.cli ops backup run"},
        ),
        (
            'from app.cli import main as cli_main\ncli_main(["tenants", "restore", "--tenant", "alpha"])\n',
            {"app.cli tenants restore"},
        ),
        (
            'from app.cli import main as cli_main\ncli_main(["tenants", "restore-cleanup", "--run", "r1"])\n',
            {"app.cli tenants restore-cleanup"},
        ),
        ('from app import cli\ncli.main(["tenants", "restore", "--tenant", "alpha"])\n', {"app.cli tenants restore"}),
        # 非运维锁命令与普通状态字符串不得误判
        ('from app.cli import main as cli_main\ncli_main(["tenants", "migrate"])\n', set()),
        ('STATUSES = ["ready", "maintenance", "disabled"]\n', set()),
        ('x = ["maintenance", "upgrade"]\n', set()),
    ],
)
def test_ops_lock_scanner_detects_indirect_entry_points(tmp_path: Path, source: str, expected: set[str]) -> None:
    """守护扫描器自检：覆盖 app.cli 运维锁命令、每日备份服务入口与 ops.daily_backup 任务等间接路径（#224）。"""
    probe = tmp_path / "probe.py"
    probe.write_text(source, encoding="utf-8")
    assert _find_ops_lock_symbols_in_file(probe) == expected


def test_ops_lock_cli_commands_are_derived_from_app_cli() -> None:
    """推导出的持锁子命令须与签定快照一致：新增持锁子命令会被扫描器自动覆盖，同时在此显式失败提醒复核。"""
    derived = _ops_lock_cli_commands()
    assert derived == _SIGNED_OPS_LOCK_CLI_COMMANDS, (
        f"app.cli 持锁子命令发生变化：新增 {sorted(derived - _SIGNED_OPS_LOCK_CLI_COMMANDS)!r}，"
        f"移除 {sorted(_SIGNED_OPS_LOCK_CLI_COMMANDS - derived)!r}；请核对后更新签定快照与 pg_ops_lock 分组"
    )


_PROBE_CLI_SOURCE: Final[str] = """
import argparse

from app.modules.ops.restore import run_tenant_restore_cleanup
from app.tenancy.backup import acquire_platform_ops_lock


def build_parser():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    widgets = sub.add_parser("widgets").add_subparsers(dest="widgets_command")
    widgets.add_parser("list")
    widgets.add_parser("purge")
    widgets.add_parser("lock")
    return parser


async def _dispatch(args):
    if args.command == "widgets":
        if args.widgets_command == "list":
            return print("list")
        if args.widgets_command == "purge":
            return await run_tenant_restore_cleanup()
        if args.widgets_command == "lock":
            async with acquire_platform_ops_lock(""):
                return 0
    return 1


def main(argv=None):
    return _dispatch(build_parser().parse_args(argv))
"""


def _load_probe_cli(tmp_path: Path, name: str, source: str) -> types.ModuleType:
    path = tmp_path / f"{name}.py"
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ops_lock_cli_derivation_catches_new_subcommands(tmp_path: Path) -> None:
    """推导自检：模拟新增的持锁子命令（直接持锁或经 app 内函数间接持锁）必被识别，不持锁的不误报。"""
    probe = _load_probe_cli(tmp_path, "ops_lock_probe_cli", _PROBE_CLI_SOURCE)
    assert _derive_ops_lock_cli_commands(probe.build_parser(), probe.main) == {
        ("widgets", "purge"),
        ("widgets", "lock"),
    }

    # 分发分支无法定位的子命令直接报错，而不是当作不持锁
    orphan_source = _PROBE_CLI_SOURCE.replace(
        'widgets.add_parser("lock")', 'widgets.add_parser("lock")\n    widgets.add_parser("x")'
    )
    orphan = _load_probe_cli(tmp_path, "ops_lock_orphan_cli", orphan_source)
    with pytest.raises(AssertionError, match="widgets x"):
        _derive_ops_lock_cli_commands(orphan.build_parser(), orphan.main)


_GAP_PROBE_HELPER_SOURCE: Final[str] = """
from app.modules.ops.restore import run_tenant_restore_cleanup


async def run_via_local_import():
    from app.modules.ops import restore

    return await restore.run_tenant_restore(tenant_code="alpha")


HANDLERS = {"purge": run_tenant_restore_cleanup}
"""

_GAP_PROBE_CLI_TEMPLATE: Final[str] = """
import argparse
import importlib

import app
import app.modules.ops.restore
from app.modules.ops import restore as restore_module
import app._ops_lock_probe_helper as helper


def build_parser():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    widgets = sub.add_parser("widgets").add_subparsers(dest="widgets_command")
    widgets.add_parser("list")
    target = widgets.add_parser("target")
    target.add_argument("--mode", default="quick")
    return parser


async def _dispatch(args):
    if args.command == "widgets":
        if args.widgets_command == "list":
            return print("list")
        if args.widgets_command == "target":
{body}
    return 1


def main(argv=None):
    return _dispatch(build_parser().parse_args(argv))
"""


@pytest.fixture
def gap_probe_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """登记一个临时的 app 内模块，模拟被分发分支调用的 app 内辅助函数与处理函数注册表。"""
    helper = _load_probe_cli(tmp_path, "app._ops_lock_probe_helper", _GAP_PROBE_HELPER_SOURCE)
    monkeypatch.setitem(sys.modules, "app._ops_lock_probe_helper", helper)


@pytest.mark.usefixtures("gap_probe_helper")
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            "from app.modules.ops.restore import run_tenant_restore_cleanup as cleanup\nreturn await cleanup()",
            id="dispatch-local-import",
        ),
        pytest.param("return await helper.run_via_local_import()", id="app-helper-local-import"),
        pytest.param(
            'if args.mode == "full":\n    return await restore_module.run_tenant_restore_cleanup()\nreturn 0',
            id="option-level-equality",
        ),
        pytest.param("return await app.modules.ops.restore.run_tenant_restore_cleanup()", id="dotted-module-path"),
        pytest.param('return await getattr(restore_module, "run_tenant_restore_cleanup")()', id="getattr-literal"),
        pytest.param(
            'return await importlib.import_module("app.modules.ops.restore").run_tenant_restore_cleanup()',
            id="import-module-literal",
        ),
        pytest.param('return await helper.HANDLERS["purge"]()', id="handler-registry"),
    ],
)
def test_ops_lock_cli_derivation_resolves_indirect_constructs(tmp_path: Path, body: str) -> None:
    """推导自检（#233 复审建议 1）：局部导入、选项级条件、多级模块路径、getattr 与注册表分发都要识别为持锁。"""
    source = _GAP_PROBE_CLI_TEMPLATE.format(body=textwrap.indent(body, " " * 12))
    probe = _load_probe_cli(tmp_path, f"ops_lock_gap_cli_{uuid4().hex[:8]}", source)
    assert _derive_ops_lock_cli_commands(probe.build_parser(), probe.main) == {("widgets", "target")}


@pytest.mark.usefixtures("gap_probe_helper")
@pytest.mark.parametrize(
    ("body", "message"),
    [
        pytest.param(
            'name = "run_tenant_restore_cleanup"\nreturn await getattr(restore_module, name)()',
            "getattr 属性名不是字面量",
            id="getattr-dynamic",
        ),
        pytest.param(
            'name = "app.modules.ops.restore"\nreturn await importlib.import_module(name).run_tenant_restore_cleanup()',
            "动态导入的模块名不是字面量",
            id="import-module-dynamic",
        ),
    ],
)
def test_ops_lock_cli_derivation_rejects_unresolvable_dispatch(tmp_path: Path, body: str, message: str) -> None:
    """推导自检：对 app 内模块的动态分发无法静态解析时直接报错，而不是当作不持锁。"""
    source = _GAP_PROBE_CLI_TEMPLATE.format(body=textwrap.indent(body, " " * 12))
    probe = _load_probe_cli(tmp_path, f"ops_lock_gap_cli_{uuid4().hex[:8]}", source)
    with pytest.raises(AssertionError, match=message):
        _derive_ops_lock_cli_commands(probe.build_parser(), probe.main)
