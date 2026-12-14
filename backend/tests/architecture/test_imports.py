import subprocess
import sys
from graphlib import TopologicalSorter
from pathlib import Path

import pytest

import app.tasks.dispatch as dispatch_facade
from tests.architecture.import_rules import (
    DEPARTMENT_CLOSURE_ALLOWLIST,
    DISPATCH_FACADE_PUBLIC_API,
    collect_department_closure_violations,
    collect_dispatch_facade_violations,
    collect_forbidden_table_string_violations,
    collect_imports,
    cross_db_import_violations,
    import_violations,
)

BACKEND_DIR = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "module",
    [
        "app.modules.ai.admin_service",
        "app.modules.audit.retention",
        "app.modules.ai.service",
        "app.modules.audit.service",
    ],
)
def test_ai_and_audit_can_be_imported_first(module: str) -> None:
    # pytest 夹具已导入应用，必须让每个入口在独立解释器中第一个加载。
    result = subprocess.run(
        [sys.executable, "-E", "-c", f"import {module}"], cwd=BACKEND_DIR, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_analysis_service_and_proposals_have_no_import_cycle() -> None:
    package = "app.modules.analysis"
    dependencies = TopologicalSorter[str]()
    for edge in collect_imports(BACKEND_DIR / "app/modules/analysis", package):
        if edge.imported.startswith(f"{package}."):
            dependencies.add(edge.importer, edge.imported)
    # prepare 检测所有环，包括经由共享校验模块形成的间接依赖。
    dependencies.prepare()
    assert dependencies.is_active()


def test_app_imports_follow_layering() -> None:
    assert import_violations(collect_imports(BACKEND_DIR / "app", "app")) == []
    assert collect_dispatch_facade_violations(BACKEND_DIR / "app", "app") == []
    assert collect_department_closure_violations(BACKEND_DIR / "app", "app") == []
    assert collect_forbidden_table_string_violations(BACKEND_DIR / "app", "app") == []


def test_scripts_imports_follow_layering() -> None:
    assert import_violations(collect_imports(BACKEND_DIR / "scripts", "scripts")) == []
    assert collect_dispatch_facade_violations(BACKEND_DIR / "scripts", "scripts") == []


def test_db_and_migrations_env_have_no_cross_db_imports() -> None:
    db_edges = collect_imports(BACKEND_DIR / "app" / "db", "app.db")
    migration_edges = collect_imports(BACKEND_DIR / "migrations", "migrations")
    assert cross_db_import_violations(db_edges) == []
    assert cross_db_import_violations(migration_edges) == []
    migration_importers = {edge.importer for edge in migration_edges}
    assert "migrations.platform.env" in migration_importers
    assert "migrations.tenant.env" in migration_importers


def test_cross_db_import_guard_catches_package_level_relative_and_migration_env_imports(tmp_path: Path) -> None:
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "db/__init__.py": "",
            "db/platform/__init__.py": "",
            "db/platform/bad_pkg.py": "from app.db import tenant\n",
            "db/platform/bad_rel.py": "from .. import tenant\n",
            "db/tenant/__init__.py": "",
            "db/tenant/bad_pkg.py": "from app.db import platform\n",
            "db/tenant/bad_rel.py": "from .. import platform\n",
            "db/tenant/ok_same.py": "from . import base\n",
        },
    )
    mig_root = _write_tree(
        tmp_path,
        {
            "platform/env.py": "from app.db import tenant\n",
            "tenant/env.py": "from app.db import platform\n",
        },
        package_dir="migrations",
    )
    db_violations = cross_db_import_violations(collect_imports(app_root / "db", "app.db"))
    mig_violations = cross_db_import_violations(collect_imports(mig_root, "migrations"))

    assert any("[R1]" in v and "app.db.platform.bad_pkg" in v and "app.db.tenant" in v for v in db_violations)
    assert any("[R1]" in v and "app.db.platform.bad_rel" in v and "app.db.tenant" in v for v in db_violations)
    assert any("[R1]" in v and "app.db.tenant.bad_pkg" in v and "app.db.platform" in v for v in db_violations)
    assert any("[R1]" in v and "app.db.tenant.bad_rel" in v and "app.db.platform" in v for v in db_violations)
    assert not any("app.db.tenant.ok_same" in v for v in db_violations)
    assert any("[R1]" in v and "migrations.platform.env" in v and "app.db.tenant" in v for v in mig_violations)
    assert any("[R1]" in v and "migrations.tenant.env" in v and "app.db.platform" in v for v in mig_violations)


