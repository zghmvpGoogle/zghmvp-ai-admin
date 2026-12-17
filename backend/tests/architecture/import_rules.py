"""模块导入方向架构守卫：基于标准库 ast 扫描全包导入边、门面符号访问与表名字符串。"""

import ast
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final

BASE_LAYERS: tuple[str, ...] = (
    "app.core",
    "app.db",
    "app.auth",
    "app.tenancy",
    "app.ops",
    "app.notifications",
    "app.engine",
    "app.ai",
)

# app.tasks.dispatch 门面对外公开 API 白名单：业务模块及其他非 app.tasks 模块禁止经门面访问其余符号
DISPATCH_FACADE_PUBLIC_API: frozenset[str] = frozenset(
    {
        "SAFE_TECHNICAL_FAILURE_MESSAGE",
        "DispatchResult",
        "DispatchStatus",
        "OutboxEnqueueResult",
        "PlatformTaskJobState",
        "PreRestorePostFinishedTask",
        "PreparedTenantRetry",
        "QueueHealthMetrics",
        "TaskCenterMeta",
        "TaskKindDescriptor",
        "TaskPayload",
        "TaskRecord",
        "TaskResultActionType",
        "TaskStatus",
        "TaskVisibility",
        "TaskWorkspace",
        "TenantQueueRestoreReport",
        "TenantTaskPayload",
        "count_active_tenant_doing_jobs",
        "defer_platform_task",
        "delete_tenant_task_dispatches",
        "enqueue_tenant_task",
        "find_inflight_tenant_drop_ids",
        "get_my_task",
        "get_platform_task_job_state",
        "list_my_tasks",
        "list_platform_tasks",
        "list_tenant_tasks",
        "manual_retry_platform_task",
        "mark_failed",
        "mark_succeeded",
        "prepare_tenant_task_retry",
        "query_queue_health_metrics",
        "reconcile_tenant_queue_after_restore",
        "register_task_kind",
        "report_progress",
    }
)


# 受控表名字符串边界（ADR 0012 / 租户库 / 组织权限迁移）
@dataclass(frozen=True, slots=True)
class _TableLiteralRule:
    tokens: tuple[str, ...]
    allowed_prefixes: tuple[str, ...]
    allowed_modules: frozenset[str]
    scope_label: str


