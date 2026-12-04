"""模块导入方向架构守卫：基于标准库 ast 扫描全包导入边。"""

import ast
from dataclasses import dataclass
from pathlib import Path

BASE_LAYERS: tuple[str, ...] = (
    "app.core",
    "app.db",
    "app.auth",
    "app.tenancy",
    "app.notifications",
    "app.engine",
    "app.ai",
)

# 队列库与表模型导入边界（ADR 0012）
FORBIDDEN_QUEUE_TABLE_TOKENS: tuple[str, ...] = (
    "procrastinate_",
    "task_dispatches",
    "tenant_outbox",
)
_TABLE_LITERAL_ALLOWED_PREFIXES: tuple[str, ...] = (
    "app.tasks",
    "migrations",
)
_TABLE_LITERAL_ALLOWED_MODULES: frozenset[str] = frozenset(
    {
        "app.db.platform.task_dispatches",
        "app.db.tenant.outbox",
    }
)


@dataclass(frozen=True)
class ImportEdge:
    importer: str
    imported: str
    lineno: int


def _module_name_for_file(package_root: Path, package: str, file_path: Path) -> tuple[str, bool]:
    rel = file_path.relative_to(package_root)
    if file_path.name == "__init__.py":
        parts = rel.parts[:-1]
        return (".".join((package, *parts)), True)
    parts = rel.with_suffix("").parts
    return (".".join((package, *parts)), False)


def _resolve_from_base(importer: str, is_pkg: bool, level: int, module: str | None) -> str:
    if level == 0:
        return module or ""
    pkg_parts = importer.split(".") if is_pkg else importer.split(".")[:-1]
    up = level - 1
    if up > len(pkg_parts):
        return module or ""
    prefix = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
    if module:
        return ".".join([*prefix, module])
    return ".".join(prefix)


def _expand_from_targets(base: str, aliases: list[ast.alias]) -> list[str]:
    parts = base.split(".") if base else []
    should_append_name = base in {"app", "app.modules", "app.tasks", "app.db.platform", "app.db.tenant"} or (
        len(parts) == 3 and parts[0] == "app" and parts[1] == "modules"
    )
    if not should_append_name:
        return [base] if base else []

    targets: list[str] = []
    for alias in aliases:
        if alias.name == "*":
            if base:
                targets.append(base)
        elif base == "app":
            targets.append(f"app.{alias.name}")
        else:
            targets.append(f"{base}.{alias.name}")
    return targets


def collect_imports(package_root: Path, package: str) -> list[ImportEdge]:
    edges: list[ImportEdge] = []
    for file_path in sorted(package_root.rglob("*.py")):
        importer, is_pkg = _module_name_for_file(package_root, package, file_path)
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                edges.extend(
                    ImportEdge(importer=importer, imported=alias.name, lineno=node.lineno) for alias in node.names
                )
            elif isinstance(node, ast.ImportFrom):
                base = _resolve_from_base(importer, is_pkg, node.level, node.module)
                edges.extend(
                    ImportEdge(importer=importer, imported=target, lineno=node.lineno)
                    for target in _expand_from_targets(base, node.names)
                )
    return edges


