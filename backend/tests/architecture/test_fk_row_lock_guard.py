"""架构守卫：禁止对被外键引用的父表模型获取裸 FOR UPDATE 行锁（含未授权 DELETE）。

不变式（ADR / 全局锁序证明）：
- PostgreSQL 外键检查隐式获取被引用父行的 FOR KEY SHARE 锁；FOR KEY SHARE 仅与 FOR UPDATE
  （及隐式获取 FOR UPDATE 的 DELETE / 改键列 UPDATE）冲突。
- 因此受外键引用的平台/租户父表（PlatformAccount、Plan、Department、Employee、Role）严禁任何代码路径获取
  裸 FOR UPDATE（必须显式指定 key_share=True 即 FOR NO KEY UPDATE，或 read=True 即 FOR SHARE），
  唯一窄豁免为 app.modules.org.service 在 policy_version 互斥下复核六类引用计数为 0 后的单处叶子部门删除。
"""

import ast
import re
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Final

BACKEND_DIR = Path(__file__).resolve().parents[2]
_PROTECTED_MODELS: frozenset[str] = frozenset({"PlatformAccount", "Plan", "Department", "Employee", "Role"})
_PROTECTED_TABLES: frozenset[str] = frozenset({"platform_accounts", "plans", "departments", "employees", "roles"})
ORM_DELETE_ALLOWLIST: Final[Mapping[tuple[str, str], str]] = MappingProxyType(
    {
        ("app.modules.org.service", "Department"): "叶子部门删除：在 policy_version 互斥下复核六类引用后删除",
    }
)
_PACKAGE_SUBMODULE_MODELS: Final[Mapping[tuple[str, str], str]] = MappingProxyType(
    {
        ("app.db.platform", "accounts"): "PlatformAccount",
        ("app.db.platform", "plans"): "Plan",
        ("app.db.tenant", "departments"): "Department",
        ("app.db.tenant", "employees"): "Employee",
        ("app.db.tenant", "rbac"): "Role",
    }
)
_DOTTED_SUBMODULE_MODELS: Final[Mapping[str, str]] = MappingProxyType(
    {
        ".accounts": "PlatformAccount",
        ".plans": "Plan",
        ".departments": "Department",
        ".employees": "Employee",
        ".rbac": "Role",
    }
)
_RAW_SQL_BARE_FOR_UPDATE_RE = re.compile(
    r"\bfrom\s+(?:public\.)?(platform_accounts|plans|departments|employees|roles)\b[\s\S]*?\bfor\s+update\b",
    re.IGNORECASE,
)
_RAW_SQL_DELETE_RE = re.compile(
    r"\bdelete\s+from\s+(?:public\.)?(platform_accounts|plans|departments|employees|roles)\b",
    re.IGNORECASE,
)


def _module_name_for_file(package_root: Path, package: str, file_path: Path) -> str:
    rel = file_path.relative_to(package_root)
    if file_path.name == "__init__.py":
        parts = rel.parts[:-1]
        return ".".join((package, *parts)) if parts else package
    return ".".join((package, *rel.with_suffix("").parts))


def _collect_protected_model_aliases(tree: ast.AST) -> tuple[dict[str, str], dict[str, set[str]]]:
    """收集当前文件内受保护模型的直接别名与模块导入别名。"""
    direct_aliases: dict[str, str] = {name: name for name in _PROTECTED_MODELS}
    module_models: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _PROTECTED_MODELS:
                    direct_aliases[alias.asname or alias.name] = alias.name
                elif node.module is not None and (node.module, alias.name) in _PACKAGE_SUBMODULE_MODELS:
                    mod_alias = alias.asname or alias.name
                    model = _PACKAGE_SUBMODULE_MODELS[(node.module, alias.name)]
                    module_models.setdefault(mod_alias, set()).add(model)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                for suffix, model in _DOTTED_SUBMODULE_MODELS.items():
                    if alias.name.endswith(suffix):
                        module_models.setdefault(alias.asname or alias.name, set()).add(model)
    return direct_aliases, module_models


