"""平台权限码目录、平台菜单声明与统一平台权限判定入口单元测试。"""

from types import MappingProxyType
from uuid import uuid4

import pytest

from app.auth.permissions import (
    AI_ASSISTANT_USE,
    AI_SETTING_EDIT,
    AI_SETTING_READ,
    AI_USAGE_READ,
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
    ANNOUNCEMENT_DRAFT_EDIT,
    ANNOUNCEMENT_ITEM_EXPORT,
    ANNOUNCEMENT_ITEM_MANAGE,
    ANNOUNCEMENT_ITEM_PUBLISH,
    ANNOUNCEMENT_ITEM_PUBLISH_FORCED,
    ANNOUNCEMENT_ITEM_PUBLISH_URGENT,
    ANNOUNCEMENT_ITEM_READ,
    ANNOUNCEMENT_ITEM_REVOKE,
    APPROVAL_REQUEST_READ,
    ASSESSMENT_DASHBOARD_READ,
    ASSESSMENT_DATA_SOURCE_MANAGE,
    ASSESSMENT_DATA_SOURCE_READ,
    ASSESSMENT_FORMULA_EDIT,
    ASSESSMENT_FORMULA_PUBLISH_REQUEST,
    ASSESSMENT_RESULT_EXPORT,
    ASSESSMENT_RESULT_READ,
    ASSESSMENT_RUN_EXECUTE,
    ASSESSMENT_SCHEME_MANAGE,
    ASSESSMENT_SCHEME_READ,
    AUDIT_LOG_EXPORT,
    AUDIT_LOG_READ,
    AUTH_ACCESS_REVIEW_DECIDE,
    AUTH_ACCESS_REVIEW_MANAGE,
    AUTH_ACCESS_REVIEW_READ,
    DICTIONARY_ITEM_UPDATE,
    DICTIONARY_TYPE_CREATE,
    DICTIONARY_TYPE_DELETE,
    DICTIONARY_TYPE_READ,
    DICTIONARY_TYPE_UPDATE,
    FILE_ITEM_READ,
    FILE_ITEM_UPLOAD,
    GRANT_DELEGATION_READ,
    GRANT_DELEGATION_REVOKE,
    GRANT_EFFECTIVE_READ,
    GRANT_RULE_READ,
    GRANT_RULE_UPDATE,
    GRANT_SOD_READ,
    GRANT_SOD_UPDATE,
    GRANT_TEMPLATE_APPLY,
    GRANT_TEMPLATE_READ,
    GRANT_TEMPLATE_UPDATE,
    GROUP_GROUP_CREATE,
    GROUP_GROUP_DELETE,
    GROUP_GROUP_READ,
    GROUP_GROUP_UPDATE,
    MENU_CATALOG,
    ORG_DEPARTMENT_CREATE,
    ORG_DEPARTMENT_DELETE,
    ORG_DEPARTMENT_READ,
    ORG_DEPARTMENT_UPDATE,
    PERMISSION_CATALOG,
    PLATFORM_ACCOUNT_BAN,
    PLATFORM_ACCOUNT_READ,
    PLATFORM_ADMIN_FORCE_LOGOUT,
    PLATFORM_ADMIN_READ,
    PLATFORM_ADMIN_RESET_PASSWORD,
    PLATFORM_ADMIN_UPDATE_STATUS,
    PLATFORM_AI_EDIT,
    PLATFORM_AI_READ,
    PLATFORM_ANNOUNCEMENT_EDIT,
    PLATFORM_ANNOUNCEMENT_EXPORT,
    PLATFORM_ANNOUNCEMENT_PUBLISH,
    PLATFORM_ANNOUNCEMENT_PUBLISH_FORCED,
    PLATFORM_ANNOUNCEMENT_PUBLISH_URGENT,
    PLATFORM_ANNOUNCEMENT_READ,
    PLATFORM_ANNOUNCEMENT_REVOKE,
    PLATFORM_APPROVAL_READ,
    PLATFORM_AUDIT_EXPORT,
    PLATFORM_AUDIT_READ,
    PLATFORM_OPS_READ,
    PLATFORM_PERMISSION_CODES,
    PLATFORM_PLAN_CREATE,
    PLATFORM_PLAN_READ,
    PLATFORM_PLAN_UPDATE,
    PLATFORM_PLAN_UPDATE_STATUS,
    PLATFORM_SETTING_READ,
    PLATFORM_SETTING_UPDATE,
    PLATFORM_TASK_READ,
    PLATFORM_TENANT_ABANDON,
    PLATFORM_TENANT_CREATE,
    PLATFORM_TENANT_DELETE,
    PLATFORM_TENANT_READ,
    PLATFORM_TENANT_RETRY_PROVISIONING,
    PLATFORM_TENANT_UPDATE_EXPIRY,
    PLATFORM_TENANT_UPDATE_PLAN,
    PLATFORM_TENANT_UPDATE_STATUS,
    ROLE_ASSIGNMENT_UPDATE,
    ROLE_ROLE_CREATE,
    ROLE_ROLE_DELETE,
    ROLE_ROLE_READ,
    ROLE_ROLE_UPDATE,
    SETTING_CONFIG_READ,
    SETTING_CONFIG_UPDATE,
    SUPPORT_ACCESS_MANAGE,
    SUPPORT_ACCESS_READ,
    SYSTEM_SERVICE_ACCOUNT_CREATE,
    SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE,
    SYSTEM_SERVICE_ACCOUNT_READ,
    SYSTEM_SERVICE_ACCOUNT_UPDATE,
    TASK_ITEM_READ,
    USER_EMPLOYEE_CREATE,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
    USER_EMPLOYEE_UPDATE_STATUS,
    MenuDescriptor,
    PermissionDescriptor,
    PermissionOptionGroup,
    PermissionOptionItem,
    PermissionScope,
    PlatformSubject,
    _build_menu_catalog,
    authorize_platform_permission,
    filter_menus_for_session,
    get_permission_descriptor,
    has_platform_permission,
    is_available_platform_admin,
    list_grouped_permission_options,
    list_permission_codes,
    resolve_platform_subject,
)
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.auth_sessions import SessionType


