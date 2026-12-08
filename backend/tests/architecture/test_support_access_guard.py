"""架构守卫：排障授权存活判定只在 app.auth.workspace_access 实现一次。

业务模块与其他认证模块不得自行把 SupportAccessGrant 与其他表联查（join / outerjoin，或在同一个 select 中
与其他实体、列混选）来重写“授权 + 授权人 + 被授权平台管理员 + 租户”的存活条件；
单表读写（授权 CRUD、按 ID 加锁、按租户删除）不受限制。
"""

import ast
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
_ALLOWED_MODULES = frozenset({"app.auth.workspace_access"})
_GRANT_MODEL = "SupportAccessGrant"
_JOIN_METHODS = frozenset({"join", "outerjoin", "join_from", "outerjoin_from"})


def _module_name(package_root: Path, file_path: Path) -> str:
    rel = file_path.relative_to(package_root.parent).with_suffix("")
    parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
    return ".".join(parts)


def _mentions_grant(node: ast.AST) -> bool:
    return any(isinstance(sub, ast.Name) and sub.id == _GRANT_MODEL for sub in ast.walk(node))


def _is_select_call(node: ast.Call) -> bool:
    func = node.func
    return (isinstance(func, ast.Name) and func.id == "select") or (
        isinstance(func, ast.Attribute) and func.attr == "select"
    )


def support_grant_join_violations(source: str, module_name: str) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr in _JOIN_METHODS:
            if any(_mentions_grant(arg) for arg in (*node.args, *(kw.value for kw in node.keywords))):
                violations.append(f"{module_name}:{node.lineno} 联表 {_GRANT_MODEL}")
        elif _is_select_call(node) and len(node.args) > 1:
            mentions = [_mentions_grant(arg) for arg in node.args]
            if any(mentions) and not all(mentions):
                violations.append(f"{module_name}:{node.lineno} 在同一 select 中混选 {_GRANT_MODEL} 与其他表")
    return violations


def test_only_workspace_access_joins_support_access_grant() -> None:
    package_root = BACKEND_DIR / "app"
    violations: list[str] = []
    for file_path in sorted(package_root.rglob("*.py")):
        module_name = _module_name(package_root, file_path)
        if module_name in _ALLOWED_MODULES or module_name.startswith("app.db."):
            continue
        violations.extend(support_grant_join_violations(file_path.read_text(encoding="utf-8"), module_name))
    assert violations == [], (
        "排障授权存活判定必须调用 app.auth.workspace_access（verify_support_grant_live / "
        "verify_personal_workspace_access 等），不得自行联表：\n" + "\n".join(violations)
    )


def test_guard_detects_hand_written_support_grant_liveness_queries() -> None:
    hand_written = """
rows = select(SupportAccessGrant, Tenant).outerjoin(Tenant, Tenant.id == SupportAccessGrant.tenant_id)
cols = select(ServerSession.id, SupportAccessGrant.revoked_at)
q = select(ServerSession).outerjoin(SupportAccessGrant, SupportAccessGrant.id == ServerSession.support_grant_id)
"""
    assert len(support_grant_join_violations(hand_written, "app.modules.demo")) == 4

    single_table = """
grant = select(SupportAccessGrant).where(SupportAccessGrant.id == grant_id).with_for_update()
ids = select(SupportAccessGrant.id).where(SupportAccessGrant.tenant_id == tenant_id)
"""
    assert support_grant_join_violations(single_table, "app.modules.demo") == []
