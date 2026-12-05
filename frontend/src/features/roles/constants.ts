import { FieldPolicyLevel, TenantDataScopeType } from '@/api/generated/model'

export const ROLE_PERMISSIONS = {
  read: 'role:role:read',
  create: 'role:role:create',
  update: 'role:role:update',
  delete: 'role:role:delete',
  assignmentUpdate: 'role:assignment:update',
} as const

export const ROLES_DEFAULT_PAGE = 1
export const ROLES_DEFAULT_PAGE_SIZE = 20
export const ROLES_PAGE_SIZE_OPTIONS = [10, 20, 50, 100] as const

export const DATA_SCOPE_LABELS: Readonly<Record<TenantDataScopeType, string>> = {
  [TenantDataScopeType.all]: '全部数据',
  [TenantDataScopeType.department_and_below]: '本部门及下级',
  [TenantDataScopeType.department]: '本部门',
  [TenantDataScopeType.self]: '仅本人',
  [TenantDataScopeType.custom_departments]: '指定部门',
}

export const DATA_SCOPE_OPTIONS: ReadonlyArray<{ value: TenantDataScopeType; label: string; description: string }> = [
  { value: TenantDataScopeType.all, label: '全部数据', description: '可访问当前租户内全部部门数据' },
  {
    value: TenantDataScopeType.department_and_below,
    label: '本部门及下级',
    description: '可访问角色分配所在部门域及其全部下级部门',
  },
  { value: TenantDataScopeType.department, label: '本部门', description: '仅可访问角色分配所在的直接部门域' },
  { value: TenantDataScopeType.self, label: '仅本人', description: '仅可访问员工本人关联记录' },
  { value: TenantDataScopeType.custom_departments, label: '指定部门', description: '按下方勾选的指定部门集合访问' },
]

export const FIELD_POLICY_LEVEL_LABELS: Readonly<Record<FieldPolicyLevel, string>> = {
  [FieldPolicyLevel.plain]: '明文可见',
  [FieldPolicyLevel.mask]: '脱敏可见',
  [FieldPolicyLevel.hide]: '完全隐藏',
}