def test_platform_permission_catalog_declares_admin_and_plan_codes_with_metadata() -> None:
    admin_codes = {
        PLATFORM_ADMIN_READ,
        PLATFORM_ADMIN_RESET_PASSWORD,
        PLATFORM_ADMIN_FORCE_LOGOUT,
        PLATFORM_ADMIN_UPDATE_STATUS,
        PLATFORM_ACCOUNT_READ,
        PLATFORM_ACCOUNT_BAN,
    }
    plan_codes = {
        PLATFORM_PLAN_READ,
        PLATFORM_PLAN_CREATE,
        PLATFORM_PLAN_UPDATE,
        PLATFORM_PLAN_UPDATE_STATUS,
    }
    tenant_codes = {
        PLATFORM_TENANT_READ,
        PLATFORM_TENANT_CREATE,
        PLATFORM_TENANT_RETRY_PROVISIONING,
        PLATFORM_TENANT_ABANDON,
        PLATFORM_TENANT_UPDATE_STATUS,
        PLATFORM_TENANT_UPDATE_PLAN,
        PLATFORM_TENANT_UPDATE_EXPIRY,
        PLATFORM_TENANT_DELETE,
    }
    assert admin_codes == {
        "platform:admin:read",
        "platform:admin:reset_password",
        "platform:admin:force_logout",
        "platform:admin:update_status",
        "platform:account:read",
        "platform:account:ban",
    }
    assert plan_codes == {
        "platform:plan:read",
        "platform:plan:create",
        "platform:plan:update",
        "platform:plan:update_status",
    }
    assert tenant_codes == {
        "platform:tenant:read",
        "platform:tenant:create",
        "platform:tenant:retry_provisioning",
        "platform:tenant:abandon",
        "platform:tenant:update_status",
        "platform:tenant:update_plan",
        "platform:tenant:update_expiry",
        "platform:tenant:delete",
    }
    setting_codes = {
        PLATFORM_SETTING_READ,
        PLATFORM_SETTING_UPDATE,
    }
    assert setting_codes == {
        "platform:setting:read",
        "platform:setting:update",
    }
    task_codes = {PLATFORM_TASK_READ}
    assert task_codes == {"platform:task:read"}
    audit_codes = {PLATFORM_AUDIT_READ, PLATFORM_AUDIT_EXPORT}
    assert audit_codes == {"platform:audit:read", "platform:audit:export"}
    approval_codes = {PLATFORM_APPROVAL_READ}
    assert approval_codes == {"platform:approval:read"}
    announcement_codes = {
        PLATFORM_ANNOUNCEMENT_READ,
        PLATFORM_ANNOUNCEMENT_EDIT,
        PLATFORM_ANNOUNCEMENT_PUBLISH,
        PLATFORM_ANNOUNCEMENT_PUBLISH_URGENT,
        PLATFORM_ANNOUNCEMENT_PUBLISH_FORCED,
        PLATFORM_ANNOUNCEMENT_REVOKE,
        PLATFORM_ANNOUNCEMENT_EXPORT,
    }
    assert announcement_codes == {
        "platform:announcement:read",
        "platform:announcement:edit",
        "platform:announcement:publish",
        "platform:announcement:publish_urgent",
        "platform:announcement:publish_forced",
        "platform:announcement:revoke",
        "platform:announcement:export",
    }
    ai_platform_codes = {
        PLATFORM_AI_READ,
        PLATFORM_AI_EDIT,
    }
    assert ai_platform_codes == {
        "platform:ai:read",
        "platform:ai:edit",
    }
    ops_platform_codes = {PLATFORM_OPS_READ}
    assert ops_platform_codes == {"platform:ops:read"}
    expected_codes = (
        admin_codes
        | plan_codes
        | tenant_codes
        | setting_codes
        | task_codes
        | audit_codes
        | approval_codes
        | announcement_codes
        | ai_platform_codes
        | ops_platform_codes
    )
    assert expected_codes == PLATFORM_PERMISSION_CODES
    assert list_permission_codes(scope=PermissionScope.PLATFORM) == tuple(sorted(PLATFORM_PERMISSION_CODES))

    expected_tenant_scope_codes = {
        AI_ASSISTANT_USE,
        AI_SETTING_EDIT,
        AI_SETTING_READ,
        AI_USAGE_READ,
        ANALYSIS_CANVAS_READ,
        ANALYSIS_CANVAS_EXECUTE,
        ANALYSIS_CANVAS_MANAGE,
        ANALYSIS_PYTHON_AUTHOR,
        ANALYSIS_DATASET_MANAGE,
        ANALYSIS_DATASET_READ,
        ANNOUNCEMENT_DRAFT_EDIT,
        ANNOUNCEMENT_ITEM_EXPORT,
        ANNOUNCEMENT_ITEM_MANAGE,
        ANNOUNCEMENT_ITEM_PUBLISH,
        ANNOUNCEMENT_ITEM_PUBLISH_FORCED,
        ANNOUNCEMENT_ITEM_PUBLISH_URGENT,
        ANNOUNCEMENT_ITEM_READ,
        ANNOUNCEMENT_ITEM_REVOKE,
        APPROVAL_REQUEST_READ,
        ASSESSMENT_DASHBOARD_READ,
        ASSESSMENT_DATA_SOURCE_READ,
        ASSESSMENT_DATA_SOURCE_MANAGE,
        ASSESSMENT_SCHEME_READ,
        ASSESSMENT_SCHEME_MANAGE,
        ASSESSMENT_FORMULA_EDIT,
        ASSESSMENT_FORMULA_PUBLISH_REQUEST,
        ASSESSMENT_RESULT_EXPORT,
        ASSESSMENT_RESULT_READ,
        ASSESSMENT_RUN_EXECUTE,
        AUDIT_LOG_READ,
        AUDIT_LOG_EXPORT,
        ORG_DEPARTMENT_READ,
        ORG_DEPARTMENT_CREATE,
        ORG_DEPARTMENT_UPDATE,
        ORG_DEPARTMENT_DELETE,
        USER_EMPLOYEE_READ,
        USER_EMPLOYEE_CREATE,
        USER_EMPLOYEE_EDIT,
        USER_EMPLOYEE_UPDATE_STATUS,
        USER_EMPLOYEE_EXPORT,
        ROLE_ROLE_READ,
        ROLE_ROLE_CREATE,
        ROLE_ROLE_UPDATE,
        ROLE_ROLE_DELETE,
        ROLE_ASSIGNMENT_UPDATE,
        GROUP_GROUP_READ,
        GROUP_GROUP_CREATE,
        GROUP_GROUP_UPDATE,
        GROUP_GROUP_DELETE,
        GRANT_RULE_READ,
        GRANT_RULE_UPDATE,
        GRANT_DELEGATION_READ,
        GRANT_DELEGATION_REVOKE,
        GRANT_SOD_READ,
        GRANT_SOD_UPDATE,
        GRANT_TEMPLATE_READ,
        GRANT_TEMPLATE_UPDATE,
        GRANT_TEMPLATE_APPLY,
        GRANT_EFFECTIVE_READ,
        SUPPORT_ACCESS_READ,
        SUPPORT_ACCESS_MANAGE,
        SYSTEM_SERVICE_ACCOUNT_READ,
        SYSTEM_SERVICE_ACCOUNT_CREATE,
        SYSTEM_SERVICE_ACCOUNT_UPDATE,
        SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE,
        AUTH_ACCESS_REVIEW_READ,
        AUTH_ACCESS_REVIEW_MANAGE,
        AUTH_ACCESS_REVIEW_DECIDE,
        DICTIONARY_TYPE_READ,
        DICTIONARY_TYPE_CREATE,
        DICTIONARY_TYPE_UPDATE,
        DICTIONARY_TYPE_DELETE,
        DICTIONARY_ITEM_UPDATE,
        FILE_ITEM_READ,
        FILE_ITEM_UPLOAD,
        SETTING_CONFIG_READ,
        SETTING_CONFIG_UPDATE,
        TASK_ITEM_READ,
    }
    assert expected_tenant_scope_codes == {
        "ai:assistant:use",
        "ai:setting:edit",
        "ai:setting:read",
        "ai:usage:read",
        "analysis:canvas:execute",
        "analysis:canvas:manage",
        "analysis:canvas:read",
        "analysis:dataset:manage",
        "analysis:dataset:read",
        "analysis:python:author",
        "announcement:draft:edit",
        "announcement:item:export",
        "announcement:item:manage",
        "announcement:item:publish",
        "announcement:item:publish_forced",
        "announcement:item:publish_urgent",
        "announcement:item:read",
        "announcement:item:revoke",
        "approval:request:read",
        "assessment:dashboard:read",
        "assessment:data_source:read",
        "assessment:data_source:manage",
        "assessment:scheme:read",
        "assessment:scheme:manage",
        "assessment:formula:edit",
        "assessment:formula:publish_request",
        "assessment:result:export",
        "assessment:result:read",
        "assessment:run:execute",
        "audit:log:read",
        "audit:log:export",
        "org:department:read",
        "org:department:create",
        "org:department:update",
        "org:department:delete",
        "user:employee:read",
        "user:employee:create",
        "user:employee:edit",
        "user:employee:update_status",
        "user:employee:export",
        "role:role:read",
        "role:role:create",
        "role:role:update",
        "role:role:delete",
        "role:assignment:update",
        "group:group:read",
        "group:group:create",
        "group:group:update",
        "group:group:delete",
        "grant:rule:read",
        "grant:rule:update",
        "grant:delegation:read",
        "grant:delegation:revoke",
        "grant:sod:read",
        "grant:sod:update",
        "grant:template:read",
        "grant:template:update",
        "grant:template:apply",
        "grant:effective:read",
        "support:access:read",
        "support:access:manage",
        "system:service_account:read",
        "system:service_account:create",
        "system:service_account:update",
        "system:service_account:key_manage",
        "auth:access_review:read",
        "auth:access_review:manage",
        "auth:access_review:decide",
        "dictionary:type:read",
        "dictionary:type:create",
        "dictionary:type:update",
        "dictionary:type:delete",
        "dictionary:item:update",
        "file:item:read",
        "file:item:upload",
        "setting:config:read",
        "setting:config:update",
        "task:item:read",
    }
    assert list_permission_codes(scope=PermissionScope.TENANT) == tuple(sorted(expected_tenant_scope_codes))

    for code in admin_codes:
        descriptor = get_permission_descriptor(code)
        assert descriptor is PERMISSION_CATALOG[code]
        assert descriptor.scope is PermissionScope.PLATFORM
        assert descriptor.module == "platform"
        assert descriptor.module_title == "平台管理"
        assert descriptor.name.strip()
        assert descriptor.description.strip()

    for code in plan_codes:
        descriptor = get_permission_descriptor(code)
        assert descriptor is PERMISSION_CATALOG[code]
        assert descriptor.scope is PermissionScope.PLATFORM
        assert descriptor.module == "plans"
        assert descriptor.module_title == "功能套餐"
        assert descriptor.name.strip()
        assert descriptor.description.strip()

    for code in tenant_codes:
        descriptor = get_permission_descriptor(code)
        assert descriptor is PERMISSION_CATALOG[code]
        assert descriptor.scope is PermissionScope.PLATFORM
        assert descriptor.module == "tenants"
        assert descriptor.module_title == "租户管理"
        assert descriptor.name.strip()
        assert descriptor.description.strip()

    with pytest.raises(KeyError, match="未登记的权限码"):
        get_permission_descriptor("platform:admin:nonexistent")