def _resolve_protected_model(
    node: ast.AST,
    *,
    direct_aliases: dict[str, str],
    module_models: dict[str, set[str]],
) -> str | None:
    """判断表达式是否为受保护模型类或其列属性（如 PlatformAccount / PlatformAccount.id / accounts.PlatformAccount）。"""
    if isinstance(node, ast.Name):
        return direct_aliases.get(node.id)
    if isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.Name):
            if node.value.id in direct_aliases:
                return direct_aliases[node.value.id]
            allowed = module_models.get(node.value.id, set())
            if node.attr in allowed:
                return node.attr
        if isinstance(node.value, ast.Attribute) and isinstance(node.value.value, ast.Name):
            allowed = module_models.get(node.value.value.id, set())
            if node.value.attr in allowed:
                return node.value.attr
    return None


def _select_call_protected_model(
    call: ast.Call,
    *,
    direct_aliases: dict[str, str],
    module_models: dict[str, set[str]],
) -> str | None:
    func = call.func
    is_select = (isinstance(func, ast.Name) and func.id == "select") or (
        isinstance(func, ast.Attribute) and func.attr == "select"
    )
    if not is_select:
        return None
    for arg in call.args:
        matched = _resolve_protected_model(arg, direct_aliases=direct_aliases, module_models=module_models)
        if matched is not None:
            return matched
    return None


def _delete_call_protected_model(
    call: ast.Call,
    *,
    direct_aliases: dict[str, str],
    module_models: dict[str, set[str]],
) -> str | None:
    func = call.func
    is_delete = (isinstance(func, ast.Name) and func.id == "delete") or (
        isinstance(func, ast.Attribute) and func.attr == "delete"
    )
    if not is_delete:
        return None
    for arg in call.args:
        matched = _resolve_protected_model(arg, direct_aliases=direct_aliases, module_models=module_models)
        if matched is not None:
            return matched
    return None


def _expr_protected_model(
    expr: ast.AST,
    *,
    direct_aliases: dict[str, str],
    module_models: dict[str, set[str]],
    tainted_vars: dict[str, str],
) -> str | None:
    if isinstance(expr, ast.Name):
        return tainted_vars.get(expr.id)
    if isinstance(expr, ast.IfExp):
        return _expr_protected_model(
            expr.body,
            direct_aliases=direct_aliases,
            module_models=module_models,
            tainted_vars=tainted_vars,
        ) or _expr_protected_model(
            expr.orelse,
            direct_aliases=direct_aliases,
            module_models=module_models,
            tainted_vars=tainted_vars,
        )
    if isinstance(expr, ast.Call):
        direct = _select_call_protected_model(expr, direct_aliases=direct_aliases, module_models=module_models)
        if direct is not None:
            return direct
        if isinstance(expr.func, ast.Attribute):
            return _expr_protected_model(
                expr.func.value,
                direct_aliases=direct_aliases,
                module_models=module_models,
                tainted_vars=tainted_vars,
            )
    return None


def _has_safe_for_update_kwargs(call: ast.Call) -> bool:
    """with_for_update(...) 必须显式传入字面量 key_share=True 或 read=True，且不得包含 **kwargs 绕过。"""
    if call.args:
        return False
    has_safe_flag = False
    for kw in call.keywords:
        if kw.arg is None:
            return False
        if kw.arg in {"key_share", "read"} and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            has_safe_flag = True
    return has_safe_flag


def _has_safe_session_get_for_update(kw_value: ast.AST) -> bool:
    """session.get(..., with_for_update=...) 仅允许 None/False 或含 'key_share'/'read': True 的字典字面量。"""
    if isinstance(kw_value, ast.Constant) and kw_value.value in (False, None):
        return True
    if not isinstance(kw_value, ast.Dict):
        return False
    has_safe_flag = False
    for k, v in zip(kw_value.keys, kw_value.values, strict=True):
        if k is None:
            return False
        if (
            isinstance(k, ast.Constant)
            and k.value in {"key_share", "read"}
            and isinstance(v, ast.Constant)
            and v.value is True
        ):
            has_safe_flag = True
    return has_safe_flag


def _collect_docstring_node_ids(tree: ast.AST) -> set[int]:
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


def _iter_expr_roots(stmt: ast.stmt) -> list[ast.AST]:
    """提取当前语句自身的表达式根节点（不进入子语句块 body/orelse/finalbody/handlers/cases，避免重复扫描）。"""
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [*stmt.decorator_list]
    if isinstance(stmt, ast.If):
        return [stmt.test]
    if isinstance(stmt, ast.While):
        return [stmt.test]
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        return [stmt.target, stmt.iter]
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return [item.context_expr for item in stmt.items]
    if isinstance(stmt, ast.Try):
        return [h.type for h in stmt.handlers if h.type is not None]
    if isinstance(stmt, ast.Match):
        return [stmt.subject]
    return [stmt]


