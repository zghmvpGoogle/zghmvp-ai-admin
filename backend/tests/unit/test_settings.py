from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.settings import AppEnv, SettingsError, load_settings
from app.main import create_app

_VALID_URL = "postgresql+psycopg://postgres:postgres@localhost:5432/platform_test"
_VALID_KEY = "a" * 32


def test_load_settings_succeeds_with_valid_env() -> None:
    settings = load_settings(
        env={
            "PLATFORM_DATABASE_URL": _VALID_URL,
            "TOKEN_SIGNING_KEY": _VALID_KEY,
            "APP_ENV": "development",
        },
        env_file=None,
    )
    assert settings.platform_database_url == _VALID_URL
    assert settings.token_signing_key.get_secret_value() == _VALID_KEY
    assert settings.app_env is AppEnv.DEVELOPMENT
    assert _VALID_KEY not in repr(settings)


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
        "not-a-valid-url",
    ],
)
def test_load_settings_rejects_non_psycopg_postgres_url(bad_url: str) -> None:
    with pytest.raises(SettingsError, match="PLATFORM_DATABASE_URL"):
        load_settings(
            env={
                "PLATFORM_DATABASE_URL": bad_url,
                "TOKEN_SIGNING_KEY": _VALID_KEY,
                "APP_ENV": "test",
            },
            env_file=None,
        )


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


def test_load_settings_reads_dotenv_and_env_overrides(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "\n".join(
            [
                "# 注释行",
                f'PLATFORM_DATABASE_URL="{_VALID_URL}"',
                f"export TOKEN_SIGNING_KEY='{_VALID_KEY}'",
                "APP_ENV=development",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    from_file = load_settings(env={}, env_file=dotenv)
    assert from_file.platform_database_url == _VALID_URL
    assert from_file.app_env is AppEnv.DEVELOPMENT

    overridden = load_settings(env={"APP_ENV": "production"}, env_file=dotenv)
    assert overridden.app_env is AppEnv.PRODUCTION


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