def test_platform_menu_catalog_and_filtering_by_session_type_and_permissions() -> None:
    assert any(
        item.key == "platform.admins"
        and item.title == "平台管理员"
        and item.path == "/platform/admins"
        and item.session_type is SessionType.PLATFORM
        and item.permission == PLATFORM_ADMIN_READ
        for item in MENU_CATALOG
    )
    assert any(
        item.key == "platform.plans"
        and item.title == "功能套餐"
        and item.path == "/platform/plans"
        and item.session_type is SessionType.PLATFORM
        and item.permission == PLATFORM_PLAN_READ
        for item in MENU_CATALOG
    )
    assert any(
        item.key == "platform.tenants"
        and item.title == "租户管理"
        and item.path == "/platform/tenants"
        and item.session_type is SessionType.PLATFORM
        and item.permission == PLATFORM_TENANT_READ
        for item in MENU_CATALOG
    )

    # 平台会话 + 持有全部平台权限码 -> 返回全部 11 项平台菜单
    visible = filter_menus_for_session(SessionType.PLATFORM, PLATFORM_PERMISSION_CODES)
    assert [(m.key, m.title, m.path) for m in visible] == [
        ("platform.admins", "平台管理员", "/platform/admins"),
        ("platform.accounts", "平台账号", "/platform/accounts"),
        ("platform.plans", "功能套餐", "/platform/plans"),
        ("platform.tenants", "租户管理", "/platform/tenants"),
        ("platform.approvals", "高危审批", "/platform/approvals"),
        ("platform.support", "我的排障授权", "/platform/support-access"),
        ("platform.settings", "系统参数", "/platform/settings"),
        ("platform.ai_providers", "AI 供应商", "/platform/ai-providers"),
        ("platform.announcements", "平台公告", "/platform/announcements"),
        ("platform.audit", "审计日志", "/platform/audit"),
        ("platform.ops", "运维监控", "/platform/ops"),
    ]

    # 平台会话仅持有 platform:plan:read -> 仅返回“功能套餐”
    plan_only = filter_menus_for_session(SessionType.PLATFORM, {PLATFORM_PLAN_READ})
    assert [(m.key, m.title, m.path) for m in plan_only] == [
        ("platform.plans", "功能套餐", "/platform/plans"),
    ]

    # 平台会话仅持有 platform:tenant:read -> 仅返回“租户管理”
    tenant_only = filter_menus_for_session(SessionType.PLATFORM, {PLATFORM_TENANT_READ})
    assert [(m.key, m.title, m.path) for m in tenant_only] == [
        ("platform.tenants", "租户管理", "/platform/tenants"),
    ]

    # 平台会话但缺少任何菜单读权限 -> 过滤后为空
    assert filter_menus_for_session(SessionType.PLATFORM, {PLATFORM_ADMIN_RESET_PASSWORD}) == []
    assert filter_menus_for_session(SessionType.PLATFORM, set()) == []

    # 待选租户会话即便传入全部平台权限码也固定返回空菜单
    assert filter_menus_for_session(SessionType.PENDING_TENANT, PLATFORM_PERMISSION_CODES) == []

    # 租户会话按持有的租户权限码过滤出全部 15 项租户菜单（按 order 排列）
    tenant_visible = filter_menus_for_session(
        SessionType.TENANT,
        list_permission_codes(scope=PermissionScope.TENANT),
    )
    assert [(m.key, m.title, m.path) for m in tenant_visible] == [
        ("tenant.org.departments", "部门管理", "/system/departments"),
        ("tenant.users.employees", "用户管理", "/system/users"),
        ("tenant.roles", "角色权限", "/system/roles"),
        ("tenant.groups", "用户组", "/system/groups"),
        ("tenant.grants.temporary", "临时授权与委托", "/system/temporary-grants"),
        ("tenant.grants.sod", "职责分离", "/system/sod-rules"),
        ("tenant.grants.templates", "权限模板", "/system/permission-templates"),
        ("tenant.grants.holders", "权限反查", "/system/permission-holders"),
        ("tenant.access_reviews", "季度权限复核", "/system/access-reviews"),
        ("tenant.approvals", "高危审批", "/system/approvals"),
        ("tenant.support", "排障授权", "/system/support-access"),
        ("tenant.dictionaries", "数据字典", "/system/dictionaries"),
        ("tenant.announcements", "公告管理", "/system/announcements"),
        ("tenant.service_accounts", "服务账号", "/system/service-accounts"),
        ("tenant.settings", "系统参数", "/system/settings"),
        ("tenant.ai_settings", "AI 管理", "/system/ai-settings"),
        ("tenant.files", "文件管理", "/system/files"),
        ("tenant.audit", "审计日志", "/system/audit"),
        ("tenant.assessment.data_sources", "数据源管理", "/assessment/data-sources"),
        ("tenant.assessment.schemes", "考核方案", "/assessment/schemes"),
        ("tenant.assessment.runs", "计算批次", "/assessment/runs"),
        ("tenant.assessment.results", "考核结果", "/assessment/results"),
        ("tenant.assessment.dashboard", "考核看板", "/assessment/dashboard"),
        ("tenant.analysis.datasets", "数据集", "/analysis/datasets"),
        ("tenant.analysis.canvas", "分析画布", "/analysis/canvas"),
    ]
    assert [(m.key, m.title, m.path) for m in filter_menus_for_session(SessionType.TENANT, {USER_EMPLOYEE_READ})] == [
        ("tenant.users.employees", "用户管理", "/system/users"),
    ]

    # 租户菜单绑定平台权限码时 Fail-Fast 抛错
    with pytest.raises(ValueError, match=r"租户菜单 .* 必须关联租户权限码"):
        _build_menu_catalog(
            (
                MenuDescriptor(
                    key="tenant.bad",
                    title="错误菜单",
                    path="/system/bad",
                    session_type=SessionType.TENANT,
                    permission=PLATFORM_ADMIN_READ,
                    order=99,
                ),
            ),
            PERMISSION_CATALOG,
        )


