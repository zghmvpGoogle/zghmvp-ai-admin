"""审计中文名目录完整性、路由方法安全边界与周期任务登记架构测试（#103 D6）。"""

from fastapi.routing import APIRoute, iter_route_contexts

from app.auth.tenant_audit import TENANT_AUDIT_DETAIL_WHITELIST, TenantAuditAction
from app.db.platform.audit import AUDIT_DETAIL_WHITELIST, AuditAction
from app.main import app as fastapi_app
from app.modules.audit.catalog import (
    AUDIT_DETAIL_FIELD_LABELS,
    PLATFORM_ACTION_LABELS,
    TENANT_ACTION_LABELS,
)
from app.modules.audit.schemas import (
    AUDIT_PLATFORM_RETENTION_TASK_NAME,
    RETENTION_TENANT_FANOUT_TASK_NAME,
    RETENTION_TENANT_SWEEP_TASK_NAME,
)
from app.tasks.app import import_task_modules
from app.tasks.registry import DEFAULT_TASK_REGISTRY


def test_d6_all_platform_and_tenant_audit_actions_have_chinese_labels() -> None:
    """D6：所有已登记平台 AuditAction 与租户 TenantAuditAction 均必须在中文名登记表中有非空标签。"""
    missing_platform = sorted(
        action.value
        for action in AuditAction
        if action not in PLATFORM_ACTION_LABELS or not PLATFORM_ACTION_LABELS[action].strip()
    )
    assert not missing_platform, f"平台审计动作缺少中文名登记：{missing_platform}"

    missing_tenant = sorted(
        action.value
        for action in TenantAuditAction
        if action not in TENANT_ACTION_LABELS or not TENANT_ACTION_LABELS[action].strip()
    )
    assert not missing_tenant, f"租户审计动作缺少中文名登记：{missing_tenant}"


def test_d6_all_audit_detail_whitelist_keys_have_chinese_field_labels() -> None:
    """D6：平台与租户明细白名单中的每个字段键均必须在 AUDIT_DETAIL_FIELD_LABELS 中有非空中文名。"""
    all_keys: set[str] = set()
    for keys in AUDIT_DETAIL_WHITELIST.values():
        all_keys.update(keys)
    for keys in TENANT_AUDIT_DETAIL_WHITELIST.values():
        all_keys.update(keys)

    missing_keys = sorted(
        key for key in all_keys if key not in AUDIT_DETAIL_FIELD_LABELS or not AUDIT_DETAIL_FIELD_LABELS[key].strip()
    )
    assert not missing_keys, f"审计明细白名单字段缺少中文名登记：{missing_keys}"


def test_d6_audit_routes_only_allow_get_and_export_post() -> None:
    """D6：审计模块路由下严禁出现 PUT/PATCH/DELETE 或非导出 POST，仅允许 GET 与导出 POST。"""
    audit_routes = [
        ctx.route
        for ctx in iter_route_contexts(fastapi_app.routes)
        if isinstance(ctx.route, APIRoute)
        and isinstance(ctx.path, str)
        and (ctx.path.startswith("/api/v1/platform/audit-") or ctx.path.startswith("/api/v1/tenant/audit-"))
    ]
    assert len(audit_routes) == 6, f"预期 6 个审计路由，实际 {len(audit_routes)} 个"

    for route in audit_routes:
        methods = {m for m in (route.methods or set()) if m not in {"HEAD", "OPTIONS"}}
        assert route.tags == ["audit"], f"路由 {route.path} 必须声明 tags=['audit']"
        if route.path.endswith("/exports"):
            assert methods == {"POST"}, f"审计导出路由 {route.path} 仅允许 POST，实际 {methods}"
        else:
            assert methods == {"GET"}, f"审计查询路由 {route.path} 仅允许 GET，实际 {methods}"


def test_retention_tasks_and_cron_schedules_are_registered() -> None:
    """确认 3 个留存清理任务均已登记且周期任务使用 Asia/Shanghai 定时策略。"""
    import_task_modules()

    plat_task = DEFAULT_TASK_REGISTRY.get(AUDIT_PLATFORM_RETENTION_TASK_NAME)
    assert plat_task.periodic_cron == "10 3 * * *"
    assert plat_task.periodic_tz == "Asia/Shanghai"

    fanout_task = DEFAULT_TASK_REGISTRY.get(RETENTION_TENANT_FANOUT_TASK_NAME)
    assert fanout_task.periodic_cron == "20 3 * * *"
    assert fanout_task.periodic_tz == "Asia/Shanghai"

    sweep_task = DEFAULT_TASK_REGISTRY.get(RETENTION_TENANT_SWEEP_TASK_NAME)
    assert sweep_task.periodic_cron is None