def test_tasks_package_init_does_not_import_task_modules() -> None:
    edges = collect_imports(BACKEND_DIR / "app" / "tasks", "app.tasks")
    init_edges = [edge for edge in edges if edge.importer == "app.tasks"]
    assert init_edges == [], f"app/tasks/__init__.py 禁止导入任何任务模块：{init_edges}"


def test_dispatch_facade_does_not_expose_queue_internals() -> None:
    assert set(dispatch_facade.__all__) == DISPATCH_FACADE_PUBLIC_API
    exported_names = set(vars(dispatch_facade))
    for forbidden in ("procrastinate", "PsycopgConnector", "TaskDispatch", "TenantOutbox"):
        assert forbidden not in exported_names, f"app.tasks.dispatch 顶层命名空间禁止暴露 {forbidden}"


def test_no_forbidden_queue_table_literals_outside_allowed_paths() -> None:
    assert collect_forbidden_table_string_violations(BACKEND_DIR / "app", "app") == []
    assert collect_forbidden_table_string_violations(BACKEND_DIR / "scripts", "scripts") == []


def _write_tree(root: Path, files: dict[str, str], *, package_dir: str = "app") -> Path:
    pkg_root = root / package_dir
    for rel, content in files.items():
        target = pkg_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return pkg_root


