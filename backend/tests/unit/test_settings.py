import base64
import os
import stat
import traceback
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings, SettingsError, load_settings
from app.main import create_app

_DB_SECRET_PASSWORD = "db_super_secret_pw_9981"
_VALID_URL = f"postgresql+psycopg://postgres:{_DB_SECRET_PASSWORD}@localhost:5432/platform_test"
_VALID_KEY = "a" * 32
_VALID_ENC_KEY = generate_encryption_key()


def test_load_settings_succeeds_and_hides_all_secrets_in_repr_and_str(tmp_path: Path) -> None:
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir()
    settings = load_settings(
        env={
            "PLATFORM_DATABASE_URL": _VALID_URL,
            "TOKEN_SIGNING_KEY": _VALID_KEY,
            "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
            "APP_ENV": "development",
            "FILE_STORAGE_ROOT": str(storage_dir),
            "FILE_DELIVERY_MODE": "direct",
        },
        env_file=None,
    )
    assert settings.platform_database_url.get_secret_value() == _VALID_URL
    assert settings.token_signing_key.get_secret_value() == _VALID_KEY
    assert settings.config_encryption_key.get_secret_value() == _VALID_ENC_KEY
    assert settings.app_env is AppEnv.DEVELOPMENT
    assert settings.file_storage_root == storage_dir.resolve()
    assert settings.file_delivery_mode is FileDeliveryMode.DIRECT
    assert _VALID_KEY not in repr(settings)
    assert _VALID_KEY not in str(settings)
    assert _VALID_ENC_KEY not in repr(settings)
    assert _VALID_ENC_KEY not in str(settings)
    assert _DB_SECRET_PASSWORD not in repr(settings)
    assert _DB_SECRET_PASSWORD not in str(settings)


def test_direct_settings_construction_enforces_same_validators(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="32 字节"):
        Settings(
            platform_database_url=SecretStr(_VALID_URL),
            token_signing_key=SecretStr("a" * 31),
            config_encryption_key=SecretStr(_VALID_ENC_KEY),
            app_env=AppEnv.TEST,
            file_storage_root=tmp_path,
        )

    with pytest.raises(ValidationError, match="CONFIG_ENCRYPTION_KEY"):
        Settings(
            platform_database_url=SecretStr(_VALID_URL),
            token_signing_key=SecretStr(_VALID_KEY),
            config_encryption_key=SecretStr("not-valid-base64"),
            app_env=AppEnv.TEST,
            file_storage_root=tmp_path,
        )

    with pytest.raises(ValidationError, match="PLATFORM_DATABASE_URL"):
        Settings(
            platform_database_url=SecretStr("sqlite:///tmp/illegal.db"),
            token_signing_key=SecretStr(_VALID_KEY),
            config_encryption_key=SecretStr(_VALID_ENC_KEY),
            app_env=AppEnv.TEST,
            file_storage_root=tmp_path,
        )

    with pytest.raises(ValidationError, match="PLATFORM_DATABASE_URL") as exc_info:
        Settings(
            platform_database_url=SecretStr(f"postgresql+psycopg://u:{_DB_SECRET_PASSWORD}@localhost:x/platform"),
            token_signing_key=SecretStr(_VALID_KEY),
            config_encryption_key=SecretStr(_VALID_ENC_KEY),
            app_env=AppEnv.TEST,
            file_storage_root=tmp_path,
        )
    assert _DB_SECRET_PASSWORD not in str(exc_info.value)


