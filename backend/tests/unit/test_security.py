"""密码原语单元测试：Argon2id 哈希/校验/参数升级重算、等耗时假校验、密码规则与随机生成。"""

import asyncio
import time

import argon2
import pytest

from app.core.config_registry import (
    PASSWORD_FORBID_SAME_AS_CURRENT_KEY,
    PASSWORD_FORBID_USERNAME_KEY,
    PASSWORD_MAX_LENGTH_KEY,
    PASSWORD_MIN_CHAR_CLASSES_KEY,
    PASSWORD_MIN_LENGTH_KEY,
    get_config_value,
)
from app.core.errors import AppError, ErrorCode
from app.core.security import (
    check_needs_rehash,
    generate_temporary_password,
    hash_password,
    hash_password_async,
    validate_password_policy,
    verify_dummy_password,
    verify_dummy_password_async,
    verify_password,
    verify_password_async,
)


def test_argon2id_hash_verify_and_rehash_upgrade() -> None:
    plain = "Secure#Pass2026!"
    hashed = hash_password(plain)

    assert hashed.startswith("$argon2id$")
    assert plain not in hashed
    assert verify_password(plain, hashed) is True
    assert verify_password("Wrong#Pass2026!", hashed) is False
    assert check_needs_rehash(hashed) is False

    # 参数落后的 Argon2id 哈希：仍能校验通过，且 check_needs_rehash 返回 True
    legacy_hasher = argon2.PasswordHasher(
        time_cost=1,
        memory_cost=1024,
        parallelism=1,
        type=argon2.Type.ID,
    )
    legacy_hash = legacy_hasher.hash(plain)
    assert verify_password(plain, legacy_hash) is True
    assert check_needs_rehash(legacy_hash) is True

    upgraded_hash = hash_password(plain)
    assert check_needs_rehash(upgraded_hash) is False
    assert verify_password(plain, upgraded_hash) is True


def test_async_thread_pool_wrappers_and_dummy_verify_timing() -> None:
    async def _scenario() -> None:
        plain = "Async#Secret99"
        hashed = await hash_password_async(plain)
        assert hashed.startswith("$argon2id$")
        assert await verify_password_async(plain, hashed) is True
        assert await verify_password_async("Other#Secret99", hashed) is False

        # 账号不存在时的假校验恒返回 False，且执行真实 Argon2id 校验具备等价耗时
        t0 = time.perf_counter()
        real_mismatch = await verify_password_async("Wrong#Secret99", hashed)
        real_elapsed = time.perf_counter() - t0

        t1 = time.perf_counter()
        dummy_result = await verify_dummy_password_async("Wrong#Secret99")
        dummy_elapsed = time.perf_counter() - t1

        assert real_mismatch is False
        assert dummy_result is False
        assert verify_dummy_password(plain) is False
        # 假校验耗时应与真实 Argon2id 校验同量级（至少不低于真实耗时的 20%）
        assert dummy_elapsed >= real_elapsed * 0.2

    asyncio.run(_scenario())


def test_password_policy_accepts_valid_passwords_matching_q7_defaults() -> None:
    assert get_config_value(PASSWORD_MIN_LENGTH_KEY) == 10
    assert get_config_value(PASSWORD_MAX_LENGTH_KEY) == 128
    assert get_config_value(PASSWORD_MIN_CHAR_CLASSES_KEY) == 3
    assert get_config_value(PASSWORD_FORBID_USERNAME_KEY) is True
    assert get_config_value(PASSWORD_FORBID_SAME_AS_CURRENT_KEY) is True

    # 刚好 10 位，含大写+小写+数字（3 类）
    validate_password_policy("Abcdef1234", username="ops_admin", current_password="Old#Password1")
    # 刚好 128 位，含小写+数字+符号（3 类）
    validate_password_policy("a" * 126 + "1!", username="ops_admin")


@pytest.mark.parametrize(
    ("candidate", "username", "current_password", "expected_code"),
    [
        ("Short1!a", None, None, "password_too_short"),
        ("A" * 127 + "a1", None, None, "password_too_long"),
        ("abcdefghij", None, None, "password_char_classes_insufficient"),
        ("abcdef1234", None, None, "password_char_classes_insufficient"),
        ("Abcdefghij", None, None, "password_char_classes_insufficient"),
        # 空格不计入符号类
        ("abcdef 1234", None, None, "password_char_classes_insufficient"),
        # 包含用户名（不区分大小写）
        ("MyAdmin_01#99", "admin_01", None, "password_contains_username"),
        ("prefixADMINsuffix1!", "Admin", None, "password_contains_username"),
        # 与当前密码相同
        ("Same#Pass2026", "ops_user", "Same#Pass2026", "password_same_as_current"),
    ],
)
def test_password_policy_rejects_violations_with_field_targeted_validation_error(
    candidate: str,
    username: str | None,
    current_password: str | None,
    expected_code: str,
) -> None:
    with pytest.raises(AppError) as exc_info:
        validate_password_policy(
            candidate,
            username=username,
            current_password=current_password,
            field_name="new_password",
        )

    err = exc_info.value
    assert err.code is ErrorCode.VALIDATION_FAILED
    assert err.status_code == 422
    assert err.detail is not None
    fields = err.detail["fields"]
    assert isinstance(fields, list)
    assert any(
        isinstance(item, dict) and item.get("loc") == ["new_password"] and item.get("code") == expected_code
        for item in fields
    )


def test_generate_temporary_password_always_satisfies_policy_and_is_random() -> None:
    generated = [generate_temporary_password(username="admin_ops") for _ in range(20)]
    # 20 次生成均不重复
    assert len(set(generated)) == 20
    for pwd in generated:
        validate_password_policy(pwd, username="admin_ops")
        assert 10 <= len(pwd) <= 128
        assert "admin_ops" not in pwd.lower()