FORBIDDEN_QUEUE_TABLE_TOKENS: tuple[str, ...] = (
    "procrastinate_",
    "task_dispatches",
    "tenant_outbox",
)
FORBIDDEN_TENANT_CONTROLLED_TABLE_TOKENS: tuple[str, ...] = (
    "tenant_audit_events",
    "export_snapshot_rows",
    "policy_version",
)
FORBIDDEN_CONFIG_TABLE_TOKENS: tuple[str, ...] = (
    "platform_config_values",
    "platform_config_state",
    "tenant_config_overrides",
    "tenant_config_state",
)
DEPARTMENT_CLOSURE_ALLOWLIST: Final[Mapping[str, str]] = MappingProxyType(
    {
        "app.modules.tenants.service": "开通第 3 步幂等写入根部门闭包自身行（只写不做数据范围过滤）",
        "app.modules.org.service": (
            "部门树新增 / 移动 / 删除时维护部门闭包，并向 users 提供子树展开与祖先补全（不做数据范围过滤）"
        ),
    }
)
_CONTROLLED_TENANT_ORM_SYMBOLS: Final[frozenset[str]] = frozenset({"PolicyVersion", "TenantAuditEvent"})
_CONTROLLED_TENANT_ORM_RULE: Final[_TableLiteralRule] = _TableLiteralRule(
    tokens=("tenant_audit_events", "policy_version"),
    allowed_prefixes=("app.auth", "app.modules.audit", "migrations"),
    allowed_modules=frozenset({"app.db.tenant.audit", "app.db.tenant.rbac", "app.db.audit_partitioning"}),
    scope_label="app.auth、app.modules.audit、租户审计/策略模型定义与迁移目录",
)
_TABLE_LITERAL_RULES: tuple[_TableLiteralRule, ...] = (
    _TableLiteralRule(
        tokens=FORBIDDEN_QUEUE_TABLE_TOKENS,
        allowed_prefixes=("app.tasks", "migrations"),
        allowed_modules=frozenset({"app.db.platform.task_dispatches", "app.db.tenant.outbox"}),
        scope_label="app.tasks、队列模型定义与迁移目录",
    ),
    _CONTROLLED_TENANT_ORM_RULE,
    _TableLiteralRule(
        tokens=("platform_audit_logs",),
        allowed_prefixes=("app.modules.audit", "migrations"),
        allowed_modules=frozenset({"app.db.platform.audit", "app.db.audit_partitioning"}),
        scope_label="app.modules.audit、平台审计写入底座与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("stored_files",),
        allowed_prefixes=("app.modules.files", "migrations"),
        allowed_modules=frozenset(
            {
                "app.db.tenant.files",
                "app.db.tenant.exports",
                "app.db.tenant.announcements",
                "app.db.tenant.analysis",
                "app.db.platform.files",
                "app.db.platform.announcements",
            }
        ),
        scope_label="app.modules.files、文件/导出/公告/分析外键模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("platform_stored_files",),
        allowed_prefixes=("app.modules.files", "migrations"),
        allowed_modules=frozenset({"app.db.platform.files", "app.db.platform.announcements"}),
        scope_label="app.modules.files、平台文件/平台公告外键模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("tenant_storage_usage",),
        allowed_prefixes=("app.modules.files", "migrations"),
        allowed_modules=frozenset({"app.db.tenant.files"}),
        scope_label="app.modules.files、文件模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("export_snapshot_rows",),
        allowed_prefixes=("app.modules.exports", "migrations"),
        allowed_modules=frozenset({"app.db.tenant.exports"}),
        scope_label="app.modules.exports、导出模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=FORBIDDEN_CONFIG_TABLE_TOKENS,
        allowed_prefixes=("migrations",),
        allowed_modules=frozenset(
            {
                "app.core.config_store",
                "app.db.platform.config",
                "app.db.tenant.config",
            }
        ),
        scope_label="app.core.config_store、配置表 ORM 模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("user_groups", "user_group_members", "user_group_role_assignments"),
        allowed_prefixes=("app.modules.groups", "app.modules.grants", "app.auth", "migrations"),
        allowed_modules=frozenset({"app.db.tenant.groups", "app.db.tenant.grants"}),
        scope_label="app.modules.groups、app.modules.grants、app.auth、用户组模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=(
            "employee_direct_grants",
            "role_deny_rules",
            "delegations",
            "delegation_permissions",
            "delegation_departments",
            "sod_rules",
            "permission_templates",
            "permission_template_items",
        ),
        allowed_prefixes=("app.modules.grants", "app.modules.roles", "app.modules.groups", "app.auth", "migrations"),
        allowed_modules=frozenset({"app.db.tenant.grants", "app.db.tenant.delegations", "app.db.tenant.rbac"}),
        scope_label="app.modules.{grants,roles,groups}、app.auth、授权模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("high_risk_approvals",),
        allowed_prefixes=("app.modules.approvals", "app.modules.platform", "migrations"),
        allowed_modules=frozenset({"app.db.platform.approvals", "app.db.platform.accounts"}),
        scope_label="app.modules.approvals、app.modules.platform、高危审批模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("support_access_grants",),
        allowed_prefixes=("app.modules.support", "app.auth", "migrations"),
        allowed_modules=frozenset({"app.db.platform.support_access", "app.db.platform.auth_sessions"}),
        scope_label="app.modules.support、app.auth、排障授权模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("platform_notifications", "notification_preferences"),
        allowed_prefixes=("app.notifications", "app.modules.notifications", "migrations"),
        allowed_modules=frozenset(
            {
                "app.db.platform.notifications",
                "app.db.tenant.notifications",
                "app.db.tenant.notification_preferences",
            }
        ),
        scope_label="app.notifications、app.modules.notifications、通知模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("object_grants",),
        allowed_prefixes=("app.auth", "migrations"),
        allowed_modules=frozenset({"app.db.tenant.object_grants"}),
        scope_label="app.auth、对象级授权模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=(
            "announcement_versions",
            "announcement_version_files",
            "announcement_receipts",
            "platform_announcements",
            "platform_announcement_versions",
            "platform_announcement_version_files",
            "platform_announcement_receipts",
        ),
        allowed_prefixes=("app.modules.announcements", "app.auth.announcement_gate", "migrations"),
        allowed_modules=frozenset({"app.db.tenant.announcements", "app.db.platform.announcements"}),
        scope_label="app.modules.announcements、app.auth.announcement_gate、公告模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("ai_providers", "ai_models", "ai_platform_scene_routes"),
        allowed_prefixes=("app.modules.ai", "migrations"),
        allowed_modules=frozenset({"app.ai.gateway", "app.ai.providers", "app.auth.permissions", "app.db.platform.ai"}),
        scope_label="app.modules.ai、app.ai.gateway、平台 AI 模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("ai_quota_months", "ai_quota_reservations", "ai_rate_events", "ai_usage_daily"),
        allowed_prefixes=("app.modules.ai", "migrations"),
        allowed_modules=frozenset({"app.ai.quota", "app.ai.metering", "app.db.platform.ai"}),
        scope_label="app.ai.quota、app.ai.metering、app.modules.ai、平台 AI 额度计量模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("ai_confirmations", "ai_runs", "ai_messages", "ai_conversations"),
        allowed_prefixes=("app.modules.ai", "migrations"),
        allowed_modules=frozenset({"app.db.tenant.ai"}),
        scope_label="app.modules.ai、租户 AI 会话/运行/确认模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("ai_tenant_keys", "ai_tenant_scene_routes"),
        allowed_prefixes=("app.modules.ai", "migrations"),
        allowed_modules=frozenset({"app.ai.gateway", "app.db.tenant.ai"}),
        scope_label="app.modules.ai、app.ai.gateway、租户 AI 配置模型定义与迁移目录",
    ),
    _TableLiteralRule(
        tokens=("ai_model_calls",),
        allowed_prefixes=("app.modules.ai", "migrations"),
        allowed_modules=frozenset({"app.ai.metering", "app.modules.audit.retention", "app.db.tenant.ai"}),
        scope_label="app.ai.metering、app.modules.ai、留存清理、租户 AI 计量模型定义与迁移目录",
    ),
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
    should_append_name = base in {
        "app",
        "app.db",
        "app.db.platform",
        "app.db.tenant",
        "app.modules",
        "app.tasks",
        "app.tasks.dispatch",
        "migrations",
        "migrations.platform",
        "migrations.tenant",
    } or (len(parts) == 3 and parts[0] == "app" and parts[1] == "modules")

    targets: list[str] = []
    if not should_append_name:
        # 即使 base 不在显式展开集合中，只要 base + alias 指向双库或迁移隔离边界，仍展开为独立导入边
        cross_db_targets = [
            f"{base}.{alias.name}"
            for alias in aliases
            if base
            and alias.name != "*"
            and any(
                _matches_prefix(f"{base}.{alias.name}", prefix)
                for prefix in ("app.db.platform", "app.db.tenant", "migrations.platform", "migrations.tenant")
            )
        ]
        if cross_db_targets:
            return cross_db_targets
        return [base] if base else []

    for alias in aliases:
        if alias.name == "*":
            if base == "app.tasks.dispatch":
                targets.append("app.tasks.dispatch.*")
            elif base:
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