def _scan_scope(
    body: list[ast.stmt],
    *,
    module_name: str,
    direct_aliases: dict[str, str],
    module_models: dict[str, set[str]],
    tainted_vars: dict[str, str],
    allowlisted_delete_counts: dict[tuple[str, str], int],
    violations: list[str],
) -> None:
    for stmt in body:
        for root in _iter_expr_roots(stmt):
            for node in ast.walk(root):
                if not isinstance(node, ast.Call):
                    continue

                deleted_model = _delete_call_protected_model(
                    node,
                    direct_aliases=direct_aliases,
                    module_models=module_models,
                )
                if deleted_model is not None:
                    allow_key = (module_name, deleted_model)
                    if allow_key in ORM_DELETE_ALLOWLIST:
                        seen_count = allowlisted_delete_counts.get(allow_key, 0) + 1
                        allowlisted_delete_counts[allow_key] = seen_count
                        if seen_count > 1:
                            violations.append(
                                f"[R-FKRowLock] {module_name}:{node.lineno} 白名单内对 {deleted_model} "
                                "的 ORM DELETE 仅允许唯一一处调用"
                            )
                    else:
                        violations.append(
                            f"[R-FKRowLock] {module_name}:{node.lineno} 禁止对被外键引用的 "
                            f"{deleted_model} 执行 DELETE（隐式获取 FOR UPDATE）"
                        )
                    continue

                if isinstance(node.func, ast.Attribute) and node.func.attr == "with_for_update":
                    target_model = _expr_protected_model(
                        node.func.value,
                        direct_aliases=direct_aliases,
                        module_models=module_models,
                        tainted_vars=tainted_vars,
                    )
                    if target_model is not None and not _has_safe_for_update_kwargs(node):
                        violations.append(
                            f"[R-FKRowLock] {module_name}:{node.lineno} 禁止对 {target_model} "
                            "调用裸 .with_for_update()，必须显式指定 key_share=True（FOR NO KEY UPDATE）"
                            "或 read=True（FOR SHARE）"
                        )
                    continue

                if isinstance(node.func, ast.Attribute) and node.func.attr in {"get", "get_one"} and node.args:
                    target_model = _resolve_protected_model(
                        node.args[0],
                        direct_aliases=direct_aliases,
                        module_models=module_models,
                    )
                    if target_model is not None:
                        violations.extend(
                            f"[R-FKRowLock] {module_name}:{node.lineno} 禁止对 {target_model} 调用 "
                            f".{node.func.attr}(..., with_for_update=...) 获取 FOR UPDATE 行锁"
                            for kw in node.keywords
                            if kw.arg == "with_for_update" and not _has_safe_session_get_for_update(kw.value)
                        )

        if isinstance(stmt, ast.Assign) and stmt.value is not None:
            model = _expr_protected_model(
                stmt.value,
                direct_aliases=direct_aliases,
                module_models=module_models,
                tainted_vars=tainted_vars,
            )
            for target in stmt.targets:
                if isinstance(target, ast.Name) and model is not None:
                    tainted_vars[target.id] = model
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None and isinstance(stmt.target, ast.Name):
            model = _expr_protected_model(
                stmt.value,
                direct_aliases=direct_aliases,
                module_models=module_models,
                tainted_vars=tainted_vars,
            )
            if model is not None:
                tainted_vars[stmt.target.id] = model
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            _scan_scope(
                stmt.body,
                module_name=module_name,
                direct_aliases=direct_aliases,
                module_models=module_models,
                tainted_vars=dict(tainted_vars),
                allowlisted_delete_counts=allowlisted_delete_counts,
                violations=violations,
            )
        else:
            for child_attr in ("body", "orelse", "finalbody"):
                sub_body = getattr(stmt, child_attr, None)
                if isinstance(sub_body, list) and sub_body and isinstance(sub_body[0], ast.stmt):
                    _scan_scope(
                        sub_body,
                        module_name=module_name,
                        direct_aliases=direct_aliases,
                        module_models=module_models,
                        tainted_vars=tainted_vars,
                        allowlisted_delete_counts=allowlisted_delete_counts,
                        violations=violations,
                    )
            if isinstance(stmt, ast.Try):
                for handler in stmt.handlers:
                    _scan_scope(
                        handler.body,
                        module_name=module_name,
                        direct_aliases=direct_aliases,
                        module_models=module_models,
                        tainted_vars=tainted_vars,
                        allowlisted_delete_counts=allowlisted_delete_counts,
                        violations=violations,
                    )
            elif isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    _scan_scope(
                        case.body,
                        module_name=module_name,
                        direct_aliases=direct_aliases,
                        module_models=module_models,
                        tainted_vars=tainted_vars,
                        allowlisted_delete_counts=allowlisted_delete_counts,
                        violations=violations,
                    )