def test_list_grouped_permission_options_filters_tenant_scope_and_sorts_deterministically() -> None:
    # 登记全部租户类权限码，按模块稳定分组与权限码升序返回
    assert list_grouped_permission_options(scope=PermissionScope.TENANT) == (
        PermissionOptionGroup(
            module="access_reviews",
            module_title="权限复核",
            permissions=(
                PermissionOptionItem(code="auth:access_review:decide", title="确认保留或收回权限复核条目"),
                PermissionOptionItem(code="auth:access_review:manage", title="发起或取消权限复核批次"),
                PermissionOptionItem(code="auth:access_review:read", title="查看权限复核批次与明细"),
            ),
        ),
        PermissionOptionGroup(
            module="ai",
            module_title="AI 助手",
            permissions=(
                PermissionOptionItem(code="ai:assistant:use", title="使用 AI 助手与页面 AI"),
                PermissionOptionItem(code="ai:setting:edit", title="管理租户 AI 密钥与路由"),
                PermissionOptionItem(code="ai:setting:read", title="查看租户 AI 配置"),
                PermissionOptionItem(code="ai:usage:read", title="查看租户 AI 用量与额度"),
            ),
        ),
        PermissionOptionGroup(
            module="analysis",
            module_title="数据分析",
            permissions=(
                PermissionOptionItem(code="analysis:canvas:execute", title="运行分析画布"),
                PermissionOptionItem(code="analysis:canvas:manage", title="管理分析画布"),
                PermissionOptionItem(code="analysis:canvas:read", title="查看分析画布"),
                PermissionOptionItem(code="analysis:dataset:manage", title="管理数据集"),
                PermissionOptionItem(code="analysis:dataset:read", title="查看数据集"),
                PermissionOptionItem(code="analysis:python:author", title="分析开发"),
            ),
        ),
        PermissionOptionGroup(
            module="announcements",
            module_title="公告管理",
            permissions=(
                PermissionOptionItem(code="announcement:draft:edit", title="编辑公告草稿"),
                PermissionOptionItem(code="announcement:item:export", title="导出公告阅读名单"),
                PermissionOptionItem(code="announcement:item:manage", title="全量管理公告"),
                PermissionOptionItem(code="announcement:item:publish", title="发布公告"),
                PermissionOptionItem(code="announcement:item:publish_forced", title="发布强制公告"),
                PermissionOptionItem(code="announcement:item:publish_urgent", title="发布紧急公告"),
                PermissionOptionItem(code="announcement:item:read", title="查看公告与统计"),
                PermissionOptionItem(code="announcement:item:revoke", title="撤回公告"),
            ),
        ),
        PermissionOptionGroup(
            module="approvals",
            module_title="高危审批",
            permissions=(PermissionOptionItem(code="approval:request:read", title="查看与处理高危审批"),),
        ),
        PermissionOptionGroup(
            module="assessments",
            module_title="考核方案与公式",
            permissions=(
                PermissionOptionItem(code="assessment:dashboard:read", title="查看考核看板"),
                PermissionOptionItem(code="assessment:formula:edit", title="编辑与确认考核公式及试算"),
                PermissionOptionItem(code="assessment:formula:publish_request", title="发起考核公式发布高危审批申请"),
                PermissionOptionItem(code="assessment:result:export", title="导出考核结果"),
                PermissionOptionItem(code="assessment:result:read", title="查看考核结果与下钻明细"),
                PermissionOptionItem(code="assessment:run:execute", title="发起月度考核计算与查看批次"),
                PermissionOptionItem(code="assessment:scheme:manage", title="管理考核方案与对象级协作者授权"),
                PermissionOptionItem(code="assessment:scheme:read", title="查看考核方案与公式版本"),
            ),
        ),
        PermissionOptionGroup(
            module="audit",
            module_title="审计日志",
            permissions=(
                PermissionOptionItem(code="audit:log:export", title="导出租户审计日志"),
                PermissionOptionItem(code="audit:log:read", title="查看租户审计日志"),
            ),
        ),
        PermissionOptionGroup(
            module="data_sources",
            module_title="数据源管理",
            permissions=(
                PermissionOptionItem(code="assessment:data_source:manage", title="管理业务数据源与测试连接"),
                PermissionOptionItem(code="assessment:data_source:read", title="查看业务数据源与白名单表结构"),
            ),
        ),
        PermissionOptionGroup(
            module="dictionaries",
            module_title="数据字典",
            permissions=(
                PermissionOptionItem(code="dictionary:item:update", title="维护字典项"),
                PermissionOptionItem(code="dictionary:type:create", title="新建字典类型"),
                PermissionOptionItem(code="dictionary:type:delete", title="删除字典类型"),
                PermissionOptionItem(code="dictionary:type:read", title="查看数据字典"),
                PermissionOptionItem(code="dictionary:type:update", title="编辑 / 停用启用字典类型"),
            ),
        ),
        PermissionOptionGroup(
            module="files",
            module_title="文件管理",
            permissions=(
                PermissionOptionItem(code="file:item:read", title="查看文件与存储用量"),
                PermissionOptionItem(code="file:item:upload", title="分片上传文件"),
            ),
        ),
        PermissionOptionGroup(
            module="grants",
            module_title="授权治理",
            permissions=(
                PermissionOptionItem(code="grant:delegation:read", title="查看全部委托"),
                PermissionOptionItem(code="grant:delegation:revoke", title="撤销他人委托"),
                PermissionOptionItem(code="grant:effective:read", title="查看有效权限与权限反查"),
                PermissionOptionItem(code="grant:rule:read", title="查看直接授权、拒绝与临时授权"),
                PermissionOptionItem(code="grant:rule:update", title="管理直接授权、拒绝与临时授权"),
                PermissionOptionItem(code="grant:sod:read", title="查看职责分离规则"),
                PermissionOptionItem(code="grant:sod:update", title="管理职责分离规则"),
                PermissionOptionItem(code="grant:template:apply", title="套用模板与复制权限"),
                PermissionOptionItem(code="grant:template:read", title="查看权限模板"),
                PermissionOptionItem(code="grant:template:update", title="管理权限模板"),
            ),
        ),
        PermissionOptionGroup(
            module="groups",
            module_title="用户组",
            permissions=(
                PermissionOptionItem(code="group:group:create", title="新增用户组"),
                PermissionOptionItem(code="group:group:delete", title="删除用户组"),
                PermissionOptionItem(code="group:group:read", title="查看用户组"),
                PermissionOptionItem(code="group:group:update", title="编辑用户组与成员"),
            ),
        ),
        PermissionOptionGroup(
            module="org",
            module_title="部门管理",
            permissions=(
                PermissionOptionItem(code="org:department:create", title="新增部门"),
                PermissionOptionItem(code="org:department:delete", title="删除部门"),
                PermissionOptionItem(code="org:department:read", title="查看部门"),
                PermissionOptionItem(code="org:department:update", title="编辑与移动部门"),
            ),
        ),
        PermissionOptionGroup(
            module="roles",
            module_title="角色权限",
            permissions=(
                PermissionOptionItem(code="role:assignment:update", title="分配 / 撤销角色"),
                PermissionOptionItem(code="role:role:create", title="新增角色"),
                PermissionOptionItem(code="role:role:delete", title="删除角色"),
                PermissionOptionItem(code="role:role:read", title="查看角色"),
                PermissionOptionItem(code="role:role:update", title="编辑角色"),
            ),
        ),
        PermissionOptionGroup(
            module="service_accounts",
            module_title="服务账号",
            permissions=(
                PermissionOptionItem(code="system:service_account:create", title="创建服务账号"),
                PermissionOptionItem(code="system:service_account:key_manage", title="签发与吊销服务账号 API 密钥"),
                PermissionOptionItem(code="system:service_account:read", title="查看服务账号与密钥列表"),
                PermissionOptionItem(code="system:service_account:update", title="编辑服务账号、角色授权与启用停用"),
            ),
        ),
        PermissionOptionGroup(
            module="settings",
            module_title="系统参数",
            permissions=(
                PermissionOptionItem(code="setting:config:read", title="查看租户系统参数"),
                PermissionOptionItem(code="setting:config:update", title="修改租户系统参数"),
            ),
        ),
        PermissionOptionGroup(
            module="support",
            module_title="排障授权",
            permissions=(
                PermissionOptionItem(code="support:access:manage", title="管理排障授权"),
                PermissionOptionItem(code="support:access:read", title="查看排障授权"),
            ),
        ),
        PermissionOptionGroup(
            module="tasks",
            module_title="任务中心",
            permissions=(PermissionOptionItem(code="task:item:read", title="查看租户全部任务"),),
        ),
        PermissionOptionGroup(
            module="users",
            module_title="用户管理",
            permissions=(
                PermissionOptionItem(code="user:employee:create", title="新增员工"),
                PermissionOptionItem(code="user:employee:edit", title="编辑与调岗员工"),
                PermissionOptionItem(code="user:employee:export", title="导出员工"),
                PermissionOptionItem(code="user:employee:read", title="查看员工"),
                PermissionOptionItem(code="user:employee:update_status", title="停用 / 启用成员"),
            ),
        ),
    )

    # 混合平台类与租户类权限码时，仅过滤出租户类，按模块键与组内权限码稳定排序
    platform_only_base = {
        code: desc for code, desc in PERMISSION_CATALOG.items() if desc.scope is PermissionScope.PLATFORM
    }
    sample_catalog = MappingProxyType(
        {
            **platform_only_base,
            "tenant:role:update": PermissionDescriptor(
                code="tenant:role:update",
                scope=PermissionScope.TENANT,
                module="roles",
                module_title="角色管理",
                name="编辑角色",
                description="编辑租户内角色",
            ),
            "tenant:role:create": PermissionDescriptor(
                code="tenant:role:create",
                scope=PermissionScope.TENANT,
                module="roles",
                module_title="角色管理",
                name="新建角色",
                description="新建租户内角色",
            ),
            "tenant:dataset:read": PermissionDescriptor(
                code="tenant:dataset:read",
                scope=PermissionScope.TENANT,
                module="datasets",
                module_title="数据集管理",
                name="查看数据集",
                description="查看租户数据集",
            ),
        }
    )

    groups = list_grouped_permission_options(scope=PermissionScope.TENANT, catalog=sample_catalog)
    assert groups == (
        PermissionOptionGroup(
            module="datasets",
            module_title="数据集管理",
            permissions=(PermissionOptionItem(code="tenant:dataset:read", title="查看数据集"),),
        ),
        PermissionOptionGroup(
            module="roles",
            module_title="角色管理",
            permissions=(
                PermissionOptionItem(code="tenant:role:create", title="新建角色"),
                PermissionOptionItem(code="tenant:role:update", title="编辑角色"),
            ),
        ),
    )

    # 同模块 module_title 冲突时 Fail-Fast 抛错
    conflicting_catalog = MappingProxyType(
        {
            "tenant:role:a": PermissionDescriptor(
                code="tenant:role:a",
                scope=PermissionScope.TENANT,
                module="roles",
                module_title="角色管理",
                name="权限 A",
                description="desc",
            ),
            "tenant:role:b": PermissionDescriptor(
                code="tenant:role:b",
                scope=PermissionScope.TENANT,
                module="roles",
                module_title="角色权限",
                name="权限 B",
                description="desc",
            ),
        }
    )
    with pytest.raises(ValueError, match="冲突的中文名"):
        list_grouped_permission_options(scope=PermissionScope.TENANT, catalog=conflicting_catalog)