def _dotted_expr_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_expr_name(node.value)
        if parent is not None:
            return f"{parent}.{node.attr}"
    return None


def cross_db_import_violations(edges: list[ImportEdge]) -> list[str]:
    """R1: 平台库/平台迁移与租户库/租户迁移严禁相互导入（含包级 from app.db import platform|tenant 与相对导入）。"""
    violations: list[str] = []
    for edge in edges:
        src = edge.importer
        dst = edge.imported
        loc = f"{src}:{edge.lineno}"
        src_is_platform = _matches_prefix(src, "app.db.platform") or _matches_prefix(src, "migrations.platform")
        src_is_tenant = _matches_prefix(src, "app.db.tenant") or _matches_prefix(src, "migrations.tenant")
        dst_is_platform = _matches_prefix(dst, "app.db.platform") or _matches_prefix(dst, "migrations.platform")
        dst_is_tenant = _matches_prefix(dst, "app.db.tenant") or _matches_prefix(dst, "migrations.tenant")
        if src_is_platform and dst_is_tenant:
            violations.append(f"[R1] {loc} 平台库/平台迁移禁止导入租户库模块 {dst}")
        elif src_is_tenant and dst_is_platform:
            violations.append(f"[R1] {loc} 租户库/租户迁移禁止导入平台库模块 {dst}")
    return violations