def fk_referenced_bare_for_update_violations(package_root: Path, package: str = "app") -> list[str]:
    """扫描 package_root 下全部 Python 源码，拦截对受外键引用父表模型的裸 FOR UPDATE 或未豁免 DELETE。"""
    violations: list[str] = []
    for file_path in sorted(package_root.rglob("*.py")):
        module_name = _module_name_for_file(package_root, package, file_path)
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        direct_aliases, module_models = _collect_protected_model_aliases(tree)
        doc_ids = _collect_docstring_node_ids(tree)
        allowlisted_delete_counts: dict[tuple[str, str], int] = {}

        _scan_scope(
            tree.body,
            module_name=module_name,
            direct_aliases=direct_aliases,
            module_models=module_models,
            tainted_vars={},
            allowlisted_delete_counts=allowlisted_delete_counts,
            violations=violations,
        )

        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
                sql_text = node.value
                lower_sql = sql_text.lower()
                if any(tbl in lower_sql for tbl in _PROTECTED_TABLES):
                    m_upd = _RAW_SQL_BARE_FOR_UPDATE_RE.search(sql_text)
                    if m_upd is not None:
                        violations.append(
                            f"[R-FKRowLock] {module_name}:{node.lineno} "
                            f"禁止在原生 SQL 中对 {m_upd.group(1)} 使用 FOR UPDATE"
                        )
                    m_del = _RAW_SQL_DELETE_RE.search(sql_text)
                    if m_del is not None:
                        violations.append(
                            f"[R-FKRowLock] {module_name}:{node.lineno} "
                            f"禁止在原生 SQL 中对 {m_del.group(1)} 执行 DELETE"
                        )
    return violations


def test_app_never_acquires_bare_for_update_on_platform_account_or_plan() -> None:
    assert fk_referenced_bare_for_update_violations(BACKEND_DIR / "app", "app") == []


def test_fk_row_lock_guard_allows_no_key_update_and_share_and_catches_bare_for_update(tmp_path: Path) -> None:
    app_root = tmp_path / "app"
    files = {
        "__init__.py": "",
        "ok_locks.py": (
            '"""文档说明不应误报：SELECT * FROM platform_accounts FOR UPDATE"""\n'
            "from sqlalchemy import select\n"
            "from app.db.platform.accounts import PlatformAccount\n"
            "from app.db.platform.auth_sessions import ServerSession\n"
            "from app.db.platform.plans import Plan\n"
            "async def ok_queries(session, aid, pid, sid):\n"
            "    s1 = select(PlatformAccount).where(PlatformAccount.id == aid).with_for_update(key_share=True)\n"
            "    s2 = select(PlatformAccount).where(PlatformAccount.id == aid).with_for_update(read=True)\n"
            "    s3 = select(Plan).where(Plan.id == pid).with_for_update(key_share=True)\n"
            "    s4 = select(Plan).where(Plan.id == pid).with_for_update(read=True)\n"
            "    s5 = select(ServerSession).where(ServerSession.id == sid).with_for_update()\n"
            "    a = await session.get(PlatformAccount, aid, with_for_update={'key_share': True})\n"
            "    sql = 'SELECT id FROM platform_accounts WHERE id = :id FOR NO KEY UPDATE'\n"
            "    return s1, s2, s3, s4, s5, a, sql\n"
        ),
        "bad_locks.py": (
            "from sqlalchemy import delete, select\n"
            "from app.db.platform.accounts import PlatformAccount as Acc\n"
            "from app.db.platform import plans\n"
            "async def bad_queries(session, aid, pid, cond):\n"
            "    q1 = select(Acc).where(Acc.id == aid).with_for_update()\n"
            "    if cond:\n"
            "        stmt = select(plans.Plan).where(plans.Plan.id == pid)\n"
            "    else:\n"
            "        stmt = select(Acc.id).where(Acc.id == aid)\n"
            "    q2 = stmt.with_for_update(nowait=True)\n"
            "    q3 = select(Acc).with_for_update(key_share=False)\n"
            "    q4 = await session.get(Acc, aid, with_for_update=True)\n"
            "    q5 = delete(plans.Plan).where(plans.Plan.id == pid)\n"
            "    q6 = 'SELECT id FROM platform_accounts WHERE id = :id FOR UPDATE'\n"
            "    return q1, q2, q3, q4, q5, q6\n"
        ),
    }
    for rel, content in files.items():
        target = app_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    violations = fk_referenced_bare_for_update_violations(app_root, "app")
    assert not any("app.ok_locks:" in v for v in violations), violations
    bad_hits = [v for v in violations if "app.bad_locks:" in v]
    assert len(bad_hits) == 6, bad_hits


