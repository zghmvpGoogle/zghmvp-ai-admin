"""审计动作与明细字段中文名唯一登记表、邮箱脱敏与读时白名单复核（#100 / #103）。

架构测试（D6）强制断言：
- 平台 AuditAction 全集 ⊆ PLATFORM_ACTION_LABELS
- 租户 TenantAuditAction 全集 ⊆ TENANT_ACTION_LABELS
- 平台 AUDIT_DETAIL_WHITELIST 全部键 ∪ 租户 TENANT_AUDIT_DETAIL_WHITELIST 全部键 ⊆ AUDIT_DETAIL_FIELD_LABELS
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from app.auth.tenant_audit import TenantAuditAction
from app.db.platform.audit import AuditAction

# ---------------------------------------------------------------------------
# 平台审计动作中文名（全量覆盖 AuditAction）
# ---------------------------------------------------------------------------

PLATFORM_ACTION_LABELS: Final[Mapping[AuditAction, str]] = MappingProxyType(
    {
        AuditAction.SESSION_LOGIN_SUCCEEDED: "登录成功",
        AuditAction.SESSION_LOGIN_FAILED: "登录失败",
        AuditAction.SESSION_LOGIN_LOCKED: "登录触发锁定",
        AuditAction.SESSION_PASSWORD_CHANGED: "修改登录密码",
        AuditAction.SESSION_PLATFORM_ENTERED: "进入平台管理工作区",
        AuditAction.SESSION_TENANT_ENTERED: "进入租户工作区",
        AuditAction.SESSION_TENANT_ENTER_DENIED: "进入租户工作区被拒",
        AuditAction.SESSION_WORKSPACE_RESET: "重置工作区状态",
        AuditAction.SESSION_TENANT_SESSIONS_REVOKED: "批量撤销租户会话",
        AuditAction.SESSION_LOGGED_OUT: "退出登录",
        AuditAction.SESSION_REFRESH_REUSE_REVOKED: "刷新令牌重放触发会话撤销",
        AuditAction.PLATFORM_ADMIN_CREATED: "新增平台管理员",
        AuditAction.PLATFORM_ADMIN_PASSWORD_RESET: "重置平台管理员密码",
        AuditAction.PLATFORM_ADMIN_FORCE_LOGOUT: "强制平台管理员下线",
        AuditAction.PLATFORM_ADMIN_STATUS_CHANGED: "变更平台管理员状态",
        AuditAction.TENANT_MIGRATION_FAILED: "租户库迁移失败",
        AuditAction.TENANT_MIGRATION_RECOVERED: "租户库迁移恢复",
        AuditAction.TENANT_PROVISIONING_REQUESTED: "发起租户开通",
        AuditAction.TENANT_PROVISIONING_STEP_SUCCEEDED: "租户开通步骤完成",
        AuditAction.TENANT_PROVISIONING_STEP_FAILED: "租户开通步骤失败",
        AuditAction.TENANT_PROVISIONED: "租户开通就绪",
        AuditAction.TENANT_PROVISIONING_RETRIED: "续跑租户开通",
        AuditAction.TENANT_PROVISIONING_ABANDONED: "放弃租户开通",
        AuditAction.TENANT_STATUS_CHANGED: "变更租户状态",
        AuditAction.TENANT_PLAN_CHANGED: "变更租户功能套餐",
        AuditAction.TENANT_EXPIRY_CHANGED: "调整租户到期时间",
        AuditAction.PLAN_CREATED: "新建功能套餐",
        AuditAction.PLAN_UPDATED: "编辑功能套餐",
        AuditAction.PLAN_STATUS_CHANGED: "变更功能套餐状态",
        AuditAction.MEMBERSHIP_CREATED: "新增租户成员关系",
        AuditAction.MEMBERSHIP_CREATION_COMPENSATED: "补偿清理成员关系",
        AuditAction.MEMBERSHIP_STATUS_CHANGED: "变更租户成员状态",
        AuditAction.PLATFORM_SETTING_UPDATED: "修改平台系统参数",
        AuditAction.PLATFORM_SETTING_SENSITIVE_VIEWED: "查看平台敏感配置",
        AuditAction.ACCOUNT_PROFILE_UPDATED: "修改个人账号资料",
        AuditAction.SESSION_SELF_REVOKED: "本人主动下线会话",
        AuditAction.PLATFORM_AUDIT_EXPORTED: "导出平台审计日志",
        AuditAction.AUDIT_PARTITION_DROPPED: "清理到期审计分区",
        AuditAction.RETENTION_CLI_RUN: "执行留存清理运维命令",
        AuditAction.PLATFORM_ACCOUNT_BANNED: "封禁平台账号",
        AuditAction.PLATFORM_ACCOUNT_UNBANNED: "解封平台账号",
        AuditAction.TENANT_DELETED: "删除租户",
        AuditAction.HIGH_RISK_APPROVAL_CREATED: "发起高危审批申请",
        AuditAction.HIGH_RISK_APPROVAL_APPROVED: "批准高危审批申请",
        AuditAction.HIGH_RISK_APPROVAL_APPROVED_CLI: "运维命令复核高危审批",
        AuditAction.HIGH_RISK_APPROVAL_REJECTED: "拒绝高危审批申请",
        AuditAction.HIGH_RISK_APPROVAL_CANCELLED: "撤回高危审批申请",
        AuditAction.HIGH_RISK_APPROVAL_EXECUTED: "高危审批执行成功",
        AuditAction.HIGH_RISK_APPROVAL_FAILED: "高危审批执行失败",
        AuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED: "高危审批复核被拒",
        AuditAction.SUPPORT_ACCESS_ENTERED: "进入租户排障会话",
        AuditAction.PLATFORM_ANNOUNCEMENT_CREATED: "新建平台公告草稿",
        AuditAction.PLATFORM_ANNOUNCEMENT_DRAFT_SAVED: "保存平台公告草稿",
        AuditAction.PLATFORM_ANNOUNCEMENT_DELETED: "删除平台公告草稿",
        AuditAction.PLATFORM_ANNOUNCEMENT_PUBLISHED: "发布平台公告",
        AuditAction.PLATFORM_ANNOUNCEMENT_ACTIVATED: "平台公告生效",
        AuditAction.PLATFORM_ANNOUNCEMENT_REVOKED: "撤回平台公告",
        AuditAction.PLATFORM_ANNOUNCEMENT_COPIED: "复制平台公告",
        AuditAction.PLATFORM_ANNOUNCEMENT_REMINDED: "再次提醒未查看平台公告",
        AuditAction.PLATFORM_ANNOUNCEMENT_RECIPIENTS_EXPORTED: "导出平台公告阅读名单",
        AuditAction.PLATFORM_ANNOUNCEMENT_ACKNOWLEDGED: "确认已读平台紧急公告",
    }
)

# ---------------------------------------------------------------------------
# 租户审计动作中文名（全量覆盖 TenantAuditAction）
# ---------------------------------------------------------------------------

TENANT_ACTION_LABELS: Final[Mapping[TenantAuditAction, str]] = MappingProxyType(
    {
        TenantAuditAction.PERMISSION_CATALOG_SYNCED: "同步权限码目录",
        TenantAuditAction.DEPARTMENT_CREATED: "新建部门",
        TenantAuditAction.DEPARTMENT_UPDATED: "编辑部门",
        TenantAuditAction.DEPARTMENT_MOVED: "移动部门",
        TenantAuditAction.DEPARTMENT_DELETED: "删除部门",
        TenantAuditAction.EMPLOYEE_CREATED: "新建员工",
        TenantAuditAction.EMPLOYEE_UPDATED: "编辑员工资料",
        TenantAuditAction.EMPLOYEE_TRANSFERRED: "员工调岗",
        TenantAuditAction.EMPLOYEE_STATUS_CHANGED: "变更员工状态",
        TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED: "查看员工敏感字段",
        TenantAuditAction.ROLE_CREATED: "新建角色",
        TenantAuditAction.ROLE_UPDATED: "编辑角色",
        TenantAuditAction.ROLE_DELETED: "删除角色",
        TenantAuditAction.ROLE_ASSIGNMENT_CREATED: "分配角色",
        TenantAuditAction.ROLE_ASSIGNMENT_DELETED: "撤销角色",
        TenantAuditAction.ROLE_ASSIGNMENT_DENIED: "角色分配被拒",
        TenantAuditAction.DENY_RULE_CREATED: "新增显式拒绝规则",
        TenantAuditAction.DENY_RULE_DELETED: "删除显式拒绝规则",
        TenantAuditAction.EXPORT_CREATED: "发起数据导出",
        TenantAuditAction.EXPORT_GENERATED: "生成导出文件",
        TenantAuditAction.EXPORT_FAILED: "数据导出失败",
        TenantAuditAction.EXPORT_DOWNLOADED: "下载导出文件",
        TenantAuditAction.EXPORT_DOWNLOAD_DENIED: "导出文件下载被拒",
        TenantAuditAction.EXPORT_RETRIED: "手动重试数据导出",
        TenantAuditAction.TENANT_SETTING_UPDATED: "修改租户系统参数",
        TenantAuditAction.DICTIONARY_TYPE_CREATED: "新建数据字典类型",
        TenantAuditAction.DICTIONARY_TYPE_UPDATED: "编辑数据字典类型",
        TenantAuditAction.DICTIONARY_TYPE_STATUS_CHANGED: "变更字典类型状态",
        TenantAuditAction.DICTIONARY_TYPE_DELETED: "删除数据字典类型",
        TenantAuditAction.DICTIONARY_ITEM_CREATED: "新建字典项",
        TenantAuditAction.DICTIONARY_ITEM_UPDATED: "编辑字典项",
        TenantAuditAction.DICTIONARY_ITEM_DELETED: "删除字典项",
        TenantAuditAction.DICTIONARY_ITEM_REORDERED: "调整字典项排序",
        TenantAuditAction.AUDIT_EXPORTED: "导出租户审计日志",
        TenantAuditAction.RETENTION_SWEPT: "执行租户留存清理",
        TenantAuditAction.GRANT_DENIED: "授权操作被拦截",
        TenantAuditAction.DELEGATION_USED: "使用委托权限访问",
        TenantAuditAction.SUPPORT_ACCESS_REQUEST: "平台排障访问请求",
        TenantAuditAction.GROUP_CREATED: "新建用户组",
        TenantAuditAction.GROUP_UPDATED: "编辑用户组",
        TenantAuditAction.GROUP_DELETED: "删除用户组",
        TenantAuditAction.GROUP_MEMBER_ADDED: "添加用户组成员",
        TenantAuditAction.GROUP_MEMBER_REMOVED: "移出用户组成员",
        TenantAuditAction.GROUP_ROLE_ASSIGNMENT_CREATED: "新增用户组角色授权",
        TenantAuditAction.GROUP_ROLE_ASSIGNMENT_DELETED: "撤销用户组角色授权",
        TenantAuditAction.DIRECT_GRANT_CREATED: "新增直接授权",
        TenantAuditAction.DIRECT_GRANT_DELETED: "删除直接授权",
        TenantAuditAction.ROLE_DENY_RULES_CHANGED: "变更角色级拒绝规则",
        TenantAuditAction.DELEGATION_CREATED: "发起权限委托",
        TenantAuditAction.DELEGATION_REVOKED: "撤销权限委托",
        TenantAuditAction.SOD_RULE_CREATED: "新建职责分离规则",
        TenantAuditAction.SOD_RULE_UPDATED: "编辑职责分离规则",
        TenantAuditAction.SOD_RULE_DELETED: "删除职责分离规则",
        TenantAuditAction.PERMISSION_TEMPLATE_CREATED: "新建权限模板",
        TenantAuditAction.PERMISSION_TEMPLATE_UPDATED: "编辑权限模板",
        TenantAuditAction.PERMISSION_TEMPLATE_DELETED: "删除权限模板",
        TenantAuditAction.PERMISSION_TEMPLATE_APPLIED: "套用权限模板",
        TenantAuditAction.PERMISSIONS_COPIED: "复制员工权限",
        TenantAuditAction.TEMPORARY_GRANT_REVOKED: "提前收回临时授权",
        TenantAuditAction.SUPPORT_ACCESS_GRANTED: "发放平台排障授权",
        TenantAuditAction.SUPPORT_ACCESS_REVOKED: "撤销平台排障授权",
        TenantAuditAction.SUPPORT_ACCESS_ENTERED: "平台管理员进入排障会话",
        TenantAuditAction.HIGH_RISK_APPROVAL_CREATED: "发起租户高危审批申请",
        TenantAuditAction.HIGH_RISK_APPROVAL_APPROVED: "批准租户高危审批申请",
        TenantAuditAction.HIGH_RISK_APPROVAL_REJECTED: "拒绝租户高危审批申请",
        TenantAuditAction.HIGH_RISK_APPROVAL_CANCELLED: "撤回租户高危审批申请",
        TenantAuditAction.HIGH_RISK_APPROVAL_EXECUTED: "租户高危审批执行成功",
        TenantAuditAction.HIGH_RISK_APPROVAL_FAILED: "租户高危审批执行失败",
        TenantAuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED: "租户高危审批复核被拒",
        TenantAuditAction.ANNOUNCEMENT_CREATED: "新建公告草稿",
        TenantAuditAction.ANNOUNCEMENT_DRAFT_SAVED: "保存公告草稿",
        TenantAuditAction.ANNOUNCEMENT_DELETED: "删除公告草稿",
        TenantAuditAction.ANNOUNCEMENT_PUBLISHED: "发布公告",
        TenantAuditAction.ANNOUNCEMENT_ACTIVATED: "公告生效",
        TenantAuditAction.ANNOUNCEMENT_REVOKED: "撤回公告",
        TenantAuditAction.ANNOUNCEMENT_COPIED: "复制公告",
        TenantAuditAction.ANNOUNCEMENT_COLLABORATORS_UPDATED: "更新公告协作者",
        TenantAuditAction.ANNOUNCEMENT_REMINDED: "再次提醒未查看公告",
        TenantAuditAction.ANNOUNCEMENT_RECIPIENTS_EXPORTED: "导出公告阅读名单",
        TenantAuditAction.ANNOUNCEMENT_ACKNOWLEDGED: "确认已读紧急公告",
    }
)

# ---------------------------------------------------------------------------
# 审计明细字段中文名登记表（全量覆盖平台 + 租户全部明细白名单键）
# ---------------------------------------------------------------------------

AUDIT_DETAIL_FIELD_LABELS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "access_partitions_dropped": "删除数据访问审计分区数",
        "account_created": "是否新建平台账号",
        "account_exists": "账号是否存在",
        "account_id": "平台账号编号",
        "account_mode": "账号绑定方式",
        "action_filter": "动作筛选条件",
        "active_platform_admin_count": "可用平台管理员数量",
        "added_count": "新增数量",
        "after_ids": "调整后排序编号",
        "ai_monthly_token_quota": "月度 AI 令牌额度",
        "ai_requests_per_user_per_minute": "单用户每分钟 AI 请求上限",
        "attempt_id": "开通批次编号",
        "attempts": "尝试次数",
        "before_ids": "调整前排序编号",
        "category_filter": "审计类别筛选",
        "changes": "变更内容摘要",
        "code": "编码",
        "color": "标签颜色",
        "color_from": "原标签颜色",
        "color_to": "新标签颜色",
        "compensation": "补偿动作说明",
        "config_version": "配置版本号",
        "current_revision": "当前库结构版本",
        "data_scope_type": "数据范围类型",
        "data_scope_type_from": "原数据范围类型",
        "data_scope_type_to": "新数据范围类型",
        "database_dropped": "是否已删除租户库",
        "database_name": "租户数据库名",
        "deleted_files_purged": "清理已删附件数",
        "denied_level": "拒绝字段级别",
        "department_id": "部门编号",
        "deprecated_count": "停用数量",
        "description": "描述说明",
        "description_from": "原描述说明",
        "description_to": "新描述说明",
        "dingtalk_dept_id_changed": "是否变更钉钉部门映射",
        "display_name_from": "原显示姓名",
        "display_name_to": "新显示姓名",
        "dropped_partition_count": "删除审计分区数",
        "effective_cutoff": "生效截止时间",
        "email": "邮箱地址",
        "email_changed": "是否变更邮箱",
        "employee_id": "员工编号",
        "employee_ids": "涉及员工编号列表",
        "employee_no": "工号",
        "employee_no_from": "原工号",
        "employee_no_to": "新工号",
        "error_message": "错误提示",
        "error_summary": "错误摘要",
        "expired_exports_purged": "清理过期导出文件数",
        "expires_at": "到期时间",
        "export_id": "导出任务编号",
        "failure_count": "连续失败次数",
        "failure_reason": "失败原因",
        "field_key": "敏感字段键",
        "field_policies": "字段策略配置",
        "field_policies_from": "原字段策略配置",
        "field_policies_to": "新字段策略配置",
        "file_sha256": "文件校验值",
        "file_size": "文件大小（字节）",
        "from_department_id": "原主部门编号",
        "from_display_status": "原展示状态",
        "from_expires_at": "原到期时间",
        "from_lifecycle_status": "原生命周期状态",
        "from_plan_code": "原套餐编码",
        "from_plan_id": "原套餐编号",
        "from_status": "原状态",
        "from_version": "原版本号",
        "has_dingtalk_dept_id": "是否关联钉钉部门",
        "has_phone": "是否填写手机号",
        "hostname": "执行主机名",
        "initial_admin_account_id": "初始管理员账号编号",
        "initial_admin_mode": "初始管理员配置方式",
        "initiated_by_account_id": "发起人账号编号",
        "keys": "配置键清单",
        "label": "展示名称",
        "label_from": "原展示名称",
        "label_to": "新展示名称",
        "lock_minutes": "锁定时长（分钟）",
        "locked_until": "锁定截止时间",
        "max_concurrent_tasks": "最大并发任务数",
        "max_users": "最大成员人数",
        "membership_action": "成员关系动作",
        "metadata_updated_count": "更新元数据数量",
        "mode": "执行模式",
        "name": "名称",
        "name_from": "原名称",
        "name_to": "新名称",
        "new_session_version": "新会话版本号",
        "normalized_query": "筛选条件摘要",
        "occurred_from": "起始时间",
        "occurred_to": "截止时间",
        "operator": "运维操作人",
        "ops_partitions_dropped": "删除操作与授权审计分区数",
        "orphan_file_count": "清理孤立文件数",
        "orphan_files_deleted": "清理孤立磁盘文件数",
        "os_user": "操作系统用户",
        "outcome_filter": "结果筛选条件",
        "parent_id": "上级部门编号",
        "parent_id_from": "原上级部门编号",
        "parent_id_to": "新上级部门编号",
        "parent_name": "上级部门名称",
        "parent_name_from": "原上级部门名称",
        "parent_name_to": "新上级部门名称",
        "parent_role_id": "父角色编号",
        "parent_role_id_from": "原父角色编号",
        "parent_role_id_to": "新父角色编号",
        "parent_table": "审计父表",
        "part_time_department_count": "兼职部门数",
        "part_time_departments_changed": "是否变更兼职部门",
        "partition_month": "分区月份",
        "partition_name": "分区表名",
        "password_change_required": "是否要求首次改密",
        "pending_admin_username": "待创建管理员用户名",
        "permission_code": "权限码",
        "permission_codes": "权限码列表",
        "permission_codes_from": "原权限码列表",
        "permission_codes_to": "新权限码列表",
        "permission_count": "权限码数量",
        "phone_changed": "是否变更手机号",
        "plain_row_count": "明文查看行数",
        "plan_code": "套餐编码",
        "policy_version": "策略版本号",
        "position_from": "原岗位名称",
        "position_to": "新岗位名称",
        "previous_attempt_id": "上一开通批次编号",
        "previous_lifecycle_status": "原生命周期状态",
        "previous_revision": "迁移前库版本",
        "previous_session_type": "原会话类型",
        "previous_tenant_id": "原工作租户编号",
        "primary_department_id": "主部门编号",
        "purged_file_count": "清理文件总数",
        "reason": "原因说明",
        "removed_from_part_time": "是否移出原兼职部门",
        "restored_count": "恢复数量",
        "retention_days": "配置留存天数",
        "retried_from_step": "续跑起始步骤",
        "revoke_old_roles": "是否回收原部门角色",
        "revoked_assignment_count": "回收角色分配数",
        "revoked_count": "撤销数量",
        "revoked_other_session_count": "撤销其他会话数",
        "revoked_platform_session_count": "撤销平台会话数",
        "revoked_previous_session_id": "被替换旧会话编号",
        "revoked_reason": "撤销原因",
        "revoked_session_count": "撤销会话数",
        "role_code": "角色编码",
        "role_id": "角色编号",
        "row_count": "记录行数",
        "row_count_before_drop": "删除前分区行数",
        "rule_type": "拒绝规则类型",
        "run_no": "运行序号",
        "schema_revision": "库结构版本",
        "scope": "作用范围",
        "scope_department_ids": "指定部门范围",
        "scope_department_ids_from": "原指定部门范围",
        "scope_department_ids_to": "新指定部门范围",
        "session_id": "会话编号",
        "session_ids": "会话编号列表",
        "sort_order": "排序号",
        "sort_order_from": "原排序号",
        "sort_order_to": "新排序号",
        "source": "触发来源",
        "source_key": "导出数据源",
        "staged_files_purged": "清理超期暂存文件数",
        "status": "状态",
        "status_from": "原状态",
        "status_to": "新状态",
        "step": "步骤序号",
        "step_key": "步骤标识",
        "storage_quota_gb": "存储配额（GB）",
        "subtree_size": "子树部门数量",
        "target_scope": "清理范围",
        "tenant_admin_created": "是否新建租户管理员角色",
        "tenant_admin_permission_added_count": "管理员角色新增权限数",
        "tenant_code": "租户编码",
        "tenant_id": "租户编号",
        "tenant_name": "租户名称",
        "to_department_id": "新主部门编号",
        "to_display_status": "新展示状态",
        "to_expires_at": "新到期时间",
        "to_lifecycle_status": "新生命周期状态",
        "to_plan_code": "新套餐编码",
        "to_plan_id": "新套餐编号",
        "to_status": "新状态",
        "to_version": "新版本号",
        "type_code": "字典类型编码",
        "usage_drifted": "存储用量是否存在漂移",
        "username": "登录用户名",
        "value": "取值",
        "version": "版本号",
        "view": "查看场景",
        "was_forced_change": "是否首次强制改密",
        "actor_type_filter": "执行者类型筛选",
        "delegation_ids": "所用委托编号列表",
        "delegator_employee_ids": "委托人员工编号列表",
        "support_grant_id": "排障授权编号",
        "support_platform_account_id": "排障平台管理员账号编号",
        "operation_id": "接口操作标识",
        "http_status": "HTTP 状态码",
        "rule_id": "规则编号",
        "approval_id": "来源审批单编号",
        "group_id": "用户组编号",
        "grant_type": "直接授权类型",
        "field_level": "字段可见级别",
        "deny_permission_codes_from": "原角色拒绝权限码",
        "deny_permission_codes_to": "新角色拒绝权限码",
        "field_denies_from": "原角色字段拒绝配置",
        "field_denies_to": "新角色字段拒绝配置",
        "delegator_employee_id": "委托人员工编号",
        "delegatee_employee_id": "被委托人员工编号",
        "department_ids": "部门范围编号列表",
        "starts_at": "开始时间",
        "ends_at": "结束时间",
        "permission_code_a": "互斥权限码甲",
        "permission_code_b": "互斥权限码乙",
        "item_count": "模板条目数",
        "item_count_from": "原模板条目数",
        "item_count_to": "新模板条目数",
        "template_id": "权限模板编号",
        "created_count": "新建授权数",
        "skipped_count": "跳过已存在数",
        "source_employee_id": "源员工编号",
        "target_employee_id": "目标员工编号",
        "source_type": "临时授权来源类型",
        "source_id": "临时授权来源编号",
        "action": "高危动作类型",
        "target_summary": "目标快照摘要",
        "comment": "审批意见",
        "initiator_account_id": "发起人平台账号编号",
        "approved_at": "复核批准时间",
        "result_summary": "执行结果摘要",
        "deleted_membership_count": "清理成员关系数",
        "platform_admin_account_id": "平台管理员账号编号",
        "grantor_account_id": "授权人平台账号编号",
        "grantor_employee_id": "授权人员工编号",
        "max_field_level": "敏感字段可见上限",
        "announcement_id": "公告编号",
        "purged_announcement_receipt_count": "清理到期公告收件记录数",
        "changed_fields": "变更字段列表",
        "enforced": "是否开启强制模式",
        "grant_count": "协作者授权条数",
        "level": "提醒级别",
        "recipient_count": "收件人数",
        "reminded_count": "提醒人数",
        "revoked_version_count": "撤回版本数",
        "scheduled_at": "定时发布时间",
        "source_announcement_id": "源公告编号",
        "source_version_no": "源公告版本号",
        "superseded_version_id": "被替代版本编号",
        "title": "标题",
        "version_id": "公告版本编号",
        "version_no": "公告版本号",
    }
)

AUDIT_EMAIL_MASK_KEYS: Final[frozenset[str]] = frozenset({"email"})


def mask_email(raw: str) -> str:
    """按 #100 规则对邮箱字段脱敏：alice@example.com -> a***@example.com。"""
    clean = raw.strip()
    if "@" not in clean:
        return "***"
    local, domain = clean.split("@", 1)
    if not domain:
        return "***"
    if len(local) <= 1:
        return f"***@{domain}"
    return f"{local[0]}***@{domain}"