def _matches_prefix(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(f"{prefix}.")


def _module_domain(module: str) -> str | None:
    parts = module.split(".")
    if len(parts) >= 3 and parts[0] == "app" and parts[1] == "modules":
        return parts[2]
    return None


def _module_submodule(module: str) -> str | None:
    parts = module.split(".")
    if len(parts) >= 4 and parts[0] == "app" and parts[1] == "modules":
        return parts[3]
    return None


def import_violations(edges: list[ImportEdge]) -> list[str]:
    violations: list[str] = []
    for edge in edges:
        src = edge.importer
        dst = edge.imported
        loc = f"{src}:{edge.lineno}"

        src_domain = _module_domain(src)
        src_sub = _module_submodule(src)
        dst_domain = _module_domain(dst)
        dst_sub = _module_submodule(dst)

        # R2: 跨模块只允许导入对方模块的 service 或 schemas
        if (
            src_domain is not None
            and dst_domain is not None
            and dst_domain != src_domain
            and dst_sub not in {"service", "schemas"}
        ):
            violations.append(f"[R2] {loc} 跨模块导入 {dst} 违规：只能导入对方模块的 service 或 schemas")

        # R3a: 仅 app.main 允许导入模块 router
        if dst_domain is not None and dst_sub == "router" and src != "app.main":
            violations.append(f"[R3a] {loc} 禁止在 app.main 之外导入模块路由 {dst}")

        # R3b: 仅 app.ai.tools 及其子模块允许收集模块 tools（同模块 tools 内部自引用除外）
        if (
            dst_domain is not None
            and dst_sub == "tools"
            and not _matches_prefix(src, "app.ai.tools")
            and not (src_domain == dst_domain and src_sub == "tools")
        ):
            violations.append(f"[R3b] {loc} 禁止在 app.ai.tools 之外导入模块 AI 工具 {dst}")

        # R3c: 同模块内单向依赖：service / schemas 不得反向导入 router / tools
        if (
            src_domain is not None
            and dst_domain == src_domain
            and src_sub in {"service", "schemas"}
            and dst_sub in {"router", "tools"}
        ):
            violations.append(f"[R3c] {loc} 违反模块内单向依赖：{src_sub} 不得导入 {dst}")

        # R3d: 模块 router 只允许导入本模块的 service / schemas 及 app.auth / app.core
        if src_domain is not None and src_sub == "router" and _matches_prefix(dst, "app"):
            allowed_router_prefixes = (
                f"app.modules.{src_domain}.service",
                f"app.modules.{src_domain}.schemas",
                "app.auth",
                "app.core",
            )
            if not any(_matches_prefix(dst, prefix) for prefix in allowed_router_prefixes):
                violations.append(
                    f"[R3d] {loc} 路由层导入 {dst} 违规：router 只允许导入本模块的 service/schemas 及 app.auth/app.core"
                )

        # R4: 底座不得反向导入业务模块（app.ai.tools 除外）
        if (
            any(_matches_prefix(src, layer) for layer in BASE_LAYERS)
            and not _matches_prefix(src, "app.ai.tools")
            and _matches_prefix(dst, "app.modules")
        ):
            violations.append(f"[R4] {loc} 底座层禁止反向导入业务模块 {dst}")

        # R4b: app.tasks 只能导入业务模块的 service 或 schemas
        if (
            _matches_prefix(src, "app.tasks")
            and _matches_prefix(dst, "app.modules")
            and (dst_domain is None or dst_sub not in {"service", "schemas"})
        ):
            violations.append(f"[R4b] {loc} 任务层导入 {dst} 违规：只能导入业务模块的 service 或 schemas")

        # R5: 队列库与派发/发件箱模型导入隔离（ADR 0012）
        if _matches_prefix(dst, "procrastinate") and not _matches_prefix(src, "app.tasks"):
            violations.append(f"[R5] {loc} 禁止在 app.tasks 之外导入任务队列库 {dst}")
        if (
            _matches_prefix(dst, "app.db.platform.task_dispatches")
            and not _matches_prefix(src, "app.tasks")
            and not _matches_prefix(src, "app.db.platform")
        ):
            violations.append(f"[R5] {loc} 禁止在 app.tasks 与 app.db.platform 之外导入平台派发登记模型 {dst}")
        if (
            _matches_prefix(dst, "app.db.tenant.outbox")
            and not _matches_prefix(src, "app.tasks")
            and not _matches_prefix(src, "app.db.tenant")
        ):
            violations.append(f"[R5] {loc} 禁止在 app.tasks 与 app.db.tenant 之外导入租户发件箱模型 {dst}")

        # R6: 业务模块从 app.tasks 只能导入 app.tasks.dispatch
        if (
            src_domain is not None
            and _matches_prefix(dst, "app.tasks")
            and not _matches_prefix(dst, "app.tasks.dispatch")
        ):
            violations.append(f"[R6] {loc} 业务模块导入 {dst} 违规：从 app.tasks 只能导入 app.tasks.dispatch")

    return violations


def _is_allowed_table_literal_module(module: str) -> bool:
    if module in _TABLE_LITERAL_ALLOWED_MODULES:
        return True
    return any(_matches_prefix(module, prefix) for prefix in _TABLE_LITERAL_ALLOWED_PREFIXES)


def collect_forbidden_table_string_violations(package_root: Path, package: str) -> list[str]:
    """R7: 禁止在 app/tasks、队列 ORM 模型定义与迁移目录之外出现队列表名字符串。"""
    violations: list[str] = []
    for file_path in sorted(package_root.rglob("*.py")):
        module_name, _is_pkg = _module_name_for_file(package_root, package, file_path)
        if _is_allowed_table_literal_module(module_name):
            continue
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant):
                continue
            if isinstance(node.value, str):
                raw_text = node.value
            elif isinstance(node.value, bytes):
                raw_text = node.value.decode("utf-8", errors="ignore")
            else:
                continue
            lowered = raw_text.lower()
            violations.extend(
                f"[R7] {module_name}:{node.lineno} 禁止在 app.tasks、队列模型定义与迁移目录之外"
                f"出现队列表名字符串 {token!r}"
                for token in FORBIDDEN_QUEUE_TABLE_TOKENS
                if token in lowered
            )
    return violations
