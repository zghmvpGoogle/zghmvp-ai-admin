import traceback
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from app.core.settings import AppEnv, Settings, SettingsError, load_settings
from app.main import create_app

_DB_SECRET_PASSWORD = "db_super_secret_pw_9981"
_VALID_URL = f"postgresql+psycopg://postgres:{_DB_SECRET_PASSWORD}@localhost:5432/platform_test"
_VALID_KEY = "a" * 32


def test_load_settings_succeeds_and_hides_both_secrets_in_repr_and_str() -> None:
    settings = load_settings(
        env={
            "PLATFORM_DATABASE_URL": _VALID_URL,
            "TOKEN_SIGNING_KEY": _VALID_KEY,
            "APP_ENV": "development",
        },
        env_file=None,
    )
    assert settings.platform_database_url.get_secret_value() == _VALID_URL
    assert settings.token_signing_key.get_secret_value() == _VALID_KEY
    assert settings.app_env is AppEnv.DEVELOPMENT
    assert _VALID_KEY not in repr(settings)
    assert _VALID_KEY not in str(settings)
    assert _DB_SECRET_PASSWORD not in repr(settings)
    assert _DB_SECRET_PASSWORD not in str(settings)


def test_direct_settings_construction_enforces_same_validators() -> None:
    with pytest.raises(ValidationError, match="32 字节"):
        Settings(
            platform_database_url=SecretStr(_VALID_URL),
            token_signing_key=SecretStr("a" * 31),
            app_env=AppEnv.TEST,
        )

    with pytest.raises(ValidationError, match="PLATFORM_DATABASE_URL"):
        Settings(
            platform_database_url=SecretStr("sqlite:///tmp/illegal.db"),
            token_signing_key=SecretStr(_VALID_KEY),
            app_env=AppEnv.TEST,
        )

    with pytest.raises(ValidationError, match="PLATFORM_DATABASE_URL") as exc_info:
        Settings(
            platform_database_url=SecretStr(f"postgresql+psycopg://u:{_DB_SECRET_PASSWORD}@localhost:x/platform"),
            token_signing_key=SecretStr(_VALID_KEY),
            app_env=AppEnv.TEST,
        )
    assert _DB_SECRET_PASSWORD not in str(exc_info.value)


def test_model_validate_raw_strings_never_echo_canary_in_error_or_traceback() -> None:
    canary = "CANARY"

    # 1. 非法 DB URL 原始字符串传入 model_validate：str(exc) 与 traceback.format_exc() 均不含 CANARY
    bad_db_payload = {
        "platform_database_url": f"postgresql+psycopg://u:{canary}@h:x/d",
        "token_signing_key": _VALID_KEY,
        "app_env": "test",
    }
    url_err_text = ""
    url_tb_text = ""
    try:
        Settings.model_validate(bad_db_payload)
    except ValidationError as exc:
        url_err_text = str(exc)
        url_tb_text = traceback.format_exc()
    assert "platform_database_url" in url_err_text
    assert "格式无效" in url_err_text
    assert canary not in url_err_text
    assert canary not in url_tb_text

    # 2. 短密钥原始字符串传入 model_validate：str(exc) 与 traceback.format_exc() 均不含 CANARY
    bad_key_payload = {
        "platform_database_url": _VALID_URL,
        "token_signing_key": canary,
        "app_env": "test",
    }
    key_err_text = ""
    key_tb_text = ""
    try:
        Settings.model_validate(bad_key_payload)
    except ValidationError as exc:
        key_err_text = str(exc)
        key_tb_text = traceback.format_exc()
    assert "token_signing_key" in key_err_text
    assert "32 字节" in key_err_text
    assert canary not in key_err_text
    assert canary not in key_tb_text


@pytest.mark.parametrize("missing_key", ["PLATFORM_DATABASE_URL", "TOKEN_SIGNING_KEY", "APP_ENV"])
def test_load_settings_fails_when_required_var_missing_or_blank(missing_key: str) -> None:
    base = {
        "PLATFORM_DATABASE_URL": _VALID_URL,
        "TOKEN_SIGNING_KEY": _VALID_KEY,
        "APP_ENV": "test",
    }
    without_key = {k: v for k, v in base.items() if k != missing_key}
    with pytest.raises(SettingsError, match=missing_key):
        load_settings(env=without_key, env_file=None)

    blank_env = {**base, missing_key: "   "}
    with pytest.raises(SettingsError, match=missing_key):
        load_settings(env=blank_env, env_file=None)