@dataclass(frozen=True, slots=True)
class FormattedAuditDetail:
    key: str
    label: str
    value: str | None


def format_audit_detail(
    raw_detail: object,
    *,
    allowed_keys: Collection[str],
) -> list[FormattedAuditDetail]:
    """读时按当前明细白名单再过滤并应用脱敏规则，历史行中不在白名单的键直接丢弃。"""
    if not isinstance(raw_detail, Mapping):
        return []
    allowed_set = frozenset(allowed_keys)
    formatted: list[FormattedAuditDetail] = []
    for key in sorted(raw_detail.keys()):
        if not isinstance(key, str) or key not in allowed_set:
            continue
        label = AUDIT_DETAIL_FIELD_LABELS.get(key)
        if label is None:
            continue
        raw_val = raw_detail[key]
        if raw_val is None:
            display_val: str | None = None
        elif isinstance(raw_val, bool):
            display_val = "是" if raw_val else "否"
        elif isinstance(raw_val, str):
            display_val = mask_email(raw_val) if key in AUDIT_EMAIL_MASK_KEYS else raw_val
        else:
            display_val = str(raw_val)
        formatted.append(FormattedAuditDetail(key=key, label=label, value=display_val))
    return formatted


def get_platform_action_label(action: str) -> str:
    try:
        return PLATFORM_ACTION_LABELS[AuditAction(action)]
    except ValueError, KeyError:
        return action


def get_tenant_action_label(action: str) -> str:
    try:
        return TENANT_ACTION_LABELS[TenantAuditAction(action)]
    except ValueError, KeyError:
        return action