FORBIDDEN_ENGINE_IMPORT_PREFIXES: tuple[str, ...] = (
    "fastapi",
    "starlette",
    "sqlalchemy",
    "app.modules",
    "app.auth",
    "app.tenancy",
    "app.db",
    "app.tasks",
    "app.notifications",
    "app.ai",
    "app.ops",
)
FORBIDDEN_ENGINE_ROW_LOOP_ATTRS: frozenset[str] = frozenset(
    {
        "map_elements",
        "map_rows",
        "iter_rows",
    }
)


def engine_purity_violations(edges: list[ImportEdge]) -> list[str]:
    """R9: 计算引擎 app.engine 必须保持纯计算隔离，禁止导入 Web/ORM/鉴权/多租户/业务模块/任务/通知。"""
    violations: list[str] = []
    for edge in edges:
        if not _matches_prefix(edge.importer, "app.engine"):
            continue
        loc = f"{edge.importer}:{edge.lineno}"
        for forbidden in FORBIDDEN_ENGINE_IMPORT_PREFIXES:
            if _matches_prefix(edge.imported, forbidden):
                violations.append(f"[R9] {loc} 计算引擎 app.engine 禁止导入外层框架或业务依赖 {edge.imported}")
                break
    return violations


def collect_engine_row_loop_violations(package_root: Path, package: str = "app.engine") -> list[str]:
    """R10: 计算引擎 app.engine 禁止调用 Polars 逐行低效方法 .map_elements / .map_rows / .iter_rows；
    且 ts_forecast 实现禁止对数据列调用 .to_list() 回落 Python 逐行递推（BL-008）。
    """
    if not package_root.exists():
        return []
    violations: list[str] = []
    for file_path in sorted(package_root.rglob("*.py")):
        module_name, _is_pkg = _module_name_for_file(package_root, package, file_path)
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        violations.extend(
            f"[R10] {module_name}:{node.lineno} 计算引擎禁止使用逐行方法 "
            f".{node.func.attr}()，必须改用 Polars 向量化表达式"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in FORBIDDEN_ENGINE_ROW_LOOP_ATTRS
        )
        if module_name == "app.engine.analytics.ml_ops":
            for fn in tree.body:
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                    fn.name in {"_apply_ts_forecast", "_build_future_time_frame", "_run_holt_linear_duckdb"}
                    or fn.name.startswith("_forecast_")
                ):
                    violations.extend(
                        f"[R10] {module_name}:{sub.lineno} ts_forecast 函数 {fn.name} 禁止调用 .to_list() 退化逐行循环"
                        for sub in ast.walk(fn)
                        if isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "to_list"
                    )
    return violations


def import_violations(edges: list[ImportEdge]) -> list[str]:
    violations: list[str] = cross_db_import_violations(edges) + engine_purity_violations(edges)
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

        # R6: 业务模块从 app.tasks 只能导入 app.tasks.dispatch，且通过门面仅可导入白名单公开 API
        if src_domain is not None and _matches_prefix(dst, "app.tasks"):
            if not _matches_prefix(dst, "app.tasks.dispatch"):
                violations.append(f"[R6] {loc} 业务模块导入 {dst} 违规：从 app.tasks 只能导入 app.tasks.dispatch")
            elif dst.startswith("app.tasks.dispatch."):
                symbol = dst.removeprefix("app.tasks.dispatch.")
                if symbol not in DISPATCH_FACADE_PUBLIC_API:
                    violations.append(f"[R6] {loc} 禁止经门面 app.tasks.dispatch 导入非公开符号 {symbol}")

        # R6b: 非 app.tasks 模块（如 scripts/、底座层）经 app.tasks.dispatch 导入符号同样受白名单约束
        if not _matches_prefix(src, "app.tasks") and src_domain is None and dst.startswith("app.tasks.dispatch."):
            symbol = dst.removeprefix("app.tasks.dispatch.")
            if symbol not in DISPATCH_FACADE_PUBLIC_API:
                violations.append(f"[R6] {loc} 禁止经门面 app.tasks.dispatch 导入非公开符号 {symbol}")

    return violations


