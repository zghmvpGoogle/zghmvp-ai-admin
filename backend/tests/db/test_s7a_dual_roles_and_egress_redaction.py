"""S7A-P1 核心安全网测试（A1 双账号授权遍历 pg_class、A2 出网同源、A3 共享脱敏向量、A5 健康与告警状态机）。"""

import asyncio
import json
import logging
import secrets
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sentry_sdk.types import Event, SpanJSON
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.ai.egress import scrub_pii_text
from app.ai.providers import approved_egress_hosts
from app.cli import main as cli_main
from app.core.config_store import ConfigStore, bind_config_store
from app.core.error_monitoring import scrub_sentry_breadcrumb, scrub_sentry_event, scrub_sentry_span
from app.core.logging import JsonLogFormatter
from app.core.redaction import REDACTED_VALUE, redact_mapping, redact_text, redact_url
from app.core.secret_box import SecretBox
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import AuditAction, PlatformAuditLog
from app.db.platform.notifications import PlatformNotification
from app.db.platform.ops import OpsAlert
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import create_app
from app.modules.ops.service import run_health_sweep
from app.ops.egress_render import sync_egress_artifacts
from app.ops.health import ComponentHealthStatus, run_health_checks
from app.tenancy.migration_engine import bind_migration_database_url
from tests.conftest import (
    TEST_CONFIG_ENCRYPTION_KEY,
    temporary_platform_database,
    temporary_tenant_database,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
VECTORS_PATH = REPO_ROOT / "docs" / "agents" / "redaction-vectors.json"


# ---------------------------------------------------------------------------
# A1：双账号最小权限安全网（遍历平台库与租户库 pg_class 全部表）
# ---------------------------------------------------------------------------


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _create_ephemeral_runtime_role(admin_engine: AsyncEngine) -> tuple[str, str]:
    role_name = f"zghmvp_app_test_{uuid4().hex[:10]}"
    role_pw = f"Rt_{uuid4().hex}"
    async with admin_engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(
            text(
                f"CREATE ROLE {_quote_ident(role_name)} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '{role_pw}'"
            )
        )
        await conn.execute(text(f"GRANT zghmvp_app_runtime TO {_quote_ident(role_name)}"))
    return role_name, role_pw


async def _drop_ephemeral_role(admin_engine: AsyncEngine, role_name: str) -> None:
    async with admin_engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(text(f"DROP ROLE IF EXISTS {_quote_ident(role_name)}"))


def test_a1_runtime_role_least_privilege_across_platform_and_tenant_pg_class(
    platform_admin_url: str,
) -> None:
    """A1：运行账号不能 DDL / 改审计 / 建库，且对平台库与租户库 pg_class 全部非审计表拥有完整 DML 权限。"""

    async def _run() -> None:
        admin_engine = create_async_engine(platform_admin_url, poolclass=NullPool)
        role_name, role_pw = await _create_ephemeral_runtime_role(admin_engine)

        try:
            with (
                temporary_platform_database(platform_admin_url, use_template=False) as (_plat_db, plat_url),
                temporary_tenant_database(platform_admin_url, use_template=False) as (_ten_db, ten_url),
            ):
                # 收紧 public 建表权，还原生产 initdb/10-roles.sh 边界
                for db_url in (plat_url, ten_url):
                    eng = create_async_engine(db_url, poolclass=NullPool)
                    try:
                        async with eng.begin() as conn:
                            await conn.execute(text("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
                    finally:
                        await eng.dispose()

                for tree_label, db_url, audit_prefix in (
                    ("platform", plat_url, "platform_audit_logs"),
                    ("tenant", ten_url, "tenant_audit_events"),
                ):
                    runtime_url = (
                        make_url(db_url).set(username=role_name, password=role_pw).render_as_string(hide_password=False)
                    )
                    rt_engine = create_async_engine(runtime_url, poolclass=NullPool)
                    try:
                        async with rt_engine.connect() as conn:
                            # 1. 遍历 public 下所有真实表（普通表与分区父表），核对权限矩阵
                            rows = (
                                await conn.execute(
                                    text(
                                        """
                                        SELECT
                                            c.relname,
                                            has_table_privilege(current_user, c.oid, 'SELECT') AS can_select,
                                            has_table_privilege(current_user, c.oid, 'INSERT') AS can_insert,
                                            has_table_privilege(current_user, c.oid, 'UPDATE') AS can_update,
                                            has_table_privilege(current_user, c.oid, 'DELETE') AS can_delete,
                                            has_table_privilege(current_user, c.oid, 'TRUNCATE') AS can_truncate
                                        FROM pg_class AS c
                                        JOIN pg_namespace AS n ON n.oid = c.relnamespace
                                        WHERE n.nspname = 'public'
                                          AND c.relkind IN ('r', 'p')
                                        ORDER BY c.relname
                                        """
                                    )
                                )
                            ).all()
                            assert len(rows) > 0, f"{tree_label} 库表清单为空"

                            for row in rows:
                                tbl = str(row.relname)
                                if tbl == "alembic_version":
                                    assert row.can_select is True, f"{tree_label}.{tbl} 运行角色需可读"
                                    assert row.can_update is False, f"{tree_label}.{tbl} 运行角色不得可改"
                                    assert row.can_delete is False, f"{tree_label}.{tbl} 运行角色不得可删"
                                elif tbl == audit_prefix or tbl.startswith(f"{audit_prefix}_"):
                                    assert row.can_select is True, f"{tree_label}.{tbl} 审计表需可读"
                                    assert row.can_insert is True, f"{tree_label}.{tbl} 审计表需可追加"
                                    assert row.can_update is False, f"{tree_label}.{tbl} 审计表禁止 UPDATE"
                                    assert row.can_delete is False, f"{tree_label}.{tbl} 审计表禁止 DELETE"
                                    assert row.can_truncate is False, f"{tree_label}.{tbl} 审计表禁止 TRUNCATE"
                                else:
                                    assert row.can_select is True, f"{tree_label}.{tbl} 缺少 SELECT 授权"
                                    assert row.can_insert is True, f"{tree_label}.{tbl} 缺少 INSERT 授权"
                                    assert row.can_update is True, f"{tree_label}.{tbl} 缺少 UPDATE 授权"
                                    assert row.can_delete is True, f"{tree_label}.{tbl} 缺少 DELETE 授权"

                            # 2. 真实执行 DDL 必须全部失败
                            with pytest.raises(ProgrammingError):
                                await conn.execute(text("CREATE TABLE forbidden_ddl_probe (id int)"))
                            await conn.rollback()

                            with pytest.raises(ProgrammingError):
                                await conn.execute(text(f"DELETE FROM {audit_prefix}"))
                            await conn.rollback()

                            with pytest.raises(ProgrammingError):
                                await conn.execute(text(f"TRUNCATE TABLE {audit_prefix}"))
                            await conn.rollback()

                            with pytest.raises(ProgrammingError):
                                await conn.execute(text("ALTER TABLE alembic_version ADD COLUMN bad int"))
                            await conn.rollback()

                        # 3. 禁止 CREATE DATABASE
                        async with rt_engine.connect() as auto_conn:
                            await auto_conn.execution_options(isolation_level="AUTOCOMMIT")
                            with pytest.raises(ProgrammingError):
                                await auto_conn.execute(text(f"CREATE DATABASE forbidden_db_{uuid4().hex[:6]}"))
                    finally:
                        await rt_engine.dispose()
        finally:
            await _drop_ephemeral_role(admin_engine, role_name)
            await admin_engine.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# A2：出网白名单同源渲染与漂移检查
# ---------------------------------------------------------------------------


def test_a2_egress_render_single_source_and_drift_detection(tmp_path: Path) -> None:
    """A2：render-egress --check 与 approved_egress_hosts() 一致，任何漂移立即失败，且 dev_local 永不入列。"""
    prod_hosts = approved_egress_hosts()
    assert "api.deepseek.com" in prod_hosts
    assert "dashscope.aliyuncs.com" in prod_hosts
    assert all("localhost" not in h and "127.0.0.1" not in h for h in prod_hosts)

    # 真实仓库当前应零漂移
    rc_ok = cli_main(["ops", "render-egress", "--check", "--repo-root", str(REPO_ROOT)])
    assert rc_ok == 0

    # 复制到临时目录并人为破坏白名单，--check 必须失败（非 0）
    fake_repo = tmp_path / "repo"
    (fake_repo / "deploy" / "egress").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "deploy" / "compose.yaml", fake_repo / "deploy" / "compose.yaml")
    shutil.copy2(REPO_ROOT / "deploy" / "egress" / "allowlist.conf", fake_repo / "deploy" / "egress" / "allowlist.conf")

    assert sync_egress_artifacts(fake_repo, check_only=True).in_sync is True

    # 模拟修改了核准供应商但未重生成
    drifted = sync_egress_artifacts(fake_repo, check_only=True, hosts=(*prod_hosts, "api.new-provider.example"))
    assert drifted.in_sync is False
    assert drifted.allowlist_in_sync is False
    assert drifted.compose_in_sync is False

    # 手工篡改 allowlist.conf 后 CLI --check 返回 1
    (fake_repo / "deploy" / "egress" / "allowlist.conf").write_text("# drifted\n", encoding="utf-8")
    assert cli_main(["ops", "render-egress", "--check", "--repo-root", str(fake_repo)]) == 1
    # 重新渲染后恢复一致
    assert cli_main(["ops", "render-egress", "--repo-root", str(fake_repo)]) == 0
    assert cli_main(["ops", "render-egress", "--check", "--repo-root", str(fake_repo)]) == 0


# ---------------------------------------------------------------------------
# A3：共享脱敏测试向量覆盖日志、后端 Sentry 与 AI 外发三处后端出口
# ---------------------------------------------------------------------------


def test_a3_shared_redaction_vectors_across_log_sentry_and_ai_egress() -> None:
    """A3：同一组 redaction-vectors.json 在日志、后端 Sentry 与 AI 外发三处输出一致且零原文残留。"""
    vectors = json.loads(VECTORS_PATH.read_text(encoding="utf-8"))
    formatter = JsonLogFormatter()

    for case in vectors["text_cases"]:
        raw = case["input"]
        expected = case["expected"]
        forbidden = case["forbidden"]

        # 1. 核心 redaction + AI 外发共享同一函数
        assert redact_text(raw) == expected, case["id"]
        assert scrub_pii_text(raw) == expected, case["id"]

        # 2. 结构化 JSON 日志
        record = logging.LogRecord(
            name="test.redaction",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg=raw,
            args=(),
            exc_info=None,
        )
        log_line = formatter.format(record)
        parsed_log = json.loads(log_line)
        assert parsed_log["message"] == expected, case["id"]
        for secret in forbidden:
            assert secret not in log_line, f"log leaked {secret} in {case['id']}"

        # 3. 后端 Sentry before_send / before_breadcrumb / before_send_span
        sentry_event = cast(
            Event,
            {
                "message": raw,
                "exception": {"values": [{"type": "RuntimeError", "value": raw}]},
                "breadcrumbs": {"values": [{"message": raw, "data": {"note": raw}}]},
                "extra": {"detail": raw},
            },
        )
        scrubbed_evt = scrub_sentry_event(sentry_event, {})
        assert scrubbed_evt["message"] == expected
        evt_json = json.dumps(scrubbed_evt, ensure_ascii=False)
        for secret in forbidden:
            assert secret not in evt_json, f"sentry leaked {secret} in {case['id']}"

        crumb = scrub_sentry_breadcrumb({"message": raw, "data": {"note": raw}}, {})
        assert crumb is not None
        assert crumb["message"] == expected

        span_input = cast(
            SpanJSON,
            {
                "span_id": "aabbccddeeff0011",
                "trace_id": "aabbccddeeff0011aabbccddeeff0011",
                "name": raw,
                "status": "ok",
                "is_segment": False,
                "start_timestamp": 0.0,
                "attributes": {"note": raw},
            },
        )
        span = scrub_sentry_span(span_input, {})
        assert span is not None
        span_json = json.dumps(span, ensure_ascii=False)
        for secret in forbidden:
            assert secret not in span_json, f"span leaked {secret} in {case['id']}"

    for ucase in vectors["url_cases"]:
        cleaned_url = redact_url(ucase["input"])
        assert cleaned_url == ucase["expected"], ucase["id"]
        for secret in ucase["forbidden"]:
            assert secret not in cleaned_url

        evt = scrub_sentry_event({"request": {"url": ucase["input"]}}, {})
        assert evt["request"]["url"] == ucase["expected"]

    for mcase in vectors["mapping_cases"]:
        cleaned_map = redact_mapping(mcase["input"])
        for red_key in mcase["expected_redacted_keys"]:
            assert cleaned_map[red_key] == REDACTED_VALUE
        dumped = json.dumps(cleaned_map, ensure_ascii=False)
        for secret in mcase["forbidden"]:
            assert secret not in dumped


# ---------------------------------------------------------------------------
# A5：就绪探针、健康检查登记表、告警状态机与 platform:ops:read 权限矩阵
# ---------------------------------------------------------------------------


async def _seed_account(
    session: AsyncSession,
    *,
    username: str,
    password: str,
    is_platform_admin: bool,
) -> PlatformAccount:
    acc = PlatformAccount(
        username=username,
        display_name=f"用户{username}",
        email=f"{username}@example.com",
        password_hash=hash_password(password),
        status=PlatformAccountStatus.ACTIVE,
        password_change_required=False,
    )
    session.add(acc)
    await session.flush()
    if is_platform_admin:
        session.add(PlatformAdmin(account_id=acc.id, status=PlatformAdminStatus.ENABLED))
        await session.flush()
    return acc


def test_a5_health_ready_zero_leak_and_ops_health_alerts_state_machine(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """A5：getHealthReady 200/503 无细节、告警状态机 6h 去重与恢复通知、platform:ops:read 401/403/200。"""
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    admin_pw = "OpsAdmin#2026!"
    normal_pw = "NormalUser#2026!"

    with temporary_platform_database(platform_admin_url) as (_db_name, platform_url):
        settings = Settings(
            app_env=AppEnv.TEST,
            platform_database_url=SecretStr(platform_url),
            migration_database_url=SecretStr(platform_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(TEST_CONFIG_ENCRYPTION_KEY),
            file_storage_root=files_dir,
            file_delivery_mode=FileDeliveryMode.DIRECT,
            backup_root=backups_dir,
        )

        # 1. 种子两个平台管理员与一个无平台管理权限的普通账号
        async def _seed_users() -> tuple[Any, Any]:
            engine = create_platform_engine(platform_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as sess, sess.begin():
                    a1 = await _seed_account(sess, username="ops_admin_1", password=admin_pw, is_platform_admin=True)
                    a2 = await _seed_account(sess, username="ops_admin_2", password=admin_pw, is_platform_admin=True)
                    await _seed_account(sess, username="ops_plain_user", password=normal_pw, is_platform_admin=False)
                    return a1.id, a2.id
            finally:
                await engine.dispose()

        admin_1_id, admin_2_id = asyncio.run(_seed_users())

        # 2. HTTP 层：getHealthReady 200/503 无内部细节 + getPlatformOpsHealth 401/403/200
        app = create_app(settings=settings)
        with TestClient(app) as client:
            resp_ok = client.get("/api/v1/health/ready")
            assert resp_ok.status_code == 200
            assert resp_ok.json() == {"status": "ok"}

            # 未登录访问平台运行状态 -> 401
            assert client.get("/api/v1/platform/ops/health").status_code == 401

            # 普通无平台管理员权限用户登录 -> 访问平台运行状态返回 403
            login_plain = client.post(
                "/api/v1/session/login",
                json={"login": "ops_plain_user", "password": normal_pw},
            )
            assert login_plain.status_code == 200, login_plain.text
            plain_token = login_plain.json()["access_token"]
            resp_forbidden = client.get(
                "/api/v1/platform/ops/health",
                headers={"Authorization": f"Bearer {plain_token}"},
            )
            assert resp_forbidden.status_code == 403

            # 平台管理员登录并进入平台工作区 -> 200 且包含 11 项健康检查
            client.cookies.clear()
            login_admin = client.post(
                "/api/v1/session/login",
                json={"login": "ops_admin_1", "password": admin_pw},
            )
            assert login_admin.status_code == 200, login_admin.text
            admin_token = login_admin.json()["access_token"]
            enter_plat = client.post(
                "/api/v1/session/platform",
                headers={"Authorization": f"Bearer {admin_token}", "X-Requested-With": "XMLHttpRequest"},
            )
            assert enter_plat.status_code == 200, enter_plat.text
            plat_token = enter_plat.json()["access_token"]

            resp_ops = client.get(
                "/api/v1/platform/ops/health",
                headers={"Authorization": f"Bearer {plat_token}"},
            )
            assert resp_ops.status_code == 200, resp_ops.text
            body = resp_ops.json()
            assert len(body["components"]) == 11
            assert isinstance(body["open_alerts"], list)

            # 伪造平台引擎连向不存在库，验证 getHealthReady 返回 503 且绝不泄露任何内部异常细节
            bad_engine = create_async_engine(
                make_url(platform_url).set(database="nonexistent_ready_probe_db").render_as_string(hide_password=False),
                poolclass=NullPool,
            )
            orig_engine = app.state.platform_engine
            app.state.platform_engine = bad_engine
            try:
                resp_fail = client.get("/api/v1/health/ready")
                assert resp_fail.status_code == 503
                assert resp_fail.json() == {"status": "unavailable"}
                assert set(resp_fail.json().keys()) == {"status"}
            finally:
                app.state.platform_engine = orig_engine
                asyncio.run(bad_engine.dispose())

        # 3. 告警状态机（Worker 停摆 + 磁盘告警 -> 6h 内去重 -> +6h5m 再提醒 -> 恢复通知 + 审计）
        async def _verify_alert_state_machine() -> None:
            engine = create_platform_engine(platform_url)
            factory = create_platform_session_factory(engine)
            config_store = ConfigStore(
                platform_engine=engine,
                secret_box=SecretBox(TEST_CONFIG_ENCRYPTION_KEY),
                engine_pool=None,
            )
            try:
                await config_store.load_platform_snapshot()
                t0 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
                base_dir = backups_dir / "base" / "20261206"
                base_dir.mkdir(parents=True)
                (base_dir / "verified.json").write_text(
                    json.dumps({"verified": True, "backup_date": "20261206", "completed_at": t0.isoformat()}),
                    encoding="utf-8",
                )

                def _disk_high(_path: str | Path) -> tuple[int, int, int]:
                    return (100 * 1024**3, 85 * 1024**3, 15 * 1024**3)  # 85% >= 80% warn

                def _disk_ok(_path: str | Path) -> tuple[int, int, int]:
                    return (100 * 1024**3, 40 * 1024**3, 60 * 1024**3)  # 40% ok

                with bind_config_store(config_store), bind_migration_database_url(platform_url):
                    # 第 1 次巡检（t0）：无活跃 Worker（critical）+ 磁盘 85%（warning）
                    report1, sweep1 = await run_health_sweep(
                        factory,
                        platform_database_url=platform_url,
                        file_storage_root=files_dir,
                        backup_root=backups_dir,
                        disk_usage_fn=_disk_high,
                        now=t0,
                    )
                    assert report1.overall is ComponentHealthStatus.CRITICAL
                    assert "worker" in sweep1.opened_keys
                    assert "disk_files" in sweep1.opened_keys

                    async with factory() as sess:
                        open_rows = (
                            (await sess.execute(select(OpsAlert).where(OpsAlert.resolved_at.is_(None)))).scalars().all()
                        )
                        assert {r.alert_key for r in open_rows} >= {"worker", "disk_files", "disk_backups"}
                        notifs_t0 = (await sess.execute(select(PlatformNotification))).scalars().all()
                        admin1_notifs = [n for n in notifs_t0 if n.recipient_account_id == admin_1_id]
                        admin2_notifs = [n for n in notifs_t0 if n.recipient_account_id == admin_2_id]
                        assert len(admin1_notifs) == len(sweep1.opened_keys)
                        assert len(admin2_notifs) == len(sweep1.opened_keys)
                        assert any(
                            n.level == "important" and n.template_code == "ops.alert_critical" for n in admin1_notifs
                        )
                        assert any(
                            n.level == "normal" and n.template_code == "ops.alert_warning" for n in admin1_notifs
                        )

                    # 第 2 次巡检（t0 + 2 小时）：仍在 6 小时冷却期内，零重复通知
                    _, sweep2 = await run_health_sweep(
                        factory,
                        platform_database_url=platform_url,
                        file_storage_root=files_dir,
                        backup_root=backups_dir,
                        disk_usage_fn=_disk_high,
                        now=t0 + timedelta(hours=2),
                    )
                    assert sweep2.opened_keys == ()
                    assert sweep2.reminded_keys == ()
                    assert sweep2.resolved_keys == ()

                    # 第 3 次巡检（t0 + 6 小时 5 分钟）：到达 6 小时提醒窗口，发送再提醒
                    _, sweep3 = await run_health_sweep(
                        factory,
                        platform_database_url=platform_url,
                        file_storage_root=files_dir,
                        backup_root=backups_dir,
                        disk_usage_fn=_disk_high,
                        now=t0 + timedelta(hours=6, minutes=5),
                    )
                    assert "worker" in sweep3.reminded_keys
                    assert "disk_files" in sweep3.reminded_keys

                    # 注入活跃 Worker 心跳 + 恢复磁盘到 40%（t0 + 6 小时 10 分钟）-> 全部恢复并写恢复通知与审计
                    t_recover = t0 + timedelta(hours=6, minutes=10)
                    async with factory() as sess, sess.begin():
                        await sess.execute(
                            text("INSERT INTO procrastinate_workers (last_heartbeat) VALUES (:hb)"),
                            {"hb": t_recover},
                        )
                    report4, sweep4 = await run_health_sweep(
                        factory,
                        platform_database_url=platform_url,
                        file_storage_root=files_dir,
                        backup_root=backups_dir,
                        disk_usage_fn=_disk_ok,
                        now=t_recover,
                    )
                    assert report4.overall is ComponentHealthStatus.OK
                    assert set(sweep4.resolved_keys) >= {"worker", "disk_files", "disk_backups"}
                    assert sweep4.active_count == 0

                    async with factory() as sess:
                        full_report = await run_health_checks(
                            sess,
                            platform_database_url=platform_url,
                            file_storage_root=files_dir,
                            backup_root=backups_dir,
                            disk_usage_fn=_disk_ok,
                            now=t_recover,
                        )
                        assert {c.key for c in full_report.components} == {
                            "platform_db",
                            "tenant_dbs",
                            "worker",
                            "queue_backlog",
                            "stalled_jobs",
                            "platform_task_failed",
                            "user_task_failed",
                            "disk_files",
                            "disk_backups",
                            "backup_age",
                            "wal_archive",
                        }
                        audits = (
                            (
                                await sess.execute(
                                    select(PlatformAuditLog.action).where(
                                        PlatformAuditLog.action.in_(
                                            (AuditAction.OPS_ALERT_OPENED.value, AuditAction.OPS_ALERT_RESOLVED.value)
                                        )
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert AuditAction.OPS_ALERT_OPENED.value in audits
                        assert AuditAction.OPS_ALERT_RESOLVED.value in audits
            finally:
                await engine.dispose()

        asyncio.run(_verify_alert_state_machine())