def test_load_settings_rejects_signing_key_shorter_than_32_bytes() -> None:
    with pytest.raises(SettingsError, match="32 字节"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": _VALID_URL,
                "TOKEN_SIGNING_KEY": "a" * 31,
                "APP_ENV": "production",
            },
            env_file=None,
        )

    # 10 个中文字符 = 30 字节 -> 拒绝；11 个中文字符 = 33 字节 -> 通过
    with pytest.raises(SettingsError, match="32 字节"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": _VALID_URL,
                "TOKEN_SIGNING_KEY": "密" * 10,
                "APP_ENV": "production",
            },
            env_file=None,
        )

    ok = load_settings(
        env={
            "PLATFORM_DATABASE_URL": _VALID_URL,
            "TOKEN_SIGNING_KEY": "密" * 11,
            "APP_ENV": "production",
        },
        env_file=None,
    )
    assert len(ok.token_signing_key.get_secret_value().encode("utf-8")) == 33


@pytest.mark.parametrize(
    "bad_url",
    [
        "sqlite:///tmp/test.db",
        "postgresql+psycopg2://postgres:postgres@localhost:5432/platform",
        f"postgresql+psycopg://postgres:{_DB_SECRET_PASSWORD}@localhost:x/platform",
        "not-a-valid-url",
    ],
)
def test_load_settings_rejects_invalid_or_non_psycopg_url_without_leaking_password(bad_url: str) -> None:
    with pytest.raises(SettingsError, match="PLATFORM_DATABASE_URL") as exc_info:
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": bad_url,
                "TOKEN_SIGNING_KEY": _VALID_KEY,
                "APP_ENV": "test",
            },
            env_file=None,
        )
    assert _DB_SECRET_PASSWORD not in str(exc_info.value)


def test_load_settings_rejects_invalid_app_env() -> None:
    with pytest.raises(SettingsError, match="APP_ENV"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": _VALID_URL,
                "TOKEN_SIGNING_KEY": _VALID_KEY,
                "APP_ENV": "staging",
            },
            env_file=None,
        )


def test_load_settings_parses_dotenv_quotes_inline_comments_and_hash_in_value(tmp_path: Path) -> None:
    # 带引号短密钥 + 长行尾注释：真实值只有 1 字节，不得把注释算作密钥长度
    short_key_dotenv = tmp_path / "short.env"
    short_key_dotenv.write_text(
        "\n".join(
            [
                f'PLATFORM_DATABASE_URL="{_VALID_URL}"  # platform db',
                'TOKEN_SIGNING_KEY="x"  # deployment signing key comment longer than 32 bytes',
                "APP_ENV=development # local dev",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SettingsError, match="当前 1 字节"):
        load_settings(env={}, env_file=short_key_dotenv)

    # 带引号合法 32 字节密钥（值内含 #）+ 行尾注释：保留值内 # 并忽略行尾注释
    key_with_hash = "abc#1234567890123456789012345678"
    valid_dotenv = tmp_path / "valid.env"
    valid_dotenv.write_text(
        "\n".join(
            [
                "# 整行注释",
                f'PLATFORM_DATABASE_URL="{_VALID_URL}"  # db comment',
                f"export TOKEN_SIGNING_KEY='{key_with_hash}'  # key comment",
                "APP_ENV=development # env comment",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    from_file = load_settings(env={}, env_file=valid_dotenv)
    assert from_file.platform_database_url.get_secret_value() == _VALID_URL
    assert from_file.token_signing_key.get_secret_value() == key_with_hash
    assert from_file.app_env is AppEnv.DEVELOPMENT

    overridden = load_settings(env={"APP_ENV": "production"}, env_file=valid_dotenv)
    assert overridden.app_env is AppEnv.PRODUCTION

    # 未闭合引号明确报中文错
    unclosed_dotenv = tmp_path / "unclosed.env"
    unclosed_dotenv.write_text(f'TOKEN_SIGNING_KEY="{_VALID_KEY}\n', encoding="utf-8")
    with pytest.raises(SettingsError, match="引号未闭合"):
        load_settings(env={}, env_file=unclosed_dotenv)


def test_app_startup_fails_fast_when_settings_missing_or_short_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for key in ("PLATFORM_DATABASE_URL", "TOKEN_SIGNING_KEY", "APP_ENV"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SettingsError, match="缺少必需的启动配置"), TestClient(create_app(env_file=None)):
        pass

    monkeypatch.setenv("PLATFORM_DATABASE_URL", _VALID_URL)
    monkeypatch.setenv("TOKEN_SIGNING_KEY", "too-short")
    monkeypatch.setenv("APP_ENV", "test")

    with pytest.raises(SettingsError, match="32 字节"), TestClient(create_app(env_file=None)):
        pass