class _ScopeKind(StrEnum):
    MODULE = "module"
    FUNCTION = "function"
    CLASS = "class"
    COMPREHENSION = "comprehension"


@dataclass
class _ScopeFrame:
    kind: _ScopeKind
    bindings: dict[str, bool] = field(default_factory=dict)
    dotted_dispatch_imported: bool = False


class _DispatchFacadeVisitor(ast.NodeVisitor):
    """严格遵循 Python 词法作用域模型追踪 app.tasks.dispatch 导入与别名。

    关键不变量：
    - 类体命名空间（CLASS）仅对当前类体顶层求值的表达式可见，不参与嵌套函数/方法/lambda/推导式/嵌套类的裸名查找；
    - 推导式最外层 iter 在外围作用域求值，循环目标、ifs、后续 iter 与元素表达式在独立推导式局部作用域求值；
    - 海象运算符（NamedExpr）按 PEP 572 绑定到最近的外围非推导式作用域。
    """

    def __init__(self, *, module_name: str, is_pkg: bool) -> None:
        self._module_name = module_name
        self._is_pkg = is_pkg
        self._frames: list[_ScopeFrame] = [_ScopeFrame(kind=_ScopeKind.MODULE)]
        self.violations: list[str] = []

    def _visible_frames(self) -> Iterator[_ScopeFrame]:
        yield self._frames[-1]
        for frame in reversed(self._frames[:-1]):
            if frame.kind is not _ScopeKind.CLASS:
                yield frame

    def _non_comprehension_frame(self) -> _ScopeFrame:
        for frame in reversed(self._frames):
            if frame.kind is not _ScopeKind.COMPREHENSION:
                return frame
        return self._frames[0]

    def _is_dispatch_name(self, name: str) -> bool:
        for frame in self._visible_frames():
            if name in frame.bindings:
                return frame.bindings[name]
        return False

    def _is_app_shadowed(self) -> bool:
        for frame in self._visible_frames():
            if "app" in frame.bindings:
                return not frame.bindings["app"]
        return False

    def _is_dispatch_expr(self, node: ast.AST) -> bool:
        if isinstance(node, ast.NamedExpr):
            return self._is_dispatch_expr(node.value)
        if isinstance(node, ast.Name):
            return self._is_dispatch_name(node.id)
        if _dotted_expr_name(node) == "app.tasks.dispatch":
            return (
                any(frame.dotted_dispatch_imported for frame in self._visible_frames()) and not self._is_app_shadowed()
            )
        return False

    def _bind_target_in_frame(self, frame: _ScopeFrame, target: ast.AST, is_dispatch: bool) -> None:
        if isinstance(target, ast.Name):
            frame.bindings[target.id] = is_dispatch
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._bind_target_in_frame(frame, elt, False)
        elif isinstance(target, ast.Starred):
            self._bind_target_in_frame(frame, target.value, False)
        else:
            self.visit(target)

    def _bind_assign_in_frame(self, frame: _ScopeFrame, target: ast.AST, value: ast.AST | None) -> None:
        if value is None:
            self._bind_target_in_frame(frame, target, False)
            return
        if isinstance(target, ast.Name):
            frame.bindings[target.id] = self._is_dispatch_expr(value)
            return
        if (
            isinstance(target, (ast.Tuple, ast.List))
            and isinstance(value, (ast.Tuple, ast.List))
            and len(target.elts) == len(value.elts)
        ):
            for t_elt, v_elt in zip(target.elts, value.elts, strict=True):
                self._bind_assign_in_frame(frame, t_elt, v_elt)
            return
        self._bind_target_in_frame(frame, target, False)

    def _bind_arguments(self, args: ast.arguments) -> None:
        bindings = self._frames[-1].bindings
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
            bindings[arg.arg] = False
        if args.vararg is not None:
            bindings[args.vararg.arg] = False
        if args.kwarg is not None:
            bindings[args.kwarg.arg] = False

    def visit_Import(self, node: ast.Import) -> None:
        frame = self._frames[-1]
        for alias in node.names:
            if alias.name == "app.tasks.dispatch":
                if alias.asname is not None:
                    frame.bindings[alias.asname] = True
                else:
                    frame.dotted_dispatch_imported = True
                    frame.bindings.pop("app", None)
            elif alias.asname is not None:
                frame.bindings[alias.asname] = False
            else:
                top_name = alias.name.split(".", 1)[0]
                if top_name != "app":
                    frame.bindings[top_name] = False

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = _resolve_from_base(self._module_name, self._is_pkg, node.level, node.module)
        bindings = self._frames[-1].bindings
        for alias in node.names:
            if alias.name == "*":
                continue
            bound = alias.asname or alias.name
            bindings[bound] = base == "app.tasks" and alias.name == "dispatch"

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        frame = self._frames[-1]
        for target in node.targets:
            self._bind_assign_in_frame(frame, target, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.annotation is not None:
            self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
        self._bind_assign_in_frame(self._frames[-1], node.target, node.value)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.visit(node.value)
        self._bind_assign_in_frame(self._non_comprehension_frame(), node.target, node.value)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
            self.visit(default)
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg.annotation is not None:
                self.visit(arg.annotation)
        if node.args.vararg is not None and node.args.vararg.annotation is not None:
            self.visit(node.args.vararg.annotation)
        if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
            self.visit(node.args.kwarg.annotation)
        if node.returns is not None:
            self.visit(node.returns)

        self._frames[-1].bindings[node.name] = False
        self._frames.append(_ScopeFrame(kind=_ScopeKind.FUNCTION))
        try:
            self._bind_arguments(node.args)
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._frames.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)

        self._frames[-1].bindings[node.name] = False
        self._frames.append(_ScopeFrame(kind=_ScopeKind.CLASS))
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._frames.pop()

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)):
            self.visit(default)
        self._frames.append(_ScopeFrame(kind=_ScopeKind.FUNCTION))
        try:
            self._bind_arguments(node.args)
            self.visit(node.body)
        finally:
            self._frames.pop()

    def _visit_comprehension(
        self,
        generators: Sequence[ast.comprehension],
        body_exprs: Sequence[ast.AST | None],
    ) -> None:
        # Python 规范：最外层 generators[0].iter 在外围作用域中求值
        if generators:
            self.visit(generators[0].iter)
        self._frames.append(_ScopeFrame(kind=_ScopeKind.COMPREHENSION))
        try:
            comp_frame = self._frames[-1]
            for idx, gen in enumerate(generators):
                if idx > 0:
                    self.visit(gen.iter)
                self._bind_target_in_frame(comp_frame, gen.target, False)
                for if_clause in gen.ifs:
                    self.visit(if_clause)
            for expr in body_exprs:
                if expr is not None:
                    self.visit(expr)
        finally:
            self._frames.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, (node.elt,))

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, (node.elt,))

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, (node.elt,))

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node.generators, (node.key, node.value))

    def visit_For(self, node: ast.For) -> None:
        self.visit(node.iter)
        self._bind_target_in_frame(self._frames[-1], node.target, False)
        for stmt in (*node.body, *node.orelse):
            self.visit(stmt)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self.visit(node.iter)
        self._bind_target_in_frame(self._frames[-1], node.target, False)
        for stmt in (*node.body, *node.orelse):
            self.visit(stmt)

    def visit_With(self, node: ast.With) -> None:
        frame = self._frames[-1]
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._bind_target_in_frame(frame, item.optional_vars, False)
        for stmt in node.body:
            self.visit(stmt)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        frame = self._frames[-1]
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._bind_target_in_frame(frame, item.optional_vars, False)
        for stmt in node.body:
            self.visit(stmt)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
        if node.name is not None:
            self._frames[-1].bindings[node.name] = False
        for stmt in node.body:
            self.visit(stmt)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if self._is_dispatch_expr(node.value) and node.attr not in DISPATCH_FACADE_PUBLIC_API:
            target_label = _dotted_expr_name(node.value) or "dispatch"
            self.violations.append(
                f"[R6] {self._module_name}:{node.lineno} 禁止经门面别名 {target_label} 访问非公开属性 {node.attr}"
            )
            return
        self.visit(node.value)

    def visit_Call(self, node: ast.Call) -> None:
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and self._is_dispatch_expr(node.args[0])
        ):
            attr_arg = node.args[1]
            if not (
                isinstance(attr_arg, ast.Constant)
                and isinstance(attr_arg.value, str)
                and attr_arg.value in DISPATCH_FACADE_PUBLIC_API
            ):
                target_label = _dotted_expr_name(node.args[0]) or "dispatch"
                self.violations.append(
                    f"[R6] {self._module_name}:{node.lineno} 禁止通过 getattr({target_label}, ...) 访问非公开符号"
                )
        self.generic_visit(node)