def test_model_validate_raw_strings_never_echo_canary_in_error_or_traceback(tmp_path: Path) -> None:
    canary = "CANARY"

    bad_db_payload = {
        "platform_database_url": f"postgresql+psycopg://u:{canary}@h:x/d",
        "token_signing_key": _VALID_KEY,
        "config_encryption_key": _VALID_ENC_KEY,
        "app_env": "test",
        "file_storage_root": str(tmp_path),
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

    bad_key_payload = {
        "platform_database_url": _VALID_URL,
        "token_signing_key": canary,
        "config_encryption_key": _VALID_ENC_KEY,
        "app_env": "test",
        "file_storage_root": str(tmp_path),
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

    bad_enc_payload = {
        "platform_database_url": _VALID_URL,
        "token_signing_key": _VALID_KEY,
        "config_encryption_key": canary,
        "app_env": "test",
        "file_storage_root": str(tmp_path),
    }
    enc_err_text = ""
    enc_tb_text = ""
    try:
        Settings.model_validate(bad_enc_payload)
    except ValidationError as exc:
        enc_err_text = str(exc)
        enc_tb_text = traceback.format_exc()
    assert "CONFIG_ENCRYPTION_KEY" in enc_err_text
    assert canary not in enc_err_text
    assert canary not in enc_tb_text


@pytest.mark.parametrize(
    "missing_key",
    [
        "PLATFORM_DATABASE_URL",
        "TOKEN_SIGNING_KEY",
        "CONFIG_ENCRYPTION_KEY",
        "APP_ENV",
        "FILE_STORAGE_ROOT",
        "FILE_DELIVERY_MODE",
    ],
)
def test_load_settings_fails_when_required_var_missing_or_blank(missing_key: str, tmp_path: Path) -> None:
    base = {
        "PLATFORM_DATABASE_URL": _VALID_URL,
        "TOKEN_SIGNING_KEY": _VALID_KEY,
        "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
        "APP_ENV": "test",
        "FILE_STORAGE_ROOT": str(tmp_path),
        "FILE_DELIVERY_MODE": "direct",
    }
    without_key = {k: v for k, v in base.items() if k != missing_key}
    with pytest.raises(SettingsError, match=missing_key):
        load_settings(env=without_key, env_file=None)

    blank_env = {**base, missing_key: "   "}
    with pytest.raises(SettingsError, match=missing_key):
        load_settings(env=blank_env, env_file=None)


@pytest.mark.parametrize(
    "bad_enc_key",
    [
        "not-base64!!!",
        base64.urlsafe_b64encode(b"1" * 16).decode("ascii"),
        base64.urlsafe_b64encode(b"1" * 31).decode("ascii"),
        base64.urlsafe_b64encode(b"1" * 33).decode("ascii"),
        base64.b64encode(b"\xff" * 32).decode("ascii"),  # 非 URL 安全（含 + /）
    ],
)
def test_c3_load_settings_rejects_invalid_or_wrong_length_config_encryption_key(
    bad_enc_key: str,
    tmp_path: Path,
) -> None:
    with pytest.raises(SettingsError, match="CONFIG_ENCRYPTION_KEY"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": _VALID_URL,
                "TOKEN_SIGNING_KEY": _VALID_KEY,
                "CONFIG_ENCRYPTION_KEY": bad_enc_key,
                "APP_ENV": "test",
                "FILE_STORAGE_ROOT": str(tmp_path),
                "FILE_DELIVERY_MODE": "direct",
            },
            env_file=None,
        )


def test_file_storage_root_rejects_nonexistent_file_or_unwritable_directory(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does_not_exist"
    with pytest.raises(SettingsError, match="FILE_STORAGE_ROOT 不存在"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": _VALID_URL,
                "TOKEN_SIGNING_KEY": _VALID_KEY,
                "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
                "APP_ENV": "test",
                "FILE_STORAGE_ROOT": str(missing_dir),
                "FILE_DELIVERY_MODE": "direct",
            },
            env_file=None,
        )

    regular_file = tmp_path / "not_a_dir.txt"
    regular_file.write_text("x", encoding="utf-8")
    with pytest.raises(SettingsError, match="FILE_STORAGE_ROOT 不是目录"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": _VALID_URL,
                "TOKEN_SIGNING_KEY": _VALID_KEY,
                "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
                "APP_ENV": "test",
                "FILE_STORAGE_ROOT": str(regular_file),
                "FILE_DELIVERY_MODE": "direct",
            },
            env_file=None,
        )

    if os.geteuid() != 0:
        readonly_dir = tmp_path / "readonly_storage"
        readonly_dir.mkdir()
        readonly_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        try:
            with pytest.raises(SettingsError, match="FILE_STORAGE_ROOT 不可写"):
                load_settings(
                    env={
                        "PLATFORM_DATABASE_URL": _VALID_URL,
                        "TOKEN_SIGNING_KEY": _VALID_KEY,
                        "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
                        "APP_ENV": "test",
                        "FILE_STORAGE_ROOT": str(readonly_dir),
                        "FILE_DELIVERY_MODE": "direct",
                    },
                    env_file=None,
                )
        finally:
            readonly_dir.chmod(stat.S_IRWXU)


