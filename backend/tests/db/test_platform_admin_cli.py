"""服务器命令与平台管理员账号服务端到端测试（真实 PostgreSQL 18）。"""

import asyncio
import getpass
import io
import json
import logging
import os
import re
import secrets
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.auth.sessions import CLI_PASSWORD_RESET_REASON
from app.cli import main as cli_main
from app.core.security import hash_password, validate_password_policy, verify_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from tests.conftest import temporary_platform_database

_INITIAL_PWD_RE = re.compile(r"初始密码（仅显示一次，首次登录必须修改）：(\S+)")
_TEMP_PWD_RE = re.compile(r"临时密码（仅显示一次，下次登录必须修改）：(\S+)")


def _make_settings(db_url: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        app_env=AppEnv.TEST,
    )


async def _assert_no_plaintext_in_all_audit_rows(db_url: str, secrets_to_forbid: list[str]) -> None:
    """对 platform_audit_logs 全表所有文本/JSON 列执行密码明文全局搜索断言。"""
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as session:
            rows = (await session.execute(select(PlatformAuditLog))).scalars().all()
            assert len(rows) > 0
            for row in rows:
                serialized = json.dumps(
                    {
                        "actor_description": row.actor_description,
                        "action": row.action,
                        "target_type": row.target_type,
                        "target_id": row.target_id,
                        "denied_reason": row.denied_reason,
                        "reason": row.reason,
                        "detail": row.detail,
                    },
                    ensure_ascii=False,
                )
                for secret in secrets_to_forbid:
                    assert secret not in serialized
    finally:
        await engine.dispose()


