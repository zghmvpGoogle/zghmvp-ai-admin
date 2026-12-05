"""服务器命令与平台管理员账号服务端到端测试（真实 PostgreSQL 18）。"""

import asyncio
import io
import json
import logging
import os
import pwd
import re
import secrets
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select, text

from app.auth.sessions import CLI_PASSWORD_RESET_REASON
from app.cli import main as cli_main
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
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
from app.modules.platform import service as platform_service
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database

_INITIAL_PWD_RE = re.compile(r"初始密码（仅显示一次，首次登录必须修改）：(\S+)")
_TEMP_PWD_RE = re.compile(r"临时密码（仅显示一次，下次登录必须修改）：(\S+)")


def _real_os_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _make_settings(db_url: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        config_encryption_key=SecretStr(generate_encryption_key()),
        app_env=AppEnv.TEST,
        file_storage_root=TEST_STORAGE_ROOT,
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
        expected_os_user = _real_os_user()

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
        assert code_pwd_arg == 2
        assert "不支持的命令行参数" in err_pwd_arg.getvalue()
        assert "Plain#Pass123" not in err_pwd_arg.getvalue()


def test_reset_platform_admin_password_cli_e2e_revokes_sessions_and_audits_without_plaintext(
    platform_admin_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        expected_os_user = _real_os_user()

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
            "CONFIG_ENCRYPTION_KEY": generate_encryption_key(),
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
        pwd_val = match.group(1)
        assert proc.stdout.count(pwd_val) == 1
        # 真实 JSON 日志写入 stderr，确认日志中绝不出现密码明文
        assert pwd_val not in proc.stderr
        asyncio.run(_assert_no_plaintext_in_all_audit_rows(db_url, [pwd_val]))


def test_cli_never_echoes_unrecognized_args_option_values_or_invalid_subcommand(
    platform_admin_url: str,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        cases = [
            (
                [
                    "create-platform-admin",
                    "--username",
                    "canary_a",
                    "--display-name",
                    "哨兵测试A",
                    "--email",
                    "canary_a@example.com",
                    "--password",
                    "CANARY_SECRET_SPACE_987",
                ],
                "CANARY_SECRET_SPACE_987",
            ),
            (
                [
                    "create-platform-admin",
                    "--username",
                    "canary_b",
                    "--display-name",
                    "哨兵测试B",
                    "--email",
                    "canary_b@example.com",
                    "--password=CANARY_SECRET_EQ_654",
                ],
                "CANARY_SECRET_EQ_654",
            ),
            (
                ["CANARY_SUBCMD_321"],
                "CANARY_SUBCMD_321",
            ),
        ]
        for argv, canary in cases:
            out_buf, err_buf = io.StringIO(), io.StringIO()
            code = cli_main(argv, settings=settings, stdout=out_buf, stderr=err_buf)
            assert code == 2
            assert out_buf.getvalue() == ""
            assert canary not in out_buf.getvalue()
            assert canary not in err_buf.getvalue()
            assert "参数错误：" in err_buf.getvalue()

        # 确认无任何数据库副作用
        async def _assert_db_clean() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    account_count = (await session.execute(select(func.count(PlatformAccount.id)))).scalar_one()
                    audit_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                    assert account_count == 0
                    assert audit_count == 0
            finally:
                await engine.dispose()

        asyncio.run(_assert_db_clean())


def test_cli_resolves_real_os_uid_ignoring_spoofed_env_vars(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_user = _real_os_user()
    spoofed_user = f"spoofed_{real_user}_fake"
    for env_key in ("USER", "LOGNAME", "LNAME", "USERNAME"):
        monkeypatch.setenv(env_key, spoofed_user)

    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        c_out, c_err = io.StringIO(), io.StringIO()
        assert (
            cli_main(
                [
                    "create-platform-admin",
                    "--username",
                    "uid_admin",
                    "--display-name",
                    "UID校验管理员",
                    "--email",
                    "uid@example.com",
                ],
                settings=settings,
                stdout=c_out,
                stderr=c_err,
            )
            == 0
        )

        r_out, r_err = io.StringIO(), io.StringIO()
        assert (
            cli_main(
                [
                    "reset-platform-admin-password",
                    "--account",
                    "uid_admin",
                    "--operator",
                    "运维王五",
                    "--reason",
                    "核验真实进程UID",
                ],
                settings=settings,
                stdout=r_out,
                stderr=r_err,
            )
            == 0
        )

        async def _verify_real_uid_audits() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    audits = (
                        (await session.execute(select(PlatformAuditLog).order_by(PlatformAuditLog.occurred_at)))
                        .scalars()
                        .all()
                    )
                    assert len(audits) == 2
                    created_audit, reset_audit = audits
                    assert created_audit.detail["os_user"] == real_user
                    assert created_audit.actor_description == f"os_user={real_user}"
                    assert reset_audit.detail["os_user"] == real_user
                    assert reset_audit.actor_description == f"os_user={real_user}, operator=运维王五"
                    for row in audits:
                        assert spoofed_user not in (row.actor_description or "")
                        assert row.detail.get("os_user") != spoofed_user
            finally:
                await engine.dispose()

        asyncio.run(_verify_real_uid_audits())


def test_reset_password_skips_candidate_matching_old_hash_and_fails_safely_on_exhaustion(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):

        async def _scenario() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            now = datetime.now(UTC)
            try:
                async with factory() as session:
                    created = await platform_service.create_platform_admin(
                        session,
                        username="reuse_admin",
                        display_name="防复用测试",
                        email="reuse@example.com",
                        os_user=_real_os_user(),
                    )
                old_pwd = created.initial_password.get_secret_value()
                new_pwd = "Fresh#Temp2026!"

                # 1. 首个候选与旧密码相同，第二个不同 → 跳过首个并提交第二个
                candidates = iter([old_pwd, new_pwd])
                monkeypatch.setattr(
                    platform_service,
                    "generate_temporary_password",
                    lambda *, username=None, length=None: next(candidates),
                )
                async with factory() as session:
                    reset = await platform_service.reset_platform_admin_password_cli(
                        session,
                        account_identifier="reuse_admin",
                        operator="运维张三",
                        reason="防同密回归测试",
                        os_user=_real_os_user(),
                    )
                assert reset.temporary_password.get_secret_value() == new_pwd

                async with factory() as session:
                    acc = await session.get(PlatformAccount, created.account_id)
                    assert acc is not None
                    assert verify_password(new_pwd, acc.password_hash) is True
                    assert verify_password(old_pwd, acc.password_hash) is False

                    # 准备活跃会话与已改密状态，验证耗尽重试时不改动任何库状态
                    acc.password_change_required = False
                    saved_hash = acc.password_hash
                    active_sess = ServerSession(
                        account_id=acc.id,
                        session_type=SessionType.PLATFORM,
                        session_version=1,
                        status=SessionStatus.ACTIVE,
                        refresh_token_hash="c" * 64,
                        idle_expires_at=now + timedelta(hours=8),
                        absolute_expires_at=now + timedelta(days=7),
                    )
                    session.add(active_sess)
                    await session.commit()
                    sess_id = active_sess.id
                    before_audits = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()

                # 2. 候选始终等于当前密码 → 超出重试上限报错且不改库
                monkeypatch.setattr(
                    platform_service,
                    "generate_temporary_password",
                    lambda *, username=None, length=None: new_pwd,
                )
                async with factory() as session:
                    with pytest.raises(RuntimeError, match="未能生成与当前密码不同的临时密码"):
                        await platform_service.reset_platform_admin_password_cli(
                            session,
                            account_identifier="reuse_admin",
                            operator="运维张三",
                            reason="耗尽重试保护测试",
                            os_user=_real_os_user(),
                        )

                async with factory() as session:
                    acc_after = await session.get(PlatformAccount, created.account_id)
                    sess_after = await session.get(ServerSession, sess_id)
                    after_audits = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                    assert acc_after is not None
                    assert acc_after.password_hash == saved_hash
                    assert acc_after.password_change_required is False
                    assert sess_after is not None
                    assert sess_after.status is SessionStatus.ACTIVE
                    assert after_audits == before_audits
            finally:
                await engine.dispose()

        asyncio.run(_scenario())


def test_concurrent_email_unique_violation_maps_to_email_even_when_local_part_contains_username_constraint_name(
    platform_admin_url: str,
) -> None:
    tricky_email = "uq_platform_accounts_username_lower@example.com"
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):

        async def _scenario() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                # 事务 A 先写入未提交记录，使事务 B 通过前置 SELECT 检查并在唯一索引上触发真实 psycopg UniqueViolation
                async with factory() as session_a, factory() as session_b:
                    session_a.add(
                        PlatformAccount(
                            username="race_user_a",
                            display_name="并发A",
                            email=tricky_email,
                            password_hash=hash_password("Race#Pass2026!"),
                        )
                    )
                    await session_a.flush()

                    async def _commit_a_after_b_hits_lock() -> None:
                        async with factory() as observer:
                            for _ in range(200):
                                waiting = (
                                    await observer.execute(
                                        text(
                                            "SELECT count(*) FROM pg_stat_activity "
                                            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                                        )
                                    )
                                ).scalar_one()
                                if waiting >= 1:
                                    break
                                await asyncio.sleep(0.01)
                        await session_a.commit()

                    async def _run_b() -> AppError:
                        with pytest.raises(AppError) as exc_info:
                            await platform_service.create_platform_admin(
                                session_b,
                                username="race_user_b",
                                display_name="并发B",
                                email=tricky_email,
                                os_user=_real_os_user(),
                            )
                        return exc_info.value

                    _, err = await asyncio.gather(_commit_a_after_b_hits_lock(), _run_b())
                    assert err.code is ErrorCode.VALIDATION_FAILED
                    assert err.detail is not None
                    fields = err.detail["fields"]
                    assert isinstance(fields, list)
                    assert fields[0] == {
                        "loc": ["email"],
                        "code": "duplicate_email",
                        "message": "邮箱已被其他账号使用",
                    }
            finally:
                await engine.dispose()

        asyncio.run(_scenario())


def test_create_and_reset_platform_admin_with_punycode_alabel_tld(platform_admin_url: str) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)

        # 非法 punycode A-label（无法通过标准库 idna 往返解码）在写库前拒绝，账号与审计零新增
        bad_out, bad_err = io.StringIO(), io.StringIO()
        bad_code = cli_main(
            [
                "create-platform-admin",
                "--username",
                "bad_idn_admin",
                "--display-name",
                "非法国际化域名",
                "--email",
                "ops@example.xn--99",
            ],
            settings=settings,
            stdout=bad_out,
            stderr=bad_err,
        )
        assert bad_code != 0
        assert bad_out.getvalue() == ""
        assert "邮箱格式无效" in bad_err.getvalue()

        async def _assert_invalid_idna_rejected_without_db_side_effects() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    with pytest.raises(AppError) as exc_info:
                        await platform_service.create_platform_admin(
                            session,
                            username="bad_idn_admin",
                            display_name="非法国际化域名",
                            email="ops@example.xn--99",
                            os_user=_real_os_user(),
                        )
                    assert exc_info.value.code is ErrorCode.VALIDATION_FAILED
                    assert exc_info.value.detail is not None
                    fields = exc_info.value.detail["fields"]
                    assert isinstance(fields, list)
                    assert fields[0] == {
                        "loc": ["email"],
                        "code": "invalid_email",
                        "message": "邮箱格式无效，请输入标准邮箱地址",
                    }
                    account_count = (await session.execute(select(func.count(PlatformAccount.id)))).scalar_one()
                    audit_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                    assert account_count == 0
                    assert audit_count == 0
            finally:
                await engine.dispose()

        asyncio.run(_assert_invalid_idna_rejected_without_db_side_effects())

        c_out, c_err = io.StringIO(), io.StringIO()
        assert (
            cli_main(
                [
                    "create-platform-admin",
                    "--username",
                    "idn_admin",
                    "--display-name",
                    "国际化域名管理员",
                    "--email",
                    "ops@example.xn--fiqs8s",
                ],
                settings=settings,
                stdout=c_out,
                stderr=c_err,
            )
            == 0
        )
        assert "ops@example.xn--fiqs8s" in c_out.getvalue()

        r_out, r_err = io.StringIO(), io.StringIO()
        assert (
            cli_main(
                [
                    "reset-platform-admin-password",
                    "--account",
                    "OPS@EXAMPLE.XN--FIQS8S",
                    "--operator",
                    "运维赵六",
                    "--reason",
                    "验证国际化域名邮箱大小写不敏感重置",
                ],
                settings=settings,
                stdout=r_out,
                stderr=r_err,
            )
            == 0
        )
        assert _TEMP_PWD_RE.search(r_out.getvalue()) is not None


def test_reset_password_validates_assembled_actor_description_max_255_before_mutating_db(
    platform_admin_url: str,
) -> None:
    real_user = _real_os_user()
    prefix_len = len(f"os_user={real_user}, operator=")
    max_operator_len = 255 - prefix_len
    assert max_operator_len > 0

    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)

        c_out, c_err = io.StringIO(), io.StringIO()
        assert (
            cli_main(
                [
                    "create-platform-admin",
                    "--username",
                    "len_admin",
                    "--display-name",
                    "长度边界测试",
                    "--email",
                    "len@example.com",
                ],
                settings=settings,
                stdout=c_out,
                stderr=c_err,
            )
            == 0
        )

        async def _seed_state() -> tuple[str, str, str, int]:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            now = datetime.now(UTC)
            try:
                async with factory() as session:
                    acc = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "len_admin"))
                    ).scalar_one()
                    acc.password_change_required = False
                    sess = ServerSession(
                        account_id=acc.id,
                        session_type=SessionType.PLATFORM,
                        session_version=1,
                        status=SessionStatus.ACTIVE,
                        refresh_token_hash="d" * 64,
                        idle_expires_at=now + timedelta(hours=8),
                        absolute_expires_at=now + timedelta(days=7),
                    )
                    session.add(sess)
                    await session.commit()
                    audit_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                    return str(acc.id), acc.password_hash, str(sess.id), audit_count
            finally:
                await engine.dispose()

        acc_id, orig_hash, sess_id, before_audit_count = asyncio.run(_seed_state())

        # 1. 拼装后 256 字符 → 提前报 VALIDATION_FAILED，密码/会话/审计全未变
        too_long_operator = "a" * (max_operator_len + 1)
        fail_out, fail_err = io.StringIO(), io.StringIO()
        fail_code = cli_main(
            [
                "reset-platform-admin-password",
                "--account",
                "len_admin",
                "--operator",
                too_long_operator,
                "--reason",
                "超长执行人边界测试",
            ],
            settings=settings,
            stdout=fail_out,
            stderr=fail_err,
        )
        assert fail_code != 0
        assert fail_out.getvalue() == ""
        assert "执行人" in fail_err.getvalue()
        assert "255" in fail_err.getvalue()

        async def _assert_untouched() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    with pytest.raises(AppError) as exc_info:
                        await platform_service.reset_platform_admin_password_cli(
                            session,
                            account_identifier="len_admin",
                            operator=too_long_operator,
                            reason="超长执行人边界测试",
                            os_user=real_user,
                        )
                    assert exc_info.value.code is ErrorCode.VALIDATION_FAILED
                    assert exc_info.value.detail is not None
                    fields = exc_info.value.detail["fields"]
                    assert isinstance(fields, list)
                    assert any(
                        isinstance(item, dict)
                        and item.get("loc") == ["operator"]
                        and item.get("code") == "operator_too_long"
                        for item in fields
                    )

                    acc = await session.get(PlatformAccount, acc_id)
                    sess = await session.get(ServerSession, sess_id)
                    audit_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                    assert acc is not None
                    assert acc.password_hash == orig_hash
                    assert acc.password_change_required is False
                    assert sess is not None
                    assert sess.status is SessionStatus.ACTIVE
                    assert audit_count == before_audit_count
            finally:
                await engine.dispose()

        asyncio.run(_assert_untouched())

        # 2. 拼装后恰好 255 字符 → 成功，审计 actor_description 恰好 255 字符，会话撤销
        exact_operator = "a" * max_operator_len
        ok_out, ok_err = io.StringIO(), io.StringIO()
        ok_code = cli_main(
            [
                "reset-platform-admin-password",
                "--account",
                "len_admin",
                "--operator",
                exact_operator,
                "--reason",
                "恰好255字符边界测试",
            ],
            settings=settings,
            stdout=ok_out,
            stderr=ok_err,
        )
        assert ok_code == 0
        assert ok_err.getvalue() == ""
        assert _TEMP_PWD_RE.search(ok_out.getvalue()) is not None

        async def _assert_exact_255_persisted() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    sess = await session.get(ServerSession, sess_id)
                    assert sess is not None
                    assert sess.status is SessionStatus.REVOKED
                    reset_audit = (
                        await session.execute(
                            select(PlatformAuditLog).where(
                                PlatformAuditLog.action == AuditAction.PLATFORM_ADMIN_PASSWORD_RESET.value
                            )
                        )
                    ).scalar_one()
                    assert reset_audit.actor_description is not None
                    assert len(reset_audit.actor_description) == 255
            finally:
                await engine.dispose()

        asyncio.run(_assert_exact_255_persisted())