def test_import_guard_allows_valid_layering(tmp_path: Path) -> None:
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "main.py": "from app.modules.alpha.router import router\n",
            "ai/__init__.py": "",
            "ai/tools/__init__.py": "from app.modules.alpha import tools\n",
            "db/__init__.py": "",
            "db/platform/__init__.py": "",
            "db/platform/task_dispatches.py": 'TABLE = "task_dispatches"\n',
            "db/platform/models.py": "from app.db.platform.task_dispatches import TaskDispatch\n",
            "db/tenant/__init__.py": "",
            "db/tenant/outbox.py": 'TABLE = "tenant_outbox"\n',
            "db/tenant/models.py": "from app.db.tenant.outbox import TenantOutbox\n",
            "tasks/__init__.py": "",
            "tasks/dispatch.py": (
                "import procrastinate\n"
                "from app.db.platform.task_dispatches import TaskDispatch\n"
                "from app.db.tenant.outbox import TenantOutbox\n"
                'SQL = "SELECT * FROM procrastinate_jobs"\n'
            ),
            "tasks/jobs.py": (
                "import procrastinate\n"
                "from app.db.platform.task_dispatches import TaskDispatch\n"
                "from app.db.tenant.outbox import TenantOutbox\n"
                "from app.modules.alpha import service\n"
                "from app.modules.alpha.schemas import Item\n"
            ),
            "modules/__init__.py": "",
            "modules/alpha/__init__.py": "",
            "modules/alpha/schemas.py": "",
            "modules/alpha/service.py": (
                "from app.modules.beta import service\n"
                "from app.modules.beta.schemas import B\n"
                "from app.tasks import dispatch\n"
                "from app.tasks.dispatch import (\n"
                "    TaskPayload,\n"
                "    TenantTaskPayload,\n"
                "    defer_platform_task,\n"
                "    enqueue_tenant_task,\n"
                ")\n"
                "fn = dispatch.defer_platform_task\n"
                "fn2 = dispatch.enqueue_tenant_task\n"
                "cls = dispatch.TenantTaskPayload\n"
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
    assert collect_dispatch_facade_violations(app_root, "app") == []
    assert collect_forbidden_table_string_violations(app_root, "app") == []


def test_import_guard_catches_all_rule_violations(tmp_path: Path) -> None:
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "core/__init__.py": "",
            "core/bad.py": (
                "import procrastinate\n"
                "from app.db.tenant.outbox import TenantOutbox\n"
                "from app.modules.alpha import service\n"
            ),
            "db/__init__.py": "",
            "db/platform/__init__.py": "",
            "db/platform/bad.py": ("from procrastinate import App\nfrom app.db.tenant.outbox import TenantOutbox\n"),
            "db/tenant/__init__.py": "",
            "db/tenant/bad.py": "from app.db.platform.task_dispatches import TaskDispatch\n",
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
                "from app.db.tenant import outbox\n"
                "from app.db.tenant.outbox import TenantOutbox\n"
                "from app.modules.alpha import router\n"
                "from app.modules import beta\n"
                "from app.modules.beta.internal import secret\n"
                "import app.tasks\n"
                "from app.tasks import worker\n"
                "from app.tasks.outbox_relay import relay_all_ready_tenants_once\n"
                "from app.tasks.tenant_context import TenantTaskPayload, open_tenant_task_session\n"
                "from app.tasks.registry import TaskRegistry\n"
                "from app.tasks.dispatch import TaskDispatch as SneakyModel\n"
                "from app.tasks.dispatch import *\n"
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
    # R5: 队列库与派发/发件箱模型导入隔离
    assert any("[R5]" in item and "app.core.bad" in item and "procrastinate" in item for item in violations)
    assert any("[R5]" in item and "app.db.platform.bad" in item and "procrastinate" in item for item in violations)
    assert any(
        "[R5]" in item and "app.db.platform.bad" in item and "app.db.tenant.outbox" in item for item in violations
    )
    assert any(
        "[R5]" in item and "app.db.tenant.bad" in item and "app.db.platform.task_dispatches" in item
        for item in violations
    )
    assert (
        sum(
            "[R5]" in item and "app.modules.alpha.service" in item and "app.db.platform.task_dispatches" in item
            for item in violations
        )
        == 2
    )
    assert (
        sum(
            "[R5]" in item and "app.modules.alpha.service" in item and "app.db.tenant.outbox" in item
            for item in violations
        )
        == 2
    )
    # R6: 业务模块从 app.tasks 只能导入 app.tasks.dispatch 白名单公开 API
    assert any("[R6]" in item and "app.modules.alpha.service" in item and "app.tasks " in item for item in violations)
    assert any(
        "[R6]" in item and "app.modules.alpha.service" in item and "app.tasks.worker" in item for item in violations
    )
    assert any(
        "[R6]" in item and "app.modules.alpha.service" in item and "app.tasks.outbox_relay" in item
        for item in violations
    )
    assert any(
        "[R6]" in item and "app.modules.alpha.service" in item and "app.tasks.tenant_context" in item
        for item in violations
    )
    assert any(
        "[R6]" in item and "app.modules.alpha.service" in item and "app.tasks.registry" in item for item in violations
    )
    assert any("[R6]" in item and "TaskDispatch" in item for item in violations)
    assert any("[R6]" in item and "非公开符号 *" in item for item in violations)


def test_dispatch_facade_guard_and_scripts_r5_regression(tmp_path: Path) -> None:
    # 样例 1：业务模块经 app.tasks.dispatch 别名属性访问、同作用域直接赋值别名或 getattr 取受限对象均失败
    bad_root = _write_tree(
        tmp_path / "bad_case",
        {
            "__init__.py": "",
            "modules/__init__.py": "",
            "modules/alpha/__init__.py": "",
            "modules/alpha/service.py": (
                "from app.tasks import dispatch\n"
                "import app.tasks.dispatch as d\n"
                "import app.tasks.dispatch\n"
                "alias_mod = dispatch\n"
                "x = dispatch.TaskDispatch\n"
                "y = d.procrastinate\n"
                "z = app.tasks.dispatch.TenantOutbox\n"
                "k = alias_mod.RegisteredTask\n"
                'w = getattr(dispatch, "TaskDispatch")\n'
                'w2 = getattr(alias_mod, "RegisteredTask")\n'
                "def bad_fn():\n"
                "    local_d = dispatch\n"
                "    return local_d.RegisteredTask\n"
            ),
        },
    )
    facade_violations = collect_dispatch_facade_violations(bad_root, "app")
    assert any("[R6]" in item and "TaskDispatch" in item for item in facade_violations)
    assert any("[R6]" in item and "procrastinate" in item for item in facade_violations)
    assert any("[R6]" in item and "TenantOutbox" in item for item in facade_violations)
    assert sum("[R6]" in item and "RegisteredTask" in item for item in facade_violations) >= 2
    assert sum("[R6]" in item and "getattr" in item for item in facade_violations) == 2

    # 样例 2：直接赋值别名访问公开 API、以及子作用域重绑定无关同名变量均不误报
    good_root = _write_tree(
        tmp_path / "good_case",
        {
            "__init__.py": "",
            "modules/__init__.py": "",
            "modules/alpha/__init__.py": "",
            "modules/alpha/service.py": (
                "from app.tasks import dispatch\n"
                "d = dispatch\n"
                "pub = d.defer_platform_task\n"
                "pub2 = d.enqueue_tenant_task\n"
                "def ok_local_alias():\n"
                "    local_d = dispatch\n"
                "    return local_d.defer_platform_task\n"
                "def unrelated_param(dispatch):\n"
                "    return dispatch.anything\n"
                "def unrelated_local():\n"
                "    dispatch = object()\n"
                "    return dispatch.anything\n"
            ),
        },
    )
    assert import_violations(collect_imports(good_root, "app")) == []
    assert collect_dispatch_facade_violations(good_root, "app") == []

    # 样例 3：scripts/ 目录直接导入 procrastinate 触发 R5 失败
    scripts_root = _write_tree(
        tmp_path / "scripts_case",
        {
            "__init__.py": "",
            "raw_queue.py": "import procrastinate\n",
        },
        package_dir="scripts",
    )
    script_violations = import_violations(collect_imports(scripts_root, "scripts"))
    assert any("[R5]" in item and "scripts.raw_queue" in item and "procrastinate" in item for item in script_violations)


def test_dispatch_facade_guard_matches_python_class_and_comprehension_scoping(tmp_path: Path) -> None:
    # 正例（不误报）：推导式局部循环变量（含解包、嵌套推导式、集合/字典/生成器）与类体顶层遮蔽均 0 违规
    valid_root = _write_tree(
        tmp_path / "valid_scoping",
        {
            "__init__.py": "",
            "modules/__init__.py": "",
            "modules/alpha/__init__.py": "",
            "modules/alpha/service.py": (
                "from app.tasks import dispatch\n"
                "facade = dispatch\n"
                "rows = []\n"
                "pairs = []\n"
                "a = [facade.value for facade in rows]\n"
                "b = {facade.value for facade in rows}\n"
                "c = {facade.key: facade.value for facade in rows}\n"
                "d = (facade.value for facade in rows)\n"
                "e = [facade.value for (_k, facade) in pairs]\n"
                "f = [y for facade in rows for y in facade.items]\n"
                "g = [[facade.value for facade in row] for row in rows]\n"
                "class Box:\n"
                "    facade = None\n"
                "    top_expr = facade.value\n"
                "    outer_iter = [x for x in facade.items]\n"
                "    def method(self, default=facade.value):\n"
                "        return default\n"
            ),
        },
    )
    assert collect_dispatch_facade_violations(valid_root, "app") == []

    # 反例（不漏报）：
    # 1) 类内 facade = None 不能遮蔽方法/lambda/嵌套类/推导式体对模块级 facade 的裸名访问；
    # 2) 推导式最外层 iter 仍在外围作用域求值；
    # 3) 推导式循环目标不泄漏到推导式之外；
    # 4) 推导式内 PEP 572 海象运算符绑定到外围非推导式作用域。
    invalid_root = _write_tree(
        tmp_path / "invalid_scoping",
        {
            "__init__.py": "",
            "modules/__init__.py": "",
            "modules/alpha/__init__.py": "",
            "modules/alpha/service.py": (
                "from app.tasks import dispatch\n"
                "facade = dispatch\n"
                "rows = []\n"
                "class C:\n"
                "    facade = None\n"
                "    def method(self):\n"
                "        return facade.RegisteredTask\n"
                "    lam = lambda: facade.RegisteredTask\n"
                "    comp_body = [facade.RegisteredTask for _ in range(1)]\n"
                "    class Inner:\n"
                "        leaked = facade.RegisteredTask\n"
                "bad_iter = [x for x in facade.RegisteredTask]\n"
                "ok_comp = [facade.value for facade in rows]\n"
                "after_comp = facade.RegisteredTask\n"
                "walrus_comp = [x for x in rows if (alias_w := facade)]\n"
                "after_walrus = alias_w.RegisteredTask\n"
            ),
        },
    )
    violations = collect_dispatch_facade_violations(invalid_root, "app")
    # 应捕获全部 7 处非公开属性 RegisteredTask 访问，且绝不误报 ok_comp 里的 facade.value
    assert sum("[R6]" in item and "RegisteredTask" in item for item in violations) == 7
    assert not any("value" in item for item in violations)


def test_table_name_literal_guard_catches_raw_sql_outside_allowed_paths(tmp_path: Path) -> None:
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "db/__init__.py": "",
            "db/platform/__init__.py": "",
            "db/platform/task_dispatches.py": 'NAME = "task_dispatches"\nCOL = "procrastinate_job_id"\n',
            "db/platform/audit.py": 'RAW = "SELECT * FROM task_dispatches"\n',
            "db/tenant/__init__.py": "",
            "db/tenant/outbox.py": 'NAME = "tenant_outbox"\n',
            "tasks/__init__.py": "",
            "tasks/worker.py": 'SQL = "SELECT COUNT(*) FROM procrastinate_workers"\n',
            "modules/__init__.py": "",
            "modules/alpha/__init__.py": "",
            "modules/alpha/service.py": (
                'SQL1 = "SELECT * FROM procrastinate_jobs"\n'
                'SQL2 = f"DELETE FROM {schema}.TENANT_OUTBOX"\n'
                'SQL3 = b"INSERT INTO task_dispatches VALUES (1)"\n'
            ),
        },
    )
    violations = collect_forbidden_table_string_violations(app_root, "app")
    assert any("[R7]" in item and "app.db.platform.audit" in item and "task_dispatches" in item for item in violations)
    assert any(
        "[R7]" in item and "app.modules.alpha.service" in item and "procrastinate_" in item for item in violations
    )
    assert any(
        "[R7]" in item and "app.modules.alpha.service" in item and "tenant_outbox" in item for item in violations
    )
    assert any(
        "[R7]" in item and "app.modules.alpha.service" in item and "task_dispatches" in item for item in violations
    )
    # 白名单内的 app.tasks 与队列 ORM 模型定义不报错
    assert not any("app.tasks.worker" in item for item in violations)
    assert not any("app.db.platform.task_dispatches" in item for item in violations)
    assert not any("app.db.tenant.outbox" in item for item in violations)