def test_create_platform_admin_cli_e2e_on_clean_db_and_repeat_create(
    platform_admin_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        expected_os_user = getpass.getuser()

        # 1. 干净库上创建首个平台管理员
        stdout_1, stderr_1 = io.StringIO(), io.StringIO()
        with caplog.at_level(logging.DEBUG):
            code_1 = cli_main(
                [
                    "create-platform-admin",
                    "--username",
                    "  Root_Admin  ",
                    "--display-name",
                    "平台负责人",
                    "--email",
                    "Root.Admin@Example.COM",
                ],
                settings=settings,
                stdout=stdout_1,
                stderr=stderr_1,
            )

        out_1 = stdout_1.getvalue()
        err_1 = stderr_1.getvalue()
        assert code_1 == 0
        assert err_1 == ""
        match_1 = _INITIAL_PWD_RE.search(out_1)
        assert match_1 is not None
        initial_pwd_1 = match_1.group(1)
        # 密码在 stdout 仅出现一次，stderr 与日志中绝不出现明文
        assert out_1.count(initial_pwd_1) == 1
        assert initial_pwd_1 not in err_1
        assert initial_pwd_1 not in caplog.text
        validate_password_policy(initial_pwd_1, username="Root_Admin")

        # 2. 按 Q4 允许已有平台管理员时再次执行创建第二名平台管理员
        stdout_2, stderr_2 = io.StringIO(), io.StringIO()
        with caplog.at_level(logging.DEBUG):
            code_2 = cli_main(
                [
                    "create-platform-admin",
                    "--username",
                    "second.admin-2",
                    "--display-name",
                    "备岗管理员",
                    "--email",
                    "second@example.com",
                ],
                settings=settings,
                stdout=stdout_2,
                stderr=stderr_2,
            )

        out_2 = stdout_2.getvalue()
        assert code_2 == 0
        assert stderr_2.getvalue() == ""
        match_2 = _INITIAL_PWD_RE.search(out_2)
        assert match_2 is not None
        initial_pwd_2 = match_2.group(1)
        assert out_2.count(initial_pwd_2) == 1
        assert initial_pwd_2 != initial_pwd_1
        assert initial_pwd_2 not in caplog.text

        # 3. 核查数据库状态与平台审计
        async def _verify_db() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    accounts = (
                        (await session.execute(select(PlatformAccount).order_by(PlatformAccount.created_at)))
                        .scalars()
                        .all()
                    )
                    assert len(accounts) == 2

                    first = accounts[0]
                    assert first.username == "Root_Admin"
                    assert first.display_name == "平台负责人"
                    assert first.email == "root.admin@example.com"
                    assert first.password_hash.startswith("$argon2id$")
                    assert initial_pwd_1 not in first.password_hash
                    assert verify_password(initial_pwd_1, first.password_hash) is True
                    assert first.password_change_required is True
                    assert first.status is PlatformAccountStatus.ACTIVE

                    first_admin = await session.get(PlatformAdmin, first.id)
                    assert first_admin is not None
                    assert first_admin.status is PlatformAdminStatus.ENABLED

                    audits = (
                        (await session.execute(select(PlatformAuditLog).order_by(PlatformAuditLog.occurred_at)))
                        .scalars()
                        .all()
                    )
                    assert len(audits) == 2
                    for audit, acc in zip(audits, accounts, strict=True):
                        assert audit.actor_type is AuditActorType.CLI
                        assert audit.actor_account_id is None
                        assert audit.actor_description == f"os_user={expected_os_user}"
                        assert audit.action == AuditAction.PLATFORM_ADMIN_CREATED.value
                        assert audit.target_type == "platform_admin"
                        assert audit.target_id == str(acc.id)
                        assert audit.outcome is AuditOutcome.ALLOWED
                        assert audit.detail["os_user"] == expected_os_user
                        assert audit.detail["username"] == acc.username
                        assert audit.detail["email"] == acc.email
                        assert audit.detail["password_change_required"] is True
            finally:
                await engine.dispose()

        asyncio.run(_verify_db())
        asyncio.run(_assert_no_plaintext_in_all_audit_rows(db_url, [initial_pwd_1, initial_pwd_2]))


def test_create_platform_admin_cli_validation_and_duplicate_errors(platform_admin_url: str) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)

        # 先成功创建一名管理员
        ok_out, ok_err = io.StringIO(), io.StringIO()
        assert (
            cli_main(
                [
                    "create-platform-admin",
                    "--username",
                    "OpsAdmin",
                    "--display-name",
                    "运维管理员",
                    "--email",
                    "ops@example.com",
                ],
                settings=settings,
                stdout=ok_out,
                stderr=ok_err,
            )
            == 0
        )

        # 大小写不同用户名重复 → 非 0 + 中文提示
        out_dup_user, err_dup_user = io.StringIO(), io.StringIO()
        code_dup_user = cli_main(
            [
                "create-platform-admin",
                "--username",
                "opsadmin",
                "--display-name",
                "重名测试",
                "--email",
                "other@example.com",
            ],
            settings=settings,
            stdout=out_dup_user,
            stderr=err_dup_user,
        )
        assert code_dup_user != 0
        assert "用户名" in err_dup_user.getvalue()
        assert "已存在" in err_dup_user.getvalue()

        # 邮箱重复（大小写不同） → 非 0 + 中文提示
        out_dup_mail, err_dup_mail = io.StringIO(), io.StringIO()
        code_dup_mail = cli_main(
            [
                "create-platform-admin",
                "--username",
                "another_admin",
                "--display-name",
                "重邮测试",
                "--email",
                "OPS@EXAMPLE.COM",
            ],
            settings=settings,
            stdout=out_dup_mail,
            stderr=err_dup_mail,
        )
        assert code_dup_mail != 0
        assert "邮箱" in err_dup_mail.getvalue()
        assert "已存在" in err_dup_mail.getvalue()

        # 邮箱格式错误 → 非 0 + 中文提示
        out_bad_mail, err_bad_mail = io.StringIO(), io.StringIO()
        code_bad_mail = cli_main(
            [
                "create-platform-admin",
                "--username",
                "valid_name",
                "--display-name",
                "格式错测试",
                "--email",
                "not-an-email",
            ],
            settings=settings,
            stdout=out_bad_mail,
            stderr=err_bad_mail,
        )
        assert code_bad_mail != 0
        assert "邮箱格式无效" in err_bad_mail.getvalue()

        # 用户名过短/含非法字符 → 非 0 + 中文提示
        out_bad_user, err_bad_user = io.StringIO(), io.StringIO()
        code_bad_user = cli_main(
            [
                "create-platform-admin",
                "--username",
                "ab",
                "--display-name",
                "短用户名",
                "--email",
                "short@example.com",
            ],
            settings=settings,
            stdout=out_bad_user,
            stderr=err_bad_user,
        )
        assert code_bad_user != 0
        assert "用户名" in err_bad_user.getvalue()

        # 禁止通过命令行传入 --password 参数
        out_pwd_arg, err_pwd_arg = io.StringIO(), io.StringIO()
        code_pwd_arg = cli_main(
            [
                "create-platform-admin",
                "--username",
                "no_pwd_cli",
                "--display-name",
                "拒绝命令行密码",
                "--email",
                "nopwd@example.com",
                "--password",
                "Plain#Pass123",
            ],
            settings=settings,
            stdout=out_pwd_arg,
            stderr=err_pwd_arg,
        )
        assert code_pwd_arg != 0
        assert "不支持的命令行参数" in err_pwd_arg.getvalue()


