"""架构守卫：禁止 app/tenancy/ 之外的任何后端应用代码拼接 tenant_ 前缀库名或引用前缀常量。"""

import ast
import re
from collections.abc import Collection
from pathlib import Path

import app.tenancy as tenancy_pkg

BACKEND_DIR = Path(__file__).resolve().parents[2]

# 捕获以 tenant_ 结尾或作为独立字面量的前缀（不含表名/枚举名如 tenant_outbox、tenant_meta）
_FORMAT_PLACEHOLDER_RE = re.compile(r"(?:^|[^a-zA-Z0-9_])tenant_(?:\{|%|\$)")
_SQL_CONCAT_RE = re.compile(r"'tenant_'\s*\|\||concat\(\s*'tenant_'", re.IGNORECASE)
_ALLOWED_CHECK_CONSTRAINT_RELPATH = Path("db/platform/tenants.py")
_FORBIDDEN_PREFIX_SYMBOLS = frozenset({"TENANT_DATABASE_PREFIX", "_TENANT_DATABASE_PREFIX"})


def _collect_docstring_node_ids(tree: ast.AST) -> set[int]:
    """收集模块、类与函数文档字符串 AST 节点 id，避免误报文档说明。"""
    doc_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                doc_ids.add(id(first.value))
    return doc_ids


def _collect_allowed_check_constraint_node_ids(
    tree: ast.AST,
    rel_path: Path,
    *,
    allow_tenant_check_constraint: bool,
) -> set[int]:
    """仅豁免 app/db/platform/tenants.py 中校验库名格式的 CheckConstraint 常量。"""
    if not allow_tenant_check_constraint or rel_path != _ALLOWED_CHECK_CONSTRAINT_RELPATH:
        return set()
    allowed: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "CheckConstraint"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            allowed.add(id(node.args[0]))
    return allowed


def _is_underscore_join_with_tenant(node: ast.Call) -> bool:
    """拦截 "_".join(["tenant", code]) / "_".join(("tenant", code)) 绕过写法。"""
    if not (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "join"
        and isinstance(node.func.value, ast.Constant)
        and node.func.value.value == "_"
        and len(node.args) == 1
        and isinstance(node.args[0], (ast.List, ast.Tuple))
        and len(node.args[0].elts) >= 2
    ):
        return False
    first = node.args[0].elts[0]
    return isinstance(first, ast.Constant) and first.value == "tenant"


def find_tenant_db_name_violations(
    scan_root: Path,
    *,
    excluded_top_dirs: Collection[str] = (),
) -> list[str]:
    """扫描 scan_root（仅豁免显式指定的顶层目录），拦截拼接 tenant_ 库名前缀或引用前缀常量的写法。"""
    excluded = set(excluded_top_dirs)
    allow_ck = "tenancy" in excluded
    violations: list[str] = []

    for file_path in sorted(scan_root.rglob("*.py")):
        rel_path = file_path.relative_to(scan_root)
        if rel_path.parts and rel_path.parts[0] in excluded:
            continue

        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        doc_ids = _collect_docstring_node_ids(tree)
        allowed_ck_ids = _collect_allowed_check_constraint_node_ids(
            tree,
            rel_path,
            allow_tenant_check_constraint=allow_ck,
        )

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                violations.extend(
                    f"{rel_path}:{node.lineno} 禁止在 app/tenancy 之外导入租户库名前缀常量：{alias.name}"
                    for alias in node.names
                    if alias.name in _FORBIDDEN_PREFIX_SYMBOLS
                )
            elif isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_PREFIX_SYMBOLS:
                violations.append(
                    f"{rel_path}:{node.lineno} 禁止在 app/tenancy 之外通过属性引用租户库名前缀常量：{node.attr}"
                )
            elif isinstance(node, ast.Name) and node.id in _FORBIDDEN_PREFIX_SYMBOLS:
                violations.append(f"{rel_path}:{node.lineno} 禁止在 app/tenancy 之外引用租户库名前缀常量：{node.id}")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) in doc_ids or id(node) in allowed_ck_ids:
                    continue
                val = node.value
                if val in _FORBIDDEN_PREFIX_SYMBOLS:
                    violations.append(
                        f"{rel_path}:{node.lineno} 禁止在 app/tenancy 之外按名称读取租户库名前缀常量：{val!r}"
                    )
                elif val == "tenant_" or val.endswith("tenant_"):
                    violations.append(f"{rel_path}:{node.lineno} 禁止在 app/tenancy 之外构造 tenant_ 库名前缀：{val!r}")
                elif _FORMAT_PLACEHOLDER_RE.search(val):
                    violations.append(
                        f"{rel_path}:{node.lineno} 禁止在 app/tenancy 之外格式化拼接 tenant_ 库名：{val!r}"
                    )
                elif _SQL_CONCAT_RE.search(val):
                    violations.append(
                        f"{rel_path}:{node.lineno} 禁止在 app/tenancy 之外用 SQL 拼接 tenant_ 库名：{val!r}"
                    )
            elif isinstance(node, ast.Call) and _is_underscore_join_with_tenant(node):
                violations.append(f"{rel_path}:{node.lineno} 禁止在 app/tenancy 之外用 join 拼接 tenant_ 库名")
    return violations