def test_table_name_literal_guard_catches_controlled_tenant_tables_outside_allowed_paths(tmp_path: Path) -> None:
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "auth/__init__.py": "",
            "auth/audit_writer.py": (
                'SQL = "INSERT INTO tenant_audit_events ..."\nVER = "SELECT version FROM policy_version"\n'
            ),
            "db/__init__.py": "",
            "db/tenant/__init__.py": "",
            "db/tenant/audit.py": 'TABLE = "tenant_audit_events"\n',
            "db/tenant/rbac.py": 'TABLE = "policy_version"\n',
            "db/tenant/exports.py": 'TABLE = "export_snapshot_rows"\n',
            "modules/__init__.py": "",
            "modules/exports/__init__.py": "",
            "modules/exports/service.py": 'SQL = "SELECT * FROM export_snapshot_rows"\n',
            "modules/users/__init__.py": "",
            "modules/users/service.py": (
                'A = "DELETE FROM tenant_audit_events"\n'
                'B = "UPDATE policy_version SET version = 1"\n'
                'C = "SELECT * FROM export_snapshot_rows"\n'
            ),
            "modules/exports/bad_cross.py": 'X = "UPDATE policy_version SET version = 2"\n',
            "auth/bad_export.py": 'Y = "SELECT * FROM export_snapshot_rows"\n',
        },
    )
    violations = collect_forbidden_table_string_violations(app_root, "app")
    assert any(
        "[R7]" in item and "app.modules.users.service" in item and "tenant_audit_events" in item for item in violations
    )
    assert any(
        "[R7]" in item and "app.modules.users.service" in item and "policy_version" in item for item in violations
    )
    assert any(
        "[R7]" in item and "app.modules.users.service" in item and "export_snapshot_rows" in item for item in violations
    )
    assert any(
        "[R7]" in item and "app.modules.exports.bad_cross" in item and "policy_version" in item for item in violations
    )
    assert any(
        "[R7]" in item and "app.auth.bad_export" in item and "export_snapshot_rows" in item for item in violations
    )

    # 合法归属路径不报错
    assert not any("app.auth.audit_writer" in item for item in violations)
    assert not any("app.db.tenant.audit" in item for item in violations)
    assert not any("app.db.tenant.rbac" in item for item in violations)
    assert not any("app.db.tenant.exports" in item for item in violations)
    assert not any("app.modules.exports.service" in item for item in violations)


