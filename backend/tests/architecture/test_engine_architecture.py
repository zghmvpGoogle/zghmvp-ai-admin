"""计算引擎架构守卫测试（INV-3）：验证 app/engine/** 纯净分层隔离与禁止逐行循环/map_elements。"""

from pathlib import Path

from tests.architecture.import_rules import (
    collect_engine_row_loop_violations,
    collect_imports,
    engine_purity_violations,
)

BACKEND_DIR = Path(__file__).resolve().parents[2]
ENGINE_DIR = BACKEND_DIR / "app" / "engine"


def _write_tree(root: Path, files: dict[str, str], *, package_dir: str = "app") -> Path:
    pkg_root = root / package_dir
    for rel, content in files.items():
        target = pkg_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return pkg_root


def test_real_engine_package_is_pure_and_vectorized() -> None:
    """真实仓库 app/engine/** 必须 0 违背分层隔离（R9）且 0 调用 map_elements/map_rows/iter_rows（R10）。"""
    assert ENGINE_DIR.is_dir(), "缺少 backend/app/engine 目录"
    edges = collect_imports(ENGINE_DIR, "app.engine")
    assert engine_purity_violations(edges) == []
    assert collect_engine_row_loop_violations(ENGINE_DIR, "app.engine") == []


def test_engine_purity_guard_catches_forbidden_layer_imports(tmp_path: Path) -> None:
    """R9 反向验证：app/engine 导入 fastapi/modules/auth/tenancy/db/tasks/notifications 均被拦截。"""
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "engine/__init__.py": "",
            "engine/bad_web.py": "from fastapi import APIRouter\n",
            "engine/bad_mod.py": "from app.modules.data_sources import service\n",
            "engine/bad_auth.py": "from app.auth.permissions import PERMISSION_CATALOG\n",
            "engine/bad_tenancy.py": "from app.tenancy import tenant_database_name\n",
            "engine/bad_db.py": "from app.db.tenant.data_sources import TenantDataSource\n",
            "engine/bad_tasks.py": "from app.tasks.dispatch import enqueue_tenant_task\n",
            "engine/bad_notify.py": "from app.notifications import notify\n",
            "engine/ok_pure.py": "import polars as pl\nimport duckdb\nfrom pydantic import BaseModel\n",
        },
    )
    violations = engine_purity_violations(collect_imports(app_root / "engine", "app.engine"))
    for bad_mod in (
        "app.engine.bad_web",
        "app.engine.bad_mod",
        "app.engine.bad_auth",
        "app.engine.bad_tenancy",
        "app.engine.bad_db",
        "app.engine.bad_tasks",
        "app.engine.bad_notify",
    ):
        assert any("[R9]" in v and bad_mod in v for v in violations), f"R9 漏检 {bad_mod}：{violations}"
    assert not any("app.engine.ok_pure" in v for v in violations)


def test_engine_row_loop_guard_catches_map_elements_map_rows_and_iter_rows(tmp_path: Path) -> None:
    """R10 反向验证：计算代码中出现 .map_elements()/.map_rows()/.iter_rows() 必须被拦截。"""
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "engine/__init__.py": "",
            "engine/analytics/bad_map.py": (
                "import polars as pl\n"
                "def calc(df: pl.DataFrame):\n"
                "    return df.select(pl.col('a').map_elements(lambda x: x * 2))\n"
            ),
            "engine/analytics/bad_map_rows.py": ("def calc(df):\n    return df.map_rows(lambda r: r[0])\n"),
            "engine/analytics/bad_iterator.py": "def run(df):\n    return [row for row in df.iter_rows(named=True)]\n",
            "engine/analytics/good_vec.py": (
                "import polars as pl\n"
                "def calc(lf: pl.LazyFrame):\n"
                "    return lf.with_columns((pl.col('a') * 2).alias('b')).collect()\n"
            ),
        },
    )
    violations = collect_engine_row_loop_violations(app_root / "engine", "app.engine")
    assert any("[R10]" in v and "map_elements" in v and "bad_map" in v for v in violations)
    assert any("[R10]" in v and "map_rows" in v and "bad_map_rows" in v for v in violations)
    assert any("[R10]" in v and "iter_rows" in v and "bad_iterator" in v for v in violations)
    assert not any("good_vec" in v for v in violations)


def test_engine_row_loop_guard_catches_ts_forecast_to_list_regression(tmp_path: Path) -> None:
    """R10 反向验证（BL-008）：ts_forecast 相关函数内禁止再次调用 .to_list() 退回 Python 逐行递推。"""
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "engine/__init__.py": "",
            "engine/analytics/__init__.py": "",
            "engine/analytics/ml_ops.py": (
                "def _apply_ts_forecast(df):\n    vals = df['sales'].to_list()\n    return vals\n"
            ),
        },
    )
    violations = collect_engine_row_loop_violations(app_root / "engine", "app.engine")
    assert any("[R10]" in v and "to_list" in v and "_apply_ts_forecast" in v for v in violations)