def collect_dispatch_facade_violations(package_root: Path, package: str) -> list[str]:
    """R6 增强：按词法作用域拦截非 app.tasks 模块经 app.tasks.dispatch 别名属性访问或 getattr 绕过。"""
    violations: list[str] = []
    for file_path in sorted(package_root.rglob("*.py")):
        module_name, is_pkg = _module_name_for_file(package_root, package, file_path)
        if _matches_prefix(module_name, "app.tasks"):
            continue
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        visitor = _DispatchFacadeVisitor(module_name=module_name, is_pkg=is_pkg)
        visitor.visit(tree)
        violations.extend(visitor.violations)
    return violations


def _is_allowed_for_rule(module: str, rule: _TableLiteralRule) -> bool:
    if module in rule.allowed_modules:
        return True
    return any(_matches_prefix(module, prefix) for prefix in rule.allowed_prefixes)


def collect_forbidden_table_string_violations(package_root: Path, package: str) -> list[str]:
    """R7: 禁止在对应底座/领域与 ORM 模型、迁移目录之外出现受控表名字符串或直接导入/引用受控租户 ORM 类。"""
    violations: list[str] = []
    for file_path in sorted(package_root.rglob("*.py")):
        module_name, is_pkg = _module_name_for_file(package_root, package, file_path)
        active_rules = [rule for rule in _TABLE_LITERAL_RULES if not _is_allowed_for_rule(module_name, rule)]
        if not active_rules:
            continue
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        check_tenant_orm = _CONTROLLED_TENANT_ORM_RULE in active_rules
        seen_orm_lines: set[tuple[int, str]] = set()

        def _add_orm_violation(
            lineno: int,
            symbol_or_desc: str,
            *,
            _mod: str = module_name,
            _seen: set[tuple[int, str]] = seen_orm_lines,
        ) -> None:
            key = (lineno, symbol_or_desc)
            if key not in _seen:
                _seen.add(key)
                violations.append(
                    f"[R7] {_mod}:{lineno} 禁止在 {_CONTROLLED_TENANT_ORM_RULE.scope_label} 之外"
                    f"导入或引用受控租户 ORM 模型 {symbol_or_desc}"
                )

        for node in ast.walk(tree):
            if check_tenant_orm:
                if isinstance(node, ast.ImportFrom):
                    base = _resolve_from_base(module_name, is_pkg, node.level, node.module)
                    for alias in node.names:
                        if alias.name in _CONTROLLED_TENANT_ORM_SYMBOLS:
                            _add_orm_violation(node.lineno, alias.name)
                        elif alias.name == "*" and base in {
                            "app.db.tenant.rbac",
                            "app.db.tenant.audit",
                            "app.db.tenant",
                        }:
                            _add_orm_violation(node.lineno, f"{base}.*")
                        elif base == "app.db.tenant" and alias.name == "audit":
                            _add_orm_violation(node.lineno, "app.db.tenant.audit")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "app.db.tenant.audit" or alias.name.startswith("app.db.tenant.audit."):
                            _add_orm_violation(node.lineno, alias.name)
                elif isinstance(node, ast.Name) and node.id in _CONTROLLED_TENANT_ORM_SYMBOLS:
                    _add_orm_violation(node.lineno, node.id)
                elif isinstance(node, ast.Attribute) and node.attr in _CONTROLLED_TENANT_ORM_SYMBOLS:
                    _add_orm_violation(node.lineno, node.attr)
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "getattr"
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                    and node.args[1].value in _CONTROLLED_TENANT_ORM_SYMBOLS
                ):
                    _add_orm_violation(node.lineno, node.args[1].value)

            if not isinstance(node, ast.Constant):
                continue
            if isinstance(node.value, str):
                raw_text = node.value
            elif isinstance(node.value, bytes):
                raw_text = node.value.decode("utf-8", errors="ignore")
            else:
                continue
            lowered = raw_text.lower()
            for rule in active_rules:
                violations.extend(
                    f"[R7] {module_name}:{node.lineno} 禁止在 {rule.scope_label} 之外出现受控表名字符串 {token!r}"
                    for token in rule.tokens
                    if token in lowered
                )
    return violations