def test_r8_department_closure_guard_catches_all_bypass_forms_and_respects_allowlist(tmp_path: Path) -> None:
    assert "app.modules.tenants.service" in DEPARTMENT_CLOSURE_ALLOWLIST
    assert "app.modules.org.service" in DEPARTMENT_CLOSURE_ALLOWLIST
    assert "app.modules.org.router" not in DEPARTMENT_CLOSURE_ALLOWLIST
    assert "app.modules.org.schemas" not in DEPARTMENT_CLOSURE_ALLOWLIST
    assert collect_department_closure_violations(BACKEND_DIR / "app", "app") == []

    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "auth/__init__.py": "",
            "auth/policy_loader.py": (
                "from app.db.tenant.departments import DepartmentClosure as DepartmentClosureRow\n"
                'SQL = "SELECT * FROM department_closure"\n'
            ),
            "modules/__init__.py": "",
            "modules/tenants/__init__.py": "",
            "modules/tenants/service.py": "from app.db.tenant.departments import Department, DepartmentClosure\n",
            "modules/session/__init__.py": "",
            "modules/session/service.py": "from app.db.tenant.departments import Department\n",
            "modules/case_a/__init__.py": "",
            "modules/case_a/service.py": "from app.db.tenant.departments import DepartmentClosure as ClosureRow\n",
            "modules/case_a_star/__init__.py": "",
            "modules/case_a_star/service.py": "from app.db.tenant.departments import *\n",
            "modules/case_b_from/__init__.py": "",
            "modules/case_b_from/service.py": "from app.db.tenant import departments\n",
            "modules/case_b_import/__init__.py": "",
            "modules/case_b_import/service.py": "import app.db.tenant.departments as dept_mod\n",
            "modules/case_c_name/__init__.py": "",
            "modules/case_c_name/service.py": (
                "from app.auth.permission_engine import DepartmentClosure\nx = DepartmentClosure\n"
            ),
            "modules/case_c_attr/__init__.py": "",
            "modules/case_c_attr/service.py": "def f(m):\n    return m.DepartmentClosure\n",
            "modules/case_d_str/__init__.py": "",
            "modules/case_d_str/service.py": 'RAW = "SELECT descendant_id FROM DEPARTMENT_CLOSURE"\n',
            "modules/case_d_bytes/__init__.py": "",
            "modules/case_d_bytes/service.py": 'RAW_B = b"join department_closure on ..."\n',
            "modules/case_reexport_row/__init__.py": "",
            "modules/case_reexport_row/service.py": (
                "from app.modules.tenants.service import DepartmentClosureRow as SneakyClosure\n"
            ),
            "modules/case_mem_alias/__init__.py": "",
            "modules/case_mem_alias/service.py": (
                "from app.auth.permission_engine import DepartmentClosure as MemClosure\n"
            ),
            "modules/case_reexport_star/__init__.py": "",
            "modules/case_reexport_star/service.py": "from app.modules.tenants.service import *\n",
        },
    )
    violations = collect_department_closure_violations(app_root, "app")

    for bad_mod in (
        "app.modules.case_a.service",
        "app.modules.case_a_star.service",
        "app.modules.case_b_from.service",
        "app.modules.case_b_import.service",
        "app.modules.case_c_name.service",
        "app.modules.case_c_attr.service",
        "app.modules.case_d_str.service",
        "app.modules.case_d_bytes.service",
        "app.modules.case_reexport_row.service",
        "app.modules.case_mem_alias.service",
        "app.modules.case_reexport_star.service",
    ):
        assert any(
            item.startswith(f"[R8] {bad_mod}:")
            and "业务模块禁止直接引用部门闭包做数据范围过滤，只能使用 app.auth 的 scope_filter / scope_filter_all"
            in item
            for item in violations
        ), f"R8 守卫漏检 {bad_mod}：{violations}"

    assert not any("app.auth.policy_loader" in item for item in violations)
    assert not any("app.modules.tenants.service" in item for item in violations)
    assert not any("app.modules.session.service" in item for item in violations)


