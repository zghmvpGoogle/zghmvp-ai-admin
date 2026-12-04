from pathlib import Path

from tests.architecture.import_rules import collect_imports, import_violations

BACKEND_DIR = Path(__file__).resolve().parents[2]


def test_app_imports_follow_layering() -> None:
    assert import_violations(collect_imports(BACKEND_DIR / "app", "app")) == []


def _write_tree(root: Path, files: dict[str, str]) -> Path:
    app_root = root / "app"
    for rel, content in files.items():
        target = app_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return app_root


def test_import_guard_allows_valid_layering(tmp_path: Path) -> None:
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "main.py": "from app.modules.alpha.router import router\n",
            "ai/__init__.py": "",
            "ai/tools/__init__.py": "from app.modules.alpha import tools\n",
            "tasks/__init__.py": "",
            "tasks/jobs.py": (
                "import procrastinate\n"
                "from app.db.platform.task_dispatches import TaskDispatch\n"
                "from app.modules.alpha import service\n"
                "from app.modules.alpha.schemas import Item\n"
            ),
            "modules/__init__.py": "",
            "modules/alpha/__init__.py": "",
            "modules/alpha/schemas.py": "",
            "modules/alpha/service.py": (
                "from app.modules.beta import service\nfrom app.modules.beta.schemas import B\n"
            ),
            "modules/alpha/router.py": (
                "from app.auth.routes import RouteCategory\n"
                "from app.core.openapi import contract_examples\n"
                "from app.modules.alpha import service\n"
                "from app.modules.alpha.schemas import Item\n"
            ),
            "modules/alpha/tools.py": "from app.modules.alpha import service\n",
            "modules/beta/__init__.py": "",
            "modules/beta/schemas.py": "",
            "modules/beta/service.py": "",
        },
    )
    assert import_violations(collect_imports(app_root, "app")) == []


def test_import_guard_catches_all_rule_violations(tmp_path: Path) -> None:
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "core/__init__.py": "",
            "core/bad.py": "import procrastinate\nfrom app.modules.alpha import service\n",
            "tasks/__init__.py": "",
            "tasks/bad.py": "from app.modules.alpha import router\n",
            "modules/__init__.py": "",
            "modules/alpha/__init__.py": "",
            "modules/alpha/router.py": (
                "from app.db.platform.base import PlatformBase\n"
                "from app.engine.runner import run\n"
                "from app.modules.alpha import tools\n"
                "from app.modules.beta import service\n"
                "from app.tasks.jobs import job\n"
            ),
            "modules/alpha/service.py": (
                "from app.db.platform import task_dispatches\n"
                "from app.db.platform.task_dispatches import TaskDispatch\n"
                "from app.modules.alpha import router\n"
                "from app.modules import beta\n"
                "from app.modules.beta.internal import secret\n"
            ),
            "modules/alpha/tools.py": "",
            "modules/beta/__init__.py": "",
            "modules/beta/internal.py": "",
        },
    )
    violations = import_violations(collect_imports(app_root, "app"))

    # R2: 跨模块导入裸模块和内部文件
    assert any("[R2]" in item and "app.modules.beta" in item for item in violations)
    assert any("[R2]" in item and "app.modules.beta.internal" in item for item in violations)
    # R3a: 非 app.main 导入 router
    assert any("[R3a]" in item and "app.modules.alpha.service" in item for item in violations)
    assert any("[R3a]" in item and "app.tasks.bad" in item for item in violations)
    # R3b: 非 app.ai.tools 导入 tools
    assert any("[R3b]" in item and "app.modules.alpha.router" in item for item in violations)
    # R3c: 同模块 service 导入 router
    assert any("[R3c]" in item and "app.modules.alpha.service" in item for item in violations)
    # R3d: router 导入 db / engine / tasks / 跨模块 service
    assert any("[R3d]" in item and "app.db.platform.base" in item for item in violations)
    assert any("[R3d]" in item and "app.engine.runner" in item for item in violations)
    assert any("[R3d]" in item and "app.tasks.jobs" in item for item in violations)
    assert any("[R3d]" in item and "app.modules.beta.service" in item for item in violations)
    # R4: 底座导入业务模块
    assert any("[R4]" in item and "app.core.bad" in item for item in violations)
    # R4b: 任务层导入非 service/schemas
    assert any("[R4b]" in item and "app.tasks.bad" in item for item in violations)
    # R5: app.tasks 之外导入 procrastinate 或平台派发登记模型（含 from app.db.platform import task_dispatches）
    assert any("[R5]" in item and "app.core.bad" in item for item in violations)
    assert any(
        "[R5]" in item and "app.modules.alpha.service" in item and "app.db.platform.task_dispatches" in item
        for item in violations
    )
    assert (
        sum(
            "[R5]" in item and "app.modules.alpha.service" in item and "app.db.platform.task_dispatches" in item
            for item in violations
        )
        == 2
    )