def test_load_settings_rejects_signing_key_shorter_than_32_bytes(tmp_path: Path) -> None:
    with pytest.raises(SettingsError, match="32 字节"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": _VALID_URL,
                "TOKEN_SIGNING_KEY": "a" * 31,
                "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
                "APP_ENV": "production",
                "FILE_STORAGE_ROOT": str(tmp_path),
                "FILE_DELIVERY_MODE": "x_accel",
            },
            env_file=None,
        )

    with pytest.raises(SettingsError, match="32 字节"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": _VALID_URL,
                "TOKEN_SIGNING_KEY": "密" * 10,
                "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
                "APP_ENV": "production",
                "FILE_STORAGE_ROOT": str(tmp_path),
                "FILE_DELIVERY_MODE": "x_accel",
            },
            env_file=None,
        )

    ok = load_settings(
        env={
            "PLATFORM_DATABASE_URL": _VALID_URL,
            "TOKEN_SIGNING_KEY": "密" * 11,
            "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
            "APP_ENV": "production",
            "FILE_STORAGE_ROOT": str(tmp_path),
            "FILE_DELIVERY_MODE": "x_accel",
        },
        env_file=None,
    )
    assert ok.file_delivery_mode is FileDeliveryMode.X_ACCEL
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
def test_load_settings_rejects_invalid_or_non_psycopg_url_without_leaking_password(
    bad_url: str, tmp_path: Path
) -> None:
    with pytest.raises(SettingsError, match="PLATFORM_DATABASE_URL") as exc_info:
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": bad_url,
                "TOKEN_SIGNING_KEY": _VALID_KEY,
                "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
                "APP_ENV": "test",
                "FILE_STORAGE_ROOT": str(tmp_path),
                "FILE_DELIVERY_MODE": "direct",
            },
            env_file=None,
        )
    assert _DB_SECRET_PASSWORD not in str(exc_info.value)


def test_load_settings_rejects_invalid_app_env(tmp_path: Path) -> None:
    with pytest.raises(SettingsError, match="APP_ENV"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": _VALID_URL,
                "TOKEN_SIGNING_KEY": _VALID_KEY,
                "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
                "APP_ENV": "staging",
                "FILE_STORAGE_ROOT": str(tmp_path),
                "FILE_DELIVERY_MODE": "direct",
            },
            env_file=None,
        )

    with pytest.raises(SettingsError, match="FILE_DELIVERY_MODE"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": _VALID_URL,
                "TOKEN_SIGNING_KEY": _VALID_KEY,
                "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
                "APP_ENV": "test",
                "FILE_STORAGE_ROOT": str(tmp_path),
                "FILE_DELIVERY_MODE": "s3",
            },
            env_file=None,
        )


