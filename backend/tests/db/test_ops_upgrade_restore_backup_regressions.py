"""运维升级、恢复属主、WAL 原子归档、Nginx 流式、每日备份与文件对账回归测试。

审计项 M-09 / M-11 / M-16 / M-17 / M-22 / M-24 / M-38。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import stat
import subprocess
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError as SAOperationalError
from sqlalchemy.pool import NullPool

from app.ai.protocol import AdminVercelAIEventStream, build_adapter_request_data
from app.cli import main as cli_main
from app.core.config_store import ConfigStore, bind_config_store
from app.core.secret_box import SecretBox
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.audit_partitioning import (
    APP_RUNTIME_ROLE,
    AUDIT_OWNER_ROLE,
    PLATFORM_AUDIT_PARENT,
    TENANT_AUDIT_ACCESS_PARENT,
    TENANT_AUDIT_OPS_PARENT,
    TENANT_AUDIT_ROOT,
)
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.db.tenant.files import FileCategory, FileStatus, StoredFile, TenantStorageUsage
from app.modules.files.service import reconcile_tenant_files_after_restore
from app.modules.files.storage import StorageNamespace, build_storage_key
from app.modules.ops import maintenance as maintenance_mod
from app.modules.ops.maintenance import (
    EXIT_POST_MIGRATE_ERROR,
    EXIT_PREFLIGHT_OR_BACKUP_FAILED,
    run_daily_backup,
    run_maintenance_upgrade,
    run_rollback_platform,
)
from app.modules.ops.restore import run_tenant_restore
from app.ops.health import VERIFIED_BACKUP_MARKER_FILENAME
from app.tenancy import (
    bind_migration_database_url,
    create_tenant_database,
    dispose_all_tenant_engines,
    migrate_tenant,
    open_tenant_provisioning_session,
    tenant_database_name,
)
from app.tenancy.backup import (
    PG_OPS_LOCK_KEY,
    BackupToolError,
    run_pg_basebackup,
)
from tests.conftest import TEST_CONFIG_ENCRYPTION_KEY, temporary_platform_database

REPO_ROOT = Path(__file__).resolve().parents[3]


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _drop_dbs(admin_url: str, names: list[str]) -> None:
    if not names:
        return
    eng = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with eng.connect() as conn:
            for db_name in names:
                conn.execute(text(f"DROP DATABASE IF EXISTS {_quote_ident(db_name)} WITH (FORCE)"))
    finally:
        eng.dispose()


def test_m09_post_ddl_failure_returns_exit_4_and_upgrade_sh_never_rolls_back_post_ddl(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M-09：分离冷备前失败（1）与迁移后异常（4）；upgrade.sh 就绪后回写 APP_RELEASE 且退出码 2/4 不回退旧镜像。"""
    backup_root = tmp_path / "m09_backups"
    backup_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_plat_db, platform_url):
        # 1) 冷备阶段抛 BackupToolError（尚未触碰 DDL）-> 退出码 1
        def _fail_cold_dump(*_args: object, **_kwargs: object) -> object:
            raise BackupToolError("模拟冷备磁盘写入失败")

        monkeypatch.setattr(maintenance_mod, "dump_database", _fail_cold_dump)
        res_pre_ddl = asyncio.run(
            run_maintenance_upgrade(
                platform_database_url=platform_url,
                migration_database_url=platform_url,
                backup_root=backup_root,
                release_tag="v1.1.0",
            )
        )
        assert res_pre_ddl.exit_code == EXIT_PREFLIGHT_OR_BACKUP_FAILED
        monkeypatch.undo()

        # 2) 平台与租户迁移均已提交后，Step 4 版本核对抛 BackupToolError -> 必须返回退出码 4（绝不能误返 1）
        monkeypatch.setattr(maintenance_mod, "get_platform_schema_head", lambda **_kw: "deadbeef9999")
        res_post_ddl = asyncio.run(
            run_maintenance_upgrade(
                platform_database_url=platform_url,
                migration_database_url=platform_url,
                backup_root=backup_root,
                release_tag="v1.1.0",
            )
        )
        assert res_post_ddl.exit_code == EXIT_POST_MIGRATE_ERROR
        monkeypatch.undo()

    # 3) 沙箱演练 deploy/scripts/upgrade.sh 的完整退出码与 APP_RELEASE 持久化状态机
    fake_deploy = tmp_path / "deploy_sandbox"
    (fake_deploy / "scripts").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "deploy" / "scripts" / "upgrade.sh", fake_deploy / "scripts" / "upgrade.sh")
    (fake_deploy / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    env_file = fake_deploy / ".env.production"
    env_file.write_text("PUBLIC_HOSTNAME=admin.example.com\nAPP_RELEASE=v1.0.0\n", encoding="utf-8")
    maint_flag = fake_deploy / "runtime" / "maintenance.on"

    bin_dir = tmp_path / "fake_bin"
    bin_dir.mkdir()
    docker_log = tmp_path / "docker_calls.log"

    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
echo "APP_RELEASE=${{APP_RELEASE:-}} ARGS=$*" >> "{docker_log}"
if [[ "${{1:-}}" == "inspect" ]]; then
  printf '%s\\n' "${{FAKE_RUNNING_IMAGE:-zghmvp-backend:v1.0.5}}"
  exit 0
fi
if [[ "${{1:-}}" == "compose" ]]; then
  if [[ "$*" == *" ps -q web"* ]]; then
    printf '%s\\n' "${{FAKE_WEB_CID:-cid_live_web_1}}"
    exit 0
  fi
  if [[ "$*" == *" maintenance preflight "* ]]; then
    exit "${{FAKE_PREFLIGHT_RC:-0}}"
  fi
  if [[ "$*" == *" maintenance upgrade "* ]]; then
    exit "${{FAKE_UPGRADE_RC:-0}}"
  fi
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    fake_curl = bin_dir / "curl"
    fake_curl.write_text(
        """#!/usr/bin/env bash
exit "${FAKE_CURL_RC:-0}"
""",
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "UPGRADE_READY_TIMEOUT_SECONDS": "1",
    }

    # 3a) 升级成功 (RC=0)：原子持久化回写 APP_RELEASE=v1.2.0 并摘除维护开关
    docker_log.write_text("", encoding="utf-8")
    proc_ok = subprocess.run(
        [str(fake_deploy / "scripts" / "upgrade.sh"), "--release", "v1.2.0", "--env-file", str(env_file)],
        capture_output=True,
        text=True,
        env={**base_env, "FAKE_UPGRADE_RC": "0", "FAKE_CURL_RC": "0"},
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert "APP_RELEASE=v1.2.0\n" in env_file.read_text(encoding="utf-8")
    assert not maint_flag.exists()

    # 部分租户需核查时按原约定启动已就绪的新版本，提示不得断言所有异常租户都在维护中。
    partial = subprocess.run(
        [str(fake_deploy / "scripts" / "upgrade.sh"), "--release", "v1.2.0", "--env-file", str(env_file)],
        capture_output=True,
        text=True,
        env={**base_env, "FAKE_UPGRADE_RC": "3", "FAKE_CURL_RC": "0"},
    )
    assert partial.returncode == 3
    assert "tenant_issues" in partial.stderr
    assert "部分租户处于维护中" not in partial.stderr
    assert not maint_flag.exists()

    # 3b) 冷备失败 (RC=1，未改库)：以实际运行容器标签 v1.2.1（优先于滞后的 .env 文件）安全拉起旧版并摘除维护开关
    docker_log.write_text("", encoding="utf-8")
    proc_rc1 = subprocess.run(
        [str(fake_deploy / "scripts" / "upgrade.sh"), "--release", "v1.3.0", "--env-file", str(env_file)],
        capture_output=True,
        text=True,
        env={
            **base_env,
            "FAKE_RUNNING_IMAGE": "zghmvp-backend:v1.2.1",
            "FAKE_UPGRADE_RC": "1",
            "FAKE_CURL_RC": "0",
        },
    )
    assert proc_rc1.returncode == 1
    calls_rc1 = docker_log.read_text(encoding="utf-8")
    assert "APP_RELEASE=v1.2.1" in calls_rc1
    assert "up -d web worker nginx" in calls_rc1
    assert "APP_RELEASE=v1.2.0\n" in env_file.read_text(encoding="utf-8")
    assert not maint_flag.exists()

    # 3c) 平台迁移失败或迁移后异常 (RC=2 及 RC=4)：保留维护开关，严禁自动拉起旧版容器
    for bad_rc in ("2", "4"):
        docker_log.write_text("", encoding="utf-8")
        proc_bad = subprocess.run(
            [str(fake_deploy / "scripts" / "upgrade.sh"), "--release", "v1.3.0", "--env-file", str(env_file)],
            capture_output=True,
            text=True,
            env={**base_env, "FAKE_UPGRADE_RC": bad_rc, "FAKE_CURL_RC": "0"},
        )
        assert proc_bad.returncode == int(bad_rc)
        assert maint_flag.is_file(), f"退出码 {bad_rc} 必须保留 maintenance.on"
        assert "up -d web worker nginx" not in docker_log.read_text(encoding="utf-8")
        maint_flag.unlink()

    # 3d) 迁移成功 (RC=0) 但新容器就绪探针超时：返回退出码 4、保留维护开关、不写 APP_RELEASE 且不回退旧容器
    docker_log.write_text("", encoding="utf-8")
    proc_unready = subprocess.run(
        [str(fake_deploy / "scripts" / "upgrade.sh"), "--release", "v1.3.0", "--env-file", str(env_file)],
        capture_output=True,
        text=True,
        env={**base_env, "FAKE_UPGRADE_RC": "0", "FAKE_CURL_RC": "1"},
    )
    assert proc_unready.returncode == EXIT_POST_MIGRATE_ERROR
    assert maint_flag.is_file()
    assert "APP_RELEASE=v1.2.0\n" in env_file.read_text(encoding="utf-8")
    assert "APP_RELEASE=v1.2.1 ARGS=compose" not in [
        line for line in docker_log.read_text(encoding="utf-8").splitlines() if "up -d" in line
    ]


def test_m11_restore_and_rollback_enforce_audit_owner_and_append_only_acls(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-11：平台回滚与单租户恢复上线后，审计父子表、新建分区与维护函数均归属 zghmvp_audit_owner 且只追加。"""
    extra_dbs: list[str] = []
    backup_root = tmp_path / "m11_backups"
    files_root = tmp_path / "m11_files"
    backup_root.mkdir()
    files_root.mkdir()

    with (
        temporary_platform_database(platform_admin_url) as (plat_db, platform_url),
        bind_migration_database_url(platform_url),
    ):
        try:

            async def _run_m11() -> None:
                engine = create_platform_engine(platform_url)
                factory = create_platform_session_factory(engine)
                tid = uuid4()
                t_code = f"m11_{uuid4().hex[:6]}"
                t_db = tenant_database_name(t_code)
                extra_dbs.append(t_db)
                try:
                    async with factory() as s, s.begin():
                        initiator = PlatformAccount(
                            username=f"m11_adm_{uuid4().hex[:6]}",
                            display_name="M11管理员",
                            email=f"m11_{uuid4().hex[:6]}@example.com",
                            password_hash=hash_password("M11Init#2026!"),
                            status=PlatformAccountStatus.ACTIVE,
                            password_change_required=False,
                        )
                        plan = Plan(
                            code=f"m11_p_{uuid4().hex[:4]}",
                            name="M11套餐",
                            status=PlanStatus.ENABLED,
                            permission_codes=[],
                            max_users=50,
                            storage_quota_gb=10,
                        )
                        s.add_all([initiator, plan])
                        await s.flush()
                        s.add(
                            Tenant(
                                id=tid,
                                code=t_code,
                                name="M11恢复租户",
                                plan_id=plan.id,
                                database_name=t_db,
                                initiated_by_account_id=initiator.id,
                            )
                        )
                    await create_tenant_database(
                        platform_url,
                        tenant_id=tid,
                        tenant_code=t_code,
                        database_name=t_db,
                        platform_url=platform_url,
                    )
                    await migrate_tenant(
                        tid,
                        platform_engine=engine,
                        migration_database_url=platform_url,
                        allow_provisioning=True,
                    )
                    async with factory() as s, s.begin():
                        t_row = await s.get(Tenant, tid)
                        assert t_row is not None
                        t_row.lifecycle_status = TenantLifecycleStatus.READY
                        t_row.migration_status = TenantMigrationStatus.COMPLETED
                        t_row.ready_at = datetime.now(UTC)

                    # 1) 执行维护冷备后运行 run_rollback_platform
                    upg = await run_maintenance_upgrade(
                        platform_database_url=platform_url,
                        migration_database_url=platform_url,
                        backup_root=backup_root,
                        release_tag="v1.0.0-m11",
                    )
                    assert upg.exit_code == 0
                    await engine.dispose()

                    rb = await run_rollback_platform(
                        platform_database_url=platform_url,
                        migration_database_url=platform_url,
                        backup_root=backup_root,
                        run_id=upg.run_id,
                    )
                    extra_dbs.append(rb.preserved_database_name)

                    # 2) 对租户库执行单租户 11 步恢复
                    tenant_dump = upg.run_dir / f"tenant_{t_code}.dump"
                    restore_res = await run_tenant_restore(
                        platform_database_url=platform_url,
                        migration_database_url=platform_url,
                        tenant_code=t_code,
                        dump_path=tenant_dump,
                        file_storage_root=files_root,
                    )
                    if restore_res.preserved_database_name:
                        extra_dbs.append(restore_res.preserved_database_name)
                finally:
                    await dispose_all_tenant_engines()
                    await engine.dispose()

                # 3) 连接回滚后平台库与恢复后租户库，核验既有审计表/分区、维护函数及新扩展分区的属主与只追加 ACL
                for db_name, parent_for_expand, expected_roots in (
                    (plat_db, PLATFORM_AUDIT_PARENT, (PLATFORM_AUDIT_PARENT,)),
                    (
                        t_db,
                        TENANT_AUDIT_OPS_PARENT,
                        (TENANT_AUDIT_ROOT, TENANT_AUDIT_OPS_PARENT, TENANT_AUDIT_ACCESS_PARENT),
                    ),
                ):
                    db_url = make_url(platform_url).set(database=db_name).render_as_string(hide_password=False)
                    sync_eng = create_engine(db_url, poolclass=NullPool)
                    try:
                        with sync_eng.begin() as conn:
                            # 模拟运行期扩展未来 4 个月分区，验证新建分区仍归属 zghmvp_audit_owner 且不可篡改
                            conn.execute(
                                text("SELECT * FROM public.audit_ensure_partitions(:parent, 4)"),
                                {"parent": parent_for_expand},
                            )
                            rows = conn.execute(
                                text(
                                    f"""
                                    SELECT
                                        c.relname,
                                        pg_get_userbyid(c.relowner) AS owner_name,
                                        has_table_privilege('{APP_RUNTIME_ROLE}', c.oid, 'SELECT') AS can_sel,
                                        has_table_privilege('{APP_RUNTIME_ROLE}', c.oid, 'INSERT') AS can_ins,
                                        has_table_privilege('{APP_RUNTIME_ROLE}', c.oid, 'UPDATE') AS can_upd,
                                        has_table_privilege('{APP_RUNTIME_ROLE}', c.oid, 'DELETE') AS can_del,
                                        has_table_privilege('{APP_RUNTIME_ROLE}', c.oid, 'TRUNCATE') AS can_trunc
                                    FROM pg_class c
                                    JOIN pg_namespace n ON n.oid = c.relnamespace
                                    WHERE n.nspname = 'public'
                                      AND c.relkind IN ('r', 'p')
                                      AND (
                                          c.relname IN ({", ".join(f"'{r}'" for r in expected_roots)})
                                          OR starts_with(c.relname, '{PLATFORM_AUDIT_PARENT}_p')
                                          OR starts_with(c.relname, '{TENANT_AUDIT_OPS_PARENT}_p')
                                          OR starts_with(c.relname, '{TENANT_AUDIT_ACCESS_PARENT}_p')
                                      )
                                    """
                                )
                            ).all()
                            assert len(rows) >= 5
                            for r in rows:
                                assert r.owner_name == AUDIT_OWNER_ROLE, f"{db_name}.{r.relname} 属主非审计角色"
                                assert r.can_sel is True
                                assert r.can_ins is True
                                assert r.can_upd is False
                                assert r.can_del is False
                                assert r.can_trunc is False

                            fn_owners = conn.execute(
                                text(
                                    """
                                    SELECT p.proname, pg_get_userbyid(p.proowner) AS owner_name
                                    FROM pg_proc p
                                    JOIN pg_namespace n ON n.oid = p.pronamespace
                                    WHERE n.nspname = 'public'
                                      AND p.proname IN (
                                          'audit_ensure_partitions',
                                          'audit_drop_partitions_before',
                                          'prevent_platform_audit_logs_mutation',
                                          'prevent_tenant_audit_events_mutation'
                                      )
                                    """
                                )
                            ).all()
                            assert len(fn_owners) == 3
                            for fn_row in fn_owners:
                                assert fn_row.owner_name == AUDIT_OWNER_ROLE
                    finally:
                        sync_eng.dispose()

            asyncio.run(_run_m11())
        finally:
            _drop_dbs(platform_admin_url, extra_dbs)


def test_m16_postgresql_conf_wal_archive_command_atomic_and_idempotent(tmp_path: Path) -> None:
    """M-16：postgresql.conf 中的 archive_command 支持原子发布、同内容重试幂等放行、异内容脏文件显式报错。"""
    pg_conf = (REPO_ROOT / "deploy" / "postgres" / "postgresql.conf").read_text(encoding="utf-8")
    match = re.search(r"^archive_command\s*=\s*'(.*)'\s*$", pg_conf, flags=re.MULTILINE)
    assert match is not None, "未找到 archive_command 配置"
    # 按 PostgreSQL 配置文件语法还原转义单引号 '' -> '
    raw_cmd_template = match.group(1).replace("''", "'")

    wal_dir = tmp_path / "wal"
    wal_dir.mkdir()
    src_dir = tmp_path / "pg_wal"
    src_dir.mkdir()

    seg_name = "000000010000000000000001"
    src_seg = src_dir / seg_name
    src_seg.write_bytes(b"WAL-SEGMENT-PAYLOAD-" * 128)

    def _run_archive(source_path: Path, filename: str) -> subprocess.CompletedProcess[str]:
        cmd = (
            raw_cmd_template.replace("/backups/wal", str(wal_dir))
            .replace("%p", str(source_path))
            .replace("%f", filename)
        )
        return subprocess.run(["sh", "-c", cmd], capture_output=True, text=True)

    # 1) 首次归档成功、权限 0660、无遗留 .tmp 临时文件
    r1 = _run_archive(src_seg, seg_name)
    assert r1.returncode == 0, r1.stderr
    archived = wal_dir / seg_name
    assert archived.read_bytes() == src_seg.read_bytes()
    assert stat.S_IMODE(archived.stat().st_mode) == 0o660
    assert list(wal_dir.glob(".tmp.*")) == []

    # 2) PostgreSQL 崩溃重启后对同一已成功归档段重试 -> cmp -s 一致幂等返回 0（不再卡死归档链）
    archived.chmod(0o600)
    r2 = _run_archive(src_seg, seg_name)
    assert r2.returncode == 0, r2.stderr
    assert stat.S_IMODE(archived.stat().st_mode) == 0o660

    # 3) 若目标已存在且内容不一致（半截脏文件或时间线冲突）-> 显式非 0 告警阻断静默覆盖
    archived.write_bytes(b"CORRUPTED-PARTIAL-BYTES")
    r3 = _run_archive(src_seg, seg_name)
    assert r3.returncode != 0
    assert "冲突" in r3.stderr

    # 4) 源文件不存在（cp 失败）-> 必须返回非 0，绝不静默返回 0 导致 PG 误删未归档 WAL，且无 .tmp 残留
    missing_seg_name = "000000010000000000000002"
    r4 = _run_archive(src_dir / missing_seg_name, missing_seg_name)
    assert r4.returncode != 0
    assert not (wal_dir / missing_seg_name).exists()
    assert list(wal_dir.glob(".tmp.*")) == []

    # 5) 归档目录只读不可写（模拟 /backups 卷写满或只读挂载导致复制失败）-> 必须返回非 0 且无目标或 .tmp 残留
    ro_seg_name = "000000010000000000000003"
    ro_src_seg = src_dir / ro_seg_name
    ro_src_seg.write_bytes(b"WAL-READONLY-TEST-" * 64)
    wal_dir.chmod(0o555)
    try:
        r5 = _run_archive(ro_src_seg, ro_seg_name)
        assert r5.returncode != 0
        assert not (wal_dir / ro_seg_name).exists()
        assert list(wal_dir.glob(".tmp.*")) == []
    finally:
        wal_dir.chmod(0o755)


def test_m17_ai_stream_no_buffering_headers_and_nginx_dedicated_chat_location() -> None:
    """M-17：AdminVercelAIEventStream 输出反缓冲响应头，且生产 Nginx 为 AI chat 流配置独立无缓冲 240s 超时 location。"""
    req_data = build_adapter_request_data(
        conversation_id=uuid4(),
        messages=[{"id": "m1", "role": "user", "parts": [{"type": "text", "text": "你好"}]}],
    )
    stream = AdminVercelAIEventStream(req_data, sdk_version=7)
    headers = stream.response_headers
    assert headers["X-Accel-Buffering"] == "no"
    assert headers["Cache-Control"] == "no-cache, no-transform"

    tpl = (REPO_ROOT / "deploy" / "nginx" / "templates" / "default.conf.template").read_text(encoding="utf-8")
    chat_header = "location ~ ^/api/v1/tenant/ai/conversations/[^/]+/chat$ {"
    api_header = "location /api/ {"
    assert chat_header in tpl
    assert tpl.index(chat_header) < tpl.index(api_header)
    block = tpl[tpl.index(chat_header) : tpl.index("\n    }", tpl.index(chat_header))]
    for directive in (
        "proxy_buffering off;",
        "proxy_cache off;",
        "proxy_read_timeout 240s;",
        "include /etc/nginx/security_headers.conf;",
        "error_page 429 = @rate_limited;",
        "error_page 502 = @upstream_502;",
        "error_page 504 = @upstream_504;",
        "error_page 503 = @maintenance_api;",
    ):
        assert directive in block


def test_m22_daily_backup_holds_ops_lock_and_preserves_prior_backup_on_interrupted_rerun(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M-22：run_daily_backup 获取平台运维互斥锁，且同日重跑中途异常时绝不破坏已校验通过的既有备份。"""
    backup_root = tmp_path / "m22_backups"
    backup_root.mkdir()
    fixed_now = datetime(2026, 12, 7, 2, 0, 0, tzinfo=UTC)

    with temporary_platform_database(platform_admin_url) as (plat_db, platform_url):

        def _fake_basebackup(_mig_url: str, *, target_dir: Path) -> Path:
            target_dir.mkdir(parents=True, exist_ok=True)
            (target_dir / "base.tar.gz").write_bytes(b"VERIFIED-BASEBACKUP-V1")
            (target_dir / "backup_manifest").write_text('{"PostgreSQL-Backup-Manifest-Version": 2}', encoding="utf-8")
            return target_dir

        monkeypatch.setattr(maintenance_mod, "run_pg_basebackup", _fake_basebackup)

        async def _run_m22() -> None:
            engine = create_platform_engine(platform_url)
            try:
                store = ConfigStore(
                    platform_engine=engine,
                    secret_box=SecretBox(TEST_CONFIG_ENCRYPTION_KEY),
                    engine_pool=None,
                )
                await store.load_platform_snapshot()
                with bind_config_store(store):
                    # 1) 首次每日备份成功落盘
                    res1 = await run_daily_backup(
                        platform_database_url=platform_url,
                        migration_database_url=platform_url,
                        backup_root=backup_root,
                        now=fixed_now,
                    )
                    assert (res1.base_dir / VERIFIED_BACKUP_MARKER_FILENAME).is_file()
                    assert (res1.base_dir / "base.tar.gz").read_bytes() == b"VERIFIED-BASEBACKUP-V1"
                    orig_plat_dump_bytes = (res1.dumps_dir / "platform.dump").read_bytes()
                    assert len(orig_plat_dump_bytes) > 0

                    # 2) 同日重跑在转储阶段抛错中断 -> 原已校验备份完好无损且无残留 .staging_*
                    def _fake_basebackup_v2(_mig_url: str, *, target_dir: Path) -> Path:
                        target_dir.mkdir(parents=True, exist_ok=True)
                        (target_dir / "base.tar.gz").write_bytes(b"UNFINISHED-RUN-V2")
                        return target_dir

                    def _boom_dump(*_a: object, **_kw: object) -> object:
                        raise BackupToolError("模拟同日重跑转储阶段中断")

                    monkeypatch.setattr(maintenance_mod, "run_pg_basebackup", _fake_basebackup_v2)
                    monkeypatch.setattr(maintenance_mod, "dump_database", _boom_dump)
                    with pytest.raises(BackupToolError):
                        await run_daily_backup(
                            platform_database_url=platform_url,
                            migration_database_url=platform_url,
                            backup_root=backup_root,
                            now=fixed_now,
                        )

                    assert (res1.base_dir / "base.tar.gz").read_bytes() == b"VERIFIED-BASEBACKUP-V1"
                    assert (res1.base_dir / VERIFIED_BACKUP_MARKER_FILENAME).is_file()
                    assert (res1.dumps_dir / "platform.dump").read_bytes() == orig_plat_dump_bytes
                    assert list((backup_root / "base").glob(".staging_*")) == []
                    assert list((backup_root / "dumps").glob(".staging_*")) == []

                    # 3) 当其他运维进程持有 PG_OPS_LOCK_KEY 时，run_daily_backup 被互斥锁阻塞不并发闯入
                    admin_url = make_url(platform_url).set(database="postgres").render_as_string(hide_password=False)
                    lock_eng = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
                    try:
                        with lock_eng.connect() as lock_conn:
                            assert lock_conn.scalar(text(f"SELECT pg_try_advisory_lock({PG_OPS_LOCK_KEY})")) is True
                            try:
                                with pytest.raises(BackupToolError, match="平台运维互斥锁被占用"):
                                    await run_daily_backup(
                                        platform_database_url=platform_url,
                                        migration_database_url=platform_url,
                                        backup_root=backup_root,
                                        now=fixed_now,
                                    )
                            finally:
                                lock_conn.execute(text(f"SELECT pg_advisory_unlock({PG_OPS_LOCK_KEY})"))
                    finally:
                        lock_eng.dispose()
            finally:
                _ = plat_db
                await engine.dispose()

        asyncio.run(_run_m22())

    # 4) 直接单测 run_pg_basebackup 自身：pg_verifybackup 失败时同样保护既有 target_dir 不被提前删除
    direct_base = tmp_path / "direct_base" / "20261207"
    direct_base.mkdir(parents=True)
    (direct_base / "keep.txt").write_text("VERIFIED", encoding="utf-8")
    monkeypatch.undo()
    import app.tenancy.backup as backup_mod

    def _mock_subproc(cmd: list[str], **_kw: object) -> str:
        if "pg_verifybackup" in Path(cmd[0]).name:
            raise BackupToolError("模拟 pg_verifybackup 校验失败")
        return ""

    monkeypatch.setattr(backup_mod, "verify_pg_major_version_match", lambda *_a, **_k: (18, 18))
    monkeypatch.setattr(backup_mod, "find_pg_tool", lambda name, **_k: f"/usr/bin/{name}")
    monkeypatch.setattr(backup_mod, "_run_subprocess_checked", _mock_subproc)
    with pytest.raises(BackupToolError):
        run_pg_basebackup("postgresql+psycopg://postgres@127.0.0.1:15482/postgres", target_dir=direct_base)
    assert (direct_base / "keep.txt").read_text(encoding="utf-8") == "VERIFIED"
    assert list(direct_base.parent.glob(".staging_*")) == []


def test_m24_reconcile_tenant_files_after_restore_quarantines_path_anomalies(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-24：恢复后文件对账区分缺失文件与跨命名空间/符号链接异常并隔离汇报，不抛 500 阻断恢复。"""
    extra_dbs: list[str] = []
    storage_root = (tmp_path / "m24_storage").resolve()
    storage_root.mkdir()

    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_url),
        bind_migration_database_url(platform_url),
    ):
        try:

            async def _run_m24() -> None:
                engine = create_platform_engine(platform_url)
                factory = create_platform_session_factory(engine)
                tid = uuid4()
                t_code = f"m24_{uuid4().hex[:6]}"
                t_db = tenant_database_name(t_code)
                extra_dbs.append(t_db)
                now = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
                try:
                    async with factory() as s, s.begin():
                        initiator = PlatformAccount(
                            username=f"m24_adm_{uuid4().hex[:6]}",
                            display_name="M24管理员",
                            email=f"m24_{uuid4().hex[:6]}@example.com",
                            password_hash=hash_password("M24Init#2026!"),
                            status=PlatformAccountStatus.ACTIVE,
                            password_change_required=False,
                        )
                        plan = Plan(
                            code=f"m24_p_{uuid4().hex[:4]}",
                            name="M24套餐",
                            status=PlanStatus.ENABLED,
                            permission_codes=[],
                            max_users=50,
                            storage_quota_gb=10,
                        )
                        s.add_all([initiator, plan])
                        await s.flush()
                        init_id = initiator.id
                        s.add(
                            Tenant(
                                id=tid,
                                code=t_code,
                                name="M24对账租户",
                                plan_id=plan.id,
                                database_name=t_db,
                                initiated_by_account_id=init_id,
                            )
                        )
                    await create_tenant_database(
                        platform_url,
                        tenant_id=tid,
                        tenant_code=t_code,
                        database_name=t_db,
                        platform_url=platform_url,
                    )
                    await migrate_tenant(
                        tid,
                        platform_engine=engine,
                        migration_database_url=platform_url,
                        allow_provisioning=True,
                    )

                    ns = StorageNamespace.tenant(tid)
                    other_ns = StorageNamespace.tenant(uuid4())
                    valid_fid = uuid4()
                    missing_fid = uuid4()
                    cross_ns_fid = uuid4()
                    symlink_fid = uuid4()

                    valid_key = build_storage_key(
                        ns, category=FileCategory.STAGED_UPLOAD, file_id=valid_fid, created_at=now
                    )
                    missing_key = build_storage_key(
                        ns, category=FileCategory.STAGED_UPLOAD, file_id=missing_fid, created_at=now
                    )
                    cross_ns_key = build_storage_key(
                        other_ns, category=FileCategory.STAGED_UPLOAD, file_id=cross_ns_fid, created_at=now
                    )
                    symlink_key = build_storage_key(
                        ns, category=FileCategory.STAGED_UPLOAD, file_id=symlink_fid, created_at=now
                    )

                    valid_disk = storage_root / valid_key
                    valid_disk.parent.mkdir(parents=True, exist_ok=True)
                    valid_disk.write_bytes(b"VALID-CONTENT-12345")

                    outside_target = tmp_path / "outside_secret.txt"
                    outside_target.write_text("OUTSIDE", encoding="utf-8")
                    symlink_disk = storage_root / symlink_key
                    symlink_disk.parent.mkdir(parents=True, exist_ok=True)
                    symlink_disk.symlink_to(outside_target)

                    async with (
                        factory() as p_sess,
                        open_tenant_provisioning_session(tid, platform_session=p_sess) as t_sess,
                        t_sess.begin(),
                    ):
                        for fid, skey, sz in (
                            (valid_fid, valid_key, 19),
                            (missing_fid, missing_key, 100),
                            (cross_ns_fid, cross_ns_key, 200),
                            (symlink_fid, symlink_key, 300),
                        ):
                            t_sess.add(
                                StoredFile(
                                    id=fid,
                                    category=FileCategory.STAGED_UPLOAD.value,
                                    status=FileStatus.STAGED.value,
                                    owner_account_id=init_id,
                                    owner_employee_id=None,
                                    original_name="doc.txt",
                                    extension="txt",
                                    mime_type="text/plain",
                                    size_bytes=sz,
                                    sha256="b" * 64,
                                    storage_key=skey,
                                    created_at=now,
                                )
                            )
                        usage = (await t_sess.execute(select(TenantStorageUsage))).scalar_one_or_none()
                        if usage is None:
                            t_sess.add(TenantStorageUsage(id=1, used_bytes=619, file_count=4, updated_at=now))
                        else:
                            usage.used_bytes = 619
                            usage.file_count = 4

                    restore_run_id = uuid4()
                    async with (
                        factory() as p_sess,
                        open_tenant_provisioning_session(tid, platform_session=p_sess) as t_sess,
                        t_sess.begin(),
                    ):
                        report = await reconcile_tenant_files_after_restore(
                            t_sess,
                            tenant_id=tid,
                            storage_root=storage_root,
                            restore_run_id=restore_run_id,
                            now=now,
                        )
                        assert report.purged_missing_disk_count == 1
                        assert report.purged_file_ids == (str(missing_fid),)
                        assert report.quarantined_anomaly_count == 2
                        reasons = {item["file_id"]: item["reason"] for item in report.quarantined_anomalies}
                        assert reasons[str(cross_ns_fid)] == "namespace_mismatch"
                        assert reasons[str(symlink_fid)] == "symlink_detected"
                        assert report.actual_file_count == 1
                        assert report.actual_used_bytes == 19

                    # 幂等重跑验证：--resume 重复调用返回全 0 增量且保持正常文件不变
                    async with (
                        factory() as p_sess,
                        open_tenant_provisioning_session(tid, platform_session=p_sess) as t_sess,
                        t_sess.begin(),
                    ):
                        report2 = await reconcile_tenant_files_after_restore(
                            t_sess,
                            tenant_id=tid,
                            storage_root=storage_root,
                            restore_run_id=restore_run_id,
                            now=now,
                        )
                        assert report2.purged_missing_disk_count == 0
                        assert report2.quarantined_anomaly_count == 0
                        assert report2.actual_file_count == 1
                finally:
                    await dispose_all_tenant_engines()
                    await engine.dispose()

            asyncio.run(_run_m24())
        finally:
            _drop_dbs(platform_admin_url, extra_dbs)


def test_m38_upgrade_manual_relative_links_and_compose_file_flag_verified() -> None:
    """M-38：维护窗口升级手册消除本机 file:// 绝对路径与未解析的 COMPOSE_EXTRA_FILES，且不动 ci.yml。"""
    manual_path = REPO_ROOT / "docs" / "ops" / "维护窗口升级手册.md"
    manual_text = manual_path.read_text(encoding="utf-8")
    assert "file://" not in manual_text
    assert "/Users/" not in manual_text
    assert "COMPOSE_EXTRA_FILES" not in manual_text
    assert "../../deploy/scripts/upgrade.sh" in manual_text
    assert "--compose-file" in manual_text
    assert (manual_path.parent / "../../deploy/scripts/upgrade.sh").resolve().is_file()

    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch" in ci_text


def test_d3_cold_backup_error_sanitization_redacts_secrets_and_preserves_backup_tool_summary(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """D3：冷备失败严禁泄露含口令/连接串的异常原文，并保留 BackupToolError 中文摘要。"""
    backup_root = tmp_path / "d3_backups"
    storage_root = tmp_path / "d3_storage"
    backup_root.mkdir()
    storage_root.mkdir()

    secret_dsn = "postgresql+psycopg://migrator:TopSecret#99!@10.0.0.5:5432/zghmvp_platform"
    secret_kv = "password=InlineSecret#456 host=10.0.0.5"
    leaked_markers = ("TopSecret#99!", "InlineSecret#456", "postgresql+psycopg://", "10.0.0.5")

    with temporary_platform_database(platform_admin_url) as (_plat_db, platform_url):
        # 1) 冷备阶段抛带 SQLSTATE 与口令/连接串的 OperationalError -> 经 CLI 执行，退出码 1，run.json/stderr/日志全脱敏
        def _fail_op_with_sqlstate(*_a: object, **_kw: object) -> object:
            orig = psycopg.OperationalError(f"FATAL: authentication failed for {secret_dsn} ({secret_kv})")
            orig.sqlstate = "28P01"
            raise SAOperationalError("SELECT * FROM tenants", None, orig) from orig

        monkeypatch.setattr(maintenance_mod, "dump_database", _fail_op_with_sqlstate)
        cli_settings = Settings(
            app_env=AppEnv.TEST,
            platform_database_url=SecretStr(platform_url),
            migration_database_url=SecretStr(platform_url),
            backup_root=backup_root,
            token_signing_key=SecretStr(secrets.token_hex(32)),
            file_storage_root=storage_root,
            file_delivery_mode=FileDeliveryMode.DIRECT,
            config_encryption_key=SecretStr(TEST_CONFIG_ENCRYPTION_KEY),
        )
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=maintenance_mod.logger.name):
            cli_rc = cli_main(
                ["maintenance", "upgrade", "--release", "v1.1.0-d3"],
                settings=cli_settings,
                stdout=stdout_buf,
                stderr=stderr_buf,
            )

        assert cli_rc == EXIT_PREFLIGHT_OR_BACKUP_FAILED
        cli_stderr = stderr_buf.getvalue()
        assert "维护窗口冷备失败" in cli_stderr
        assert "OperationalError" in cli_stderr
        assert "SQLSTATE 28P01" in cli_stderr
        assert "数据库口令认证失败" in cli_stderr
        for marker in leaked_markers:
            assert marker not in cli_stderr
            assert marker not in stdout_buf.getvalue()

        run_dirs = sorted((backup_root / "maintenance").iterdir())
        assert len(run_dirs) == 1
        run_json_raw = (run_dirs[0] / "run.json").read_text(encoding="utf-8")
        for marker in leaked_markers:
            assert marker not in run_json_raw
        run_data = json.loads(run_json_raw)
        assert run_data["exit_code"] == EXIT_PREFLIGHT_OR_BACKUP_FAILED
        assert run_data["error_type"] == "OperationalError"
        assert run_data["sqlstate"] == "28P01"
        assert "维护窗口冷备失败" in run_data["error"]
        assert "OperationalError" in run_data["error"]
        assert "SQLSTATE 28P01" in run_data["error"]
        assert run_data["steps"]["cold_backup"]["status"] == "failed"
        assert run_data["steps"]["cold_backup"]["error"] == run_data["error"]
        assert run_data["steps"]["cold_backup"]["error_type"] == "OperationalError"
        assert run_data["steps"]["cold_backup"]["sqlstate"] == "28P01"

        assert caplog.records
        for rec in caplog.records:
            assert rec.exc_info is None
            assert getattr(rec, "error_type", None) == "OperationalError"
            assert getattr(rec, "sqlstate", None) == "28P01"
            for marker in leaked_markers:
                assert marker not in rec.getMessage()

        # 2) 冷备阶段抛无 SQLSTATE 的 OperationalError -> 退出码 1，返回类型与受控中文摘要且不含原文
        def _fail_op_no_sqlstate(*_a: object, **_kw: object) -> object:
            raise psycopg.OperationalError(f"could not connect to {secret_dsn} {secret_kv}")

        monkeypatch.setattr(maintenance_mod, "dump_database", _fail_op_no_sqlstate)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=maintenance_mod.logger.name):
            res_op = asyncio.run(
                run_maintenance_upgrade(
                    platform_database_url=platform_url,
                    migration_database_url=platform_url,
                    backup_root=backup_root,
                    release_tag="v1.1.0-d3-nosqlstate",
                )
            )
        assert res_op.exit_code == EXIT_PREFLIGHT_OR_BACKUP_FAILED
        assert res_op.error_message == "维护窗口冷备失败（OperationalError）：数据库连接或通信异常"
        op_run_raw = (res_op.run_dir / "run.json").read_text(encoding="utf-8")
        for marker in leaked_markers:
            assert marker not in op_run_raw
            assert marker not in (res_op.error_message or "")
        op_run_data = json.loads(op_run_raw)
        assert op_run_data["error_type"] == "OperationalError"
        assert op_run_data["sqlstate"] is None
        assert op_run_data["steps"]["cold_backup"]["error_type"] == "OperationalError"
        assert op_run_data["steps"]["cold_backup"]["sqlstate"] is None
        assert caplog.records
        assert all(rec.exc_info is None for rec in caplog.records)

        # 3) 冷备阶段抛 BackupToolError -> 退出码 1，保留已脱敏中文摘要并记录 error_type
        tool_summary = "执行冷备转储失败（退出码 1）：磁盘空间不足"

        def _fail_backup_tool(*_a: object, **_kw: object) -> object:
            raise BackupToolError(tool_summary)

        monkeypatch.setattr(maintenance_mod, "dump_database", _fail_backup_tool)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=maintenance_mod.logger.name):
            res_tool = asyncio.run(
                run_maintenance_upgrade(
                    platform_database_url=platform_url,
                    migration_database_url=platform_url,
                    backup_root=backup_root,
                    release_tag="v1.1.0-d3-tool",
                )
            )
        assert res_tool.exit_code == EXIT_PREFLIGHT_OR_BACKUP_FAILED
        assert res_tool.error_message == tool_summary
        tool_run_data = json.loads((res_tool.run_dir / "run.json").read_text(encoding="utf-8"))
        assert tool_run_data["exit_code"] == EXIT_PREFLIGHT_OR_BACKUP_FAILED
        assert tool_run_data["error"] == tool_summary
        assert tool_run_data["error_type"] == "BackupToolError"
        assert tool_run_data["sqlstate"] is None
        assert tool_run_data["steps"]["cold_backup"]["error"] == tool_summary
        assert tool_run_data["steps"]["cold_backup"]["error_type"] == "BackupToolError"
        assert caplog.records
        assert all(
            rec.exc_info is None and getattr(rec, "error_type", None) == "BackupToolError" for rec in caplog.records
        )

        # 4) 冷备前取锁失败抛含口令的 OperationalError（外层兜底分支，退出码仍为 1）-> 同样严格脱敏
        @contextlib.asynccontextmanager
        async def _fail_lock(_url: str) -> AsyncGenerator[None]:
            orig = psycopg.OperationalError(f"connection broken for {secret_dsn} {secret_kv}")
            orig.sqlstate = "08006"
            raise SAOperationalError("SELECT pg_try_advisory_lock", None, orig) from orig
            yield  # pragma: no cover

        monkeypatch.setattr(maintenance_mod, "acquire_platform_ops_lock", _fail_lock)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=maintenance_mod.logger.name):
            res_lock = asyncio.run(
                run_maintenance_upgrade(
                    platform_database_url=platform_url,
                    migration_database_url=platform_url,
                    backup_root=backup_root,
                    release_tag="v1.1.0-d3-lock",
                )
            )
        assert res_lock.exit_code == EXIT_PREFLIGHT_OR_BACKUP_FAILED
        assert res_lock.error_message is not None
        assert "OperationalError" in res_lock.error_message
        assert "SQLSTATE 08006" in res_lock.error_message
        lock_run_raw = (res_lock.run_dir / "run.json").read_text(encoding="utf-8")
        for marker in leaked_markers:
            assert marker not in lock_run_raw
            assert marker not in res_lock.error_message
        lock_run_data = json.loads(lock_run_raw)
        assert lock_run_data["error_type"] == "OperationalError"
        assert lock_run_data["sqlstate"] == "08006"
        assert caplog.records
        assert all(rec.exc_info is None for rec in caplog.records)


def test_q43_exit_code_matrix_distinguishes_confirmed_isolation_from_unconfirmed_states(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Q43/ADR 0006 完整矩阵：仅当全部非成功租户均已确认隔离（maintenance/disabled + failed）时返回 3，
    任何占锁、首笔未提交、回写未确认或提交后收尾清理失败均返回 4 保留全站维护开关。"""
    from uuid import uuid4

    import app.modules.ops.maintenance as maintenance_mod
    from app.db.platform.tenants import TenantLifecycleStatus, TenantMigrationStatus
    from app.modules.ops.maintenance import EXIT_TENANT_MIGRATE_FAILED
    from app.tenancy.migrator import MigrateAllTenantsResult, TenantMigrationOutcome, TenantMigrationResult

    def _item(
        code: str,
        *,
        outcome: TenantMigrationOutcome,
        status_persisted: bool | None,
        lifecycle_status: TenantLifecycleStatus,
        migration_status: TenantMigrationStatus,
    ) -> TenantMigrationResult:
        return TenantMigrationResult(
            tenant_id=uuid4(),
            tenant_code=code,
            database_name=f"tenant_{code}",
            outcome=outcome,
            previous_revision="rev_old",
            schema_revision="rev_new" if migration_status is TenantMigrationStatus.COMPLETED else "rev_old",
            previous_lifecycle_status=lifecycle_status,
            lifecycle_status=lifecycle_status,
            migration_status=migration_status,
            status_persisted=status_persisted,
            error_message=None if outcome is TenantMigrationOutcome.SUCCEEDED else "模拟故障",
        )

    cases: list[tuple[str, tuple[TenantMigrationResult, ...], int, tuple[str, ...]]] = [
        (
            "confirmed_maintenance",
            (
                _item(
                    "t_maint",
                    outcome=TenantMigrationOutcome.FAILED,
                    status_persisted=True,
                    lifecycle_status=TenantLifecycleStatus.MAINTENANCE,
                    migration_status=TenantMigrationStatus.FAILED,
                ),
            ),
            EXIT_TENANT_MIGRATE_FAILED,
            (),
        ),
        (
            "confirmed_disabled",
            (
                _item(
                    "t_disabled",
                    outcome=TenantMigrationOutcome.FAILED,
                    status_persisted=True,
                    lifecycle_status=TenantLifecycleStatus.DISABLED,
                    migration_status=TenantMigrationStatus.FAILED,
                ),
            ),
            EXIT_TENANT_MIGRATE_FAILED,
            (),
        ),
        (
            "lock_contention_in_progress",
            (
                _item(
                    "t_busy",
                    outcome=TenantMigrationOutcome.IN_PROGRESS,
                    status_persisted=False,
                    lifecycle_status=TenantLifecycleStatus.READY,
                    migration_status=TenantMigrationStatus.COMPLETED,
                ),
            ),
            EXIT_POST_MIGRATE_ERROR,
            ("t_busy",),
        ),
        (
            "pre_commit_unpersisted",
            (
                _item(
                    "t_pre",
                    outcome=TenantMigrationOutcome.FAILED,
                    status_persisted=False,
                    lifecycle_status=TenantLifecycleStatus.READY,
                    migration_status=TenantMigrationStatus.COMPLETED,
                ),
            ),
            EXIT_POST_MIGRATE_ERROR,
            ("t_pre",),
        ),
        (
            "writeback_unconfirmed",
            (
                _item(
                    "t_unknown",
                    outcome=TenantMigrationOutcome.FAILED,
                    status_persisted=None,
                    lifecycle_status=TenantLifecycleStatus.READY,
                    migration_status=TenantMigrationStatus.MIGRATING,
                ),
            ),
            EXIT_POST_MIGRATE_ERROR,
            ("t_unknown",),
        ),
        (
            "post_commit_cleanup_failure",
            (
                _item(
                    "t_cleanup",
                    outcome=TenantMigrationOutcome.FAILED,
                    status_persisted=True,
                    lifecycle_status=TenantLifecycleStatus.READY,
                    migration_status=TenantMigrationStatus.COMPLETED,
                ),
            ),
            EXIT_POST_MIGRATE_ERROR,
            ("t_cleanup",),
        ),
        (
            "mixed_isolated_and_unconfirmed",
            (
                _item(
                    "t_maint",
                    outcome=TenantMigrationOutcome.FAILED,
                    status_persisted=True,
                    lifecycle_status=TenantLifecycleStatus.MAINTENANCE,
                    migration_status=TenantMigrationStatus.FAILED,
                ),
                _item(
                    "t_unknown",
                    outcome=TenantMigrationOutcome.FAILED,
                    status_persisted=None,
                    lifecycle_status=TenantLifecycleStatus.READY,
                    migration_status=TenantMigrationStatus.MIGRATING,
                ),
            ),
            EXIT_POST_MIGRATE_ERROR,
            ("t_unknown",),
        ),
    ]

    with temporary_platform_database(platform_admin_url) as (_, platform_url):
        for label, results, expected_rc, expected_unconfirmed in cases:

            async def _fake_migrate_all(
                *_args: object,
                _results: tuple[TenantMigrationResult, ...] = results,
                **_kwargs: object,
            ) -> MigrateAllTenantsResult:
                return MigrateAllTenantsResult(results=_results, skipped=())

            monkeypatch.setattr(maintenance_mod, "migrate_all_tenants", _fake_migrate_all)
            backup_root = tmp_path / f"bk_{label}"
            res = asyncio.run(
                run_maintenance_upgrade(
                    platform_database_url=platform_url,
                    migration_database_url=platform_url,
                    backup_root=backup_root,
                    release_tag=f"v1.2.0-{label}",
                )
            )
            assert res.exit_code == expected_rc, f"{label}: 期望退出码 {expected_rc}，实际 {res.exit_code}"
            assert res.unconfirmed_tenant_codes == expected_unconfirmed
            run_data = json.loads((res.run_dir / "run.json").read_text(encoding="utf-8"))
            assert run_data["exit_code"] == expected_rc
            step = run_data["steps"]["migrate_tenants"]
            assert step["unconfirmed_tenant_codes"] == list(expected_unconfirmed)
            assert step["status"] == ("unconfirmed" if expected_unconfirmed else "partial_failed")


def test_d3_reconcile_restored_database_security_sanitizes_raw_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D3 全仓口径统一：单租户恢复安全核对失败时，BackupToolError 不得拼接原始异常文本或连接串/口令。"""
    import psycopg
    from sqlalchemy.exc import OperationalError as SAOperationalError

    import app.tenancy.backup as backup_mod

    secret_dsn = "postgresql://mig_user:RestoreSecret#2026!@10.9.8.7:5432/tenant_restored"
    secret_sql = "ALTER TABLE audit_logs OWNER TO zghmvp_audit_owner /* secret-comment */"

    class _DummyConn:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *_args: object) -> None:
            return None

    class _DummyEngine:
        def begin(self) -> _DummyConn:
            return _DummyConn()

        def dispose(self) -> None:
            return None

    def _boom(_conn: object) -> None:
        orig = psycopg.OperationalError(f"permission denied on {secret_dsn}")
        orig.sqlstate = "42501"
        raise SAOperationalError(secret_sql, None, orig) from orig

    monkeypatch.setattr(backup_mod, "create_migration_sync_engine", lambda _url: _DummyEngine())
    monkeypatch.setattr(backup_mod, "restore_and_verify_audit_ownership_and_acls", _boom)

    with pytest.raises(BackupToolError) as exc_info:
        backup_mod.reconcile_restored_database_security(
            "postgresql+psycopg://mig_user:RestoreSecret#2026!@10.9.8.7:5432/platform_db",
            database_name="tenant_restored",
        )

    msg = str(exc_info.value)
    assert "恢复数据库 tenant_restored 审计属主与最小权限校验失败" in msg
    assert "OperationalError" in msg
    assert "SQLSTATE 42501" in msg
    assert secret_dsn not in msg
    assert "RestoreSecret#2026!" not in msg
    assert secret_sql not in msg
