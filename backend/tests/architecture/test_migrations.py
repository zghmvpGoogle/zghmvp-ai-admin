import importlib
import sys
from pathlib import Path
from types import TracebackType

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import sql
from sqlalchemy.engine import URL

import scripts.check_migrations as check_migrations
from app.db.model_loader import load_models_in_package
from app.tenancy.schema_version import load_alembic_config
from scripts.check_migrations import validate_admin_url

BACKEND_DIR = Path(__file__).resolve().parents[2]
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"


def test_migration_trees_are_isolated_and_single_head() -> None:
    locations: dict[str, Path] = {}
    for section in ("platform", "tenant"):
        cfg = load_alembic_config(ALEMBIC_INI, ini_section=section)
        script_dir = ScriptDirectory.from_config(cfg)
        heads = script_dir.get_heads()
        assert len(heads) <= 1, f"迁移树 {section} 存在多个 head：{heads}"

        script_location = Path(script_dir.dir).resolve()
        assert (script_location / "versions").is_dir(), f"{section} 缺少 versions/ 目录"
        locations[section] = script_location

    assert locations["platform"] != locations["tenant"]


@pytest.mark.parametrize(
    "bad_url",
    [
        "postgresql+psycopg://postgres:postgres@localhost:5432/postgres?dbname=real_db",
        "postgresql+psycopg://postgres:postgres@localhost:5432/postgres?DBNAME=real_db",
        "postgresql+psycopg://postgres:postgres@localhost:5432/postgres?service=prod_svc",
        "postgresql+psycopg://postgres:postgres@localhost:5432/postgres?database=real_db",
    ],
)
def test_validate_admin_url_rejects_target_override_params(bad_url: str) -> None:
    with pytest.raises(ValueError, match="不得包含可覆盖目标数据库的查询参数"):
        validate_admin_url(bad_url)


def test_validate_admin_url_allows_safe_query_params() -> None:
    parsed = validate_admin_url("postgresql+psycopg://postgres:postgres@localhost:5432/postgres?sslmode=disable")
    assert parsed.database == "postgres"
    assert parsed.query == {"sslmode": "disable"}


def test_check_section_aborts_when_current_database_mismatches(monkeypatch: pytest.MonkeyPatch) -> None:
    executed_sql: list[str] = []
    alembic_calls: list[str] = []

    class _FakeScalar:
        def __init__(self, value: str) -> None:
            self._value = value

        def scalar_one(self) -> str:
            return self._value

    class _FakeConnection:
        def __init__(self, *, is_admin: bool) -> None:
            self._is_admin = is_admin

        def __enter__(self) -> _FakeConnection:
            return self

        def __exit__(
            self,
            _exc_type: type[BaseException] | None,
            _exc: BaseException | None,
            _tb: TracebackType | None,
        ) -> None:
            return None

        def execute(self, statement: object) -> _FakeScalar:
            sql = str(statement)
            executed_sql.append(sql)
            return _FakeScalar("real_prod_db" if not self._is_admin else "postgres")

        def commit(self) -> None:
            return None

    class _FakeEngine:
        def __init__(self, *, is_admin: bool) -> None:
            self._is_admin = is_admin

        def connect(self) -> _FakeConnection:
            return _FakeConnection(is_admin=self._is_admin)

        def dispose(self) -> None:
            return None

    class _FakeAdminCursor:
        def __enter__(self) -> _FakeAdminCursor:
            return self

        def __exit__(
            self,
            _exc_type: type[BaseException] | None,
            _exc: BaseException | None,
            _tb: TracebackType | None,
        ) -> None:
            return None

        def execute(self, query: sql.Composed | str) -> None:
            rendered = query.as_string(None) if isinstance(query, sql.Composed) else str(query)
            executed_sql.append(rendered)

    class _FakeAdminConn:
        def __enter__(self) -> _FakeAdminConn:
            return self

        def __exit__(
            self,
            _exc_type: type[BaseException] | None,
            _exc: BaseException | None,
            _tb: TracebackType | None,
        ) -> None:
            return None

        def cursor(self) -> _FakeAdminCursor:
            return _FakeAdminCursor()

    def _fake_psycopg_connect(*_args: object, **_kwargs: object) -> _FakeAdminConn:
        return _FakeAdminConn()

    def _fake_create_engine(url: URL, **_kwargs: object) -> _FakeEngine:
        return _FakeEngine(is_admin=(url.database == "postgres"))

    def _fail_upgrade(_cfg: Config, _rev: str) -> None:
        alembic_calls.append("upgrade")

    def _fail_check(_cfg: Config) -> None:
        alembic_calls.append("check")

    monkeypatch.setattr(check_migrations.psycopg, "connect", _fake_psycopg_connect)
    monkeypatch.setattr(check_migrations, "create_migration_sync_engine", _fake_create_engine)
    monkeypatch.setattr(check_migrations.command, "upgrade", _fail_upgrade)
    monkeypatch.setattr(check_migrations.command, "check", _fail_check)

    admin_url = validate_admin_url("postgresql+psycopg://postgres:postgres@localhost:5432/postgres")
    with pytest.raises(RuntimeError, match="不一致，已中止迁移检查"):
        check_migrations._check_section(admin_url, "platform")

    assert alembic_calls == []
    assert any(sql.startswith('CREATE DATABASE "alembic_check_platform_') for sql in executed_sql)
    assert any("SELECT current_database()" in sql for sql in executed_sql)
    assert any(sql.startswith('DROP DATABASE IF EXISTS "alembic_check_platform_') for sql in executed_sql)


def test_model_loader_loads_nested_models_and_skips_only_root_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_a = tmp_path / "_probe_db_a"
    nested = pkg_a / "accounts"
    pkg_b = tmp_path / "_probe_db_b"
    nested.mkdir(parents=True)
    pkg_b.mkdir()
    (pkg_a / "__init__.py").write_text("", encoding="utf-8")
    (pkg_a / "base.py").write_text("LOADED = 'root_base'\n", encoding="utf-8")
    (pkg_a / "models.py").write_text("LOADED = 'root_models'\n", encoding="utf-8")
    (pkg_a / "sample_entity.py").write_text("REGISTERED = True\n", encoding="utf-8")
    (nested / "__init__.py").write_text("", encoding="utf-8")
    (nested / "models.py").write_text("REGISTERED = True\n", encoding="utf-8")
    (nested / "base.py").write_text("REGISTERED = True\n", encoding="utf-8")
    (pkg_b / "__init__.py").write_text("", encoding="utf-8")
    (pkg_b / "other_entity.py").write_text("REGISTERED = True\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        mod_a = importlib.import_module("_probe_db_a")
        loaded = set(load_models_in_package(mod_a))
        assert loaded == {
            "_probe_db_a.sample_entity",
            "_probe_db_a.accounts",
            "_probe_db_a.accounts.models",
            "_probe_db_a.accounts.base",
        }
        assert "_probe_db_a.base" not in sys.modules
        assert "_probe_db_a.models" not in sys.modules
        assert "_probe_db_a.accounts.models" in sys.modules
        assert "_probe_db_b.other_entity" not in sys.modules
    finally:
        for name in list(sys.modules):
            if name.startswith(("_probe_db_a", "_probe_db_b")):
                sys.modules.pop(name, None)
