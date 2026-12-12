"""权限码登记处、菜单声明与统一平台权限判定入口（单一来源）。

不注册为 AI 工具：权限目录与统一权限判定底座由后端路由守卫和会话服务调用，严禁开放给 AI 智能体。
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.auth_sessions import SessionType


class PermissionScope(StrEnum):
    """权限码所属作用域类别（平台级 / 租户级）。"""

    PLATFORM = "platform"
    TENANT = "tenant"


@dataclass(frozen=True, slots=True)
class PermissionDescriptor:
    """权限码元数据声明（类别、所属模块、模块中文名、中文名与说明）。"""

    code: str
    scope: PermissionScope
    module: str
    module_title: str
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class PermissionOptionItem:
    """单个可选权限码选项（供套餐权限码勾选列表与下游界面消费）。"""

    code: str
    title: str


@dataclass(frozen=True, slots=True)
class PermissionOptionGroup:
    """按模块分组的权限码选项。"""

    module: str
    module_title: str
    permissions: tuple[PermissionOptionItem, ...]


@dataclass(frozen=True, slots=True)
class MenuDescriptor:
    """后端统一菜单声明：由会话服务按会话类型与主体持有的权限码过滤返回。"""

    key: str
    title: str
    path: str
    session_type: SessionType
    permission: str
    order: int = 0


# 平台管理员管理模块权限码（#9 / #16 / #110）
PLATFORM_ADMIN_READ: Final[str] = "platform:admin:read"
PLATFORM_ADMIN_RESET_PASSWORD: Final[str] = "platform:admin:reset_password"
PLATFORM_ADMIN_FORCE_LOGOUT: Final[str] = "platform:admin:force_logout"
PLATFORM_ADMIN_UPDATE_STATUS: Final[str] = "platform:admin:update_status"
PLATFORM_ACCOUNT_READ: Final[str] = "platform:account:read"
PLATFORM_ACCOUNT_BAN: Final[str] = "platform:account:ban"

# 功能套餐管理模块权限码（#26 / #33）
PLATFORM_PLAN_READ: Final[str] = "platform:plan:read"
PLATFORM_PLAN_CREATE: Final[str] = "platform:plan:create"
PLATFORM_PLAN_UPDATE: Final[str] = "platform:plan:update"
PLATFORM_PLAN_UPDATE_STATUS: Final[str] = "platform:plan:update_status"

# 租户管理模块权限码（#26 / #34 / #35 / #110）
PLATFORM_TENANT_READ: Final[str] = "platform:tenant:read"
PLATFORM_TENANT_CREATE: Final[str] = "platform:tenant:create"
PLATFORM_TENANT_RETRY_PROVISIONING: Final[str] = "platform:tenant:retry_provisioning"
PLATFORM_TENANT_ABANDON: Final[str] = "platform:tenant:abandon"
PLATFORM_TENANT_UPDATE_STATUS: Final[str] = "platform:tenant:update_status"
PLATFORM_TENANT_UPDATE_PLAN: Final[str] = "platform:tenant:update_plan"
PLATFORM_TENANT_UPDATE_EXPIRY: Final[str] = "platform:tenant:update_expiry"
PLATFORM_TENANT_DELETE: Final[str] = "platform:tenant:delete"

# 平台高危审批权限码（#107 / #110）
PLATFORM_APPROVAL_READ: Final[str] = "platform:approval:read"

# 平台系统参数管理模块权限码（#94 / #95）
PLATFORM_SETTING_READ: Final[str] = "platform:setting:read"
PLATFORM_SETTING_UPDATE: Final[str] = "platform:setting:update"

# 平台任务中心权限码（#100 / #102）
PLATFORM_TASK_READ: Final[str] = "platform:task:read"

# 平台审计日志模块权限码（#100 / #103）
PLATFORM_AUDIT_READ: Final[str] = "platform:audit:read"
PLATFORM_AUDIT_EXPORT: Final[str] = "platform:audit:export"

# 平台运维监控模块权限码（#129 / #130）
PLATFORM_OPS_READ: Final[str] = "platform:ops:read"

# 租户部门管理模块权限码（#46 / #50）
ORG_DEPARTMENT_READ: Final[str] = "org:department:read"
ORG_DEPARTMENT_CREATE: Final[str] = "org:department:create"
ORG_DEPARTMENT_UPDATE: Final[str] = "org:department:update"
ORG_DEPARTMENT_DELETE: Final[str] = "org:department:delete"

# 租户用户管理模块权限码（#46 / #50）
USER_EMPLOYEE_READ: Final[str] = "user:employee:read"
USER_EMPLOYEE_CREATE: Final[str] = "user:employee:create"
USER_EMPLOYEE_EDIT: Final[str] = "user:employee:edit"
USER_EMPLOYEE_UPDATE_STATUS: Final[str] = "user:employee:update_status"
USER_EMPLOYEE_EXPORT: Final[str] = "user:employee:export"

# 租户角色权限模块权限码（#46 / #50）
ROLE_ROLE_READ: Final[str] = "role:role:read"
ROLE_ROLE_CREATE: Final[str] = "role:role:create"
ROLE_ROLE_UPDATE: Final[str] = "role:role:update"
ROLE_ROLE_DELETE: Final[str] = "role:role:delete"
ROLE_ASSIGNMENT_UPDATE: Final[str] = "role:assignment:update"

# 租户数据字典模块权限码（#94 / #96）
DICTIONARY_TYPE_READ: Final[str] = "dictionary:type:read"
DICTIONARY_TYPE_CREATE: Final[str] = "dictionary:type:create"
DICTIONARY_TYPE_UPDATE: Final[str] = "dictionary:type:update"
DICTIONARY_TYPE_DELETE: Final[str] = "dictionary:type:delete"
DICTIONARY_ITEM_UPDATE: Final[str] = "dictionary:item:update"

# 租户系统参数模块权限码（#94 / #95）
SETTING_CONFIG_READ: Final[str] = "setting:config:read"
SETTING_CONFIG_UPDATE: Final[str] = "setting:config:update"

# 租户文件管理模块权限码（#100 / #101 / 分片续传）
FILE_ITEM_READ: Final[str] = "file:item:read"
FILE_ITEM_UPLOAD: Final[str] = "file:item:upload"

# 租户任务中心模块权限码（#100 / #102）
TASK_ITEM_READ: Final[str] = "task:item:read"

# 租户审计日志模块权限码（#100 / #103）
AUDIT_LOG_READ: Final[str] = "audit:log:read"
AUDIT_LOG_EXPORT: Final[str] = "audit:log:export"

# 租户用户组模块权限码（#107 / #109）
GROUP_GROUP_READ: Final[str] = "group:group:read"
GROUP_GROUP_CREATE: Final[str] = "group:group:create"
GROUP_GROUP_UPDATE: Final[str] = "group:group:update"
GROUP_GROUP_DELETE: Final[str] = "group:group:delete"

# 租户高级授权治理模块权限码（#107 / #109）
GRANT_RULE_READ: Final[str] = "grant:rule:read"
GRANT_RULE_UPDATE: Final[str] = "grant:rule:update"
GRANT_DELEGATION_READ: Final[str] = "grant:delegation:read"
GRANT_DELEGATION_REVOKE: Final[str] = "grant:delegation:revoke"
GRANT_SOD_READ: Final[str] = "grant:sod:read"
GRANT_SOD_UPDATE: Final[str] = "grant:sod:update"
GRANT_TEMPLATE_READ: Final[str] = "grant:template:read"
GRANT_TEMPLATE_UPDATE: Final[str] = "grant:template:update"
GRANT_TEMPLATE_APPLY: Final[str] = "grant:template:apply"
GRANT_EFFECTIVE_READ: Final[str] = "grant:effective:read"

# 租户高危审批与平台排障授权权限码（#107 / #110）
APPROVAL_REQUEST_READ: Final[str] = "approval:request:read"
SUPPORT_ACCESS_READ: Final[str] = "support:access:read"
SUPPORT_ACCESS_MANAGE: Final[str] = "support:access:manage"

# 租户公告管理模块权限码（#114 / #115）
ANNOUNCEMENT_ITEM_READ: Final[str] = "announcement:item:read"
ANNOUNCEMENT_ITEM_MANAGE: Final[str] = "announcement:item:manage"
ANNOUNCEMENT_DRAFT_EDIT: Final[str] = "announcement:draft:edit"
ANNOUNCEMENT_ITEM_PUBLISH: Final[str] = "announcement:item:publish"
ANNOUNCEMENT_ITEM_PUBLISH_URGENT: Final[str] = "announcement:item:publish_urgent"
ANNOUNCEMENT_ITEM_PUBLISH_FORCED: Final[str] = "announcement:item:publish_forced"
ANNOUNCEMENT_ITEM_REVOKE: Final[str] = "announcement:item:revoke"
ANNOUNCEMENT_ITEM_EXPORT: Final[str] = "announcement:item:export"

# 平台公告管理模块权限码（#114 / #115）
PLATFORM_ANNOUNCEMENT_READ: Final[str] = "platform:announcement:read"
PLATFORM_ANNOUNCEMENT_EDIT: Final[str] = "platform:announcement:edit"
PLATFORM_ANNOUNCEMENT_PUBLISH: Final[str] = "platform:announcement:publish"
PLATFORM_ANNOUNCEMENT_PUBLISH_URGENT: Final[str] = "platform:announcement:publish_urgent"
PLATFORM_ANNOUNCEMENT_PUBLISH_FORCED: Final[str] = "platform:announcement:publish_forced"
PLATFORM_ANNOUNCEMENT_REVOKE: Final[str] = "platform:announcement:revoke"
PLATFORM_ANNOUNCEMENT_EXPORT: Final[str] = "platform:announcement:export"

# 平台与租户 AI 管理及使用权限码（#121 / #122）
PLATFORM_AI_READ: Final[str] = "platform:ai:read"
PLATFORM_AI_EDIT: Final[str] = "platform:ai:edit"
AI_SETTING_READ: Final[str] = "ai:setting:read"
AI_SETTING_EDIT: Final[str] = "ai:setting:edit"
AI_USAGE_READ: Final[str] = "ai:usage:read"
AI_ASSISTANT_USE: Final[str] = "ai:assistant:use"

# 租户服务账号与 API 密钥管理模块权限码
SYSTEM_SERVICE_ACCOUNT_READ: Final[str] = "system:service_account:read"
SYSTEM_SERVICE_ACCOUNT_CREATE: Final[str] = "system:service_account:create"
SYSTEM_SERVICE_ACCOUNT_UPDATE: Final[str] = "system:service_account:update"
SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE: Final[str] = "system:service_account:key_manage"

# 租户季度权限复核模块权限码
AUTH_ACCESS_REVIEW_READ: Final[str] = "auth:access_review:read"
AUTH_ACCESS_REVIEW_MANAGE: Final[str] = "auth:access_review:manage"
AUTH_ACCESS_REVIEW_DECIDE: Final[str] = "auth:access_review:decide"

# 租户考核业务数据源管理模块权限码（v2 Pack 4）
ASSESSMENT_DATA_SOURCE_READ: Final[str] = "assessment:data_source:read"
ASSESSMENT_DATA_SOURCE_MANAGE: Final[str] = "assessment:data_source:manage"

# 租户考核方案与公式版本治理模块权限码（v2 Pack 5）
ASSESSMENT_SCHEME_READ: Final[str] = "assessment:scheme:read"
ASSESSMENT_SCHEME_MANAGE: Final[str] = "assessment:scheme:manage"
ASSESSMENT_FORMULA_EDIT: Final[str] = "assessment:formula:edit"
ASSESSMENT_FORMULA_PUBLISH_REQUEST: Final[str] = "assessment:formula:publish_request"

# 租户月度考核正式计算权限码（v2 #213）
ASSESSMENT_RUN_EXECUTE: Final[str] = "assessment:run:execute"

# 租户月度考核结果查询与下钻权限码（v2 #214 / #216）
ASSESSMENT_RESULT_READ: Final[str] = "assessment:result:read"
ASSESSMENT_RESULT_EXPORT: Final[str] = "assessment:result:export"

# 租户月度考核看板权限码（v2 #217）
ASSESSMENT_DASHBOARD_READ: Final[str] = "assessment:dashboard:read"

# 分析平台（ADR 0019）
ANALYSIS_CANVAS_EXECUTE: Final[str] = "analysis:canvas:execute"
ANALYSIS_CANVAS_MANAGE: Final[str] = "analysis:canvas:manage"
ANALYSIS_CANVAS_READ: Final[str] = "analysis:canvas:read"
ANALYSIS_PYTHON_AUTHOR: Final[str] = "analysis:python:author"
ANALYSIS_DATASET_READ: Final[str] = "analysis:dataset:read"
ANALYSIS_DATASET_MANAGE: Final[str] = "analysis:dataset:manage"

_REGISTERED_PERMISSIONS: Final[tuple[PermissionDescriptor, ...]] = (
    PermissionDescriptor(
        code=PLATFORM_ADMIN_READ,
        scope=PermissionScope.PLATFORM,
        module="platform",
        module_title="平台管理",
        name="查看平台管理员",
        description="查看平台管理员列表与状态信息",
    ),
    PermissionDescriptor(
        code=PLATFORM_ADMIN_RESET_PASSWORD,
        scope=PermissionScope.PLATFORM,
        module="platform",
        module_title="平台管理",
        name="重置平台管理员密码",
        description="重置平台管理员登录密码并撤销其全部会话",
    ),
    PermissionDescriptor(
        code=PLATFORM_ADMIN_FORCE_LOGOUT,
        scope=PermissionScope.PLATFORM,
        module="platform",
        module_title="平台管理",
        name="强制平台管理员下线",
        description="撤销平台管理员的全部活跃会话",
    ),
    PermissionDescriptor(
        code=PLATFORM_ADMIN_UPDATE_STATUS,
        scope=PermissionScope.PLATFORM,
        module="platform",
        module_title="平台管理",
        name="启用或禁用平台管理员",
        description="启用或禁用平台管理员身份并撤销禁用对象的平台管理会话",
    ),
    PermissionDescriptor(
        code=PLATFORM_PLAN_READ,
        scope=PermissionScope.PLATFORM,
        module="plans",
        module_title="功能套餐",
        name="查看功能套餐",
        description="查看功能套餐列表、详情与可选租户权限码",
    ),
    PermissionDescriptor(
        code=PLATFORM_PLAN_CREATE,
        scope=PermissionScope.PLATFORM,
        module="plans",
        module_title="功能套餐",
        name="新建功能套餐",
        description="新建功能套餐及其功能权限码集合与资源配额",
    ),
    PermissionDescriptor(
        code=PLATFORM_PLAN_UPDATE,
        scope=PermissionScope.PLATFORM,
        module="plans",
        module_title="功能套餐",
        name="编辑功能套餐",
        description="编辑功能套餐名称、功能权限码集合与资源配额",
    ),
    PermissionDescriptor(
        code=PLATFORM_PLAN_UPDATE_STATUS,
        scope=PermissionScope.PLATFORM,
        module="plans",
        module_title="功能套餐",
        name="停用或启用功能套餐",
        description="停用或启用功能套餐（不影响已绑定租户）",
    ),
    PermissionDescriptor(
        code=PLATFORM_TENANT_READ,
        scope=PermissionScope.PLATFORM,
        module="tenants",
        module_title="租户管理",
        name="查看租户",
        description="查看租户列表、详情与开通进度",
    ),
    PermissionDescriptor(
        code=PLATFORM_TENANT_CREATE,
        scope=PermissionScope.PLATFORM,
        module="tenants",
        module_title="租户管理",
        name="开通租户",
        description="登记新租户、查询初始管理员候选账号并投递开通任务",
    ),
    PermissionDescriptor(
        code=PLATFORM_TENANT_RETRY_PROVISIONING,
        scope=PermissionScope.PLATFORM,
        module="tenants",
        module_title="租户管理",
        name="续跑租户开通",
        description="对开通失败的租户发起失败续跑",
    ),
    PermissionDescriptor(
        code=PLATFORM_TENANT_ABANDON,
        scope=PermissionScope.PLATFORM,
        module="tenants",
        module_title="租户管理",
        name="放弃租户开通",
        description="放弃开通中或开通失败的租户并清理租户库与平台登记",
    ),
    PermissionDescriptor(
        code=PLATFORM_TENANT_UPDATE_STATUS,
        scope=PermissionScope.PLATFORM,
        module="tenants",
        module_title="租户管理",
        name="停用或启用租户",
        description="停用或启用租户",
    ),
    PermissionDescriptor(
        code=PLATFORM_TENANT_UPDATE_PLAN,
        scope=PermissionScope.PLATFORM,
        module="tenants",
        module_title="租户管理",
        name="修改租户套餐",
        description="将租户切换至其他启用中的功能套餐",
    ),
    PermissionDescriptor(
        code=PLATFORM_TENANT_UPDATE_EXPIRY,
        scope=PermissionScope.PLATFORM,
        module="tenants",
        module_title="租户管理",
        name="修改租户到期时间",
        description="设置或清空租户到期时间",
    ),
    PermissionDescriptor(
        code=PLATFORM_SETTING_READ,
        scope=PermissionScope.PLATFORM,
        module="settings",
        module_title="系统参数",
        name="查看平台系统参数",
        description="查看平台级系统参数声明元数据与当前配置值",
    ),
    PermissionDescriptor(
        code=PLATFORM_SETTING_UPDATE,
        scope=PermissionScope.PLATFORM,
        module="settings",
        module_title="系统参数",
        name="修改平台系统参数",
        description="修改平台级系统参数、恢复默认及更新敏感监控地址",
    ),
    PermissionDescriptor(
        code=ORG_DEPARTMENT_READ,
        scope=PermissionScope.TENANT,
        module="org",
        module_title="部门管理",
        name="查看部门",
        description="查看本租户部门树与部门详情",
    ),
    PermissionDescriptor(
        code=ORG_DEPARTMENT_CREATE,
        scope=PermissionScope.TENANT,
        module="org",
        module_title="部门管理",
        name="新增部门",
        description="在部门树中新增子部门",
    ),
    PermissionDescriptor(
        code=ORG_DEPARTMENT_UPDATE,
        scope=PermissionScope.TENANT,
        module="org",
        module_title="部门管理",
        name="编辑与移动部门",
        description="修改部门名称、同级排序与上级部门",
    ),
    PermissionDescriptor(
        code=ORG_DEPARTMENT_DELETE,
        scope=PermissionScope.TENANT,
        module="org",
        module_title="部门管理",
        name="删除部门",
        description="删除无下级、无员工且无引用的部门",
    ),
    PermissionDescriptor(
        code=USER_EMPLOYEE_READ,
        scope=PermissionScope.TENANT,
        module="users",
        module_title="用户管理",
        name="查看员工",
        description="按数据范围查看员工列表与详情",
    ),
    PermissionDescriptor(
        code=USER_EMPLOYEE_CREATE,
        scope=PermissionScope.TENANT,
        module="users",
        module_title="用户管理",
        name="新增员工",
        description="新建员工并关联或新建平台账号",
    ),
    PermissionDescriptor(
        code=USER_EMPLOYEE_EDIT,
        scope=PermissionScope.TENANT,
        module="users",
        module_title="用户管理",
        name="编辑与调岗员工",
        description="编辑员工资料并调整主部门与兼职部门",
    ),
    PermissionDescriptor(
        code=USER_EMPLOYEE_UPDATE_STATUS,
        scope=PermissionScope.TENANT,
        module="users",
        module_title="用户管理",
        name="停用 / 启用成员",
        description="停用或启用员工在本租户的成员关系",
    ),
    PermissionDescriptor(
        code=USER_EMPLOYEE_EXPORT,
        scope=PermissionScope.TENANT,
        module="users",
        module_title="用户管理",
        name="导出员工",
        description="按数据范围与字段策略导出员工列表",
    ),
    PermissionDescriptor(
        code=ROLE_ROLE_READ,
        scope=PermissionScope.TENANT,
        module="roles",
        module_title="角色权限",
        name="查看角色",
        description="查看角色、权限码、数据范围与字段策略",
    ),
    PermissionDescriptor(
        code=ROLE_ROLE_CREATE,
        scope=PermissionScope.TENANT,
        module="roles",
        module_title="角色权限",
        name="新增角色",
        description="新建角色并配置权限码、数据范围与字段策略",
    ),
    PermissionDescriptor(
        code=ROLE_ROLE_UPDATE,
        scope=PermissionScope.TENANT,
        module="roles",
        module_title="角色权限",
        name="编辑角色",
        description="修改角色权限码、数据范围与字段策略",
    ),
    PermissionDescriptor(
        code=ROLE_ROLE_DELETE,
        scope=PermissionScope.TENANT,
        module="roles",
        module_title="角色权限",
        name="删除角色",
        description="删除未被分配或继承的角色",
    ),
    PermissionDescriptor(
        code=ROLE_ASSIGNMENT_UPDATE,
        scope=PermissionScope.TENANT,
        module="roles",
        module_title="角色权限",
        name="分配 / 撤销角色",
        description="为员工分配或撤销某部门域上的角色",
    ),
    PermissionDescriptor(
        code=DICTIONARY_TYPE_READ,
        scope=PermissionScope.TENANT,
        module="dictionaries",
        module_title="数据字典",
        name="查看数据字典",
        description="查看本租户数据字典类型与字典项",
    ),
    PermissionDescriptor(
        code=DICTIONARY_TYPE_CREATE,
        scope=PermissionScope.TENANT,
        module="dictionaries",
        module_title="数据字典",
        name="新建字典类型",
        description="新建租户自定义数据字典类型",
    ),
    PermissionDescriptor(
        code=DICTIONARY_TYPE_UPDATE,
        scope=PermissionScope.TENANT,
        module="dictionaries",
        module_title="数据字典",
        name="编辑 / 停用启用字典类型",
        description="编辑自定义字典类型名称、说明、排序与启停状态",
    ),
    PermissionDescriptor(
        code=DICTIONARY_TYPE_DELETE,
        scope=PermissionScope.TENANT,
        module="dictionaries",
        module_title="数据字典",
        name="删除字典类型",
        description="删除空的自定义数据字典类型",
    ),
    PermissionDescriptor(
        code=DICTIONARY_ITEM_UPDATE,
        scope=PermissionScope.TENANT,
        module="dictionaries",
        module_title="数据字典",
        name="维护字典项",
        description="新增、编辑、停用启用、删除与排序自定义字典项",
    ),
    PermissionDescriptor(
        code=SETTING_CONFIG_READ,
        scope=PermissionScope.TENANT,
        module="settings",
        module_title="系统参数",
        name="查看租户系统参数",
        description="查看允许租户覆盖的系统参数平台值、覆盖值与生效值",
    ),
    PermissionDescriptor(
        code=SETTING_CONFIG_UPDATE,
        scope=PermissionScope.TENANT,
        module="settings",
        module_title="系统参数",
        name="修改租户系统参数",
        description="按单向收紧规则修改或恢复本租户系统参数覆盖值",
    ),
    PermissionDescriptor(
        code=FILE_ITEM_READ,
        scope=PermissionScope.TENANT,
        module="files",
        module_title="文件管理",
        name="查看文件与存储用量",
        description="查看本租户存储空间用量分布与文件元数据清单（不含下载他人文件权限）",
    ),
    PermissionDescriptor(
        code=FILE_ITEM_UPLOAD,
        scope=PermissionScope.TENANT,
        module="files",
        module_title="文件管理",
        name="分片上传文件",
        description="发起、续传、完成与取消本人的大文件分片上传会话",
    ),
    PermissionDescriptor(
        code=PLATFORM_TASK_READ,
        scope=PermissionScope.PLATFORM,
        module="tasks",
        module_title="任务中心",
        name="查看平台任务",
        description="查看平台级异步任务列表与执行进度",
    ),
    PermissionDescriptor(
        code=TASK_ITEM_READ,
        scope=PermissionScope.TENANT,
        module="tasks",
        module_title="任务中心",
        name="查看租户全部任务",
        description="查看本租户内全部业务异步任务列表与执行进度",
    ),
    PermissionDescriptor(
        code=PLATFORM_AUDIT_READ,
        scope=PermissionScope.PLATFORM,
        module="audit",
        module_title="审计日志",
        name="查看平台审计日志",
        description="按时间范围与动作筛选查看平台级审计日志",
    ),
    PermissionDescriptor(
        code=PLATFORM_AUDIT_EXPORT,
        scope=PermissionScope.PLATFORM,
        module="audit",
        module_title="审计日志",
        name="导出平台审计日志",
        description="同步导出带水印的平台审计日志 Excel 文件（记入平台审计）",
    ),
    PermissionDescriptor(
        code=AUDIT_LOG_READ,
        scope=PermissionScope.TENANT,
        module="audit",
        module_title="审计日志",
        name="查看租户审计日志",
        description="按时间范围、类别与动作筛选查看本租户审计日志",
    ),
    PermissionDescriptor(
        code=AUDIT_LOG_EXPORT,
        scope=PermissionScope.TENANT,
        module="audit",
        module_title="审计日志",
        name="导出租户审计日志",
        description="同步导出带水印的本租户审计日志 Excel 文件（记入数据访问审计）",
    ),
    PermissionDescriptor(
        code=GROUP_GROUP_READ,
        scope=PermissionScope.TENANT,
        module="groups",
        module_title="用户组",
        name="查看用户组",
        description="查看本租户用户组列表、组成员与组角色授权",
    ),
    PermissionDescriptor(
        code=GROUP_GROUP_CREATE,
        scope=PermissionScope.TENANT,
        module="groups",
        module_title="用户组",
        name="新增用户组",
        description="新建用户组（编码、名称与说明）",
    ),
    PermissionDescriptor(
        code=GROUP_GROUP_UPDATE,
        scope=PermissionScope.TENANT,
        module="groups",
        module_title="用户组",
        name="编辑用户组与成员",
        description="修改用户组名称、说明以及添加或移出组成员",
    ),
    PermissionDescriptor(
        code=GROUP_GROUP_DELETE,
        scope=PermissionScope.TENANT,
        module="groups",
        module_title="用户组",
        name="删除用户组",
        description="删除未被权限模板引用的用户组",
    ),
    PermissionDescriptor(
        code=GRANT_RULE_READ,
        scope=PermissionScope.TENANT,
        module="grants",
        module_title="授权治理",
        name="查看直接授权、拒绝与临时授权",
        description="查看员工的直接授权、拒绝规则与全租户临时授权总览",
    ),
    PermissionDescriptor(
        code=GRANT_RULE_UPDATE,
        scope=PermissionScope.TENANT,
        module="grants",
        module_title="授权治理",
        name="管理直接授权、拒绝与临时授权",
        description="新增或删除直接授权、拒绝规则以及提前收回临时授权",
    ),
    PermissionDescriptor(
        code=GRANT_DELEGATION_READ,
        scope=PermissionScope.TENANT,
        module="grants",
        module_title="授权治理",
        name="查看全部委托",
        description="查看管辖范围内员工的权限委托记录",
    ),
    PermissionDescriptor(
        code=GRANT_DELEGATION_REVOKE,
        scope=PermissionScope.TENANT,
        module="grants",
        module_title="授权治理",
        name="撤销他人委托",
        description="强制撤销管辖范围内生效中或待生效的权限委托",
    ),
    PermissionDescriptor(
        code=GRANT_SOD_READ,
        scope=PermissionScope.TENANT,
        module="grants",
        module_title="授权治理",
        name="查看职责分离规则",
        description="查看本租户配置的互斥权限职责分离规则",
    ),
    PermissionDescriptor(
        code=GRANT_SOD_UPDATE,
        scope=PermissionScope.TENANT,
        module="grants",
        module_title="授权治理",
        name="管理职责分离规则",
        description="新增、编辑或删除职责分离规则",
    ),
    PermissionDescriptor(
        code=GRANT_TEMPLATE_READ,
        scope=PermissionScope.TENANT,
        module="grants",
        module_title="授权治理",
        name="查看权限模板",
        description="查看本租户岗位权限模板及模板条目",
    ),
    PermissionDescriptor(
        code=GRANT_TEMPLATE_UPDATE,
        scope=PermissionScope.TENANT,
        module="grants",
        module_title="授权治理",
        name="管理权限模板",
        description="新增、编辑或删除岗位权限模板",
    ),
    PermissionDescriptor(
        code=GRANT_TEMPLATE_APPLY,
        scope=PermissionScope.TENANT,
        module="grants",
        module_title="授权治理",
        name="套用模板与复制权限",
        description="为目标员工一键套用岗位权限模板或复制同事长期权限",
    ),
    PermissionDescriptor(
        code=GRANT_EFFECTIVE_READ,
        scope=PermissionScope.TENANT,
        module="grants",
        module_title="授权治理",
        name="查看有效权限与权限反查",
        description="查看员工按域展开的有效权限溯源与按权限码反查持有人",
    ),
    PermissionDescriptor(
        code=APPROVAL_REQUEST_READ,
        scope=PermissionScope.TENANT,
        module="approvals",
        module_title="高危审批",
        name="查看与处理高危审批",
        description="查看租户高危审批单并按管理员资格发起、审批、拒绝或撤回申请",
    ),
    PermissionDescriptor(
        code=SUPPORT_ACCESS_READ,
        scope=PermissionScope.TENANT,
        module="support",
        module_title="排障授权",
        name="查看排障授权",
        description="查看平台管理员对本租户的限时只读排障授权记录",
    ),
    PermissionDescriptor(
        code=SUPPORT_ACCESS_MANAGE,
        scope=PermissionScope.TENANT,
        module="support",
        module_title="排障授权",
        name="管理排障授权",
        description="向平台管理员发放或撤销限时只读排障授权",
    ),
    PermissionDescriptor(
        code=PLATFORM_ACCOUNT_READ,
        scope=PermissionScope.PLATFORM,
        module="platform",
        module_title="平台管理",
        name="查看平台账号",
        description="查看全局平台账号列表、封禁状态与待审封禁单",
    ),
    PermissionDescriptor(
        code=PLATFORM_ACCOUNT_BAN,
        scope=PermissionScope.PLATFORM,
        module="platform",
        module_title="平台管理",
        name="封禁申请与解封平台账号",
        description="发起封禁平台账号高危审批申请以及解封已封禁平台账号",
    ),
    PermissionDescriptor(
        code=PLATFORM_TENANT_DELETE,
        scope=PermissionScope.PLATFORM,
        module="tenants",
        module_title="租户管理",
        name="删除租户申请",
        description="对已停用的就绪租户发起删除高危审批申请",
    ),
    PermissionDescriptor(
        code=PLATFORM_APPROVAL_READ,
        scope=PermissionScope.PLATFORM,
        module="approvals",
        module_title="高危审批",
        name="查看与处理平台高危审批",
        description="查看并处理平台级与跨层级租户高危审批申请",
    ),
    PermissionDescriptor(
        code=ANNOUNCEMENT_ITEM_READ,
        scope=PermissionScope.TENANT,
        module="announcements",
        module_title="公告管理",
        name="查看公告与统计",
        description="查看有对象访问权限的租户公告、版本快照、已绑定素材与阅读统计",
    ),
    PermissionDescriptor(
        code=ANNOUNCEMENT_ITEM_MANAGE,
        scope=PermissionScope.TENANT,
        module="announcements",
        module_title="公告管理",
        name="全量管理公告",
        description="管理本租户全部公告（跨对象级授权范围查看、编辑与维护协作者）",
    ),
    PermissionDescriptor(
        code=ANNOUNCEMENT_DRAFT_EDIT,
        scope=PermissionScope.TENANT,
        module="announcements",
        module_title="公告管理",
        name="编辑公告草稿",
        description="新建、保存、删除、复制租户公告草稿、上传素材与维护协作者",
    ),
    PermissionDescriptor(
        code=ANNOUNCEMENT_ITEM_PUBLISH,
        scope=PermissionScope.TENANT,
        module="announcements",
        module_title="公告管理",
        name="发布公告",
        description="发布普通、静默、横幅与重要级别租户公告、修订版及未读再提醒",
    ),
    PermissionDescriptor(
        code=ANNOUNCEMENT_ITEM_PUBLISH_URGENT,
        scope=PermissionScope.TENANT,
        module="announcements",
        module_title="公告管理",
        name="发布紧急公告",
        description="发布紧急级别租户公告并设置最短阅读时间",
    ),
    PermissionDescriptor(
        code=ANNOUNCEMENT_ITEM_PUBLISH_FORCED,
        scope=PermissionScope.TENANT,
        module="announcements",
        module_title="公告管理",
        name="发布强制公告",
        description="对紧急级别租户公告开启服务端强制确认模式",
    ),
    PermissionDescriptor(
        code=ANNOUNCEMENT_ITEM_REVOKE,
        scope=PermissionScope.TENANT,
        module="announcements",
        module_title="公告管理",
        name="撤回公告",
        description="填写原因撤回已发布或定时中的租户公告",
    ),
    PermissionDescriptor(
        code=ANNOUNCEMENT_ITEM_EXPORT,
        scope=PermissionScope.TENANT,
        module="announcements",
        module_title="公告管理",
        name="导出公告阅读名单",
        description="导出带水印的租户公告版本收件与确认名单",
    ),
    PermissionDescriptor(
        code=PLATFORM_ANNOUNCEMENT_READ,
        scope=PermissionScope.PLATFORM,
        module="announcements",
        module_title="平台公告",
        name="查看平台公告与统计",
        description="查看平台公告列表、版本快照、素材与阅读统计",
    ),
    PermissionDescriptor(
        code=PLATFORM_ANNOUNCEMENT_EDIT,
        scope=PermissionScope.PLATFORM,
        module="announcements",
        module_title="平台公告",
        name="编辑平台公告草稿",
        description="新建、保存、删除、复制平台公告草稿并上传素材",
    ),
    PermissionDescriptor(
        code=PLATFORM_ANNOUNCEMENT_PUBLISH,
        scope=PermissionScope.PLATFORM,
        module="announcements",
        module_title="平台公告",
        name="发布平台公告",
        description="发布平台公告、修订版及未读再提醒",
    ),
    PermissionDescriptor(
        code=PLATFORM_ANNOUNCEMENT_PUBLISH_URGENT,
        scope=PermissionScope.PLATFORM,
        module="announcements",
        module_title="平台公告",
        name="发布平台紧急公告",
        description="发布紧急级别平台公告并设置最短阅读时间",
    ),
    PermissionDescriptor(
        code=PLATFORM_ANNOUNCEMENT_PUBLISH_FORCED,
        scope=PermissionScope.PLATFORM,
        module="announcements",
        module_title="平台公告",
        name="发布平台强制公告",
        description="对紧急级别平台公告开启服务端强制确认模式",
    ),
    PermissionDescriptor(
        code=PLATFORM_ANNOUNCEMENT_REVOKE,
        scope=PermissionScope.PLATFORM,
        module="announcements",
        module_title="平台公告",
        name="撤回平台公告",
        description="填写原因撤回已发布或定时中的平台公告",
    ),
    PermissionDescriptor(
        code=PLATFORM_ANNOUNCEMENT_EXPORT,
        scope=PermissionScope.PLATFORM,
        module="announcements",
        module_title="平台公告",
        name="导出平台公告阅读名单",
        description="导出带水印的平台公告版本收件与确认名单",
    ),
    PermissionDescriptor(
        code=PLATFORM_AI_READ,
        scope=PermissionScope.PLATFORM,
        module="ai",
        module_title="AI 供应商",
        name="查看平台 AI 供应商与用量",
        description="查看核准 AI 供应商、模型、场景默认路由、提示词版本与全平台月度用量",
    ),
    PermissionDescriptor(
        code=PLATFORM_AI_EDIT,
        scope=PermissionScope.PLATFORM,
        module="ai",
        module_title="AI 供应商",
        name="管理平台 AI 供应商与路由",
        description="配置核准 AI 供应商密钥、维护模型与单价、配置场景默认路由及测试连接",
    ),
    PermissionDescriptor(
        code=PLATFORM_OPS_READ,
        scope=PermissionScope.PLATFORM,
        module="ops",
        module_title="运维监控",
        name="查看平台运行状态",
        description="查看平台各组件健康检查状态与当前未恢复告警清单",
    ),
    PermissionDescriptor(
        code=AI_SETTING_READ,
        scope=PermissionScope.TENANT,
        module="ai",
        module_title="AI 助手",
        name="查看租户 AI 配置",
        description="查看本租户可选 AI 模型、自有密钥末四位、场景路由与提示词版本清单",
    ),
    PermissionDescriptor(
        code=AI_SETTING_EDIT,
        scope=PermissionScope.TENANT,
        module="ai",
        module_title="AI 助手",
        name="管理租户 AI 密钥与路由",
        description="配置或清除本租户自有供应商密钥、覆盖场景模型与提示词版本及测试连接",
    ),
    PermissionDescriptor(
        code=AI_USAGE_READ,
        scope=PermissionScope.TENANT,
        module="ai",
        module_title="AI 助手",
        name="查看租户 AI 用量与额度",
        description="按月查看本租户平台额度消耗、预留、费用以及按场景、模型和日期的分布",
    ),
    PermissionDescriptor(
        code=AI_ASSISTANT_USE,
        scope=PermissionScope.TENANT,
        module="ai",
        module_title="AI 助手",
        name="使用 AI 助手与页面 AI",
        description="使用全局 AI 助手侧栏、确认写入卡片及页面级 AI 筛选、摘要、填表与写作辅助",
    ),
    PermissionDescriptor(
        code=SYSTEM_SERVICE_ACCOUNT_READ,
        scope=PermissionScope.TENANT,
        module="service_accounts",
        module_title="服务账号",
        name="查看服务账号与密钥列表",
        description="查看所属部门范围内的租户服务账号、角色授权与 API 密钥元信息",
    ),
    PermissionDescriptor(
        code=SYSTEM_SERVICE_ACCOUNT_CREATE,
        scope=PermissionScope.TENANT,
        module="service_accounts",
        module_title="服务账号",
        name="创建服务账号",
        description="在授权部门范围内创建租户服务账号并配置初始非高危角色授权",
    ),
    PermissionDescriptor(
        code=SYSTEM_SERVICE_ACCOUNT_UPDATE,
        scope=PermissionScope.TENANT,
        module="service_accounts",
        module_title="服务账号",
        name="编辑服务账号、角色授权与启用停用",
        description="修改服务账号基本信息、所属部门、角色授权以及启用或停用服务账号",
    ),
    PermissionDescriptor(
        code=SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE,
        scope=PermissionScope.TENANT,
        module="service_accounts",
        module_title="服务账号",
        name="签发与吊销服务账号 API 密钥",
        description="为服务账号签发带有效期与来源 IP 白名单的 API 密钥或立即吊销既有密钥",
    ),
    PermissionDescriptor(
        code=AUTH_ACCESS_REVIEW_READ,
        scope=PermissionScope.TENANT,
        module="access_reviews",
        module_title="权限复核",
        name="查看权限复核批次与明细",
        description="查看本租户季度权限复核批次进度与所属部门范围内的复核明细",
    ),
    PermissionDescriptor(
        code=AUTH_ACCESS_REVIEW_MANAGE,
        scope=PermissionScope.TENANT,
        module="access_reviews",
        module_title="权限复核",
        name="发起或取消权限复核批次",
        description="手动发起权限复核批次或取消进行中的权限复核批次",
    ),
    PermissionDescriptor(
        code=AUTH_ACCESS_REVIEW_DECIDE,
        scope=PermissionScope.TENANT,
        module="access_reviews",
        module_title="权限复核",
        name="确认保留或收回权限复核条目",
        description="在所属部门范围内对他人权限复核条目做出保留或收回决定并生效",
    ),
    PermissionDescriptor(
        code=ASSESSMENT_DATA_SOURCE_READ,
        scope=PermissionScope.TENANT,
        module="data_sources",
        module_title="数据源管理",
        name="查看业务数据源与白名单表结构",
        description="查看本租户只读业务数据源配置元信息及白名单内表/列结构（不含明文密码）",
    ),
    PermissionDescriptor(
        code=ASSESSMENT_DATA_SOURCE_MANAGE,
        scope=PermissionScope.TENANT,
        module="data_sources",
        module_title="数据源管理",
        name="管理业务数据源与测试连接",
        description="新建、编辑、启停本租户只读业务数据源配置及执行只读连接测试",
    ),
    PermissionDescriptor(
        code=ASSESSMENT_SCHEME_READ,
        scope=PermissionScope.TENANT,
        module="assessments",
        module_title="考核方案与公式",
        name="查看考核方案与公式版本",
        description="查看授权范围内的考核方案、公式版本、对比差异与试算记录",
    ),
    PermissionDescriptor(
        code=ASSESSMENT_SCHEME_MANAGE,
        scope=PermissionScope.TENANT,
        module="assessments",
        module_title="考核方案与公式",
        name="管理考核方案与对象级协作者授权",
        description="新建、编辑、归档考核方案并配置方案对象级协作者访问权限",
    ),
    PermissionDescriptor(
        code=ASSESSMENT_FORMULA_EDIT,
        scope=PermissionScope.TENANT,
        module="assessments",
        module_title="考核方案与公式",
        name="编辑与确认考核公式及试算",
        description="上传或绑定考核方案文档、触发 AI 提取、编辑公式草稿、逐条确认指标并执行标准答案试算",
    ),
    PermissionDescriptor(
        code=ASSESSMENT_FORMULA_PUBLISH_REQUEST,
        scope=PermissionScope.TENANT,
        module="assessments",
        module_title="考核方案与公式",
        name="发起考核公式发布高危审批申请",
        description="对已完成逐条确认与样本试算的考核公式版本发起双人高危审批发布申请（支持与编辑权配置职责分离）",
    ),
    PermissionDescriptor(
        code=ASSESSMENT_RUN_EXECUTE,
        scope=PermissionScope.TENANT,
        module="assessments",
        module_title="考核方案与公式",
        name="发起月度考核计算与查看批次",
        description="选择考核方案和月份发起正式计算或重算，查看计算批次状态、进度与输入校验问题清单",
    ),
    PermissionDescriptor(
        code=ASSESSMENT_RESULT_READ,
        scope=PermissionScope.TENANT,
        module="assessments",
        module_title="考核方案与公式",
        name="查看考核结果与下钻明细",
        description="按部门数据范围查看当前生效及历史批次考核结果与逐指标得分下钻",
    ),
    PermissionDescriptor(
        code=ASSESSMENT_RESULT_EXPORT,
        scope=PermissionScope.TENANT,
        module="assessments",
        module_title="考核方案与公式",
        name="导出考核结果",
        description="按部门数据范围与字段策略正式导出带水印的考核结果 Excel 文件",
    ),
    PermissionDescriptor(
        code=ASSESSMENT_DASHBOARD_READ,
        scope=PermissionScope.TENANT,
        module="assessments",
        module_title="考核方案与公式",
        name="查看考核看板",
        description="按部门数据范围查看考核看板指标汇总、得分分布、部门平均分对比与近 12 个月趋势",
    ),
    PermissionDescriptor(
        code=ANALYSIS_CANVAS_EXECUTE,
        scope=PermissionScope.TENANT,
        module="analysis",
        module_title="数据分析",
        name="运行分析画布",
        description="运行分析画布与配方",
    ),
    PermissionDescriptor(
        code=ANALYSIS_CANVAS_MANAGE,
        scope=PermissionScope.TENANT,
        module="analysis",
        module_title="数据分析",
        name="管理分析画布",
        description="管理分析画布与配方",
    ),
    PermissionDescriptor(
        code=ANALYSIS_CANVAS_READ,
        scope=PermissionScope.TENANT,
        module="analysis",
        module_title="数据分析",
        name="查看分析画布",
        description="查看分析画布与配方",
    ),
    PermissionDescriptor(
        code=ANALYSIS_PYTHON_AUTHOR,
        scope=PermissionScope.TENANT,
        module="analysis",
        module_title="数据分析",
        name="分析开发",
        description="分析开发（编写与确认 Python 节点）",
    ),
    PermissionDescriptor(
        code=ANALYSIS_DATASET_READ,
        scope=PermissionScope.TENANT,
        module="analysis",
        module_title="数据分析",
        name="查看数据集",
        description="查看分析数据集定义和字段结构",
    ),
    PermissionDescriptor(
        code=ANALYSIS_DATASET_MANAGE,
        scope=PermissionScope.TENANT,
        module="analysis",
        module_title="数据分析",
        name="管理数据集",
        description="管理分析数据集定义和字段结构",
    ),
)


def _build_permission_catalog(
    descriptors: tuple[PermissionDescriptor, ...],
) -> Mapping[str, PermissionDescriptor]:
    catalog: dict[str, PermissionDescriptor] = {}
    module_titles: dict[tuple[PermissionScope, str], str] = {}
    for item in descriptors:
        if not item.code.strip():
            raise ValueError("权限码不能为空")
        if not item.module.strip():
            raise ValueError(f"权限码 {item.code} 所属模块不能为空")
        if not item.module_title.strip():
            raise ValueError(f"权限码 {item.code} 所属模块中文名不能为空")
        if not item.name.strip():
            raise ValueError(f"权限码 {item.code} 中文名不能为空")
        if item.code in catalog:
            raise ValueError(f"权限码重复登记：{item.code}")
        module_key = (item.scope, item.module)
        existing_title = module_titles.get(module_key)
        if existing_title is not None and existing_title != item.module_title:
            raise ValueError(
                f"模块 {item.module}（{item.scope.value}）存在冲突的中文名：{existing_title!r} vs {item.module_title!r}"
            )
        module_titles[module_key] = item.module_title
        catalog[item.code] = item
    return MappingProxyType(catalog)


PERMISSION_CATALOG: Final[Mapping[str, PermissionDescriptor]] = _build_permission_catalog(_REGISTERED_PERMISSIONS)

PLATFORM_PERMISSION_CODES: Final[frozenset[str]] = frozenset(
    code for code, descriptor in PERMISSION_CATALOG.items() if descriptor.scope is PermissionScope.PLATFORM
)

_REGISTERED_MENUS: Final[tuple[MenuDescriptor, ...]] = (
    MenuDescriptor(
        key="platform.admins",
        title="平台管理员",
        path="/platform/admins",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_ADMIN_READ,
        order=10,
    ),
    MenuDescriptor(
        key="platform.accounts",
        title="平台账号",
        path="/platform/accounts",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_ACCOUNT_READ,
        order=15,
    ),
    MenuDescriptor(
        key="platform.plans",
        title="功能套餐",
        path="/platform/plans",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_PLAN_READ,
        order=20,
    ),
    MenuDescriptor(
        key="platform.tenants",
        title="租户管理",
        path="/platform/tenants",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_TENANT_READ,
        order=30,
    ),
    MenuDescriptor(
        key="platform.approvals",
        title="高危审批",
        path="/platform/approvals",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_APPROVAL_READ,
        order=35,
    ),
    MenuDescriptor(
        key="platform.support",
        title="我的排障授权",
        path="/platform/support-access",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_ADMIN_READ,
        order=38,
    ),
    MenuDescriptor(
        key="platform.settings",
        title="系统参数",
        path="/platform/settings",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_SETTING_READ,
        order=40,
    ),
    MenuDescriptor(
        key="platform.ai_providers",
        title="AI 供应商",
        path="/platform/ai-providers",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_AI_READ,
        order=42,
    ),
    MenuDescriptor(
        key="platform.announcements",
        title="平台公告",
        path="/platform/announcements",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_ANNOUNCEMENT_READ,
        order=45,
    ),
    MenuDescriptor(
        key="platform.audit",
        title="审计日志",
        path="/platform/audit",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_AUDIT_READ,
        order=50,
    ),
    MenuDescriptor(
        key="platform.ops",
        title="运维监控",
        path="/platform/ops",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_OPS_READ,
        order=55,
    ),
    MenuDescriptor(
        key="tenant.org.departments",
        title="部门管理",
        path="/system/departments",
        session_type=SessionType.TENANT,
        permission=ORG_DEPARTMENT_READ,
        order=10,
    ),
    MenuDescriptor(
        key="tenant.users.employees",
        title="用户管理",
        path="/system/users",
        session_type=SessionType.TENANT,
        permission=USER_EMPLOYEE_READ,
        order=20,
    ),
    MenuDescriptor(
        key="tenant.roles",
        title="角色权限",
        path="/system/roles",
        session_type=SessionType.TENANT,
        permission=ROLE_ROLE_READ,
        order=30,
    ),
    MenuDescriptor(
        key="tenant.groups",
        title="用户组",
        path="/system/groups",
        session_type=SessionType.TENANT,
        permission=GROUP_GROUP_READ,
        order=32,
    ),
    MenuDescriptor(
        key="tenant.grants.temporary",
        title="临时授权与委托",
        path="/system/temporary-grants",
        session_type=SessionType.TENANT,
        permission=GRANT_RULE_READ,
        order=34,
    ),
    MenuDescriptor(
        key="tenant.grants.sod",
        title="职责分离",
        path="/system/sod-rules",
        session_type=SessionType.TENANT,
        permission=GRANT_SOD_READ,
        order=35,
    ),
    MenuDescriptor(
        key="tenant.grants.templates",
        title="权限模板",
        path="/system/permission-templates",
        session_type=SessionType.TENANT,
        permission=GRANT_TEMPLATE_READ,
        order=36,
    ),
    MenuDescriptor(
        key="tenant.grants.holders",
        title="权限反查",
        path="/system/permission-holders",
        session_type=SessionType.TENANT,
        permission=GRANT_EFFECTIVE_READ,
        order=37,
    ),
    MenuDescriptor(
        key="tenant.access_reviews",
        title="季度权限复核",
        path="/system/access-reviews",
        session_type=SessionType.TENANT,
        permission=AUTH_ACCESS_REVIEW_READ,
        order=38,
    ),
    MenuDescriptor(
        key="tenant.approvals",
        title="高危审批",
        path="/system/approvals",
        session_type=SessionType.TENANT,
        permission=APPROVAL_REQUEST_READ,
        order=38,
    ),
    MenuDescriptor(
        key="tenant.support",
        title="排障授权",
        path="/system/support-access",
        session_type=SessionType.TENANT,
        permission=SUPPORT_ACCESS_READ,
        order=39,
    ),
    MenuDescriptor(
        key="tenant.dictionaries",
        title="数据字典",
        path="/system/dictionaries",
        session_type=SessionType.TENANT,
        permission=DICTIONARY_TYPE_READ,
        order=40,
    ),
    MenuDescriptor(
        key="tenant.announcements",
        title="公告管理",
        path="/system/announcements",
        session_type=SessionType.TENANT,
        permission=ANNOUNCEMENT_ITEM_READ,
        order=45,
    ),
    MenuDescriptor(
        key="tenant.service_accounts",
        title="服务账号",
        path="/system/service-accounts",
        session_type=SessionType.TENANT,
        permission=SYSTEM_SERVICE_ACCOUNT_READ,
        order=48,
    ),
    MenuDescriptor(
        key="tenant.settings",
        title="系统参数",
        path="/system/settings",
        session_type=SessionType.TENANT,
        permission=SETTING_CONFIG_READ,
        order=50,
    ),
    MenuDescriptor(
        key="tenant.ai_settings",
        title="AI 管理",
        path="/system/ai-settings",
        session_type=SessionType.TENANT,
        permission=AI_SETTING_READ,
        order=55,
    ),
    MenuDescriptor(
        key="tenant.files",
        title="文件管理",
        path="/system/files",
        session_type=SessionType.TENANT,
        permission=FILE_ITEM_READ,
        order=60,
    ),
    MenuDescriptor(
        key="tenant.audit",
        title="审计日志",
        path="/system/audit",
        session_type=SessionType.TENANT,
        permission=AUDIT_LOG_READ,
        order=70,
    ),
    MenuDescriptor(
        key="tenant.assessment.data_sources",
        title="数据源管理",
        path="/assessment/data-sources",
        session_type=SessionType.TENANT,
        permission=ASSESSMENT_DATA_SOURCE_READ,
        order=80,
    ),
    MenuDescriptor(
        key="tenant.assessment.schemes",
        title="考核方案",
        path="/assessment/schemes",
        session_type=SessionType.TENANT,
        permission=ASSESSMENT_SCHEME_READ,
        order=81,
    ),
    MenuDescriptor(
        key="tenant.assessment.runs",
        title="计算批次",
        path="/assessment/runs",
        session_type=SessionType.TENANT,
        permission=ASSESSMENT_RUN_EXECUTE,
        order=82,
    ),
    MenuDescriptor(
        key="tenant.assessment.results",
        title="考核结果",
        path="/assessment/results",
        session_type=SessionType.TENANT,
        permission=ASSESSMENT_RESULT_READ,
        order=83,
    ),
    MenuDescriptor(
        key="tenant.assessment.dashboard",
        title="考核看板",
        path="/assessment/dashboard",
        session_type=SessionType.TENANT,
        permission=ASSESSMENT_DASHBOARD_READ,
        order=84,
    ),
    MenuDescriptor(
        key="tenant.analysis.datasets",
        title="数据集",
        path="/analysis/datasets",
        session_type=SessionType.TENANT,
        permission=ANALYSIS_DATASET_READ,
        order=85,
    ),
    MenuDescriptor(
        key="tenant.analysis.canvas",
        title="分析画布",
        path="/analysis/canvas",
        session_type=SessionType.TENANT,
        permission=ANALYSIS_CANVAS_READ,
        order=86,
    ),
)


def _build_menu_catalog(
    menus: tuple[MenuDescriptor, ...],
    permissions: Mapping[str, PermissionDescriptor],
) -> tuple[MenuDescriptor, ...]:
    seen_keys: set[str] = set()
    for item in menus:
        if not item.key.strip():
            raise ValueError("菜单键不能为空")
        if item.key in seen_keys:
            raise ValueError(f"菜单键重复登记：{item.key}")
        descriptor = permissions.get(item.permission)
        if descriptor is None:
            raise ValueError(f"菜单 {item.key} 引用了未登记权限码：{item.permission}")
        if item.session_type is SessionType.PLATFORM and descriptor.scope is not PermissionScope.PLATFORM:
            raise ValueError(f"平台菜单 {item.key} 必须关联平台权限码：{item.permission}")
        if item.session_type is SessionType.TENANT and descriptor.scope is not PermissionScope.TENANT:
            raise ValueError(f"租户菜单 {item.key} 必须关联租户权限码：{item.permission}")
        seen_keys.add(item.key)
    return tuple(sorted(menus, key=lambda m: (m.order, m.key)))


MENU_CATALOG: Final[tuple[MenuDescriptor, ...]] = _build_menu_catalog(_REGISTERED_MENUS, PERMISSION_CATALOG)


@dataclass(frozen=True, slots=True)
class PlatformSubject:
    """平台管理权限判定主体（v1 可用平台管理员默认持有全部平台权限码；平台角色扩展时仅调整解析入口）。"""

    account_id: UUID
    is_active_platform_admin: bool
    permissions: frozenset[str]


def find_permission_descriptor(code: str) -> PermissionDescriptor | None:
    """按权限码查询已登记元数据，未登记时返回 None（供业务校验区分未知码与跨作用域码）。"""
    return PERMISSION_CATALOG.get(code)


def get_permission_descriptor(code: str) -> PermissionDescriptor:
    """按权限码查询已登记元数据；未登记时 Fail-Fast 抛错。"""
    descriptor = PERMISSION_CATALOG.get(code)
    if descriptor is None:
        raise KeyError(f"未登记的权限码：{code}")
    return descriptor


def list_permission_codes(*, scope: PermissionScope | None = None) -> tuple[str, ...]:
    """按稳定字典序返回全部（或指定作用域的）已登记权限码。"""
    return tuple(
        sorted(code for code, descriptor in PERMISSION_CATALOG.items() if scope is None or descriptor.scope is scope)
    )


def is_available_platform_admin(
    account: PlatformAccount | None,
    admin: PlatformAdmin | None,
) -> bool:
    """统一“可用平台管理员”判定口径：账号存在且正常、平台管理员记录存在且启用，且归属同一账号。"""
    return (
        account is not None
        and admin is not None
        and admin.account_id == account.id
        and account.status is PlatformAccountStatus.ACTIVE
        and admin.status is PlatformAdminStatus.ENABLED
    )


async def list_available_platform_admin_account_ids(platform_session: AsyncSession) -> tuple[UUID, ...]:
    """查询全部处于可用状态的平台管理员账号编号（集中唯一 SQL 口径，供运维告警与平台通知使用）。"""
    rows = (
        (
            await platform_session.execute(
                select(PlatformAccount.id)
                .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                .where(
                    PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                    PlatformAdmin.status == PlatformAdminStatus.ENABLED,
                )
                .order_by(PlatformAccount.id.asc())
            )
        )
        .scalars()
        .all()
    )
    return tuple(rows)


def list_grouped_permission_options(
    *,
    scope: PermissionScope = PermissionScope.TENANT,
    catalog: Mapping[str, PermissionDescriptor] | None = None,
) -> tuple[PermissionOptionGroup, ...]:
    """按所属模块分组返回指定作用域的已登记权限码选项（模块键与组内权限码均按稳定字典序排列）。"""
    source = PERMISSION_CATALOG if catalog is None else catalog
    grouped_titles: dict[str, str] = {}
    grouped_items: dict[str, list[PermissionDescriptor]] = {}

    for descriptor in source.values():
        if descriptor.scope is not scope:
            continue
        existing_title = grouped_titles.get(descriptor.module)
        if existing_title is not None and existing_title != descriptor.module_title:
            raise ValueError(
                f"模块 {descriptor.module}（{scope.value}）存在冲突的中文名："
                f"{existing_title!r} vs {descriptor.module_title!r}"
            )
        grouped_titles[descriptor.module] = descriptor.module_title
        grouped_items.setdefault(descriptor.module, []).append(descriptor)

    groups: list[PermissionOptionGroup] = []
    for module in sorted(grouped_items):
        items = tuple(
            PermissionOptionItem(code=desc.code, title=desc.name)
            for desc in sorted(grouped_items[module], key=lambda d: d.code)
        )
        groups.append(
            PermissionOptionGroup(
                module=module,
                module_title=grouped_titles[module],
                permissions=items,
            )
        )
    return tuple(groups)


def resolve_platform_subject(
    account_id: UUID,
    *,
    is_active_platform_admin: bool,
) -> PlatformSubject:
    """解析平台主体的有效权限码集合（v1 可用平台管理员持有全部平台权限码，非可用管理员为空集）。"""
    if not is_active_platform_admin:
        return PlatformSubject(
            account_id=account_id,
            is_active_platform_admin=False,
            permissions=frozenset(),
        )
    return PlatformSubject(
        account_id=account_id,
        is_active_platform_admin=True,
        permissions=PLATFORM_PERMISSION_CODES,
    )


def has_platform_permission(subject: PlatformSubject, permission_code: str) -> bool:
    """统一平台权限判定函数（布尔判定）：主体须为可用平台管理员且持有该已登记平台权限码。"""
    clean_code = permission_code.strip()
    if not clean_code or not subject.is_active_platform_admin:
        return False
    return clean_code in PLATFORM_PERMISSION_CODES and clean_code in subject.permissions


def authorize_platform_permission(subject: PlatformSubject, permission_code: str) -> None:
    """统一平台权限判定入口：不通过时抛出稳定错误码 PERMISSION_DENIED。"""
    if not has_platform_permission(subject, permission_code):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权执行此操作")


def filter_menus_for_session(
    session_type: SessionType,
    permissions: Collection[str],
) -> list[MenuDescriptor]:
    """按会话类型与主体持有的权限码过滤后端菜单声明，保持声明顺序稳定。"""
    held = frozenset(permissions)
    return [item for item in MENU_CATALOG if item.session_type is session_type and item.permission in held]


__all__ = [
    "AI_ASSISTANT_USE",
    "AI_SETTING_EDIT",
    "AI_SETTING_READ",
    "AI_USAGE_READ",
    "ANALYSIS_CANVAS_EXECUTE",
    "ANALYSIS_CANVAS_MANAGE",
    "ANALYSIS_CANVAS_READ",
    "ANALYSIS_DATASET_MANAGE",
    "ANALYSIS_DATASET_READ",
    "ANALYSIS_PYTHON_AUTHOR",
    "ANNOUNCEMENT_DRAFT_EDIT",
    "ANNOUNCEMENT_ITEM_EXPORT",
    "ANNOUNCEMENT_ITEM_MANAGE",
    "ANNOUNCEMENT_ITEM_PUBLISH",
    "ANNOUNCEMENT_ITEM_PUBLISH_FORCED",
    "ANNOUNCEMENT_ITEM_PUBLISH_URGENT",
    "ANNOUNCEMENT_ITEM_READ",
    "ANNOUNCEMENT_ITEM_REVOKE",
    "APPROVAL_REQUEST_READ",
    "ASSESSMENT_DASHBOARD_READ",
    "ASSESSMENT_DATA_SOURCE_MANAGE",
    "ASSESSMENT_DATA_SOURCE_READ",
    "ASSESSMENT_FORMULA_EDIT",
    "ASSESSMENT_FORMULA_PUBLISH_REQUEST",
    "ASSESSMENT_RESULT_EXPORT",
    "ASSESSMENT_RESULT_READ",
    "ASSESSMENT_RUN_EXECUTE",
    "ASSESSMENT_SCHEME_MANAGE",
    "ASSESSMENT_SCHEME_READ",
    "AUTH_ACCESS_REVIEW_DECIDE",
    "AUTH_ACCESS_REVIEW_MANAGE",
    "AUTH_ACCESS_REVIEW_READ",
    "DICTIONARY_ITEM_UPDATE",
    "DICTIONARY_TYPE_CREATE",
    "DICTIONARY_TYPE_DELETE",
    "DICTIONARY_TYPE_READ",
    "DICTIONARY_TYPE_UPDATE",
    "FILE_ITEM_READ",
    "FILE_ITEM_UPLOAD",
    "GRANT_DELEGATION_READ",
    "GRANT_DELEGATION_REVOKE",
    "GRANT_EFFECTIVE_READ",
    "GRANT_RULE_READ",
    "GRANT_RULE_UPDATE",
    "GRANT_SOD_READ",
    "GRANT_SOD_UPDATE",
    "GRANT_TEMPLATE_APPLY",
    "GRANT_TEMPLATE_READ",
    "GRANT_TEMPLATE_UPDATE",
    "GROUP_GROUP_CREATE",
    "GROUP_GROUP_DELETE",
    "GROUP_GROUP_READ",
    "GROUP_GROUP_UPDATE",
    "MENU_CATALOG",
    "ORG_DEPARTMENT_CREATE",
    "ORG_DEPARTMENT_DELETE",
    "ORG_DEPARTMENT_READ",
    "ORG_DEPARTMENT_UPDATE",
    "PERMISSION_CATALOG",
    "PLATFORM_ACCOUNT_BAN",
    "PLATFORM_ACCOUNT_READ",
    "PLATFORM_ADMIN_FORCE_LOGOUT",
    "PLATFORM_ADMIN_READ",
    "PLATFORM_ADMIN_RESET_PASSWORD",
    "PLATFORM_ADMIN_UPDATE_STATUS",
    "PLATFORM_AI_EDIT",
    "PLATFORM_AI_READ",
    "PLATFORM_ANNOUNCEMENT_EDIT",
    "PLATFORM_ANNOUNCEMENT_EXPORT",
    "PLATFORM_ANNOUNCEMENT_PUBLISH",
    "PLATFORM_ANNOUNCEMENT_PUBLISH_FORCED",
    "PLATFORM_ANNOUNCEMENT_PUBLISH_URGENT",
    "PLATFORM_ANNOUNCEMENT_READ",
    "PLATFORM_ANNOUNCEMENT_REVOKE",
    "PLATFORM_APPROVAL_READ",
    "PLATFORM_OPS_READ",
    "PLATFORM_PERMISSION_CODES",
    "PLATFORM_PLAN_CREATE",
    "PLATFORM_PLAN_READ",
    "PLATFORM_PLAN_UPDATE",
    "PLATFORM_PLAN_UPDATE_STATUS",
    "PLATFORM_SETTING_READ",
    "PLATFORM_SETTING_UPDATE",
    "PLATFORM_TENANT_ABANDON",
    "PLATFORM_TENANT_CREATE",
    "PLATFORM_TENANT_DELETE",
    "PLATFORM_TENANT_READ",
    "PLATFORM_TENANT_RETRY_PROVISIONING",
    "PLATFORM_TENANT_UPDATE_EXPIRY",
    "PLATFORM_TENANT_UPDATE_PLAN",
    "PLATFORM_TENANT_UPDATE_STATUS",
    "ROLE_ASSIGNMENT_UPDATE",
    "ROLE_ROLE_CREATE",
    "ROLE_ROLE_DELETE",
    "ROLE_ROLE_READ",
    "ROLE_ROLE_UPDATE",
    "SETTING_CONFIG_READ",
    "SETTING_CONFIG_UPDATE",
    "SUPPORT_ACCESS_MANAGE",
    "SUPPORT_ACCESS_READ",
    "SYSTEM_SERVICE_ACCOUNT_CREATE",
    "SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE",
    "SYSTEM_SERVICE_ACCOUNT_READ",
    "SYSTEM_SERVICE_ACCOUNT_UPDATE",
    "USER_EMPLOYEE_CREATE",
    "USER_EMPLOYEE_EDIT",
    "USER_EMPLOYEE_EXPORT",
    "USER_EMPLOYEE_READ",
    "USER_EMPLOYEE_UPDATE_STATUS",
    "MenuDescriptor",
    "PermissionDescriptor",
    "PermissionOptionGroup",
    "PermissionOptionItem",
    "PermissionScope",
    "PlatformSubject",
    "authorize_platform_permission",
    "filter_menus_for_session",
    "find_permission_descriptor",
    "get_permission_descriptor",
    "has_platform_permission",
    "is_available_platform_admin",
    "list_available_platform_admin_account_ids",
    "list_grouped_permission_options",
    "list_permission_codes",
    "resolve_platform_subject",
]