def test_fk_row_lock_guard_protects_tenant_models_and_enforces_single_leaf_department_delete(
    tmp_path: Path,
) -> None:
    assert ("app.modules.org.service", "Department") in ORM_DELETE_ALLOWLIST
    assert len(ORM_DELETE_ALLOWLIST) == 1

    app_root = tmp_path / "app"
    files = {
        "__init__.py": "",
        "modules/__init__.py": "",
        "modules/org/__init__.py": "",
        "modules/org/service.py": (
            "from sqlalchemy import delete, select\n"
            "from app.db.tenant.departments import Department\n"
            "from app.db.tenant.employees import Employee\n"
            "from app.db.tenant.rbac import Role\n"
            "async def ok_org(session, did, eid, rid):\n"
            "    q1 = select(Department).where(Department.id == did).with_for_update(key_share=True)\n"
            "    q2 = select(Employee).where(Employee.id == eid).with_for_update(key_share=True)\n"
            "    q3 = select(Role).where(Role.id == rid).with_for_update(read=True)\n"
            "    await session.execute(delete(Department).where(Department.id == did))\n"
            "    return q1, q2, q3\n"
        ),
        "modules/users/__init__.py": "",
        "modules/users/service.py": (
            "from sqlalchemy import delete, select\n"
            "from app.db.tenant import departments, employees, rbac\n"
            "async def bad_tenant_locks(session, did, eid, rid):\n"
            "    a = select(departments.Department).where(departments.Department.id == did).with_for_update()\n"
            "    b = select(employees.Employee).where(employees.Employee.id == eid).with_for_update()\n"
            "    c = select(rbac.Role).where(rbac.Role.id == rid).with_for_update()\n"
            "    d = delete(departments.Department).where(departments.Department.id == did)\n"
            "    e = delete(employees.Employee).where(employees.Employee.id == eid)\n"
            "    f = delete(rbac.Role).where(rbac.Role.id == rid)\n"
            "    raw1 = 'SELECT id FROM employees WHERE id = :id FOR UPDATE'\n"
            "    raw2 = 'DELETE FROM departments WHERE id = :id'\n"
            "    return a, b, c, d, e, f, raw1, raw2\n"
        ),
    }
    for rel, content in files.items():
        target = app_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    violations = fk_referenced_bare_for_update_violations(app_root, "app")
    assert not any("app.modules.org.service:" in v for v in violations), violations
    user_hits = [v for v in violations if "app.modules.users.service:" in v]
    assert len(user_hits) == 8, user_hits

    # 若在 app.modules.org.service 中出现第二处 delete(Department) 或裸 FOR UPDATE，同样拦截
    org_service_file = app_root / "modules/org/service.py"
    org_service_file.write_text(
        org_service_file.read_text(encoding="utf-8")
        + "\nasync def extra_bad(session, did):\n"
        + "    q_bad = select(Department).where(Department.id == did).with_for_update()\n"
        + "    await session.execute(delete(Department).where(Department.id == did))\n"
        + "    return q_bad\n",
        encoding="utf-8",
    )
    violations_extra = fk_referenced_bare_for_update_violations(app_root, "app")
    org_hits = [v for v in violations_extra if "app.modules.org.service:" in v]
    assert len(org_hits) == 2, org_hits