def test_reset_platform_admin_password_cli_e2e_revokes_sessions_and_audits_without_plaintext(
    platform_admin_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        expected_os_user = getpass.getuser()

        # 1. 创建平台管理员，并准备一个普通非管理员账号 + 两条活跃会话
        create_out, create_err = io.StringIO(), io.StringIO()
        assert (
            cli_main(
                [
                    "create-platform-admin",
                    "--username",
                    "Reset_Admin",
                    "--display-name",
                    "待重置管理员",
                    "--email",
                    "reset.admin@example.com",
                ],
                settings=settings,
                stdout=create_out,
                stderr=create_err,
            )
            == 0
        )
        init_match = _INITIAL_PWD_RE.search(create_out.getvalue())
        assert init_match is not None
        initial_pwd = init_match.group(1)

        async def _seed_sessions_and_regular_account() -> tuple[str, list[str]]:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            now = datetime.now(UTC)
            try:
                async with factory() as session:
                    admin_acc = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "Reset_Admin"))
                    ).scalar_one()
                    # 模拟已完成首次改密并拥有两条活跃会话
                    admin_acc.password_change_required = False
                    s1 = ServerSession(
                        account_id=admin_acc.id,
                        session_type=SessionType.PLATFORM,
                        session_version=2,
                        status=SessionStatus.ACTIVE,
                        refresh_token_hash="a" * 64,
                        idle_expires_at=now + timedelta(hours=8),
                        absolute_expires_at=now + timedelta(days=7),
                    )
                    s2 = ServerSession(
                        account_id=admin_acc.id,
                        session_type=SessionType.PENDING_TENANT,
                        session_version=1,
                        status=SessionStatus.ACTIVE,
                        refresh_token_hash="b" * 64,
                        idle_expires_at=now + timedelta(hours=8),
                        absolute_expires_at=now + timedelta(days=7),
                    )
                    regular_acc = PlatformAccount(
                        username="plain_member",
                        display_name="普通租户成员",
                        email="member@example.com",
                        password_hash=hash_password("Member#Pass2026!"),
                    )
                    session.add_all([s1, s2, regular_acc])
                    await session.commit()
                    return str(admin_acc.id), [str(s1.id), str(s2.id)]
            finally:
                await engine.dispose()

        admin_account_id, session_ids = asyncio.run(_seed_sessions_and_regular_account())

        # 2. 缺执行人 / 缺原因 / 空白执行人 / 账号不存在 / 非平台管理员 → 全部非 0 且中文报错
        for bad_args, expected_snippet in (
            (
                ["reset-platform-admin-password", "--account", "reset_admin", "--reason", "忘记密码"],
                "--operator",
            ),
            (
                ["reset-platform-admin-password", "--account", "reset_admin", "--operator", "运维张三"],
                "--reason",
            ),
            (
                [
                    "reset-platform-admin-password",
                    "--account",
                    "reset_admin",
                    "--operator",
                    "   ",
                    "--reason",
                    "忘记密码",
                ],
                "执行人",
            ),
            (
                [
                    "reset-platform-admin-password",
                    "--account",
                    "reset_admin",
                    "--operator",
                    "运维张三",
                    "--reason",
                    "   ",
                ],
                "重置原因",
            ),
            (
                [
                    "reset-platform-admin-password",
                    "--account",
                    "ghost_user",
                    "--operator",
                    "运维张三",
                    "--reason",
                    "忘记密码",
                ],
                "未找到",
            ),
            (
                [
                    "reset-platform-admin-password",
                    "--account",
                    "plain_member",
                    "--operator",
                    "运维张三",
                    "--reason",
                    "忘记密码",
                ],
                "不具备平台管理员身份",
            ),
        ):
            bad_out, bad_err = io.StringIO(), io.StringIO()
            bad_code = cli_main(bad_args, settings=settings, stdout=bad_out, stderr=bad_err)
            assert bad_code != 0
            assert bad_out.getvalue() == ""
            assert expected_snippet in bad_err.getvalue()

        # 3. 按大小写不敏感邮箱执行重置成功
        caplog.clear()
        reset_out, reset_err = io.StringIO(), io.StringIO()
        with caplog.at_level(logging.DEBUG):
            reset_code = cli_main(
                [
                    "reset-platform-admin-password",
                    "--account",
                    "RESET.ADMIN@EXAMPLE.COM",
                    "--operator",
                    "运维张三",
                    "--reason",
                    "管理员忘记密码，凭工单 #20261204 重置",
                ],
                settings=settings,
                stdout=reset_out,
                stderr=reset_err,
            )

        out_text = reset_out.getvalue()
        err_text = reset_err.getvalue()
        assert reset_code == 0
        assert err_text == ""
        temp_match = _TEMP_PWD_RE.search(out_text)
        assert temp_match is not None
        temp_pwd = temp_match.group(1)
        assert out_text.count(temp_pwd) == 1
        assert "已撤销活跃会话数：2" in out_text
        assert temp_pwd not in err_text
        assert temp_pwd not in caplog.text
        validate_password_policy(temp_pwd, username="Reset_Admin")

        # 4. 核查数据库：新 Argon2id 哈希、旧密码失效、需改密为真、全部原会话被撤销、审计完整且无明文
        async def _verify_reset_state() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    account = await session.get(PlatformAccount, admin_account_id)
                    assert account is not None
                    assert account.password_hash.startswith("$argon2id$")
                    assert verify_password(temp_pwd, account.password_hash) is True
                    assert verify_password(initial_pwd, account.password_hash) is False
                    assert account.password_change_required is True

                    for sid in session_ids:
                        sess = await session.get(ServerSession, sid)
                        assert sess is not None
                        assert sess.status is SessionStatus.REVOKED
                        assert sess.revoked_reason == CLI_PASSWORD_RESET_REASON
                        assert sess.revoked_at is not None

                    reset_audits = (
                        (
                            await session.execute(
                                select(PlatformAuditLog).where(
                                    PlatformAuditLog.action == AuditAction.PLATFORM_ADMIN_PASSWORD_RESET.value
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert len(reset_audits) == 1
                    audit = reset_audits[0]
                    assert audit.actor_type is AuditActorType.CLI
                    assert audit.actor_account_id is None
                    assert audit.actor_description == f"os_user={expected_os_user}, operator=运维张三"
                    assert audit.target_type == "platform_admin"
                    assert audit.target_id == admin_account_id
                    assert audit.outcome is AuditOutcome.ALLOWED
                    assert audit.reason == "管理员忘记密码，凭工单 #20261204 重置"
                    assert audit.occurred_at is not None
                    assert audit.detail["os_user"] == expected_os_user
                    assert audit.detail["operator"] == "运维张三"
                    assert audit.detail["source"] == "cli"
                    assert audit.detail["revoked_session_count"] == 2
                    assert audit.detail["password_change_required"] is True
            finally:
                await engine.dispose()

        asyncio.run(_verify_reset_state())

        # 5. 再按大小写不敏感用户名执行一次重置，验证按用户名查找同样成功且无明文泄露
        reset2_out, reset2_err = io.StringIO(), io.StringIO()
        reset2_code = cli_main(
            [
                "reset-platform-admin-password",
                "--account",
                "reset_admin",
                "--operator",
                "运维李四",
                "--reason",
                "二次应急重置验证",
            ],
            settings=settings,
            stdout=reset2_out,
            stderr=reset2_err,
        )
        assert reset2_code == 0
        assert reset2_err.getvalue() == ""
        temp2_match = _TEMP_PWD_RE.search(reset2_out.getvalue())
        assert temp2_match is not None
        temp_pwd_2 = temp2_match.group(1)
        assert reset2_out.getvalue().count(temp_pwd_2) == 1
        assert "已撤销活跃会话数：0" in reset2_out.getvalue()
        assert temp_pwd_2 != temp_pwd

        asyncio.run(_assert_no_plaintext_in_all_audit_rows(db_url, [initial_pwd, temp_pwd, temp_pwd_2]))


def test_cli_module_subprocess_entrypoint_prints_password_once_and_leaks_nothing_to_stderr(
    platform_admin_url: str,
) -> None:
    backend_dir = Path(__file__).resolve().parents[2]
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        env = {
            **os.environ,
            "PLATFORM_DATABASE_URL": db_url,
            "TOKEN_SIGNING_KEY": secrets.token_hex(32),
            "APP_ENV": "test",
        }
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.cli",
                "create-platform-admin",
                "--username",
                "subproc_admin",
                "--display-name",
                "子进程测试管理员",
                "--email",
                "subproc@example.com",
            ],
            cwd=backend_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        match = _INITIAL_PWD_RE.search(proc.stdout)
        assert match is not None
        pwd = match.group(1)
        assert proc.stdout.count(pwd) == 1
        # 真实 JSON 日志写入 stderr，确认日志中绝不出现密码明文
        assert pwd not in proc.stderr
        asyncio.run(_assert_no_plaintext_in_all_audit_rows(db_url, [pwd]))