def collect_department_closure_violations(package_root: Path, package: str) -> list[str]:
    """R8: 业务模块禁止直接引用部门闭包（ORM、纯引擎类型、模块对象或表名字符串）做数据范围过滤。"""
    violations: list[str] = []
    msg_suffix = "业务模块禁止直接引用部门闭包做数据范围过滤，只能使用 app.auth 的 scope_filter / scope_filter_all"

    def _record_violation(
        seen: set[tuple[int, str]],
        mod: str,
        lineno: int,
        kind: str,
    ) -> None:
        key = (lineno, kind)
        if key not in seen:
            seen.add(key)
            violations.append(f"[R8] {mod}:{lineno} {msg_suffix}")

    for file_path in sorted(package_root.rglob("*.py")):
        module_name, is_pkg = _module_name_for_file(package_root, package, file_path)
        if not module_name.startswith("app.modules.") or module_name in DEPARTMENT_CLOSURE_ALLOWLIST:
            continue

        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        reported_lines: set[tuple[int, str]] = set()

        closure_symbol_names = {"DepartmentClosure", "DepartmentClosureRow"}
        closure_wildcard_sources = {
            "app.db.tenant.departments",
            "app.auth.permission_engine",
            *DEPARTMENT_CLOSURE_ALLOWLIST,
        }

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                base = _resolve_from_base(module_name, is_pkg, node.level, node.module)
                if any(alias.name in closure_symbol_names for alias in node.names):
                    _record_violation(reported_lines, module_name, node.lineno, "import_closure_symbol")
                elif base in closure_wildcard_sources and any(alias.name == "*" for alias in node.names):
                    _record_violation(reported_lines, module_name, node.lineno, "import_closure_wildcard")
                elif base == "app.db.tenant" and any(alias.name in {"departments", "*"} for alias in node.names):
                    _record_violation(reported_lines, module_name, node.lineno, "import_tenant_departments_mod")
            elif isinstance(node, ast.Import):
                if any(
                    alias.name == "app.db.tenant.departments" or alias.name.startswith("app.db.tenant.departments.")
                    for alias in node.names
                ):
                    _record_violation(reported_lines, module_name, node.lineno, "import_departments_mod")
            elif isinstance(node, ast.Name) and node.id in closure_symbol_names:
                _record_violation(reported_lines, module_name, node.lineno, "name_ref")
            elif isinstance(node, ast.Attribute) and node.attr in closure_symbol_names:
                _record_violation(reported_lines, module_name, node.lineno, "attr_ref")
            elif isinstance(node, ast.Constant):
                if isinstance(node.value, str):
                    raw_text = node.value
                elif isinstance(node.value, bytes):
                    raw_text = node.value.decode("utf-8", errors="ignore")
                else:
                    continue
                if "department_closure" in raw_text.lower():
                    _record_violation(reported_lines, module_name, node.lineno, "table_literal")

    return violations