def test_load_settings_parses_dotenv_quotes_inline_comments_and_hash_in_value(tmp_path: Path) -> None:
    storage_dir = tmp_path / "dotenv_storage"
    storage_dir.mkdir()

    short_key_dotenv = tmp_path / "short.env"
    short_key_dotenv.write_text(
        "\n".join(
            [
                f'PLATFORM_DATABASE_URL="{_VALID_URL}"  # platform db',
                'TOKEN_SIGNING_KEY="x"  # deployment signing key comment longer than 32 bytes',
                f'CONFIG_ENCRYPTION_KEY="{_VALID_ENC_KEY}"  # enc key',
                "APP_ENV=development # local dev",
                f'FILE_STORAGE_ROOT="{storage_dir}" # storage',
                "FILE_DELIVERY_MODE=direct # delivery",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SettingsError, match="当前 1 字节"):
        load_settings(env={}, env_file=short_key_dotenv)

    key_with_hash = "abc#1234567890123456789012345678"
    valid_dotenv = tmp_path / "valid.env"
    valid_dotenv.write_text(
        "\n".join(
            [
                "# 整行注释",
                f'PLATFORM_DATABASE_URL="{_VALID_URL}"  # db comment',
                f"export TOKEN_SIGNING_KEY='{key_with_hash}'  # key comment",
                f'CONFIG_ENCRYPTION_KEY="{_VALID_ENC_KEY}"  # enc key',
                "APP_ENV=development # env comment",
                f'FILE_STORAGE_ROOT="{storage_dir}" # storage dir',
                "FILE_DELIVERY_MODE=direct # delivery mode",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    from_file = load_settings(env={}, env_file=valid_dotenv)
    assert from_file.platform_database_url.get_secret_value() == _VALID_URL
    assert from_file.token_signing_key.get_secret_value() == key_with_hash
    assert from_file.config_encryption_key.get_secret_value() == _VALID_ENC_KEY
    assert from_file.app_env is AppEnv.DEVELOPMENT
    assert from_file.file_storage_root == storage_dir.resolve()

    overridden = load_settings(env={"APP_ENV": "production"}, env_file=valid_dotenv)
    assert overridden.app_env is AppEnv.PRODUCTION

    unclosed_dotenv = tmp_path / "unclosed.env"
    unclosed_dotenv.write_text(f'TOKEN_SIGNING_KEY="{_VALID_KEY}\n', encoding="utf-8")
    with pytest.raises(SettingsError, match="引号未闭合"):
        load_settings(env={}, env_file=unclosed_dotenv)


def test_app_startup_fails_fast_when_settings_missing_or_short_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for key in (
        "PLATFORM_DATABASE_URL",
        "TOKEN_SIGNING_KEY",
        "CONFIG_ENCRYPTION_KEY",
        "APP_ENV",
        "FILE_STORAGE_ROOT",
        "FILE_DELIVERY_MODE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SettingsError, match="缺少必需的启动配置"), TestClient(create_app(env_file=None)):
        pass

    monkeypatch.setenv("PLATFORM_DATABASE_URL", _VALID_URL)
    monkeypatch.setenv("TOKEN_SIGNING_KEY", "too-short")
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", _VALID_ENC_KEY)
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("FILE_STORAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("FILE_DELIVERY_MODE", "direct")

    with pytest.raises(SettingsError, match="32 字节"), TestClient(create_app(env_file=None)):
        pass

    monkeypatch.setenv("TOKEN_SIGNING_KEY", _VALID_KEY)
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", "invalid-key")
    with pytest.raises(SettingsError, match="CONFIG_ENCRYPTION_KEY"), TestClient(create_app(env_file=None)):
        pass

    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", _VALID_ENC_KEY)
    monkeypatch.setenv("FILE_STORAGE_ROOT", str(tmp_path / "nonexistent_dir"))
    with pytest.raises(SettingsError, match="FILE_STORAGE_ROOT 不存在"), TestClient(create_app(env_file=None)):
        pass


def test_renderer_service_url_validation_accepts_sidecar_and_rejects_untrusted_hosts(tmp_path: Path) -> None:
    base = {
        "PLATFORM_DATABASE_URL": _VALID_URL,
        "TOKEN_SIGNING_KEY": _VALID_KEY,
        "CONFIG_ENCRYPTION_KEY": _VALID_ENC_KEY,
        "APP_ENV": "production",
        "FILE_STORAGE_ROOT": str(tmp_path),
        "FILE_DELIVERY_MODE": "direct",
    }
    valid = load_settings(env={**base, "RENDERER_SERVICE_URL": "http://renderer:8090/"}, env_file=None)
    assert valid.renderer_service_url == "http://renderer:8090"

    loopback = load_settings(env={**base, "RENDERER_SERVICE_URL": "http://127.0.0.1:8090"}, env_file=None)
    assert loopback.renderer_service_url == "http://127.0.0.1:8090"

    empty = load_settings(env={**base, "RENDERER_SERVICE_URL": "   "}, env_file=None)
    assert empty.renderer_service_url is None

    for bad_url in (
        "https://renderer:8090",
        "http://evil.example.com:8090",
        "http://user:pass@renderer:8090",
        "http://renderer:8090/render/png",
        "http://renderer:8090?foo=bar",
    ):
        with pytest.raises(SettingsError, match="RENDERER_SERVICE_URL"):
            load_settings(env={**base, "RENDERER_SERVICE_URL": bad_url}, env_file=None)
