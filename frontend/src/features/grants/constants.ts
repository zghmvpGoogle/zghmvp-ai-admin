import {
  DelegationDisplayStatus,
  FieldPolicyLevel,
  TemplateDepartmentMode,
  TemplateItemType,
  TemporaryGrantSourceType,
  TemporaryGrantStatus,
} from '@/api/generated/model'
import type { ProChipColor } from '@/components/common/ProChip'

export const GRANT_PERMISSIONS = {
  ruleRead: 'grant:rule:read',
  ruleUpdate: 'grant:rule:update',
  delegationRead: 'grant:delegation:read',
  delegationRevoke: 'grant:delegation:revoke',
  sodRead: 'grant:sod:read',
  sodUpdate: 'grant:sod:update',
  templateRead: 'grant:template:read',
  templateUpdate: 'grant:template:update',
  templateApply: 'grant:template:apply',
  effectiveRead: 'grant:effective:read',
} as const

export const GRANTS_DEFAULT_PAGE = 1
export const GRANTS_DEFAULT_PAGE_SIZE = 20
export const GRANTS_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const GRANT_FIELD_LEVEL_LABELS: Readonly<Record<FieldPolicyLevel, string>> = {
  [FieldPolicyLevel.plain]: '明文',
  [FieldPolicyLevel.mask]: '脱敏',
  [FieldPolicyLevel.hide]: '隐藏',
}

export const GRANT_FIELD_DENY_LABELS: Readonly<Record<'plain' | 'mask', string>> = {
  plain: '拒绝明文（压降至脱敏）',
  mask: '拒绝脱敏（压降至隐藏）',
}

export const TEMP_GRANT_STATUS_META: Readonly<Record<TemporaryGrantStatus, { label: string; tone: ProChipColor }>> = {
  [TemporaryGrantStatus.active]: { label: '生效中', tone: 'success' },
  [TemporaryGrantStatus.expiring]: { label: '24 小时内到期', tone: 'warning' },
  [TemporaryGrantStatus.expired]: { label: '已到期', tone: 'default' },
}

export const TEMP_GRANT_SOURCE_LABELS: Readonly<Record<TemporaryGrantSourceType, string>> = {
  [TemporaryGrantSourceType.role_assignment]: '角色分配',
  [TemporaryGrantSourceType.group_role_assignment]: '用户组角色授权',
  [TemporaryGrantSourceType.direct_grant]: '直接授权（非角色来源）',
}

export const DELEGATION_STATUS_META: Readonly<Record<DelegationDisplayStatus, { label: string; tone: ProChipColor }>> =
  {
    [DelegationDisplayStatus.active]: { label: '生效中', tone: 'success' },
    [DelegationDisplayStatus.scheduled]: { label: '未开始', tone: 'accent' },
    [DelegationDisplayStatus.expired]: { label: '已到期', tone: 'default' },
    [DelegationDisplayStatus.revoked]: { label: '已撤销', tone: 'danger' },
  }

export const EFFECTIVE_SOURCE_TYPE_META: Readonly<Record<string, { label: string; tone: ProChipColor }>> = {
  role: { label: '角色', tone: 'accent' },
  group_role: { label: '用户组', tone: 'default' },
  direct: { label: '直接授权（非角色来源）', tone: 'warning' },
  delegation: { label: '委托', tone: 'success' },
}

export const SUPPRESSION_REASON_LABELS: Readonly<Record<string, string>> = {
  employee_deny: '被成员拒绝规则压降',
  role_deny: '被角色拒绝规则压降',
  plan_cap: '被套餐上限压降',
}

export const TEMPLATE_ITEM_TYPE_LABELS: Readonly<Record<TemplateItemType, string>> = {
  [TemplateItemType.role]: '角色分配',
  [TemplateItemType.group]: '加入用户组',
}

export const TEMPLATE_DEPT_MODE_LABELS: Readonly<Record<TemplateDepartmentMode, string>> = {
  [TemplateDepartmentMode.target_primary]: '目标员工主部门',
  [TemplateDepartmentMode.fixed]: '指定部门',
}