def test_r7_forbids_direct_policy_version_and_tenant_audit_orm_in_modules(tmp_path: Path) -> None:
    """B7（C9）：R7 拦截业务模块直接导入、通配导入、模块属性或 getattr 引用 PolicyVersion / TenantAuditEvent。"""
    app_root = _write_tree(
        tmp_path,
        {
            "__init__.py": "",
            "auth/__init__.py": "",
            "auth/ok_loader.py": (
                "from app.db.tenant.rbac import PolicyVersion\nfrom app.db.tenant.audit import TenantAuditEvent\n"
            ),
            "db/__init__.py": "",
            "db/tenant/__init__.py": "",
            "db/tenant/rbac.py": "class PolicyVersion:\n    pass\n",
            "db/tenant/audit.py": "class TenantAuditEvent:\n    pass\n",
            "modules/__init__.py": "",
            "modules/users/__init__.py": "",
            "modules/users/service.py": "from app.db.tenant.rbac import PolicyVersion\n",
            "modules/org/__init__.py": "",
            "modules/org/service.py": "from app.db.tenant.audit import TenantAuditEvent as AuditRow\n",
            "modules/alpha/__init__.py": "",
            "modules/alpha/service.py": (
                'from app.db.tenant import rbac\nx = rbac.PolicyVersion\ny = getattr(rbac, "TenantAuditEvent")\n'
            ),
            "modules/star_rbac/__init__.py": "",
            "modules/star_rbac/service.py": "from app.db.tenant.rbac import *\n",
            "modules/import_audit/__init__.py": "",
            "modules/import_audit/service.py": "import app.db.tenant.audit as t_audit\n",
        },
    )
    violations = collect_forbidden_table_string_violations(app_root, "app")
    assert any("[R7]" in v and "app.modules.users.service" in v and "PolicyVersion" in v for v in violations), (
        violations
    )
    assert any("[R7]" in v and "app.modules.org.service" in v and "TenantAuditEvent" in v for v in violations), (
        violations
    )
    assert any("[R7]" in v and "app.modules.alpha.service" in v and "PolicyVersion" in v for v in violations), (
        violations
    )
    assert any("[R7]" in v and "app.modules.alpha.service" in v and "TenantAuditEvent" in v for v in violations), (
        violations
    )
    assert any("[R7]" in v and "app.modules.star_rbac.service" in v for v in violations), violations
    assert any("[R7]" in v and "app.modules.import_audit.service" in v for v in violations), violations
    assert not any("app.auth.ok_loader" in v for v in violations), violations
    assert not any("app.db.tenant." in v and not v.startswith("[R7] app.modules.") for v in violations), violations
