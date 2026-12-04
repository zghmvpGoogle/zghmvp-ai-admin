"""架构守卫：PyCasbin 只允许在 app/auth/ 内部导入，严禁向其他层泄露。"""

from pathlib import Path

from tests.architecture.import_rules import ImportEdge, collect_imports

BACKEND_DIR = Path(__file__).resolve().parents[2]


def casbin_boundary_violations(edges: list[ImportEdge]) -> list[str]:
    violations: list[str] = []
    for edge in edges:
        is_casbin = edge.imported == "casbin" or edge.imported.startswith("casbin.")
        in_auth = edge.importer == "app.auth" or edge.importer.startswith("app.auth.")
        if is_casbin and not in_auth:
            violations.append(f"[R6] {edge.importer}:{edge.lineno} 禁止在 app.auth 之外导入 {edge.imported}")
    return violations


def test_casbin_imports_stay_inside_auth() -> None:
    assert casbin_boundary_violations(collect_imports(BACKEND_DIR / "app", "app")) == []


def test_casbin_boundary_guard_catches_leaks_and_allows_auth(tmp_path: Path) -> None:
    app_root = tmp_path / "app"
    files = {
        "__init__.py": "",
        "auth/__init__.py": "",
        "auth/engine.py": "import casbin\nfrom casbin.model import Model\n",
        "core/__init__.py": "",
        "core/leak.py": "from casbin import Enforcer\n",
        "modules/__init__.py": "",
        "modules/users/__init__.py": "",
        "modules/users/service.py": "import casbin\n",
    }
    for rel, content in files.items():
        target = app_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    violations = casbin_boundary_violations(collect_imports(app_root, "app"))
    assert len(violations) == 2
    assert any("app.core.leak" in item for item in violations)
    assert any("app.modules.users.service" in item for item in violations)