def test_app_tenancy_does_not_export_raw_database_prefix() -> None:
    assert "TENANT_DATABASE_PREFIX" not in tenancy_pkg.__all__
    assert not hasattr(tenancy_pkg, "TENANT_DATABASE_PREFIX")


def test_app_does_not_splice_tenant_db_name_outside_tenancy() -> None:
    assert find_tenant_db_name_violations(BACKEND_DIR / "app", excluded_top_dirs=("tenancy",)) == []
    assert find_tenant_db_name_violations(BACKEND_DIR / "scripts", excluded_top_dirs=()) == []


def _write_tree(root: Path, subdir: str, files: dict[str, str]) -> Path:
    target_root = root / subdir
    for rel, content in files.items():
        target = target_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return target_root


def test_tenancy_guard_allows_tenancy_module_and_legitimate_table_names(tmp_path: Path) -> None:
    app_root = _write_tree(
        tmp_path,
        "app",
        {
            "tenancy/naming.py": (
                '_TENANT_DATABASE_PREFIX = "tenant_"\ndef make(code: str) -> str:\n    return f"tenant_{code}"\n'
            ),
            "db/tenant/outbox.py": '"""记录 tenant_outbox 与 tenant_<编码> 说明。"""\nTABLE = "tenant_outbox"\n',
            "db/platform/tenants.py": (
                "from sqlalchemy import CheckConstraint\n"
                'CK = CheckConstraint("database_name = \'tenant_\' || code", name="database_name_matches_code")\n'
            ),
            "modules/demo/service.py": (
                "from app.tenancy import tenant_database_name\n"
                "def get_name(code: str) -> str:\n"
                "    return tenant_database_name(code)\n"
            ),
        },
    )
    assert find_tenant_db_name_violations(app_root, excluded_top_dirs=("tenancy",)) == []


def test_tenancy_guard_catches_all_splicing_and_prefix_reference_variants(tmp_path: Path) -> None:
    app_root = _write_tree(
        tmp_path,
        "app",
        {
            "modules/bad/fstring.py": 'def f(code: str) -> str:\n    return f"tenant_{code}"\n',
            "modules/bad/plus.py": 'def f(code: str) -> str:\n    return "tenant_" + code\n',
            "modules/bad/const_prefix.py": (
                'PREFIX = "tenant_"\ndef f(code: str) -> str:\n    return f"{PREFIX}{code}"\n'
            ),
            "modules/bad/dot_format.py": 'def f(code: str) -> str:\n    return "tenant_{}".format(code)\n',
            "modules/bad/percent_format.py": 'def f(code: str) -> str:\n    return "tenant_%s" % code\n',
            "modules/bad/join_bypass.py": 'def f(code: str) -> str:\n    return "_".join(["tenant", code])\n',
            "modules/bad/sql_concat.py": "SQL = \"SELECT 'tenant_' || :code\"\n",
            "modules/bad/url_fstring.py": (
                'def f(code: str) -> str:\n    return f"postgresql+psycopg://u:p@localhost/tenant_{code}"\n'
            ),
            "modules/bad/import_prefix.py": (
                "from app.tenancy.naming import TENANT_DATABASE_PREFIX\n"
                'def f(code: str) -> str:\n    return f"{TENANT_DATABASE_PREFIX}{code}"\n'
            ),
            "modules/bad/alias_prefix.py": (
                "from app.tenancy.naming import TENANT_DATABASE_PREFIX as PFX\n"
                'def f(code: str) -> str:\n    return f"{PFX}{code}"\n'
            ),
            "modules/bad/private_prefix.py": (
                "from app.tenancy.naming import _TENANT_DATABASE_PREFIX as PFX\n"
                'def f(code: str) -> str:\n    return f"{PFX}{code}"\n'
            ),
            "modules/bad/attr_prefix.py": (
                "from app.tenancy import naming\n"
                'def f(code: str) -> str:\n    return f"{naming.TENANT_DATABASE_PREFIX}{code}"\n'
            ),
            "modules/bad/getattr_prefix.py": (
                "from app.tenancy import naming\n"
                'def f(code: str) -> str:\n    return getattr(naming, "TENANT_DATABASE_PREFIX") + code\n'
            ),
        },
    )
    violations = find_tenant_db_name_violations(app_root, excluded_top_dirs=("tenancy",))
    expected_files = (
        "modules/bad/fstring.py",
        "modules/bad/plus.py",
        "modules/bad/const_prefix.py",
        "modules/bad/dot_format.py",
        "modules/bad/percent_format.py",
        "modules/bad/join_bypass.py",
        "modules/bad/sql_concat.py",
        "modules/bad/url_fstring.py",
        "modules/bad/import_prefix.py",
        "modules/bad/alias_prefix.py",
        "modules/bad/private_prefix.py",
        "modules/bad/attr_prefix.py",
        "modules/bad/getattr_prefix.py",
    )
    for rel in expected_files:
        assert any(rel in item for item in violations), f"守卫漏检违规文件：{rel}，当前命中：{violations}"

    # scripts/tenancy/ 不得被误豁免
    scripts_root = _write_tree(
        tmp_path,
        "scripts",
        {
            "tenancy/foo.py": 'def f(code: str) -> str:\n    return f"tenant_{code}"\n',
        },
    )
    script_violations = find_tenant_db_name_violations(scripts_root, excluded_top_dirs=())
    assert any("tenancy/foo.py" in item for item in script_violations)
