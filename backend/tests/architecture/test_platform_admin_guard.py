"""架构守卫：禁止在 app/auth/permissions.py 之外直接对 PlatformAdminStatus.ENABLED 做比较判定。"""

import ast
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
_ALLOWED_MODULES: frozenset[str] = frozenset({"app.auth.permissions"})
_PLATFORM_ADMIN_STATUS_NAME = "PlatformAdminStatus"
_PLATFORM_ADMIN_ENABLED_ATTR = "ENABLED"


def _module_name_for_file(package_root: Path, package: str, file_path: Path) -> str:
    rel = file_path.relative_to(package_root)
    if file_path.name == "__init__.py":
        parts = rel.parts[:-1]
        return ".".join((package, *parts))
    return ".".join((package, *rel.with_suffix("").parts))


def _collect_status_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    """收集当前模块内 PlatformAdminStatus 类名别名及模块别名（如 accounts.PlatformAdminStatus）。"""
    class_aliases: set[str] = {_PLATFORM_ADMIN_STATUS_NAME}
    module_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == _PLATFORM_ADMIN_STATUS_NAME:
                    class_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.endswith(".accounts") or alias.name.endswith(".schemas"):
                    module_aliases.add(alias.asname or alias.name)
    return class_aliases, module_aliases


def _is_enabled_enum_reference(
    node: ast.AST,
    *,
    class_aliases: set[str],
    module_aliases: set[str],
) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == _PLATFORM_ADMIN_ENABLED_ATTR:
        base = node.value
        if isinstance(base, ast.Name) and base.id in class_aliases:
            return True
        if isinstance(base, ast.Attribute) and base.attr == _PLATFORM_ADMIN_STATUS_NAME:
            if isinstance(base.value, ast.Name) and base.value.id in module_aliases:
                return True
            return True
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        return any(
            _is_enabled_enum_reference(elt, class_aliases=class_aliases, module_aliases=module_aliases)
            for elt in node.elts
        )
    return False


def platform_admin_enabled_comparison_violations(package_root: Path, package: str = "app") -> list[str]:
    """扫描包内全部 Python 文件，拦截 app.auth.permissions 之外对 PlatformAdminStatus.ENABLED 的比较判定。"""
    violations: list[str] = []
    for file_path in sorted(package_root.rglob("*.py")):
        module_name = _module_name_for_file(package_root, package, file_path)
        if module_name in _ALLOWED_MODULES:
            continue
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        class_aliases, module_aliases = _collect_status_aliases(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            operands = (node.left, *node.comparators)
            if any(
                _is_enabled_enum_reference(operand, class_aliases=class_aliases, module_aliases=module_aliases)
                for operand in operands
            ):
                violations.append(
                    f"[R-PlatformAdmin] {module_name}:{node.lineno} 禁止在 app.auth.permissions 之外"
                    "直接比较 PlatformAdminStatus.ENABLED，请统一调用 is_available_platform_admin(account, admin)"
                )
    return violations


def test_only_auth_permissions_compares_platform_admin_status_enabled() -> None:
    assert platform_admin_enabled_comparison_violations(BACKEND_DIR / "app", "app") == []


def test_platform_admin_guard_allows_permissions_and_assignments_and_catches_comparisons(tmp_path: Path) -> None:
    app_root = tmp_path / "app"
    files = {
        "__init__.py": "",
        "auth/__init__.py": "",
        "auth/permissions.py": (
            "from app.db.platform.accounts import PlatformAdminStatus\n"
            "def is_available_platform_admin(account, admin):\n"
            "    return admin is not None and admin.status is PlatformAdminStatus.ENABLED\n"
        ),
        "modules/__init__.py": "",
        "modules/platform/__init__.py": "",
        "modules/platform/service.py": (
            "from app.db.platform.accounts import PlatformAdminStatus\n"
            "def enable(admin):\n"
            "    admin.status = PlatformAdminStatus.ENABLED\n"
            "    return {'status': PlatformAdminStatus.ENABLED}\n"
        ),
        "modules/session/__init__.py": "",
        "modules/session/service.py": (
            "from app.db.platform.accounts import PlatformAdminStatus\n"
            "from app.db.platform.accounts import PlatformAdminStatus as AdminSt\n"
            "def bad_checks(admin):\n"
            "    a = admin.status is PlatformAdminStatus.ENABLED\n"
            "    b = admin.status is not PlatformAdminStatus.ENABLED\n"
            "    c = admin.status == PlatformAdminStatus.ENABLED\n"
            "    d = PlatformAdminStatus.ENABLED != admin.status\n"
            "    e = admin.status == AdminSt.ENABLED\n"
            "    f = admin.status in {PlatformAdminStatus.ENABLED}\n"
            "    return a, b, c, d, e, f\n"
        ),
    }
    for rel, content in files.items():
        target = app_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    violations = platform_admin_enabled_comparison_violations(app_root, "app")
    assert len(violations) == 6
    assert all(item.startswith("[R-PlatformAdmin] app.modules.session.service:") for item in violations)
    assert not any(item.startswith("[R-PlatformAdmin] app.auth.permissions:") for item in violations)
    assert not any(item.startswith("[R-PlatformAdmin] app.modules.platform.service:") for item in violations)


def test_cli_subcommand_allowlist() -> None:
    """鉴权红线架构测试：服务器运维命令仅允许契约签定的子命令清单（ADR 0012 / #110）。"""
    import argparse

    from app.cli import build_parser

    parser = build_parser()
    top_subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(top_subparsers.choices.keys()) == {
        "create-platform-admin",
        "reset-platform-admin-password",
        "tenants",
        "retention",
        "platform",
        "ops",
        "maintenance",
    }

    platform_parser = top_subparsers.choices["platform"]
    platform_subparsers = next(a for a in platform_parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(platform_subparsers.choices.keys()) == {"approve-high-risk"}

    tenants_parser = top_subparsers.choices["tenants"]
    tenants_subparsers = next(a for a in tenants_parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(tenants_subparsers.choices.keys()) == {"migrate", "restore", "restore-cleanup"}

    retention_parser = top_subparsers.choices["retention"]
    retention_subparsers = next(a for a in retention_parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(retention_subparsers.choices.keys()) == {"run"}

    ops_parser = top_subparsers.choices["ops"]
    ops_subparsers = next(a for a in ops_parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(ops_subparsers.choices.keys()) == {"render-egress", "worker-health", "health-sweep", "backup"}

    backup_parser = ops_subparsers.choices["backup"]
    backup_subparsers = next(a for a in backup_parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(backup_subparsers.choices.keys()) == {"run"}

    maint_parser = top_subparsers.choices["maintenance"]
    maint_subparsers = next(a for a in maint_parser._actions if isinstance(a, argparse._SubParsersAction))
    assert set(maint_subparsers.choices.keys()) == {"preflight", "upgrade", "rollback-platform"}