def test_unified_platform_permission_evaluator_allows_active_admin_and_denies_missing_permissions() -> None:
    account_id = uuid4()

    # v1 可用平台管理员通过解析入口持有全部平台权限码
    active_subject = resolve_platform_subject(account_id, is_active_platform_admin=True)
    assert active_subject.is_active_platform_admin is True
    assert active_subject.permissions == PLATFORM_PERMISSION_CODES
    for code in PLATFORM_PERMISSION_CODES:
        assert has_platform_permission(active_subject, code) is True
        authorize_platform_permission(active_subject, code)

    # 不持有目标权限码的主体（即使仍是可用平台管理员，模拟细粒度平台角色）-> PERMISSION_DENIED
    limited_subject = PlatformSubject(
        account_id=account_id,
        is_active_platform_admin=True,
        permissions=frozenset({PLATFORM_ADMIN_READ}),
    )
    assert has_platform_permission(limited_subject, PLATFORM_ADMIN_READ) is True
    authorize_platform_permission(limited_subject, PLATFORM_ADMIN_READ)

    assert has_platform_permission(limited_subject, PLATFORM_ADMIN_UPDATE_STATUS) is False
    with pytest.raises(AppError) as exc_info:
        authorize_platform_permission(limited_subject, PLATFORM_ADMIN_UPDATE_STATUS)
    assert exc_info.value.code is ErrorCode.PERMISSION_DENIED
    assert exc_info.value.status_code == 403

    # 非可用平台管理员（即便手动注入权限集）-> 仍拒绝 PERMISSION_DENIED
    inactive_subject = PlatformSubject(
        account_id=account_id,
        is_active_platform_admin=False,
        permissions=PLATFORM_PERMISSION_CODES,
    )
    assert has_platform_permission(inactive_subject, PLATFORM_ADMIN_READ) is False
    with pytest.raises(AppError) as inactive_exc:
        authorize_platform_permission(inactive_subject, PLATFORM_ADMIN_READ)
    assert inactive_exc.value.code is ErrorCode.PERMISSION_DENIED

    resolved_inactive = resolve_platform_subject(account_id, is_active_platform_admin=False)
    assert resolved_inactive.permissions == frozenset()

    # 未登记权限码一律拒绝（Fail-Closed）
    assert has_platform_permission(active_subject, "platform:admin:unknown") is False
    with pytest.raises(AppError) as unknown_exc:
        authorize_platform_permission(active_subject, "platform:admin:unknown")
    assert unknown_exc.value.code is ErrorCode.PERMISSION_DENIED


def test_is_available_platform_admin_single_source_of_truth() -> None:
    account_id = uuid4()
    other_account_id = uuid4()

    active_account = PlatformAccount(
        id=account_id,
        username="admin_ok",
        display_name="可用管理员",
        email="admin_ok@example.com",
        password_hash="hash",
        status=PlatformAccountStatus.ACTIVE,
    )
    enabled_admin = PlatformAdmin(
        account_id=account_id,
        status=PlatformAdminStatus.ENABLED,
    )
    disabled_admin = PlatformAdmin(
        account_id=account_id,
        status=PlatformAdminStatus.DISABLED,
    )
    mismatched_admin = PlatformAdmin(
        account_id=other_account_id,
        status=PlatformAdminStatus.ENABLED,
    )

    assert is_available_platform_admin(active_account, enabled_admin) is True
    assert is_available_platform_admin(active_account, disabled_admin) is False
    assert is_available_platform_admin(active_account, mismatched_admin) is False
    assert is_available_platform_admin(active_account, None) is False
    assert is_available_platform_admin(None, enabled_admin) is False
    assert is_available_platform_admin(None, None) is False
